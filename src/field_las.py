"""Write LAS 1.4 format 7 in acquisition order and verify against the checked source files."""

from contextlib import ExitStack

import laspy
import numpy as np
import pyproj

from field_products import write_table
from field_sources import Surface, clock, file_check
from field_terrain import MISSING, classify
from records import Header
from store import save_report

FILES = {
    'classified': 'classified.las',
    'ground': 'ground.las',
    'vegetation': 'vegetation.las',
    'structures': 'structures.las',
    'isolated': 'isolated.las',
}
COPY = ('intensity', 'bit_fields', 'classification_flags', 'user_data', 'scan_angle', 'gps_time')
BANDS = ('red', 'green', 'blue')


def header(s):
    h = Header(version='1.4', point_format=7)
    h.offsets = s.off.copy()
    h.scales = np.full(3, 0.001)
    h.add_crs(pyproj.CRS.from_epsg(4547))
    h.system_identifier = 'Airborne LiDAR'
    h.generating_software = 'Local ALS Field Products'
    h.add_extra_dims(
        [
            laspy.ExtraBytesParams(name='HeightAGL', type='f4', description='m above 0.5 m DEM, -9999 unknown'),
            laspy.ExtraBytesParams(name='RGBSource', type='u1', description='0 none, 1 DOM, 2 MS visible'),
        ]
    )
    return h


def primary(s, part, owner):
    for a, x, y, z in s.chunks(part, step=750000):
        raw = np.flatnonzero(a['classification'] == 1)
        pid = s.primary_index(x[raw], y[raw])
        j = raw[owner[pid] == part['line']]
        if len(j):
            yield a, j, x[j], y[j], z[j]


def subsets(c):
    yield 'classified', c < 7
    yield 'ground', c == 2
    yield 'vegetation', (c >= 3) & (c <= 5)
    yield 'structures', c == 6
    yield 'isolated', c >= 7


def colors(rgb, x, y, kind):
    if rgb is None:
        return np.zeros((3, len(x)), 'u2'), np.zeros(len(x), 'u1')
    b = rgb.sample(x, y)
    have = (b[0] | b[1] | b[2]) > 0
    flag = np.where(have, 1 if kind == 3 else kind, 0).astype('u1')
    if kind == 3 and not have.all():
        # Preserve all original DOM channels. Only an entirely black source pixel is uncoloured.
        empty = ~have
        add = rgb.supplement.sample(x[empty], y[empty])
        b[:, empty] = add
        flag[empty] = np.where(np.any(add, axis=0), 2, 0)
    return b.astype('u2') * 257, flag


def agl(h):
    return np.where(h == MISSING, -9999.0, h * 0.001).astype('f4')


def write_las(plan, selection, grids, out, rgb, kind, log):
    file_check(plan)
    s = Surface(plan)
    h = header(s)
    pf = h.point_format
    if (rgb is None) != (kind == 0) or kind not in (0, 1, 2, 3):
        raise ValueError('影像来源标签错误')
    owner = selection.owner.ravel()
    measured = selection.record
    log(f"分类并写入主点云和分类子集，{measured['selected']:,} 点")
    src_count = np.zeros(3, 'i8')
    rows = []
    total = np.zeros(32, 'i8')
    valid = 0
    selected = 0
    without_height = 0
    with ExitStack() as stack:
        writers = {
            name: stack.enter_context(laspy.open(out / file, mode='w', header=h)) for name, file in FILES.items()
        }
        for part in plan['parts']:
            line = part['line']
            nm = nc = ng = ncol = 0
            for a, j, x, y, z in primary(s, part, owner):
                idx = s.half_index(x, y)
                c, hg = classify(grids, idx, z)
                band, flag = colors(rgb, x, y, kind)
                ar = np.empty(len(j), pf.dtype())
                for key, v in zip(('X', 'Y', 'Z'), (x, y, z)):
                    ar[key] = v
                for key in COPY:
                    ar[key] = a[key][j]
                # This is the unique retained line. The earlier mosaic used a different owner.
                ar['classification_flags'] &= np.uint8(0xF7)
                ar['point_source_id'] = line
                ar['classification'] = c
                for key, v in zip(BANDS, band):
                    ar[key] = v
                ar['RGBSource'] = flag
                ar['HeightAGL'] = agl(hg)
                for key, mask in subsets(c):
                    if np.any(mask):
                        p = ar if np.all(mask) else ar[mask]
                        writers[key].write_points(laspy.PackedPointRecord(p, pf))
                total += np.bincount(c, minlength=len(total))
                nm += len(c)
                nc += int((c < 7).sum())
                ng += int((c == 2).sum())
                ncol += int(((flag != 0) & (c < 7)).sum())
                src_count += np.bincount(flag[c < 7], minlength=3)
                without_height += int(((hg == MISSING) & (c < 7)).sum())
            if nm != measured['strips'][line - 1]['selected']:
                raise RuntimeError('选带点数变化')
            selected += nm
            valid += ncol
            rows.append(
                dict(
                    line=line,
                    flight=part['flight'],
                    original_strip=part['strip'],
                    source_strip=part['src_id'],
                    input_points=part['points'],
                    selected=nm,
                    clean=nc,
                    ground=ng,
                    rgb_valid=ncol,
                    source=part['source'],
                    source_start_record=part['start'],
                    trajectory=part['trajectory'],
                    first_s=part['first'],
                    last_s=part['last'],
                )
            )
            log.tick(line / len(plan['parts']))
    if selected != measured['selected']:
        raise RuntimeError('主航带有效回波总计错误')
    bins = {str(i): int(total[i]) for i in (1, 2, 3, 4, 5, 6, 7, 18)}
    clean = int(total[1:7].sum())
    result = dict(
        selected=selected,
        points=clean,
        isolated=selected - clean,
        rgb_valid=valid,
        without_height=without_height,
        classes=bins,
        files=dict(
            classified=clean,
            ground=bins['2'],
            vegetation=sum(bins[k] for k in '345'),
            structures=bins['6'],
            isolated=selected - clean,
        ),
    )
    result['rgb_sources'] = {str(k): int(v) for k, v in enumerate(src_count)}
    if int(src_count.sum()) != clean or int(src_count[1:].sum()) != valid:
        raise ValueError('按色源计数不完整')
    if sum(bins.values()) != selected:
        raise RuntimeError('未定义分类号')
    write_table(out / 'strips.csv', rows)
    log(f"写入完成，地面 {bins['2']:,} 点，植被 {sum(bins[k] for k in '345'):,} 点，设施 {bins['6']:,} 点")
    return result


def readback(plan, selection, grids, out, rgb, kind, result, terrain, log):
    """Re-read the entire output in original pulse order, including the class extracts."""
    with ExitStack() as stack:
        return _verify(stack, plan, selection, grids, out, rgb, kind, result, terrain, log)


def _verify(stack, plan, selection, grids, out, rgb, kind, result, terrain, log):
    log('逐点回读，核对坐标、原始属性、分类和颜色')
    s = Surface(plan)
    expected = header(s)
    arrays = {}
    for key, file in FILES.items():
        path = out / file
        with laspy.open(path) as r:
            h = r.header
            if (
                h.point_format.dtype() != expected.point_format.dtype()
                or h.parse_crs().to_epsg() != 4547
                or not np.array_equal(h.offsets, s.off)
                or not np.array_equal(h.scales, expected.scales)
                or h.point_count != result['files'][key]
                or h.global_encoding.value & 1
                or path.stat().st_size != h.offset_to_point_data + h.point_count * h.point_format.size
            ):
                raise RuntimeError('LAS 头或长度异常 ' + key)
            stream = stack.enter_context(path.open('rb'))
            stream.seek(h.offset_to_point_data)
            arrays[key] = (stream, h.point_format.dtype())
    offsets = dict.fromkeys(FILES, 0)
    source_counts = np.zeros(3, 'i8')
    raw_count = 0
    colored = 0
    old_overlap = 0
    histogram = np.zeros(32, 'i8')
    owner = selection.owner.ravel()
    covered = np.zeros(owner.shape, bool)

    def pop(name, n):
        offsets[name] += n
        stream, dtype = arrays[name]
        v = np.fromfile(stream, dtype=dtype, count=n) if n else np.empty(0, dtype)
        if len(v) != n:
            raise RuntimeError('缺少输出点 ' + name)
        return v

    for part in plan['parts']:
        line = part['line']
        for a, j, x, y, z in primary(s, part, owner):
            raw_count += len(j)
            c, h = classify(grids, s.half_index(x, y), z)
            histogram += np.bincount(c, minlength=len(histogram))
            keep = c < 7
            clean = pop('classified', int(keep.sum()))
            reject = pop('isolated', int((~keep).sum()))
            if len(reject):
                saved = np.empty(len(j), clean.dtype)
                saved[keep] = clean
                saved[~keep] = reject
            else:
                saved = clean
            for key, v in zip(('X', 'Y', 'Z', 'classification', 'HeightAGL'), (x, y, z, c, agl(h))):
                if not np.array_equal(saved[key], v):
                    raise RuntimeError(f'第 {line} 条航带 {key} 核对失败')
            if not np.all(saved['point_source_id'] == line):
                raise ValueError('来源航带错误')
            for key in COPY:
                reference = a[key][j]
                if key == 'classification_flags':
                    old_overlap += int(np.count_nonzero(reference & 8))
                    if np.any(saved[key] & 8):
                        raise ValueError('主航带出现冗余重叠标记')
                    reference = reference & np.uint8(0xF7)
                if not np.array_equal(saved[key], reference):
                    raise ValueError('原始属性变化 ' + key)
            band, flag = colors(rgb, x, y, kind)
            for key, v in zip((*BANDS, 'RGBSource'), (*band, flag)):
                if not np.array_equal(saved[key], v):
                    raise ValueError('色源不符 ' + key)
            colored += int(np.count_nonzero(clean['RGBSource']))
            source_counts += np.bincount(clean['RGBSource'], minlength=3)
            covered[s.primary_index(clean['X'], clean['Y'])] = True
            for name, mask in subsets(c):
                if name in ('classified', 'isolated'):
                    continue
                n = int(mask.sum())
                if n and (saved[mask].tobytes() != pop(name, n).tobytes()):
                    raise ValueError('分层点不一致 ' + name)
        log.tick(line / len(plan['parts']))
    if offsets != result['files'] or int(histogram[2]) != terrain['ground_points'] or result['rgb_valid'] != colored:
        raise RuntimeError('输出点数与地面支持、有效颜色统计不符')
    if raw_count != result['selected'] or any(histogram[int(i)] != n for i, n in result['classes'].items()):
        raise RuntimeError('分类统计不符')
    if np.any(covered & (owner == 0)):
        raise RuntimeError('覆盖越界')
    file_check(plan)
    source_counts = {str(k): int(v) for k, v in enumerate(source_counts)}
    if result.get('rgb_sources', source_counts) != source_counts:
        raise ValueError('各色源点数回读不一致')
    proof = dict(
        rgb_sources=source_counts,
        state='passed',
        time=clock(),
        input_points=plan['points'],
        selected=raw_count,
        files=offsets,
        clean_cells=int(covered.sum()),
        cells_removed_only_as_noise=int(np.count_nonzero((owner > 0) & ~covered)),
        rgb=colored,
        source_overlap_cleared=old_overlap,
        output_overlap=0,
        attributes=['X', 'Y', 'Z', *COPY, 'line', 'classification', 'red', 'green', 'blue', 'HeightAGL', 'RGBSource'],
    )
    save_report(out / 'verification.json', proof)
    return proof
