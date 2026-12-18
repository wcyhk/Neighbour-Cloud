import hashlib
import io
import json
import struct
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from deploy.cloud.avatar_vrm import REQUIRED_BONES
from deploy.cloud.hybrid_upstream import DESKTOP_USER_AGENT, HybridCloudUpstream
from deploy.cloud.offline_app import create_offline_platform
from edge_hub.resident_models import GEMMA_MODEL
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
    assert '--log-file' in cs
    assert 'RedirectStandardOutput = false' in cs
    assert 'CreateNoWindow = true' in cs

    wf = (ROOT / '.github/workflows/build-windows-installer.yml').read_text(encoding='utf-8')
    assert 'workflow_dispatch:' in wf
    assert 'push:' not in wf and 'pull_request:' not in wf
    assert 'runs-on: windows-latest' in wf

    ps1 = (ROOT / 'tools/installer/build-windows-exe.ps1').read_text(encoding='utf-8')
    assert '"airi_overlay"' in ps1
    assert 'create_offline_platform' in ps1


def _synthetic_vrm() -> tuple[str, bytes]:
    image = io.BytesIO()
    Image.new('RGB', (8, 8), 'teal').save(image, format='PNG')
    binary = image.getvalue()
    bones = sorted(REQUIRED_BONES)
    doc = {
        'asset': {'version': '2.0'},
        'buffers': [{'byteLength': len(binary)}],
        'bufferViews': [{'buffer': 0, 'byteOffset': 0, 'byteLength': len(binary)}],
        'images': [{'bufferView': 0, 'mimeType': 'image/png'}],
        'meshes': [{'primitives': []}],
        'nodes': [{'name': name} for name in bones],
        'extensions': {
            'VRM': {
                'meta': {'author': 'Sync Test', 'licenseName': 'CC0'},
                'humanoid': {'humanBones': [{'bone': name, 'node': index} for index, name in enumerate(bones)]},
            }
        },
    }
    encoded = json.dumps(doc).encode('utf-8')
    encoded += b' ' * (-len(encoded) % 4)
    binary += b'\x00' * (-len(binary) % 4)
    raw = (
        struct.pack('<4sII', b'glTF', 2, 28 + len(encoded) + len(binary))
        + struct.pack('<II', len(encoded), 0x4E4F534A)
        + encoded
        + struct.pack('<II', len(binary), 0x004E4942)
        + binary
    )
    return 'cloud-vrm-' + hashlib.sha256(raw).hexdigest(), raw


def test_full_cloud_sync_avatar_cases_and_staff_mirror(tmp_path):
    model_id, vrm_bytes = _synthetic_vrm()
    cloud_state = {
        'up': True,
        'replayed': [],
        'cloud_cases': [
            {
                'id': 'c' * 32,
                'submission_id': 'c' * 32,
                'kind': 'water',
                'location': '三樓大堂',
                'message': '雲端原有報修單',
                'contact': '',
                'status': 'new',
                'revision': 1,
                'created_at_ms': 1700000000000,
                'updated_at_ms': 1700000000000,
                'assignee': '',
                'note': '',
                'due_at_ms': 0,
                'case_number': 1,
                'team': '工程組',
                'unit': '',
            }
        ],
        'cloud_knowledge': [
            {
                'id': 'd' * 32,
                'title': '線上會所開放時間',
                'keywords': ['會所', '開放時間', '幾點'],
                'answer': '線上同步知識：會所每日 08:00–22:00 開放。',
                'enabled': True,
                'revision': 1,
                'updated_ms': 1700000001000,
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if not cloud_state['up']:
            raise httpx.ConnectError('offline simulated', request=request)
        if request.url.path == '/api/v1/resident/access':
            body = json.loads(request.content.decode('utf-8') or '{}')
            if 'password' in body:
                if body['password'] == 'cloud-master-pw':
                    return httpx.Response(
                        200,
                        json={'token': 'cloud-staff-tok', 'expires_at_ms': int(time.time() * 1000) + 600_000, 'role': 'staff'},
                    )
                return httpx.Response(401, json={'detail': 'wrong'})
            return httpx.Response(
                200,
                json={'token': 'cloud-res-tok', 'expires_at_ms': int(time.time() * 1000) + 600_000, 'role': 'resident'},
            )
        if request.url.path == '/api/v1/resident/presentation':
            return httpx.Response(
                200,
                json={
                    'name': '鄰伴雲端版',
                    'greeting': '雲端即時問候語',
                    'background': 'sky',
                    'airi': {
                        'stage_model': model_id,
                        'scene_background': 'none',
                        'runtime': {'hearing': {'microphone_enabled': False}},
                    },
                    'model_credit': {'name': 'Cloud Miku', 'author': 'Coatie', 'source': 'https://example.test'},
                },
            )
        if request.url.path == f'/api/v1/resident/airi-models/{model_id}':
            return httpx.Response(200, content=vrm_bytes, headers={'Content-Type': 'model/gltf-binary'})
        if request.url.path == '/api/v1/resident/chat':
            body = json.loads(request.content.decode('utf-8'))
            sub_id = body.get('submission_id', '')
            if sub_id:
                cloud_state['replayed'].append(sub_id)
                if not any(item['submission_id'] == sub_id for item in cloud_state['cloud_cases']):
                    cloud_state['cloud_cases'].append({
                        'id': sub_id,
                        'submission_id': sub_id,
                        'kind': 'water',
                        'location': '一樓一室',
                        'message': body['messages'][-1]['content'],
                        'contact': '',
                        'status': 'new',
                        'revision': 1,
                        'created_at_ms': 1700000002000,
                        'updated_at_ms': 1700000002000,
                        'assignee': '',
                        'note': '',
                        'due_at_ms': 0,
                        'case_number': len(cloud_state['cloud_cases']) + 1,
                        'team': '工程組',
                        'unit': '一樓一室',
                    })
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': '已同步雲端回覆'}}]})
        if request.url.path == '/api/v1/service-desk/requests':
            auth = request.headers.get('authorization', '')
            assert auth == 'Bearer cloud-staff-tok'
            return httpx.Response(200, json={'items': cloud_state['cloud_cases'], 'total': len(cloud_state['cloud_cases'])})
        if request.url.path == '/api/v1/service-desk/knowledge':
            assert request.headers.get('authorization', '') == 'Bearer cloud-staff-tok'
            return httpx.Response(200, json={'items': cloud_state['cloud_knowledge']})
        if request.url.path.startswith('/api/v1/service-desk/requests/') and request.method == 'PATCH':
            assert request.headers.get('authorization', '') == 'Bearer cloud-staff-tok'
            return httpx.Response(200, json={'updated': True})
        return httpx.Response(404)

    storage = tmp_path / 'platform-data'
    app = create_offline_platform(
        ROOT,
        storage_root=storage,
        staff_password='test-staff-pass',
        cloud_origin='https://cloud.example.test',
        hybrid_transport=httpx.MockTransport(handler),
    )

    with TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client:
        res_tok = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={}).json()['token']
        res_h = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + res_tok}

        # 1. Presentation immediately reflects cloud stage_model (never flashes fallback Hiyori)
        pres = client.get('/api/v1/resident/presentation', headers=res_h)
        assert pres.status_code == 200
        assert pres.json()['airi']['stage_model'] == model_id
        assert pres.json()['greeting'] == '雲端即時問候語'

        # 2. Model binary downloads from cloud on first request and caches locally
        dl = client.get(f'/api/v1/resident/airi-models/{model_id}', headers=res_h)
        assert dl.status_code == 200
        assert dl.content == vrm_bytes

        # 3. Cloud staff login forwards requests & mirrors cloud cases + knowledge locally
        staff_login = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={'password': 'cloud-master-pw'})
        assert staff_login.status_code == 200
        assert staff_login.json()['cloud_synced'] is True
        staff_h = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + staff_login.json()['token']}

        req_list = client.get('/api/v1/service-desk/requests', headers=staff_h)
        assert req_list.status_code == 200
        assert any('雲端原有報修單' in item['message'] for item in req_list.json()['items'])

        k_list = client.get('/api/v1/service-desk/knowledge', headers=staff_h)
        assert k_list.status_code == 200
        assert any('線上會所開放時間' in item['title'] for item in k_list.json()['items'])

        # 4. Drop network -> resident uses mirrored cloud knowledge & offline repair queues for sync
        cloud_state['up'] = False
        kb_offline = client.post(
            '/api/v1/resident/chat',
            headers=res_h,
            json={'messages': [{'role': 'user', 'content': '會所幾點開放時間？'}]},
        )
        assert kb_offline.status_code == 200
        assert '22:00' in kb_offline.text

        offline_sub = 'e' * 32
        offline_repair = client.post(
            '/api/v1/resident/chat',
            headers=res_h,
            json={
                'submission_id': offline_sub,
                'session_id': 'f' * 32,
                'messages': [{'role': 'user', 'content': '我屋企廚房水喉漏水，一樓一室'}],
            },
        )
        assert offline_repair.status_code == 200
        assert '管理工作台' in offline_repair.text
        assert client.get('/health').json()['pending_sync_count'] == 1

        # Offline staff read merges mirrored cloud cases + newly queued offline case; offline cloud mutation returns 503
        merged_req = client.get('/api/v1/service-desk/requests', headers=staff_h)
        assert merged_req.status_code == 200
        assert merged_req.headers.get('x-neighbour-sync-mode') == 'offline-mirror'
        msgs = [item['message'] for item in merged_req.json()['items']]
        assert any('雲端原有報修單' in m for m in msgs)
        assert any('水喉' in m for m in msgs)

        blocked_write = client.patch(
            '/api/v1/service-desk/requests/' + ('c' * 32),
            headers=staff_h,
            json={'status': 'acknowledged', 'expected_revision': 1},
        )
        assert blocked_write.status_code == 503

        # Local EP robot relay still works while cloud staff token is offline
        assert client.get('/api/v1/robot/ep/fleet', headers=staff_h).status_code == 200

        # 5. Network returns -> manual/background sync flushes offline case up to cloud cleanly
        cloud_state['up'] = True
        sync_res = client.post('/api/v1/service-desk/sync-now', headers=staff_h)
        assert sync_res.status_code == 200
        assert sync_res.json()['flushed'] == 1
        assert sync_res.json()['pending_sync_count'] == 0
        assert offline_sub in cloud_state['replayed']

    # 6. Restart completely offline -> synced Miku/cloud VRM & model_credit still persist from local cache!
    app_offline_restart = create_offline_platform(
        ROOT,
        storage_root=storage,
        staff_password='test-staff-pass',
        cloud_origin='',
    )
    with TestClient(app_offline_restart, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client2:
        tok2 = client2.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={}).json()['token']
        h2 = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + tok2}
        pres2 = client2.get('/api/v1/resident/presentation', headers=h2).json()
        assert pres2['airi']['stage_model'] == model_id
        assert pres2['model_credit']['name'] == 'Cloud Miku'
        assert client2.get(f'/api/v1/resident/airi-models/{model_id}', headers=h2).content == vrm_bytes


def test_hybrid_staff_forward_respects_cooldown_and_trips_on_500():
    import asyncio

    now = [200.0]
    mode = {'status': 500, 'calls': 0}

    def handler(request: httpx.Request) -> httpx.Response:
        mode['calls'] += 1
        if mode['status'] == 500:
            return httpx.Response(500, json={'detail': 'server error'})
        return httpx.Response(200, json={'ok': True})

    async def exercise():
        upstream = HybridCloudUpstream(
            'https://cloud.example.test',
            cooldown_seconds=20.0,
            transport=httpx.MockTransport(handler),
            clock=lambda: now[0],
        )
        try:
            first = await upstream.staff_forward('staff-tok', 'GET', '/api/v1/service-desk/requests')
            assert first is None
            assert mode['calls'] == 1
            assert upstream.in_cooldown() is True

            # During cooldown, staff_forward must skip network completely and return None.
            mode['status'] = 200
            now[0] += 5.0
            skipped = await upstream.staff_forward('staff-tok', 'GET', '/api/v1/service-desk/requests')
            assert skipped is None
            assert mode['calls'] == 1

            # Past cooldown, forwarding resumes normally.
            now[0] += 20.0
            resumed = await upstream.staff_forward('staff-tok', 'GET', '/api/v1/service-desk/requests')
            assert resumed is not None and resumed.status_code == 200
            assert mode['calls'] == 2
            assert upstream.in_cooldown() is False
        finally:
            await upstream.aclose()

    asyncio.run(exercise())


def test_offline_app_presentation_cache_ttl_and_no_idle_cloud_poll(tmp_path):
    from deploy.cloud import offline_app

    assert offline_app.PRESENTATION_CACHE_TTL_SECONDS >= 300.0
    assert offline_app.BACKGROUND_LOOP_INTERVAL_SECONDS >= 60.0

    pres_calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/v1/resident/access':
            return httpx.Response(200, json={'token': 'cloud-res-tok', 'expires_at_ms': int(time.time() * 1000) + 600_000})
        if request.url.path == '/api/v1/resident/presentation':
            pres_calls[0] += 1
            return httpx.Response(200, json={'airi': {'stage_model': 'preset-live2d-2'}, 'name': '鄰伴測試'})
        return httpx.Response(404)

    app = create_offline_platform(
        ROOT,
        storage_root=tmp_path,
        staff_password='test-staff-pass',
        cloud_origin='https://cloud.example.test',
        hybrid_transport=httpx.MockTransport(handler),
    )
    with TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client:
        tok = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={}).json()['token']
        headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + tok}
        for _ in range(4):
            resp = client.get('/api/v1/resident/presentation', headers=headers)
            assert resp.status_code == 200
            assert resp.json()['name'] == '鄰伴測試'
        time.sleep(0.2)
        assert pres_calls[0] == 1


def test_offline_app_log_file_redirection(tmp_path):
    import sys

    from deploy.cloud.offline_app import _redirect_stdio_to_log

    log_path = tmp_path / 'logs' / 'server.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text('X' * 128, encoding='utf-8')

    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        _redirect_stdio_to_log(log_path, max_bytes=64)
        print('log-line-1')
        sys.stderr.write('err-line-2\n')
        stream = sys.stdout
    finally:
        sys.stdout, sys.stderr = orig_out, orig_err
        if stream is not orig_out:
            stream.close()

    content = log_path.read_text(encoding='utf-8')
    assert 'X' * 128 not in content
    assert 'log-line-1' in content
    assert 'err-line-2' in content


def test_hybrid_chat_completions_route_user_agent_and_cloud_auth_denied(tmp_path):
    observed = {'completion_calls': 0, 'user_agents': [], 'chat_422': 0}

    def handler(request: httpx.Request) -> httpx.Response:
        observed['user_agents'].append(request.headers.get('user-agent', ''))
        if request.url.path == '/api/v1/resident/access':
            body = json.loads(request.content.decode('utf-8') or '{}')
            if 'password' in body:
                return httpx.Response(401, json={'detail': 'wrong cloud password'})
            return httpx.Response(200, json={'token': 'cloud-res-tok', 'expires_at_ms': int(time.time() * 1000) + 600_000})
        if request.url.path == '/api/v1/resident/chat':
            body = json.loads(request.content.decode('utf-8') or '{}')
            if 'temperature' in body or any(m.get('role') == 'system' for m in body.get('messages', [])):
                observed['chat_422'] += 1
                return httpx.Response(422, json={'detail': 'extra forbidden'})
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': 'resident-chat'}}]})
        if request.url.path == '/api/v1/resident/model/v1/chat/completions':
            observed['completion_calls'] += 1
            body = json.loads(request.content.decode('utf-8') or '{}')
            assert body.get('model') == GEMMA_MODEL
            assert any(m.get('role') == 'system' for m in body.get('messages', []))
            if body.get('stream'):
                sse = 'data: {"choices":[{"delta":{"content":"雲端串流對話正常"}}]}\n\ndata: [DONE]\n\n'
                return httpx.Response(200, content=sse.encode('utf-8'), headers={'Content-Type': 'text/event-stream'})
            return httpx.Response(200, json={'choices': [{'message': {'role': 'assistant', 'content': '雲端對話正常'}}]})
        return httpx.Response(404)

    app = create_offline_platform(
        ROOT,
        storage_root=tmp_path,
        staff_password='local-only-password',
        cloud_origin='https://cloud.example.test',
        hybrid_transport=httpx.MockTransport(handler),
    )
    with TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000)) as client:
        res_tok = client.post('/api/v1/resident/access', headers={'Origin': ORIGIN}, json={}).json()['token']
        headers = {'Origin': ORIGIN, 'Authorization': 'Bearer ' + res_tok}

        r_json = client.post(
            '/api/v1/resident/model/v1/chat/completions',
            headers=headers,
            json={
                'model': GEMMA_MODEL,
                'temperature': 0.5,
                'stream': False,
                'messages': [
                    {'role': 'system', 'content': '你是鄰伴'},
                    {'role': 'user', 'content': '你好嗎？'},
                ],
            },
        )
        assert r_json.status_code == 200
        assert '雲端對話正常' in r_json.text

        r_stream = client.post(
            '/api/v1/resident/model/v1/chat/completions',
            headers=headers,
            json={
                'model': GEMMA_MODEL,
                'temperature': 0.6,
                'stream': True,
                'messages': [
                    {'role': 'system', 'content': '你是鄰伴'},
                    {'role': 'user', 'content': '再傾兩句'},
                ],
            },
        )
        assert r_stream.status_code == 200
        assert '雲端串流對話正常' in r_stream.text

        assert observed['completion_calls'] == 2
        assert observed['chat_422'] == 0
        assert observed['user_agents'] and all(ua == DESKTOP_USER_AGENT for ua in observed['user_agents'])

        # Staff login using local password when cloud rejects it -> explicitly reports cloud_auth_denied.
        staff_login = client.post(
            '/api/v1/resident/access',
            headers={'Origin': ORIGIN},
            json={'password': 'local-only-password'},
        )
        assert staff_login.status_code == 200
        login_data = staff_login.json()
        assert login_data['role'] == 'staff'
        assert login_data['cloud_synced'] is False
        assert login_data['cloud_auth_denied'] is True
