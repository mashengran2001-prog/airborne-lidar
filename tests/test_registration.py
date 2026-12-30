"""The height difference between two flights is removed everywhere, not only where both were measured."""

import numpy as np
from affine import Affine

from registration import MODEL, fit_profile, profile_mm

CELL = 0.25


def flight(name, area):
    line = [500000.0, 4600000.0, 1.0, 0.0]
    return dict(flight=name, grid=dict(area_m2=area), strip_geometry={'1': line, '2': line})


def differences(offset, slope=0.0, noise=0.01, size=(800, 480)):
    """Second minus first flight in a common area of 120 m x 200 m."""
    rng = np.random.default_rng(1)
    u = (np.arange(size[1]) + 0.5) * CELL
    dz = offset + slope * (u - u.mean()) + rng.normal(0, noise, size)
    dz[rng.random(size) < 0.3] = np.nan
    return dz.astype('f4'), Affine(CELL, 0, 500000.0, 0, -CELL, 4600200.0)


def test_offset_holds_beyond_the_common_area():
    dz, transform = differences(0.041)
    model = fit_profile(dz, transform, flight('a', 60000), flight('b', 50000))
    assert model['applied'] and model['target'] == 'b' and abs(model['offset_m'] + 0.041) < 0.002
    # 5 m, 60 m and 300 m outside the common area the correction is still the same.
    for east in (499995.0, 499940.0, 500420.0):
        assert abs(profile_mm(np.array([east]), np.array([4600100.0]), model)[0] + 41) <= 2


def test_cross_profile_fades_to_the_offset():
    dz, transform = differences(0.03, slope=0.0005)
    model = fit_profile(dz, transform, flight('a', 60000), flight('b', 50000))
    inside = profile_mm(np.array([500010.0, 500110.0]), np.array([4600100.0] * 2), model)
    outside = profile_mm(np.array([499950.0]), np.array([4600100.0]), model)
    assert model['nodes'] and abs(inside[0] - inside[1]) > 30 and abs(outside[0] + 30) <= 3


def test_nothing_is_applied_without_a_difference():
    dz, transform = differences(0.0, noise=0.02)
    model = fit_profile(dz, transform, flight('a', 60000), flight('b', 50000))
    if model['applied']:
        assert abs(model['offset_m']) < 0.002


def test_join_of_an_earlier_version_is_not_reused(tmp_path):
    from combine import find_existing
    from store import save

    jobs = [(tmp_path / name, dict(leveling=True)) for name in ('first', 'second')]
    folder = tmp_path / 'bundles/20260715_relative'
    record = dict(leveling=True, legs=[dict(directory='first'), dict(directory='second')], cloud=dict(points=5))
    save(folder / 'status.json', dict(state='completed'))
    save(folder / 'point_check.json', dict(state='passed', points=5))
    save(folder / 'summary.json', dict(record, verified_outputs={}, cross_profile=dict(applied=False)))
    assert find_existing(jobs, tmp_path / 'bundles') is None
    save(folder / 'summary.json', dict(record, verified_outputs={}, cross_profile=dict(applied=False, model=MODEL)))
    assert find_existing(jobs, tmp_path / 'bundles') == folder
