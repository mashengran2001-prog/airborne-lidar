"""飞马 D-LiDAR2000 的原始记录、授时与架次匹配。"""

from __future__ import annotations

import re
import struct
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

import numpy as np

from runtime_portable import PROFILE

GPS_EPOCH = date(1980, 1, 6)
WEEK = 604800
UTC_OFFSET = 18  # GPS - UTC，适用于本机 2017 年以来至 2026 年的航测
LASER_NAME = re.compile(r"(?P<flight>\d{8}-\d{6}_\d{5})_Lidar2000_(?P<strip>\d+)(?:_(?P<part>\d+))?\.lvx$", re.I)
PACKET_START = re.compile(re.escape(b"\xaa\x44\x12\x1c"))
IMR_TYPE = np.dtype([("time", "<f8"), ("gyro", "<i4", 3), ("acc", "<i4", 3)])
POS_PAYLOAD = struct.Struct("<IIdddfIfff")
LVX_HEADER = 88
LVX_PACKET = 1279
PULSE_SECONDS = 4.17e-6


@dataclass
class Flight:
    name: str
    strips: dict[int, list[Path]]
    start: float
    end: float
    week: int
    serial: str
    imr: Path
    nav: Path
    observations: Path
    station: Path | None = None

    def files(self):
        paths = [self.imr, self.nav, self.observations, *(p for files in self.strips.values() for p in files)]
        if self.station is not None:
            paths.append(self.station)
        return paths


@dataclass
class Imu:
    time: np.ndarray
    dtheta: np.ndarray
    dv: np.ndarray
    rate: float


@dataclass
class Positions:
    week: np.ndarray
    time: np.ndarray
    quality: np.ndarray
    llh: np.ndarray
    sd: np.ndarray
    satellites: np.ndarray
    bad_crc: int

    def selection(self, mask):
        return Positions(
            self.week[mask],
            self.time[mask],
            self.quality[mask],
            self.llh[mask],
            self.sd[mask],
            self.satellites[mask],
            self.bad_crc,
        )


def gnss_packets(path, allowed, counts):
    """Yield complete OEM binary logs. A truncated last record is never used."""
    data = path.read_bytes()
    for m in PACKET_START.finditer(data):
        i = m.start()
        if i + 28 > len(data):
            counts["truncated"] += 1
            continue
        msg, _, size, _, _, week, ms = struct.unpack_from("<6HI", data, i + 4)
        if msg not in allowed or not week:
            continue
        end = i + 28 + size
        if end + 4 > len(data):
            counts["truncated"] += 1
            continue
        crc = zlib.crc32(data[i:end], 0xFFFFFFFF) ^ 0xFFFFFFFF
        if crc != struct.unpack_from("<I", data, end)[0]:
            counts["bad_crc"] += 1
            continue
        counts[msg] += 1
        yield msg, week, ms, data[i + 28 : end]


def read_positions(path):
    records = []
    counts = defaultdict(int)
    for _, week, ms, buf in gnss_packets(path, {42}, counts):
        if len(buf) < 54:
            continue
        status, kind, lat, lon, height, undulation, datum, sn, se, sh = POS_PAYLOAD.unpack_from(buf)
        if status or kind == 0 or not (-90 < lat < 90 and -180 <= lon <= 180):
            continue
        # BESTPOS hgt is relative to the geoid. Downstream uses ellipsoidal height.
        if datum != 61:
            raise ValueError(f"{path.name} 含未支持的定位基准代码 {datum}")
        records.append((week, ms * 0.001, kind, lat, lon, height + undulation, sn, se, sh, buf[53]))
    if not records:
        raise ValueError(f"{path.name} 缺少有效的 BESTPOS 记录")
    rows = np.asarray(records)
    if not np.isfinite(rows).all():
        raise ValueError(f"{path.name} 有无效坐标或标准差")
    _, first = np.unique(rows[:, 0] * WEEK + rows[:, 1], return_index=True)
    rows = rows[first]
    return Positions(
        rows[:, 0].astype(int),
        rows[:, 1],
        rows[:, 2].astype(int),
        rows[:, 3:6],
        rows[:, 6:9],
        rows[:, 9].astype(int),
        counts["bad_crc"],
    )


def read_imu(path):
    with path.open("rb") as f:
        header = f.read(512)
        if len(header) != 512 or header[:9] != b"$IMURAW\x00\x00":
            raise ValueError(f"{path.name} 不是小端 IMR")
        _, gyro_increment, acc_increment, rate, sg, sa, clock, _, shift = struct.unpack_from("<d2i3d2id", header, 9)
        if not (rate > 0 and sg > 0 and sa > 0 and clock == 2 and gyro_increment == acc_increment == 1):
            raise ValueError("本版支持 GPS 周秒、角增量和速度增量型 D-LiDAR2000 IMR")
        if (path.stat().st_size - 512) % IMR_TYPE.itemsize:
            raise ValueError(f"{path.name} 的最后一条 IMU 记录不完整")
        a = np.fromfile(f, dtype=IMR_TYPE)
    t = a["time"] + shift
    if len(t) < 2 or not np.isfinite(t).all() or np.any(np.diff(t) <= 0):
        raise ValueError(f"{path.name} 有时间倒跳或记录不足，请按连续时段分段处理")
    # 厂家机体坐标 X右 Y前 Z上，机体至 IMU 绕 Z 轴 -90°。下游采用前右下。
    axis = np.array([-1.0, 1.0, -1.0])
    return Imu(t, np.deg2rad(a["gyro"] * sg) * axis, a["acc"] * sa * axis, rate)


def lvx_time(packet):
    if len(packet) < 19 or packet[0:2] != b"\x00\x05" or packet[9:11] != b"\x03\x07":
        raise ValueError("需要 GPS 同步的 Livox Avia 三回波直角坐标包（类型 7）")
    year, month, day, hour, microsec = struct.unpack_from("<4BI", packet, 11)
    stamp = date(2000 + year, month, day)
    if stamp.year < 2017 or hour >= 24 or microsec >= 3600000000:
        raise ValueError(f"超出支持的 LVX 时间范围 {stamp} {hour}h")
    seconds = (stamp - GPS_EPOCH).days * 86400 + hour * 3600 + UTC_OFFSET
    week, sow = divmod(seconds, WEEK)
    return week, sow + microsec * 1e-6


def cut_off(path, window=2 * 1024 * 1024):
    """True if the last frame says that the file should be longer, as after an interrupted copy.

    Every frame starts with its own file position and its end, so its header can be found in the tail.
    """
    size = path.stat().st_size
    begin = max(LVX_HEADER, size - window)
    with path.open("rb") as f:
        f.seek(begin)
        tail = f.read()
    found = []
    for shift in range(8):
        values = np.frombuffer(tail, "<u8", (len(tail) - shift) // 8, shift)
        found.extend(shift + 8 * np.flatnonzero(values == begin + shift + 8 * np.arange(len(values), dtype="u8")))
    if not found or max(found) + 16 > len(tail):
        return False
    return struct.unpack_from("<Q", tail, max(found) + 8)[0] > size


def lvx_info(path):
    if path.stat().st_size < LVX_HEADER + 24 + LVX_PACKET or cut_off(path):
        raise ValueError(f"{path.name} 不完整，可能是复制中断，请从设备重新复制这个文件")
    with path.open("rb") as f:
        h = f.read(LVX_HEADER)
        if (
            len(h) != LVX_HEADER
            or h[:10] != b"livox_tech"
            or h[16:18] != b"\x01\x01"
            or h[28] != 1
            or h[61] != 0
            or h[62] != 7
        ):
            raise ValueError(f"{path.name} 不是 Livox Avia 的 LVX 1.1 文件")
        serial = h[29:45].split(b"\0", 1)[0].decode("ascii")
        f.seek(24, 1)
        week, start = lvx_time(f.read(19))
        f.seek(-LVX_PACKET, 2)
        last_week, end = lvx_time(f.read(19))
    if last_week != week or end < start:
        raise ValueError(f"{path.name} 的时间跨 GPS 周或倒退，无法连续解算")
    return week, start, end + 29 * PULSE_SECONDS, serial


def list_files(root):
    files = defaultdict(list)
    if not root.is_dir():
        raise ValueError(f"数据目录不可用 {root}")
    for p in root.rglob("*"):
        suffix = p.suffix.lower()
        if (suffix in {".lvx", ".imr", ".fmnav", ".fmcompb"} or p.name.lower().endswith("_base.o")) and p.is_file():
            files[suffix].append(p)
    return files


@lru_cache(maxsize=256)
def _byte_compare(left, right, size, mtime_left, mtime_right):
    # The stat values are part of the cache key. Compare file contents, not just names.
    with left.open("rb") as a, right.open("rb") as b:
        for _ in range(0, size, 4 * 1024 * 1024):
            if a.read(4 * 1024 * 1024) != b.read(4 * 1024 * 1024):
                return False
        return a.tell() == b.tell() == size


def same_record(left, right):
    if left == right:
        return True
    if left.name.lower() != right.name.lower():
        return False
    a, b = left.stat(), right.stat()
    return a.st_size == b.st_size and _byte_compare(left, right, a.st_size, a.st_mtime_ns, b.st_mtime_ns)


def station_for(nav):
    path = nav.with_name(nav.stem + "_base.o")
    return path if path.is_file() else None


def unique_pos(candidates, nearby):
    unique = []
    # A complete duplicate with co-named base data takes priority. Two different
    # reference files for the same rover remain ambiguous.
    for path in sorted(candidates, key=lambda p: (station_for(p) is None, nearby not in p.parents, len(p.parts), p)):
        base = station_for(path)
        if not any(
            same_record(path, prev)
            and same_record(path.with_suffix(".fmcompb"), prev.with_suffix(".fmcompb"))
            and (base is None or (station_for(prev) is not None and same_record(base, station_for(prev))))
            for prev in unique
        ):
            unique.append(path)
    return unique


# A local installation can provide independently verified flight heights.
# The public application carries no preselected flights.
CONFIRMED_80 = frozenset(PROFILE.get('confirmed', []))
EXCLUDED_FLIGHTS = frozenset(PROFILE.get('excluded', []))
ALTITUDE = re.compile(r'(?<![\d.])([1-9]\d{1,2})(?:\.0+)?\s*(?:米|[mM](?![a-zA-Z0-9]))')


def nominal_height(file):
    # The closest labelled directory describes the sensor record. Never use a file stem or date as height.
    for folder in Path(file).parents:
        labels = {int(v) for v in ALTITUDE.findall(folder.name)}
        if labels:
            return labels
    return set()


def accepts_80(name, files):
    if name in EXCLUDED_FLIGHTS:
        return False
    if name in CONFIRMED_80:
        return True
    labels = set()
    for f in files:
        if Path(f).suffix.lower() in {'.lvx', '.fmnav', '.imr'}:
            labels.update(nominal_height(f))
    return labels == {80}


def result_is_80(meta):
    return accepts_80(meta.get('flight', ''), (a['path'] for a in meta.get('inputs', [])))


def discover(files, skipped):
    """Group strips into flights and match each with its IMU and navigation files.

    `files` maps suffixes to paths, as returned by `list_files`. Flights at another height go to `skipped`.
    Returns the complete flights and a list of problems.
    """

    def omit(name):
        skipped.append(dict(flight=name, reason="仅处理 80 米激光雷达。该架次未确认是 80 米任务。"))

    groups = defaultdict(list)
    for path in sorted(files[".lvx"]):
        m = LASER_NAME.fullmatch(path.name)
        if m:
            groups[m["flight"]].append((int(m["strip"]), int(m["part"] or 1), path))
    if not groups:
        raise ValueError("未找到匹配的原始 D-LiDAR2000 航带，请选包含 LVX、IMR 和 POS 的共同目录")
    for name in list(groups):
        if name in EXCLUDED_FLIGHTS:
            omit(name)
            del groups[name]
    sensors, unusable = {}, {}
    if not groups:
        return {}, []
    for path in files[".fmnav"]:
        if not path.with_suffix(".fmcompb").is_file():
            unusable[path] = f"{path.name} 缺少同名的 .fmcompb 观测文件"
            continue
        try:
            pos = read_positions(path)
            sensors[path] = (pos.week, pos.time)
        except (ValueError, OSError, struct.error) as exc:
            unusable[path] = str(exc)
    issues = []
    result = {}
    for name, group in sorted(groups.items()):
        try:
            strips = defaultdict(list)
            previous, serial, week, first = None, None, None, None
            for strip, part, path in sorted(group):
                if part != len(strips[strip]) + 1:
                    raise ValueError(f"第 {strip} 条航带有重复文件或缺少分段。若目录中有多份备份，请只选其中一份")
                w, start, end, sn = lvx_info(path)
                if previous is None:
                    first, week, serial = start, w, sn
                if week != w or serial != sn or (previous is not None and start <= previous):
                    raise ValueError("各航带的采集时间或雷达序列号不一致，可能混入了其他架次的文件")
                previous = end
                strips[strip].append(path)
            if sorted(strips) != list(range(1, len(strips) + 1)):
                missing = sorted(set(range(1, max(strips) + 1)) - set(strips))
                raise ValueError(f"缺少第 {'、'.join(map(str, missing))} 条航带的 LVX 文件，请补齐后重新扫描")
            matches = [x for x in files[".imr"] if x.name.lower().startswith(name.lower() + "_imu_")]
            if not matches:
                raise ValueError("缺少本架次的 IMR 惯导文件")
            if len(matches) > 1:
                raise ValueError(f"找到 {len(matches)} 份本架次的 IMR 惯导文件，请只保留一份")
            candidates = []
            for path, (weeks, times) in sensors.items():
                sow = times[weeks == week]
                if sow.size and sow.min() <= first and sow.max() >= previous:
                    candidates.append(path)
            if len(candidates) > 1:
                candidates = unique_pos(candidates, matches[0].parent)
            if not candidates:
                own = [reason for p, reason in unusable.items() if p.name.lower().startswith(name.lower())]
                raise ValueError(own[0] if own else "没有定位文件覆盖本架次的扫描时间，请补充 .fmnav 和同名的 .fmcompb")
            if len(candidates) > 1:
                names = "、".join(p.name for p in candidates[:3])
                raise ValueError(f"有 {len(candidates)} 份不同的定位文件覆盖本架次（{names}），请在定位数据中指定一份")
            path = candidates[0]
            if not accepts_80(name, [path, matches[0], *(q for values in strips.values() for q in values)]):
                omit(name)
                continue
            result[name] = Flight(
                name,
                dict(strips),
                first,
                previous,
                week,
                serial,
                matches[0],
                path,
                path.with_suffix(".fmcompb"),
                station_for(path),
            )
        except (ValueError, OSError, struct.error) as exc:
            issues.append(f"{name} {exc}")
    # A navigation file that belongs to a listed flight is already part of its reason.
    general = [
        reason for p, reason in unusable.items() if not any(p.name.lower().startswith(n.lower()) for n in groups)
    ]
    return result, general + issues


def select_positions(flight, imu):
    pos = read_positions(flight.nav)
    valid = (pos.week == flight.week) & (pos.quality == 50) & (pos.sd > 0).all(axis=1)
    valid &= (pos.time >= imu.time[0]) & (pos.time <= imu.time[-1])
    if not valid.any():
        raise ValueError("扫描时段没有 RTK 固定解，无法确定绝对坐标")
    fixed = pos.selection(valid)
    split = np.flatnonzero(np.diff(fixed.time) > 1.0) + 1
    # 不对长失锁区间进行位置外推。选完整覆盖航测的那一段。
    for indices in np.split(np.arange(len(fixed.time)), split):
        if fixed.time[indices[0]] <= flight.start and fixed.time[indices[-1]] >= flight.end:
            fixed = fixed.selection(indices)
            break
    else:
        raise ValueError("RTK 固定解有中断，没有连续覆盖全部航带")
    span = (imu.time >= fixed.time[0]) & (imu.time <= fixed.time[-1])
    if np.max(np.diff(imu.time[span])) > 1.5 / imu.rate:
        raise ValueError("扫描时段内 IMU 数据有丢帧，无法连续解算")
    return fixed
