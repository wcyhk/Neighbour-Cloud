"""Prepare isolated RoboMaster EP SDK runtime for offline direct control.

Clones (or downloads via archive when Git is unavailable) the pinned official
RoboMaster-SDK revision into .runtime/ep-sdk/source, builds an isolated
Python 3.12 virtualenv in .runtime/ep-sdk/venv, and runs a no-network,
no-hardware import + synthetic H.264/Opus codec self-check.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

SDK_REPO = 'https://github.com/dji-sdk/RoboMaster-SDK.git'
SDK_COMMIT = 'ff6646e115ab125af3207a4ed3df42cc76c795b2'
SDK_ARCHIVE_URL = f'https://github.com/dji-sdk/RoboMaster-SDK/archive/{SDK_COMMIT}.zip'
PACKAGES = {
    'av': '19.0.2',
    'numpy': '2.5.2',
    'opencv-python-headless': '4.14.0.94',
    'ifaddr': '0.2.0',
    'netaddr': '1.3.0',
    'qrcode': '8.2',
    'Pillow': '11.3.0',
}

_SELF_CHECK = """
import json
import sys
from pathlib import Path
from types import SimpleNamespace

root = Path(sys.argv[1])
source = Path(sys.argv[2])
sys.path.insert(0, str(root))


def no_network(event, args):
    if (event.startswith('socket.') and event != 'socket.gethostname') or event in {'subprocess.Popen', 'os.system'}:
        raise RuntimeError('offline EP self-check forbids sockets and child processes')


sys.addaudithook(no_network)
import av
import numpy as np
import qrcode
from PIL import Image  # noqa: F401
from ep_runtime.bootstrap import load_sdk
from ep_runtime.codecs import H264Decoder, OpusDecoder

robot, media = load_sdk(source / 'src')
assert callable(robot.Robot.initialize) and callable(robot.Robot.play_audio)
assert callable(qrcode.make)

view = SimpleNamespace(_video_decoder=H264Decoder())
encoder = av.CodecContext.create('libx264', 'w')
encoder.width, encoder.height, encoder.pix_fmt = 64, 48, 'yuv420p'
encoder.thread_count = 2
encoder.options = {'preset': 'ultrafast', 'tune': 'zerolatency'}
packets = []
for value in (0, 64, 128):
    frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), value, dtype=np.uint8), format='bgr24')
    packets.extend(encoder.encode(frame))
packets.extend(encoder.encode(None))
frames = []
for packet in packets:
    frames.extend(media.LiveView._h264_decode(view, bytes(packet)))
frames.extend(media.LiveView._h264_decode(view, b''))
assert len(frames) == 3 and all(frame.shape == (48, 64, 3) for frame in frames)

opus = av.CodecContext.create('libopus', 'w')
opus.sample_rate, opus.layout, opus.format = 48000, 'mono', 's16'
silent = av.AudioFrame.from_ndarray(np.zeros((1, 960), dtype=np.int16), format='s16', layout='mono')
silent.sample_rate = 48000
encoded = list(opus.encode(silent)) + list(opus.encode(None))
decoder = OpusDecoder()
decoded = [decoder.decode(bytes(packet)) for packet in encoded]
assert decoded and all(len(packet) == 1920 for packet in decoded)

try:
    import socket
    socket.socket()
except RuntimeError as error:
    assert 'forbids sockets' in str(error)
else:
    raise AssertionError('socket guard did not block')

print(json.dumps({
    'ok': True,
    'python': sys.version.split()[0],
    'sdk_import_verified': True,
    'synthetic_h264_frames': len(frames),
    'synthetic_opus_packets': len(decoded),
    'socket_guard_verified': True,
    'robot_contacted': False,
}))
""".strip()


def venv_python_path(venv_dir: Path) -> Path:
    """Return the platform-specific Python executable inside an EP SDK venv."""
    return venv_dir / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def _extract_sdk_archive(source_dir: Path) -> None:
    """Download and safely extract src/ and LICENSE from the pinned SDK archive."""
    prefix = f'RoboMaster-SDK-{SDK_COMMIT}'
    if source_dir.exists():
        shutil.rmtree(source_dir)
    source_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp:
        archive_path = Path(tmp.name)
    try:
        with urllib.request.urlopen(SDK_ARCHIVE_URL, timeout=120) as response, archive_path.open('wb') as out:
            shutil.copyfileobj(response, out)
        with zipfile.ZipFile(archive_path) as archive:
            for info in archive.infolist():
                raw_name = info.filename
                if raw_name.startswith('/') or '\\' in raw_name:
                    raise ValueError('unsafe_sdk_archive_entry')
                parts = PurePosixPath(raw_name).parts
                if not parts or parts[0] != prefix or any(part in ('', '.', '..') for part in parts):
                    raise ValueError('unsafe_sdk_archive_entry')
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError('unsafe_sdk_archive_symlink')
                if info.is_dir() or len(parts) < 2:
                    continue
                rel_parts = parts[1:]
                if rel_parts[0] != 'src' and rel_parts != ('LICENSE',):
                    continue
                destination = (source_dir / Path(*rel_parts)).resolve()
                if not destination.is_relative_to(source_dir.resolve()):
                    raise ValueError('unsafe_sdk_archive_entry')
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, 'r') as src, destination.open('wb') as dst:
                    shutil.copyfileobj(src, dst)
        (source_dir / '.source-commit').write_text(SDK_COMMIT, encoding='utf-8')
    finally:
        archive_path.unlink(missing_ok=True)


def ensure_sdk_source(source_dir: Path) -> None:
    """Clone or download the pinned official RoboMaster-SDK commit."""
    robot_py = source_dir / 'src/robomaster/robot.py'
    marker = source_dir / '.source-commit'
    if robot_py.is_file():
        if (source_dir / '.git').is_dir() and shutil.which('git'):
            head = subprocess.check_output(
                ['git', '-C', str(source_dir), 'rev-parse', 'HEAD'],
                text=True,
            ).strip()
            if head == SDK_COMMIT:
                subprocess.run(
                    ['git', '-C', str(source_dir), 'diff', '--exit-code', 'HEAD', '--', 'src', 'LICENSE'],
                    check=True,
                    capture_output=True,
                )
                return
        elif marker.is_file() and marker.read_text(encoding='utf-8').strip() == SDK_COMMIT:
            return

    if shutil.which('git'):
        if source_dir.exists() and not (source_dir / '.git').is_dir():
            shutil.rmtree(source_dir)
        source_dir.mkdir(parents=True, exist_ok=True)
        if not (source_dir / '.git').is_dir():
            subprocess.run(['git', '-C', str(source_dir), 'init'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(source_dir), 'remote', 'add', 'origin', SDK_REPO], check=True, capture_output=True)
        subprocess.run(
            ['git', '-C', str(source_dir), 'fetch', '--depth', '1', 'origin', SDK_COMMIT],
            check=True,
        )
        subprocess.run(['git', '-C', str(source_dir), 'checkout', '-f', 'FETCH_HEAD'], check=True, capture_output=True)
        subprocess.run(
            ['git', '-C', str(source_dir), 'diff', '--exit-code', 'HEAD', '--', 'src', 'LICENSE'],
            check=True,
            capture_output=True,
        )
    else:
        _extract_sdk_archive(source_dir)

    if not robot_py.is_file():
        raise RuntimeError('official RoboMaster-SDK source missing src/robomaster/robot.py')


def ensure_sdk_venv(venv_dir: Path) -> Path:
    """Create the isolated Python 3.12 virtualenv and install pinned packages."""
    python_exe = venv_python_path(venv_dir)
    uv = shutil.which('uv')
    if not python_exe.is_file():
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        if uv:
            subprocess.run([uv, 'venv', '--python', sys.executable, str(venv_dir)], check=True)
        else:
            subprocess.run([sys.executable, '-m', 'venv', str(venv_dir)], check=True)
    specs = [f'{pkg}=={ver}' for pkg, ver in PACKAGES.items()]
    if uv:
        subprocess.run([uv, 'pip', 'install', '--python', str(python_exe), *specs], check=True)
    else:
        subprocess.run([str(python_exe), '-m', 'pip', 'install', *specs], check=True)
    return python_exe


def run_self_check(root: Path, source_dir: Path, python_exe: Path) -> dict:
    """Run the no-network, no-hardware import and codec verification subprocess."""
    completed = subprocess.run(
        [str(python_exe), '-c', _SELF_CHECK, str(root), str(source_dir)],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout.strip())


def prepare(root: Path) -> dict:
    """Prepare .runtime/ep-sdk source and venv and return verification summary."""
    root = Path(root).resolve()
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(f'Python 3.12 is required for EP SDK runtime (got {sys.version.split()[0]})')
    sdk_root = root / '.runtime/ep-sdk'
    source_dir = sdk_root / 'source'
    venv_dir = sdk_root / 'venv'
    ensure_sdk_source(source_dir)
    python_exe = ensure_sdk_venv(venv_dir)
    check = run_self_check(root, source_dir, python_exe)
    return {
        'sdk_root': str(sdk_root),
        'sdk_commit': SDK_COMMIT,
        'venv_python': str(python_exe),
        'packages': PACKAGES,
        'self_check': check,
    }


def main() -> int:
    """CLI entrypoint for preparing the isolated offline EP SDK runtime."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    summary = prepare(args.root)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
