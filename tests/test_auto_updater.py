import asyncio
import hashlib
from pathlib import Path

import httpx

from deploy.cloud.auto_updater import (
    check_and_stage_update,
    parse_sha256_text,
    parse_version,
    read_installed_version,
    read_staged_update,
    select_latest_release,
)

ROOT = Path(__file__).resolve().parents[1]


def test_version_and_release_selection(tmp_path):
    assert parse_version('1.2.0') == (1, 2, 0)
    assert parse_version('windows-offline-v1.3.4') == (1, 3, 4)
    assert parse_version('bad-version') is None
    assert read_installed_version(tmp_path) == '0.0.0'
    (tmp_path / 'VERSION.txt').write_text('1.1.0\n', encoding='utf-8')
    assert read_installed_version(tmp_path) == '1.1.0'

    digest = 'a' * 64
    assert parse_sha256_text(f'{digest}  Neighbour-Platform-Setup.exe') == digest

    releases = [
        {
            'tag_name': 'windows-offline-v1.4.0',
            'draft': True,
            'prerelease': False,
            'assets': [
                {'name': 'Neighbour-Platform-Setup.exe', 'browser_download_url': 'https://example.test/draft.exe'},
                {'name': 'Neighbour-Platform-Setup.exe.sha256', 'browser_download_url': 'https://example.test/draft.sha256'},
            ],
        },
        {
            'tag_name': 'windows-offline-v1.1.0',
            'draft': False,
            'prerelease': False,
            'assets': [
                {'name': 'Neighbour-Platform-Setup.exe', 'browser_download_url': 'https://example.test/110.exe'},
                {'name': 'Neighbour-Platform-Setup.exe.sha256', 'browser_download_url': 'https://example.test/110.sha256'},
            ],
        },
        {
            'tag_name': 'windows-offline-v1.2.0',
            'draft': False,
            'prerelease': False,
            'assets': [
                {'name': 'Neighbour-Platform-Setup.exe', 'browser_download_url': 'https://example.test/120.exe'},
                {'name': 'Neighbour-Platform-Setup.exe.sha256', 'browser_download_url': 'https://example.test/120.sha256'},
            ],
        },
        {
            'tag_name': 'windows-offline-v1.3.0',
            'draft': False,
            'prerelease': False,
            'assets': [
                {'name': 'Neighbour-Platform-Setup.exe', 'browser_download_url': 'https://example.test/130.exe'},
            ],
        },
    ]
    selected = select_latest_release(releases, '1.1.0')
    assert selected is not None
    assert selected['version'] == '1.2.0'
    assert selected['installer_url'] == 'https://example.test/120.exe'


def test_check_and_stage_update_verifies_sha256_and_handles_failures(tmp_path):
    app_dir = tmp_path / 'app'
    data_dir = tmp_path / 'data'
    app_dir.mkdir()
    data_dir.mkdir()
    (app_dir / 'VERSION.txt').write_text('1.1.0', encoding='utf-8')

    fake_installer = b'MZ' + b'neighbour-installer-payload' * 64
    good_sha = hashlib.sha256(fake_installer).hexdigest()
    mode = {'sha': good_sha, 'down': False}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode['down']:
            raise httpx.ConnectError('offline', request=request)
        if 'api.github.com' in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        'tag_name': 'windows-offline-v1.2.0',
                        'draft': False,
                        'prerelease': False,
                        'assets': [
                            {'name': 'Neighbour-Platform-Setup.exe', 'browser_download_url': 'https://downloads.example.test/setup.exe'},
                            {'name': 'Neighbour-Platform-Setup.exe.sha256', 'browser_download_url': 'https://downloads.example.test/setup.exe.sha256'},
                        ],
                    }
                ],
            )
        if str(request.url).endswith('.sha256'):
            return httpx.Response(200, text=f'{mode["sha"]}  Neighbour-Platform-Setup.exe\n')
        if str(request.url).endswith('.exe'):
            return httpx.Response(200, content=fake_installer)
        return httpx.Response(404)

    # 1. Corrupt SHA-256 -> rejects and removes .part without staging
    mode['sha'] = '0' * 64
    bad_res = asyncio.run(check_and_stage_update(app_dir, data_dir, transport=httpx.MockTransport(handler)))
    assert bad_res['status'] == 'hash_mismatch'
    assert read_staged_update(data_dir) is None
    assert not list((data_dir / 'updates').glob('*.part'))

    # 2. Network error -> safely reports unavailable
    mode['down'] = True
    net_res = asyncio.run(check_and_stage_update(app_dir, data_dir, transport=httpx.MockTransport(handler)))
    assert net_res['status'] == 'unavailable'

    # 3. Valid SHA-256 -> stages update and subsequent check reports already_staged
    mode['down'] = False
    mode['sha'] = good_sha
    ok_res = asyncio.run(check_and_stage_update(app_dir, data_dir, transport=httpx.MockTransport(handler)))
    assert ok_res['status'] == 'staged'
    assert ok_res['version'] == '1.2.0'
    staged = read_staged_update(data_dir)
    assert staged is not None
    assert staged['sha256'] == good_sha
    assert Path(staged['installer_path']).read_bytes() == fake_installer

    second_res = asyncio.run(check_and_stage_update(app_dir, data_dir, transport=httpx.MockTransport(handler)))
    assert second_res['status'] == 'already_staged'

    # 4. Already on 1.2.0 -> reports up_to_date
    (app_dir / 'VERSION.txt').write_text('1.2.0', encoding='utf-8')
    (data_dir / 'updates' / 'staged-update.json').unlink()
    up_res = asyncio.run(check_and_stage_update(app_dir, data_dir, transport=httpx.MockTransport(handler)))
    assert up_res['status'] == 'up_to_date'


def test_launcher_and_installer_wire_auto_update():
    cs = (ROOT / 'tools/installer/NeighbourLauncher.cs').read_text(encoding='utf-8')
    assert '--check-update' in cs
    assert 'staged-update.json' in cs
    assert 'SHA256.Create()' in cs
    assert 'deploy.cloud.auto_updater' in cs

    iss = (ROOT / 'tools/installer/NeighbourPlatform.iss').read_text(encoding='utf-8-sig')
    assert 'Parameters: "--check-update"' in iss

    ps1 = (ROOT / 'tools/installer/build-windows-exe.ps1').read_text(encoding='utf-8')
    assert 'VERSION.txt' in ps1
    assert 'deploy.cloud.auto_updater' in ps1
    assert 'deploy.cloud.visitor_analytics' in ps1
