"""Local georeferenced images only. No points are shifted to match imagery."""

import datetime
import hashlib
import json
import math
from pathlib import Path

import numpy as np
import rasterio as rio
from rasterio.transform import Affine, from_origin
from rasterio.warp import Resampling, reproject, transform_bounds

from field_sources import clock
from runtime_portable import HOME, PROFILE
from store import read, save_report, stamp

FALLBACK = {}


def archive_image(day, root=None):
    if not PROFILE.get('rgb_root') or not PROFILE.get('rgb_template'):
        return None
    root = Path(PROFILE['rgb_root'])
    if len(day) != 8 or not day.isdigit():
        return None
    try:
        date = datetime.datetime.strptime(day, '%Y%m%d')
    except ValueError:
        return None
    label = f'{date.month}.{date.day}'
    folder = root / PROFILE['rgb_template'].format(year=day[:4], label=label)
    files = [folder / (label + suffix) for suffix in ('.tif', '--RGB.tif')]
    existing = [p for p in files if p.is_file()]
    return existing[0] if len(existing) == 1 else None


def scene(day):
    p = HOME / 'imagery' / (day + '.tif')
    name = day
    if not p.is_file():
        p = archive_image(day)
        if p is None and day in FALLBACK:
            # Only used by the separate photo tie-point step. point_scene rejects other dates.
            name = FALLBACK[day]
            p = archive_image(name)
    if p:
        return dict(date=name, input=stamp([p]), cell_mm=80, algorithm='rgb_warp_2')


def prepare(spec, cache, log):
    key = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:18]
    folder = cache / (spec['date'] + '_' + key)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'rgb.npy'
    state = folder / 'ortho.json'
    if (
        state.is_file()
        and read(state)['spec'] == spec
        and path.exists()
        and path.stat().st_size == read(state)['bytes']
    ):
        return folder
    p = Path(spec['input'][0]['path'])
    cell = spec['cell_mm'] * 0.001
    with rio.open(p) as src:
        if src.count < 3 or src.dtypes[:3] != ('uint8',) * 3 or not src.crs or not src.crs.is_projected:
            raise ValueError('需要带投影的八位 RGB 正射影像')
        epsg = src.crs.to_epsg(20)
        src_crs = src.crs
        if epsg in (4509, 4547):
            # Some photogrammetry writers omit the EPSG tag. Check the projection parameters.
            expected = rio.crs.CRS.from_epsg(epsg)
            params = src_crs.to_dict()
            check = expected.to_dict()
            if not all(params.get(k) == check.get(k) for k in ('proj', 'lat_0', 'lon_0', 'k', 'x_0', 'y_0', 'units')):
                raise ValueError('影像投影参数未核准')
            src_crs = expected
        box = transform_bounds(src_crs, 4547, *src.bounds)
        left, bottom = map(math.floor, box[:2])
        right, top = map(math.ceil, box[2:])
        nx, ny = math.ceil((right - left) / cell), math.ceil((top - bottom) / cell)
        trans = from_origin(left, top, cell, cell)
        factor = max([1] + [k for k in src.overviews(1) if k * max(src.res) <= cell])
        h, w = math.ceil(src.height / factor), math.ceil(src.width / factor)
        if max(nx * ny, h * w) > 2500000000:
            raise ValueError('影像过大，请按测区分幅')
        log('读取正射影像', p, epsg, '原始', src.shape, '选用', factor, '倍金字塔，转换为 4547', ny, nx)
        raw = src.read([1, 2, 3], out_shape=(3, h, w), resampling=Resampling.nearest)
        if src.count == 4 and src.colorinterp[3] == rio.enums.ColorInterp.alpha:
            alpha = src.read(4, out_shape=(h, w), resampling=Resampling.nearest)
            raw[:, alpha == 0] = 0
        elif src.nodata not in (None, 0):
            raw[:, src.dataset_mask(out_shape=(h, w)) == 0] = 0
        transform = src.transform * Affine.scale(src.width / w, src.height / h)
        arr = np.lib.format.open_memmap(path.with_suffix('.tmp'), mode='w+', dtype='u1', shape=(3, ny, nx))
        reproject(
            raw,
            arr,
            src_transform=transform,
            src_crs=src_crs,
            dst_transform=trans,
            dst_crs='EPSG:4547',
            resampling=Resampling.nearest,
            num_threads=2,
            warp_mem_limit=256,
            src_nodata=0,
            dst_nodata=0,
            UNIFIED_SRC_NODATA='YES',
        )
        del raw
        n = int(np.count_nonzero(arr[0] | arr[1] | arr[2]))
        arr.flush()
        del arr
        if not n or stamp([p]) != spec['input'][:1]:
            raise RuntimeError('赋色源为空或已改变')
        path.with_suffix('.tmp').replace(path)
        result = dict(
            spec=spec,
            source_epsg=epsg,
            source_shape=list(src.shape),
            source_res=src.res,
            shape=[ny, nx],
            left=left,
            top=top,
            epsg=4547,
            factor=factor,
            nonzero=n,
            bytes=path.stat().st_size,
            time=clock(),
        )
        save_report(state, result)
        log('已核对正射影像非黑像元', n)
        return folder


class ColorMap:
    def __init__(self, folder, surf):
        self.meta = read(folder / 'ortho.json')
        self.map = np.load(folder / 'rgb.npy', mmap_mode=None if self.meta['bytes'] <= 2 * 1024**3 else 'r')
        self.x = int(round((surf.x0 - self.meta['left']) * 1000))
        self.y = int(round((self.meta['top'] - surf.y0) * 1000))
        self.res = self.meta['spec']['cell_mm']
        self.h, self.w = self.meta['shape']
        if self.map.shape != (3, self.h, self.w) or self.map.dtype != np.uint8:
            raise ValueError('影像缓存格式有误')

    def sample(self, x, y):
        u = (x + self.x) // self.res
        v = (self.y - y) // self.res
        valid = (v >= 0) & (u >= 0) & (u < self.w) & (v < self.h)
        out = np.zeros((3, len(x)), 'u1')
        if np.all(valid):
            return self.map[:, v, u]
        out[:, valid] = self.map[:, v[valid], u[valid]]
        return out


def point_scene(day):
    """An image from a different day may be used for tie points only, never for LAS colours."""
    candidate = scene(day)
    primary = candidate if candidate and candidate['date'] == day else None
    f = HOME / 'imagery' / (day + '_ms.tif')
    meta = f.with_suffix('.json')
    if f.exists() and meta.exists():
        m = read(meta)
        if (
            m.get('state') != 'passed'
            or m.get('day') != day
            or m.get('epsg') != 4547
            or m.get('bands_nm') != [660, 555, 450]
            or m['image'] != stamp([f])
        ):
            raise ValueError('同日多光谱合成未通过核查')
        visible = dict(date=day, input=stamp([f, meta]), cell_mm=m['cell_mm'], algorithm='rgb_warp_2')
        if primary:
            return dict(kind=3, scene=primary, supplement=visible)
        return dict(kind=2, scene=visible)
    if primary:
        return dict(kind=1, scene=primary)
    return dict(kind=0, scene=None)
