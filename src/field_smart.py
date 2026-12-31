"""LAS 1.2 point format 3 for the installed SmartPointCloud import workflow."""

import csv
import shutil
import uuid
from contextlib import ExitStack

import laspy
import numpy as np
import pyproj

from field_build import valid
from field_sources import clock
from records import Header
from runtime_portable import HOME, ZONE
from store import read, save_report, stamp
from survey import result_is_80

N = 850000
COPY = ('X', 'Y', 'Z', 'intensity', 'user_data', 'point_source_id', 'gps_time', 'red', 'green', 'blue')


def compatible(src):
    h = Header(version='1.2', point_format=3)
    h.scales = src.scales.copy()
    h.offsets = src.offsets.copy()
    h.system_identifier = 'Airborne LiDAR'
    h.generating_software = 'Local ALS LAS12'
    h.global_encoding.value = src.global_encoding.value & 1
    h.add_crs(pyproj.CRS.from_epsg(4547), keep_compatibility=True)
    if h.point_format.size != 34:
        raise ValueError('点格式 3 应为 34 字节')
    return h


def pack(a, fmt):
    bf = a['bit_fields']
    cf = a['classification_flags']
    ret = bf & 15
    cnt = bf >> 4
    if np.any((ret < 1) | (ret > cnt) | (cnt > 5) | (a['classification'] > 31) | ((cf & 56) != 0)):
        raise ValueError('该输入的回波、分类或扫描通道超出当前兼容格式。请使用主文件。')
    ang = np.rint(a['scan_angle'].astype('f8') * 0.006)
    if np.any(np.abs(ang) > 90):
        raise ValueError('超出 LAS 1.2 扫描角范围')
    b = np.empty(len(a), fmt.dtype())
    for k in COPY:
        b[k] = a[k]
    b['bit_fields'] = ret | (cnt << 3) | (cf & 192)
    b['raw_classification'] = a['classification'] | ((cf & 7) << 5)
    b['scan_angle_rank'] = ang.astype('i1')
    return b


def sample(a, h):
    if not ZONE:
        return np.zeros(len(a), dtype=bool)
    x0, y0, x1, y1 = [int(round((n - h.offsets[j % 2]) / h.scales[j % 2])) for j, n in enumerate(ZONE)]
    return (a['X'] >= x0) & (a['X'] < x1) & (a['Y'] >= y0) & (a['Y'] < y1)


def old(path, base):
    """The verified strip export of a day product in `base`, or None."""
    try:
        a = read(path / 'smartpoint.json')
        root = base / a['name']
        if root.parent != base or read(root / 'check.json') != a:
            return None
        if (
            a.get('delivery') != 'strips-v1'
            or a['state'] != 'passed'
            or a['source'] != stamp([path / 'classified.las', path / 'summary.json', path / 'verification.json'])
        ):
            return None
        if not all((root / k).stat().st_size == v['bytes'] for k, v in a['files'].items()):
            return None
        return a
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stream(stack, p, n, h):
    with laspy.open(p) as src:
        x = src.header
        if (
            str(x.version) != '1.2'
            or x.point_format.id != 3
            or x.point_format.size != 34
            or x.point_count != n
            or x.parse_crs().to_epsg() != 4547
            or not np.array_equal(x.scales, h.scales)
            or not np.array_equal(x.offsets, h.offsets)
            or x.global_encoding.value != h.global_encoding.value
            or p.stat().st_size != x.offset_to_point_data + 34 * n
            or int(x.number_of_points_by_return.sum()) != n
        ):
            raise ValueError('LAS 1.2 文件头或范围不正确 ' + str(p))
        fp = stack.enter_context(p.open('rb'))
        fp.seek(x.offset_to_point_data)
        return fp


def verify_source(a, b):
    for k in COPY:
        if not np.array_equal(a[k], b[k]):
            raise ValueError('兼容副本改变了 ' + k)
    if (
        not np.array_equal(b['bit_fields'] & 7, a['bit_fields'] & 15)
        or not np.array_equal((b['bit_fields'] >> 3) & 7, a['bit_fields'] >> 4)
        or not np.array_equal(b['bit_fields'] & 192, a['classification_flags'] & 192)
        or not np.array_equal(b['raw_classification'] & 31, a['classification'])
        or not np.array_equal(b['raw_classification'] >> 5, a['classification_flags'] & 7)
        or np.any(np.abs(b['scan_angle_rank'].astype('i4') * 1000 - a['scan_angle'].astype('i4') * 6) > 500)
    ):
        raise ValueError('回读的分类、回波编号、标志或整度扫描角不一致')


MAX_RECORDS = 30000000


def pieces(rows, limit=MAX_RECORDS):
    # A typical historical Feima LAS holds about 23 million points.
    for row in rows:
        left = int(row['clean'])
        j = 1
        stem = 'strips/' + row['flight'] + '_Lidar2000_' + str(row['original_strip']).zfill(4)
        while left > 0:
            n = min(left, limit)
            suffix = f'_part{j:02d}' if int(row['clean']) > limit else ''
            yield stem + suffix + '.las', dict(row, clean=n)
            left -= n
            j += 1


def instructions(day, master, detail, nstrips):
    note = '' + day + '   ·   80 米激光雷达   ·   智点云导入说明\n\n'
    if detail:
        note += '先看试验区，在“导入LAS”或“添加点云数据”中单选 ' + detail + '。\n'
    note += '查看整期，在 strips 文件夹中一次选中全部 ' + str(nstrips) + ' 个 LAS。'
    if detail:
        note += '小样已经包含在分带数据里，请勿重复添加。'
    note += '\n同日分带已经过平差、去重、分类及颜色处理，合起来与整幅主点云逐点对应。请按日期分开加载。\n'
    note += '投影为 CGCS2000 三度带中央经线 114°E（EPSG 4547）。坐标单位米，椭球高。GPS 时间为周秒。\n'
    note += 'LAS 1.2 点格式 3 保留坐标、强度、颜色、分类、回波、航带号与时间。扫描角取整度。离地高及色源字段在 LAS 1.4 主文件保留。\n'
    note += '主文件 ' + str(master) + '\n'
    return note


def export(path, base, log):
    """Write one LAS 1.2 file per strip below `base` and read every point back."""
    prev = old(path, base)
    if prev:
        return prev
    if not valid(path):
        raise ValueError('请先核验按日主文件')
    m = read(path / 'summary.json')
    day = m['date']
    if not all(result_is_80(read(HOME / leg['raw'] / 'summary.json')) for leg in m['legs']):
        raise ValueError('只导出已确认的 80 米激光雷达成果')
    datafile = path / 'classified.las'
    sources = [datafile, path / 'summary.json', path / 'verification.json']
    source = stamp(sources)
    with (path / 'strips.csv').open(encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f))
    count = m['las']['points']
    if count != sum(int(r['clean']) for r in rows):
        raise ValueError('请核对日文件点数和记录上限')
    split = dict(pieces(rows))
    if sum(int(v['clean']) for v in split.values()) != count:
        raise ValueError('分航带文件名重复')
    base.mkdir(exist_ok=True)
    root = base / (day + '_80m')
    if root.exists():
        root = base / (root.name + '_' + path.name.split('_')[-1])
        if root.exists():
            root = base / (root.name + '_' + uuid.uuid4().hex[:6])
    detail = 'preview/' + day + '_80m_rain.las'
    out = base / ('.writing_' + uuid.uuid4().hex)
    (out / 'strips').mkdir(parents=True)
    (out / 'preview').mkdir()
    try:
        log(f'{day}  输出智点云分带，{len(split)} 个 LAS 1.2 文件')
        with log.span(0, 0.55):
            h, parts = _write(datafile, out, split, detail, count, log)
        nplot = parts.get(detail, 0)
        if not nplot:
            (out / 'preview').rmdir()
        log(f'{day}  逐点回读智点云分带')
        with log.span(0.55, 1):
            _read_back(datafile, out, split, detail, h, count, nplot, log)
        if source != stamp(sources):
            raise ValueError('主文件已变化')
        data = dict(
            state='passed',
            created=clock(),
            date=day,
            name=root.name,
            source=source,
            flights=[r['flight'] for r in m['legs']],
            format='LAS 1.2 / 3',
            record_size=34,
            epsg=4547,
            gps_time='week seconds',
            points=count,
            strips=len(split),
            sample_points=nplot,
            delivery='strips-v1',
            detail=detail if nplot else None,
            files={k: dict(points=v, bytes=(out / k).stat().st_size) for k, v in parts.items()},
            checked_fields=list(COPY)
            + ['classification', 'return_number', 'number_of_returns', 'flags', 'scan_angle (rounded degree)'],
        )
        note = instructions(day, datafile, data['detail'], data['strips'])
        (out / '导入说明.txt').write_text(note, encoding='utf-8-sig')
        save_report(out / 'check.json', data)
        out.rename(root)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    save_report(path / 'smartpoint.json', data)
    if old(path, base) != data:
        raise RuntimeError('发布后的 LAS 目录核对失败')
    log(f'{day}  智点云分带通过回读，{count:,} 点' + (f'，试验区 {nplot:,} 点' if nplot else ''))
    return data


def _write(datafile, out, split, detail, count, log):
    """Split the classified cloud into strips. Returns the common header and the points of each file."""
    parts = {}
    nplot = done = 0
    with ExitStack() as stack:
        src = stack.enter_context(laspy.open(datafile))
        x = src.header
        if (
            x.point_format.id != 7
            or str(x.version) != '1.4'
            or x.point_count != count
            or x.parse_crs().to_epsg() != 4547
            or (x.global_encoding.value & 1) != 0
        ):
            raise ValueError('主文件格式或时间系统不符')
        h = compatible(x)
        pf = h.point_format
        small = None
        for name, row in split.items():
            remain = parts[name] = int(row['clean'])
            line = int(row['line'])
            with laspy.open(out / name, mode='w', header=h) as one:
                while remain:
                    a = src.read_points(min(N, remain)).array
                    if len(a) != min(N, remain) or np.any(a['point_source_id'] != line):
                        raise ValueError('主航带顺序或点数变化')
                    b = pack(a, pf)
                    one.write_points(laspy.PackedPointRecord(b, pf))
                    k = sample(a, h)
                    if np.any(k):
                        if small is None:
                            small = stack.enter_context(laspy.open(out / detail, mode='w', header=h))
                        nplot += int(k.sum())
                        if nplot > MAX_RECORDS:
                            raise ValueError('试验区点数已超过分带上限')
                        small.write_points(laspy.PackedPointRecord(b[k], pf))
                    remain -= len(a)
                    done += len(a)
                    log.tick(done / count)
    if nplot:
        parts[detail] = nplot
    return h, parts


def _read_back(datafile, out, split, detail, h, count, nplot, log):
    """Compare the strip files and the sample with the classified cloud, in original pulse order."""
    dt = h.point_format.dtype()
    read = seen = 0
    with ExitStack() as stack:
        inp = stack.enter_context(laspy.open(datafile))
        subset = stream(stack, out / detail, nplot, h) if nplot else None
        for name, row in split.items():
            remains = int(row['clean'])
            with ExitStack() as chunk:
                piece = stream(chunk, out / name, remains, h)
                while remains:
                    n = min(N, remains)
                    a = inp.read_points(n).array
                    b = np.fromfile(piece, dtype=dt, count=n)
                    if not len(a) == len(b) == n:
                        raise ValueError('兼容文件截断')
                    verify_source(a, b)
                    k = sample(a, h)
                    if k.any():
                        part = b[k]
                        if subset is None or subset.read(part.nbytes) != part.tobytes():
                            raise ValueError('试验区文件点序或数据不一致')
                        seen += len(part)
                    read += n
                    remains -= n
                    log.tick(read / count)
                if piece.read(1):
                    raise ValueError('分带点数过多')
        if read != count or seen != nplot or (subset and subset.read(1)):
            raise ValueError('回读总点数不一致')
