"""Background and on-demand GitHub Releases auto-updater for Windows installer builds."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx

DEFAULT_REPO = 'wcyhk/Neighbour-Cloud'
TAG_PREFIX = 'windows-offline-v'
INSTALLER_ASSET = 'Neighbour-Platform-Setup.exe'
SHA256_ASSET = 'Neighbour-Platform-Setup.exe.sha256'
STAGED_FILENAME = 'staged-update.json'
VERSION_FILE = 'VERSION.txt'
_VERSION_RE = re.compile(r'^(?:windows-offline-v|v)?(\d+)\.(\d+)\.(\d+)$')
_SHA256_RE = re.compile(r'\b([a-f0-9]{64})\b')


def parse_version(value: str) -> tuple[int, int, int] | None:
    """Parse X.Y.Z or windows-offline-vX.Y.Z into a 3-integer tuple."""
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.fullmatch(value.strip())
    if match is None:
        return None
    return (int(match[1]), int(match[2]), int(match[3]))


def read_installed_version(app_dir: Path) -> str:
    """Read VERSION.txt from app_dir, returning '0.0.0' if missing or invalid."""
    path = Path(app_dir) / VERSION_FILE
    try:
        raw = path.read_text(encoding='utf-8').strip()
    except OSError:
        return '0.0.0'
    parsed = parse_version(raw)
    if parsed is None:
        return '0.0.0'
    return f'{parsed[0]}.{parsed[1]}.{parsed[2]}'


def parse_sha256_text(text: str) -> str | None:
    """Extract a valid lowercase 64-hex SHA-256 digest from a .sha256 manifest."""
    if not isinstance(text, str):
        return None
    match = _SHA256_RE.search(text.lower())
    return match[1] if match else None


def select_latest_release(releases: list[dict[str, Any]], current_version: str) -> dict[str, Any] | None:
    """Return the highest non-draft, non-prerelease windows-offline-v* release newer than current_version."""
    current = parse_version(current_version) or (0, 0, 0)
    best: tuple[tuple[int, int, int], dict[str, Any]] | None = None
    for rel in releases:
        if not isinstance(rel, dict) or rel.get('draft') or rel.get('prerelease'):
            continue
        tag = str(rel.get('tag_name') or '').strip()
        if not tag.startswith(TAG_PREFIX):
            continue
        ver_tuple = parse_version(tag)
        if ver_tuple is None or ver_tuple <= current:
            continue
        assets = {
            str(a.get('name') or ''): str(a.get('browser_download_url') or '')
            for a in (rel.get('assets') or [])
            if isinstance(a, dict)
        }
        exe_url = assets.get(INSTALLER_ASSET, '')
        sha_url = assets.get(SHA256_ASSET, '')
        if not exe_url.startswith('https://') or not sha_url.startswith('https://'):
            continue
        info = {
            'version': f'{ver_tuple[0]}.{ver_tuple[1]}.{ver_tuple[2]}',
            'tag': tag,
            'installer_url': exe_url,
            'sha256_url': sha_url,
        }
        if best is None or ver_tuple > best[0]:
            best = (ver_tuple, info)
    return best[1] if best else None


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def read_staged_update(data_dir: Path) -> dict[str, Any] | None:
    """Read staged-update.json if valid and its installer file still matches the stored SHA-256."""
    staged_file = Path(data_dir) / 'updates' / STAGED_FILENAME
    if not staged_file.is_file():
        return None
    try:
        data = json.loads(staged_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ver = parse_version(str(data.get('version') or ''))
    exe_path = Path(str(data.get('installer_path') or ''))
    expected_sha = str(data.get('sha256') or '').lower()
    if ver is None or not expected_sha or not exe_path.is_file():
        return None
    try:
        if _file_sha256(exe_path) != expected_sha:
            return None
    except OSError:
        return None
    return data


async def check_and_stage_update(
    app_dir: Path,
    data_dir: Path,
    *,
    repo: str = DEFAULT_REPO,
    transport: httpx.AsyncBaseTransport | None = None,
    connect_timeout: float = 2.5,
) -> dict[str, Any]:
    """Check GitHub Releases, download & verify SHA-256, and stage installer for next launch."""
    app_path = Path(app_dir)
    data_path = Path(data_dir)
    updates_dir = data_path / 'updates'
    current_version = read_installed_version(app_path)
    existing_staged = await asyncio.to_thread(read_staged_update, data_path)

    headers = {
        'Accept': 'application/vnd.github+json',
        'User-Agent': 'NeighbourPlatform-Updater/1.0',
    }
    api_url = f'https://api.github.com/repos/{repo}/releases?per_page=10'
    try:
        async with httpx.AsyncClient(
            transport=transport,
            follow_redirects=True,
            trust_env=False,
        ) as client:
            rel_resp = await client.get(
                api_url,
                headers=headers,
                timeout=httpx.Timeout(connect=connect_timeout, read=10.0, write=5.0, pool=2.0),
            )
            if rel_resp.status_code != 200:
                if existing_staged:
                    return {'status': 'already_staged', 'version': existing_staged['version'], 'current_version': current_version}
                return {'status': 'unavailable', 'current_version': current_version, 'code': rel_resp.status_code}
            try:
                releases = rel_resp.json()
            except ValueError:
                return {'status': 'unavailable', 'current_version': current_version}
            if not isinstance(releases, list):
                return {'status': 'unavailable', 'current_version': current_version}

            candidate = select_latest_release(releases, current_version)
            if candidate is None:
                return {'status': 'up_to_date', 'current_version': current_version}

            cand_ver = parse_version(candidate['version'])
            if existing_staged:
                staged_ver = parse_version(str(existing_staged.get('version') or ''))
                if staged_ver is not None and cand_ver is not None and staged_ver >= cand_ver:
                    return {
                        'status': 'already_staged',
                        'version': existing_staged['version'],
                        'installer_path': existing_staged['installer_path'],
                        'current_version': current_version,
                    }

            sha_resp = await client.get(
                candidate['sha256_url'],
                headers={'User-Agent': headers['User-Agent']},
                timeout=httpx.Timeout(connect=connect_timeout, read=10.0, write=5.0, pool=2.0),
            )
            if sha_resp.status_code != 200:
                return {'status': 'unavailable', 'current_version': current_version}
            expected_sha = parse_sha256_text(sha_resp.text)
            if expected_sha is None:
                return {'status': 'hash_mismatch', 'current_version': current_version}

            updates_dir.mkdir(parents=True, exist_ok=True)
            ver = candidate['version']
            target_exe = updates_dir / f'Neighbour-Platform-Setup-{ver}.exe'
            part_exe = updates_dir / f'Neighbour-Platform-Setup-{ver}.exe.part'
            part_exe.unlink(missing_ok=True)

            hasher = hashlib.sha256()
            try:
                async with client.stream(
                    'GET',
                    candidate['installer_url'],
                    headers={'User-Agent': headers['User-Agent']},
                    timeout=httpx.Timeout(connect=connect_timeout, read=120.0, write=10.0, pool=2.0),
                ) as dl_resp:
                    if dl_resp.status_code != 200:
                        return {'status': 'unavailable', 'current_version': current_version}
                    with part_exe.open('wb') as out:
                        async for chunk in dl_resp.aiter_bytes():
                            if chunk:
                                hasher.update(chunk)
                                out.write(chunk)
            except (httpx.HTTPError, OSError):
                part_exe.unlink(missing_ok=True)
                return {'status': 'unavailable', 'current_version': current_version}

            actual_sha = hasher.hexdigest().lower()
            if actual_sha != expected_sha:
                part_exe.unlink(missing_ok=True)
                return {'status': 'hash_mismatch', 'current_version': current_version}

            part_exe.replace(target_exe)
            for old_file in updates_dir.glob('Neighbour-Platform-Setup-*.exe'):
                if old_file != target_exe:
                    old_file.unlink(missing_ok=True)

            staged_payload = {
                'version': ver,
                'tag': candidate['tag'],
                'installer_path': str(target_exe),
                'sha256': actual_sha,
                'staged_at_ms': int(time.time() * 1000),
            }
            staged_file = updates_dir / STAGED_FILENAME
            staged_tmp = updates_dir / f'{STAGED_FILENAME}.tmp'
            staged_tmp.write_text(json.dumps(staged_payload, ensure_ascii=False, indent=2), encoding='utf-8')
            staged_tmp.replace(staged_file)
            return {
                'status': 'staged',
                'version': ver,
                'installer_path': str(target_exe),
                'current_version': current_version,
            }
    except (httpx.HTTPError, OSError):
        if existing_staged:
            return {'status': 'already_staged', 'version': existing_staged['version'], 'current_version': current_version}
        return {'status': 'unavailable', 'current_version': current_version}


def main() -> int:
    parser = argparse.ArgumentParser(description='Check and stage GitHub Release update.')
    parser.add_argument('--app-dir', required=True)
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--repo', default=DEFAULT_REPO)
    args = parser.parse_args()
    result = asyncio.run(check_and_stage_update(Path(args.app_dir), Path(args.data_dir), repo=args.repo))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
