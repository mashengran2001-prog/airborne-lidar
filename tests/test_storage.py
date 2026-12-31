"""Intermediate results can be cleared or moved without losing the job list."""

import json
import os
import shutil
import subprocess
import sys

import pytest

import storage
from runtime_portable import BASE, HOME
from store import load, save


@pytest.fixture
def filled(state):
    save(state / 'tasks/20260715-120000-0123abcd/request.json', dict(id='20260715-120000-0123abcd'))
    save(state / 'preferences.json', dict(mode='raw'))
    (HOME / 'checkpoints').mkdir(exist_ok=True)
    (HOME / 'checkpoints/20260715.csv').write_text('id', encoding='utf8')
    (state / 'engine/runs/a').mkdir(parents=True)
    (state / 'engine/runs/a/mosaic.las').write_bytes(b'0' * 1000)
    yield state
    (BASE / 'location.json').unlink(missing_ok=True)
    shutil.rmtree(HOME / 'checkpoints')


def test_clear_keeps_the_jobs(filled):
    assert storage.clear()
    assert not (filled / 'engine').exists() and (filled / 'tasks/20260715-120000-0123abcd/request.json').is_file()


def test_nothing_is_cleared_while_a_job_runs(filled):
    code = (
        f'import sys, time; sys.path.insert(0, {os.path.dirname(storage.__file__)!r}); import winapi\n'
        f'from pathlib import Path\nwith winapi.single_instance(Path({str(filled / "processor.lock")!r})):\n'
        ' print("held", flush=True); time.sleep(30)'
    )
    holder = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == 'held'
        assert not storage.clear() and (filled / 'engine/runs/a/mosaic.las').is_file()
        with pytest.raises(ValueError):
            storage.move(filled.parent / 'elsewhere')
    finally:
        holder.kill()
        holder.wait()


def test_move_takes_effect_at_the_next_start(filled, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, 'LONGEST', 200)  # temporary folders have long names
    target = storage.new_workspace(tmp_path)
    storage.move(target)
    show = 'import json, runtime_portable as r; print(json.dumps([str(r.HOME), str(r.MISSING_WORKSPACE)]))'
    source = os.path.dirname(storage.__file__)

    def start():
        return json.loads(subprocess.check_output([sys.executable, '-c', show], cwd=source, text=True))

    assert start() == [str(target), 'None']
    assert load(target / 'portable_state/preferences.json') == dict(mode='raw')
    assert (target / 'portable_state/tasks/20260715-120000-0123abcd/request.json').is_file()
    assert (target / 'checkpoints/20260715.csv').is_file()
    assert not (filled / 'engine').exists()
    # Without the drive the program starts in the default folder and can say which one is missing.
    target.rename(tmp_path / 'unplugged')
    assert start() == [str(HOME), str(target)]


def test_unsuitable_places_are_refused(tmp_path):
    for wrong in (HOME, HOME / 'inside', tmp_path / ('x' * 90)):
        with pytest.raises(ValueError):
            storage.new_workspace(wrong)
