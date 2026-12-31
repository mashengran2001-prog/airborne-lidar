"""One processing job from the selected flights to the delivered folder."""

import hashlib
import json
import shutil
from pathlib import Path

import combine
import field_build as fb
import field_smart as smart
import field_sources as source
import lidar
import reuse
import space
import survey
from delivery import deliver
from laser import estimate_returns
from runtime_portable import HOME, KNOWN, PROFILE, PROJECT
from seam_refine import refined_measure
from store import clean, load, stamp
from winapi import single_instance

RELEASED = Path(PROFILE['delivery_records']) if PROFILE.get('delivery_records') else HOME / 'released'
SEAM_METHOD = '117b4f26ab92059cf000430cfa3ef69ab337a9c39064d98cbb6da26371795f8a'


def require(ok, message):
    if not ok:
        raise ValueError(message)


class Engine:
    """Folders for intermediate results of this program. Older results in `HOME` are only read."""

    def __init__(self, base):
        self.base = base
        self.runs = base / 'runs'
        self.bundles = base / 'bundles'
        self.first_pass = base / 'baseline'
        self.products = base / 'smoothed'
        self.exports = base / 'SmartPointCloud'
        self.imagery = base / 'ortho'
        for folder in (self.runs, self.bundles):
            folder.mkdir(parents=True, exist_ok=True)

    def sweep(self):
        """Remove leftovers of jobs that were killed or cut off by a power failure.

        Only one job runs at a time, so nothing else can be using these folders.
        """
        for pattern in ('.preparing_*', '.writing_*'):
            for parent in (self.first_pass, self.products, self.exports):
                for folder in parent.glob(pattern):
                    shutil.rmtree(folder, ignore_errors=True)
        for parent in (self.runs, self.bundles):
            for folder in parent.iterdir():
                if folder.is_dir() and load(folder / 'status.json', {}).get('state') != 'completed':
                    shutil.rmtree(folder, ignore_errors=True)
        # Version 1.0 kept temporary grids of finished products here.
        for name in ('cache', 'refined_cache'):
            shutil.rmtree(self.base / name, ignore_errors=True)

    def make_room(self, needed, days, log):
        """Delete the oldest intermediate results of other days until `needed` bytes are free.

        They only save time when the same flights are processed again. Delivered results are complete copies.
        """
        if space.free(self.base) >= needed:
            return
        kept = (self.runs, self.bundles, self.first_pass, self.products, self.exports)
        old = [
            p for parent in kept if parent.is_dir() for p in parent.iterdir() if p.is_dir() and p.name[:8] not in days
        ]
        removed = 0
        for path in sorted(old, key=lambda p: p.stat().st_mtime):
            size = space.folder_size(path)
            shutil.rmtree(path, ignore_errors=True)
            removed += size
            if space.free(self.base) >= needed:
                break
        if removed:
            log(f'已清理 {space.size_text(removed)} 较早日期的中间结果，为本次处理腾出空间')


def solved(batch, flights, engine):
    """Finished original and adjusted results of the selected flights whose inputs are unchanged."""
    if not batch.settings['reuse']:
        return {}
    device = Path(clean(batch.settings['device'])).resolve()
    full = batch.settings['mode'] == 'smooth'
    found = {name: earlier(name, stamp(f.files() + [device]), full, engine) for name, f in flights.items()}
    return {name: pair for name, pair in found.items() if pair[0]}


def check_space(batch, flights, ready, engine, root):
    """Stop before hours of computation if the results cannot fit on the drives."""
    mode, size = batch.settings['mode'], space.size_text
    returns = {name: estimate_returns([p for s in f.strips.values() for p in s]) for name, f in flights.items()}
    work, results = space.needed(returns, mode, ready)
    together = space.same_disk(engine.base, root)
    engine.make_room(work + results if together else work, {n[:8] for n in flights}, batch.log)
    batch.log(
        f'预计中间结果 {size(work)}（{space.disk(engine.base)} 可用 {size(space.free(engine.base))}），'
        f'成果 {size(results)}（{space.disk(root)} 可用 {size(space.free(root))}）'
    )
    # The estimate can be some percent too high, so a job that nearly fits may start.
    short = space.shortage(0.9 * work, 0.9 * results, engine.base, root)
    if short:
        raise OSError(short)


def originals(batch, flights, ready, engine):
    """The original and the adjusted cloud of every flight. `ready` holds those solved before."""
    log, cfg = batch.log, batch.settings
    raw = Path(clean(cfg['raw'])).resolve()
    device = Path(clean(cfg['device'])).resolve()
    full = cfg['mode'] == 'smooth'
    size = {name: sum(p.stat().st_size for paths in f.strips.values() for p in paths) for name, f in flights.items()}
    whole, before = sum(size.values()), 0
    items = {}
    for idx, (name, flight) in enumerate(sorted(flights.items())):
        log(name + '  核对输入', step='solve', done=idx)
        with (
            single_instance(HOME / 'state' / (name + '.lock')) as locked,
            log.span(before / whole, (before + size[name]) / whole),
        ):
            require(locked, '自动接收正在处理 ' + name + '，请稍后重试')
            inputs = stamp(flight.files() + [device])
            digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
            require(digest == batch.req['selected'][name], '采集文件已改变，请重新扫描')
            first, adjusted = ready.get(name, (None, None))
            if first:
                log(name + '  复用输入一致且已核验的解算成果')
            else:
                log(name + '  从机载固定解和原始回波开始解算')
                first, adjusted = lidar.process(raw, flight, device, engine.runs, log, also_level=full)
            for flag, folder in ((False, first), (True, adjusted)):
                if folder is None:
                    continue
                m = load(folder / 'summary.json')
                source.checked(folder, m)
                require(m['flight'] == name and survey.result_is_80(m), '仅处理已确认的 80 米架次')
                items[name, flag] = (folder, m)
        before += size[name]
        log(name + '  核验通过', done=idx + 1)
    return items


def earlier(name, inputs, full, engine):
    """Finished results of the same inputs. A full job needs the adjusted cloud as well if strips overlap."""
    for runs in (HOME / 'runs', engine.runs):
        first = reuse.verified(runs, name, inputs)
        if not first:
            continue
        adjusted = None
        if full and load(first / 'summary.json').get('pairs_before'):
            adjusted = reuse.verified(runs, name, inputs, True, first.name)
            if not adjusted:
                continue
        try:
            for folder in filter(None, (first, adjusted)):
                source.checked(folder, load(folder / 'summary.json'))
        except (ValueError, OSError, KeyError):
            continue
        return first, adjusted
    return None, None


def plans_for(items, engine, log):
    """Join flights of one day where needed and describe the day products to build.

    Only pairs that a plan really uses are joined: each further flight of a day with the largest one.
    """
    joints = {}
    flights = {name for name, _ in items}
    days = sorted({name[:8] for name in flights})
    expected = 2 * max(1, len(flights) - len(days))

    def join(jobs):
        key = tuple(folder.name for folder, _ in jobs)
        if key not in joints:
            k = min(len(joints), expected - 1)
            with log.span(k / expected, (k + 1) / expected):
                done = combine.find_existing(jobs, HOME / 'bundles') or combine.combine(jobs, engine.bundles, log)
            if done:
                source.checked(done, load(done / 'summary.json'))
            joints[key] = done
        return joints[key]

    plans = [plan for day in days for plan in source.groups(day, items, join)]
    require(
        sorted(leg['flight'] for plan in plans for leg in plan['legs']) == sorted(flights), '接缝计划与所选架次不一致'
    )
    # The original clouds of the same pairs show the seams before adjustment.
    for plan in plans:
        for leg in plan['legs']:
            if leg['source'] != leg['folder']:
                pair = load(HOME / leg['source'] / 'summary.json')['legs']
                join([items[x['flight'], False] for x in pair])
    return plans, {key: folder for key, folder in joints.items() if folder}


def archived(plan):
    """Identify an existing optimized release only on an exact source-plan match."""
    day = plan['date']
    base = KNOWN / day
    path = base / 'products'
    try:
        if not fb.valid(path) or plan != load(path / 'plan.json'):
            return None
        m = load(path / 'summary.json')
        if (
            not m.get('measured', {}).get('seam_choice')
            or m['request']['method'] != seam_request(plan, [])['method']
            or m['request']['color'] != fb.inputs(plan)['color']
            or not fb.current_controls(m)
        ):
            return None
        check = load(RELEASED / (day + '.json'))
        if not check or check['state'] != 'passed' or not intact(base, check['files']):
            return None
        if any(not (PROJECT / day / 'raw' / leg['flight'][-5:] / 'report.html').is_file() for leg in plan['legs']):
            return None
        source.file_check(plan)
        return base
    except (OSError, ValueError, TypeError, KeyError):
        return None


def intact(folder, files):
    """True if every listed file still has its recorded size and modification time."""
    for name, row in files.items():
        path = folder / name
        if not path.resolve().is_relative_to(folder):
            return False
        st = path.stat()
        if st.st_size != row['bytes'] or st.st_mtime_ns != row['mtime_ns']:
            return False
    return True


def seam_request(plan, proof):
    request = fb.inputs(plan)
    request['method'] += '-boundary-choice'
    request['seams'] = dict(original=proof, code=SEAM_METHOD)
    return request


def produce(plan, engine, log):
    """First strip selection, boundary refinement, classified products and the strip export of one day."""
    source.file_check(plan)
    with log.span(0, 0.22):
        first = fb.first_pass(plan, engine.first_pass, log)
    request = seam_request(plan, stamp([first / k for k in fb.FIRST_PASS]))
    log(plan['date'] + '  优化航带交界，保留所选实测点的坐标')
    with log.span(0.22, 0.8):
        path = fb.produce(
            plan, request, lambda: refined_measure(plan, first, log), engine.products, engine.imagery, log
        )
    require(fb.valid(path, request) and load(path / 'plan.json') == plan, '优化成果未通过读取检查')
    with log.span(0.8, 1):
        proof = smart.export(path, engine.exports, log)
    return path, engine.exports / proof['name'], proof


def prior_result(batch, root):
    """An earlier delivery of exactly the same flights, method and files."""
    if not batch.settings['reuse']:
        return None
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
        # Original clouds are the same in every version. Products are only current with the current method.
        if batch.settings['mode'] == 'smooth' and manifest.get('release') != fb.RELEASE:
            continue
        try:
            if not intact(p, manifest['files']):
                continue
            products = [p / day / 'products' for day in manifest.get('groups', [])]
            for q in products:
                meta = load(q / 'summary.json')
                if (
                    not fb.current_controls(meta)
                    or meta['request']['color'] != fb.inputs(load(q / 'plan.json'))['color']
                ):
                    break
            else:
                if previous.get('index') and not Path(previous['index']).is_file():
                    continue
                return dict(previous, reused=True, message='所选架次与已完成的成果一致，直接打开原目录')
        except (OSError, TypeError, KeyError, ValueError):
            pass
    return None


def execute(batch, flights, root):
    """Run the job and return the record of its results."""
    log = batch.log
    same = prior_result(batch, root)
    if same:
        return same
    engine = Engine(batch.state / 'engine')
    engine.sweep()
    ready = solved(batch, flights, engine)
    check_space(batch, flights, ready, engine, root)
    items = originals(batch, flights, ready, engine)
    total_raw = sum(m['cloud']['points'] for (_, adjusted), (_, m) in items.items() if not adjusted)
    joints, groups = {}, []
    if batch.settings['mode'] == 'smooth':
        log('按所选架次检查同日航带重叠', step='build')
        several = len(flights) > 1
        with log.span(0, 0.4 if several else 0.02):
            plans, joints = plans_for(items, engine, log)
        start = 0.4 if several else 0.02
        for i, plan in enumerate(plans):
            previous = archived(plan) if batch.settings['reuse'] else None
            if previous:
                groups.append((plan, previous, None))
                log(plan['date'] + '  已有相同输入的接缝优化成果')
            else:
                a, b = (start + (1 - start) * k / len(plans) for k in (i, i + 1))
                with log.span(a, b):
                    groups.append((plan, None, produce(plan, engine, log)))
        if (
            groups
            and all(p for _, p, _ in groups)
            and root in (PROJECT, KNOWN)
            and all((KNOWN / k).is_file() for k in ('index.html', 'cloud.html'))
        ):
            return dict(
                folder=str(KNOWN),
                index=str(KNOWN / 'index.html'),
                cloud=str(KNOWN / 'cloud.html'),
                selected=sorted(flights),
                anchor='white_' + groups[0][0]['date'],
                reused=True,
                points=sum(load(p / 'manifest.json')['points'] for _, p, _ in groups),
                raw=total_raw,
                message='所选架次的优化版已经核验，原目录可直接查看',
            )
    log('准备写入选定的成果目录', step='export')
    return deliver(batch, root, items, groups, joints, total_raw)
