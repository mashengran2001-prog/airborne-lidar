"""GNSS-anchored relative strip height adjustment from measured overlap cells."""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations

import numpy as np


def _xy(keys, cell):
    east = (keys & 0xFFFFFFFF).astype('i4')
    north = keys >> 32
    return (east + 0.5) * cell, (north + 0.5) * cell


def _features(e, n, geom):
    de = (e - geom[0]) * 0.01
    dn = (n - geom[1]) * 0.01
    across = de * geom[2] + dn * geom[3]
    return np.column_stack((np.ones(len(de)), de, dn, across**2))


def _swath_limits(keys, cell, geometry):
    """Typical observed left/right extents, using one vote per 4 m along-track section."""
    e, n = _xy(keys, cell)
    e0, n0, re, rn = geometry
    x, y = e - e0, n - n0
    across = re * x + rn * y
    section = np.floor((rn * x - re * y) / max(4.0, cell)).astype('i8')
    section -= section.min()
    count = int(section.max()) + 1
    left = np.full(count, np.inf)
    right = np.full(count, -np.inf)
    np.minimum.at(left, section, across)
    np.maximum.at(right, section, across)
    used = left <= right
    return [float(np.median(left[used])), float(np.median(right[used]))]


def correction_mm(keys, cell_mm, model):
    """One integer correction per measured cell, identical in the LAS and rasters."""
    if model is None:
        return np.zeros(len(keys), dtype='i4')
    e, n = _xy(keys, cell_mm * 0.001)
    if 'profile' in model:
        from registration import profile_mm

        return profile_mm(e, n, model['profile'])
    x0, y0, re, rn = model['geometry']
    c, be, bn, curve = model['coefficients_m']
    x, y = (e - x0) * 0.01, (n - y0) * 0.01
    u = re * x + rn * y
    if 'swath_limits_m' in model:
        lo, hi = model['swath_limits_m']
        du = u.clip(lo * 0.01, hi * 0.01) - u
        # Evaluate at the corresponding edge of the measured swath. Actual
        # easting, northing and observed heights are never clipped.
        x += du * re
        y += du * rn
    return np.rint((c + be * x + bn * y + curve * (re * x + rn * y) ** 2) * 1000).astype('i4')


def _tiles(key, dz, cell):
    # Compress nearby repeated measurements into robust 4 m block medians.
    step = max(1, round(4 / cell))
    col = (key & 0xFFFFFFFF).astype('i4').astype('i8')
    row = key >> 32
    block = ((row // step) << 32) | ((col // step) & 0xFFFFFFFF)
    order = np.lexsort((dz, block))
    skey = block[order]
    start = np.r_[0, np.flatnonzero(skey[1:] != skey[:-1]) + 1]
    n = np.diff(np.r_[start, len(order)])
    e = (np.add.reduceat(col[order], start) / n + 0.5) * cell
    y = (np.add.reduceat(row[order], start) / n + 0.5) * cell
    med = 0.5 * (dz[order[start + (n - 1) // 2]] + dz[order[start + n // 2]])
    # Neighbouring block differences estimate short-range variation of tie heights.
    keys = skey[start]
    near = []
    for dx in (1, 1 << 32):
        idx = np.searchsorted(keys, keys + dx)
        ok = keys[idx.clip(max=len(keys) - 1)] == keys + dx
        if ok.any():
            near.append(med[idx[ok]] - med[ok])
    return np.column_stack((e, y, med, n)), near


def _common(a, b):
    if not len(a) or not len(b):
        return np.empty(0, dtype=np.intp), np.empty(0, dtype=np.intp)
    indices = np.searchsorted(b, a)
    valid = b[indices.clip(max=len(b) - 1)] == a
    return np.flatnonzero(valid), indices[valid]


def _moments(keys, geometry, cell):
    m = np.zeros((4, 4))
    for k in range(0, len(keys), 300000):
        A = _features(*_xy(keys[k : k + 300000], cell), geometry)
        m += A.T @ A
    return m


def _solve(ties, geom, moments, sigma):
    """Independent components share no corrections. Penalize the total correction over observed area."""
    members = sorted(geom)
    n = 3 * len(members) + 1
    ix = {i: np.r_[3 * j + np.arange(3), n - 1] for j, i in enumerate(members)}
    prior = np.zeros((n, n))
    for i in members:
        prior[np.ix_(ix[i], ix[i])] += moments[i]
    data = []
    variation = []
    for (i, j), (grid, near) in ties.items():
        e, y, z, w = grid.T
        A, B = (_features(e, y, geom[k]) for k in (i, j))
        design = np.column_stack((A[:, :3], -B[:, :3], A[:, 3] - B[:, 3]))
        idx = np.r_[ix[i][:3], ix[j]]
        data.append((idx, design, z, w))
        variation.extend(near)
    # Each neighbouring difference has two noise contributions. The measurement
    # resolution limits the information in an otherwise flat overlap.
    if variation:
        sigma_tie = np.median(np.abs(np.concatenate(variation))) / (0.67448975 * np.sqrt(2))
    else:
        sigma_tie = sigma
    sigma_tie = float(max(0.0005, sigma_tie))
    relative = (sigma_tie / sigma) ** 2
    solution = np.zeros(n)
    for iteration in range(12):
        H = prior * relative
        rhs = np.zeros(n)
        residual = [A @ solution[k] - b for k, A, b, w in data]
        width = max(sigma_tie, np.median(np.abs(np.concatenate(residual))) / 0.67448975)
        for (k, A, b, w), d in zip(data, residual):
            At = A.T * (w / np.sqrt(1 + (d / width) ** 2))
            H[np.ix_(k, k)] += At @ A
            rhs[k] += At @ b
        new = np.linalg.lstsq(H, rhs, rcond=None)[0]
        diff = new - solution
        solution = new
        if diff @ prior @ diff < np.sum(prior[:-1:3, :-1:3].diagonal()) * (0.00001**2):
            break
    return {
        i: dict(geometry=list(map(float, geom[i])), coefficients_m=solution[ix[i]].tolist()) for i in members
    }, dict(
        blocks=sum(len(s[2]) for s in data),
        tie_scatter_m=sigma_tie,
        iterations=iteration + 1,
        curve_m_at_100m=float(solution[-1]),
    )


def fit(strips, geometry, cell_mm, gnss_sd_m):
    """Return coefficient records by strip number. No adjustment of disjoint single lines."""
    cell = cell_mm * 0.001
    if gnss_sd_m <= 0 or not np.isfinite(gnss_sd_m):
        raise ValueError('平差需要有效的机载固定解高程标准差')
    index = {s.number: s for s in strips}
    ties = {}
    neighbors = defaultdict(set)
    for i, j in combinations(index, 2):
        a, b = index[i], index[j]
        if a.key[-1] < b.key[0] or b.key[-1] < a.key[0]:
            continue
        l, r = _common(a.key, b.key)
        if not len(l):
            continue
        ties[i, j] = _tiles(a.key[l], b.height[r] - a.height[l], cell)
        neighbors[i].add(j)
        neighbors[j].add(i)
    todo = set(neighbors)
    models = {}
    components = []
    while todo:
        queue = {min(todo)}
        group = set()
        while queue:
            i = queue.pop()
            if i in group:
                continue
            group.add(i)
            queue.update(neighbors[i] - group)
        todo -= group
        local = {k: v for k, v in ties.items() if k[0] in group}
        mom = {i: _moments(index[i].key, geometry[i], cell) for i in group}
        result, details = _solve(local, {i: geometry[i] for i in group}, mom, gnss_sd_m)
        for i, model in result.items():
            model['swath_limits_m'] = _swath_limits(index[i].key, cell, model['geometry'])
        models.update(result)
        components.append(dict(strips=sorted(group), **details))
    return dict(
        method='GNSS-anchored strip planes and common cross-track curvature',
        geometry_fields=['east_m', 'north_m', 'right_east', 'right_north'],
        domain='For evaluation keep the along-track distance and limit the cross-track distance to swath_limits_m',
        swath_estimator='median left and right footprints of occupied along-track sections',
        swath_section_m=max(4.0, cell),
        equation='dz_m=c0+c1*x+c2*y+c3*(right_east*x+right_north*y)^2; x=(E-east_m)/100, y=(N-north_m)/100',
        gnss_height_sd_m=float(gnss_sd_m),
        components=components,
        models=models,
    )


def flight_geometry(mapping, entries):
    result = {}
    for item in entries:
        a, b = np.searchsorted(mapping.time, [item['first_s'], item['last_s']])
        xy = mapping.origin[a:b, :2]
        if len(xy) < 2:
            raise ValueError('航带内缺少可用的轨迹方向')
        center = np.mean(xy, axis=0)
        v = xy[-1] - xy[0]
        length = float(np.linalg.norm(v))
        if length == 0:
            raise ValueError('无法确定航带方向')
        result[item['strip']] = (center[0], center[1], v[1] / length, -v[0] / length)
    return result
