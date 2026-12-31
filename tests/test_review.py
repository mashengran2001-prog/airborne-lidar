"""Regression tests for workspace moves, worker identity and out-of-order results."""

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio

import field_color
import field_terrain
import jobs
import parallel
import storage
import winapi
from conftest import run_job, settings
from runtime_portable import HOME
from store import load, save, stamp


def workspace(tmp_path, monkeypatch):
    home = tmp_path / 'local/workspace'
    state = home / 'portable_state'
    state.mkdir(parents=True)
    monkeypatch.setattr(storage, 'BASE', home.parent)
    monkeypatch.setattr(storage, 'HOME', home)
    monkeypatch.setattr(storage, 'STATE', state)
    return home, tmp_path / 'moved'


@pytest.mark.parametrize('name', ('checkpoints/20260715.csv', 'imagery/20260715_ms.tif'))
def test_move_preserves_existing_material(tmp_path, monkeypatch, name):
    home, target = workspace(tmp_path, monkeypatch)
    for folder, data in [(target, b'original'), (home, b'new')]:
        (folder / name).parent.mkdir(parents=True)
        (folder / name).write_bytes(data)
    with pytest.raises(ValueError, match='覆盖'):
        storage.move(target)
    assert (target / name).read_bytes() == b'original'
    assert (home / name).read_bytes() == b'new'
    assert not (storage.BASE / 'location.json').exists()


def test_image_stamp_follows_verified_image_only(tmp_path, monkeypatch):
    home, target = workspace(tmp_path, monkeypatch)
    src = home / 'imagery/20260715_ms.tif'
    src.parent.mkdir()
    src.write_bytes(b'original')
    meta = src.with_suffix('.json')
    record = dict(day='20260715', state='passed', epsg=4547, bands_nm=[660, 555, 450], cell_mm=100, image=stamp([src]))
    save(meta, record)
    monkeypatch.setattr(field_color, 'PROFILE', {})
    monkeypatch.setattr(field_color, 'HOME', home)
    assert field_color.point_scene('20260715')['kind'] == 2
    with src.open('ab') as stream:
        stream.write(b'changed')
    with pytest.raises(ValueError, match='不匹配'):
        storage.move(target)
    assert not (storage.BASE / 'location.json').exists()
    src.write_bytes(b'original')
    record['image'] = stamp([src])
    save(meta, record)
    storage.move(target)
    monkeypatch.setattr(field_color, 'HOME', target)
    assert field_color.point_scene('20260715')['kind'] == 2
    assert load(meta) == record
    assert (target / src.relative_to(home)).read_bytes() == b'original'


def test_cleanup_propagates_failure(tmp_path, monkeypatch):
    workspace(tmp_path, monkeypatch)
    (storage.STATE / 'engine').mkdir()

    def locked(path, ignore_errors=False):
        if not ignore_errors:
            raise PermissionError('busy')

    monkeypatch.setattr(storage.shutil, 'rmtree', locked)
    with pytest.raises(PermissionError):
        storage.clear()


def test_completed_results_do_not_spin_and_order_is_preserved(monkeypatch):
    release = threading.Event()
    completed = set()
    original = parallel.wait

    def work(item):
        if item == 0:
            assert release.wait(5)
        return item

    def check(pending, *args, **kwargs):
        if completed:
            release.set()
            assert completed.isdisjoint(pending)
        done, unfinished = original(pending, *args, **kwargs)
        completed.update(done)
        return done, unfinished

    monkeypatch.setattr(parallel, 'wait', check)
    assert list(parallel.ordered(work, [0, 1], 2, parallel.Gate(2), lambda value: None)) == [0, 1]
    assert len(completed) == 2


def test_later_error_stops_earlier_work():
    gate = parallel.Gate(2)

    def work(item):
        if not item:
            gate.stop.wait(3)
        else:
            raise ValueError('second')

    with pytest.raises(ValueError, match='second'):
        list(parallel.ordered(work, [0, 1], 2, gate, lambda value: None))
    assert gate.stop.is_set()


def test_force_requires_matching_active_worker(tmp_path, monkeypatch):
    called = []
    worker = dict(state='running', worker_pid=321, started_at=time.time(), process_created=5.5, machine=winapi.MACHINE)
    save(tmp_path / 'status.json', worker)
    monkeypatch.setattr(winapi, 'stop_process', lambda pid, start: called.append((pid, start)) or True)
    assert jobs.force_stop(tmp_path)
    save(tmp_path / 'progress.json', dict(state='completed'))
    assert not jobs.force_stop(tmp_path)
    assert called == [(321, 5.5)]


@pytest.mark.skipif(os.name != 'nt', reason='Windows process handle')
def test_stale_pid_does_not_terminate_current_process(monkeypatch):
    attempts = []
    monkeypatch.setattr(winapi._k32, 'TerminateProcess', lambda *args: attempts.append(args) or True)
    pid = os.getpid()
    born = winapi.process_started(pid)
    assert not winapi.still_running(pid, born - 2)
    assert not winapi.stop_process(pid, None)
    assert not winapi.stop_process(pid, born - 2)
    assert not attempts
    assert winapi.stop_process(pid, born)
    assert len(attempts) == 1


def test_added_and_removed_checkpoints_refresh_report_only(state, survey_folder, tmp_path):
    config = settings(survey_folder, tmp_path / 'out')
    table = HOME / 'checkpoints/20260715.csv'
    table.parent.mkdir(exist_ok=True)

    def run():
        folder, status = run_job(state, config)
        assert status['state'] == 'completed', (folder / 'output.log').read_text(encoding='utf8')[-900:]
        return Path(status['result']['folder'])

    first = run()
    rel = Path('20260715/products')
    with rasterio.open(first / rel / 'dem.tif') as dem:
        row, col = (dem.read(1) != dem.nodata).nonzero()
        x, y = dem.xy(int(row[0]), int(col[0]))
    try:
        table.write_text(f'id,easting,northing,ellipsoid_height_m\ncheck,{x},{y},1200\n', encoding='utf8')
        second = run()
        assert second != first and (second / rel / 'checkpoints.csv').is_file()
        assert load(second / rel / 'summary.json')['checkpoints']['used'] == 1
        assert load(second / 'current.json')['groups'][0]['checkpoints'] == 1
        assert not (first / rel / 'checkpoints.csv').exists()
        key = (rel / 'classified.las').as_posix()
        assert (
            load(first / '完成记录.json')['files'][key]['sha256']
            == load(second / '完成记录.json')['files'][key]['sha256']
        )
        assert run() == second
    finally:
        table.unlink(missing_ok=True)
    last = run()
    assert load(last / rel / 'summary.json')['checkpoints']['used'] == 0
    assert not (last / rel / 'checkpoints.csv').exists()


@pytest.mark.parametrize(
    'size, dense_fraction, expected',
    [(8, 0, True), (8, 0.25, True), (8, 1, True), (60, 1, True), (61, 1, False), (62, 0, True)],
)
def test_echo_check_only_for_large_planes(size, dense_fraction, expected):
    # Same flat upper surface and same tolerance, different distributions below it.
    cells = size**2
    dense = int(cells * dense_fraction)
    plan = dict(shape=(size * 2, size * 2), extent=[0, 0, size / 2, size / 2])
    upper = np.full((size, size), 1200, 'i4')
    grids = dict(dem=np.zeros_like(upper), dsm=upper, ceiling=upper)
    echoes = [[600] * 15 + [1200]] * dense + [[600, 1200, 1200]] * (cells - dense)
    primary = SimpleNamespace(
        ids=np.arange(cells),
        counts=np.array(list(map(len, echoes)), dtype='i4'),
        z=np.concatenate(echoes).astype('i4'),
    )
    rows = field_terrain.decide_objects(plan, primary, grids, lambda message: None)
    assert len(rows) == 1 and rows[0]['manmade'] is expected
    assert np.all(grids['objects'] == int(expected))
    assert (rows[0]['echo_abs_m'] is None) == (size <= 60)


@pytest.mark.parametrize(
    'change',
    [
        {'worker_pid': None},
        {'worker_pid': 2**32 + 9},
        {'started_at': None},
        {'started_at': 'not-a-time'},
        {'machine': 'unrelated-' + winapi.MACHINE},
        {'process_created': None},
    ],
)
def test_damaged_or_foreign_worker_is_not_active(tmp_path, monkeypatch, change):
    live = dict(
        state='running',
        worker_pid=os.getpid(),
        started_at=time.time(),
        process_created=winapi.process_started(os.getpid()),
        machine=winapi.MACHINE,
    )
    if change.get('worker_pid') == 2**32 + 9:
        change = dict(worker_pid=2**32 + os.getpid())
    save(tmp_path / 'status.json', dict(live, **change))
    save(tmp_path / 'progress.json', dict(state='running'))
    if winapi.WINDOWS:
        monkeypatch.setattr(winapi._k32, 'TerminateProcess', lambda *_: pytest.fail('unrelated process'))
    else:
        monkeypatch.setattr(
            winapi.signal, 'pidfd_send_signal', lambda *_: pytest.fail('unrelated process'), raising=False
        )
    assert jobs.status(tmp_path)['state'] == 'failed'
    assert not jobs.force_stop(tmp_path)


@pytest.mark.parametrize('bad', [None, [], 5, {'state': 'running'}])
def test_orphaned_progress_does_not_block_the_next_job(tmp_path, bad):
    save(tmp_path / 'progress.json', {'state': 'running'})
    if bad is not None:
        save(tmp_path / 'status.json', bad)
    assert jobs.status(tmp_path)['state'] == 'failed'
    assert not jobs.force_stop(tmp_path)
    jobs.request_cancel(tmp_path)
    assert jobs.status(tmp_path)['state'] == 'cancelled'


def test_terminal_records_take_priority_and_do_not_trigger_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(winapi, 'stop_process', lambda *_: pytest.fail('final job'))
    save(tmp_path / 'progress.json', dict(state='running'))
    save(tmp_path / 'status.json', dict(state='cancelled'))
    assert jobs.status(tmp_path)['state'] == 'cancelled'
    save(tmp_path / 'result.json', dict(folder=str(tmp_path), points=123))
    save(tmp_path / 'status.json', dict(state='completed'))
    assert jobs.status(tmp_path)['result']['points'] == 123
    save(tmp_path / 'progress.json', dict(state='completed', result={'points': 123}))
    save(tmp_path / 'status.json', [])
    assert jobs.status(tmp_path)['state'] == 'completed'
    assert not jobs.force_stop(tmp_path)


def test_copied_job_and_queued_launcher_are_checked_separately(tmp_path, monkeypatch):
    pid = os.getpid()
    identity = dict(worker_pid=pid, machine=winapi.MACHINE, process_created=winapi.process_started(pid))
    metadata = dict(identity, submitted=time.time(), job_directory=str(tmp_path))
    save(tmp_path / 'job.json', metadata)
    assert jobs.status(tmp_path)['state'] == 'queued'
    save(tmp_path / 'status.json', dict(identity, started_at=time.time(), state='running'))
    save(tmp_path / 'progress.json', dict(state='running'))
    assert jobs.status(tmp_path)['state'] == 'running'
    monkeypatch.setattr(winapi, 'stop_process', lambda *_: pytest.fail('moved task'))
    save(tmp_path / 'job.json', dict(metadata, job_directory=str(tmp_path / 'old')))
    assert jobs.status(tmp_path)['state'] == 'failed'
    assert not jobs.force_stop(tmp_path)


@pytest.mark.skipif(not winapi.WINDOWS, reason='Sharing flags of Windows log handles')
def test_legacy_worker_needs_its_open_log(tmp_path, monkeypatch):
    pid = os.getpid()
    save(tmp_path / 'job.json', dict(worker_pid=pid, job_directory=str(tmp_path)))
    save(tmp_path / 'status.json', dict(worker_pid=pid, state='running', started=time.strftime('%Y-%m-%dT%H:%M:%S')))
    save(tmp_path / 'progress.json', dict(state='running'))
    monkeypatch.setattr(winapi, 'stop_process', lambda *_: pytest.fail('no exact process identity'))
    with (tmp_path / 'output.log').open('a', encoding='utf8'):
        assert jobs.status(tmp_path)['state'] == 'running'
        assert not jobs.force_stop(tmp_path)
    assert jobs.status(tmp_path)['state'] == 'failed'
    assert not jobs.force_stop(tmp_path)


def test_old_task_without_machine_or_log_cannot_latch_onto_an_existing_pid(tmp_path):
    save(tmp_path / 'status.json', dict(state='running', worker_pid=os.getpid(), started_at=time.time()))
    save(tmp_path / 'progress.json', dict(state='running'))
    os.utime(tmp_path, (time.time() - 600,) * 2)
    assert jobs.status(tmp_path)['state'] == 'failed'
    assert not jobs.force_stop(tmp_path)
