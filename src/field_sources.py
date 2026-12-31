"""Select one copy of each adjusted flight. Combine only compatible, checked sources."""

import datetime
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import laspy
import numpy as np
import pyproj
from scipy.spatial import cKDTree

from combine import sites_compatible
from lidar import settings
from parallel import prefetch, threads
from runtime_portable import HOME
from store import read, stamp


def clock():
    return datetime.datetime.now().isoformat(timespec='seconds')


def relative(p):
    return Path(p).relative_to(HOME).as_posix()


def checked(p, m):
    if read(p / 'status.json')['state'] != 'completed':
        raise ValueError('尚未完成 ' + str(p))
    if any((p / f).stat().st_size != n for f, n in m['verified_outputs'].items()):
        raise ValueError('成果大小已改变 ' + str(p))
    if m.get('leveling') or m.get('legs'):
        proof = read(p / 'point_check.json')
        if proof['state'] != 'passed' or proof['points'] != m['cloud']['points']:
            raise ValueError('缺少逐点核对记录 ' + str(p))
    if m['inputs'] != stamp([Path(x['path']) for x in m['inputs']]):
        raise ValueError('输入已经改变 ' + str(p))


def clean_inputs(day, results):
    """The adjusted result of every flight of one day, or the original one if it has no overlaps."""
    items = []
    for (name, is_adj), (folder, m) in sorted(results.items()):
        if is_adj or name[:8] != day:
            continue
        if m['settings'] != settings() or m['epsg'] != 4547:
            continue
        if m.get('pairs_before'):
            adj = results.get((name, True))
            if not adj or adj[1].get('raw_directory') != folder.name or adj[1]['settings'] != settings(leveling=True):
                raise ValueError('未找到与解算原值配对的现行平差版 ' + name)
            checked(folder, m)
            folder, m = adj
        checked(folder, m)
        items.append((folder, m))
    return items


def groups(day, results, find_joint):
    """Use each daily flight once. The largest common footprint supplies the vertical reference.

    `results` maps (flight, adjusted) to (folder, record). `find_joint(jobs)` returns the folder in
    which two flights are joined, or None if they have no common measured cells.
    """
    pool = clean_inputs(day, results)
    result = []
    while pool:
        anchor = max(pool, key=lambda i: i[1]['grid']['area_m2'])
        pool.remove(anchor)
        group = [(anchor, None)]
        for item in list(pool):
            jobs = sorted((anchor, item), key=lambda x: x[1]['flight'])
            if not sites_compatible(jobs[0][1], jobs[1][1]):
                continue
            folder = find_joint(jobs)
            if not folder:
                continue
            joint = read(folder / 'summary.json')
            checked(folder, joint)
            profile = joint.get('cross_profile', {})
            if profile.get('applied') and (
                profile['reference'] != anchor[1]['flight'] or profile['target'] != item[1]['flight']
            ):
                continue
            pool.remove(item)
            group.append((item, (folder, joint)))
        result.append(_plan(day, anchor, group))
    return result


def _plan(day, anchor, group):
    ins = []
    legs = []
    parts = []
    ext = []
    sensors = set()
    for (folder, m), joint in sorted(group, key=lambda x: x[0][1]['flight']):
        name = m['flight']
        ext.append(m['grid']['extent'])
        sensors.add(m['sensor'])
        base = folder if joint is None else joint[0]
        source = m if joint is None else joint[1]
        cursor = 0
        kept = 0
        track = folder / 'trajectory.out'
        combined = base / 'mosaic.las'
        ins += [combined, base / 'summary.json', track, folder / 'summary.json']
        if (base / 'point_check.json').exists():
            ins.append(base / 'point_check.json')
        for line in source['strips']:
            if line.get('flight', name) == name:
                no = int(line.get('original_strip', line['strip']))
                parts.append(
                    dict(
                        line=len(parts) + 1,
                        flight=name,
                        strip=no,
                        start=cursor,
                        points=line['points'],
                        src_id=line['strip'],
                        source=relative(combined),
                        trajectory=relative(track),
                        first=line['first_s'],
                        last=line['last_s'],
                        files=line['files'],
                    )
                )
                kept += line['points']
            cursor += line['points']
        if kept != m['cloud']['points'] or cursor != source['cloud']['points']:
            raise RuntimeError('来源表与点云长度不符')
        legs.append(
            dict(
                flight=name,
                points=kept,
                lines=len(m['strips']),
                folder=relative(folder),
                source=relative(base),
                raw=relative(folder.parent / m['raw_directory']) if m.get('raw_directory') else relative(folder),
                site=m['site'],
                base_tie=m['navigation']['base_tie']['applied'],
                cross_adjusted=bool(joint and source.get('cross_profile', {}).get('applied')),
                cross=source.get('cross'),
                raw_source_count=len(m['inputs']),
            )
        )
    if len(sensors) != 1 or len(parts) > 65535:
        raise ValueError('不兼容的传感器或航带数量')
    ext = np.array(ext)
    xmin, ymin = np.floor(ext[:, :2].min(0)).astype(int)
    xmax, ymax = np.ceil(ext[:, 2:].max(0)).astype(int)
    nx = int((xmax - xmin) * 4)
    ny = int((ymax - ymin) * 4)
    if nx * ny > 1_000_000_000:
        raise ValueError('测区需分幅处理')
    return dict(
        date=day,
        reference=anchor[1]['flight'],
        epsg=4547,
        cell_m=0.25,
        legs=legs,
        parts=parts,
        sensor=sensors.pop(),
        extent=[int(xmin), int(ymin), int(xmax), int(ymax)],
        shape=[ny, nx],
        points=sum(p['points'] for p in parts),
        inputs=stamp(list(dict.fromkeys(ins))),
    )


def file_check(plan):
    if plan['inputs'] != stamp([Path(x['path']) for x in plan['inputs']]):
        raise ValueError('当前处理期间输入成果发生变化')


def grid_token(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:18]


class Surface:
    """South-to-north grid internally. File rows are reversed exactly once at export."""

    def __init__(self, plan):
        self.plan = plan
        self.ny, self.nx = plan['shape']
        self.x0, self.y0, self.x1, self.y1 = plan['extent']
        self.half = (self.ny // 2, self.nx // 2)
        self.shape = (self.ny, self.nx)
        self.off = np.array([self.x0, self.y0, 1000.0], dtype='f8')
        self._sources = {}
        self._tracks = {}

    def _point_layout(self, part):
        path = HOME / part['source']
        if path not in self._sources:
            with laspy.open(path) as src:
                hdr = src.header
                if hdr.point_format.id != 6 or not np.all(hdr.scales == 0.001) or hdr.parse_crs().to_epsg() != 4547:
                    raise ValueError('需要毫米刻度的 LAS 6')
                if hdr.global_encoding.value & 1:
                    raise ValueError('需要 GPS 周秒')
                delta = (hdr.offsets - self.off) * 1000
                if not np.allclose(delta, np.rint(delta), rtol=0, atol=0.00001):
                    raise ValueError('存储偏移无法整毫米换算')
                if np.max(np.abs((np.array([hdr.mins, hdr.maxs]) - self.off) * 1000)) >= 2**31:
                    raise OverflowError('LAS坐标范围')
                self._sources[path] = (
                    hdr.point_format.dtype(),
                    int(hdr.offset_to_point_data),
                    int(hdr.point_count),
                    np.rint(delta).astype('i4'),
                )
        return self._sources[path]

    def chunks(self, part, step=1000000):
        """Yield records with X, Y and Z relative to this grid. Disk access runs ahead in a second thread."""
        return prefetch(self._chunks(part, step))

    def _chunks(self, part, step):
        dtype, offset, total, shift = self._point_layout(part)
        first = part['start']
        left = part['points']
        if first < 0 or left < 0 or first + left > total:
            raise ValueError('LAS 长度不足')
        # Read a whole pulse block sequentially before visiting its individual fields.
        with (HOME / part['source']).open('rb') as src:
            src.seek(offset + first * dtype.itemsize)
            while left:
                count = min(left, step)
                ar = np.fromfile(src, dtype=dtype, count=count)
                if len(ar) != count:
                    raise EOFError('航带读取不全')
                if (ar['point_source_id'] != part['src_id']).any():
                    raise ValueError('航带号与来源表不符')
                if ar['gps_time'][0] < part['first'] - 0.001 or ar['gps_time'][-1] > part['last'] + 0.001:
                    raise ValueError('点云时间与轨迹不符')
                yield ar, ar['X'] + shift[0], ar['Y'] + shift[1], ar['Z'] + shift[2]
                left -= count

    def primary_index(self, x, y):
        return (y // 250) * self.nx + (x // 250)

    def half_index(self, x, y):
        return (y // 500) * (self.nx // 2) + (x // 500)

    def track(self, part):
        key = part['trajectory']
        if key not in self._tracks:
            tr = np.memmap(HOME / key, mode='r', dtype='<f8').reshape(-1, 17)
            self._tracks[key] = tr
        tr = self._tracks[key]
        lo, hi = np.searchsorted(tr[:, 0], [part['first'], part['last']])
        section = tr[max(lo - 1, 0) : hi + 1]
        if len(section) < 2 or section[0, 0] > part['first'] or section[-1, 0] < part['last']:
            raise ValueError('轨迹未覆盖航带')
        xy = pyproj.Transformer.from_crs(4326, 4547, always_xy=True).transform(
            section[:, 2], section[:, 1], radians=True
        )
        point = np.column_stack(xy) - self.off[:2]
        # Sample the curved centreline at the same spacing as the occupancy grid.
        chain = np.r_[0, np.cumsum(np.hypot(*np.diff(point, axis=0).T))]
        along = np.r_[np.arange(0, chain[-1], 0.25), chain[-1]]
        return np.column_stack([np.interp(along, chain, point[:, i]) for i in (0, 1)])

    def choose(self, log):
        owner = np.zeros(self.nx * self.ny, 'u2')
        cover = np.zeros_like(owner)
        last = np.zeros_like(owner)
        best = np.full(len(owner), np.inf, 'f4')
        stats = []
        for part in self.plan['parts']:
            line = part['line']
            for ar, x, y, z in self.chunks(part):
                good = ar['classification'] == 1
                xx = x[good]
                yy = y[good]
                if np.any((xx < 0) | (yy < 0) | (xx >= self.nx * 250) | (yy >= self.ny * 250)):
                    raise ValueError('有效点超出范围')
                last[self.primary_index(xx, yy)] = line
            indices = np.flatnonzero(last == line)
            track = self.track(part)
            tree = cKDTree(track, balanced_tree=False, compact_nodes=True)
            for k in range(0, len(indices), 500000):
                i = indices[k : k + 500000]
                qi = np.column_stack(((i % self.nx + 0.5) * 0.25, (i // self.nx + 0.5) * 0.25))
                dist = tree.query(qi, workers=threads())[0].astype('f4')
                take = dist < best[i]
                ix = i[take]
                owner[ix] = line
                best[ix] = dist[take]
                cover[i] += 1
            stats.append(dict(line=line, measured=len(indices), track_vertices=len(track)))
            log(f'按离航线的距离选带，航带 {line:04d} 实测 {len(indices):,} 格')
            log.tick(line / len(self.plan['parts']))
        n = np.bincount(owner, minlength=len(stats) + 1)
        for row in stats:
            row['owned'] = int(n[row['line']])
        assert np.array_equal(owner > 0, cover > 0) and sum(s['measured'] for s in stats) == int(cover.sum())
        return owner.reshape(self.shape), cover.reshape(self.shape), stats

    def pack(self, owner, log):
        """Cells, counts and heights of the chosen valid returns, by 0.5 m cell and then by height.

        A day can hold several hundred million returns. They are sorted in bands of rows, and each band is
        released once it is sorted, so the peak stays close to eight bytes per return.
        """
        owner = owner.ravel()
        rows, width = self.half
        step = rows // 64 + 1
        edges = (np.arange(step, rows, step, dtype='u8') * np.uint64(width)) << np.uint64(32)
        bands = [[] for _ in range(len(edges) + 1)]
        counts = []
        sign = np.uint32(0x80000000)
        for i, part in enumerate(self.plan['parts']):
            n = 0
            for ar, x, y, z in self.chunks(part):
                good = ar['classification'] == 1
                xx = x[good]
                yy = y[good]
                sel = owner[self.primary_index(xx, yy)] == part['line']
                keys = self.half_index(xx[sel], yy[sel]).astype('u8') << np.uint64(32)
                keys |= z[good][sel].view('u4') ^ sign
                keys.sort()
                cuts = np.r_[0, np.searchsorted(keys, edges), len(keys)]
                for band, first, last in zip(bands, cuts, cuts[1:]):
                    if last > first:
                        band.append(keys[first:last].copy())
                n += len(keys)
            counts.append(n)
            log.tick((i + 1) / len(self.plan['parts']))
        log(f'归集选中的回波，{sum(counts):,} 个')
        heights = np.empty(sum(counts), 'u4')
        cells, sizes, at = [], [], 0
        for i in range(len(bands)):
            if not bands[i]:
                continue
            keys = np.concatenate(bands[i])
            bands[i] = None
            keys.sort(kind='stable')  # merges the sorted pieces
            starts = np.r_[0, np.flatnonzero((keys[1:] ^ keys[:-1]) >> np.uint64(32)) + 1]
            cells.append((keys[starts] >> np.uint64(32)).astype('i4'))
            sizes.append(np.diff(np.r_[starts, len(keys)]).astype('i4'))
            heights[at : at + len(keys)] = keys.astype('u4')
            at += len(keys)
        heights ^= sign
        return np.concatenate(cells), np.concatenate(sizes), heights.view('i4'), counts


@dataclass
class Selection:
    """One strip chosen for every 25 cm cell, and its valid returns sorted by 50 cm cell and height."""

    owner: np.ndarray
    cover: np.ndarray
    ids: np.ndarray
    counts: np.ndarray
    z: np.ndarray
    record: dict


def measure(plan, log):
    """Choose strips by distance to the flight line and collect their returns."""
    file_check(plan)
    surf = Surface(plan)
    with log.span(0, 0.6):
        owner, cover, stats = surf.choose(log)
    with log.span(0.6, 1):
        ids, n, z, counts = surf.pack(owner, log)
    for i, line in enumerate(stats):
        line['selected'] = counts[i]
    support = (owner > 0).reshape(surf.half[0], 2, surf.half[1], 2).any((1, 3))
    if not np.array_equal(np.flatnonzero(support), ids) or n.sum() != len(z):
        raise RuntimeError('不完全裁切丢失覆盖')
    record = dict(
        token=grid_token(plan),
        cells=int(np.count_nonzero(owner)),
        overlap=int(np.count_nonzero(cover > 1)),
        area_m2=int(np.count_nonzero(owner)) * 0.0625,
        selected=sum(counts),
        strips=stats,
        half_cells=len(ids),
        time=clock(),
    )
    file_check(plan)
    log(f"去除重叠后保留全部 {record['cells']:,} 个实测格网，{sum(counts):,} 个有效回波")
    return Selection(owner, cover, ids, n, z, record)
