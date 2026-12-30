"""Direct access to the point records of LAS files, shared by solving, joining and checking."""

from dataclasses import dataclass
from pathlib import Path

import laspy
import numpy as np

from parallel import prefetch


@dataclass
class Records:
    """One strip's consecutive LAS records, read in place from a strip file or from a checked mosaic.

    `shift` moves the integer storage origin (whole millimetres) and `number` replaces the strip id
    when strips of two flights are joined. Neither changes physical coordinates.
    """

    path: Path
    first: int
    count: int
    shift: tuple[int, int, int] = (0, 0, 0)
    source_id: int | None = None
    number: int | None = None

    def layout(self):
        with laspy.open(self.path) as reader:
            h = reader.header
        if self.first < 0 or self.first + self.count > h.point_count:
            raise ValueError("未覆盖全部源点云")
        return h.point_format.dtype(), h.offset_to_point_data

    def chunks(self, size=750000):
        """Yield writable structured arrays in stored order."""
        dtype, start = self.layout()
        left = self.count
        with self.path.open("rb") as src:
            src.seek(start + self.first * dtype.itemsize)
            while left:
                a = np.fromfile(src, dtype=dtype, count=min(size, left))
                if len(a) != min(size, left):
                    raise ValueError("源点云航带读取不全")
                if self.source_id is not None and np.any(a["point_source_id"] != self.source_id):
                    raise ValueError("源点云航带顺序或长度与处理记录不符")
                for dim, change in zip("XYZ", self.shift):
                    if change:
                        a[dim] = a[dim].astype("i8") + change
                if self.number is not None:
                    a["point_source_id"] = self.number
                yield a
                left -= len(a)


@dataclass
class Columns:
    """The per-return values that cell statistics need, as contiguous arrays in stored order."""

    x: np.ndarray
    y: np.ndarray
    z: np.ndarray
    strength: np.ndarray
    angle: np.ndarray
    time: np.ndarray | None = None
    label: np.ndarray | None = None

    @classmethod
    def join(cls, blocks):
        """Concatenate column blocks one field at a time, so only one field exists twice."""
        joined = []
        for i in range(len(blocks[0])):
            joined.append(np.concatenate([b[i] for b in blocks]))
            for b in blocks:
                b[i] = None
        return cls(*joined)

    @classmethod
    def read(cls, records):
        """Columns of a strip that already carries checked noise classes."""
        n = records.count
        c = cls(*(np.empty(n, "i4") for _ in range(3)), np.empty(n, "u2"), np.empty(n, "u2"), label=np.empty(n, "u1"))
        at = 0
        for a in records.chunks(1 << 20):
            to = slice(at, at + len(a))
            c.x[to], c.y[to], c.z[to] = a["X"], a["Y"], a["Z"]
            c.strength[to] = a["intensity"]
            c.angle[to] = np.abs(a["scan_angle"].astype("i4"))
            c.label[to] = a["classification"]
            at += len(a)
        return c


class Counts:
    """Records per strip, per class and with the overlap flag."""

    def __init__(self):
        self.strips = np.zeros(65536, dtype="i8")
        self.classes = np.zeros(256, dtype="i8")
        self.overlap = 0

    def add(self, a):
        ids = a["point_source_id"]
        # Strips are stored one after another, so most blocks hold a single number.
        if len(ids) and np.all(ids == ids[0]):
            self.strips[ids[0]] += len(ids)
        else:
            self.strips += np.bincount(ids, minlength=65536)
        self.classes += np.bincount(a["classification"], minlength=256)
        self.overlap += int(np.count_nonzero(a["classification_flags"] & 8))

    def __iadd__(self, other):
        self.strips += other.strips
        self.classes += other.classes
        self.overlap += other.overlap
        return self

    def __eq__(self, other):
        return (
            self.overlap == other.overlap
            and np.array_equal(self.strips, other.strips)
            and np.array_equal(self.classes, other.classes)
        )


class Header(laspy.LasHeader):
    """LAS header whose running statistics are collected in one pass over contiguous columns.

    The result equals laspy's own `grow`, which scans the interleaved records many times.
    """

    def grow(self, points):
        a = points.array
        for name, scale, offset in zip("XYZ", self.scales, self.offsets):
            v = a[name].copy()
            axis = name.lower()
            setattr(self, axis + "_max", max(getattr(self, axis + "_max"), v.max() * scale + offset))
            setattr(self, axis + "_min", min(getattr(self, axis + "_min"), v.min() * scale + offset))
        if "gps_time" in a.dtype.names:
            t = a["gps_time"].copy()
            self.max_gps_time = max(self.max_gps_time, t.max())
            self.min_gps_time = min(self.min_gps_time, t.min())
        mask = 15 if self.point_format.id >= 6 else 7
        found = np.bincount(a["bit_fields"] & mask, minlength=16)
        size = len(self.number_of_points_by_return)
        self.number_of_points_by_return += found[1 : size + 1].astype(self.number_of_points_by_return.dtype)
        self.point_count += len(points)
        extra = self.vlrs.get("ExtraBytesVlr")
        if extra:
            extra[0].grow(points)


def open_las(path, epsg):
    """Header of a finished cloud, after checking projection, point format and file length."""
    with laspy.open(path) as reader:
        h = reader.header
    if h.parse_crs().to_epsg() != epsg or h.point_format.id != 6:
        raise RuntimeError("LAS 投影或点格式与任务不符")
    if path.stat().st_size != h.offset_to_point_data + h.point_count * h.point_format.size:
        raise RuntimeError("LAS 长度与文件头不符")
    return h


def count_records(path, tick):
    """Read every record of a finished cloud back from disk."""
    with laspy.open(path) as reader:
        total = reader.header.point_count
    counts = Counts()
    done = 0
    for a in prefetch(Records(path, 0, total).chunks(1000000)):
        counts.add(a)
        done += len(a)
        tick(done / total)
    return counts
