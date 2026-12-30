"""Terrain rasters, contour geometry and independent point checks in EPSG:4547, ellipsoid heights."""

import csv
import math
from pathlib import Path

import contourpy
import numpy as np
import pyproj
import rasterio as rio
import shapefile
from rasterio.transform import from_origin

from field_sources import Surface
from field_terrain import MISSING
from parallel import threads
from runtime_portable import HOME
from store import stamp


def write_table(file, rows, columns=None):
    with Path(file).open('w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=columns or list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def write_rasters(plan, selection, grids, out, log, complete=True):
    """Write and read back the grids. The first pass before boundary refinement needs only four of them."""
    s = Surface(plan)
    descriptions = {}

    def write(name, x, step, nodata, description):
        geo = from_origin(s.x0, s.y1, step, step)
        file = out / (name + '.tif')
        with rio.open(
            file,
            'w',
            driver='GTiff',
            width=x.shape[1],
            height=x.shape[0],
            count=1,
            dtype=x.dtype,
            crs='EPSG:4547',
            transform=geo,
            nodata=nodata,
            tiled=True,
            blockxsize=256,
            blockysize=256,
            compress='deflate',
            num_threads=threads(),
            predictor=3 if x.dtype.kind == 'f' else 2,
            bigtiff='IF_SAFER',
        ) as ds:
            ds.write(x[::-1].copy(), 1)
            ds.set_band_description(1, description)
            ds.update_tags(Flight_date=plan['date'], Vertical_datum='ellipsoidal', Processing='Local ALS')
        with rio.open(file) as ds:
            if (
                ds.transform != geo
                or ds.crs.to_epsg() != 4547
                or ds.nodata != nodata
                or tuple(ds.bounds) != tuple(plan['extent'])
                or not np.array_equal(x, ds.read(1)[::-1])
            ):
                raise ValueError('GeoTIFF 回读失败 ' + name)
        descriptions[name] = dict(
            file=file.name, step_m=step, shape=list(x.shape), nodata=nodata, valid=int(np.count_nonzero(x != nodata))
        )

    def metres(z):
        return np.where(z == MISSING, -9999.0, 1000.0 + z.astype('f8') * 0.001).astype('f4')

    dem = grids['dem']
    write('dem', metres(dem), 0.5, -9999, 'Ground, ellipsoid height (m)')
    if complete:
        dsm = grids['dsm']
        write('dsm', metres(dsm), 0.5, -9999, 'Highest accepted primary echo (m)')
        known = (dsm != MISSING) & (dem != MISSING)
        hag = np.full(dem.shape, -9999.0, 'f4')
        hag[known] = (dsm[known] - dem[known]) * 0.001
        write('height', hag, 0.5, -9999, 'Surface minus ground (m), signed')
    write('dem_source', grids['support'], 0.5, 0, '1 measured ground, 2 TIN interpolation')
    write('owner', selection.owner, 0.25, 0, 'Selected flight line ID')
    write('cover', selection.cover, 0.25, 0, 'Number of measured flight lines')
    log(f'{len(descriptions)} 份栅格的格网值、投影和有效范围回读一致')
    return descriptions


def dxf_begin(f):
    f.write("0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1009\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n")


def dxf_path(f, xy, z):
    closed = int(np.array_equal(xy[0], xy[-1]))
    layer = 'INDEX_5M' if z % 5 == 0 else 'CONTOUR_1M'
    f.write(f'0\nPOLYLINE\n8\n{layer}\n66\n1\n10\n0\n20\n0\n30\n0\n70\n{8 + closed}\n')
    nodes = xy[:-1] if closed else xy
    f.writelines(f'0\nVERTEX\n8\n{layer}\n10\n{x:.4f}\n20\n{y:.4f}\n30\n{z:.3f}\n70\n32\n' for x, y in nodes)
    f.write(f'0\nSEQEND\n8\n{layer}\n')
    return len(nodes)


def contours(plan, grids, out, log):
    s = Surface(plan)
    g = grids['dem']
    step = 0.5
    X = s.x0 + (np.arange(s.half[1]) + 0.5) * step
    Y = s.y0 + (np.arange(s.half[0]) + 0.5) * step
    z = np.ma.array(g.astype('f8') * 0.001 + 1000.0, mask=g == MISSING)
    low = math.ceil(z.min())
    high = math.floor(z.max())
    log(f'提取 1 米等高线，{low} 至 {high} 米')
    cg = contourpy.contour_generator(x=X, y=Y, z=z, corner_mask=False, name='serial', line_type='Separate')
    name = out / 'contours'
    n = nodes = vertices = 0
    length = 0.0
    with (
        shapefile.Writer(str(name), shapeType=shapefile.POLYLINEZ, encoding='utf-8') as w,
        name.with_suffix('.dxf').open('w', encoding='ascii', newline='\n') as f,
    ):
        w.field('LINE_ID', 'N', 12, 0)
        w.field('ELEV_M', 'N', 10, 2)
        w.field('INDEX_5M', 'N', 1, 0)
        w.field('LENGTH_M', 'N', 14, 3)
        dxf_begin(f)
        for level in range(low, high + 1):
            for path in cg.lines(level):
                # Exact level crossings at DEM nodes can be emitted more than once.
                mask = np.r_[True, np.any(np.diff(path, axis=0) != 0, axis=1)]
                xy = path[mask]
                if len(xy) < 2:
                    continue
                h = np.hypot(*np.diff(xy, axis=0).T).sum()
                if h < 0.001:
                    continue
                n += 1
                nodes += len(xy)
                length += h
                w.linez([np.column_stack((xy, np.full(len(xy), level))).tolist()])
                w.record(n, level, int(level % 5 == 0), round(h, 3))
                vertices += dxf_path(f, xy, level)
        f.write('0\nENDSEC\n0\nEOF\n')
    name.with_suffix('.prj').write_text(pyproj.CRS.from_epsg(4547).to_wkt('WKT1_ESRI'), encoding='ascii')
    name.with_suffix('.cpg').write_text('UTF-8', encoding='ascii')
    count = 0
    total = 0
    with shapefile.Reader(str(name)) as f:
        if f.shapeType != shapefile.POLYLINEZ or len(f) != n:
            raise ValueError('SHP 条数错误')
        for sr in f.iterShapeRecords():
            count += 1
            v = sr.shape
            line = sr.record
            if count != line[0] or len(v.points) < 2 or max(v.z) != line[1] or min(v.z) != line[1]:
                raise ValueError('等高线高程不符')
            if v.bbox[0] < s.x0 or v.bbox[1] < s.y0 or v.bbox[2] > s.x1 or v.bbox[3] > s.y1:
                raise ValueError('等高线越界')
            total += len(v.points)
    test = name.with_suffix('.dxf').read_bytes()
    if not (
        total == nodes
        and n == count == test.count(b'\nPOLYLINE\n') == test.count(b'\nSEQEND\n')
        and vertices == test.count(b'\nVERTEX\n')
        and test.endswith(b'\nEOF\n')
    ):
        raise ValueError('DXF 或 SHP 回读不符')
    log(f'等高线回读一致，{n:,} 条，{nodes:,} 个顶点')
    return dict(
        interval_m=1,
        low_m=low,
        high_m=high,
        lines=n,
        vertices=nodes,
        length_m=round(float(length), 3),
        dxf_vertices=vertices,
    )


def control_file(date):
    return HOME / 'checkpoints' / (date + '.csv')


def checkpoints(plan, grids, out, file=None):
    p = file or control_file(plan['date'])
    s = Surface(plan)
    dem = grids['dem']
    result = dict(state='absent', file=str(p), used=0)
    if not p.exists():
        return result
    result['input'] = stamp([p])
    rows = []
    seen = set()
    errors = []
    try:
        with p.open(encoding='utf-8-sig', newline='') as f:
            table = csv.DictReader(f)
            keys = ['id', 'easting', 'northing', 'ellipsoid_height_m']
            if not set(keys).issubset(table.fieldnames or []):
                raise ValueError('检查点表需要 ' + ','.join(keys))
            for entry in table:
                key = entry['id'].strip()
                e, n, h = [float(entry[k]) for k in keys[1:]]
                if not key or key in seen or not all(np.isfinite([e, n, h])):
                    raise ValueError('空标识、重复编号或非数值')
                seen.add(key)
                u = (e - s.x0) * 2 - 0.5
                v = (n - s.y0) * 2 - 0.5
                c = math.floor(u)
                r = math.floor(v)
                dx = u - c
                dy = v - r
                weights = np.array([(1 - dx) * (1 - dy), dx * (1 - dy), (1 - dx) * dy, dx * dy])
                use = weights > 0
                rr = np.array([r, r, r + 1, r + 1])[use]
                cc = np.array([c, c + 1, c, c + 1])[use]
                row = dict(id=key, easting=e, northing=n, ellipsoid_height_m=h, dem_m='', delta_m='', status='outside')
                if min(rr) >= 0 and min(cc) >= 0 and max(rr) < s.half[0] and max(cc) < s.half[1]:
                    a = dem[rr, cc]
                    row['status'] = 'no_terrain'
                    if np.all(a != MISSING):
                        value = 1000 + np.dot(weights[use], a) * 0.001
                        row.update(status='checked', dem_m=round(value, 4), delta_m=round(value - h, 4))
                        errors.append(value - h)
                rows.append(row)
    except (UnicodeError, ValueError, TypeError, KeyError, csv.Error) as e:
        return dict(result, state='invalid', error=str(e))
    if rows:
        write_table(out / 'checkpoints.csv', rows)
    result.update(rows=len(rows), used=len(errors), state='no_coverage')
    if errors:
        result.update(
            state='checked',
            mean_m=float(np.mean(errors)),
            rmse_m=float(np.mean(np.square(errors)) ** 0.5),
            max_abs_m=float(np.max(np.abs(errors))),
        )
    return result
