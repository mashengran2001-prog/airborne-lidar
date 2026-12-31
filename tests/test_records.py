"""LAS records are read, changed and written in place. The results must equal those of plain laspy."""

import laspy
import numpy as np
import pytest

from records import Counts, Header, Records


@pytest.fixture
def cloud(tmp_path):
    rng = np.random.default_rng(4)
    header = Header(point_format=6, version='1.4')
    header.scales, header.offsets = np.full(3, 0.001), np.array([500000.0, 4600000.0, 1000.0])
    points = laspy.LasData(header)
    n = 30000
    points.x = 500000 + rng.uniform(0, 80, n)
    points.y = 4600000 + rng.uniform(0, 90, n)
    points.z = 1300 + rng.normal(0, 2, n)
    points.gps_time = np.sort(rng.uniform(1000, 1100, n))
    points.point_source_id = np.repeat([1, 2, 3], n // 3)
    points.classification = rng.choice([1, 7, 18], n)
    points.return_number = rng.integers(1, 4, n)
    points.number_of_returns = np.full(n, 3)
    path = tmp_path / 'cloud.las'
    points.write(path)
    return path


def test_header_statistics_equal_laspy(cloud, tmp_path):
    with laspy.open(cloud) as f:
        points = f.read_points(-1)
    ours, theirs = Header(point_format=6, version='1.4'), laspy.LasHeader(point_format=6, version='1.4')
    for header in (ours, theirs):
        header.scales, header.offsets = np.full(3, 0.001), np.array([500000.0, 4600000.0, 1000.0])
        for start in range(0, len(points), 7000):
            header.grow(points[start : start + 7000])
    for name in ('mins', 'maxs', 'number_of_points_by_return', 'point_count'):
        assert np.array_equal(getattr(ours, name), getattr(theirs, name)), name


def test_shifted_records_keep_everything_else(cloud):
    plain = np.concatenate([a.copy() for a in Records(cloud, 10000, 10000).chunks(3000)])
    moved = np.concatenate([a.copy() for a in Records(cloud, 10000, 10000, (5, -7, 11), 2, 9).chunks(3000)])
    for name, shift in zip('XYZ', (5, -7, 11), strict=True):
        assert np.array_equal(moved[name], plain[name] + shift)
    assert set(plain['point_source_id']) == {2} and set(moved['point_source_id']) == {9}
    others = [n for n in plain.dtype.names if n not in ('X', 'Y', 'Z', 'point_source_id')]
    assert all(np.array_equal(plain[n], moved[n]) for n in others)


def test_counts_of_mixed_and_uniform_blocks(cloud):
    whole, parts = Counts(), Counts()
    whole.add(next(Records(cloud, 0, 30000).chunks(30000)))
    for block in Records(cloud, 0, 30000).chunks(1700):
        parts.add(block)
    assert whole == parts and whole.strips[1:4].tolist() == [10000] * 3
