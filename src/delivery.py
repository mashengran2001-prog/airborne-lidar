"""Verified, self-contained copies in a fresh subdirectory on the selected drive."""

import hashlib
import html
import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import laspy
import numpy as np
import rasterio

import field_build as fb
import field_cloud
import field_sources as source
import field_view as fv
from field_products import write_table
from jobs import checked_output
from parallel import prefetch
from runtime_portable import HOME, KNOWN, PROFILE, UI, ZONE
from space import size_text
from store import load, now, save, stamp

BLOCK = 8 * 1024**2
# Everything that belongs to a result. Locks, temporary files and internal export notes stay behind.
SUFFIXES = set('.las .csv .out .json .png .webp .js .tif .html .dbf .shp .cpg .dxf .prj .shx'.split())


def ensure(v, msg):
    if not v:
        raise RuntimeError(msg)


def current(root):
    return {
        f.relative_to(root).as_posix(): dict(bytes=f.stat().st_size, mtime_ns=f.stat().st_mtime_ns)
        for f in root.rglob('*')
        if f.is_file()
    }


def belongs(path):
    return path.is_file() and path.name != 'smartpoint.json' and path.suffix.lower() in SUFFIXES


def visible_assets(m):
    """The same-day visible composite used for colours, with its processing note."""
    color = m['request']['color']
    if color['kind'] not in (2, 3):
        return []
    same = color.get('supplement') or color['scene']
    image = HOME / 'imagery' / (m['date'] + '_ms.tif')
    assets = [image, image.with_suffix('.json')]
    if same['date'] != m['date'] or same['input'] != stamp(assets):
        raise ValueError('对应的同日多光谱影像与成果记录不一致 ' + m['date'])
    return [(p, 'products/' + p.name) for p in assets]


class Output:
    """Copies files into the result folder. Each copy is flushed, read back and compared by SHA-256."""

    def __init__(self, root, log, total):
        self.root = root
        self.log = log
        self.total = max(1, 2 * total)
        self.done = 0
        self.files = {}
        # Hashing runs beside the disk access. One thread keeps the blocks in order.
        self.hashing = ThreadPoolExecutor(1, thread_name_prefix='lidar-hash')

    def advance(self, size):
        self.done += size
        self.log.tick(self.done / self.total)

    def blocks(self, path):
        with path.open('rb') as f:
            while block := f.read(BLOCK):
                yield block

    def digest(self, path, write=None):
        """SHA-256 of a file. With `write`, every block is also passed on while it is hashed."""
        code = hashlib.sha256()
        pending = None
        for block in prefetch(self.blocks(path)) if path.stat().st_size > BLOCK else self.blocks(path):
            if pending:
                pending.result()
            pending = self.hashing.submit(code.update, block)
            if write:
                write(block)
            self.advance(len(block))
        if pending:
            pending.result()
        return code.hexdigest()

    def file(self, src, rel, edit=None, expected=None):
        out = self.root / rel
        ensure(
            src.is_file() and src.resolve() == src and (src.is_relative_to(HOME) or src.is_relative_to(KNOWN)),
            '来源文件已变更 ' + str(src),
        )
        ensure(
            out.resolve() == out and out.is_relative_to(self.root) and not out.exists(),
            '输出文件已存在或路径异常 ' + str(out),
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        before = stamp([src])
        if before[0]['bytes'] > 1024**3:
            self.log(f"正在保存 {rel}  {size_text(before[0]['bytes'])}")
        with out.open('xb') as dst:
            if edit:
                text = edit(src.read_text(encoding='utf-8-sig')).encode('utf8')
                dst.write(text)
                code = hashlib.sha256(text).hexdigest()
                self.advance(before[0]['bytes'])
            else:
                code = self.digest(src, dst.write)
            dst.flush()
            os.fsync(dst.fileno())
        ensure(before == stamp([src]) and self.digest(out) == code, '文件回读校验失败 ' + str(out))
        if expected:
            ensure(expected == code, '存档记录与当前文件不一致 ' + str(src))
        self.files[Path(rel).as_posix()] = dict(bytes=out.stat().st_size, sha256=code)

    def tree(self, folder, rel, edit=None, hashes=None):
        for p in sorted(folder.rglob('*')):
            if belongs(p):
                key = p.relative_to(folder)
                expected = (hashes or {}).get(key.as_posix(), {}).get('sha256')
                self.file(p, Path(rel) / key, edit if p.name == 'report.html' else None, expected)


def install_originals(writer, items, base, names):
    mapping = {}
    for (name, is_adj), (path, m) in sorted(items.items()):
        if name not in names:
            continue
        role = 'adjusted' if is_adj else 'raw'
        ref = role + '/' + name[-5:]
        writer.log(name + ('  保存平差结果' if is_adj else '  保存原值和解算轨迹'))
        source.checked(path, m)

        def link(s, name=name):
            return s.replace(
                'a.href="../"+encodeURIComponent(m.raw_directory)+"/report.html";',
                'a.href="../../raw/' + name[-5:] + '/report.html";',
            )

        writer.tree(path, base / ref, link if is_adj else None)
        mapping[path.relative_to(HOME).as_posix()] = ref
        with laspy.open(writer.root / base / ref / 'mosaic.las') as f:
            ensure(f.header.point_count == m['cloud']['points'], '原值或平差版 LAS 点数不正确')
    return mapping


def install_joint(writer, base, joint, mapping):
    pair = joint['reference'][-5:] + '_' + joint['second'][-5:]
    for role in ('raw', 'adjusted'):
        if not joint.get(role):
            continue
        src = HOME / joint[role]
        prefix = 'combined/' + pair + '_' + role

        def rewrite(text):
            for name, rel in mapping.items():
                text = text.replace('../../runs/' + Path(name).name + '/', '../../' + rel + '/')
            return text

        writer.tree(src, base / prefix, rewrite)
        joint[role] = base.as_posix() + '/' + prefix


def first_line(product, trial):
    # The legacy field page assumes a full-site flight. Partial sorties can have
    # an empty bounding-box centre. Pick a continuous run in measured ground.
    with rasterio.open(product / 'dem_source.tif') as ds:
        support = ds.read(1) == 1
        chosen = PROFILE.get('profile_line', [])
        if (
            trial
            and len(chosen) == 2
            and all(
                0 <= r < ds.height and 0 <= c < ds.width and support[r, c] for r, c in [ds.index(*p) for p in chosen]
            )
        ):
            return chosen
        best = 0
        line = None
        for r in range(ds.height):
            ends = np.flatnonzero(np.diff(np.r_[False, support[r], False]))
            if not len(ends):
                continue
            lens = ends[1::2] - ends[::2]
            j = int(np.argmax(lens))
            width = int(lens[j])
            if width > best and width > 1:
                best = width
                c = int(ends[2 * j])
                line = [list(ds.xy(r, c)), list(ds.xy(r, c + width - 1))]
        return line


def update_control_report(writer, folder, meta, control):
    """Refresh only the staged report when checkpoints changed after this DEM was built."""
    if control.get('input', []) == meta['checkpoints'].get('input', []):
        return

    def record(path):
        writer.files[path.relative_to(writer.root).as_posix()] = dict(
            bytes=path.stat().st_size, sha256=writer.digest(path)
        )

    table = folder / 'checkpoints.csv'
    if control.get('table'):
        shutil.copyfile(folder / control['table'], table)
        control['table'] = table.name
        meta['files'][table.name] = table.stat().st_size
        record(table)
    else:
        table.unlink(missing_ok=True)
        writer.files.pop(table.relative_to(writer.root).as_posix(), None)
        meta['files'].pop(table.name, None)
    meta['checkpoints'] = {k: v for k, v in control.items() if k != 'table'}
    summary = folder / 'summary.json'
    save(summary, meta)
    record(summary)
    ensure(fb.current_controls(meta) and fb.valid(folder), '检查点记录在保存时已改变，请重试')


def install_product(writer, base, plan, prior, ready, items, joints):
    names = {v['flight'] for v in plan['legs']}
    day = plan['date']
    if prior:
        manifest = load(prior / 'manifest.json')
        product = prior / 'products'
        hashes = manifest['files']
        for sub in ['products', 'SmartPointCloud', 'preview']:
            worker_hash = {k.split('/', 1)[1]: v for k, v in hashes.items() if k.startswith(sub + '/')}
            if (prior / sub).is_dir():
                writer.tree(prior / sub, base / sub, hashes=worker_hash)
        subs = sorted((prior / 'preview').glob('*.las'))
        preview = 'preview/' + subs[0].name if subs else None
        count = manifest['strips']
    else:
        product, spc, proof = ready
        meta = load(product / 'summary.json')
        writer.log(day + '  保存分类点云与智点云分带')
        field_cloud.ensure_cloud(product, meta, writer.log)
        preview = proof['detail']
        count = proof['strips']
        writer.tree(product, base / 'products')
        for src, rel in visible_assets(meta):
            writer.file(src, base / rel)
        for rel in proof['files']:
            kind = 'SmartPointCloud' if rel.startswith('strips/') else 'preview'
            writer.file(spc / rel, base / kind / Path(rel).name)
    folder = writer.root / base / 'products'
    ensure(fb.valid(folder), '输出日成果不完整')
    meta = load(folder / 'summary.json')
    samples = load(folder / 'view/cloud/samples.json')
    ensure(meta['las']['points'] == samples['input_points'] == samples['samples']['all']['total'], '三维预览来源错误')
    entry = fv.scene_details(folder, meta, joints)
    update_control_report(writer, folder, meta, entry['control'])
    sid = samples['samples']['all']['id']
    with (folder / 'view/profile.js').open('rb') as file:
        header = file.read(200)
    ensure(header.startswith(('window.fieldSection(' + json.dumps(sid) + ',').encode('ascii')), '剖面预览与日期不匹配')
    if (entry.get('control') or {}).get('table'):
        tab = folder / entry['control']['table']
        ensure(tab.is_file(), '未找到对应的检查点记录')
    entry.update(
        id=sid,
        dir=base.as_posix() + '/products',
        hasCloud=True,
        rain='rain' in samples['samples'],
        spc=dict(
            strips=base.as_posix() + '/SmartPointCloud/',
            n=count,
            preview=base.as_posix() + '/' + preview if preview else None,
        ),
    )
    entry['trialBounds'] = list(ZONE)
    entry['firstLine'] = first_line(folder, entry['rain'])
    paths = sorted((folder.parent / 'SmartPointCloud').glob('*.las'))
    total = 0
    for path in paths:
        with laspy.open(path) as f:
            h = f.header
            ensure(
                str(h.version) == '1.2'
                and h.point_format.id == 3
                and path.stat().st_size < 2**31
                and h.parse_crs().to_epsg() == 4547,
                '智点云格式检查失败',
            )
            total += h.point_count
    ensure(len(paths) == count and total == meta['las']['points'], '智点云分带点数与主文件不符')
    mapping = install_originals(writer, items, base, names)
    for leg in entry['legs']:
        for k in ('original', 'adjusted'):
            leg[k] = base.as_posix() + '/' + mapping[leg[k]]
    for pair in entry['joints']:
        if pair.get('adjusted'):
            install_joint(writer, base, pair, mapping)
    files = {k.split('/', 1)[1]: v for k, v in writer.files.items() if k.startswith(base.as_posix() + '/')}
    save(
        writer.root / base / 'manifest.json',
        dict(
            date=day,
            flights=sorted(names),
            strips=count,
            points=total,
            raw_points=plan['points'],
            files=files,
            preview=samples['samples'].get('rain', {}).get('total', 0),
        ),
    )
    source.file_check(plan)
    return entry


def encode(z):
    return json.dumps(z, separators=(',', ':'), ensure_ascii=False, allow_nan=False).replace('<', '\\u003c')


def pages(dest, items):
    stats = fv.aggregate(items)
    ensure(len({e['id'] for e in items}) == len(items), '重复的场景编号')
    for s, entry in zip(stats, items):
        s['folder'] = entry['dir'].split('/')[0]
    pairs = [p for v in items for p in v['joints']]
    for name, rows in [('days', stats), ('flights', [l for v in items for l in v['legs']]), ('joints', pairs)]:
        if rows:
            write_table(dest / (name + '.csv'), rows)
    main = (UI / 'field_view.html').read_text(encoding='utf8')
    main = main.replace(
        '__LOCAL_RESULTS__', encode(dict(scenes=items, relief=fv.TERRAIN, height=fv.HAG, classes=fv.CLASS))
    )
    rows = [
        dict(
            id=v['id'],
            dir=v['dir'],
            label=v['date'][:4]
            + '-'
            + v['date'][4:6]
            + '-'
            + v['date'][6:]
            + '  '
            + ' / '.join(l['flight'][-5:] for l in v['legs']),
            kind=v['colour'],
            rain=v['rain'],
        )
        for v in items
    ]
    cloud = (UI / 'field_cloud.html').read_text(encoding='utf8')
    cloud = cloud.replace('__CATALOG__', encode(dict(rows=rows, classes=fv.CLASS, relief=fv.TERRAIN, height=fv.HAG)))
    (dest / 'cloud.html').write_text(cloud, encoding='utf8')
    (dest / 'index.html').write_text(main, encoding='utf8')
    save(dest / 'current.json', dict(updated=now(), groups=stats, joints=pairs))
    guide = [
        '80 米机载激光雷达  ·  接缝优化版',
        '',
        '打开 cloud.html 查看三维点云，index.html 查看地形、分类和剖面。网页按点云抽样显示。',
        '',
        '智点云导入',
        '同一日期的 SmartPointCloud 目录内全选 LAS 1.2 文件。若有 preview 小样，只单独导入查看，避免重复。',
        '',
        '各日期的 products/ 常用文件',
        'classified.las 是 LAS 1.4 分类主文件。ground.las、vegetation.las 和 structures.las 是其中的分类子集。',
        'dem.tif 为地面高程，dsm.tif 为表面高程，height.tif 为离地高度。采用 EPSG 4547、椭球高，单位米。',
        'raw/ 中的 mosaic.las 保留重叠回波，adjusted/ 中有对应的航带平差结果。',
        '',
    ]
    for s in stats:
        guide.append(f"{s['folder']}   {s['flights']} 架次   {s['strips']} 条航带   {s['classified']:,} 点")
    (dest / '导入说明.txt').write_text('\n'.join(guide) + '\n', encoding='utf-8-sig')


def raw_page(dest, items):
    refs = []
    for (nm, adjusted), (p, m) in sorted(items.items()):
        if adjusted:
            continue
        sub = nm[:8] + '/raw/' + nm[-5:]
        refs.append(
            f'<tr><td>{html.escape(nm)}</td><td>{len(m["strips"])}</td><td>{m["cloud"]["points"]:,}</td><td><a href="{sub}/report.html">查看点云</a></td><td><a href="{sub}/mosaic.las">完整 LAS</a></td></tr>'
        )
    body = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>原值点云</title>
<style>body{margin:6% auto;width:min(90%,980px);font:16px/1.7 "Microsoft YaHei UI";color:#162e37;background:#f5f7f9}table{width:100%;background:white;border-collapse:collapse}th,td{text-align:left;padding:16px 20px;border-bottom:1px solid #dce5e6}a{color:#08675d}p{color:#526a73}</style>
<h1>机载激光雷达 · 原值点云</h1><p>保留重叠航带回波，坐标为 EPSG 4547，高程为椭球高。</p>
<table><tr><th>架次</th><th>航带</th><th>点数</th><th>报告</th><th>下载</th></tr>'''
    (dest / 'index.html').write_text(body + ''.join(refs) + '</table></html>', encoding='utf8')
    save(dest / 'current.json', dict(updated=now(), raw=True, flights=[n for n, a in items if not a]))


def required_bytes(items, groups, joints):
    """Exact size of all files that will be copied. A full day can exceed 50 GB."""
    roots = {p for p, _ in items.values()}
    roots.update(joints.values())
    assets = set()
    for _, prior, ready in groups:
        if prior:
            roots.add(prior)
        else:
            product, export, _ = ready
            roots.update((product, export))
            assets.update(p for p, _ in visible_assets(load(product / 'summary.json')))
    for folder in roots:
        assets.update(p for p in folder.rglob('*') if belongs(p))
    return sum(p.stat().st_size for p in assets)


def deliver(batch, root, items, groups, joints, total_raw):
    """Copy all results of one job to `root` and return the record shown in the task list."""
    log = batch.log
    ensure(checked_output(batch.settings) == root, '成果盘或路径已改变')
    root.mkdir(parents=True, exist_ok=True)
    ensure(root.resolve() == root, '成果位置已变化')
    for _, prior, ready in groups:
        if ready:
            product = ready[0]
            with log.span(0, 0.12):
                fv.make_assets(product, load(product / 'summary.json'), log)
    required = required_bytes(items, groups, joints)
    free = shutil.disk_usage(root).free
    if free < required:
        raise OSError(
            f'成果盘空间不足，需要 {size_text(required)}，可用 {size_text(free)}。'
            '请清理空间或另选成果目录后重试，已完成的计算会直接复用'
        )
    name = '点云_' + batch.folder.name
    target = root / name
    folder = root / ('.' + name + '.writing')
    ensure(
        not target.exists() and not folder.exists() and not folder.is_symlink() and not folder.is_junction(),
        '有其他同名任务，请重新提交',
    )
    log(f'写入 {size_text(required)} 到 {target}，成果盘可用 {size_text(free)}', destination=str(target))
    folder.mkdir()
    try:
        ensure(folder.resolve() == folder, '成果目录不可用')
        with log.span(0.12, 1):
            entries, used, count, cloud, copied = install(folder, log, required, items, groups, joints, total_raw)
        log('核对输出目录、点数和文件清单', step='check')
        for p, m in items.values():
            source.checked(p, m)
        ensure((folder / cloud).is_file() and (folder / 'index.html').is_file(), '缺少查看页')
        ensure(checked_output(batch.settings) == root and folder.resolve() == folder, '输出位置被占用或改变')
        files = current(folder)
        ensure(all(files[k]['bytes'] == v['bytes'] for k, v in copied.items()), '文件大小发生变化')
        for k, v in copied.items():
            files[k]['sha256'] = v['sha256']
        # Later jobs recognise this result by its flights, its method and the unchanged files.
        manifest = dict(finished=now(), release=fb.RELEASE, selected=batch.req['selected'], groups=sorted(used))
        save(folder / '完成记录.json', dict(manifest, points=count, raw=total_raw, files=files))
        ensure(not target.exists(), '输出位置被占用或改变')
        folder.rename(target)
    except BaseException:
        # The checked originals stay in the workspace, so a half-written copy has no value.
        shutil.rmtree(folder, ignore_errors=True)
        raise
    ensure((target / '完成记录.json').is_file() and (target / cloud).is_file(), '最终目录核验失败')
    return dict(
        folder=str(target),
        index=str(target / 'index.html'),
        cloud=str(target / cloud),
        selected=sorted(batch.req['selected']),
        raw=total_raw,
        points=count,
        reused=False,
        anchor=entries[0]['id'] if entries else '',
        facts=facts(items, entries, count, total_raw, required),
        message=f'已通过回读核验，保存 {count:,} 个点',
    )


def install(folder, log, required, items, groups, joints, total_raw):
    """Copy the files and write the pages.

    Returns the page entries, day folders, number of points, the page to open first and the copied files.
    """
    writer = Output(folder, log, required)
    try:
        if not groups:
            for date in sorted({n[:8] for n, _ in items}):
                install_originals(writer, items, Path(date), {n for n, _ in items if n.startswith(date)})
            raw_page(folder, items)
            first = next(n for n, a in items if not a)
            single = first[:8] + '/raw/' + first[-5:] + '/report.html'
            return [], set(), total_raw, single if len(items) == 1 else 'index.html', writer.files
        entries, used = [], set()
        for plan, prior, ready in groups:
            key = plan['date']
            if key in used:
                key += '_' + plan['reference'][-5:]
            ensure(key not in used, '同一测区存在同名架次')
            used.add(key)
            entries.append(install_product(writer, Path(key), plan, prior, ready, items, joints))
        pages(folder, entries)
        return entries, used, sum(e['las']['points'] for e in entries), 'cloud.html', writer.files
    finally:
        writer.hashing.shutdown()


def facts(items, entries, count, total_raw, size):
    """Key figures for the task page."""
    originals = [m for (_, adjusted), (_, m) in items.items() if not adjusted]
    rows = [
        ('架次', str(len(originals))),
        ('航带', str(sum(len(m['strips']) for m in originals))),
        ('解算原值', f'{total_raw:,} 点'),
    ]
    if entries:
        rows.append(('去重后', f'{count:,} 点'))
        rows.append(('实测面积', f"{sum(e['measured'] for e in entries) / 1e4:,.2f} 公顷"))
        rows.append(('地面点', f"{sum(e['las']['classes']['2'] for e in entries):,}"))
        pairs = [p for e in entries for p in e['joints'] if p.get('within_cm') is not None]
        if pairs:
            worst = max(pairs, key=lambda p: p['final_cm'])
            rows.append(('跨架次高差中位数', f"{worst['within_cm']:.1f} → {worst['final_cm']:.1f} 厘米"))
    rows.append(('成果大小', size_text(size)))
    return rows
