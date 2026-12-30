"""Local smoke test. No flight files or desktop windows are needed."""
from pathlib import Path
import os
import sys
import tempfile

def main():
    here = Path(__file__).resolve().parent
    sys.path.insert(0, str(here / 'src'))
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    with tempfile.TemporaryDirectory(prefix='airborne-lidar-') as tmp:
        base = Path(tmp).resolve()
        os.environ['LOCALAPPDATA'] = str(base)
        import laspy
        import rasterio
        import pyproj
        import scipy
        import production
        import delivery_ui
        import survey
        from project_ui import create_request, checked_output, STATE, load
        from workbench import configure, Window
        assert pyproj.CRS.from_epsg(4547).to_epsg() == 4547
        assert rasterio.crs.CRS.from_epsg(4547).to_epsg() == 4547
        assert STATE.is_relative_to(base)
        for height, expected in [('80m', True), ('80米', True), ('50m', False), ('60m', False), ('unknown', False)]:
            assert survey.accepts_80('sample', [base / height / 'file.lvx']) is expected
        raw = base / 'input' / '80m'
        raw.mkdir(parents=True)
        cfg = {'raw':str(raw), 'pos':'', 'device':'', 'output':str(base / 'out'),
               'mode':'smooth', 'reuse':True}
        assert checked_output(cfg) == base / 'out'
        try:
            checked_output(dict(cfg, output=str(raw / 'out')))
        except ValueError:
            pass
        else:
            raise AssertionError('The input folder must not be used for output')
        request = create_request(STATE, 'scan', cfg)
        assert load(request / 'request.json')['settings'] == cfg
        app = configure()
        view = Window(auto_scan=False)
        assert view.windowTitle() and len(view.edits) == 4 and not view.go.isEnabled()
        view.close()
        app.processEvents()
    print('OK: numerical modules, CRS, height filtering, paths, request, Qt window.')

if __name__ == '__main__':
    main()
