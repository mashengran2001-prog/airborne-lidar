"""Build verified, immutable day products from completed and compatible ALS flights."""

import hashlib
import json
import os
import shutil
import uuid

import numpy as np
import rasterio

from field_color import ColorMap, point_scene, prepare
from field_las import readback, write_las
from field_products import checkpoints, contours, control_file, write_rasters, write_table
from field_sources import Surface, clock, file_check, grid_token, measure
from field_terrain import MISSING, decide_objects, ground
from store import read, save_report, stamp

RELEASE = '2026.12.31-grassland-6'
FIRST_PASS = ('summary.json', 'plan.json', 'cover.tif', 'owner.tif', 'dem.tif', 'dem_source.tif')


def inputs(plan):
    # Keep the original request key. Independent controls can be supplied after a cloud is complete.
    return dict(method=RELEASE, grid_token=grid_token(plan), color=point_scene(plan['date']), checks=[])


def valid(path, req=None):
    try:
        m = read(path / 'summary.json')
        c = read(path / 'verification.json')
        if m.get('state') != 'completed' or (req and m['request'] != req) or c.get('state') != 'passed':
            return False
        if c['files'] != m['las']['files'] or c['selected'] != m['measured']['selected']:
            return False
        return all((path / k).stat().st_size == n for k, n in m['files'].items())
    except (OSError, ValueError, KeyError, TypeError):
        return False


def place(plan, req, products):
    """Folder name of a product, made from the day, its reference flight and its complete request."""
    key = hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()[:12]
    products.mkdir(parents=True, exist_ok=True)
    return products / '_'.join((plan['date'], plan['reference'].split('_')[-1], key))


class Stage:
    """A hidden folder that becomes the product only when complete. Removed after a failure or a cancel."""

    def __init__(self, final):
        self.final = final if not final.exists() else final.with_name(final.name + '_' + uuid.uuid4().hex[:6])
        self.path = final.with_name('.preparing_' + final.name + '_' + uuid.uuid4().hex[:6])

    def __enter__(self):
        self.path.mkdir()
        return self.path

    def __exit__(self, kind, error, trace):
        if kind is None:
            self.path.rename(self.final)
        else:
            shutil.rmtree(self.path, ignore_errors=True)


def first_pass(plan, products, log):
    """Strip selection and ground model that the boundary refinement starts from.

    Nobody uses the point clouds of this pass, so only the four grids it needs are written.
    """
    req = dict(inputs(plan), purpose='first-pass')
    final = place(plan, req, products)
    for path in sorted(products.glob(final.name + '*'), reverse=True):
        try:
            m = read(path / 'summary.json')
            if m['request'] == req and all((path / k).stat().st_size == n for k, n in m['files'].items()):
                log('复用已核对的首轮选带')
                return path
        except (OSError, ValueError, KeyError):
            continue
    log(f"{plan['date']}  选带并建立地面，{len(plan['legs'])} 架次，{plan['points']:,} 个回波")
    stage = Stage(final)
    with stage as out:
        with log.span(0, 0.6):
            selection = measure(plan, log)
        grids, _ = ground(plan, selection, log)
        write_rasters(plan, selection, grids, out, log, complete=False)
        save_report(out / 'plan.json', plan)
        file_check(plan)
        files = {k: (out / k).stat().st_size for k in FIRST_PASS if k != 'summary.json'}
        save_report(out / 'summary.json', dict(request=req, completed=clock(), measured=selection.record, files=files))
    return stage.final


def produce(plan, req, select, products, imagery, log):
    """Terrain, classes and point clouds of one day, read back completely before the folder gets its name.

    `req` identifies the inputs and methods. `select()` supplies the strip selection.
    """
    day = plan['date']
    final = place(plan, req, products)
    for path in sorted(products.glob(final.name + '*'), reverse=True):
        if valid(path, req):
            log(f'{day}  复用已核验的日成果')
            return path
    started = clock()
    color, kind = req['color'], req['color']['kind']
    stage = Stage(final)
    with stage as out:
        save_report(out / 'plan.json', plan)
        with log.span(0, 0.25):
            selection = select()
        grids, stats = ground(plan, selection, log)
        log.tick(0.33)
        objs = decide_objects(plan, selection, grids, log)
        selection.z = None
        write_table(
            out / 'object_candidates.csv',
            objs,
            [
                'region',
                'manmade',
                'e',
                'n',
                'points',
                'cells',
                'median_h_m',
                'plane_abs_m',
                'echo_abs_m',
                'fill',
            ],
        )
        stats['candidate_regions'] = sum(int(a['manmade']) for a in objs)
        rasters = write_rasters(plan, selection, grids, out, log)
        lines = contours(plan, grids, out, log)
        log.tick(0.4)
        control = checkpoints(plan, grids, out)
        if control['state'] != 'checked':
            log({'absent': '没有独立地面检查点，绝对高程精度未检核'}.get(control['state'], '独立检查点未能用于检核'))
        rgb = None if not kind else ColorMap(prepare(color['scene'], imagery, log), Surface(plan))
        if kind == 3:
            rgb.supplement = ColorMap(prepare(color['supplement'], imagery, log), Surface(plan))
            log('实测正射优先。仅在无色区域采样经检核的同日可见光。')
        if not rgb:
            log('没有同日配套影像，点云不赋色')
        with log.span(0.42, 0.7):
            las = write_las(plan, selection, grids, out, rgb, kind, log)
        with log.span(0.7, 1):
            readback(plan, selection, grids, out, rgb, kind, las, stats, log)
        if point_scene(day) != color:
            raise RuntimeError('输入资料在处理期间发生变化')
        file_check(plan)
        save_report(
            out / 'status.json',
            dict(
                state='completed',
                pid=os.getpid(),
                started=started,
                date=day,
                destination=str(stage.final),
                step='passed',
                updated=clock(),
            ),
        )
        info = dict(
            state='completed',
            started=started,
            completed=clock(),
            request=req,
            date=day,
            reference=plan['reference'],
            legs=plan['legs'],
            extent=plan['extent'],
            input_points=plan['points'],
            epsg=plan['epsg'],
            sensor=plan['sensor'],
            measured=selection.record,
            terrain=stats,
            las=las,
            contours=lines,
            rasters=rasters,
            image=(rgb.meta if rgb else None),
            checkpoints=control,
            files={p.name: p.stat().st_size for p in out.iterdir() if p.is_file() and p.name != 'status.json'},
        )
        save_report(out / 'summary.json', info)
        if not valid(out, req):
            raise RuntimeError('成果汇总核验失败')
    log(f"{day}  日成果通过，{las['points']:,} 点" + (f"，{las['rgb_valid']:,} 点有色" if kind else ''))
    return stage.final


def current_controls(m):
    """Whether the independent heights in a delivered report still match the local check file."""
    path = control_file(m['date'])
    return m['checkpoints'].get('input', []) == (stamp([path]) if path.is_file() else [])


def latest_check(path, m):
    """Recheck new independent heights against the actual delivered DEM. Never fit or rewrite the cloud."""
    t = control_file(m['date'])
    if not t.is_file():
        return dict(state='absent', file=str(t), used=0)
    files = stamp([t])
    if m['checkpoints'].get('input') == files:
        return dict(m['checkpoints'], table='checkpoints.csv' if (path / 'checkpoints.csv').exists() else None)
    tag = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()[:14]
    out = path / 'checks' / tag
    file = out / 'result.json'
    if file.is_file():
        return read(file)
    out.mkdir(exist_ok=True, parents=True)
    with rasterio.open(path / 'dem.tif') as ds:
        data = ds.read(1)[::-1]
        dem = np.where(data != ds.nodata, np.rint((data.astype('f8') - 1000) * 1000), MISSING).astype('i4')
    result = checkpoints(read(path / 'plan.json'), dict(dem=dem), out, t)
    if files != stamp([t]):
        raise RuntimeError('检查点表正在更新')
    if (out / 'checkpoints.csv').is_file():
        result['table'] = (out / 'checkpoints.csv').relative_to(path).as_posix()
    save_report(file, result)
    return result
