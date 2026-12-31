"""Refine the strip choice along the boundaries of a finished first selection."""

import copy

import numpy as np
import rasterio

from field_sources import Selection, file_check
from local_seams import improve, load_registered
from store import now, read


def refined_measure(plan, folder, log):
    """Repeat the selection of `folder` with better matching strips at the boundaries. Coverage never changes."""
    if read(folder / 'plan.json') != plan:
        raise RuntimeError('输入计划变化')
    s, owner, dem, support = load_registered(folder)
    with rasterio.open(folder / 'cover.tif') as ds:
        if list(ds.bounds) != plan['extent'] or ds.shape != s.shape:
            raise ValueError('航带覆盖图不匹配')
        cover = ds.read(1)[::-1].copy()
    if not np.array_equal(owner > 0, cover > 0):
        raise ValueError('选带与实测覆盖不符')
    with log.span(0, 0.6):
        chosen, decision = improve(s, owner, dem, support, log)
    record = copy.deepcopy(read(folder / 'summary.json')['measured'])
    with log.span(0.6, 1):
        ids, n, z, counts = s.pack(chosen, log)
    occupied = (chosen > 0).reshape(s.half[0], 2, s.half[1], 2).any((1, 3))
    if not np.array_equal(np.flatnonzero(occupied), ids) or len(z) != n.sum() or len(z) != sum(counts):
        raise ValueError('半米格覆盖或点数发生意外变化')
    if np.count_nonzero(chosen) != record['cells'] or len(ids) != record['half_cells']:
        raise ValueError('实测覆盖变化')
    stats = record['strips']
    per_line = np.bincount(chosen.ravel(), minlength=len(stats) + 1)
    for i, a in enumerate(stats):
        if a['line'] != i + 1:
            raise ValueError('航带编号不连续')
        a['selected'] = int(counts[i])
        a['owned'] = int(per_line[i + 1])
    record.update(time=now(), selected=sum(counts), seam_choice=decision)
    file_check(plan)
    log(f"交界处 {decision['candidates']:,} 个格网参与比较，{decision['accepted']:,} 个改用衔接更好的航带")
    return Selection(chosen, cover, ids, n, z, record)
