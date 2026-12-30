"""Optional seam refinement for a completed field_sources.Surface.
Only real complete 25 cm source cells can replace the original assignment.
No changes to coordinates, trajectory, ground classification, or source files.
"""

import numpy as np
import rasterio
from scipy import ndimage as ndi

from field_sources import Surface, file_check
from store import read


def load_registered(folder):
    plan = read(folder / 'plan.json')
    file_check(plan)
    s = Surface(plan)

    def band(key, cell, shape):
        with rasterio.open(folder / (key + '.tif')) as ds:
            if (
                ds.shape != shape
                or ds.crs.to_epsg() != plan['epsg']
                or not np.allclose(ds.bounds, plan['extent'], atol=1e-5, rtol=0)
                or not np.allclose(list(ds.transform)[:6], [cell, 0, s.x0, 0, -cell, s.y1], atol=1e-5, rtol=0)
            ):
                raise ValueError('grid mismatch: ' + key)
            return ds.read(1)[::-1].copy()

    owner = band('owner', 0.25, s.shape)
    support = band('dem_source', 0.5, s.half)
    h = band('dem', 0.5, s.half)
    dem = np.rint((h.astype('f8') - s.off[2]) * 1000).astype('i4')
    dem[support == 0] = 0
    if np.any(owner > len(plan['parts'])) or not np.isfinite(h[support > 0]).all():
        raise ValueError('invalid owner or ground')
    return s, owner, dem, support


def opposite_heights(dem, y, x):
    """Twice the height that each pair of opposite neighbours predicts for a cell, as exact integers."""
    return np.stack(
        [dem[y - dy, x - dx].astype('i8') + dem[y + dy, x + dx] for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1))]
    )


def contact(owner):
    """Mark both sides of each actual 4-connected change in strip number."""
    seam = np.zeros(owner.shape, bool)
    for a, b in [
        ((slice(None, -1), slice(None)), (slice(1, None), slice(None))),
        ((slice(None), slice(None, -1)), (slice(None), slice(1, None))),
    ]:
        va = owner[a]
        vb = owner[b]
        hit = (va != vb) & (va > 0) & (vb > 0)
        seam[a] |= hit
        seam[b] |= hit
    return seam.reshape(owner.shape[0] // 2, 2, owner.shape[1] // 2, 2).any(axis=(1, 3))


def tiles(owner, y, x):
    # Four occupied quarters in each candidate terrain cell, then the eight outside contacts.
    mid = np.array([owner[2 * y + j, 2 * x + i] for j, i in [(0, 0), (0, 1), (1, 0), (1, 1)]])
    ext = np.array(
        [owner[2 * y + j, 2 * x + i] for j, i in [(-1, 0), (-1, 1), (2, 0), (2, 1), (0, -1), (1, -1), (0, 2), (1, 2)]]
    )
    inner = mid[[0, 1, 2, 3, 0, 2, 1, 3]]
    actual = (inner > 0) & (ext > 0)
    across = (((inner != ext) & actual).sum(axis=0)).astype('u1')
    for a, b in ((0, 1), (2, 3), (0, 2), (1, 3)):
        across += (mid[a] != mid[b]) & (mid[a] != 0) & (mid[b] != 0)
    cover = np.sum((mid != 0) * np.array([1, 2, 4, 8], dtype='u1')[:, None], axis=0, dtype='u1')
    return mid, ext, actual, across, cover


def encode(g, z):
    return (g.astype('u8') << 32) | (z.astype('i4', copy=False).view('u4') ^ np.uint32(0x80000000))


def estimate(packed, allowance):
    """Apply production low-return ranks and ground width with the reference slope held fixed."""
    packed.sort()
    start = np.r_[0, np.flatnonzero((packed[1:] ^ packed[:-1]) >> 32) + 1]
    length = np.diff(np.r_[start, len(packed)])
    cells = (packed[start] >> 32).astype('i4')
    z = (packed.astype('u4') ^ np.uint32(0x80000000)).view('i4')
    q = z[start + np.rint((length - 1) * 0.1).astype('i4')]
    lo = np.searchsorted(packed, encode(cells, q - 90))
    hi = np.searchsorted(packed, encode(cells, q + 35 + allowance[cells]), side='right')
    if np.any((hi <= lo) | (lo < start) | (hi > start + length)):
        raise RuntimeError('empty or inconsistent return band')
    centre = (z[(lo + hi - 1) // 2].astype('i8') + z[(lo + hi) // 2] + 1) // 2
    return cells, q, centre


def improve(s, owner, dem, support, log):
    file_check(s.plan)
    if s.shape != owner.shape or s.half != dem.shape or s.half != support.shape:
        raise ValueError('incompatible shapes')
    observed = support == 1
    seam = contact(owner) & ndi.minimum_filter(observed, size=3, mode='constant', cval=0)
    y, x = np.nonzero(seam)
    report = dict(candidates=len(x), accepted=0, available=0)
    if not len(x):
        return owner.copy(), report
    mid, ext, contacts, cuts, cover = tiles(owner, y, x)
    key = np.full(seam.size, -1, dtype='i4')
    key[y * s.half[1] + x] = np.arange(len(x), dtype='i4')
    current = np.zeros(len(x), 'u2')
    # Ground only supplies a ranking. Its value never replaces a return.
    target = np.median(opposite_heights(dem, y, x), axis=0)
    best = np.abs(2 * dem[y, x].astype('i8') - target)
    smooth = ndi.median_filter(dem, 3)
    ref = smooth[y, x]
    dr = ndi.sobel(smooth, axis=0)[y, x] / 8
    dc = ndi.sobel(smooth, axis=1)[y, x] / 8
    allowance = np.rint(np.minimum(0.55 * np.hypot(dr, dc), 115)).astype('i4')
    allowance[~ndi.minimum_filter(support > 0, 5)[y, x]] = 0
    log(f'比较航带交界处的 {len(x):,} 个地面格网')
    for k, part in enumerate(s.plan['parts']):
        log.tick(k / len(s.plan['parts']))
        line = int(part['line'])
        would_cut = ((ext != line) & contacts).sum(axis=0)
        eligible = ((ext == line) & contacts).any(axis=0) & (would_cut <= cuts)
        eligible &= ((mid != 0) & (mid != line)).any(axis=0)
        if not eligible.any():
            continue
        bits = np.zeros(len(x), dtype='u1')
        blocks = []
        for ar, xx, yy, zz in s.chunks(part):
            good = ar['classification'] == 1
            # Skip flagged returns before indexing, including those outside the valid extent.
            rows = np.flatnonzero(good)
            idx = key[s.half_index(xx[rows], yy[rows])]
            keep = np.flatnonzero((idx >= 0) & eligible[idx])
            if not len(keep):
                continue
            j = rows[keep]
            g = idx[keep]
            sub = ((xx[j] // 250) & 1) + 2 * ((yy[j] // 250) & 1)
            np.bitwise_or.at(bits, g, np.left_shift(1, sub).astype('u1'))
            blocks.append(encode(g, zz[j]))
        if not blocks:
            continue
        ids, q, z = estimate(np.concatenate(blocks), allowance)
        residual = q.astype('i8') - ref[ids]
        valid = (bits[ids] == cover[ids]) & (residual >= -110) & (residual <= 150)
        cost = np.abs(2 * z - target[ids])
        win = valid & (cost < best[ids])
        use = ids[win]
        current[use] = line
        best[use] = cost[win]
        report['available'] += int(valid.sum())
    use = current > 0
    new = owner.copy()
    for j, i in ((0, 0), (0, 1), (1, 0), (1, 1)):
        a, b = 2 * y[use] + j, 2 * x[use] + i
        new[a, b] = np.where(owner[a, b] > 0, current[use], 0)
    if not np.array_equal(owner > 0, new > 0):
        raise ValueError('coverage loss')
    report.update(
        accepted=int(use.sum()), quarter_changed=int((owner != new).sum()), occupied=int(np.count_nonzero(new))
    )
    file_check(s.plan)
    return new, report
