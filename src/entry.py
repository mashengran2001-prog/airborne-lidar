"""GUI and worker entry points in a single distribution."""

import sys, os, ctypes, traceback, contextlib, re, time
from pathlib import Path
import multiprocessing


def run_worker(path, action):
    from project_ui import STATE, load, save, now

    folder = Path(path).resolve(strict=True)
    parent = STATE / ('scans' if action == 'scan' else 'tasks')
    if folder.parent != parent or not re.fullmatch(r'\d{8}-\d{6}-[0-9a-f]{8}', folder.name):
        raise ValueError('无效的本地作业目录')
    req = load(folder / 'request.json', {})
    if req.get('action') != action or req.get('id') != folder.name or (folder / 'progress.json').exists():
        raise ValueError('作业不存在或已经提交')
    with (
        (folder / 'output.log').open('a', encoding='utf8', buffering=1) as stream,
        contextlib.redirect_stdout(stream),
        contextlib.redirect_stderr(stream),
    ):
        state = dict(state='running', worker_pid=os.getpid(), started=now())
        save(folder / 'status.json', state)
        try:
            from runner import Batch

            batch = Batch(folder)
            batch.run()
        except BaseException as error:
            detail = traceback.format_exc()
            (folder / 'error.log').write_text(detail, encoding='utf8')
            print(detail, flush=True)
            old = load(folder / 'progress.json', {})
            msg = str(error) or type(error).__name__
            old.update(
                state='failed', message=msg, updated=now(), events=old.get('events', []) + [now()[11:] + '  ' + msg]
            )
            save(folder / 'progress.json', old)
            state.update(state='failed', finished=now(), exit_code=1, error=msg)
            save(folder / 'status.json', state)
            return 1
        state.update(state='completed', finished=now(), exit_code=0)
        save(folder / 'status.json', state)
        return 0


def launch():
    if len(sys.argv) == 3 and sys.argv[1] in ('--scan', '--run'):
        return run_worker(sys.argv[2], sys.argv[1][2:])
    from runtime_portable import STATE

    STATE.mkdir(parents=True, exist_ok=True)
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('AirborneLiDAR.Desktop')
    from workbench import main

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
        session = ctypes.c_uint32()
        if (
            len(sys.argv) == 1
            and ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
            and session.value
        ):
            ctypes.windll.user32.MessageBoxW(
                None, '启动未完成，请检查本地配置或查看日志。\n' + str(p), '机载激光点云处理', 0x10
            )
        sys.exit(1)
