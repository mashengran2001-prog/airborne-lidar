"""Batch adapter for the approved boundary selection."""

import copy
import numpy as np
import rasterio
from field_sources import file_check, load
from local_seams import load_registered, improve
from project_ui import now, save


def refined_measure(pl, work, report, folder):
    verified = load(folder / 'plan.json')
    approved = load(folder / 'summary.json')
    if verified != pl:
        raise RuntimeError('输入计划变化')
    work.mkdir(parents=True, exist_ok=True)
    s, owner, dem, support = load_registered(folder)
    with rasterio.open(folder / 'cover.tif') as ds:
        if list(ds.bounds) != pl['extent'] or ds.shape != s.shape:
            raise ValueError('航带覆盖图不匹配')
        cover = ds.read(1)[::-1].copy()
    if not np.array_equal(owner > 0, cover > 0):
        raise ValueError('选带与实测覆盖不符')
    chosen, decision = improve(s, owner, dem, support, report)
    summary = copy.deepcopy(approved['measured'])
    ids, n, z, counts = s.pack(chosen, report)
    occupied = (chosen > 0).reshape(s.half[0], 2, s.half[1], 2).any((1, 3))
    if not np.array_equal(np.flatnonzero(occupied), ids) or len(z) != n.sum() or len(z) != sum(counts):
        raise ValueError('半米格覆盖或点数发生意外变化')
    if np.count_nonzero(chosen) != summary['cells'] or len(ids) != summary['half_cells']:
        raise ValueError('实测覆盖变化')
    stats = summary['strips']
    per_line = np.bincount(chosen.ravel(), minlength=len(stats) + 1)
    for i, a in enumerate(stats):
        if a['line'] != i + 1:
            raise ValueError('航带编号不连续')
        a['selected'] = int(counts[i])
        a['owned'] = int(per_line[i + 1])
    for key, a in [('owner', chosen), ('cover', cover), ('ids', ids), ('counts', n), ('z', z)]:
        np.save(work / (key + '.npy'), a)
    summary.update(time=now(), selected=sum(counts), seam_choice=decision)
    file_check(pl)
    save(work / 'plan.json', pl)
    save(work / 'measured.json', summary)
    report('交界择带完成', decision)
    return summary
