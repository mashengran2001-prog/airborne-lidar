"""Build the Windows x64 application from this source directory."""

from pathlib import Path
import argparse
import hashlib
import os
import struct
import subprocess
import sys

D = Path(__file__).resolve().parent
root = D / 'src'
out = D / 'dist'
builder = D / '.venv' / 'Scripts' / 'python.exe'
notice = D / 'THIRD-PARTY-NOTICES.txt'


def check_env():
    if os.name != 'nt' or sys.version_info[:2] != (3, 12) or struct.calcsize('P') != 8:
        raise SystemExit('Please build on Windows x64 with 64-bit CPython 3.12.')
    if not (root / 'entry.py').is_file():
        raise SystemExit('Extract the complete source ZIP before building.')
    if (root / 'AirborneLiDAR.local.json').exists():
        raise SystemExit('Build from the clean source folder. Keep per-machine settings next to the final executable.')


def run(args, env):
    subprocess.run([str(v) for v in args], cwd=D, env=env, check=True)


def main():
    check_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheelhouse', type=Path, help='Use an offline folder of wheels for pip.')
    parser.add_argument(
        '--prepare-only', action='store_true', help='Install dependencies and run tests without freezing.'
    )
    opt = parser.parse_args()
    env = os.environ.copy()
    for key in (
        'PYTHONPATH',
        'PYTHONHOME',
        'QT_PLUGIN_PATH',
        'QT_QPA_PLATFORM_PLUGIN_PATH',
        'PROJ_LIB',
        'PROJ_DATA',
        'GDAL_DATA',
        'VIRTUAL_ENV',
    ):
        env.pop(key, None)
    env.update(PYTHONUTF8='1', PYTHONNOUSERSITE='1', PYTHONIOENCODING='utf-8')
    if not builder.exists():
        run([sys.executable, '-m', 'venv', D / '.venv'], env)
    pip = [builder, '-m', 'pip']
    index = ['--no-index', '--find-links', opt.wheelhouse.resolve()] if opt.wheelhouse else []
    run(
        pip
        + [
            'install',
            '--disable-pip-version-check',
            '--only-binary=:all:',
            '--timeout',
            '45',
            *index,
            '-r',
            D / 'requirements.txt',
        ],
        env,
    )
    run(pip + ['check'], env)
    run([builder, '-X', 'utf8', D / 'selftest.py'], env)
    if opt.prepare_only:
        return
    (D / 'build').mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    cmd = [
        str(builder),
        '-X',
        'utf8',
        '-m',
        'PyInstaller',
        '--onefile',
        '--windowed',
        '--noconfirm',
        '--clean',
        '--noupx',
        '--name',
        'AirborneLiDAR',
        '--icon',
        str(root / 'lidar.ico'),
        '--version-file',
        str(D / 'version.txt'),
        '--specpath',
        str(D / 'build'),
        '--distpath',
        str(out),
        '--workpath',
        str(D / 'build'),
        '--paths',
        str(root),
        '--collect-data',
        'rasterio',
        '--collect-submodules',
        'rasterio',
        '--collect-submodules',
        'laspy',
        '--hidden-import',
        'lazrs',
        '--hidden-import',
        'scipy.spatial.transform._rotation',
        '--hidden-import',
        'PIL.WebPImagePlugin',
        '--hidden-import',
        'PIL._webp',
        '--exclude-module',
        'tkinter',
        '--exclude-module',
        'pytest',
        '--exclude-module',
        'matplotlib',
    ]
    for name in [
        'pyproj',
        'rasterio',
        'laspy',
        'pillow',
        'lazrs',
        'pyshp',
        'scipy',
        'numpy',
        'attrs',
        'affine',
        'contourpy',
        'certifi',
        'click',
    ]:
        cmd += ['--copy-metadata', name]
    for name in (
        'check.svg',
        'down.svg',
        'partial.svg',
        'lidar.ico',
        'window.qss',
        'terrain.png',
        'field_cloud.html',
        'field_view.html',
        'viewer.html',
    ):
        cmd += ['--add-data', str(root / name) + ':.']
    cmd += ['--add-data', str(notice) + ':.', str(root / 'entry.py')]

    run(cmd, env)
    exe = out / 'AirborneLiDAR.exe'
    with exe.open('rb') as f:
        checksum = hashlib.file_digest(f, 'sha256').hexdigest()
    print('Built', exe)
    print('SHA256', checksum)


if __name__ == '__main__':
    main()
