"""Relative same-day height joining on shared observations only. Never moves XY."""

from __future__ import annotations
import numpy as np


def extension_area(first, second, common_m2):
    # A measured extension of at least one 50 m test block distinguishes
    # continuation flights from repeat coverage nested in a larger swath.
    return min(first["grid"]["area_m2"], second["grid"]["area_m2"]) - common_m2 >= 50.0**2


def _profile(u, z, along, cell, width=4.0):
    # 4 m across-track bins, the same support size as the within-flight tie blocks.
    # A gap is represented by zero correction. Do not carry corrections outside support.
    width = max(width, cell)
    order = np.argsort(u)
    x, d, v = u[order], z[order], along[order]
    cuts = np.r_[0, np.flatnonzero(np.diff(np.floor(x / width))) + 1, len(x)]
    nodes = []
    for i, j in zip(cuts, cuts[1:]):
        # Turnarounds can add sparse, one-sided tips. A transverse bias
        # must be observed on both sides of the common footprint's midpoint.
        left = int(np.count_nonzero(v[i:j] < 0))
        if min(left, j - i - left) * cell**2 < max(4.0, cell) ** 2:
            continue
        center = float(np.mean(x[i:j]))
        if nodes and center - nodes[-1][0] > 2 * width:
            nodes.extend([[nodes[-1][0] + width, 0.0], [center - width, 0.0]])
        nodes.append([center, float(np.median(d[i:j]))])
    if not nodes:
        return []
    return [[nodes[0][0] - width, 0.0], *nodes, [nodes[-1][0] + width, 0.0]]


def _predict(u, nodes):
    if not nodes:
        return np.zeros(len(u), dtype="i4")
    knots = np.asarray(nodes)
    return np.rint(np.interp(u, knots[:, 0], knots[:, 1], left=0.0, right=0.0) * 1000).astype("i4")


def profile_mm(e, n, profile):
    e0, n0, re, rn = profile["axis"]
    u = (e - e0) * re + (n - n0) * rn
    change = _predict(u, profile["nodes"])
    if profile.get("along_nodes"):
        v = (e - e0) * rn - (n - n0) * re
        change += _predict(v, profile["along_nodes"])
    return change


def _stats(v):
    return dict(
        cells=len(v),
        median_abs_m=float(np.median(abs(v))),
        p95_abs_m=float(np.percentile(abs(v), 95)),
        median_m=float(np.median(v)),
    )


def _improves(before, after):
    return after["median_abs_m"] < before["median_abs_m"] and after["p95_abs_m"] <= before["p95_abs_m"]


def fit_profile(dz, transform, first, second):
    """A common correction for every strip of the smaller survey leaves its internal seams unchanged."""
    target, reference, sign = (
        (second, first, -1.0) if first["grid"]["area_m2"] >= second["grid"]["area_m2"] else (first, second, 1.0)
    )
    info = dict(
        applied=False,
        reference=reference["flight"],
        target=target["flight"],
        method="cross-track median of common cell height differences",
        step_m=max(4.0, transform.a),
    )
    vectors = np.array(list(target["strip_geometry"].values()))[:, 2:]
    normal = np.median(vectors * np.where(vectors @ vectors[0] >= 0, 1.0, -1.0)[:, None], axis=0)
    if not np.linalg.norm(normal) > 0:
        return dict(info, reason="无法确定共同的航带横向")
    re, rn = normal / np.linalg.norm(normal)
    row, col = np.where(np.isfinite(dz))
    e = transform.c + (col + 0.5) * transform.a
    n = transform.f + (row + 0.5) * transform.e
    z = sign * dz[row, col].astype(float)
    e0, n0 = float(np.mean(e)), float(np.mean(n))
    u = (e - e0) * re + (n - n0) * rn
    along = (e - e0) * rn - (n - n0) * re
    # Hold out entire 50 m blocks. Compare only measured cells, in both directions.
    side = (np.floor(e / 50) + np.floor(n / 50)) % 2 == 1
    tests = []
    extension = extension_area(first, second, len(z) * transform.a**2)
    extra = []
    if not np.any(side) or np.all(side):
        return dict(info, reason="重叠范围不足以留出独立的 50 米区域")
    for keep in (side, ~side):
        nodes = _profile(u[keep], z[keep], along[keep], transform.a)
        check = z[~keep]
        after = check - _predict(u[~keep], nodes) * 0.001
        tests.append(dict(before=_stats(check), after=_stats(after)))
        if extension:
            # Estimate the residual on training cells only. Reuse the 50 m
            # along-track support and require observations on both sides.
            residual = z[keep] - _predict(u[keep], nodes) * 0.001
            drift = _profile(along[keep], residual, u[keep], transform.a, width=50.0)
            value = after - _predict(along[~keep], drift) * 0.001
            extra.append(dict(before=tests[-1]["after"], after=_stats(value)))
    info["held_blocks"] = tests
    if not all(_improves(t["before"], t["after"]) for t in tests):
        return dict(info, reason="留出区的高差未同时改善，保留各架次的单独平差结果")
    nodes = _profile(u, z, along, transform.a)
    result = _stats(z - _predict(u, nodes) * 0.001)
    if not _improves(_stats(z), result):
        return dict(info, reason="全幅共同格网高差未改善")
    info.update(
        applied=True,
        axis=[e0, n0, float(re), float(rn)],
        nodes=nodes,
        axis_fields=["east_m", "north_m", "right_east", "right_north"],
        node_fields=["across_m", "correction_m"],
    )
    if extension:
        info["along_validation"] = dict(step_m=50.0, held_blocks=extra, baseline=result, applied=False)
        if all(_improves(t["before"], t["after"]) for t in extra):
            residual = z - _predict(u, nodes) * 0.001
            drift = _profile(along, residual, u, transform.a, width=50.0)
            final = _stats(residual - _predict(along, drift) * 0.001)
            info["along_validation"]["candidate"] = final
            if _improves(result, final):
                info.update(
                    along_nodes=drift,
                    along_node_fields=["along_m", "correction_m"],
                    method="cross-track median and verified along-track residual on extension",
                )
                info["along_validation"]["applied"] = True
    return info
