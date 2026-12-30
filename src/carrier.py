"""GPS L1 相邻历元载波相位差。位置锚点来自飞行时已记录的 RTK 固定解。"""

from collections import defaultdict
from dataclasses import dataclass
import struct

import numpy as np

from navigation import LocalFrame, EARTH_RATE
from survey import gnss_packets, WEEK

C = 299792458.0
WAVELENGTH = C / 1575.42e6
GM = 3.986005e14
PHASE_ROLLOVER = (2**24) * WAVELENGTH
# NovAtel OEM 二进制 GPSEPHEM (7) 和 RANGECMP (140)。
RANGE = np.dtype(
    {
        "names": ["track", "range_lo", "range_hi", "adr", "prn", "lock"],
        "formats": ["<u4", "<u4", "u1", "<i4", "u1", "<u4"],
        "offsets": [0, 7, 11, 12, 17, 18],
        "itemsize": 24,
    }
)


@dataclass
class Carrier:
    step: np.ndarray
    info: np.ndarray
    enabled: np.ndarray
    summary: dict


def ephemeris(payload):
    if len(payload) < 224:
        return None
    (prn,) = struct.unpack_from("<I", payload)
    (health,) = struct.unpack_from("<I", payload, 12)
    orbit = struct.unpack_from("<16d", payload, 32)
    clock = struct.unpack_from("<5d", payload, 164)
    if not 1 <= prn <= 32 or health or not 2.5e7 < orbit[1] < 2.8e7:
        return None
    return prn, orbit, clock


def satellite(tx, orbit, clock):
    """GPS broadcast ephemeris evaluated at signal transmission times."""
    toe, a, dn, m0, e, argp, cuc, cus, crc, crs, cic, cis, i0, idot, omega0, omega_dot = orbit
    dt = (tx - toe + WEEK / 2) % WEEK - WEEK / 2
    m = m0 + (np.sqrt(GM / a**3) + dn) * dt
    eccentric = m.copy()
    for _ in range(6):
        eccentric = m + e * np.sin(eccentric)
    se, ce = np.sin(eccentric), np.cos(eccentric)
    phi = np.arctan2(np.sqrt(1 - e**2) * se, ce - e) + argp
    c2, s2 = np.cos(2 * phi), np.sin(2 * phi)
    u = phi + cuc * c2 + cus * s2
    r = a * (1 - e * ce) + crc * c2 + crs * s2
    inc = i0 + idot * dt + cic * c2 + cis * s2
    omega = omega0 + (omega_dot - EARTH_RATE) * dt - EARTH_RATE * toe
    x, y = r * np.cos(u), r * np.sin(u)
    ci = np.cos(inc)
    co, so = np.cos(omega), np.sin(omega)
    xyz = np.column_stack([x * co - y * ci * so, x * so + y * ci * co, y * np.sin(inc)])
    toc, _, af0, af1, af2 = clock
    span = (tx - toc + WEEK / 2) % WEEK - WEEK / 2
    drift = af0 + (af1 + af2 * span) * span - 4.442807633e-10 * e * np.sqrt(a) * se
    return xyz, drift


def raw_observations(path, fixes):
    size = len(fixes.time)
    phase = np.full((size, 33), np.nan)
    prange = np.full_like(phase, np.nan)
    lock = np.zeros_like(phase)
    epochs = {int(round(t * 1000)): i for i, t in enumerate(fixes.time)}
    counts, eph = defaultdict(int), defaultdict(list)
    used = set()
    for kind, week, ms, data in gnss_packets(path, {7, 140}, counts):
        if week != fixes.week[0]:
            continue
        if kind == 7:
            sat = ephemeris(data)
            if sat and sat[1:] not in eph[sat[0]]:
                eph[sat[0]].append(sat[1:])
            continue
        if ms not in epochs or len(data) < 4:
            continue
        (n,) = struct.unpack_from("<I", data)
        if len(data) != 4 + n * RANGE.itemsize:
            raise ValueError("不支持本机载 GNSS 观测包的通道长度")
        i = epochs[ms]
        used.add(i)
        channels = np.frombuffer(data, RANGE, n, 4)
        status = channels["track"]
        # GPS, L1 C/A, phase and code lock.
        good = (((status >> 16) & 7) == 0) & (((status >> 21) & 31) == 0)
        good &= (status & 0x1400) == 0x1400
        good &= (channels["prn"] > 0) & (channels["prn"] <= 32)
        obs = channels[good]
        prn = obs["prn"]
        phase[i, prn] = obs["adr"] * (-WAVELENGTH / 256.0)
        prange[i, prn] = ((obs["range_lo"] >> 4) / 128.0) + (2.0**21) * obs["range_hi"]
        lock[i, prn] = (obs["lock"] & 0x1FFFFF) / 32.0
    if not used:
        raise ValueError("FMCOMPB 中的原始观测与 RTK 位置的 GPS 周、周秒不匹配")
    summary = dict(
        range_records=counts[140],
        matched_epochs=len(used),
        ephemeris_records=counts[7],
        satellites=sorted(eph),
        bad_crc=counts["bad_crc"],
        incomplete=counts["truncated"],
    )
    return phase, prange, lock, eph, summary


def phase_constraints(path, fixes):
    """Form receiver-clock-free displacements using consecutive phase-locked epochs."""
    phase, prange, lock, eph, summary = raw_observations(path, fixes)
    frame = LocalFrame(fixes.llh)
    pos = frame.to_local(fixes.llh)
    receiver = pos @ frame.basis + frame.origin
    dt = np.diff(fixes.time)
    n = len(dt)
    direction = np.zeros((n, 33, 3))
    errors = np.full((n, 33), np.nan)
    for prn, messages in eph.items():
        # One broadcast issue per satellite avoids discontinuities in a short flight.
        orbit, clock = min(messages, key=lambda item: abs(item[0][0] - np.median(fixes.time)))
        seen = np.flatnonzero(np.isfinite(phase[:, prn]))
        if len(seen) < 2:
            continue
        transmit = fixes.time[seen] - prange[seen, prn] / C
        xyz, bias = satellite(transmit, orbit, clock)
        flight_time = np.linalg.norm(xyz - receiver[seen], axis=1) / C
        theta = EARTH_RATE * flight_time
        x, y = xyz[:, 0].copy(), xyz[:, 1].copy()
        xyz[:, 0] = x * np.cos(theta) + y * np.sin(theta)
        xyz[:, 1] = y * np.cos(theta) - x * np.sin(theta)
        d = receiver[seen] - xyz
        distance = np.linalg.norm(d, axis=1)
        los = (d / distance[:, None]) @ frame.basis.T
        continuous = (np.diff(seen) == 1) & (np.diff(lock[seen, prn]) >= 0)
        continuous &= (los[1:, 2] > 0) & (los[:-1, 2] > 0)
        take = seen[:-1][continuous]
        diff = np.diff(phase[seen, prn] - distance + C * bias)
        diff -= np.rint(diff / PHASE_ROLLOVER) * PHASE_ROLLOVER
        errors[take, prn] = diff[continuous]
        direction[take, prn] = ((los[1:] + los[:-1]) / 2)[continuous]

    good = np.isfinite(errors)
    idx = np.flatnonzero(good.sum(axis=1) >= 5)
    step = np.zeros((n, 3))
    info = np.zeros((n, 3, 3))
    enabled = np.zeros(n, bool)
    if idx.size:
        err, los = errors[idx], direction[idx]
        center = np.nanmedian(err, axis=1, keepdims=True)
        # Reject cycle discontinuities. The common receiver clock step cancels by centring.
        usable = np.abs(err - center) < WAVELENGTH / 2
        count = usable.sum(axis=1).clip(1)
        z = np.where(usable, err - center, 0.0)
        H = los * usable[:, :, None]
        H -= usable[:, :, None] * (H.sum(1) / count[:, None])[:, None, :]
        normals = H.transpose(0, 2, 1) @ H
        rhs = np.einsum("nki,nk->ni", H, z)
        mask = (count >= 5) & (np.linalg.eigvalsh(normals)[:, 0] > 1e-8)
        solved = np.flatnonzero(mask)
        delta = np.linalg.solve(normals[solved], rhs[solved, :, None])[..., 0]
        residual = z[solved] - np.einsum("nij,nj->ni", H[solved], delta)
        residual -= usable[solved] * (residual.sum(axis=1) / count[solved])[:, None]
        sigma = np.sqrt(np.sum(residual**2, axis=1) / (count[solved] - 4))
        ok = np.isfinite(sigma) & (sigma < WAVELENGTH / 8)
        use = idx[solved[ok]]
        step[use] = np.diff(pos, axis=0)[use] + delta[ok]
        # Carrier phase differencing error includes receiver noise and the atmosphere.
        info[use] = normals[solved[ok]] / np.maximum(sigma[ok], 0.003)[:, None, None] ** 2
        enabled[use] = True
        if use.size:
            summary["median_phase_residual_m"] = float(np.median(sigma[ok]))
    summary.update(steps=int(enabled.sum()), intervals=n)
    return Carrier(step, info, enabled, summary)
