"""Ground support and terrain products for open grassland. Input and output heights in mm over the LAS offset."""

import numpy as np
from scipy import ndimage as ndi
from scipy.spatial import Delaunay, QhullError

from field_sources import Surface, clock

MISSING = -2147483647
PP = np.ones((3, 3), bool)
NEAR = PP.copy()
NEAR[1, 1] = False


def ground_seeds(seed, valid):
    # Only occupied cells enter the morphology. Ignore the far side of empty margins.
    base = seed.copy()
    base[~valid] = 0
    smooth = ndi.median_filter(base, size=3, mode='nearest')
    complete = ndi.minimum_filter(valid, 3)
    residual = base - smooth
    bare = valid & (~complete | ((residual >= -110) & (residual <= 150)))
    surface = np.where(complete, smooth, base)
    previous = 0
    rejected = []
    for radius in [1, 2, 4, 8, 16, 30]:
        size = radius * 2 + 1
        eroded = ndi.minimum_filter(np.where(valid, surface, 2**30), size)
        opened = ndi.maximum_filter(np.where(valid, eroded, -(2**30)), size)
        limit = 90 + 60 * (radius - previous)
        tall = bare & (surface - opened > limit)
        rejected.append(int(tall.sum()))
        bare[tall] = False
        surface = opened
        previous = radius
    # A morphological opening can cut away a continuous hillside at a swath edge.
    # Reattach low returns connected to accepted terrain by slopes up to 45 degrees.
    candidates = valid & ~bare & (~complete | ((residual >= -110) & (residual <= 150)))
    candidates = np.pad(candidates, 1)
    zs = np.pad(base, 1)
    accepted = np.pad(bare, 1)
    track = np.flatnonzero(candidates)
    ok = accepted.reshape(-1)
    zs = zs.reshape(-1)
    nx = accepted.shape[1]
    while len(track):
        current = zs[track]
        take = np.zeros(len(track), bool)
        for o in (-1, 1, -nx, nx):
            j = track + o
            take |= ok[j] & (abs(zs[j] - current) <= 500)
        if not np.any(take):
            break
        ok[track[take]] = True
        track = track[~take]
    return accepted[1:-1, 1:-1].copy(), rejected


def tin(grid, holes, max_span):
    # Boundary vertices of gaps alone suffice for the local triangles across them.
    rr, cc = np.nonzero(holes)
    if not len(rr):
        return 0
    rim = (grid != MISSING) & ndi.binary_dilation(holes, PP)
    y, x = np.nonzero(rim)
    if len(x) < 3:
        return 0
    nodes = np.column_stack((x, y))
    try:
        tri = Delaunay(nodes)
    except QhullError:
        return 0
    target = np.column_stack((cc, rr))
    ix = tri.find_simplex(target)
    inside = np.flatnonzero(ix >= 0)
    si = ix[inside]
    k = tri.simplices[si]
    verts = nodes[k].astype('f8')
    z = grid[y, x][k].astype('f8')
    delta = verts - np.roll(verts, 1, axis=1)
    d2 = np.sum(delta * delta, axis=2)
    ok = (d2.max(axis=1) <= (max_span * 2) ** 2) & np.all((z - np.roll(z, 1, axis=1)) ** 2 <= d2 * 500**2, axis=1)
    j = inside[ok]
    T = tri.transform[si[ok]]
    w = np.einsum('nij,nj->ni', T[:, :2], target[j] - T[:, 2])
    weights = np.column_stack([w, 1.0 - w.sum(axis=1)])
    res = np.sum(z[ok] * weights, axis=1)
    grid[rr[j], cc[j]] = np.rint(res).astype('i4')
    return int(len(j))


def penetrate(ids, n, z, start, s, valid, seed, bare, log):
    """Where most cells are vertically layered, test the same day's low echoes against a local TIN."""
    # Work with actual first returns by height, discarding only isolated low singletons.
    low = np.full(s.half, 2**30, 'i4')
    low.flat[ids] = z[start]
    second = np.where(n > 1, z[start + (n > 1)], 2**30)
    neighbour = ndi.minimum_filter(low, footprint=NEAR).ravel()[ids]
    isolated = (z[start] < np.minimum(neighbour, second) - 300) & (neighbour != 2**30)
    low.flat[ids] = np.where(isolated, second, z[start])
    # A four metre neighbourhood and the existing half metre vegetation boundary.
    high = np.zeros(s.half, '?')
    high.flat[ids] = (z[start + n - 1] - low.ravel()[ids]) >= 500
    dense = ndi.uniform_filter(high.astype('f4'), size=9, mode='constant') >= 0.5
    labels, num = ndi.label(dense, PP)
    keep = np.zeros(num + 1, bool)
    for nr, box in enumerate(ndi.find_objects(labels), 1):
        # The existing 30 m TIN can already bridge isolated structures.
        keep[nr] = min(axis.stop - axis.start for axis in box) * 0.5 > 30.0
    dense = keep[labels]
    if not np.any(dense):
        log('无连续大面积厚层，沿用原地面判定')
        return np.zeros_like(valid)
    dense = ndi.maximum_filter(dense, size=9) & valid
    # Draw a measured low-decile seed per 4 m square, at the actual cell centre.
    local = ndi.maximum_filter(dense, size=17)
    rows, cols = np.where(local & valid & (low < 2**30))
    code = (rows // 8) * (s.half[1] // 8 + 1) + cols // 8
    order = np.lexsort((low[rows, cols], code))
    key = code[order]
    core = np.r_[0, np.nonzero(np.diff(key))[0] + 1]
    count = np.diff(np.r_[core, len(key)])
    take = order[core + np.rint((count - 1) * 0.1).astype(int)]
    u = rows[take]
    v = cols[take]
    guess = np.full(s.half, MISSING, 'i4')
    guess[u, v] = low[u, v]
    tin(guess, local & (guess == MISSING), 30)
    use = dense & (guess != MISSING)
    too_high = use & (seed > guess + 150)
    close = use & (low >= guess - 110) & (low <= guess + 150)
    recover = close & (~bare | too_high)
    bare[too_high] = False
    seed[recover] = low[recover]
    bare[recover] = True
    log(
        f'复核连续厚层 {int(dense.sum()):,} 格，剔除偏高地面 {int(too_high.sum()):,} 格，补入实测低回波 {int(recover.sum()):,} 格'
    )
    return recover


def ground(plan, selection, log):
    s = Surface(plan)
    ids, n, z = selection.ids, selection.counts, selection.z
    start = np.cumsum(n, dtype='i8') - n

    def cells(a, default=0, dtype='i4'):
        g = np.full(s.half, default, dtype)
        g.flat[ids] = a
        return g

    valid = cells(True, False, '?')
    q = z[start + np.rint((n - 1) * 0.1).astype('i4')]
    seed = cells(q)
    log(f'用渐进开运算从低位回波提取地面，{len(q):,} 格')
    bare, steps = ground_seeds(seed, valid)
    penetrate(ids, n, z, start, s, valid, seed, bare, log)
    q = seed.ravel()[ids]
    smooth = ndi.median_filter(seed, size=3)
    # Correct for part of the within-cell elevation spread on sloping ground.
    dr = ndi.sobel(smooth, axis=0) / 8
    dc = ndi.sobel(smooth, axis=1) / 8
    allowance = np.rint(np.minimum(np.hypot(dr, dc) * 0.55, 115)).astype('i4')
    allowance[~ndi.minimum_filter(valid, 5)] = 0
    del smooth, dr, dc
    upper = q + 35 + allowance.ravel()[ids]
    lower = q - 90
    seed_mask = bare.ravel()[ids]
    below = np.empty(len(n), 'i4')
    above = np.empty(len(n), 'i4')
    for a in range(0, len(n), 60000):
        b = min(a + 60000, len(n))
        i = start[a]
        j = start[b - 1] + n[b - 1]
        zz = z[i:j]
        cuts = start[a:b] - i
        below[a:b] = np.add.reduceat(zz < np.repeat(lower[a:b], n[a:b]), cuts, dtype='i4')
        above[a:b] = np.add.reduceat(zz > np.repeat(upper[a:b], n[a:b]), cuts, dtype='i4')
    keep = n - below - above
    if np.any(keep < 1):
        raise ValueError('缺少低位支持点')
    count = cells(np.where(seed_mask, keep, 0))
    mid = start + below + (keep - 1) // 2
    med = (z[mid].astype('i8') + z[mid + (keep % 2 == 0)] + 1) // 2
    dem = cells(np.where(seed_mask, med, MISSING), MISSING)
    log(f'地面取中位高程，缺口三角插值，实测 {int(bare.sum()):,} 格，地面点 {int(count.sum()):,} 个')
    small_gap = (~valid) & ndi.binary_closing(valid, PP)
    holes = (valid & ~bare) | small_gap
    filled = tin(dem, holes, 30)
    ground_ok = dem != MISSING
    high = cells(z[start + n - 1], MISSING)
    low = cells(z[start], 2**30)
    h2 = cells(np.where(n > 1, z[start + np.maximum(n - 2, 0)], MISSING), MISSING)
    l2 = cells(np.where(n > 1, z[start + (n > 1)], 2**30), 2**30)
    nearby = ndi.maximum_filter(high, footprint=NEAR)
    lownear = ndi.minimum_filter(low, footprint=NEAR)
    # A high or low singleton must be isolated vertically from its own cell AND all neighbours.
    far = ground_ok & valid
    nonempty = nearby != MISSING
    cap = np.maximum(h2, nearby)
    floor = np.minimum(l2, lownear)
    hi = far & nonempty & (high > cap + 500) & (high > dem + 500)
    lo = far & nonempty & (low < floor - 300) & (low < dem - 300)
    high[hi] = h2[hi]
    # Keep source classification for points beyond the verified grid.
    ceiling = np.where(hi, cap + 500, 2**30).astype('i4')
    bottom = np.where(lo, floor - 300, -(2**30)).astype('i4')
    surf = np.where(valid, high, MISSING).astype('i4')
    support = np.zeros(s.half, 'u1')
    support[ground_ok] = 2
    support[bare] = 1
    # Restrict the accepted ground band to measured ground cells, exactly as counted above.
    up = cells(np.where(seed_mask, upper, -(2**30)), -(2**30))
    down = cells(np.where(seed_mask, lower, 2**30), 2**30)
    grids = dict(dem=dem, support=support, dsm=surf, upper=up, lower=down, ceiling=ceiling, bottom=bottom)
    gaps = int((valid & ~ground_ok).sum())
    data = dict(
        time=clock(),
        valid_cells=len(n),
        measured_cells=int(bare.sum()),
        ground_points=int(count.sum()),
        interpolated=filled,
        interpolated_empty=int((ground_ok & small_gap).sum()),
        missing=gaps,
        filtered_steps=steps,
        low_single=int(lo.sum()),
        high_single=int(hi.sum()),
        z_min_m=round(1000 + float(dem[ground_ok].min()) * 0.001, 3),
        z_max_m=round(1000 + float(dem[ground_ok].max()) * 0.001, 3),
    )
    log(
        f"地面格网完成，{data['measured_cells']:,} 格实测，{filled:,} 格插值，高程 {data['z_min_m']:.2f} 至 {data['z_max_m']:.2f} 米"
    )
    return grids, data


def decide_objects(plan, selection, grids, log):
    """Locate contiguous raised planes before applying the course height bands."""
    s = Surface(plan)
    ids, n, z = selection.ids, selection.counts, selection.z
    dem = grids['dem']
    top = grids['dsm']
    cap = grids['ceiling']
    ix = (dem != MISSING) & (top != MISSING)
    height = np.zeros(s.half, 'i4')
    height[ix] = top[ix] - dem[ix]
    hit = height >= 500
    regions, num = ndi.label(ndi.binary_closing(hit, PP) | hit, PP)
    cells = np.flatnonzero(hit.ravel()[ids])
    counts = np.zeros(s.half, 'i4')
    start = np.cumsum(n, dtype='i8') - n
    for a in range(0, len(cells), 50000):
        ci = cells[a : a + 50000]
        j = ids[ci]
        lens = n[ci]
        off = np.cumsum(lens) - lens
        k = np.arange(int(lens.sum())) + np.repeat(start[ci] - off, lens)
        ok = (z[k] >= np.repeat(dem.ravel()[j] + 500, lens)) & (z[k] <= np.repeat(cap.ravel()[j], lens))
        counts.flat[j] = np.add.reduceat(ok, off, dtype='i4')
    rows = []
    structure = np.zeros(num + 1, bool)
    uncertain = np.zeros(num + 1, bool)
    for idx, slc in enumerate(ndi.find_objects(regions), 1):
        mask = regions[slc] == idx
        selected = mask & hit[slc]
        peaks = int(counts[slc][selected].sum())
        r, c = np.nonzero(selected)
        if not len(r):
            continue
        h = height[slc][selected] * 0.001
        # A near-vertical thin return with no surrounding raised surface is not evidence of a tree.
        if len(r) < 4 and h.max() >= 1:
            uncertain[idx] = True
        if peaks < 120 or len(r) < 20:
            continue
        xy = np.column_stack([c, r]) * 0.5
        xy -= xy.mean(axis=0)
        span = np.linalg.svd(xy, compute_uv=False) / np.sqrt(len(r))
        design = np.column_stack([xy, np.ones(len(r))])
        coef = np.linalg.lstsq(design, h, rcond=None)[0]
        residual = float(np.median(np.abs(design @ coef - h)))
        density = float(len(r) / mask.sum())
        median = float(np.median(h))
        plane = span[1] >= 0.5 and median >= 0.8 and density >= 0.45 and residual <= 0.18
        echo_error = None
        # In a small open frame, returns below beams can dominate the sample.
        # As in v1.0.0, apply the extra echo test only to areas wider than 30 m in both directions.
        if plane and min(mask.shape) * 0.5 > 30.0:
            yy = r + slc[0].start
            xx = c + slc[1].start
            ci = np.searchsorted(ids, yy * s.half[1] + xx)
            lens = n[ci]
            off = np.cumsum(lens) - lens
            k = np.arange(int(lens.sum())) + np.repeat(start[ci] - off, lens)
            base = np.repeat(dem[yy, xx], lens)
            good = (z[k] >= base + 500) & (z[k] <= np.repeat(cap[yy, xx], lens))
            if int(good.sum()) != peaks:
                raise ValueError('设施候选回波数量不一致')
            above = (z[k][good] - base[good]) * 0.001
            echo_error = float(np.median(np.abs(above - np.repeat(design @ coef, lens)[good])))
            plane = echo_error <= 0.18
        structure[idx] = plane
        if not plane and median >= 0.8 and span[1] < 0.5:
            uncertain[idx] = True
        rows.append(
            dict(
                region=idx,
                manmade=bool(plane),
                e=round(s.x0 + (slc[1].start + c.mean() + 0.5) * 0.5, 3),
                n=round(s.y0 + (slc[0].start + r.mean() + 0.5) * 0.5, 3),
                points=peaks,
                cells=len(r),
                median_h_m=round(median, 3),
                plane_abs_m=round(residual, 3),
                echo_abs_m=None if echo_error is None else round(echo_error, 3),
                fill=round(density, 3),
            )
        )
    tag = structure[regions].astype('u1')
    tag[uncertain[regions]] = 2
    grids['objects'] = tag
    log(f'按高度、连续性和面形识别出 {int(structure.sum())} 片设施候选')
    return rows


def classify(grids, idx, z):
    """Classify selected primary echoes. All unobserved terrain remains unknown."""
    # idx and z refer only to the declared primary echoes of this date.

    def pick(name):
        return grids[name].ravel()[idx]

    d = pick('dem')
    known = d != MISSING
    h = np.zeros(len(z), 'i4')
    np.subtract(z, d, where=known, out=h)
    c = np.ones(len(z), 'u1')
    c[(z >= pick('lower')) & (z <= pick('upper'))] = 2
    raised = h >= 500
    if np.any(raised):
        obj = pick('objects')
        c[raised] = 3
        c[h >= 1000] = 4
        c[h >= 3000] = 5
        c[raised & (obj == 1)] = 6
        c[raised & (obj == 2)] = 1
    c[z < pick('bottom')] = 7
    c[z > pick('ceiling')] = 18
    h[~known] = MISSING
    return c, h
