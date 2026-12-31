"""Optional horizontal alignment to a co-timed local RINEX 3 reference using GPS L1 and L2.

RTK positions remain necessary. The estimated translation ties the flight to
the local reference without changing vertical coordinates or fitting any LAS.
"""

from __future__ import annotations

import struct
from collections import Counter
from datetime import date

import numpy as np

from carrier import RANGE, WAVELENGTH, C, ephemeris, satellite
from navigation import EARTH_RATE, TO_LLH, LocalFrame
from survey import GPS_EPOCH, WEEK, gnss_packets

LAM = np.array([WAVELENGTH, C / 1227.60e6])
WIDE = C / (1575.42e6 - 1227.60e6)


def _station(path, week, epochs):
    pos = None
    types = []
    version = 0.0
    tscale = ''
    rows = {}
    with path.open('rt', encoding='ascii', errors='replace') as fh:
        for line in fh:
            label = line[60:].strip()
            if label.startswith('RINEX VERSION'):
                version = float(line[:9])
            if label == 'APPROX POSITION XYZ':
                pos = np.array(line[:60].split(), dtype=float)
            if label == 'TIME OF FIRST OBS':
                tscale = line[48:51].strip()
            if label == 'SYS / # / OBS TYPES' and line[0] == 'G':
                types.extend(line[6:60].split())
            if label == 'END OF HEADER':
                break
        if not 3 <= version < 4 or tscale not in ('GPS', ''):
            raise ValueError('需要 GPS 时间的 RINEX 3 基站观测')
        if pos is None or pos.shape != (3,) or not np.isfinite(pos).all() or not np.linalg.norm(pos) > 0:
            raise ValueError('基站观测头无有效 APPROX POSITION XYZ')
        l2 = next((v for v in ('L2P', 'L2W') if v in types), None)
        if not l2 or 'L1C' not in types or 'C1C' not in types:
            raise ValueError('基站缺少 GPS C1C、L1C 或 L2P/L2W')
        indices = [types.index(v) for v in ('C1C', 'L1C', l2)]
        dest = None
        for row in fh:
            if row.startswith('>'):
                f = row.split()
                dest = None
                if len(f) < 9 or int(f[7]) > 1:
                    continue
                y, m, d, h, minute = map(int, f[1:6])
                sow = (date(y, m, d) - GPS_EPOCH).days * 86400 + h * 3600 + minute * 60 + float(f[6]) - week * WEEK
                ms = round(sow * 1000)
                if ms not in epochs or abs(ms - sow * 1000) > 1e-4:
                    continue
                if ms in rows:
                    raise ValueError('基站观测含重复时刻')
                dest = rows[ms] = np.full((33, 3), np.nan)
            elif row.startswith('G') and dest is not None:
                s = int(row[1:3])
                if not 1 <= s <= 32:
                    continue
                z = [float(row[3 + j * 16 : 17 + j * 16].strip() or 0) for j in indices]
                if z[0] > 0 and z[1] != 0 and z[2] != 0:
                    dest[s] = z
    if not rows:
        raise ValueError('基站和机载固定解没有同周同毫秒观测')
    times = sorted(rows)
    return pos, np.array(times), np.stack([rows[t] for t in times])


def _rover(path, week, times):
    idx = {ms: i for i, ms in enumerate(times)}
    obs = np.full((len(idx), 33, 3), np.nan)
    messages = {}
    middle = np.median(times) * 0.001
    for kind, w, ms, buf in gnss_packets(path, {7, 140}, Counter()):
        if w != week:
            continue
        if kind == 7:
            parsed = ephemeris(buf)
            if parsed:
                s, orb, clk = parsed
                if s not in messages or abs(orb[0] - middle) < abs(messages[s][0][0] - middle):
                    messages[s] = orb, clk
            continue
        if ms not in idx or len(buf) < 4:
            continue
        n = struct.unpack_from('<I', buf)[0]
        if len(buf) != 4 + RANGE.itemsize * n:
            continue
        a = np.frombuffer(buf, RANGE, n, 4)
        flags = a['track']
        sig = (flags >> 21) & 31
        use = (((flags >> 16) & 7) == 0) & ((flags & 0x1400) == 0x1400)
        use &= ((sig == 0) | (sig == 9)) & (a['prn'] >= 1) & (a['prn'] <= 32)
        ct = a[use]
        fr = (sig[use] == 9).astype(int)
        pr = ct['prn']
        v = obs[idx[ms]]
        # Compressed ADR carries integer-cycle rollovers. They vanish under
        # the modulo-one operation used in the dual-frequency double differences.
        v[pr, fr + 1] = -ct['adr'].astype('f8') / 256.0
        l1 = fr == 0
        v[pr[l1], 0] = (ct['range_lo'][l1] >> 4) / 128.0 + (2.0**21) * ct['range_hi'][l1]
    return obs, messages


def _range(t, pseudo, receiver, orbit, clock):
    tx = t - pseudo / C
    xyz, dt = satellite(tx, orbit, clock)
    xyz, dt = satellite(tx - dt, orbit, clock)
    theta = EARTH_RATE * np.linalg.norm(xyz - receiver, axis=1) / C
    x, y = xyz[:, 0].copy(), xyz[:, 1].copy()
    xyz[:, 0] = x * np.cos(theta) + y * np.sin(theta)
    xyz[:, 1] = y * np.cos(theta) - x * np.sin(theta)
    delta = receiver - xyz
    dist = np.linalg.norm(delta, axis=1)
    return dist - C * dt, delta / dist[:, None]


def _dry(height, sine):
    # Differential hydrostatic delay using a standard-atmosphere pressure model.
    zenith = 0.0022768 * 1013.25 * (1.0 - 2.2557e-5 * height) ** 5.256
    return zenith / np.sqrt(sine * sine + 0.0024)


def _solve(u, phase, t, sigma_horizontal):
    valid = np.isfinite(phase).all(axis=2) & (u[:, :, 2] > 0)
    use = valid.sum(axis=1) >= 5
    if use.sum() < 2:
        raise ValueError('共同历元缺少足够的双频 GPS 卫星')
    t = t[use]
    valid = valid[use]
    direction = np.where(valid[:, :, None], u[use], 0.0)
    z = np.where(valid[:, :, None], phase[use], 0.0)
    row = np.arange(len(t))
    pivot = np.argmax(direction[:, :, 2], axis=1)
    H = direction - direction[row, pivot][:, None, :]
    dd = z - z[row, pivot][:, None, :]
    weights = direction[:, :, 2] ** 2

    def fit(observations, weight):
        # The pivot's phase error is correlated across all differences.
        # Project out one shared clock per epoch in the original weight metric.
        sw = weight.sum(1)
        w = weight / np.where(sw > 0, sw, 1)[:, None]
        centered = H - np.einsum('ni,nij->nj', w, H)[:, None, :]
        wt = centered * weight[:, :, None]
        normal = wt.transpose(0, 2, 1) @ centered
        rhs = np.einsum('nji,nj->ni', wt, observations)
        return normal, rhs

    def solve(system, sel=slice(None)):
        A, b = system
        return np.linalg.solve(A[sel].sum(0), b[sel].sum(0))

    def wrap(x):
        return x - np.rint(x)

    broad = wrap(dd[:, :, 0] - dd[:, :, 1]) * WIDE
    wide = solve(fit(broad, weights))
    # The on-board fixed solution must localise each DD within a wide lane.
    if np.max(abs((H @ wide)[valid])) >= WIDE / 2:
        raise ValueError('宽巷改正超出当前固定解可判别范围')
    d0 = (H @ wide)[:, :, None]
    corrected = d0 + wrap(dd - d0 / LAM) * LAM
    weight = weights
    for _ in range(3):
        system = fit(corrected.mean(2), weight)
        pos = solve(system)
        err = corrected - (H @ pos)[:, :, None]
        use_carrier = (np.abs(err) < LAM / 4).all(2)
        weight = weights * use_carrier
        weight[(weight > 0).sum(1) < 5] = 0.0
    system = fit(corrected.mean(2), weight)
    position = solve(system)
    good = (weight > 0).sum(1) >= 5
    split = len(t) // 2
    first = solve(system, slice(0, split))
    last = solve(system, slice(split, None))
    freqs = [solve(fit(corrected[:, :, k], weight)) for k in (0, 1)]
    time_gap = float(np.linalg.norm((first - last)[:2]))
    freq_gap = float(np.linalg.norm((freqs[0] - freqs[1])[:2]))
    if max(time_gap, freq_gap) > min(LAM[0] / 4, 2 * sigma_horizontal):
        raise ValueError('基站双频或前后时段的水平改正不一致')
    if np.linalg.norm(position[:2]) <= sigma_horizontal:
        raise ValueError('平面改正未超过机载定位本身的水平标准差')
    return dict(
        applied=True,
        method='GPS L1/L2 DD horizontal tie',
        north_m=float(position[0]),
        east_m=float(position[1]),
        height_change_m=0.0,
        epoch_count=int(good.sum()),
        start_s=float(t[good][0]),
        end_s=float(t[good][-1]),
        frequency_gap_m=freq_gap,
        time_half_gap_m=time_gap,
        wide_lane_ne_m=wide[:2].tolist(),
    )


def estimate(path, observations, fixes, scan_start, scan_end):
    week = int(fixes.week[0])
    epochs = {int(round(s * 1000)): i for i, s in enumerate(fixes.time)}
    xyz, ms, b = _station(path, week, epochs)
    frame = LocalFrame(fixes.llh)
    site_h = TO_LLH.transform(*xyz)[2]
    t = ms * 0.001
    llh = fixes.llh[[epochs[v] for v in ms]]
    rover = frame.to_local(llh) @ frame.basis + frame.origin
    baseline = np.linalg.norm(rover - xyz, axis=1)
    if np.median(baseline) > 10000:
        raise ValueError('参考站在本地短基线观测范围外')
    o, eph = _rover(observations, week, ms)
    u = np.zeros_like(o)
    phase = np.full((len(t), 33, 2), np.nan)
    for s, (orb, clk) in eph.items():
        idx = np.flatnonzero(np.isfinite(b[:, s]).all(1) & np.isfinite(o[:, s]).all(1))
        if not len(idx):
            continue
        rr, los = _range(t[idx], o[idx, s, 0], rover[idx], orb, clk)
        rb, line = _range(t[idx], b[idx, s, 0], xyz, orb, clk)
        u[idx, s] = los @ frame.basis.T
        trop = _dry(llh[idx, 2], u[idx, s, 2]) - _dry(site_h, line @ frame.basis[2])
        phase[idx, s] = (o[idx, s, 1:] - b[idx, s, 1:]) - (rr - rb + trop)[:, None] / LAM
    sig = float(np.median(np.linalg.norm(fixes.sd[:, :2], axis=1)))
    result = _solve(u, phase, t, sig)
    if result['start_s'] > scan_start or result['end_s'] < scan_end:
        raise ValueError('同期双频基站观测没有覆盖本次激光时段')
    result.update(file=str(path), median_distance_m=float(np.median(baseline)), gps_week=week)
    return result


def align_track(track, result):
    llh = np.column_stack((np.degrees(track[:, 1:3]), track[:, 3]))
    frame = LocalFrame(llh)
    xyz = frame.to_local(llh)
    xyz[:, :2] += [result['north_m'], result['east_m']]
    track[:, 1:3] = frame.to_geodetic(xyz)[:, :2]
