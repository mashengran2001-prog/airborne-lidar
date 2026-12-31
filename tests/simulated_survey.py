"""A simulated D-LiDAR2000 survey with known truth, so that the whole program can be tested without flight data.

Writes the same kinds of files as the payload: LVX 1.1 strips with triple returns, IMR inertial records, FMNAV
and FMCOMPB receiver logs and a calibration XML. The byte layouts are those that the program reads. Two
overlapping flights at 80 m cover rolling grassland with a gully, shrubs and three sheds. The second flight has a
height offset of 2.8 cm, as separate RTK sessions have. Terrain, trajectory, mounting errors and noise are known,
which allows results to be compared with the truth.

    python tests/simulated_survey.py D:\\demo --small

It tests the program, not the accuracy of the real instrument: noise levels are plausible assumptions.
"""

import argparse
import json
import struct
import sys
import zlib
from datetime import date
from functools import partial
from pathlib import Path

import numpy as np
from scipy.interpolate import CubicSpline
from scipy.ndimage import gaussian_filter1d
from scipy.spatial.transform import Rotation

LAT0, LON0, H0 = 42.25, 114.62, 1300.0
IMU_HZ, FIX_HZ = 200.0, 10.0
SPEED, AGL, SPACING = 8.0, 80.0, 45.0
SERIAL = '3GGDJ6K00100SIM'
BORE_XML = dict(Roll=0.0031, Pitch=-0.0042, Yaw=0.0057, X=0.012, Y=0.034, Z=0.081)
OPTICS = (0.5, 3.0, 100.0)


def crc(buf):
    return zlib.crc32(buf, 0xFFFFFFFF) ^ 0xFFFFFFFF


def oem(msg, week, ms, payload):
    head = b'\xaa\x44\x12\x1c' + struct.pack('<HBBHHBBHI', msg, 0, 32, len(payload), 0, 160, 180, week, ms)
    head += b'\0' * (28 - len(head))
    return head + payload + struct.pack('<I', crc(head + payload))


class Site:
    """Ground, canopy and sheds in local metres east/north of the projected site origin."""

    def __init__(self, seed=7, extent=420.0):
        rng = np.random.default_rng(seed)
        self.cell = 0.1
        n = int(2 * extent / self.cell)
        self.extent = extent
        canopy = np.zeros((n, n), 'f4')
        self.shrubs = []
        for _ in range(520):
            x, y = rng.uniform(-extent + 5, extent - 5, 2)
            big = rng.random() < 0.09
            r = rng.uniform(1.2, 2.6) if big else rng.uniform(0.35, 1.3)
            h = rng.uniform(3.1, 6.0) if big else rng.uniform(0.55, 1.9)
            self.shrubs.append((x, y, r, h))
            i0, i1 = [int((y + s * r + extent) / self.cell) for s in (-1, 1)]
            j0, j1 = [int((x + s * r + extent) / self.cell) for s in (-1, 1)]
            yy, xx = np.mgrid[i0 : i1 + 1, j0 : j1 + 1]
            d2 = ((xx + 0.5) * self.cell - extent - x) ** 2 + ((yy + 0.5) * self.cell - extent - y) ** 2
            top = h * np.sqrt(np.clip(1 - d2 / r**2, 0, 1))
            canopy[i0 : i1 + 1, j0 : j1 + 1] = np.maximum(canopy[i0 : i1 + 1, j0 : j1 + 1], top)
        self.canopy = canopy
        # x0, x1, y0, y1, eave height above the local ground at the centre, roof slope along x
        self.sheds = [
            (-12.0, 6.0, 30.0, 41.0, 2.9, 0.06),
            (52.0, 60.0, -28.0, -18.0, 3.6, 0.0),
            (-70.0, -58.0, -8.0, 0.0, 2.4, 0.03),
        ]

    def ground(self, x, y):
        return (
            0.018 * x
            - 0.011 * y
            + 1.6 * np.sin(x / 47.0) * np.cos(y / 61.0)
            + 0.5 * np.sin((x + 2 * y) / 23.0)
            - 2.4 * np.exp(-(((x - 0.45 * y - 25.0) / 4.5) ** 2))
            + 0.05 * np.sin(x / 1.9) * np.sin(y / 2.3)
        )

    def top(self, x, y):
        i = np.floor((y + self.extent) / self.cell).astype('i8')
        j = np.floor((x + self.extent) / self.cell).astype('i8')
        ok = (i >= 0) & (j >= 0) & (i < self.canopy.shape[0]) & (j < self.canopy.shape[1])
        out = np.zeros(len(x), 'f4')
        out[ok] = self.canopy[i[ok], j[ok]]
        return out

    def roof(self, k, x, y):
        x0, x1, y0, y1, h, slope = self.sheds[k]
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        return self.ground(np.array([cx]), np.array([cy]))[0] + h + slope * (x - cx)


class Path3:
    """Smooth multirotor flight: static start, climb, serpentine lines."""

    def __init__(self, t0, lines, line_s, first_xy, base_heading, seed, line_gap_sign=1):
        rng = np.random.default_rng(seed)
        turn_rate = 2 * SPEED / SPACING
        turn_s = np.pi / turn_rate
        seg = [
            (8, 0, 0, 0),
            (13, 0, 0, -AGL / 13),
            (4, 1, 0, 0),
            (4, 1, 0.35, 0),
            (8, 1, -0.35, 0),
            (4, 1, 0.35, 0),
            (6, 1, 0, 0),
        ]
        self.windows = []
        t = sum(s[0] for s in seg)
        for i in range(lines):
            self.windows.append((t + 1.2, t + line_s - 1.2))
            seg.append((line_s, 1, 0, 0))
            t += line_s
            if i < lines - 1:
                side = line_gap_sign * (1 if i % 2 == 0 else -1)
                seg.append((turn_s, 1, side * turn_rate, 0))
                t += turn_s
        seg.append((8, 1, 0, 0))
        dt = 1 / 1000
        total = sum(s[0] for s in seg)
        self.t = t0 + np.arange(int(total / dt) + 1) * dt
        rel = self.t - t0
        edges = np.cumsum([s[0] for s in seg])
        k = np.searchsorted(edges, rel, side='right').clip(max=len(seg) - 1)

        def smooth(v):
            return gaussian_filter1d(np.array([s[v] for s in seg], float)[k], 0.25 / dt, mode='nearest')

        def integrate(v):
            return np.r_[0, np.cumsum((v[1:] + v[:-1]) / 2 * dt)]

        speed, rate, sink = smooth(1) * SPEED, smooth(2), smooth(3)
        heading = base_heading + integrate(rate)
        ph = rng.uniform(0, 6.28, 6)
        still = gaussian_filter1d((rel > 21).astype(float), 1 / dt, mode='nearest')
        vn, ve = speed * np.cos(heading), speed * np.sin(heading)
        vd = sink + still * 0.12 * np.sin(0.5 * rel + ph[0])
        self.vel = np.column_stack([vn, ve, vd])
        self.pos = np.column_stack([integrate(vn), integrate(ve), integrate(vd)])
        begin = np.searchsorted(rel, self.windows[0][0])
        self.pos[:, 0] += first_xy[1] - self.pos[begin, 0]
        self.pos[:, 1] += first_xy[0] - self.pos[begin, 1]
        roll = np.arctan(speed * rate / 9.8) * 0.7 + still * np.deg2rad(1.1) * np.sin(1.9 * rel + ph[1])
        pitch = np.deg2rad(-5.5) * speed / SPEED + still * np.deg2rad(0.8) * np.sin(1.45 * rel + ph[2])
        yaw = heading + still * np.deg2rad(1.2) * np.sin(0.37 * rel + ph[3])
        self.angles = np.column_stack([roll, pitch, yaw])
        self.windows = [(t0 + a, t0 + b) for a, b in self.windows]


def satellites(times, week_epoch, frame, receiver, carrier):
    """A simple 24-satellite GPS constellation expressed as broadcast messages."""
    out = {}
    toe = float(np.floor(times.mean() / 7200) * 7200)
    for plane in range(6):
        for slot in range(4):
            prn = plane * 4 + slot + 1
            orbit = (
                toe,
                26560000.0 + 900 * prn,
                4.3e-9,
                (slot * np.pi / 2 + plane * 0.7 + 1.1) % (2 * np.pi),
                0.004 + 0.0003 * prn,
                0.6 + 0.11 * prn,
                1e-6,
                2e-6,
                210.0,
                15.0,
                4e-8,
                -3e-8,
                np.deg2rad(55 + 0.1 * plane),
                2e-10,
                plane * np.pi / 3,
                -8e-9,
            )
            clock = (toe, 0.0, 1e-5 * prn, 1e-12, 0.0)
            xyz, _ = carrier.satellite(times[[0, -1]], orbit, clock)
            los = (xyz - receiver[[0, -1]]) @ frame.basis.T
            elev = np.rad2deg(np.arcsin(-los[:, 2] / np.linalg.norm(los, axis=1)))
            if elev.min() > 12:
                out[prn] = (orbit, clock)
    return out


def write_gnss(folder, stem, week, times, truth_xyz, fixed_llh, sd, frame, carrier, rng):
    from navigation import EARTH_RATE

    C = carrier.C
    nav, raw = [], []
    sats = satellites(times, week, frame, truth_xyz, carrier)
    first = int(times[0] * 1000)
    for prn, (orbit, clock) in sats.items():
        body = bytearray(224)
        struct.pack_into('<I', body, 0, prn)
        struct.pack_into('<16d', body, 32, *orbit)
        struct.pack_into('<5d', body, 164, *clock)
        raw.append(oem(7, week, first, bytes(body)))
    rx_clock = 1e-4 * C + np.cumsum(rng.normal(0, 0.4, len(times)))
    ranges, phases = {}, {}
    for prn, (orbit, clock) in sats.items():
        travel = np.full(len(times), 0.072)
        for _ in range(5):
            xyz, bias = carrier.satellite(times - travel, orbit, clock)
            travel = np.linalg.norm(xyz - truth_xyz, axis=1) / C
        # Transmission time as recovered from the pseudorange must match, so iterate with clocks included.
        pseudo = travel * C
        for _ in range(4):
            xyz, bias = carrier.satellite(times - pseudo / C, orbit, clock)
            theta = EARTH_RATE * np.linalg.norm(xyz - truth_xyz, axis=1) / C
            x = xyz[:, 0] * np.cos(theta) + xyz[:, 1] * np.sin(theta)
            y = xyz[:, 1] * np.cos(theta) - xyz[:, 0] * np.sin(theta)
            dist = np.linalg.norm(np.column_stack([x, y, xyz[:, 2]]) - truth_xyz, axis=1)
            pseudo = dist
        ranges[prn] = dist - C * bias + rng.normal(0, 0.3, len(times))
        phases[prn] = dist - C * bias + rx_clock + rng.normal(0, 0.002, len(times)) + 1000 * prn
    lam = carrier.WAVELENGTH
    for i, t in enumerate(times):
        ms = int(round(t * 1000))
        lat, lon, h = fixed_llh[i]
        und = -12.34
        body = (
            struct.pack('<IIdddfIfff', 0, 50, lat, lon, h - und, und, 61, *sd[i])
            + b'0001'
            + struct.pack('<ff', 1.0, 0.0)
            + bytes([22, 20, 18, 16, 0, 6, 0, 3])
        )
        nav.append(oem(42, week, ms, body))
        rec = struct.pack('<I', len(sats))
        for prn in sats:
            adr = int(round(-phases[prn][i] * 256 / lam)) & 0xFFFFFFFF
            adr = adr - (1 << 32) if adr >= 1 << 31 else adr
            full = int(round(ranges[prn][i] * 128))
            hi, lo = divmod(full, 1 << 28)
            ch = bytearray(24)
            struct.pack_into('<I', ch, 0, 0x1400)
            struct.pack_into('<I', ch, 7, (lo << 4) & 0xFFFFFFFF)
            struct.pack_into('<B', ch, 11, hi)
            struct.pack_into('<i', ch, 12, adr)
            struct.pack_into('<B', ch, 17, prn)
            struct.pack_into('<I', ch, 18, int((60 + i / FIX_HZ) * 32) & 0x1FFFFF)
            rec += bytes(ch)
        raw.append(oem(140, week, ms, rec))
    (folder / (stem + '.fmnav')).write_bytes(b''.join(nav))
    (folder / (stem + '.fmcompb')).write_bytes(b''.join(raw))
    return sorted(sats)


def write_imr(path, imu_t, dtheta, dv, rng):
    sg, sa = 1e-8, 1e-9
    axis = np.array([-1.0, 1.0, -1.0])
    dt = 1 / IMU_HZ
    scale = np.array([210.0, -160.0, 90.0, -120.0, 180.0, 140.0]) * 1e-6
    bg = np.deg2rad([0.008, -0.011, 0.006])
    ba = np.array([0.013, -0.017, 0.021])
    da = (dtheta + bg * dt + rng.normal(0, np.deg2rad(0.12) / 60 * np.sqrt(dt), dtheta.shape)) / (1 + scale[:3])
    dv = (dv + ba * dt + rng.normal(0, 0.0022 * np.sqrt(dt), dv.shape)) / (1 + scale[3:])
    rec = np.zeros(len(imu_t), np.dtype([('time', '<f8'), ('gyro', '<i4', 3), ('acc', '<i4', 3)]))
    rec['time'] = imu_t
    rec['gyro'] = np.rint(np.rad2deg(da) * axis / sg)
    rec['acc'] = np.rint(dv * axis / sa)
    head = b'$IMURAW\0\0' + struct.pack('<d2i3d2id', 8.9, 1, 1, IMU_HZ, sg, sa, 2, 0, 0.0)
    path.write_bytes(head.ljust(512, b'\0') + rec.tobytes())
    return dict(scale_ppm=(scale * 1e6).tolist())


def device_xml(path):
    b = BORE_XML
    path.write_text(
        f'''<?xml version="1.0" encoding="utf-8"?>
<Device><DeviceType>D-LiDAR2000</DeviceType><DeviceID>SIM-0001</DeviceID>
<DeviceCoordinate><DirectionX>5</DirectionX><DirectionY>4</DirectionY><DirectionZ>1</DirectionZ></DeviceCoordinate>
<CorrenctionParams><Roll>{b['Roll']}</Roll><Pitch>{b['Pitch']}</Pitch><Yaw>{b['Yaw']}</Yaw><X>{b['X']}</X><Y>{b['Y']}</Y><Z>{b['Z']}</Z></CorrenctionParams>
<LidarCParams><Model>2</Model><Enable>1</Enable><P1>{OPTICS[0]}</P1><P2>{OPTICS[1]}</P2><P3>{OPTICS[2]}</P3></LidarCParams></Device>''',
        encoding='utf-8',
    )


def simulate(out, decimate=6, seed=11, small=False, residual_deg=(0.012, -0.015, 0.03), only=None, flat=False):
    """Write the raw files of the survey to `out`/raw and the truth to `out`/truth. Returns the truth record.

    `decimate` keeps every n-th packet of the real pulse rate. `small` shortens the flights. `only` selects
    flights by index. `flat` levels the ground.
    """
    import carrier
    import laser
    import navigation as nv
    import survey

    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    device_xml(out / 'device.xml')
    site = Site()
    if flat:
        site.ground = lambda x, y: 0.02 * np.sin(np.asarray(x) / 7.0) * np.sin(np.asarray(y) / 9.0)
    frame = nv.LocalFrame(np.array([[LAT0, LON0, H0]]))
    day = date(2026, 7, 15)
    week, dow = divmod((day - survey.GPS_EPOCH).days, 7)
    from pyproj import Transformer

    e0, n0 = Transformer.from_crs(4326, 4547, always_xy=True).transform(LON0, LAT0)
    e0, n0 = round(e0), round(n0)
    truth = dict(e0=e0, n0=n0, h0=H0, flights=[], residual_deg=residual_deg)
    plans = [
        dict(
            name='20260715-093000_00011',
            utc=1 * 3600 + 30 * 60,
            lines=3 if small else 5,
            line_s=11 if small else 17,
            xy=(-90.0, -62.0),
            head=np.pi / 2,
            bias=(0.0, 0.0, 0.0),
        ),
        dict(
            name='20260715-103000_00012',
            utc=2 * 3600 + 57 * 60 + 20,
            lines=2 if small else 4,
            line_s=11 if small else 17,
            xy=(-60.0, 48.0),
            head=np.pi / 2,
            bias=(0.006, -0.004, 0.028),
        ),
    ]
    for index, plan in enumerate(plans):
        if only is not None and index not in only:
            continue
        rng = np.random.default_rng(seed + index)
        t0 = dow * 86400 + plan['utc'] + survey.UTC_OFFSET + 0.0
        path = Path3(t0, plan['lines'], plan['line_s'], plan['xy'], plan['head'], seed + 5 * index, -1)
        # Local NED trajectory with the site origin at the projected point (e0, n0).
        lon, lat = Transformer.from_crs(4547, 4326, always_xy=True).transform(e0, n0)
        anchor = frame.to_local(np.array([[lat, lon, H0]]))[0]
        gamma = np.deg2rad((LON0 - 114) * np.sin(np.deg2rad(LAT0)))
        rot = np.array([[np.cos(gamma), np.sin(gamma), 0], [-np.sin(gamma), np.cos(gamma), 0], [0, 0, 1.0]])
        pos = path.pos @ rot + anchor
        vel = path.vel @ rot
        launch = site.ground(np.array([path.pos[0, 1]]), np.array([path.pos[0, 0]]))[0]
        pos[:, 2] -= launch
        ang = path.angles.copy()
        ang[:, 2] -= gamma
        # The IMU samples the 1 kHz path every 5 ms.
        step = int(1000 / IMU_HZ)
        sel = np.arange(1, len(path.t), step)
        t = path.t[sel]
        body = Rotation.from_euler('xyz', ang[sel])
        p, v = pos[sel], vel[sel]
        dt = np.diff(t)[:, None]
        earth = Rotation.from_rotvec(frame.omega * dt)
        dtheta = (body[:-1].inv() * earth * body[1:]).as_rotvec()
        mid = body[:-1] * Rotation.from_rotvec(dtheta / 2)
        fn = (
            np.diff(v, axis=0) / dt
            - frame.gravity((p[1:] + p[:-1]) / 2)
            + 2 * np.cross(frame.omega, (v[1:] + v[:-1]) / 2)
        )
        dv = mid.inv().apply(fn) * dt
        folder = out / 'raw' / '80m' / plan['name']
        (folder / 'POS').mkdir(parents=True, exist_ok=True)
        (folder / 'DATA').mkdir(exist_ok=True)
        (folder / 'IMU').mkdir(exist_ok=True)
        info = write_imr(folder / 'IMU' / (plan['name'] + '_IMU_0001.imr'), t[1:], dtheta, dv, rng)
        # GNSS fixes on exact tenths of a second.
        ft = np.arange(np.ceil(path.t[0] * FIX_HZ) + 2, np.floor(path.t[-1] * FIX_HZ) - 2) / FIX_HZ
        cs_p = CubicSpline(path.t[::5], pos[::5])
        cs_a = CubicSpline(path.t[::5], ang[::5])
        ant = cs_p(ft) + Rotation.from_euler('xyz', cs_a(ft)).apply(nv.ANTENNA)
        wander = np.zeros_like(ant)
        for i in range(1, len(ft)):
            wander[i] = wander[i - 1] * np.exp(-1 / FIX_HZ / 60) + rng.normal(0, [0.007, 0.007, 0.012]) * np.sqrt(
                1 - np.exp(-2 / FIX_HZ / 60)
            )
        noisy = ant + wander + rng.normal(0, [0.004, 0.004, 0.007], ant.shape)
        noisy += np.array([plan['bias'][1], plan['bias'][0], -plan['bias'][2]])
        geo = frame.to_geodetic(noisy)
        llh = np.column_stack([np.rad2deg(geo[:, :2]), geo[:, 2]])
        sd = np.tile([0.011, 0.011, 0.02], (len(ft), 1)) * rng.uniform(0.9, 1.15, (len(ft), 1))
        sats = write_gnss(
            folder / 'POS',
            plan['name'] + '_rover',
            week,
            ft,
            ant @ frame.basis + frame.origin,
            llh,
            sd,
            frame,
            carrier,
            rng,
        )
        # True track for the ray geometry, level frame at the current position.
        geo = frame.to_geodetic(pos)
        local = nv.ecef_to_ned(geo[:, 0], geo[:, 1]) @ frame.basis.T
        att = Rotation.from_matrix(local @ Rotation.from_euler('xyz', ang).as_matrix()).as_euler('xyz')
        track = np.zeros((len(pos), 17))
        track[:, 0] = path.t
        track[:, 1:4] = geo
        track[:, 7:10] = att
        mount = laser.read_mount(out / 'device.xml', SERIAL)
        real = Rotation.from_matrix(mount.bore) * Rotation.from_euler('xyz', residual_deg, degrees=True)
        mount = laser.Mount(mount.name, real.as_matrix(), mount.lever, mount.optics)
        mapping = laser.Mapping(track, mount, 4547)
        labels = folder.parent.parent.parent / 'truth' / plan['name']
        labels.mkdir(parents=True, exist_ok=True)
        np.savez(labels / 'track.npz', track=track, origin=mapping.origin)
        entry = dict(name=plan['name'], week=week, sats=sats, lines=[], **info)
        for number, (ta, tb) in enumerate(path.windows, 1):
            parts = 2 if number == 2 and index == 0 else 1
            cuts = np.linspace(ta, tb, parts + 1)
            for part in range(parts):
                name = f"{plan['name']}_Lidar2000_{number:04d}" + (f'_{part + 1}' if parts > 1 else '') + '.lvx'
                entry['lines'].append(
                    scan(
                        folder / 'DATA' / name,
                        labels / (name[:-4] + '.npz'),
                        mapping,
                        site,
                        e0,
                        n0,
                        cuts[part],
                        cuts[part + 1] - 1e-3,
                        decimate,
                        rng,
                        day,
                        plan['utc'],
                        t0,
                    )
                )
        truth['flights'].append(entry)
        print(
            plan['name'],
            'sats',
            len(sats),
            'lines',
            len(path.windows),
            'pulses',
            sum(k['pulses'] for k in entry['lines']),
            flush=True,
        )
    (out / 'truth.json').write_text(json.dumps(truth, indent=1))
    np.savez(out / 'site.npz', shrubs=np.array(site.shrubs), sheds=np.array(site.sheds))
    return truth


def scan(path, labelfile, mapping, site, e0, n0, ta, tb, decimate, rng, day, utc0, t0):
    from laser import PACKET, PULSE_TIME

    span = 30 * 4.17e-6
    n = int((tb - ta) / (span * decimate))
    packet_t = ta + np.arange(n) * span * decimate
    # Microsecond counter inside the UTC hour, exactly as stored in the packets.
    utc = packet_t - t0 + utc0
    hour = np.floor(utc / 3600).astype(int)
    us = np.rint((utc - hour * 3600) * 1e6).astype('u4')
    packet_t = hour * 3600.0 + us * 1e-6 - utc0 + t0
    header = bytearray(88)
    header[:10] = b'livox_tech'
    header[16:20] = bytes([1, 1, 0, 0])
    struct.pack_into('<I', header, 24, 50)
    header[28] = 1
    header[29:45] = SERIAL.encode().ljust(16, b'\0')
    header[62] = 7
    label_rows = []
    frame_packets = 400
    with path.open('wb') as f:
        f.write(header)
        offset = 88
        frame = 0
        for a in range(0, n, 4000):
            b = min(n, a + 4000)
            tp = packet_t[a:b]
            t = (tp[:, None] + PULSE_TIME).ravel()
            xyz, strength, kind, agl = pulses(t, mapping, site, e0, n0, rng)
            pk = np.zeros(b - a, PACKET)
            pk['version'], pk['clock'], pk['kind'] = 5, 3, 7
            pk['ymdh'] = np.column_stack(
                [np.full(b - a, day.year - 2000), np.full(b - a, day.month), np.full(b - a, day.day), hour[a:b]]
            )
            pk['us'] = us[a:b]
            pk['returns']['xyz'] = xyz.reshape(b - a, 30, 3, 3)
            pk['returns']['strength'] = strength.reshape(b - a, 30, 3)
            pk['returns']['tag'] = 0
            label_rows.append((t, kind, agl))
            for i in range(0, b - a, frame_packets):
                block = pk[i : i + frame_packets].tobytes()
                end = offset + 24 + len(block)
                f.write(struct.pack('<3Q', offset, end, frame))
                f.write(block)
                offset = end
                frame += 1
    np.savez(
        labelfile,
        t=np.concatenate([r[0] for r in label_rows]),
        kind=np.concatenate([r[1] for r in label_rows]),
        agl=np.concatenate([r[2] for r in label_rows]),
    )
    return dict(file=path.name, pulses=int(n * 30), bytes=offset)


def pulses(t, mapping, site, e0, n0, rng):
    """Up to three echoes per pulse in Livox millimetres, with truth kind and height above ground."""
    n = len(t)
    phase = 2 * np.pi * (t - t[0] // 1)
    defl = 17.6 * (np.exp(1j * phase * 121.57) + np.exp(-1j * phase * 77.03))
    ay, az = np.deg2rad(defl.real), np.deg2rad(defl.imag)
    lx, ly, lz = np.ones(n), np.tan(ay), np.tan(az)
    norm = np.sqrt(lx**2 + ly**2 + lz**2)
    lx, ly, lz = lx / norm, ly / norm, lz / norm
    theta = np.rad2deg(np.arctan2(ly, lx))
    delta = np.deg2rad(np.sign(theta) * np.polyval(mapping.optics, theta) * 1e-5)
    delta[np.abs(theta) <= 5] = 0
    cs, sn = np.cos(delta), np.sin(delta)
    unit = np.column_stack([lz, -ly * cs - lx * sn, lx * cs - ly * sn])
    idx = np.searchsorted(mapping.time, t).clip(1, len(mapping.time) - 1)
    w = ((t - mapping.time[idx - 1]) / (mapping.time[idx] - mapping.time[idx - 1]))[:, None]
    O = mapping.origin[idx - 1] * (1 - w) + mapping.origin[idx] * w
    D = (
        np.einsum('nij,nj->ni', mapping.rotation[idx - 1], unit) * (1 - w)
        + np.einsum('nij,nj->ni', mapping.rotation[idx], unit) * w
    )
    X, Y, Z = O[:, 0] - e0, O[:, 1] - n0, O[:, 2] - H0

    def curve(r):
        return (r * r) * (D[:, 0] ** 2 + D[:, 1] ** 2) / (2 * 6378137.0)

    def hit(surface):
        r = (Z - surface(X, Y)) / -D[:, 2]
        for _ in range(9):
            x, y = X + r * D[:, 0], Y + r * D[:, 1]
            r = r + (Z + r * D[:, 2] + curve(r) - surface(x, y)) / -D[:, 2] * 0.97
        return r

    ground_r = hit(site.ground)
    gx, gy = X + ground_r * D[:, 0], Y + ground_r * D[:, 1]
    echo = np.zeros((n, 3))
    kind = np.zeros((n, 3), 'u1')
    agl = np.full((n, 3), np.nan, 'f4')
    solid = np.full(n, np.inf)
    # Sheds: roof first, then walls through a slab test.
    for k, (x0, x1, y0, y1, *_) in enumerate(site.sheds):
        near = (np.abs(gx - (x0 + x1) / 2) < 25) & (np.abs(gy - (y0 + y1) / 2) < 25)
        if not near.any():
            continue
        r = hit(partial(site.roof, k))
        x, y = X + r * D[:, 0], Y + r * D[:, 1]
        on = near & (x >= x0) & (x <= x1) & (y >= y0) & (y <= y1)
        solid[on] = np.minimum(solid[on], r[on])
        with np.errstate(divide='ignore', invalid='ignore'):
            ax = np.sort(np.stack([(x0 - X) / D[:, 0], (x1 - X) / D[:, 0]]), axis=0)
            by = np.sort(np.stack([(y0 - Y) / D[:, 1], (y1 - Y) / D[:, 1]]), axis=0)
        enter, leave = np.maximum(ax[0], by[0]), np.minimum(ax[1], by[1])
        zz = Z + enter * D[:, 2]
        wall = (
            near
            & ~on
            & (enter < leave)
            & (enter < ground_r)
            & (zz < site.roof(k, X + enter * D[:, 0], Y + enter * D[:, 1]))
        )
        solid[wall] = np.minimum(solid[wall], enter[wall])
    built = np.isfinite(solid)
    grass = np.where(rng.random(n) < 0.5, np.minimum(rng.exponential(0.045, n), 0.28), 0.0)
    final = np.where(built, solid, ground_r - grass / -D[:, 2])
    top = site.top(gx, gy) * ~built
    leafy = (top > 0.3) & (rng.random(n) < 0.62)
    leaf_h = top * rng.uniform(0.35, 1.0, n)
    first = np.where(leafy, ground_r - leaf_h / -D[:, 2], final)
    passes = leafy & (leaf_h > 0.5) & (rng.random(n) < 0.5)
    echo[:, 0] = first
    echo[:, 1] = np.where(passes, ground_r, 0)
    kind[:, 0] = np.where(leafy, 3, np.where(built, 6, 2))
    kind[:, 1] = np.where(passes, 2, 0)
    for col in (0, 1):
        r = echo[:, col]
        z = Z + r * D[:, 2] + curve(r)
        agl[:, col] = z - site.ground(X + r * D[:, 0], Y + r * D[:, 1])
    high = rng.random(n) < 2e-5
    low = rng.random(n) < 1e-5
    echo[high, 0] = first[high] - rng.uniform(15, 50, high.sum())
    echo[low, 0] = first[low] + rng.uniform(13, 30, low.sum())
    kind[high, 0], kind[low, 0] = 18, 7
    echo[high | low, 1] = 0
    kind[high | low, 1] = 0
    lost = rng.random(n) < 0.02
    echo[lost] = 0
    kind[lost] = 0
    have = echo > 0
    noisy = np.where(have, echo + rng.normal(0, 0.021, echo.shape), 0)
    xyz = np.rint(noisy[:, :, None] * np.column_stack([lx, ly, lz])[:, None, :] * 1000).astype('i4')
    strength = np.where(
        kind == 2,
        rng.integers(12, 60, echo.shape),
        np.where(kind == 6, rng.integers(40, 140, echo.shape), rng.integers(6, 45, echo.shape)),
    )
    strength[(kind == 18) | (kind == 7)] = rng.integers(1, 4)
    weak = rng.random(n) < 0.004
    strength[weak, 0] = rng.integers(1, 4, int(weak.sum()))
    strength = np.where(have, strength, 0).astype('u1')
    return xyz, strength, np.where(have, kind, 0).astype('u1'), agl


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('out', type=Path)
    ap.add_argument('--decimate', type=int, default=6)
    ap.add_argument('--small', action='store_true')
    ap.add_argument('--only', type=int, nargs='*')
    a = ap.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
    simulate(a.out, a.decimate, small=a.small, only=a.only)
