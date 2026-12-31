"""Complete jobs on the simulated survey, compared with its truth."""

import json
from pathlib import Path

import laspy
import numpy as np
import pytest
import rasterio

import jobs
from conftest import empty, run_job, settings


def leftovers(state, output):
    engine = state / 'engine'
    unfinished = [
        p.parent for p in engine.glob('*/*/status.json') if json.loads(p.read_text('utf8'))['state'] != 'completed'
    ]
    hidden = [p for p in engine.rglob('.*') if p.name.startswith(('.preparing', '.writing'))]
    return unfinished + hidden + list(Path(output).glob('*'))


def height_error(survey_folder, products):
    """Ground model minus true ground, its kind of support, and the north coordinate of every cell."""
    from simulated_survey import Site

    truth = json.loads((survey_folder / 'truth.json').read_text('utf8'))
    with rasterio.open(products / 'dem.tif') as grid, rasterio.open(products / 'dem_source.tif') as kind:
        dem, support, t = grid.read(1), kind.read(1), grid.transform
    row, col = np.indices(dem.shape)
    x = t.c + (col + 0.5) * t.a - truth['e0']
    y = t.f + (row + 0.5) * t.e - truth['n0']
    error = np.where(dem == -9999, np.nan, dem - truth['h0'] - Site().ground(x, y))
    return error, support, y


@pytest.fixture(scope='module')
def finished(survey_folder, tmp_path_factory):
    """One complete job for all tests of its results."""
    from runtime_portable import STATE

    empty(STATE)
    output = tmp_path_factory.mktemp('out')
    folder, record = run_job(STATE, settings(survey_folder, output))
    assert record['state'] == 'completed', record['message'] + (folder / 'output.log').read_text('utf8')[-3000:]
    return STATE, output, folder, record


def test_all_results_are_there(finished):
    _, output, _, record = finished
    result = Path(record['result']['folder'])
    assert result.parent == output and not list(output.glob('.*'))
    for name in ('index.html', 'cloud.html', '完成记录.json', '导入说明.txt'):
        assert (result / name).is_file()
    day = result / '20260715'
    with laspy.open(day / 'products/classified.las') as f:
        assert f.header.point_count == record['result']['points']
    raw = [laspy.open(p).header.point_count for p in sorted(day.glob('raw/*/mosaic.las'))]
    assert len(raw) == 2 and sum(raw) == record['result']['raw']
    strips = sorted((day / 'SmartPointCloud').glob('*.las'))
    assert sum(laspy.open(p).header.point_count for p in strips) == record['result']['points']


def test_ground_agrees_with_the_truth(finished, survey_folder):
    result = Path(finished[3]['result']['folder'])
    error, support, _ = height_error(survey_folder, result / '20260715/products')
    measured = error[support == 1]
    assert np.sqrt(np.nanmean(measured**2)) < 0.035 and abs(np.nanmedian(measured)) < 0.012


def test_both_flights_share_one_height_level(finished, survey_folder):
    """The second flight is 2 cm higher. Its part outside the common area must follow the first flight too."""
    result = Path(finished[3]['result']['folder'])
    error, support, north = height_error(survey_folder, result / '20260715/products')
    error[support != 1] = np.nan
    first_only = np.nanmedian(error[(north > -60) & (north < -20)])
    second_only = np.nanmedian(error[(north > 92) & (north < 112)])
    assert abs(second_only - first_only) < 0.02


def test_progress_covers_all_stages(finished):
    record = finished[3]
    assert record['fraction'] == 1 and set(record['stages']) == {'solve', 'build', 'export', 'check'}
    assert dict(record['result']['facts'])['架次'] == '2'


def test_same_flights_open_the_finished_result(finished, survey_folder):
    state, output, _, first = finished
    _, record = run_job(state, settings(survey_folder, output))
    assert record['result']['reused'] and record['result']['folder'] == first['result']['folder']


def test_solved_flights_are_reused_for_another_folder(finished, survey_folder, tmp_path):
    state, _, _, first = finished
    folder, record = run_job(state, settings(survey_folder, tmp_path / 'other'))
    assert record['state'] == 'completed' and record['result']['points'] == first['result']['points']
    assert (folder / 'output.log').read_text('utf8').count('复用输入一致且已核验的解算成果') == 2


def test_original_values_only(state, survey_folder, tmp_path):
    _, record = run_job(state, settings(survey_folder, tmp_path / 'out', mode='raw', device=''))
    result = Path(record['result']['folder'])
    assert record['state'] == 'completed' and record['result']['points'] == record['result']['raw']
    assert not (result / '20260715/products').exists() and (result / 'index.html').is_file()


@pytest.mark.parametrize('fraction', [0.1, 0.5, 0.85])
def test_stopped_job_leaves_nothing_behind(state, survey_folder, tmp_path, fraction):
    def watch(folder, record):
        if record.get('fraction', 0) > fraction and jobs.cancel_requested(folder) is None:
            jobs.request_cancel(folder)

    _, record = run_job(state, settings(survey_folder, tmp_path / 'out'), watch=watch)
    assert record['state'] == 'cancelled' and not leftovers(state, tmp_path / 'out')


def test_job_continues_after_a_crash(state, survey_folder, tmp_path):
    def watch(folder, record):
        if record.get('fraction', 0) > 0.25:
            jobs.force_stop(folder)

    config = settings(survey_folder, tmp_path / 'out')
    folder, record = run_job(state, config, watch=watch)
    assert record['state'] == 'failed' and '意外结束' in record['message']
    again = jobs.retry(state, folder)
    while jobs.status(again)['state'] not in jobs.FINAL:
        pass
    assert jobs.status(again)['state'] == 'completed'
    assert [p.name for p in (tmp_path / 'out').iterdir()] == ['点云_' + again.name]


def test_changed_file_is_noticed(state, raw_copy, tmp_path):
    config = settings(raw_copy, tmp_path / 'out')
    report = jobs.Scan(state, config).run()
    folder = jobs.create_request(state, 'run', config, {r['name']: r['token'] for r in report['rows']})
    path = next((raw_copy / 'raw').rglob('*.imr'))
    path.write_bytes(path.read_bytes() + bytes(32))
    jobs.submit(folder)
    while jobs.status(folder)['state'] not in jobs.FINAL:
        pass
    assert '重新扫描' in jobs.status(folder)['message']


def test_flat_ground_without_contour_lines(state, tmp_path):
    from simulated_survey import simulate

    simulate(tmp_path / 'flat', decimate=16, small=True, only=[0], flat=True)
    folder, record = run_job(state, settings(tmp_path / 'flat', tmp_path / 'out'))
    assert record['state'] == 'completed', (folder / 'output.log').read_text('utf8')[-3000:]
