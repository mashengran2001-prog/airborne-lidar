"""Disk space of a job, estimated before anything is computed. A full day can need more than 100 GB."""

import shutil
from collections import defaultdict
from pathlib import Path

# Bytes per valid return, measured on complete surveys at 80 m with their grids, previews and reports.
CLOUD = 33  # one complete cloud: original, adjusted or joined
DAY = 62  # classified day products and the strip files for other software


def size_text(size):
    """Bytes for people: 850 MB, 5.4 GB, 120 GB."""
    if size < 0.95e9:
        return f'{size / 1e6:.0f} MB'
    return f'{size / 1e9:.1f} GB' if size < 99.5e9 else f'{size / 1e9:,.0f} GB'


def existing(path):
    """The nearest folder of `path` that exists, for free space of a folder that is still to be made."""
    path = Path(path)
    while not path.exists() and path.parent != path:
        path = path.parent
    return path


def free(path):
    return shutil.disk_usage(existing(path)).free


def same_disk(a, b):
    try:
        return existing(a).stat().st_dev == existing(b).stat().st_dev
    except OSError:
        return False


def disk(path):
    """Short name of the drive for messages."""
    path = Path(path)
    return path.drive or path.anchor


def folder_size(path):
    return sum(f.stat().st_size for f in Path(path).rglob('*') if f.is_file())


def needed(returns, mode, finished=()):
    """(intermediate results, delivered results) in bytes.

    `returns` maps flight names to their number of valid returns. Flights in `finished` have been solved
    already, so their clouds need no further space among the intermediate results.
    """
    copies = 1 if mode == 'raw' else 2
    clouds = {name: n * CLOUD * copies for name, n in returns.items()}
    products = 0
    if mode != 'raw':
        days = defaultdict(list)
        for name, n in returns.items():
            days[name[:8]].append(n)
        for counts in days.values():
            products += sum(counts) * DAY
            # Every further flight of a day is joined with the largest one, original and adjusted.
            largest = max(counts)
            counts.remove(largest)
            products += 2 * CLOUD * sum(largest + n for n in counts)
    work = sum(size for name, size in clouds.items() if name not in finished) + products
    return work, sum(clouds.values()) + products


MANAGE = '在任务记录页左下角的“管理”中清理或更换中间结果的位置'


def shortage(work, results, workspace, output):
    """What is missing on which drive and what to do about it, or an empty string if everything fits."""
    if same_disk(workspace, output):
        total, room = work + results, free(output)
        if room >= total:
            return ''
        return (
            f'{disk(output)} 空间不足，中间结果和成果共需约 {size_text(total)}，可用 {size_text(room)}。'
            f'请清理磁盘，更换成果目录，或{MANAGE}'
        )
    short = []
    for need, folder, name, advice in (
        (work, workspace, '中间结果', MANAGE),
        (results, output, '成果', '更换成果目录'),
    ):
        room = free(folder)
        if room < need:
            short.append(
                f'{disk(folder)} 空间不足，{name}约需 {size_text(need)}，可用 {size_text(room)}。请清理磁盘，或{advice}'
            )
    return '。'.join(short)
