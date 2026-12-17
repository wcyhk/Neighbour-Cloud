import io
import json
import struct
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from deploy.cloud.hybrid_upstream import HybridCloudUpstream
from deploy.cloud.offline_app import create_offline_platform
from tools.generate_avatar_icon import extract_vrm_thumbnail, render_head_icon_ico

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'http://127.0.0.1:8080'


def test_offline_platform_resident_staff_and_robot_relay(tmp_path):
    app = create_offline_platform(ROOT, storage_root=tmp_path, staff_password='test-staff-pass')
    with TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client:
        health = client.get('/health')
        assert health.status_code == 200
        assert health.json()['public_ready'] is True
        assert health.json()['offline'] is True

        config = client.get('/login-config')
        assert config.status_code == 200
        assert config.json()['public_resident'] is True
        assert config.json()['offline_local'] is True

        for page_path in ('/', '/cloud/resident', '/cloud/admin', '/cloud/robots'):
            page = client.get(page_path)
            assert page.status_code == 200
            assert '<meta name="neighbour-offline-local" content="1">' in page.text

        assert client.get('/health', headers={'Host': 'evil.invalid'}).status_code == 403
        assert client.get('/api/v1/service-desk/requests').status_code == 401

        res_login = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={})
        assert res_login.status_code == 200
        res_token = res_login.json()['token']
        res_headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + res_token}

        faq_reply = client.post(
            '/api/v1/resident/chat',
            headers=res_headers,
            json={'messages': [{'role': 'user', 'content': '垃圾應該點樣分類？'}]},
        )
        assert faq_reply.status_code == 200
        assert '回收' in faq_reply.text

        water_reply = client.post(
            '/api/v1/resident/chat',
            headers=res_headers,
            json={
                'submission_id': 'a' * 32,
                'session_id': 'b' * 32,
                'messages': [{'role': 'user', 'content': '我屋企廚房水喉漏水，一樓一室'}],
            },
        )
        assert water_reply.status_code == 200
        assert '管理工作台' in water_reply.text

        pcm = client.post(
            '/_audio/v1/audio/resident-stream',
            headers=res_headers,
            json={'model': 'azure-hiumaan-f0', 'voice': 'zh-HK-HiuMaanNeural', 'input': '你好', 'speed': 1},
        )
        assert pcm.status_code == 200
        assert '"error":"voice_unavailable"' in pcm.text or '"done":true' in pcm.text

        assert client.get('/api/v1/service-desk/requests', headers=res_headers).status_code == 403
        assert client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={'password': 'wrong'}).status_code == 401

        staff_login = client.post(
            '/api/v1/resident/access',
            headers={'Origin': ORIGIN},
            json={'password': 'test-staff-pass'},
        )
        assert staff_login.status_code == 200
        staff_headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + staff_login.json()['token']}

        cases = client.get('/api/v1/service-desk/requests', headers=staff_headers)
        assert cases.status_code == 200
        assert any('水喉' in item['message'] for item in cases.json()['items'])

        fleet = client.get('/api/v1/robot/ep/fleet', headers=staff_headers)
        assert fleet.status_code == 200
        assert fleet.json()['devices'] == []


def test_start_platform_offline_cmd_uses_crlf_and_safe_quoting():
    raw = (ROOT / 'START-PLATFORM-OFFLINE.cmd').read_bytes()
    assert b'\r\n' in raw
    assert raw.count(b'\n') == raw.count(b'\r\n')
    assert b'\\"' not in raw
    text = raw.decode('ascii')
    assert 'deploy.cloud.offline_app --open-browser' in text


def test_hybrid_cloud_upstream_fallback_and_recovery(tmp_path):
    state = {'cloud_up': True, 'chat_calls': 0, 'voice_calls': 0, 'transcribe_calls': 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state['cloud_up']:
            raise httpx.ConnectError('network down', request=request)
        if request.url.path == '/api/v1/resident/access':
            return httpx.Response(
                200,
                json={'token': 'cloud-res-tok', 'expires_at_ms': int(time.time() * 1000) + 600_000},
            )
        if request.url.path == '/api/v1/resident/presentation':
            return httpx.Response(200, json={'airi': {'stage_model': 'preset-live2d-2'}})
        if request.url.path == '/api/v1/resident/chat':
            state['chat_calls'] += 1
            body = json.loads(request.content.decode('utf-8'))
            if body.get('stream'):
                sse = 'data: {"choices":[{"delta":{"content":"雲端串流回覆"}}]}\n\ndata: [DONE]\n\n'
                return httpx.Response(200, content=sse.encode('utf-8'), headers={'Content-Type': 'text/event-stream'})
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': '雲端AI回覆'}}]})
        if request.url.path == '/_audio/v1/audio/resident-stream':
            state['voice_calls'] += 1
            return httpx.Response(
                200,
                content=b'data: {"pcm":"AAAA"}\n\ndata: {"done":true}\n\n',
                headers={'Content-Type': 'text/event-stream'},
            )
        if request.url.path == '/api/v1/resident/transcription':
            state['transcribe_calls'] += 1
            return httpx.Response(200, json={'text': '雲端語音文字'})
        return httpx.Response(404)

    app = create_offline_platform(
        ROOT,
        storage_root=tmp_path,
        staff_password='test-staff-pass',
        cloud_origin='https://cloud.example.test',
        hybrid_transport=httpx.MockTransport(handler),
    )

    with TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client:
        h = client.get('/health').json()
        assert h['hybrid_cloud'] is True
        assert h['cloud_cooling_down'] is False

        res_tok = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={}).json()['token']
        headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + res_tok}

        # Cloud reachable -> uses cloud AI, stream, voice, and transcription
        r_json = client.post(
            '/api/v1/resident/chat',
            headers=headers,
            json={'messages': [{'role': 'user', 'content': '今日心情唔錯，同我傾下偈啦'}]},
        )
        assert r_json.status_code == 200
        assert '雲端AI回覆' in r_json.text

        r_stream = client.post(
            '/api/v1/resident/chat',
            headers=headers,
            json={'stream': True, 'messages': [{'role': 'user', 'content': '講多句'}]},
        )
        assert r_stream.status_code == 200
        assert '雲端串流回覆' in r_stream.text

        r_voice = client.post(
            '/_audio/v1/audio/resident-stream',
            headers=headers,
            json={'model': 'azure-hiumaan-f0', 'voice': 'zh-HK-HiuMaanNeural', 'input': '你好', 'speed': 1},
        )
        assert r_voice.status_code == 200
        assert '"pcm":"AAAA"' in r_voice.text

        r_stt = client.post('/api/v1/resident/transcription', headers=headers, content=b'RIFF0000')
        assert r_stt.status_code == 200
        assert r_stt.json()['text'] == '雲端語音文字'
        assert state['chat_calls'] == 2 and state['voice_calls'] == 1 and state['transcribe_calls'] == 1

        # Cloud drops -> open-ended chat triggers cooldown and falls back seamlessly
        state['cloud_up'] = False
        r_offline = client.post(
            '/api/v1/resident/chat',
            headers=headers,
            json={'messages': [{'role': 'user', 'content': '今日心情唔錯，同我傾下偈啦'}]},
        )
        assert r_offline.status_code == 200
        assert '離線模式' in r_offline.text
        assert client.get('/health').json()['cloud_cooling_down'] is True

        r_faq_offline = client.post(
            '/api/v1/resident/chat',
            headers=headers,
            json={'messages': [{'role': 'user', 'content': '垃圾應該點樣分類？'}]},
        )
        assert r_faq_offline.status_code == 200
        assert '回收' in r_faq_offline.text

        r_voice_down = client.post(
            '/_audio/v1/audio/resident-stream',
            headers=headers,
            json={'model': 'azure-hiumaan-f0', 'voice': 'zh-HK-HiuMaanNeural', 'input': '你好', 'speed': 1},
        )
        assert r_voice_down.status_code == 200
        assert '"error":"voice_unavailable"' in r_voice_down.text

        r_stt_down = client.post('/api/v1/resident/transcription', headers=headers, content=b'RIFF0000')
        assert r_stt_down.status_code == 503


def test_hybrid_upstream_cooldown_recovers_with_clock():
    import asyncio

    now = [100.0]
    fail = [True]

    def handler(request: httpx.Request) -> httpx.Response:
        if fail[0]:
            return httpx.Response(503)
        if request.url.path == '/api/v1/resident/access':
            return httpx.Response(200, json={'token': 'tok-2', 'expires_at_ms': int(time.time() * 1000) + 600_000})
        if request.url.path == '/api/v1/resident/chat':
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'recovered'}}]})
        return httpx.Response(404)

    async def exercise():
        upstream = HybridCloudUpstream(
            'https://cloud.example.test',
            cooldown_seconds=20.0,
            transport=httpx.MockTransport(handler),
            clock=lambda: now[0],
        )
        try:
            assert await upstream.chat({'messages': [{'role': 'user', 'content': 'hi'}]}) is None
            assert upstream.in_cooldown() is True
            fail[0] = False
            # Still cooling down at +5s
            now[0] += 5.0
            assert await upstream.chat({'messages': [{'role': 'user', 'content': 'hi'}]}) is None
            # Past cooldown at +25s -> recovers automatically
            now[0] += 20.0
            res = await upstream.chat({'messages': [{'role': 'user', 'content': 'hi'}]})
            assert res is not None and res.status_code == 200
            assert upstream.in_cooldown() is False
        finally:
            await upstream.aclose()

    asyncio.run(exercise())


def test_generate_avatar_icon_from_vrm_and_fallback(tmp_path):
    # Construct minimal valid VRM 0.x GLB embedding a 64x64 RGBA PNG thumbnail
    thumb_img = Image.new('RGBA', (64, 64), (120, 210, 200, 255))
    thumb_buf = io.BytesIO()
    thumb_img.save(thumb_buf, format='PNG')
    thumb_png = thumb_buf.getvalue()

    gltf = {
        'asset': {'version': '2.0'},
        'extensions': {'VRM': {'meta': {'title': 'SyntheticAvatar', 'author': 'TestAuthor', 'texture': 0}}},
        'textures': [{'source': 0}],
        'images': [{'bufferView': 0, 'mimeType': 'image/png'}],
        'bufferViews': [{'buffer': 0, 'byteOffset': 0, 'byteLength': len(thumb_png)}],
    }
    json_bytes = json.dumps(gltf).encode('utf-8')
    json_bytes += b' ' * ((4 - len(json_bytes) % 4) % 4)
    bin_bytes = thumb_png + b'\x00' * ((4 - len(thumb_png) % 4) % 4)
    total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_bytes)
    glb = (
        struct.pack('<III', 0x46546C67, 2, total_len)
        + struct.pack('<II', len(json_bytes), 0x4E4F534A)
        + json_bytes
        + struct.pack('<II', len(bin_bytes), 0x004E4942)
        + bin_bytes
    )

    extracted = extract_vrm_thumbnail(glb)
    assert extracted is not None
    raw, meta = extracted
    assert meta == {'title': 'SyntheticAvatar', 'author': 'TestAuthor'}

    vrm_ico = tmp_path / 'vrm.ico'
    render_head_icon_ico(raw, vrm_ico)
    ico_bytes = vrm_ico.read_bytes()
    assert ico_bytes[:4] == b'\x00\x00\x01\x00'
    count = struct.unpack_from('<H', ico_bytes, 4)[0]
    assert count >= 5

    fallback_ico = tmp_path / 'fallback.ico'
    fallback_src = (ROOT / 'cloud_frontend/assets/preview-BifEn9T1.png').read_bytes()
    render_head_icon_ico(fallback_src, fallback_ico, crop_head_ratio=0.58)
    assert fallback_ico.read_bytes()[:4] == b'\x00\x00\x01\x00'


def test_windows_installer_files_and_manual_workflow():
    iss = (ROOT / 'tools/installer/NeighbourPlatform.iss').read_text(encoding='utf-8-sig')
    assert 'PrivilegesRequired=lowest' in iss
    assert '{autodesktop}' in iss
    assert 'neighbour-avatar.ico' in iss
    assert 'NeighbourLauncher.exe' in iss

    cs = (ROOT / 'tools/installer/NeighbourLauncher.cs').read_text(encoding='utf-8')
    assert 'deploy.cloud.offline_app' in cs
    assert '--storage-root' in cs
    assert 'CreateNoWindow = true' in cs

    wf = (ROOT / '.github/workflows/build-windows-installer.yml').read_text(encoding='utf-8')
    assert 'workflow_dispatch:' in wf
    assert 'push:' not in wf and 'pull_request:' not in wf
    assert 'runs-on: windows-latest' in wf

    ps1 = (ROOT / 'tools/installer/build-windows-exe.ps1').read_text(encoding='utf-8')
    assert '"airi_overlay"' in ps1
    assert 'create_offline_platform' in ps1
