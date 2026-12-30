"""Paths and file protocol shared by the offline window and the numerical worker."""

from datetime import datetime
from pathlib import Path
import ctypes
import json
import os
import re
import subprocess
import time
import uuid

from runtime_portable import UI, HOME, STATE, EXE, PROJECT, KNOWN, DEFAULTS, cli, child_environment


def now():
    return datetime.now().isoformat(timespec='seconds')


def load(p, default=None):
    try:
        return json.loads(Path(p).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return default


def save(p, data):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.' + uuid.uuid4().hex[:10] + '.tmp')
    with tmp.open('x', encoding='utf8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=1, allow_nan=False)
    for wait in [0.02, 0.06, 0.14, 0.32, 0.7]:
        try:
            tmp.replace(p)
            return
        except PermissionError:
            time.sleep(wait)
    tmp.replace(p)


def clean(s):
    return (s or '').strip().strip('"').strip()


def absolute(s, label):
    s = clean(s)
    if not s:
        raise ValueError('请选择' + label)
    path = Path(s)
    if not path.is_absolute() or ':' in str(path)[2:] or str(path).startswith(('\\\\?\\', '\\\\.\\')):
        raise ValueError(label + '需要完整的 Windows 路径')
    return path


def checked_output(config):
    raw = absolute(config['raw'], '原始数据目录')
    target = absolute(config['output'], '成果目录')
    path = target.resolve()
    if path.exists() and not path.is_dir():
        raise ValueError('成果位置需要选择文件夹')
    roots = [raw]
    if clean(config.get('pos')):
        p = absolute(config['pos'], '配套定位路径')
        roots.append(p.parent if p.is_file() else p)
    if any(path.is_relative_to(r.resolve()) for r in roots):
        raise ValueError('请把成果目录选在原始数据和定位目录之外，以免写入采集盘的原件目录')
    if path.is_relative_to(HOME):
        raise ValueError('请选择程序目录以外的成果位置')
    outside = path
    while not outside.exists() and outside.parent != outside:
        outside = outside.parent
    if not outside.is_dir():
        raise ValueError('成果盘未连接或父目录无法访问')
    if any(x in str(path) for x in '*?<>|"') or any(
        x.endswith((' ', '.')) or Path(x).is_reserved() for x in path.parts[1:]
    ):
        raise ValueError('成果目录包含 Windows 不支持的名称')
    return path


def create_request(state, kind, settings, selected=None):
    if kind not in ('scan', 'run'):
        raise ValueError('未识别的操作')
    if kind == 'run':
        if not selected:
            raise ValueError('请先勾选可用架次')
        checked_output(settings)
    identity = datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    folder = state / ('tasks' if kind == 'run' else 'scans') / identity
    folder.mkdir(parents=True)
    save(
        folder / 'request.json',
        dict(id=identity, created=now(), action=kind, settings=settings, selected=selected or {}),
    )
    return folder


def environment():
    return child_environment()


def submit(folder):
    proc = subprocess.Popen(
        cli(folder, 'run'),
        cwd=folder,
        env=child_environment(True),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    info = dict(job_directory=str(folder), worker_pid=proc.pid)
    save(folder / 'job.json', info)
    return info


def status(folder):
    record = load(folder / 'progress.json', {})
    if record.get('state') in ('completed', 'failed', 'cancelled'):
        return record
    run = load(folder / 'job.json', {})
    if run.get('job_directory'):
        job = Path(run['job_directory'])
        raw = load(job / 'status.json', {})
        if raw.get('state') in ('failed', 'completed'):
            record = load(folder / 'progress.json', record)
            if record.get('state') not in ('completed', 'failed', 'cancelled'):
                record.update(state='failed', message=raw.get('error') or '后台进程已退出，请查看作业记录')
        elif (raw.get('worker_pid') and raw.get('state') == 'running') or (not raw and run.get('worker_pid')):
            s = ctypes.c_uint32()
            if not ctypes.windll.kernel32.ProcessIdToSessionId(
                int(raw.get('worker_pid') or run.get('worker_pid')), ctypes.byref(s)
            ):
                record.update(state='failed', message='后台进程已结束，可重新提交。已核验的数据仍保留。')
    elif not record and (time.time() - folder.stat().st_mtime) > 120:
        record.update(state='failed', message='上次提交未完成，可以重新提交')
    return record or dict(state='queued', message='正在启动后台任务')


def find_results(path):
    """Recognise a selected release, single day, strip folder or raw flight."""
    here = Path(path).resolve()
    if not here.is_dir():
        return {}
    for p in (here, *list(here.parents)[:3]):
        if (p / 'cloud.html').is_file() or (p / 'index.html').is_file() and (p / 'current.json').is_file():
            return dict(
                folder=str(p),
                cloud=str(p / 'cloud.html') if (p / 'cloud.html').is_file() else '',
                index=str(p / 'index.html') if (p / 'index.html').is_file() else '',
            )
        if (p / 'report.html').is_file() and (p / 'mosaic.las').is_file():
            return dict(folder=str(p), cloud=str(p / 'report.html'), index=str(p / 'report.html'))
        if (
            p == here
            and p.name not in ('SmartPointCloud', 'products', 'preview', 'raw', 'adjusted', 'combined')
            and not re.match(r'^20\d{6}($|_)', p.name)
        ):
            break
    return {}


def published_link(path):
    p = Path(path).resolve()
    if p == PROJECT and (KNOWN / 'cloud.html').is_file():
        return find_results(KNOWN)
    answer = find_results(p)
    if answer:
        return answer
    if p.is_dir():
        for q in sorted(p.glob('点云_*'), reverse=True):
            if (q / '完成记录.json').is_file():
                hit = find_results(q)
                if hit:
                    return hit
    return {}
