"""Windows offline batch controller. No edits to the receiver's paths or modules on disk."""

import hashlib
import json
import sys
import shutil
from pathlib import Path
from itertools import combinations
from project_ui import HOME, UI, PROJECT, KNOWN, load, save, now, checked_output

from runtime_portable import PROFILE

RELEASE = Path(PROFILE["delivery_records"]) if PROFILE.get("delivery_records") else HOME / "released"
import auto, lidar, survey, verify_joint, catalog, combine
import field_build as fb
import field_smart as smart
import field_sources as source
from seams_ui import refined_measure


def require(ok, message):
    if not ok:
        raise ValueError(message)


def originals(batch, flights, work):
    cfg = batch.settings
    raw = Path(cfg['raw'].strip().strip('"')).resolve()
    device = Path(cfg['device'].strip().strip('"')).resolve()
    full = cfg['mode'] == 'smooth'
    # This interpreter is created for one request. Only its own run directories
    # may receive new files. Leave the legacy live catalog alone.
    lidar.RUNS = work / 'runs'
    verify_joint.BASE = work
    catalog.write_catalog = lambda: None
    combine.write_catalog = lambda: None

    def selected(root, name):
        require(root == raw and name in flights, '所选架次变化')
        return {name: flights[name]}, []

    lidar.discover = selected
    items = {}
    for idx, (name, f) in enumerate(sorted(flights.items())):
        batch.update(name + '  核对输入和已验收的点云', step='solve', done=idx)
        with auto.single_instance(auto.STATE / (name + '.lock')) as locked:
            require(locked, '自动接收正在处理 ' + name + '，请稍后重试')
            inputs = lidar.stamp(f.files() + [device])
            digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
            require(digest == batch.req['selected'][name], '采集文件已改变，请重新扫描')
            first = adjusted = None
            if cfg['reuse']:
                for root in [HOME, work]:
                    auto.RUNS = root / 'runs'
                    first = auto.verified(name, inputs)
                    if not first:
                        continue
                    if full and load(first / 'summary.json').get('pairs_before'):
                        adjusted = auto.verified(name, inputs, True, first.name)
                        if not adjusted:
                            first = None
                            continue
                    try:
                        for d in (first, adjusted):
                            if d:
                                source.checked(d, load(d / 'summary.json'))
                    except (ValueError, OSError, KeyError):
                        first = adjusted = None
                        continue
                    break
            if first:
                batch.update(name + '  复用输入一致且已核验的解算成果')
            else:
                batch.update(name + '  从机载固定解和原始回波开始解算')
                auto.RUNS = work / 'runs'
                first = lidar.process(raw, name, device=device, log=batch.update, also_level=full)
                if full and load(first / 'summary.json').get('pairs_before'):
                    adjusted = auto.verified(name, inputs, True, first.name)
                    require(adjusted, '平差点云未通过配对核验')
            for flag, d in [(False, first), (True, adjusted)]:
                if d is None:
                    continue
                m = load(d / 'summary.json')
                source.checked(d, m)
                require(m['flight'] == name and survey.result_is_80(m), '仅处理已确认的 80 米架次')
                items[name, flag] = (d, m)
            batch.update(name + '  原值核验通过', done=idx + 1)
    return items


class RunPaths:
    """Resolve each already-verified source inside the read-back function."""

    def __init__(self, items):
        self.byname = {d.name: d for d, m in items.values()}

    def __truediv__(self, part):
        if part == 'runs':
            return self
        return self.byname[part]


def plans_for(items, work, log):
    verify_joint.BASE = RunPaths(items)
    combine.BUNDLES = work / 'bundles'
    combine.BUNDLES.mkdir(exist_ok=True)
    source.latest = lambda: items
    all_joints = {}
    for fi, se in combinations(sorted(items), 2):
        if fi[1] != se[1] or fi[0][:8] != se[0][:8]:
            continue
        args = [items[fi], items[se]]
        if not combine.sites_compatible(args[0][1], args[1][1]):
            continue
        combine.BUNDLES = HOME / 'bundles'
        done = combine.find_existing(args)
        combine.BUNDLES = work / 'bundles'
        if not done:
            done = combine.combine(args, log=log)
        if done:
            source.checked(done, load(done / 'summary.json'))
            all_joints[tuple(d.name for d, m in args)] = done
    source.find_existing = lambda jobs: all_joints.get(tuple(d.name for d, m in jobs))
    plans = [plan for day in sorted({nm[:8] for nm, flag in items}) for plan in source.groups(day)]
    require(
        sorted(x['flight'] for p in plans for x in p['legs']) == sorted(n for n, a in items if not a),
        '接缝计划与所选架次不一致',
    )
    return plans, all_joints


def archived(plan):
    """Identify an existing optimized release only on an exact source-plan match."""
    day = plan['date']
    base = KNOWN / day
    path = base / 'products'
    try:
        if not fb.valid(path) or plan != load(path / 'plan.json'):
            return
        m = load(path / 'summary.json')
        if not m.get('measured', {}).get('seam_choice') or m['request']['color'] != fb.inputs(plan)['color']:
            return
        check = load(RELEASE / (day + '.json'))
        if not check or check['state'] != 'passed':
            return
        if any(
            (base / k).stat().st_size != z['bytes'] or (base / k).stat().st_mtime_ns != z['mtime_ns']
            for k, z in check['files'].items()
        ):
            return
        if any(
            not (root / day / d / l['flight'][-5:] / 'report.html').is_file()
            for l in plan['legs']
            for d, root in [('raw', PROJECT)]
        ):
            return
        source.file_check(plan)
        return base
    except (OSError, ValueError, TypeError, KeyError):
        return


def produce(plan, work, log):
    day = plan['date']
    source.file_check(plan)
    fb.PRODUCTS = work / 'baseline'
    expected = fb.inputs(plan)
    original = next(
        (
            q
            for q in sorted((HOME / 'products').glob(day + '_*'), reverse=True)
            if fb.valid(q, expected) and load(q / 'plan.json') == plan
        ),
        None,
    )
    # Input plan includes the explicit runs, per-file stamps and joint source.
    original = original or fb.produce(plan, log, cache=work / 'cache')
    require(fb.valid(original, expected) and load(original / 'plan.json') == plan, '日成果与本次架次不匹配')
    base_measure = fb.measure
    base_request = fb.inputs
    proof = lidar.stamp(
        [original / k for k in ('summary.json', 'plan.json', 'cover.tif', 'owner.tif', 'dem.tif', 'dem_source.tif')]
    )
    code = '117b4f26ab92059cf000430cfa3ef69ab337a9c39064d98cbb6da26371795f8a'

    def refined_request(p):
        settings = base_request(p)
        settings['method'] += '-boundary-choice'
        settings['seams'] = dict(original=proof, code=code)
        return settings

    try:
        log(day + '  优化航带交界，保留所选实测点的坐标')
        fb.inputs = refined_request
        fb.measure = lambda p, where, notify: refined_measure(p, where, notify, original)
        fb.PRODUCTS = work / 'smoothed'
        path = fb.produce(plan, log, cache=work / 'refined_cache')
        require(fb.valid(path, refined_request(plan)) and load(path / 'plan.json') == plan, '优化成果未通过读取检查')
    finally:
        fb.inputs = base_request
        fb.measure = base_measure
    smart.BASE = work / 'SmartPointCloud'
    proof = smart.export(path, log)
    require(proof == smart.old(path), '分航带 LAS 未通过读取检查')
    return path, smart.BASE / proof['name'], proof


def prior_result(batch, root):
    if not batch.settings['reuse']:
        return
    for task in sorted(batch.folder.parent.glob('*'), reverse=True):
        if task == batch.folder:
            continue
        r = load(task / 'request.json', {})
        if r.get('selected') != batch.req['selected'] or r.get('settings', {}).get('mode') != batch.settings['mode']:
            continue
        previous = load(task / 'result.json', {})
        if not previous or not previous.get('folder'):
            continue
        p = Path(previous['folder'])
        if p.parent != root or not p.resolve().is_relative_to(root):
            continue
        manifest = load(p / '完成记录.json')
        if not manifest or manifest.get('selected') != batch.req['selected']:
            continue
        try:
            if any(
                not (p / k).resolve().is_relative_to(p)
                or (p / k).stat().st_size != row['bytes']
                or (p / k).stat().st_mtime_ns != row['mtime_ns']
                for k, row in manifest['files'].items()
            ):
                continue
            if any(
                m['request']['color'] != fb.inputs(load(p / q / 'products/plan.json'))['color']
                for q in manifest.get('groups', [])
                for m in [load(p / q / 'products/summary.json')]
            ):
                continue
            if previous.get('index') and not Path(previous['index']).is_file():
                continue
            return dict(previous, reused=True, message='所选架次与已完成的成果一致，直接打开原目录')
        except (OSError, TypeError, KeyError, ValueError):
            pass


def execute(batch, flights, root):
    reuse = prior_result(batch, root)
    if reuse:
        return reuse
    work = batch.state / 'engine'
    work.mkdir(parents=True, exist_ok=True)
    items = originals(batch, flights, work)
    total_raw = sum(x[1]['cloud']['points'] for (nm, adj), x in items.items() if not adj)
    joints = {}
    groups = []
    if batch.settings['mode'] == 'smooth':
        batch.update('按所选架次检查同日航带重叠', step='build')
        plans, joints = plans_for(items, work, batch.update)
        for plan in plans:
            previous = archived(plan) if batch.settings['reuse'] else None
            if previous:
                groups.append((plan, previous, None))
                batch.update(plan['date'] + '  已有相同输入的接缝优化成果')
            else:
                groups.append((plan, None, produce(plan, work, batch.update)))
        if (
            groups
            and all(p for g, p, _ in groups)
            and root in (PROJECT, KNOWN)
            and all((KNOWN / k).is_file() for k in ['index.html', 'cloud.html'])
        ):
            answer = dict(
                folder=str(KNOWN),
                index=str(KNOWN / 'index.html'),
                cloud=str(KNOWN / 'cloud.html'),
                selected=sorted(flights),
                anchor='white_' + groups[0][0]['date'],
                reused=True,
                points=sum(load(p / 'manifest.json')['points'] for g, p, _ in groups),
                raw=total_raw,
                message='所选架次的优化版已经核验，原目录可直接查看',
            )
            return answer
    batch.update('准备写入选定的成果目录', step='export')
    from delivery_ui import deliver

    return deliver(batch, root, items, groups, joints, total_raw)
