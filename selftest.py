"""Check this source folder or a built program. Needs no flight data and opens no window.

python selftest.py                                quick check of modules, projection, paths and window
python selftest.py --full                         also a complete job on two simulated flights, about a minute
python selftest.py --exe dist/AirborneLiDAR.exe   the same job, done by the built program
"""

import argparse
import importlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / 'src'), str(HERE / 'tests')]


def quick(base):
    for name in ('laspy', 'lazrs', 'rasterio', 'scipy.spatial', 'production', 'delivery', 'pairing'):
        importlib.import_module(name)
    import pyproj
    from rasterio.crs import CRS

    import survey
    import ui_theme
    from jobs import checked_output, create_request
    from runtime_portable import STATE
    from store import load
    from ui_window import Window

    assert pyproj.CRS.from_epsg(4547).to_epsg() == 4547
    assert CRS.from_epsg(4547).to_epsg() == 4547
    assert STATE.is_relative_to(base)
    for height, expected in (('80m', True), ('80米', True), ('50m', False), ('60m', False), ('unknown', False)):
        assert survey.accepts_80('sample', [base / height / 'file.lvx']) is expected
    raw = base / 'input' / '80m'
    raw.mkdir(parents=True)
    settings = dict(raw=str(raw), pos='', device='', output=str(base / 'out'), mode='smooth', reuse=True)
    assert checked_output(settings) == base / 'out'
    try:
        checked_output(dict(settings, output=str(raw / 'out')))
    except ValueError:
        pass
    else:
        raise AssertionError('The input folder must not be used for output')
    request = create_request(STATE, 'scan', settings)
    assert load(request / 'request.json')['settings'] == settings
    app = ui_theme.configure()
    window = Window(auto_scan=False)
    assert window.windowTitle() and window.prepare.main.isEnabled()
    window.close()
    app.processEvents()
    print('OK: modules, projection, height filter, paths, request and window')


def complete(base, command):
    """Scan two simulated flights and process them, exactly as the window does it."""
    from jobs import create_request
    from runtime_portable import STATE
    from simulated_survey import simulate
    from store import load

    simulate(base / 'survey', decimate=16, small=True)
    settings = dict(
        raw=str(base / 'survey/raw'), pos='', device='', output=str(base / 'results'), mode='smooth', reuse=True
    )

    def run(kind, selected=None):
        folder = create_request(STATE, kind, settings, selected)
        subprocess.run([*map(str, command), '--' + kind, str(folder)], timeout=1800)
        record = load(folder / 'progress.json', {})
        if record.get('state') != 'completed':
            log = folder / 'output.log'
            print(log.read_text('utf8')[-4000:] if log.is_file() else 'no log')
            raise SystemExit(f"FAILED: {kind}  {record.get('message', 'the program did not start')}")
        return folder, record

    folder, _ = run('scan')
    rows = load(folder / 'scan.json')['rows']
    assert len(rows) == 2
    _, record = run('run', {r['name']: r['token'] for r in rows})
    result = Path(record['result']['folder'])
    assert (result / 'cloud.html').is_file() and (result / '20260715/products/classified.las').is_file()
    print(f"OK: complete job, {record['result']['points']:,} points in {record['elapsed_s']:.0f} s")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--full', action='store_true')
    parser.add_argument('--exe', type=Path)
    options = parser.parse_args()
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    with tempfile.TemporaryDirectory(prefix='airborne-lidar-', ignore_cleanup_errors=True) as folder:
        base = Path(folder).resolve()
        os.environ['LOCALAPPDATA'] = str(base / 'local')
        if options.exe:
            complete(base, [options.exe.resolve(strict=True)])
            return
        quick(base)
        if options.full:
            complete(base, [sys.executable, '-X', 'utf8', HERE / 'src' / 'entry.py'])


if __name__ == '__main__':
    main()
