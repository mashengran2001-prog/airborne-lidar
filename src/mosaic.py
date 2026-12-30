"""航带拼接、同格重叠检查与实测栅格。"""

from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

import os
import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from adjustment import _common, correction_mm, fit


def grid_key(x, y, offsets, cell_mm):
    # Avoid converting northings around 4 700 000 m to float32.
    col = (x.astype("i8") + round(offsets[0] * 1000)) // cell_mm
    row = (y.astype("i8") + round(offsets[1] * 1000)) // cell_mm
    return (row << 32) | (col & 0xFFFFFFFF)


def columns(key):
    return (key & 0xFFFFFFFF).astype("i4").astype("i8")


def rows(key):
    return key >> 32


@dataclass
class Strip:
    number: int
    path: Path
    key: np.ndarray
    height: np.ndarray
    intensity: np.ndarray
    count: np.ndarray
    scan_angle: np.ndarray
    noise_idx: np.ndarray
    noise_class: np.ndarray
    adjustment: dict | None = None


NOISE_RULE = dict(
    neighbor_records_each_side=60,
    native_intensity_max=3,
    min_isolation_m=10.0,
    reference="other_pulses_above_weak_intensity",
    check_isolated_low=True,
)


def isolated_echoes(pts):
    """Flag weak isolated highs/lows and single low spikes relative to strong nearby echoes.

    Work on the complete temporary strip, not packet boundaries. Original
    times, pulse ordinals, intensities and coordinates stay in the output LAS.
    """
    radius = NOISE_RULE["neighbor_records_each_side"]
    max_intensity = NOISE_RULE["native_intensity_max"] * 256
    limit = NOISE_RULE["min_isolation_m"] * 1000
    candidate = pts["intensity"] <= max_intensity
    # A strong, isolated low spike can occur in single-return mode as well.
    z = pts["Z"]
    for first in range(1, len(z) - 1, 1000000):
        end = min(first + 1000000, len(z) - 1)
        below = z[first:end].astype("i8") + int(limit)
        candidate[first:end] |= below < np.minimum(z[first - 1 : end - 1], z[first + 1 : end + 1])
    candidates = np.flatnonzero(candidate)
    del candidate
    indices, codes = [], []
    span = np.arange(-radius, radius + 1)
    for start in range(0, len(candidates), 8192):
        ii = candidates[start : start + 8192]
        nn = (ii[:, None] + span).clip(0, len(pts) - 1)
        independent = pts["gps_time"][nn] != pts["gps_time"][ii, None]
        independent &= pts["intensity"][nn] > max_intensity
        dz = pts["Z"][ii, None].astype("i8") - pts["Z"][nn]
        # Only mark a return if even the closest independent height lies
        # more than the stated distance away, on the same side.
        low = np.all((dz < -limit) | ~independent, axis=1)
        high = (pts["intensity"][ii] <= max_intensity) & np.all((dz > limit) | ~independent, axis=1)
        keep = (low | high) & independent.any(axis=1)
        indices.append(ii[keep])
        codes.append(np.where(low[keep], 7, 18).astype("u1"))
    if not indices:
        return np.empty(0, dtype="i8"), np.empty(0, dtype="u1")
    return np.concatenate(indices), np.concatenate(codes)


def summarize(path, strip, cell_mm, classified=False):
    with laspy.open(path) as reader:
        hdr = reader.header
    pts = np.memmap(
        path, dtype=hdr.point_format.dtype(), mode="r", offset=hdr.offset_to_point_data, shape=(hdr.point_count,)
    )
    keys = grid_key(pts["X"], pts["Y"], hdr.offsets, cell_mm)
    idx = np.lexsort((pts["Z"], keys))
    if classified:
        # Reuse the measured, checked classifications when assembling processed strips.
        noise_idx = np.flatnonzero(pts["classification"] != 1)
        noise_class = pts["classification"][noise_idx]
        if not np.all((noise_class == 7) | (noise_class == 18)):
            raise ValueError("航带含未支持的回波类别")
    else:
        noise_idx, noise_class = isolated_echoes(pts)
    if len(noise_idx):
        include = np.ones(len(pts), dtype=bool)
        include[noise_idx] = False
        idx = idx[include[idx]]
        del include
    if not len(idx):
        raise ValueError(f"航带 {strip} 无可用的格网回波")
    sorted_keys = keys[idx]
    starts = np.r_[0, np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1]
    counts = np.diff(np.r_[starts, len(idx)])
    unique = sorted_keys[starts]
    del keys, sorted_keys
    lo = pts["Z"][idx[starts + (counts - 1) // 2]].astype("f8")
    hi = pts["Z"][idx[starts + counts // 2]]
    height = (lo + hi) * 0.0005 + hdr.offsets[2]
    intensity = np.add.reduceat(pts["intensity"][idx], starts, dtype=np.uint64) / 256.0
    angle = np.add.reduceat(np.abs(pts["scan_angle"][idx]), starts, dtype=np.int64) / counts * 0.006
    return Strip(strip, path, unique, height, intensity, counts, angle, noise_idx, noise_class)


def overlaps(strips):
    pairs = []
    for a, b in combinations(strips, 2):
        if a.key[-1] < b.key[0] or b.key[-1] < a.key[0]:
            continue
        i, j = _common(a.key, b.key)
        if not len(i):
            continue
        d = b.height[j] - a.height[i]
        median = np.median(d)
        absolute = np.abs(d)
        pairs.append(
            dict(
                a=a.number,
                b=b.number,
                cells=len(i),
                median_m=float(median),
                mad_m=float(np.median(np.abs(d - median))),
                median_abs_m=float(np.median(absolute)),
                p95_abs_m=float(np.percentile(absolute, 95)),
            )
        )
    return pairs


def level(strips, geometry, cell_mm, sigma):
    """Fit on original strip medians. Modify only heights of measured, unflagged cells."""
    if any(s.adjustment is not None for s in strips):
        raise ValueError("不能对已平差的航带重复平差")
    result = fit(strips, geometry, cell_mm, sigma)
    for s in strips:
        model = result["models"].get(s.number)
        if model is None:
            continue
        s.adjustment = model
        delta = correction_mm(s.key, cell_mm, model)
        model["shift_mm_min_p05_median_p95_max"] = np.percentile(delta, [0, 5, 50, 95, 100]).tolist()
        model["mean_shift_mm"] = float(delta.mean())
        model["cells"] = len(delta)
        s.height = s.height + delta * 0.001
    return result


class Grid:
    def __init__(self, strips, cell_mm):
        self.cell_mm = cell_mm
        self.cell = cell_mm * 0.001
        self.left = min(int(columns(s.key).min()) for s in strips)
        self.top = max(int(rows(s.key).max()) for s in strips)
        width = max(int(columns(s.key).max()) for s in strips) - self.left + 1
        height = self.top - min(int(rows(s.key).min()) for s in strips) + 1
        # Check the actual requested grid before allocating the dense arrays locally.
        # Grids, display buffers and temporary numerical arrays share the same RAM.
        if os.name == "nt":
            import ctypes

            buffer = (ctypes.c_uint64 * 8)()
            buffer[0] = ctypes.sizeof(buffer)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(buffer)):
                available = int(buffer[2])
                if 48 * height * width > available:
                    raise ValueError(f"{width} × {height} 格网超出当前可用内存，请增大格网边长")
        self.shape = height, width
        self.x0 = self.left * self.cell
        self.y1 = (self.top + 1) * self.cell
        self.extent = [self.x0, self.y1 - height * self.cell, self.x0 + width * self.cell, self.y1]
        self.transform = from_origin(self.x0, self.y1, self.cell, self.cell)
        self.owner = np.zeros(self.shape, "u2")
        self.count = np.zeros(self.shape, "u4")
        self.coverage = np.zeros(self.shape, "u2")
        self.height = np.zeros(self.shape, "f4")
        self.intensity = np.zeros(self.shape, "f4")
        angle = np.full(self.shape, np.inf, "f4")
        for strip in strips:
            ij = self.ij(strip.key)
            self.count[ij] += strip.count.astype("u4")
            self.coverage[ij] += 1
            self.height[ij] += strip.height.astype("f4")
            self.intensity[ij] += strip.intensity.astype("f4")
            nearer = strip.scan_angle < angle[ij]
            preferred = ij[0][nearer], ij[1][nearer]
            angle[preferred] = strip.scan_angle[nearer]
            self.owner[preferred] = strip.number
        self.valid = self.count > 0
        np.divide(self.height, self.coverage, where=self.valid, out=self.height)
        np.divide(self.intensity, self.count, where=self.valid, out=self.intensity)
        self.height[~self.valid] = np.nan
        self.intensity[~self.valid] = np.nan

    def ij(self, keys):
        return self.top - rows(keys), columns(keys) - self.left

    def export(self, folder, crs):
        density = self.count.astype("f4") / self.cell**2
        density[~self.valid] = np.nan
        products = [
            ("height", self.height, "Mean of per-strip median ellipsoidal heights (m)", np.nan),
            ("intensity", self.intensity, "Mean Livox reflectivity (native 0-255)", np.nan),
            ("density", density, "Observed returns per square metre", np.nan),
            ("coverage", self.coverage, "Number of contributing strips", 0),
        ]
        for name, data, label, nodata in products:
            with rasterio.open(
                folder / (name + ".tif"),
                "w",
                driver="GTiff",
                height=data.shape[0],
                width=data.shape[1],
                count=1,
                dtype=data.dtype,
                nodata=nodata,
                crs=crs,
                transform=self.transform,
                tiled=True,
                compress="deflate",
                predictor=3 if data.dtype.kind == "f" else 2,
                BIGTIFF="IF_SAFER",
            ) as dst:
                dst.write(data, 1)
                dst.set_band_description(1, label)
        return dict(
            shape=list(self.shape),
            extent=self.extent,
            resolution_m=self.cell,
            occupied_cells=int(self.valid.sum()),
            area_m2=float(self.valid.sum() * self.cell**2),
            overlap_m2=float(np.count_nonzero(self.coverage > 1) * self.cell**2),
            total_returns=int(self.count.sum()),
        )


def merge(strips, grid, path, header, progress):
    samples = []
    marked = 0
    target = 180000
    stride = max(1, int(grid.count.sum()) // target)
    with laspy.open(path, mode="w", header=header) as dst:
        for strip in strips:
            mode = "按实测格网实施相对高程平差" if strip.adjustment else "保留解算高程"
            progress(f"写入航带 {strip.number:04d}，{mode}")
            offset = 0
            with laspy.open(strip.path) as reader:
                for rec in reader.chunk_iterator(750000):
                    a, b = np.searchsorted(strip.noise_idx, [offset, offset + len(rec)])
                    if a < b:
                        rec.classification[strip.noise_idx[a:b] - offset] = strip.noise_class[a:b]
                        include = rec.classification == 1
                        ids = grid_key(rec.X[include], rec.Y[include], header.offsets, grid.cell_mm)
                        other = np.zeros(len(rec), dtype="u1")
                        other[include] = grid.owner[grid.ij(ids)] != strip.number
                    else:
                        ids = grid_key(rec.X, rec.Y, header.offsets, grid.cell_mm)
                        other = (grid.owner[grid.ij(ids)] != strip.number).astype("u1")
                    rec.overlap = other
                    marked += int(other.sum())
                    if strip.adjustment is not None:
                        delta = correction_mm(ids, grid.cell_mm, strip.adjustment)
                        if a < b:
                            rec.array["Z"][include] += delta
                        else:
                            rec.array["Z"] += delta
                    dst.write_points(rec)
                    sample = rec[(-offset) % stride :: stride]
                    sample = sample[sample.classification == 1]
                    samples.append(
                        np.column_stack(
                            [sample.x, sample.y, sample.z, sample.intensity / 256.0, sample.point_source_id]
                        )
                    )
                    offset += len(rec)
    return np.vstack(samples), marked


def verify_output(folder, strips, grid, epsg):
    """Read back every record and the observed-cell counts before publishing results."""
    ids = np.zeros(65536, dtype="i8")
    overlap_count = 0
    classes = np.zeros(256, dtype="i8")
    with laspy.open(folder / "mosaic.las") as reader:
        h = reader.header
        if h.parse_crs().to_epsg() != epsg or h.point_format.id != 6:
            raise RuntimeError("LAS 投影或点格式与任务不符")
        expected_bytes = h.offset_to_point_data + h.point_count * h.point_format.size
        if (folder / "mosaic.las").stat().st_size != expected_bytes:
            raise RuntimeError("LAS 长度与文件头不符")
        for rec in reader.chunk_iterator(1000000):
            ids += np.bincount(rec.point_source_id, minlength=65536)
            overlap_count += int(np.count_nonzero(rec.overlap))
            classes += np.bincount(rec.classification, minlength=256)
        n = int(h.point_count)
        limits = [*h.mins.tolist(), *h.maxs.tolist()]
    for strip in strips:
        if ids[strip.number] != strip.count.sum() + len(strip.noise_idx):
            raise RuntimeError(f"航带 {strip.number} 写出点数不一致")
    for code in (7, 18):
        if classes[code] != sum(int((s.noise_class == code).sum()) for s in strips):
            raise RuntimeError("LAS 疑似噪声分类回读不一致")
    noise = int(classes[7] + classes[18])
    if ids.sum() != n or n != int(grid.count.sum()) + noise or classes[1] != grid.count.sum():
        raise RuntimeError("源航带、拼接点云和栅格的回波数不一致")
    for layer in ("height", "intensity", "coverage", "density"):
        with rasterio.open(folder / (layer + ".tif")) as ds:
            if ds.crs.to_epsg() != epsg or ds.shape != grid.shape or ds.transform != grid.transform:
                raise RuntimeError(f"{layer} 的地理参考不一致")
            if layer == "height" and not np.array_equal(ds.read(1), grid.height, equal_nan=True):
                raise RuntimeError("高程栅格与对应航带实测格网不一致")
            if layer == "coverage" and not np.array_equal(ds.read(1), grid.coverage):
                raise RuntimeError("覆盖栅格回读失败")
            if layer == "density":
                cells = ds.read(1)
                count = np.rint(cells.astype("f8") * grid.cell**2)
                if not np.array_equal(count[grid.valid], grid.count[grid.valid]):
                    raise RuntimeError("密度栅格回读点数不一致")
    return {
        "points": n,
        "bounds_xyz": limits,
        "overlap_flags": overlap_count,
        "suspected_low": int(classes[7]),
        "suspected_high": int(classes[18]),
        "gridded_points": int(classes[1]),
        "strip_counts": {str(s.number): int(ids[s.number]) for s in strips},
    }
