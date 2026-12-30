"""The scan finds complete flights and names the reason for every other one."""

import os

import pytest

import pairing
from conftest import settings

FIRST = '20260715-093000_00011'
SECOND = '20260715-103000_00012'


def scan(folder, **changes):
    return pairing.scan(settings(folder, folder / 'out', **changes), lambda *_: None)[0]


def file(folder, pattern, number=0):
    return sorted((folder / 'raw').rglob(pattern))[number]


def test_complete_flights(survey_folder):
    report = scan(survey_folder)
    assert [r['name'] for r in report['rows']] == [FIRST, SECOND]
    assert not report['problems'] and not report['skipped']
    row = report['rows'][0]
    assert row['strips'] == 3 and len(row['track']) == 3 and row['fixed'] > 100


def test_estimate_of_returns_is_close(survey_folder):
    from laser import PACKET, estimate_returns, packets

    paths = sorted((survey_folder / 'raw').rglob('*.lvx'))
    found = sum(int((block['returns']['xyz'][..., 0] > 0).sum()) for p in paths for block in packets(p))
    assert PACKET.itemsize == 1279 and abs(estimate_returns(paths) / found - 1) < 0.02


def test_calibration_file_is_found_in_the_raw_folder(survey_folder):
    assert scan(survey_folder, device='')['device'].endswith('device.xml')


@pytest.mark.parametrize(
    'pattern, words',
    [('*.fmcompb', '.fmcompb'), ('*.fmnav', '没有定位文件覆盖'), ('*.imr', 'IMR'), ('*0002_1.lvx', '缺少分段')],
)
def test_missing_file_is_named(raw_copy, pattern, words):
    file(raw_copy, pattern).unlink()
    report = scan(raw_copy)
    assert [r['name'] for r in report['rows']] == [SECOND]
    assert [p['flight'] for p in report['problems']] == [FIRST] and words in report['problems'][0]['reason']


@pytest.mark.parametrize('cut', [700, 1279 * 40])
def test_interrupted_copy_is_recognised(raw_copy, cut):
    path = file(raw_copy, '*0003.lvx')
    os.truncate(path, path.stat().st_size - cut)
    report = scan(raw_copy)
    assert '不完整' in report['problems'][0]['reason'] and path.name in report['problems'][0]['reason']


def test_other_heights_are_skipped(raw_copy):
    (raw_copy / 'raw/80m').rename(raw_copy / 'raw/120m')
    report = scan(raw_copy)
    assert not report['rows'] and [s['flight'] for s in report['skipped']] == [FIRST, SECOND]


@pytest.mark.parametrize(
    'field, value', [('raw', '/nowhere/data'), ('device', '/nowhere/device.xml'), ('pos', '/nowhere/pos'), ('raw', '')]
)
def test_wrong_path_names_its_field(survey_folder, field, value):
    if value and os.name == 'nt':
        value = 'C:' + value.replace('/', '\\')
    with pytest.raises(pairing.InputError) as caught:
        scan(survey_folder, **{field: value})
    assert caught.value.field == field


def test_foreign_xml_is_refused(raw_copy):
    (raw_copy / 'device.xml').write_text('<a/>', encoding='utf8')
    with pytest.raises(pairing.InputError, match='D-LiDAR2000'):
        scan(raw_copy)
