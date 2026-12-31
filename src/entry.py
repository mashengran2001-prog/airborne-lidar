"""GUI and worker entry points in a single distribution."""

import contextlib
import multiprocessing
import os
import re
import sys
import time
import traceback
from pathlib import Path

import winapi

TITLE = '机载激光点云处理'
JOB_NAME = re.compile(r'\d{8}-\d{6}-[0-9a-f]{8}')


def run_worker(path, action):
    """Run one submitted request and leave a final record in every case."""
    from runtime_portable import STATE
    from store import load, now, save

    folder = Path(path).resolve(strict=True)
    parent = STATE / ('scans' if action == 'scan' else 'tasks')
    if folder.parent != parent or not JOB_NAME.fullmatch(folder.name):
        raise ValueError('无效的本地作业目录')
    req = load(folder / 'request.json', {})
    if req.get('action') != action or req.get('id') != folder.name or (folder / 'progress.json').exists():
        raise ValueError('作业不存在或已经提交')
    with (
        (folder / 'output.log').open('a', encoding='utf8', buffering=1) as stream,
        contextlib.redirect_stdout(stream),
        contextlib.redirect_stderr(stream),
    ):
        state = dict(state='running', worker_pid=os.getpid(), started=now(), started_at=time.time())
        state.update(machine=winapi.MACHINE, process_created=winapi.process_started(os.getpid()))
        save(folder / 'status.json', state)
        from progress import Cancelled

        batch, field = None, ''
        try:
            from runner import Batch

            batch = Batch(folder)
            batch.run()
            outcome, note, code = 'completed', '', 0
        except Cancelled:
            outcome, note, code = 'cancelled', '已停止，未保存成果。已核验的中间结果会在下次复用', 0
        except BaseException as error:
            from problems import explain

            detail = traceback.format_exc()
            with contextlib.suppress(OSError):  # a full disk must not hide the reason
                (folder / 'error.log').write_text(detail, encoding='utf8')
                print(detail, flush=True)
            folders = [STATE, req.get('settings', {}).get('output')]
            outcome, note, code = 'failed', explain(error, folders), 1
            field = getattr(error, 'field', '')
        if outcome != 'completed':
            if batch:
                batch.log.finish(note, outcome, field=field)
            else:
                save(folder / 'progress.json', dict(state=outcome, message=note, updated=now(), events=[note]))
        state.update(state=outcome, finished=now(), exit_code=code, error=note)
        save(folder / 'status.json', state)
        return code


def launch():
    if len(sys.argv) == 3 and sys.argv[1] in ('--scan', '--run'):
        return run_worker(sys.argv[2], sys.argv[1][2:])
    from runtime_portable import STATE

    STATE.mkdir(parents=True, exist_ok=True)
    winapi.name_application('AirborneLiDAR.Desktop')
    from ui_window import main

    return main()


if __name__ == '__main__':
    multiprocessing.freeze_support()
    try:
        sys.exit(launch())
    except Exception:
        err = traceback.format_exc()
        p = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'AirborneLiDAR' / 'startup.log'
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(err, encoding='utf8')
        except OSError:
            pass
        if len(sys.argv) == 1:
            winapi.startup_message(TITLE, '启动未完成，请检查本地配置或查看日志。\n' + str(p))
        sys.exit(1)
