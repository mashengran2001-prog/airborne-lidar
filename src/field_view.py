"""Offline field atlas: actual ground, colour, class, height and line ownership rasters."""

from pathlib import Path
import base64, json, hashlib, os, zlib, csv, datetime, colorsys
import numpy as np
from scipy import ndimage as ndi
import rasterio as rio
import laspy, shapefile
from PIL import Image, ImageDraw
from field_sources import Surface, load, HOME, PRODUCTS, clock, save_json
from field_build import valid, latest_check
from field_cloud import CloudSample, ensure_cloud
from field_products import write_table

VIEW = '20261228-1'
TERRAIN = ['#185963', '#4c9284', '#95bf8f', '#d7d392', '#dbb479', '#aa794d', '#ede0c4']
HAG = ['#123644', '#246269', '#4f9c79', '#b3da88', '#f7c05b', '#db6d43', '#a6384d']
CLASS = ['#000000', '#998973', '#7cafa7', '#bae454', '#56ae39', '#205e39', '#ff733f']


def palette(colors):
    a = np.array([list(bytes.fromhex(c[1:])) for c in colors])
    return (
        np.column_stack([np.interp(np.linspace(0, len(colors) - 1, 256), np.arange(len(colors)), col) for col in a.T])
        .round()
        .astype('u1')
    )


def webp(p, col, mask, exact=False):
    if col.dtype != np.uint8:
        col = np.rint(col.clip(0, 255)).astype('u1')
    rgba = np.empty((*mask.shape, 4), 'u1')
    rgba[:, :, :3] = col
    rgba[:, :, 3] = mask.astype('u1') * 255
    image = Image.fromarray(rgba)
    if max(image.size) > 16383:
        image.thumbnail((16000, 16000), Image.Resampling.LANCZOS)
    image.save(p, format='WEBP', lossless=exact, quality=91, method=2)
    with Image.open(p) as im:
        if im.size != image.size:
            raise ValueError('缩览文件未写全')
        im.load()


def maps(path, out, s, m, log):
    def read(name):
        with rio.open(path / (name + '.tif')) as f:
            return f.read(1)

    dem = read('dem')
    dsm = read('dsm')
    known = dem != -9999
    cloud = dsm != -9999
    both = known & cloud
    lo, hi = m['terrain']['z_min_m'], m['terrain']['z_max_m']
    # CM storage is for a lightweight interactive cross-section only. GeoTIFFs retain the full values.
    base = int(np.floor(min(dem[known].min(), dsm[cloud].min()))) - 1
    profile = np.zeros((*s.half, 2), dtype='<u2')
    for idx, (v, valid) in enumerate([(dem, known), (dsm, cloud)]):
        q = np.rint((v[valid].astype('f8') - base) * 100)
        if q.max() > 65535:
            raise ValueError('剖面高差范围超过 655 米')
        profile[:, :, idx][valid] = q.astype('u2')
    delta = np.diff(profile, axis=1, prepend=np.zeros((s.half[0], 1, 2), '<u2'))
    packed = base64.b64encode(zlib.compress(delta.tobytes(), 5)).decode('ascii')
    (out / 'profile.js').write_text(
        'window.fieldSection(' + json.dumps(path.name) + ',' + str(base) + ',"' + packed + '");', encoding='ascii'
    )
    if not np.array_equal(
        np.frombuffer(zlib.decompress(base64.b64decode(packed)), dtype='<u2')
        .reshape(profile.shape)
        .cumsum(axis=1, dtype='u2'),
        profile,
    ):
        raise ValueError('剖面数据回读不符')
    del delta, profile, packed
    log('生成地形晕渲、实测范围与等高线 ' + path.name)
    a = ndi.gaussian_filter(np.where(known, dem, 0), 1.3) / np.maximum(
        ndi.gaussian_filter(known.astype('f4'), 1.3), 0.000001
    )
    gy, gx = np.gradient(a, 0.5)
    dx = np.clip(gx * 4, -2, 2)
    dy = np.clip(gy * 4, -2, 2)
    shade = (0.63 + (0.46 * dx + 0.46 * dy + 0.76) / np.sqrt(dx**2 + dy**2 + 1) * 0.5).clip(0.54, 1.14)
    shade[~ndi.minimum_filter(known, 3)] = 1
    u = (255 * (dem - lo) / max(hi - lo, 0.001)).clip(0, 255).astype('u1')
    webp(out / 'relief.webp', palette(TERRAIN)[u].astype('f4') * shade[:, :, None], known)
    del a, gy, gx, dx, dy, shade, u
    u = (255 * np.interp(dsm - dem, [0, 0.1, 0.25, 0.5, 1, 2, 3], np.linspace(0, 1, 7))).astype('u1')
    webp(out / 'height.webp', palette(HAG)[u], both)
    g = read('dem_source')
    webp(out / 'support.webp', np.array([[0, 0, 0], [94, 162, 158], [242, 129, 69]], 'u1')[g], g > 0, True)
    del u, dem, dsm, g
    # Ownership display at half metre sampling. The published owner raster retains 25 cm resolution.
    owner = read('owner').reshape(s.half[0], 2, s.half[1], 2).max(axis=(1, 3))
    lut = np.array(
        [colorsys.hsv_to_rgb((0.14 + 0.618 * i) % 1, 0.51, 0.83) for i in range(1 + len(m['measured']['strips']))]
    )
    webp(out / 'owner.webp', (lut[owner] * 255).astype('u1'), owner > 0, True)
    del owner
    overlay = Image.new('RGBA', tuple(reversed(s.half)), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    with shapefile.Reader(str(path / 'contours')) as f:
        for item in f.iterShapeRecords():
            major = item.record[2]
            xy = [((x - s.x0) * 2, (s.y1 - y) * 2) for x, y in item.shape.points]
            draw.line(xy, fill=(28, 37, 34, 203 if major else 100), width=2 if major else 1)
    overlay.save(out / 'lines.webp', format='WEBP', lossless=True, method=1)
    del overlay, draw
    log('从已核对的 LAS 逐点汇总类别及有效颜色 ' + path.name)
    classes = np.zeros(s.half[0] * s.half[1], 'u1')
    colors = np.zeros((s.ny * s.nx, 3), 'u1')
    sampler = CloudSample(path, m, log)
    with laspy.open(path / 'classified.las') as src:
        for block in src.chunk_iterator(1500000):
            a = block.array
            sampler.take(a)
            x = a['X']
            y = a['Y']
            np.maximum.at(classes, s.half_index(x, y), a['classification'])
            have = a['RGBSource'] > 0
            if np.any(have):
                j = s.primary_index(x[have], y[have])
                for k, name in enumerate(('red', 'green', 'blue')):
                    colors[j, k] = (a[name][have] >> 8).astype('u1')
    sampler.save()
    classes = classes.reshape(s.half)[::-1]
    lut = np.array([list(bytes.fromhex(c[1:])) for c in CLASS], 'u1')
    webp(out / 'class.webp', lut[classes], classes != 0, True)
    colors = colors.reshape(s.shape + (3,))[::-1]
    webp(out / 'rgb.webp', colors, (colors[:, :, 0] | colors[:, :, 1] | colors[:, :, 2]) > 0)


def make_assets(path, m, log):
    assets = path / 'view'
    record = assets / 'view.json'
    try:
        ck = load(record)
        if ck.get('version') == VIEW and all((assets / k).stat().st_size == v for k, v in ck['files'].items()):
            return
    except (OSError, ValueError, KeyError):
        pass
    assets.mkdir(exist_ok=True)
    s = Surface(load(path / 'plan.json'))
    maps(path, assets, s, m, log)
    files = {i.name: i.stat().st_size for i in assets.glob('*') if i.suffix in ('.js', '.webp')}
    if len(files) != 8:
        raise ValueError('图层文件不完整')
    save_json(record, dict(version=VIEW, files=files, created=clock()))


def active_sets():
    # A flight can appear in one current scene only. Keep all older folders on disk.
    candidates = []
    for p in PRODUCTS.glob('20*'):
        if not valid(p):
            continue
        m = load(p / 'summary.json')
        candidates.append((m['completed'], p, m))
    seen = set()
    rows = []
    by_plan = {}
    for _, p, m in sorted(candidates, reverse=True):
        key = (m['request']['method'], m['request']['grid_token'])
        by_plan.setdefault(key, []).append((p, m))
    for versions in by_plan.values():
        p, m = versions[0]
        names = {b['flight'] for b in m['legs']}
        if names & seen:
            continue
        # A previously verified image may be restored after a later colourless build.
        if len(versions) > 1:
            from field_color import point_scene

            try:
                active = point_scene(m['date'])
                p, m = next(((d, v) for d, v in versions if v['request']['color'] == active), (p, m))
            except (ValueError, OSError, KeyError):
                pass
        seen.update(names)
        rows.append((p, m))
    return sorted(rows, key=lambda row: (row[1]['date'], row[1]['reference']))


def secondary_pairs(path, m):
    """Compare the two secondary flights as actually aligned to the same daily anchor."""
    from itertools import combinations
    from combine import difference
    from registration import profile_mm

    others = [leg for leg in m['legs'] if leg['flight'] != m['reference']]
    if len(others) < 2:
        return []
    out = path / 'view' / 'secondary_pairs.json'
    token = m['request']['grid_token']
    if out.exists():
        try:
            saved = load(out)
            if saved['grid_token'] == token:
                return saved['pairs']
        except (KeyError, OSError, ValueError):
            pass

    def metric(v):
        return [round(float(n) * 100, 4) for n in np.percentile(np.abs(v), [50, 95])]

    results = []
    for a, b in combinations(sorted(others, key=lambda l: l['flight']), 2):
        within = difference(HOME / a['folder'], HOME / b['folder'])
        if within is None:
            continue
        old = difference(HOME / a['raw'], HOME / b['raw'])
        z, t, stat = within
        if (
            old is None
            or old[1] != t
            or z.shape != old[0].shape
            or not np.array_equal(np.isfinite(z), np.isfinite(old[0]))
        ):
            raise ValueError('原值与航带平差的共同实测范围不同')
        r, c = np.where(np.isfinite(z))
        east = t.c + (c + 0.5) * t.a
        north = t.f + (r + 0.5) * t.e
        raw = metric(old[0][r, c])
        baseline = metric(z[r, c])
        final = z[r, c].astype('f8')
        adjusted = False
        for leg, sign in ((a, -1), (b, 1)):
            profile = load(HOME / leg['source'] / 'summary.json').get('cross_profile') or {}
            if not profile.get('applied'):
                continue
            if profile['target'] != leg['flight'] or profile['reference'] != m['reference']:
                raise ValueError('按日成果未使用同一基准架次')
            final += sign * profile_mm(east, north, profile) * 0.001
            adjusted = True
        after = metric(final)
        results.append(
            dict(
                date=m['date'],
                reference=a['flight'],
                second=b['flight'],
                cells=len(r),
                raw_cm=raw[0],
                within_cm=baseline[0],
                final_cm=after[0],
                raw_p95_cm=raw[1],
                final_p95_cm=after[1],
                between=adjusted,
                raw=None,
                adjusted=None,
                daily_anchor=m['reference'],
                scope='secondary',
            )
        )
    out.parent.mkdir(exist_ok=True)
    save_json(out, dict(grid_token=token, pairs=results))
    return results


def scene_details(path, m):
    legs = []
    joints = []
    along = []
    for leg in m['legs']:
        single = load(HOME / leg['folder'] / 'summary.json')
        nav = single['navigation']
        legs.append(
            dict(
                date=m['date'],
                flight=leg['flight'],
                lines=leg['lines'],
                points=leg['points'],
                fixed=nav['scan_window_fixed'],
                epochs=nav['scan_window_positions'],
                base_tie=leg['base_tie'],
                max_gap_s=nav['gnss_max_interval_s'],
                original=leg['raw'],
                adjusted=leg['folder'],
            )
        )
        if leg['source'] == leg['folder']:
            continue
        jm = load(HOME / leg['source'] / 'summary.json')
        if (jm.get('cross_profile') or {}).get('along_nodes'):
            along.append(leg['flight'])
        raw_directories = [
            Path(next(k['raw'] for k in m['legs'] if k['flight'] == v['flight'])).name for v in jm['legs']
        ]
        raw_joint = None
        raw_path = None
        for candidate in sorted((HOME / 'bundles').glob(m['date'] + '_*'), reverse=True):
            try:
                other = load(candidate / 'summary.json')
                if other.get('leveling') or [l['directory'] for l in other['legs']] != raw_directories:
                    continue
                if load(candidate / 'status.json')['state'] != 'completed':
                    continue
                if load(candidate / 'point_check.json')['state'] != 'passed':
                    continue
                raw_joint = other
                raw_path = candidate.relative_to(HOME).as_posix()
                break
            except (OSError, ValueError, KeyError):
                continue
        metric = lambda d, k: round(d[k] * 100, 4) if d and d.get(k) != None else None
        a = raw_joint['cross'] if raw_joint else None
        b = jm.get('cross_before')
        c = jm['cross']
        joints.append(
            dict(
                date=m['date'],
                reference=m['reference'],
                second=leg['flight'],
                cells=c['cells'],
                raw_cm=metric(a, 'median_abs_m'),
                within_cm=metric(b, 'median_abs_m'),
                final_cm=metric(c, 'median_abs_m'),
                raw_p95_cm=metric(a, 'p95_abs_m'),
                final_p95_cm=metric(c, 'p95_abs_m'),
                between=leg['cross_adjusted'],
                raw=raw_path,
                adjusted=leg['source'],
                daily_anchor=m['reference'],
                scope='anchor',
            )
        )
    joints.extend(secondary_pairs(path, m))
    colour = m['request']['color']
    kind = colour['kind']
    image = None
    if kind in (2, 3):
        md = load(Path(colour['supplement' if kind == 3 else 'scene']['input'][1]['path']))
        image = dict(frames=md['frames'], dates=md['tie_dates'], median_px=md['median_px'])
    return dict(
        id=path.name,
        date=m['date'],
        extent=m['extent'],
        raw=m['input_points'],
        anchor=m['reference'],
        legs=legs,
        joints=joints,
        along=along,
        las=m['las'],
        control=latest_check(path, m),
        terrain=m['terrain'],
        contours=m['contours'],
        lines=len(m['measured']['strips']),
        measured=m['measured']['area_m2'],
        selected=m['measured']['selected'],
        files=m['files'],
        colour=kind,
        photo=image,
        done=m['completed'],
    )


def aggregate(items):
    rows = []
    for v in items:
        las = v['las']
        t = v['terrain']
        c = las['classes']
        rows.append(
            dict(
                day=v['date'],
                reference=v['anchor'],
                flights=len(v['legs']),
                strips=v['lines'],
                positions=sum(a['epochs'] for a in v['legs']),
                fixed=sum(a['fixed'] for a in v['legs']),
                raw_points=v['raw'],
                area_m2=v['measured'],
                primary=las['selected'],
                isolated=las['isolated'],
                classified=las['points'],
                ground=c['2'],
                low=c['3'],
                medium=c['4'],
                high=c['5'],
                structures=c['6'],
                uncertain=c['1'],
                colour=las['rgb_valid'],
                colour_percent=round(las['rgb_valid'] * 100 / las['points'], 3),
                dom_points=las.get('rgb_sources', {}).get('1', las['rgb_valid'] if v['colour'] == 1 else 0),
                ms_points=las.get('rgb_sources', {}).get('2', las['rgb_valid'] if v['colour'] == 2 else 0),
                dem_measured=t['measured_cells'],
                dem_tin=t['interpolated'],
                dem_missing=t['missing'],
                contours=v['contours']['lines'],
                checkpoints=v['control']['used'],
                folder=v['id'],
            )
        )
    return rows
