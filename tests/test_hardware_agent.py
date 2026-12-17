import json

import httpx
import pytest
from fastapi.testclient import TestClient

from edge_hub.ep_console import EpBroker
from edge_hub.hardware_agent import create_agent, create_offline_agent
from edge_hub.local_operator import LOCAL_OPERATOR_TOKEN
from edge_hub.remote_gateway import HOP_HEADER, create_gateway


def test_start_and_read_fleet_never_create_sdk_or_resident_store(tmp_path, monkeypatch):
    runtime = tmp_path / '.runtime'
    runtime.mkdir()
    marker = runtime / 'cloud-primary.json'
    marker.write_text(json.dumps({'format': 'neighbour-cloud-primary-v1', 'phase': 'cloud',
        'origin': 'https://neighbour-yuenhk-live.onrender.com', 'release_id': 'a' * 32}))
    original = marker.read_bytes()
    def forbidden(*args, **kwargs):
        pytest.fail('SDK must not start for idle agent/read-only UI')
    monkeypatch.setattr(EpBroker, '_start', forbidden)
    app = create_agent(tmp_path)
    with TestClient(app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
        assert client.get('/health').json()['resident_writer'] is False
        page = client.get('/robots')
        assert page.status_code == 200 and LOCAL_OPERATOR_TOKEN in page.text
        assert 'ep-background.js' not in page.text
        assert client.get('/api/v1/robot/ep/fleet').status_code == 403
        reply = client.get('/api/v1/robot/ep/fleet', headers={'X-Operator-Key': LOCAL_OPERATOR_TOKEN})
        assert reply.status_code == 200 and reply.json()['devices'] == []
        assert client.get('/robots', headers={'Host': 'evil.invalid'}).status_code == 403
        assert client.get('/api/v1/service-desk/requests').status_code == 404
        assert app.state.broker.monitor_thread is None
    assert marker.read_bytes() == original
    assert list(runtime.iterdir()) == [marker]


def test_remote_hardware_mode_is_authenticated_and_cannot_reach_old_data_services():
    calls = []
    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"synthetic":true}'
    def respond(request):
        calls.append(request)
        assert request.url.port == 8000
        assert request.headers['origin'] == 'http://127.0.0.1:8000'
        assert request.headers['sec-fetch-site'] == 'same-origin'
        assert HOP_HEADER not in request.headers
        return httpx.Response(200, headers={'Content-Type': 'application/json'}, stream=Bytes())
    proof = 's' * 40
    domain = 'synthetic.ngrok-free.app'
    app = create_gateway(proof, [domain], transport=httpx.MockTransport(respond), hardware_only=True)
    headers = {HOP_HEADER: proof, 'Origin': 'https://' + domain, 'Sec-Fetch-Site': 'cross-site'}
    with TestClient(app, base_url='https://' + domain) as client:
        assert client.get('/robots').status_code == 403
        assert client.post('/api/v1/robot/ep/fake/stop', headers=headers, json={}).status_code == 200
        assert client.get('/assets/ep-fleet.js', headers=headers).status_code == 200
        for path in ('/admin', '/api/v1/service-desk/requests', '/_audio/health', '/assets/private.js'):
            assert client.get(path, headers=headers).status_code == 404
    assert len(calls) == 2


def test_platform_gateway_requires_valid_staff_and_keeps_local_capability_private():
    import base64
    import time

    from edge_hub.remote_access_runner import traffic_policy
    calls = []
    cap = 'c' * 43
    token = 'header.' + base64.urlsafe_b64encode(json.dumps({'exp': time.time()+120}).encode()).decode().rstrip('=') + '.signature'
    class Bytes(httpx.AsyncByteStream):
        def __init__(self, value):
            self.value = value
        async def __aiter__(self):
            yield self.value
    def respond(request):
        calls.append(request)
        if request.url.host == 'neighbour-synthetic.onrender.com':
            assert request.url.path == '/api/v1/resident/session'
            return httpx.Response(200, json={'authenticated':True, 'role':'staff' if request.headers['authorization'] == 'Bearer ' + token else 'resident', 'storage_acceptance':False})
        if request.url.path == '/robots':
            return httpx.Response(200, text='<input id="epKey" type="hidden" value="' + cap + '">')
        assert request.headers['x-operator-key'] == cap
        assert 'authorization' not in request.headers
        return httpx.Response(200, headers={'Content-Type':'application/json'}, stream=Bytes(b'{"devices":[]}'))
    proof, domain = 's'*40, 'synthetic.ngrok-free.app'
    origin = 'https://neighbour-synthetic.onrender.com'
    app = create_gateway(proof, [domain], transport=httpx.MockTransport(respond), hardware_only=True,
                         cloud_origin=origin, cloud_authorization=True)
    with TestClient(app, base_url='https://' + domain) as client:
        headers = {HOP_HEADER:proof,'Origin':origin}
        assert client.get('/api/v1/robot/ep/fleet', headers=headers).status_code == 401
        assert client.get('/api/v1/robot/ep/fleet', headers={**headers,'Authorization':'Bearer synthetic-resident'}).status_code == 401
        auth = {**headers,'Authorization':'Bearer '+token}
        for _ in range(2):
            response = client.get('/api/v1/robot/ep/fleet',headers=auth)
            assert response.status_code == 200 and cap not in response.text
        assert client.get('/robots',headers=auth).status_code == 404
        assert client.get('/__remote/health',headers=headers).json()['authentication'] == 'platform_staff'
        assert client.post('/api/v1/robot/ep/stop',headers={**auth,'Origin':'https://evil.invalid'},json={}).status_code == 403
    assert sum(request.url.host=='neighbour-synthetic.onrender.com' for request in calls)==2
    rules = traffic_policy('owner@example.org','a'*40,hardware_only=True)
    assert not any(action['type']=='oauth' for rule in rules['on_http_request'] for action in rule['actions'])
    for bad in ('https://evil.invalid','https://*.onrender.com',origin+'/path'):
        with pytest.raises(ValueError):
            create_gateway(proof,[domain],hardware_only=True,cloud_origin=bad,cloud_authorization=True)


def test_hardware_agent_direct_ap_connects_explicitly_without_persisting_known_ep(tmp_path):
    from edge_hub.ep_fleet import EpFleetBroker
    runtime = tmp_path / '.runtime'
    runtime.mkdir()
    (runtime / 'cloud-primary.json').write_text(json.dumps({
        'format': 'neighbour-cloud-primary-v1', 'phase': 'cloud',
        'origin': 'https://neighbour-yuenhk-live.onrender.com', 'release_id': 'a' * 32}))
    calls = []

    class FakeBroker(EpBroker):
        def __init__(self, root, device_id=None, sdk_port=None):
            super().__init__(root, device_id, sdk_port)
            self.state = {'connection': 'not_connected', 'control': None}

        def request(self, operation, payload=None):
            calls.append((operation, payload))
            if operation == 'connect':
                self.state = {'connection': 'connected', 'ip': payload['ip'],
                              'conn_type': payload.get('conn_type', 'sta'),
                              'sn': 'SYNTHETIC-DIRECT-AP', 'control': None}
            return dict(self.state)

    fleet = EpFleetBroker(tmp_path, FakeBroker)
    primary = FakeBroker(tmp_path)
    fleet.request = primary.request
    agent = create_agent(tmp_path, broker=fleet)
    with TestClient(agent, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
        page = client.get('/robots')
        assert page.status_code == 200 and 'id="connectDirectAp"' in page.text
        assert '<details id="directApBox" class="pair-options">' in page.text
        assert client.post('/api/v1/robot/ep/direct-ap').status_code == 403
        reply = client.post('/api/v1/robot/ep/direct-ap', headers={'X-Operator-Key': LOCAL_OPERATOR_TOKEN})
        assert reply.status_code == 200 and reply.json()['connection'] == 'connected'
        assert calls[-1] == ('connect', {'ip': '192.168.2.1', 'confirmed': True, 'conn_type': 'ap'})
        assert not fleet.registry_path.exists()
        assert client.get('/api/v1/robot/ep/fleet', headers={'X-Operator-Key': LOCAL_OPERATOR_TOKEN}).json()['devices'][0]['conn_type'] == 'ap'
        (runtime / 'ep-safety-hold.json').write_text('{}')
        assert client.post('/api/v1/robot/ep/direct-ap', headers={'X-Operator-Key': LOCAL_OPERATOR_TOKEN}).status_code == 423


def test_offline_agent_starts_without_cloud_primary_and_keeps_safety_guards(tmp_path):
    from edge_hub.robot_control import ControlError

    with pytest.raises(RuntimeError, match='hardware_agent_requires_cloud_primary'):
        create_agent(tmp_path)

    app = create_offline_agent(tmp_path)
    with TestClient(app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client:
        health = client.get('/health')
        assert health.status_code == 200
        assert health.json() == {
            'status': 'ok',
            'mode': 'offline-hardware-only',
            'resident_writer': False,
            'automatic_connection': False,
        }
        page = client.get('/robots')
        assert page.status_code == 200
        assert 'id="connectDirectAp"' in page.text
        assert 'data-hardware-only="true"' in page.text
        assert 'ep-background.js' not in page.text
        assert LOCAL_OPERATOR_TOKEN in page.text

        assert client.get('/api/v1/robot/ep/fleet').status_code == 403
        assert client.post('/api/v1/robot/ep/direct-ap').status_code == 403
        assert client.get('/robots', headers={'Host': 'evil.invalid'}).status_code == 403
        assert client.get('/api/v1/service-desk/requests').status_code == 404
        assert app.state.broker.monitor_thread is None

        with pytest.raises(ControlError) as exc_info:
            app.state.broker._start()
        assert exc_info.value.status == 503
        assert exc_info.value.reason == '本機 EP 工具尚未準備完成。'
    assert not (tmp_path / '.runtime').exists()


def test_prepare_ep_offline_zip_fallback_without_git(tmp_path, monkeypatch):
    import io
    import zipfile

    from tools import prepare_ep_offline

    monkeypatch.setattr(prepare_ep_offline.shutil, 'which', lambda _name: None)

    valid = io.BytesIO()
    prefix = f'RoboMaster-SDK-{prepare_ep_offline.SDK_COMMIT}'
    with zipfile.ZipFile(valid, 'w') as archive:
        archive.writestr(f'{prefix}/LICENSE', 'Apache-2.0')
        archive.writestr(f'{prefix}/src/robomaster/robot.py', 'class Robot: pass\n')
        archive.writestr(f'{prefix}/examples/ignored.py', 'print(1)\n')

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        prepare_ep_offline.urllib.request,
        'urlopen',
        lambda url, timeout=120: FakeResponse(valid.getvalue()),
    )
    source = tmp_path / 'sdk-source'
    prepare_ep_offline.ensure_sdk_source(source)
    assert (source / 'src/robomaster/robot.py').is_file()
    assert (source / 'LICENSE').is_file()
    assert not (source / 'examples/ignored.py').exists()
    assert (source / '.source-commit').read_text(encoding='utf-8') == prepare_ep_offline.SDK_COMMIT

    unsafe = io.BytesIO()
    with zipfile.ZipFile(unsafe, 'w') as archive:
        archive.writestr(f'{prefix}/src/../evil.txt', 'bad')

    monkeypatch.setattr(
        prepare_ep_offline.urllib.request,
        'urlopen',
        lambda url, timeout=120: FakeResponse(unsafe.getvalue()),
    )
    with pytest.raises(ValueError, match='unsafe_sdk_archive_entry'):
        prepare_ep_offline.ensure_sdk_source(tmp_path / 'bad-source')


def test_windows_offline_launcher_uses_crlf_and_safe_quoting():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    raw = (root / 'START-ROBOT-OFFLINE.cmd').read_bytes()
    assert b'\r\n' in raw
    assert raw.count(b'\n') == raw.count(b'\r\n')
    assert b'\\"' not in raw
    text = raw.decode('ascii')
    assert 'edge_hub.hardware_agent --open-browser' in text
