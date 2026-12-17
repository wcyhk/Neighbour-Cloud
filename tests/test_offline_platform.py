from pathlib import Path

from fastapi.testclient import TestClient

from deploy.cloud.offline_app import create_offline_platform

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
