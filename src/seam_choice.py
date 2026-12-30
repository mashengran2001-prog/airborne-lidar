"""Choose complete 0.5 m cells at seams. Heights are only used for ranking."""

import numpy as np
from scipy import ndimage as ndi


def measured_seam(surface):
    v = surface['source']
    return ((v != 0) & (ndi.maximum_filter(v, 3) != ndi.minimum_filter(v, 3))) | (surface['mixed'] > 0)


def opposite_heights(dem, y, x):
    # Returning twice the predicted height preserves integer precision.
    return np.stack(
        [dem[y - dy, x - dx].astype('i8') + dem[y + dy, x + dx] for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1))]
    )


def choose_cells(primary, secondary):
    """Both inputs cover the same original quarter cells, with identical registration.
    Keep the existing selection at edges, uncertain surfaces and ties.
    """
    assert np.array_equal(primary['n'] > 0, secondary['n'] > 0)
    support = (primary['support'] == 1) & (secondary['support'] == 1)
    interior = ndi.minimum_filter(support, size=3, mode='constant', cval=0)
    possible = interior & (measured_seam(primary) | measured_seam(secondary))
    ap = primary['dem']
    bp = secondary['dem']
    y, x = np.nonzero(possible & (ap != bp))
    # A sloping plane gives the same centre from any opposing pair.
    estimates = np.vstack([opposite_heights(d, y, x) for d in (ap, bp)])
    target = np.median(estimates, axis=0)
    a = ap[y, x].astype('i8') * 2
    b = bp[y, x].astype('i8') * 2
    use = np.abs(b - target) < np.abs(a - target)
    mask = np.zeros(ap.shape, bool)
    mask[y[use], x[use]] = True
    return mask, dict(seam=int(possible.sum()), distinct=len(x), alternative=int(use.sum()))
