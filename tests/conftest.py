"""Shared fixtures. All tests run on Windows and Linux without flight data or a visible window."""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]
# The program reads its workspace from the environment when it is imported.
WORK = Path(tempfile.mkdtemp(prefix='airborne-lidar-test-')).resolve()
os.environ.update(LOCALAPPDATA=str(WORK / 'local'), QT_QPA_PLATFORM='offscreen', AIRBORNE_LIDAR_THREADS='2')


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(WORK, ignore_errors=True)


def empty(folder):
    """Delete a folder. Windows keeps files of a job until its process has ended completely."""
    for _ in range(100):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(0.1)
    raise TimeoutError(f'{folder} is still in use')


@pytest.fixture(scope='session')
def survey_folder():
    """Raw files of two short simulated flights, thinned to one sixteenth of the real pulse rate."""
    from simulated_survey import simulate

    folder = WORK / 'survey'
    simulate(folder, decimate=16, small=True)
    return folder


@pytest.fixture
def raw_copy(survey_folder, tmp_path):
    """A private copy of the survey that a test may damage."""
    folder = tmp_path / 'survey'
    shutil.copytree(survey_folder, folder, ignore=shutil.ignore_patterns('truth'))
    return folder


@pytest.fixture
def state():
    """An empty job folder."""
    from runtime_portable import STATE

    empty(STATE)
    STATE.mkdir(parents=True)
    return STATE


def settings(folder, output, **changes):
    values = dict(raw=str(folder / 'raw'), pos='', device=str(folder / 'device.xml'), output=str(output))
    return dict(values, **{'mode': 'smooth', 'reuse': True, **changes})


def run_job(state, config, flights=None, watch=None):
    """Scan, submit a job and wait for its end. `watch(folder, record)` sees every progress record."""
    import jobs

    report = jobs.Scan(state, config).run()
    chosen = {r['name']: r['token'] for r in report['rows'] if not flights or r['name'] in flights}
    folder = jobs.create_request(state, 'run', config, chosen)
    jobs.submit(folder)
    limit = time.time() + 600
    while time.time() < limit:
        record = jobs.status(folder)
        if watch:
            watch(folder, record)
        if record['state'] in jobs.FINAL:
            return folder, record
        time.sleep(0.05)
    raise TimeoutError(str(folder))
