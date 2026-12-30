"""Small JSON records shared by the window and the background job."""

import json
import time
import uuid
from datetime import datetime
from pathlib import Path


def now():
    return datetime.now().isoformat(timespec='seconds')


def read(path):
    """Read a record that must exist and be valid."""
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def load(path, default=None):
    """Read a record. A missing, locked or half-written file gives `default`."""
    try:
        return read(path)
    except (OSError, ValueError):
        return default


def save(path, data):
    """Replace a record in one step, so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex[:10] + '.tmp')
    try:
        with tmp.open('x', encoding='utf8') as stream:
            json.dump(data, stream, ensure_ascii=False, indent=1, allow_nan=False)
        # Windows refuses the replacement while a reader, an indexer or a virus scanner has the file open.
        for wait in (0.02, 0.06, 0.14, 0.32, 0.7):
            try:
                tmp.replace(path)
                return
            except PermissionError:
                time.sleep(wait)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def clean(text):
    """A path as people paste it, without surrounding blanks and quotes."""
    return (text or '').strip().strip('"').strip()


def stamp(files):
    """Path, size and modification time of input files. Unchanged stamps mean unchanged inputs."""
    records = []
    for path in files:
        st = path.stat()
        records.append({"path": str(path), "bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
    return records


def save_report(path, data):
    """Write a processing record that belongs to the results."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf8")
    tmp.replace(path)
