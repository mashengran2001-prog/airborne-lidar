"""Job folders: how the window submits, follows, stops and repeats background work.

Each job has its own folder. The window writes request.json, job.json and cancel.request. The job writes
status.json, progress.json, output.log, and result.json or error.log.
"""

import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import winapi
from runtime_portable import HOME, child_environment, cli
from store import clean, load, now, save

ACTIVE = ('queued', 'running')
FINAL = ('completed', 'failed', 'cancelled')
KEEP_SCANS = 20


def absolute(text, label):
    text = clean(text)
    if not text:
        raise ValueError('请选择' + label)
    path = Path(text)
    if not path.is_absolute() or ':' in str(path)[2:] or str(path).startswith(('\\\\?\\', '\\\\.\\')):
        raise ValueError(label + '需要完整的 Windows 路径')
    return path


def checked_output(config):
    """The resolved result folder. Raises ValueError with advice if it cannot be used."""
    raw = absolute(config['raw'], '原始数据目录')
    path = absolute(config['output'], '成果目录').resolve()
    if path.exists() and not path.is_dir():
        raise ValueError('成果位置需要选择文件夹')
    roots = [raw]
    if clean(config.get('pos')):
        pos = absolute(config['pos'], '配套定位路径')
        roots.append(pos.parent if pos.is_file() else pos)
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
    if winapi.WINDOWS and len(str(path)) > 140:
        # The deepest result file adds about 115 characters. Windows programs stop at 259.
        raise ValueError(
            f'成果目录路径有 {len(str(path))} 个字符，过长时部分软件无法打开成果。请选 140 个字符以内的位置'
        )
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


def submit(folder):
    """Start the background process of a job. It keeps running after the window closes."""
    proc = subprocess.Popen(
        cli(folder, 'run'),
        cwd=folder,
        env=child_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=winapi.DETACHED,
    )
    save(
        folder / 'job.json',
        dict(
            job_directory=str(folder),
            worker_pid=proc.pid,
            submitted=time.time(),
            machine=winapi.MACHINE,
            process_created=winapi.process_started(proc.pid),
        ),
    )


def retry(state, folder):
    """Submit the same flights and settings again. Checked intermediate results are reused."""
    request = job_request(folder)
    if not request.get('selected'):
        raise ValueError('原任务记录不完整，请返回处理页重新选择')
    new = create_request(state, 'run', request['settings'], request['selected'])
    submit(new)
    return new


def _record(folder, name):
    value = load(folder / name)
    return value if isinstance(value, dict) else {}


def job_request(folder):
    req = _record(folder, 'request.json')
    if not isinstance(req.get('settings'), dict) or not isinstance(req.get('selected'), dict):
        return {}
    return req


def _local(folder, submitted, worker):
    for info in (worker, submitted):
        host = info.get('machine', winapi.MACHINE)
        if not isinstance(host, str) or host.casefold() != winapi.MACHINE.casefold():
            return False
    path = submitted.get('job_directory', str(folder))
    return isinstance(path, str) and Path(path) == folder


def _running(folder, submitted, worker):
    if worker.get('state') != 'running' or not _local(folder, submitted, worker):
        return False
    reported = worker.get('started_at') or worker.get('started')
    created = worker.get('process_created')
    if 'machine' in worker or 'process_created' in worker:
        if not winapi.valid_time(created) or not winapi.valid_time(worker.get('started_at')):
            return False
    elif submitted or (folder / 'output.log').exists() or time.time() - folder.stat().st_mtime > 120:
        # Old records lack a machine ID. A copy of the log has no local writer.
        if not winapi.legacy_log_in_use(folder / 'output.log'):
            return False
    return winapi.still_running(worker.get('worker_pid'), reported, created)


def status(folder):
    """Return live progress only while the recorded worker or its launcher can be identified."""
    record = _record(folder, 'progress.json')
    if record.get('state') in FINAL:
        return record
    submitted = _record(folder, 'job.json')
    worker = _record(folder, 'status.json')
    state = worker.get('state')
    if state in FINAL:
        record = _record(folder, 'progress.json')
        if record.get('state') in FINAL:
            return record
        if state == 'completed':
            result = _record(folder, 'result.json')
            if result.get('folder'):
                return dict(state='completed', result=result, fraction=1.0, message=result.get('message', ''))
        if state == 'cancelled':
            return dict(state='cancelled', message='已停止')
        return dict(state='failed', message=worker.get('error') or '后台进程已退出，请查看完整日志')
    if _running(folder, submitted, worker):
        return record if record.get('state') in ACTIVE else dict(state='running', message='正在读取任务进度')
    if not worker and not record and time.time() - folder.stat().st_mtime <= 120:
        # The single-file launcher starts before the worker writes status.json.
        if not submitted or (
            _local(folder, submitted, {})
            and winapi.still_running(
                submitted.get('worker_pid'), submitted.get('submitted'), submitted.get('process_created')
            )
        ):
            return dict(state='queued', message='正在启动后台任务')
    # A final update may have won the race with the liveness check.
    latest = _record(folder, 'progress.json')
    if latest.get('state') in FINAL:
        return latest
    if (folder / 'cancel.request').exists():
        return dict(state='cancelled', message='已停止')
    pid = worker.get('worker_pid')
    if (
        state == 'running'
        and _local(folder, submitted, worker)
        and winapi.valid_pid(pid)
        and winapi.process_started(pid) is None
    ):
        return dict(
            state='failed', message='后台进程意外结束，可能是电脑重启或断电。可以重新提交，已核验的中间结果会复用'
        )
    return dict(state='failed', message='无法核实原任务的后台进程，请检查日志。可以重新提交，已核验的中间结果会复用')


def request_cancel(folder):
    """Ask a job to stop at its next checkpoint, normally within a few seconds."""
    (folder / 'cancel.request').write_text(now(), encoding='ascii')


def cancel_requested(folder):
    """Seconds since the user asked the job to stop, or None."""
    try:
        return time.time() - (folder / 'cancel.request').stat().st_mtime
    except OSError:
        return None


def force_stop(folder):
    """End the process of a job that ignored a cancel request."""
    worker = _record(folder, 'status.json')
    submitted = _record(folder, 'job.json')
    if worker.get('state') != 'running' or not worker.get('machine') or not _local(folder, submitted, worker):
        return False
    if not winapi.valid_time(worker.get('started_at')) or not winapi.valid_time(worker.get('process_created')):
        return False
    if (folder / 'job.json').exists() and not submitted:
        return False
    if (folder / 'progress.json').exists() and _record(folder, 'progress.json').get('state') not in ACTIVE:
        return False
    return winapi.stop_process(worker.get('worker_pid'), worker['process_created'])


def all_jobs(state):
    """Job folders, newest first."""
    return [
        d for d in sorted((state / 'tasks').glob('*'), reverse=True) if d.is_dir() and (d / 'request.json').is_file()
    ]


def completed(state):
    """Request and result of the finished jobs, newest first."""
    for folder in all_jobs(state):
        record = _record(folder, 'progress.json')
        if record.get('state') == 'completed' and isinstance(record.get('result'), dict):
            yield job_request(folder), record


def earlier_results(state, tokens):
    """Folders of existing results for flights whose files are unchanged. `tokens` maps names to them."""
    found = {}
    for request, record in completed(state):
        folder = record['result'].get('folder', '')
        fresh = [n for n, t in request.get('selected', {}).items() if n not in found and tokens.get(n) == t]
        if fresh and folder and Path(folder).is_dir():
            found.update(dict.fromkeys(fresh, folder))
    return found


def seconds_per_return(state, mode):
    """Speed of the latest complete computation on this computer, or None."""
    for request, record in completed(state):
        result = record['result']
        if request.get('settings', {}).get('mode') == mode and not result.get('reused') and result.get('raw'):
            stages = record.get('stages', {})
            # A job that reused solved flights says nothing about the speed.
            later = min((v for k, v in stages.items() if k in ('build', 'export')), default=0)
            if later - stages.get('solve', 0) > 0.1 * record.get('elapsed_s', 0):
                return record['elapsed_s'] / result['raw']
    return None


def prune_scans(state):
    """Scan folders are only needed until the window has read them. Keep the latest few for diagnosis."""
    for folder in sorted((state / 'scans').glob('*'), reverse=True)[KEEP_SCANS:]:
        shutil.rmtree(folder, ignore_errors=True)


class ScanError(RuntimeError):
    """The scan could not be done. `field` names the setting to correct, if it is one."""

    def __init__(self, message, field=''):
        super().__init__(message)
        self.field = field


class Scan:
    """One scan process that the window can abandon when the user changes a path."""

    def __init__(self, state, settings):
        self.state = state
        self.settings = settings
        self.folder = None
        self.proc = None
        self.stopped = False
        self.lock = threading.Lock()

    def run(self):
        """Start the process, wait for it and return its report. Raises ScanError."""
        self.folder = create_request(self.state, 'scan', self.settings)
        with self.lock:
            if self.stopped:
                raise ScanError('扫描已取消')
            self.proc = subprocess.Popen(
                cli(self.folder, 'scan'),
                cwd=self.folder,
                env=child_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=winapi.HIDDEN,
            )
        errors = self.proc.communicate()[1]
        report = load(self.folder / 'scan.json')
        if self.proc.returncode or report is None:
            record = load(self.folder / 'progress.json', {})
            detail = errors.decode('utf8', 'replace').strip()[-500:]
            raise ScanError(record.get('message') or detail or '未能完成扫描', record.get('field', ''))
        prune_scans(self.state)
        return report

    def message(self):
        """What the process is doing."""
        return load(self.folder / 'progress.json', {}).get('message', '') if self.folder else ''

    def stop(self):
        with self.lock:
            self.stopped = True
            if self.proc and self.proc.poll() is None:
                # A one-file build runs the scan in a child process, which reads this request itself.
                (self.folder / 'cancel.request').write_text(now(), encoding='ascii')
                if not getattr(sys, 'frozen', False):
                    self.proc.kill()
