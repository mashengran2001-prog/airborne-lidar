"""Decode Livox Avia LVX 1.1 triple returns and georeference each pulse at its firing time."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import struct
import xml.etree.ElementTree as ET

import laspy
import numpy as np
from pyproj import CRS, Proj
from scipy.spatial.transform import Rotation

from navigation import A, ECC2
from survey import LVX_HEADER, LVX_PACKET, PULSE_SECONDS, lvx_time

RETURN = np.dtype([("xyz", "<i4", 3), ("strength", "u1"), ("tag", "u1")])
PACKET = np.dtype([
    ("device", "u1"), ("version", "u1"), ("other", "u1", 3), ("status", "<u4"),
    ("clock", "u1"), ("kind", "u1"), ("ymdh", "u1", 4), ("us", "<u4"),
    ("returns", RETURN, (30, 3))
])
PULSE_TIME = np.arange(30, dtype="f8") * PULSE_SECONDS
from runtime_portable import DEVICE as DEFAULT_DEVICE,PROFILE
DEFAULT_FOV = 35.0


@dataclass
class Mount:
    name: str
    bore: np.ndarray
    lever: np.ndarray
    optics: np.ndarray


def read_mount(file, serial):
    root = ET.parse(file).getroot()
    device = root if root.tag == "Device" else root.find(".//Device")
    if device is None or device.findtext("DeviceType") != "D-LiDAR2000":
        raise ValueError("检校文件中缺少 D-LiDAR2000 设备参数")
    name = device.findtext("DeviceID")
    if name in PROFILE.get('devices',{}) and serial!=PROFILE['devices'][name]:
        raise ValueError(f"当前检校文件对应的扫描头与 LVX 中的 {serial} 不一致")
    axes = [int(device.findtext("DeviceCoordinate/Direction"+x)) for x in "XYZ"]
    if axes != [5, 4, 1]:
        raise ValueError(f"本机载荷安装方向为 [5, 4, 1]，实际文件为 {axes}")
    correction = device.find("CorrenctionParams")
    roll, pitch, yaw, x, y, z = [float(correction.findtext(field)) for field in
                                ("Roll", "Pitch", "Yaw", "X", "Y", "Z")]
    bore = Rotation.from_euler("xyz", [roll, pitch, -yaw]).as_matrix()
    optics = device.find("LidarCParams")
    if optics.findtext("Model") != "2" or optics.findtext("Enable") != "1":
        raise ValueError("需要本机启用的 2 号扫描角检校模型")
    poly = np.array([float(optics.findtext(f"P{i}")) for i in range(1, 4)])
    return Mount(name, bore, np.array([y, x, -z]), poly)


def packets(path):
    with path.open("rb", buffering=4*1024*1024) as f:
        f.seek(LVX_HEADER)
        size = path.stat().st_size
        group = []
        payload_size = 0
        while f.tell() < size:
            offset = f.tell()
            buf = f.read(24)
            if len(buf) != 24:
                raise ValueError(f"{path.name} 在 {offset} 处帧头截断")
            start, end, frame = struct.unpack("<3Q", buf)
            length = end - offset - 24
            if start != offset or end > size or length < 0 or length % LVX_PACKET:
                raise ValueError(f"{path.name} 第 {frame} 帧结构异常，请检查 LVX 完整性")
            if length:
                group.append(f.read(length))
                payload_size += length
            if payload_size >= 10*1024*1024 or (end == size and group):
                data = np.frombuffer(b"".join(group), dtype=PACKET)
                if np.any((data["device"] != 0) | (data["version"] != 5) |
                          (data["clock"] != 3) | (data["kind"] != 7)):
                    raise ValueError(f"{path.name} 出现异型包或未同步时标")
                yield data
                group.clear()
                payload_size = 0


def packet_times(pkts, expected_week):
    # Several survey lines cross a UTC hour. The first packet after the change
    # uses the new hour and a new sub-hour microsecond counter.
    time = np.empty(len(pkts))
    stamps = pkts["ymdh"]
    boundaries = np.flatnonzero(np.any(stamps[1:] != stamps[:-1], axis=1))+1
    for left, right in zip(np.r_[0, boundaries], np.r_[boundaries, len(pkts)]):
        week, t0 = lvx_time(pkts[left].tobytes()[:19])
        if expected_week != week:
            raise ValueError("扫描与 GNSS 的 GPS 周不匹配")
        time[left:right] = (t0 - float(pkts["us"][left])*1e-6) + pkts["us"][left:right]*1e-6
    return time


def decode(pkts, times, optics, counts):
    returns = pkts["returns"].reshape(-1, 3)
    coord = returns["xyz"]
    nonzero = np.any(coord != 0, axis=-1)
    valid = nonzero & (coord[:, :, 0] > 0)
    # 35 degrees is the D-LiDAR2000 acquisition workflow's half field of view.
    valid &= np.abs(coord[:, :, 1].astype("f8")) <= np.tan(np.deg2rad(DEFAULT_FOV)) * coord[:, :, 0]
    counts["packets"] += len(pkts)
    counts["pulses"] += len(returns)
    counts["nonzero_returns"] += int(nonzero.sum())
    counts["outside_fov"] += int(nonzero.sum() - valid.sum())
    idx, echo = np.nonzero(valid)
    if not idx.size:
        return None
    t = times[idx // 30] + PULSE_TIME[idx % 30]
    selected = returns[idx, echo]
    x, y, z = selected["xyz"].astype("f8").T * .001
    # Signed fan-angle correction for the device's model 2. The central 5° use
    # the measured angle; the polynomial is in 10^-5 degrees outside this band.
    theta = np.rad2deg(np.arctan2(y, x))
    delta = np.deg2rad(np.sign(theta) * np.polyval(optics, theta) * 1e-5)
    delta[np.abs(theta) <= 5] = 0
    cs, sn = np.cos(delta), np.sin(delta)
    sensor = np.column_stack([z, -y*cs-x*sn, x*cs-y*sn])
    n = np.sum(valid, axis=1, dtype=np.uint8)[idx]
    ordinal = np.cumsum(valid, axis=1, dtype=np.uint8)[idx, echo]
    counts["points"] += len(t)
    counts["multiple_returns"] += int(np.count_nonzero(ordinal > 1))
    return t, sensor, -theta, selected, n, ordinal


class Mapping:
    def __init__(self, track, mount, epsg):
        self.time = track[:, 0]
        self.crs = CRS.from_epsg(epsg)
        if not self.crs.is_projected or self.crs.axis_info[0].unit_conversion_factor != 1:
            raise ValueError("请使用以米为单位的投影坐标系")
        proj = Proj(self.crs)
        lat, lon, height = track[:, 1:4].T
        e, n = proj(lon, lat, radians=True, errcheck=True)
        factors = proj.get_factors(np.degrees(lon), np.degrees(lat), errcheck=True)
        gamma = np.deg2rad(factors.meridian_convergence)
        root = np.sqrt(1 - ECC2*np.sin(lat)**2)
        rn = A / root
        rm = A*(1-ECC2) / root**3
        # Scale local ground distances onto the projection plane at the sensor height.
        ke = factors.parallel_scale * rn / (rn + height)
        kn = factors.meridional_scale * rm / (rm + height)
        if np.max(np.abs(ke-kn)) > 1e-5 or not np.isfinite(ke).all():
            raise ValueError("请选覆盖测区的等角投影，例如本地高斯投影或 UTM")
        cs, sn = np.cos(gamma), np.sin(gamma)
        grid = np.zeros((len(track), 3, 3))
        grid[:, 0, 0] = -sn*kn
        grid[:, 0, 1] = cs*ke
        grid[:, 1, 0] = cs*kn
        grid[:, 1, 1] = sn*ke
        grid[:, 2, 2] = -1
        pose = grid @ Rotation.from_euler("xyz", track[:, 7:10]).as_matrix()
        self.origin = np.column_stack([e, n, height]) + pose @ mount.lever
        self.rotation = pose @ mount.bore
        self.offsets = np.floor(np.median(self.origin, axis=0)/1000) * 1000
        self.optics = mount.optics
        self.epsg = epsg

    def locate(self, times, sensor):
        if times.min() < self.time[0] or times.max() > self.time[-1]:
            raise ValueError("导航轨迹未覆盖扫描时刻，无法外推")
        idx = np.searchsorted(self.time, times).clip(1, len(self.time)-1)
        weight = ((times - self.time[idx-1])/(self.time[idx]-self.time[idx-1]))[:, None]
        start = self.origin[idx-1] + np.einsum("nij,nj->ni", self.rotation[idx-1], sensor)
        end = self.origin[idx] + np.einsum("nij,nj->ni", self.rotation[idx], sensor)
        xyz = start + weight*(end-start)
        # Ellipsoidal height includes curvature from horizontal displacement.
        delta = xyz[:, :2]-self.origin[idx, :2]
        xyz[:, 2] += np.sum(delta*delta, axis=1)/(2*A)
        return xyz

    def header(self):
        header = laspy.LasHeader(point_format=6, version="1.4")
        header.scales = np.full(3, .001)
        header.offsets = self.offsets
        header.system_identifier = "D-LiDAR2000"
        header.generating_software = "Airborne LiDAR"
        header.add_crs(self.crs)
        return header


def write_strip(mapping, paths, strip, week, target):
    counts = Counter()
    first, last = None, None
    if not 1 <= strip <= 65535:
        raise ValueError("航带编号超出 LAS 的记录范围")
    header = mapping.header()
    with laspy.open(target, mode="w", header=header) as out:
        for path in paths:
            for group in packets(path):
                times = packet_times(group, week)
                if first is None:
                    first = float(times[0])
                if last is not None and times[0] <= last:
                    raise ValueError(f"{path.name} 存在时间重复的分段")
                if np.any(np.diff(times) <= 0):
                    raise ValueError(f"{path.name} 存在时间倒跳的激光数据包")
                last = float(times[-1])
                result = decode(group, times, mapping.optics, counts)
                if result is None:
                    continue
                t, sensor, angle, selected, n, ordinal = result
                xyz = mapping.locate(t, sensor)
                rec = laspy.ScaleAwarePointRecord.zeros(len(t), header=header)
                integer = np.rint((xyz-mapping.offsets)*1000)
                if np.abs(integer).max() > 2147483647:
                    raise ValueError("扫描坐标超出毫米级 LAS 的可表示范围")
                rec.X, rec.Y, rec.Z = integer.astype("i4").T
                rec.gps_time = t
                rec.intensity = selected["strength"].astype("u2") * 256
                rec.scan_angle = np.rint(angle/.006).astype("i2")
                rec.point_source_id[:] = strip
                rec.user_data = selected["tag"]
                rec.classification[:] = 1
                rec.return_number = ordinal
                rec.number_of_returns = n
                out.write_points(rec)
    if counts["points"] == 0:
        raise ValueError(f"航带 {strip} 无有效回波")
    return {**counts, "strip": strip, "first_s": first, "last_s": last + PULSE_TIME[-1],
            "files": [str(x) for x in paths]}
