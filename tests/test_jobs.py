"""Job folders, records of dead processes, messages for errors, space estimates and progress."""

import errno
import os
import subprocess
import sys
import time

import pytest

import jobs
import space
import winapi
from conftest import settings
from problems import explain
from progress import Cancelled, Reporter
from store import load, save


def test_record_is_replaced_in_one_step(tmp_path):
    path = tmp_path / 'record.json'
    save(path, {'n': 1})
    with pytest.raises(ValueError):
        save(path, {'n': float('nan')})
    assert load(path) == {'n': 1}
    assert [p.name for p in tmp_path.iterdir()] == ['record.json']


def test_unreadable_record_gives_the_default(tmp_path):
    path = tmp_path / 'record.json'
    path.write_text('{"n": ', encoding='utf8')
    assert load(path, {}) == {} and load(tmp_path / 'missing.json') is None


def make_job(state, **status):
    folder = state / 'tasks' / '20260715-120000-0123abcd'
    folder.mkdir(parents=True)
    save(folder / 'request.json', dict(id=folder.name, action='run', settings={}, selected={'a': 'b'}))
    save(folder / 'progress.json', dict(state='running', message='', step='solve'))
    save(folder / 'status.json', dict(state='running', **status))
    return folder


def test_job_of_a_dead_process_is_failed(state):
    done = subprocess.Popen([sys.executable, '-c', ''])
    done.wait()
    assert jobs.status(make_job(state, worker_pid=done.pid, started_at=time.time()))['state'] == 'failed'


def test_recycled_process_number_is_not_the_job(state):
    # This test process is alive, but it started long after the time in the record.
    assert jobs.status(make_job(state, worker_pid=os.getpid(), started_at=time.time() - 9e5))['state'] == 'failed'


def test_running_job_is_recognised(state):
    folder = make_job(state, worker_pid=os.getpid(), started_at=time.time())
    assert jobs.status(folder)['state'] == 'running'


def test_only_one_process_holds_the_lock(tmp_path):
    lock = tmp_path / 'processor.lock'
    source = os.path.dirname(jobs.__file__)
    code = (
        f'import sys; sys.path.insert(0, {source!r}); import winapi; from pathlib import Path\n'
        f'with winapi.single_instance(Path({str(lock)!r})) as free: print(free)'
    )
    with winapi.single_instance(lock) as free:
        assert free
        assert subprocess.check_output([sys.executable, '-c', code], text=True).strip() == 'False'
    assert subprocess.check_output([sys.executable, '-c', code], text=True).strip() == 'True'


def test_results_never_go_into_the_raw_folder(survey_folder, tmp_path):
    good = settings(survey_folder, tmp_path / 'out')
    assert jobs.checked_output(good) == (tmp_path / 'out').resolve()
    for wrong in (survey_folder / 'raw' / 'out', jobs.HOME / 'out', 'relative/path', ''):
        with pytest.raises(ValueError):
            jobs.checked_output(dict(good, output=str(wrong)))


@pytest.mark.parametrize(
    'error, words',
    [
        (OSError(errno.ENOSPC, 'No space left on device'), '空间不足'),
        (PermissionError(errno.EACCES, 'denied', 'a.las'), '没有读写权限'),
        (FileNotFoundError(errno.ENOENT, 'missing', 'a.lvx'), '找不到文件'),
        (MemoryError(), '内存不足'),
        (KeyError('cells'), '程序内部错误'),
        (ValueError('航带号转换错误'), '航带号转换错误'),
    ],
)
def test_messages_say_what_happened(error, words, tmp_path):
    text = explain(error, [str(tmp_path)])
    assert words in text and 'Traceback' not in text


def test_space_grows_with_joined_flights():
    one = {'20260715-093000_00011': 10**7}
    two = dict(one, **{'20260715-103000_00012': 10**7})
    apart = dict(one, **{'20260716-103000_00012': 10**7})
    raw, _ = space.needed(one, 'raw')
    single, _ = space.needed(one, 'smooth')
    assert raw < single < space.needed(apart, 'smooth')[0] < space.needed(two, 'smooth')[0]
    # Solved flights need no more room in the workspace, but the results have the same size.
    work, results = space.needed(two, 'smooth', finished=two)
    assert work < results == space.needed(two, 'smooth')[1]


def test_progress_only_moves_forward(tmp_path):
    log = Reporter(tmp_path, 'smooth')
    seen = []
    for step in ('scan', 'solve', 'build', 'export', 'check'):
        log(step, step=step)
        with log.span(0.2, 0.9):
            for value in (0.0, 0.5, 0.3, 1.0):
                log.tick(value)
                seen.append(log.info['fraction'])
    assert seen == sorted(seen) and 0.9 < seen[-1] < 1
    log.finish('ok', 'completed')
    record = load(tmp_path / 'progress.json')
    assert record['fraction'] == 1 and record['state'] == 'completed' and set(record['stages']) >= {'solve', 'check'}


def test_cancel_request_stops_at_the_next_line(tmp_path):
    log = Reporter(tmp_path, 'raw')
    log('one')
    jobs.request_cancel(tmp_path)
    log.polled = 0
    with pytest.raises(Cancelled):
        log('two')


def test_locked_progress_file_does_not_end_the_job(tmp_path, monkeypatch):
    import progress

    def refuse(*_):
        raise PermissionError(13, 'in use')

    monkeypatch.setattr(progress, 'save', refuse)
    Reporter(tmp_path, 'raw')('still running')
