"""Recognise a folder with delivered results, so that the window can open its viewer page."""

import re
from pathlib import Path

from runtime_portable import KNOWN, PROJECT
from store import load

INNER = ('SmartPointCloud', 'products', 'preview', 'raw', 'adjusted', 'combined')
DAY = re.compile(r'20\d{6}($|_)')


def pages_of(path):
    """Viewer pages of a selected release, single day, strip folder or raw flight."""
    here = Path(path).resolve()
    if not here.is_dir():
        return {}
    for p in (here, *list(here.parents)[:3]):
        cloud, index = p / 'cloud.html', p / 'index.html'
        if cloud.is_file() or (index.is_file() and (p / 'current.json').is_file()):
            return dict(
                folder=str(p),
                cloud=str(cloud) if cloud.is_file() else '',
                index=str(index) if index.is_file() else '',
            )
        if (p / 'report.html').is_file() and (p / 'mosaic.las').is_file():
            return dict(folder=str(p), cloud=str(p / 'report.html'), index=str(p / 'report.html'))
        if p == here and p.name not in INNER and not DAY.match(p.name):
            break
    return {}


def find(path):
    """Viewer pages of a result folder, or of the latest result inside the selected folder."""
    p = Path(path).resolve()
    if p == PROJECT and (KNOWN / 'cloud.html').is_file():
        return pages_of(KNOWN)
    found = pages_of(p)
    if not found and p.is_dir():
        done = (q for q in sorted(p.glob('点云_*'), reverse=True) if (q / '完成记录.json').is_file())
        found = next(filter(None, map(pages_of, done)), {})
    return found


def scene_of(selected, folder):
    """The scene that belongs to a day folder chosen inside a result, for the link into the viewer."""
    try:
        day = Path(selected).resolve().relative_to(folder).parts[0]
    except (IndexError, ValueError):
        return ''
    if any(row.get('folder') == day for row in load(Path(folder) / 'current.json', {}).get('groups', [])):
        samples = load(Path(folder) / day / 'products/view/cloud/samples.json', {})
        return samples.get('samples', {}).get('all', {}).get('id', '')
    return ''
