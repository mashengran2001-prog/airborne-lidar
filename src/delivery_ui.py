from runtime_portable import PROFILE, ZONE

"""Verified, self-contained copies in a fresh subdirectory on the selected drive."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import html
import csv
import laspy
import numpy as np
import rasterio
import field_build as fb
import field_view as fv
import field_cloud
import field_delivery as fd
import field_sources as source
from field_products import write_table
from project_ui import HOME, UI, PROJECT, KNOWN, now, load, save, checked_output


def ensure(v, msg):
    if not v:
        raise RuntimeError(msg)


def digest(path):
    with path.open('rb') as r:
        return hashlib.file_digest(r, 'sha256').hexdigest()


def current(root):
    return {
        f.relative_to(root).as_posix(): dict(bytes=f.stat().st_size, mtime_ns=f.stat().st_mtime_ns)
        for f in root.rglob('*')
        if f.is_file()
    }


class Output:
    def __init__(self, root, batch):
        self.root = root
        self.log = batch.update
        self.files = {}

    def file(self, src, rel, edit=None, expected=None):
        src = Path(src)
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
        before = source.stamp([src])
        code = hashlib.sha256()
        if before[0]['bytes'] > 1024**3:
            self.log('正在保存 ' + str(rel) + '  ' + format(before[0]['bytes'] / 1e9, '.2f') + ' GB')
        with out.open('xb') as dst:
            if edit:
                text = edit(src.read_text(encoding='utf-8-sig')).encode('utf8')
                dst.write(text)
                code.update(text)
            else:
                with src.open('rb') as inp:
                    for chunk in iter(lambda: inp.read(8 * 1024**2), b''):
                        dst.write(chunk)
                        code.update(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        ensure(before == source.stamp([src]) and digest(out) == code.hexdigest(), '文件回读校验失败 ' + str(out))
        if expected:
            ensure(expected == code.hexdigest(), '存档记录与当前文件不一致 ' + str(src))
        self.files[Path(rel).as_posix()] = dict(bytes=out.stat().st_size, sha256=code.hexdigest())

    def tree(self, folder, rel, edit=None, hashes=None):
        for p in sorted(folder.rglob('*')):
            if (
                p.is_file()
                and p.name != 'smartpoint.json'
                and p.suffix.lower()
                in {
                    '.las',
                    '.csv',
                    '.out',
                    '.json',
                    '.png',
                    '.webp',
                    '.js',
                    '.tif',
                    '.html',
                    '.dbf',
                    '.shp',
                    '.cpg',
                    '.dxf',
                    '.prj',
                    '.shx',
                }
            ):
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

        def link(s):
            return s.replace(
                'a.href="../"+encodeURIComponent(m.raw_directory)+"/report.html";',
                'a.href="../../raw/' + name[-5:] + '/report.html";',
            )

        writer.tree(path, base / ref, link if is_adj else None)
        mapping[path.relative_to(HOME).as_posix()] = ref
        with laspy.open(writer.root / base / ref / 'mosaic.las') as f:
            ensure(f.header.point_count == m['cloud']['points'], '原值或平差版 LAS 点数不正确')
    return mapping


def install_joint(writer, base, joint, joints, mapping, plan):
    raw_ids = tuple(
        Path(next(v['raw'] for v in plan['legs'] if v['flight'] == z['flight'])).name
        for z in load(HOME / joint['adjusted'] / 'summary.json')['legs']
    )
    if raw_ids in joints:
        joint['raw'] = joints[raw_ids].relative_to(HOME).as_posix()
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


def install_product(writer, base, plan, prior, ready, items, joints):
    names = {v['flight'] for v in plan['legs']}
    day = plan['date']
    writer.log(day + '  复制分类点云与智点云分带')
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
        fv.make_assets(product, meta, writer.log)
        field_cloud.ensure_cloud(product, meta, writer.log)
        preview = proof['detail']
        count = proof['strips']
        writer.tree(product, base / 'products')
        for src, rel, _ in fd.visible_assets(meta):
            writer.file(src, base / rel)
        for rel in proof['files']:
            kind = 'SmartPointCloud' if rel.startswith('strips/') else 'preview'
            writer.file(spc / rel, base / kind / Path(rel).name)
    folder = writer.root / base / 'products'
    ensure(fb.valid(folder), '输出日成果不完整')
    meta = load(folder / 'summary.json')
    samples = load(folder / 'view/cloud/samples.json')
    ensure(meta['las']['points'] == samples['input_points'] == samples['samples']['all']['total'], '三维预览来源错误')
    entry = fv.scene_details(folder, meta)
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
            install_joint(writer, base, pair, joints, mapping, plan)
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
    main = main.replace('<a href="../results.html">原值与平差点云 ↗</a>', '<a href="导入说明.txt">导入说明</a>')
    main = main.replace('<a href="../算法对照.html">历史成果对照 ↗</a>', '<a href="flights.csv">架次清单</a>')
    main = main.replace('<a href="../README.md">处理说明与输入格式</a>', '<a href="导入说明.txt">导入说明</a>')
    main = main.replace('实测格网内按航迹距离选带，', '先按航迹距离选带，再从交界处选取地面衔接更好的实测航带。')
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
    # Count actual file sizes. Full-flight exports can exceed 50 GB on one day.
    roots = {p for p, m in items.values()}
    roots.update(joints.values())
    assets = set()
    for _, prior, ready in groups:
        if prior:
            roots.add(prior)
        else:
            product, spc, proof = ready
            roots.update((product, spc))
            assets.update(p for p, _, _ in fd.visible_assets(load(product / 'summary.json')))
    for folder in roots:
        assets.update(p for p in folder.rglob('*') if p.is_file())
    return sum(p.stat().st_size for p in assets)


def deliver(batch, root, items, groups, joints, total_raw):
    ensure(checked_output(batch.settings) == root, '成果盘或路径已改变')
    root.mkdir(parents=True, exist_ok=True)
    ensure(root.resolve() == root, '成果位置已变化')
    required = required_bytes(items, groups, joints)
    free = shutil.disk_usage(root).free
    if free < required:
        raise OSError(
            f'成果盘空间不足，预计需要 {required / 1e9:.2f} GB，可用 {free / 1e9:.2f} GB。请另选成果目录，保留复用选项。'
        )
    batch.update(f'本批预计写入 {required / 1e9:.2f} GB，成果盘可用 {free / 1e9:.2f} GB')
    name = '点云_' + batch.folder.name
    target = root / name
    folder = root / ('.' + name + '.writing')
    ensure(
        not target.exists() and not folder.exists() and not folder.is_symlink() and not folder.is_junction(),
        '有其他同名任务，请重新提交',
    )
    folder.mkdir()
    ensure(folder.resolve() == folder, '成果目录不可用')
    writer = Output(folder, batch)
    batch.update('本批保存至 ' + str(target), destination=str(target), step='export')
    entries = []
    count = 0
    used = set()
    if groups:
        for plan, prior, ready in groups:
            key = plan['date']
            if key in used:
                key += '_' + plan['reference'][-5:]
            ensure(key not in used, '同一测区存在同名架次')
            used.add(key)
            item = install_product(writer, Path(key), plan, prior, ready, items, joints)
            entries.append(item)
            count += item['las']['points']
        batch.update('生成离线三维点云和地形页面', step='check')
        pages(folder, entries)
        cloud = 'cloud.html'
    else:
        for date in sorted({n[:8] for n, a in items}):
            install_originals(writer, items, Path(date), {n for n, a in items if n.startswith(date)})
        raw_page(folder, items)
        count = total_raw
        first = next(n for n, a in items if not a)
        cloud = first[:8] + '/raw/' + first[-5:] + '/report.html' if len(items) == 1 else 'index.html'
    batch.update('核对输出目录、点数和文件清单', step='check')
    for (n, a), (p, m) in items.items():
        source.checked(p, m)
    ensure((folder / cloud).is_file() and (folder / 'index.html').is_file(), '缺少查看页')
    meta = current(folder)
    ensure(all(meta[k]['bytes'] == v['bytes'] for k, v in writer.files.items()), '文件大小发生变化')
    for k, v in writer.files.items():
        meta[k]['sha256'] = v['sha256']
    save(
        folder / '完成记录.json',
        dict(
            finished=now(), selected=batch.req['selected'], groups=sorted(used), points=count, raw=total_raw, files=meta
        ),
    )
    ensure(
        not target.exists()
        and folder.resolve() == folder
        and folder.parent == root
        and target.parent == root
        and checked_output(batch.settings) == root,
        '输出位置被占用或改变',
    )
    folder.rename(target)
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
        message='已通过回读核验，保存 ' + format(count, ',') + ' 个点',
    )
