"""航带拼接、同格重叠检查与实测栅格。"""

from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass
from itertools import combinations

import laspy
import numpy as np
import rasterio
from rasterio.transform import from_origin

from adjustment import _common, correction_mm, fit
from parallel import prefetch, threads
from records import Counts, Records, open_las
from winapi import available_memory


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
    records: Records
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


def isolated_echoes(z, strength, time):
    """Flag weak isolated highs/lows and single low spikes relative to strong nearby echoes.

    Work on the complete temporary strip, not packet boundaries. Original
    times, pulse ordinals, intensities and coordinates stay in the output LAS.
    """
    radius = NOISE_RULE["neighbor_records_each_side"]
    max_intensity = NOISE_RULE["native_intensity_max"] * 256
    limit = NOISE_RULE["min_isolation_m"] * 1000
    candidate = strength <= max_intensity
    # A strong, isolated low spike can occur in single-return mode as well.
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
        nn = (ii[:, None] + span).clip(0, len(z) - 1)
        independent = time[nn] != time[ii, None]
        independent &= strength[nn] > max_intensity
        dz = z[ii, None].astype("i8") - z[nn]
        # Only mark a return if even the closest independent height lies
        # more than the stated distance away, on the same side.
        low = np.all((dz < -limit) | ~independent, axis=1)
        high = (strength[ii] <= max_intensity) & np.all((dz > limit) | ~independent, axis=1)
        keep = (low | high) & independent.any(axis=1)
        indices.append(ii[keep])
        codes.append(np.where(low[keep], 7, 18).astype("u1"))
    if not indices:
        return np.empty(0, dtype="i8"), np.empty(0, dtype="u1")
    return np.concatenate(indices), np.concatenate(codes)


FLAGGED = np.uint64(2**64 - 1)
LOW32 = np.uint64(0xFFFFFFFF)


def _by_cell(packed, valid):
    """Sort (cell << 32 | value) in place, drop flagged records and return cell starts and counts."""
    packed.sort()
    packed = packed[:valid]
    changes = [np.zeros(1, "i8")]
    for a in range(1, valid, 1 << 22):
        b = min(valid, a + (1 << 22))
        changes.append(np.flatnonzero((packed[a:b] ^ packed[a - 1 : b - 1]) > LOW32) + a)
    starts = np.concatenate(changes)
    return packed, starts, np.diff(np.r_[starts, valid])


def summarize(data, records, strip, offsets, cell_mm):
    """Median height, mean reflectivity and scan angle for every measured cell of one strip.

    `offsets` is the storage origin of the integer columns. Cell number and value share one 64-bit
    integer, so a plain integer sort replaces an indirect two-key sort. All sums stay exact.
    The columns are released on the way to keep memory low.
    """
    c = data
    x, y, z, strength, angle = c.x, c.y, c.z, c.strength, c.angle
    n = len(z)
    if not n:
        raise ValueError(f"航带 {strip} 无可用的格网回波")
    if c.label is not None:
        # Reuse the measured, checked classifications when assembling processed strips.
        noise_idx = np.flatnonzero(c.label != 1)
        noise_class = c.label[noise_idx]
        if not np.all((noise_class == 7) | (noise_class == 18)):
            raise ValueError("航带含未支持的回波类别")
    else:
        noise_idx, noise_class = isolated_echoes(z, strength, c.time)
    c.x = c.y = c.z = c.strength = c.angle = c.time = c.label = None
    valid = n - len(noise_idx)
    if not valid:
        raise ValueError(f"航带 {strip} 无可用的格网回波")
    east, north = round(offsets[0] * 1000), round(offsets[1] * 1000)
    first_col, last_col = [(int(v) + east) // cell_mm for v in (x.min(), x.max())]
    first_row, last_row = [(int(v) + north) // cell_mm for v in (y.min(), y.max())]
    width = last_col - first_col + 1
    if width * (last_row - first_row + 1) >= 2**32 - 1:
        raise ValueError(f"航带 {strip} 范围过大，请增大格网边长或分段处理")
    cell = np.empty(n, "u4")
    for a in range(0, n, 1 << 20):
        k = slice(a, a + (1 << 20))
        row = (y[k].astype("i8") + north) // cell_mm - first_row
        cell[k] = row * width + ((x[k].astype("i8") + east) // cell_mm - first_col)
    del x, y

    base = int(z.min())
    packed = cell.astype("u8")
    packed <<= np.uint64(32)
    packed |= (z.astype("i8") - base).astype("u8")
    packed[noise_idx] = FLAGGED
    del z
    packed, starts, counts = _by_cell(packed, valid)
    unique = (packed[starts] >> np.uint64(32)).astype("i8")
    lo = ((packed[starts + (counts - 1) // 2] & LOW32).astype("i8") + base).astype("f8")
    hi = (packed[starts + counts // 2] & LOW32).astype("i8") + base
    height = (lo + hi) * 0.0005 + offsets[2]

    packed = cell.astype("u8")
    packed <<= np.uint64(32)
    packed |= strength.astype("u8") << np.uint64(16) | angle
    packed[noise_idx] = FLAGGED
    del cell, strength, angle
    packed, starts, counts = _by_cell(packed, valid)
    low = packed.astype("u4")
    del packed
    intensity = np.add.reduceat(low >> np.uint32(16), starts, dtype=np.uint64) / 256.0
    mean_angle = np.add.reduceat(low & np.uint32(0xFFFF), starts, dtype=np.int64) / counts * 0.006
    key = ((unique // width + first_row) << 32) | ((unique % width + first_col) & 0xFFFFFFFF)
    return Strip(strip, records, key, height, intensity, counts, mean_angle, noise_idx, noise_class)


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
        needed, free = 48 * height * width, available_memory()
        if free is not None and needed > free:
            raise MemoryError(f"{width} × {height} 格网约需 {needed / 1e9:.1f} GB 内存，当前可用 {free / 1e9:.1f} GB")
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

    def with_heights(self, strips):
        """The same cells after a height adjustment. Only the height layer is computed again."""
        other = copy(self)
        other.height = np.zeros(self.shape, "f4")
        for strip in strips:
            other.height[self.ij(strip.key)] += strip.height.astype("f4")
        np.divide(other.height, self.coverage, where=self.valid, out=other.height)
        other.height[~self.valid] = np.nan
        return other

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
                num_threads=threads(),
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


def merge(strips, grid, outputs, header, progress):
    """Write the joined point cloud in strip order.

    `outputs` lists (path, adjusted) pairs. The original and the adjusted cloud differ only in the
    height of valid returns, so both are written while the strips are read once. Returns the sampled
    preview points of each output and the record counts for the later read-back.
    """
    target = 180000
    stride = max(1, int(grid.count.sum()) // target)
    samples = [[] for _ in outputs]
    counts = Counts()
    total = sum(s.records.count for s in strips)
    done = 0
    with ExitStack() as stack:
        writers = [stack.enter_context(laspy.open(path, mode="w", header=header)) for path, _ in outputs]
        for strip in strips:
            if any(adjusted for _, adjusted in outputs) and strip.adjustment:
                mode = "按实测格网实施相对高程平差" if len(outputs) == 1 else "保留解算高程，另存相对高程平差"
            else:
                mode = "保留解算高程"
            progress(f"写入航带 {strip.number:04d}，{mode}")
            offset = 0
            for a in prefetch(strip.records.chunks()):
                n = len(a)
                i, j = np.searchsorted(strip.noise_idx, [offset, offset + n])
                valid = slice(None)
                if i < j:
                    a["classification"][strip.noise_idx[i:j] - offset] = strip.noise_class[i:j]
                    valid = a["classification"] == 1
                ids = grid_key(a["X"][valid], a["Y"][valid], header.offsets, grid.cell_mm)
                other = np.zeros(n, dtype="u1")
                other[valid] = grid.owner[grid.ij(ids)] != strip.number
                a["classification_flags"] = a["classification_flags"] & 0xF7 | other << 3
                counts.add(a)
                pick = slice((-offset) % stride, None, stride)
                for k, (_, adjusted) in enumerate(outputs):
                    if adjusted and strip.adjustment is not None:
                        a["Z"][valid] += correction_mm(ids, grid.cell_mm, strip.adjustment)
                    writers[k].write_points(laspy.PackedPointRecord(a, header.point_format))
                    s = laspy.ScaleAwarePointRecord(a[pick], header.point_format, header.scales, header.offsets)
                    s = s[s.classification == 1]
                    samples[k].append(np.column_stack([s.x, s.y, s.z, s.intensity / 256.0, s.point_source_id]))
                offset += n
                done += n
                progress.tick(done / total)
    return [np.vstack(s) for s in samples], counts


def verify_output(folder, strips, grid, epsg, counts):
    """Check file structure, record counts and rasters before publishing results.

    `counts` holds what was written. For an original cloud it is compared with `count_records`. For an
    adjusted or joined cloud the point-by-point check in verify_joint compares it in the same reading.
    """
    h = open_las(folder / "mosaic.las", epsg)
    n = int(h.point_count)
    limits = [*h.mins.tolist(), *h.maxs.tolist()]
    ids, classes = counts.strips, counts.classes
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
        "overlap_flags": counts.overlap,
        "suspected_low": int(classes[7]),
        "suspected_high": int(classes[18]),
        "gridded_points": int(classes[1]),
        "strip_counts": {str(s.number): int(ids[s.number]) for s in strips},
    }
