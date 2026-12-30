"""Build verified, immutable day products from completed and compatible ALS flights."""

from pathlib import Path
import uuid, traceback, json, hashlib, datetime, os
import numpy as np
from field_sources import (
    HOME,
    PRODUCTS,
    grid_token,
    clock,
    load,
    groups,
    Surface,
    measure,
    file_check,
    stamp,
    save_json,
)
from field_color import ColorMap, point_scene, prepare
from field_terrain import ground, decide_objects, MISSING
from field_products import write_rasters, contours, checkpoints, control_file, write_table
from field_las import write_las, readback

RELEASE = '2026.12.28-grassland-3'


def inputs(plan):
    # Keep the original request key. Independent controls can be supplied after a cloud is complete.
    return dict(method=RELEASE, grid_token=grid_token(plan), color=point_scene(plan['date']), checks=[])


def valid(path, req=None):
    try:
        m = load(path / 'summary.json')
        c = load(path / 'verification.json')
        if m.get('state') != 'completed' or (req and m['request'] != req) or c.get('state') != 'passed':
            return False
        if c['files'] != m['las']['files'] or c['selected'] != m['measured']['selected']:
            return False
        return all((path / k).stat().st_size == n for k, n in m['files'].items())
    except (OSError, ValueError, KeyError, TypeError):
        return False


def produce(plan, log=print, cache=None):
    cache = Path(cache) if cache else HOME / 'state' / 'field_cache'
    req = inputs(plan)
    key = hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()[:12]
    day = plan['date']
    ref = plan['reference'].split('_')[-1]
    base = day + '_' + ref + '_' + key
    PRODUCTS.mkdir(exist_ok=True)
    for path in sorted(PRODUCTS.glob(base + '*'), reverse=True):
        if valid(path, req):
            log('复用已回读的日成果 ' + str(path))
            return path
    dest = PRODUCTS / base
    if dest.exists():
        dest = PRODUCTS / (base + '_' + uuid.uuid4().hex[:6])
    stage = PRODUCTS / ('.preparing_' + base + '_' + uuid.uuid4().hex[:6])
    stage.mkdir()

    def say(*args):
        log(' '.join(str(v) for v in args))

    started = clock()
    state = dict(state='running', pid=os.getpid(), started=started, date=day, destination=str(dest))

    def update(step):
        state.update(step=step, updated=clock())
        save_json(stage / 'status.json', state)

    try:
        update('coverage')
        save_json(stage / 'plan.json', plan)
        say(day, '按日生成点云和地形', len(plan['legs']), '架次', plan['points'], '个输入点')
        work = cache / 'cache' / req['grid_token']
        measured = measure(plan, work, say)
        update('terrain')
        grids, stats = ground(plan, work, say)
        objs = decide_objects(plan, work, grids, say)
        write_table(
            stage / 'object_candidates.csv',
            objs,
            ['region', 'manmade', 'e', 'n', 'points', 'cells', 'median_h_m', 'plane_abs_m', 'fill'],
        )
        stats['candidate_regions'] = sum(int(a['manmade']) for a in objs)
        rasters = write_rasters(plan, work, grids, stage, say)
        lines = contours(plan, grids, stage, say)
        control = checkpoints(plan, grids, stage)
        if control['state'] != 'checked':
            say('未完成独立地面检查点检核', control['state'])
        update('colour')
        color = req['color']
        kind = color['kind']
        rgb = None if not kind else ColorMap(prepare(color['scene'], cache / 'ortho', say), Surface(plan))
        if kind == 3:
            rgb.supplement = ColorMap(prepare(color['supplement'], cache / 'ortho', say), Surface(plan))
            say('实测正射优先。仅在无色区域采样经检核的同日可见光。')
        if not rgb:
            say('无经过确认的同日配套影像，保留无色标志')
        update('point_cloud')
        las = write_las(plan, work, grids, stage, rgb, kind, say)
        update('verify')
        proof = readback(plan, work, grids, stage, rgb, kind, las, stats, say)
        if inputs(plan) != req:
            raise RuntimeError('输入资料在处理期间发生变化')
        file_check(plan)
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
            measured=measured,
            terrain=stats,
            las=las,
            contours=lines,
            rasters=rasters,
            image=(rgb.meta if rgb else None),
            checkpoints=control,
            files={p.name: p.stat().st_size for p in stage.iterdir() if p.is_file() and p.name != 'status.json'},
        )
        save_json(stage / 'summary.json', info)
        state.update(state='completed')
        update('passed')
        if not valid(stage, req):
            raise RuntimeError('成果汇总核验失败')
        stage.rename(dest)
        say('日成果通过', day, las['points'], '点', las['rgb_valid'], '有色', dest)
        return dest
    except Exception:
        state.update(state='failed', trace=traceback.format_exc(), updated=clock())
        save_json(stage / 'status.json', state)
        raise


def produce_day(day, log=print, cache=None):
    plans = groups(day)
    if not plans:
        raise ValueError('没有当前版本的已验收点云 ' + day)
    return [produce(g, log, cache) for g in plans]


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
        return load(file)
    import rasterio

    out.mkdir(exist_ok=True, parents=True)
    with rasterio.open(path / 'dem.tif') as ds:
        data = ds.read(1)[::-1]
        dem = np.where(data != ds.nodata, np.rint((data.astype('f8') - 1000) * 1000), MISSING).astype('i4')
    result = checkpoints(load(path / 'plan.json'), dict(dem=dem), out, t)
    if files != stamp([t]):
        raise RuntimeError('检查点表正在更新')
    if (out / 'checkpoints.csv').is_file():
        result['table'] = (out / 'checkpoints.csv').relative_to(path).as_posix()
    save_json(file, result)
    return result
