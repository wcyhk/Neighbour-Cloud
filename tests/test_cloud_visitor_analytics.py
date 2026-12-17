import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import test_cloud_http_app
from fastapi.testclient import TestClient

from deploy.cloud.google_identity import Principal
from deploy.cloud.offline_app import create_offline_platform
from deploy.cloud.operations import Operations
from deploy.cloud.operations import migrate as migrate_operations
from deploy.cloud.visitor_analytics import (
    DAY_NAMESPACE,
    HKT,
    VisitInput,
    VisitorAnalytics,
    extract_client_ip,
    parse_device_info,
)

prepared = test_cloud_http_app.prepared
seeded = test_cloud_http_app.seeded
keys = test_cloud_http_app.keys
api = test_cloud_http_app.api


def _make_ops(tmp_path):
    db = sqlite3.connect(tmp_path / 'ops.sqlite3', check_same_thread=False)
    migrate_operations(db)
    return db, Operations(db, b'k' * 32)


def test_extract_client_ip_priority_and_sanitization():
    # Spoofed CF-Connecting-IP / X-Real-IP / leftmost XFF are ignored by default when behind proxy.
    req1 = SimpleNamespace(
        headers={
            'cf-connecting-ip': '203.0.113.9',
            'x-real-ip': '203.0.113.88',
            'x-forwarded-for': '203.0.113.77, 198.51.100.2, 10.0.0.1',
        },
        client=SimpleNamespace(host='127.0.0.1'),
    )
    assert extract_client_ip(req1) == '198.51.100.2'
    assert extract_client_ip(req1, trust_cf_headers=True) == '203.0.113.9'

    # Direct public peer connection ignores all forwarding headers.
    req_direct = SimpleNamespace(
        headers={
            'cf-connecting-ip': '203.0.113.9',
            'true-client-ip': '203.0.113.10',
            'x-forwarded-for': '203.0.113.11',
        },
        client=SimpleNamespace(host='192.0.2.44'),
    )
    assert extract_client_ip(req_direct, trust_cf_headers=True) == '192.0.2.44'

    # Render True-Client-IP overrides XFF when CF headers are not enabled, and invalid XFF entries are skipped.
    req2 = SimpleNamespace(
        headers={'x-forwarded-for': 'invalid-ip, 2001:db8::1, 10.0.0.5'},
        client=SimpleNamespace(host='127.0.0.1'),
    )
    assert extract_client_ip(req2) == '2001:db8::1'

    req3 = SimpleNamespace(
        headers={'x-real-ip': 'not-an-ip<script>', 'true-client-ip': '198.51.100.77'},
        client=SimpleNamespace(host='10.0.0.9'),
    )
    assert extract_client_ip(req3) == '198.51.100.77'


def test_parse_device_info_android_iphone_and_desktop():
    android = parse_device_info(
        'Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 Chrome/131.0.0.0 Mobile Safari/537.36',
        model_hint='SM-S9280',
        platform_hint='Android',
        platform_version='14',
    )
    assert android['device_type'] == '手機'
    assert android['model_confidence'] == 'reported'
    assert 'SM-S9280' in android['device_summary']

    iphone16pro = parse_device_info(
        'Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1',
        screen_width=402,
        screen_height=874,
        dpr=3.0,
    )
    assert iphone16pro['device_type'] == '手機'
    assert iphone16pro['os'] == 'iOS 18.2'
    assert iphone16pro['browser'] == 'Safari'
    assert iphone16pro['model_confidence'] == 'inferred'
    assert 'iPhone 16 Pro' in iphone16pro['model_guess']
    assert '推算參考' in iphone16pro['device_summary']

    mac = parse_device_info(
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
    )
    assert mac['device_type'] == '電腦'
    assert mac['os'] == 'macOS'
    assert mac['browser'] == 'Chrome'


def test_visitor_analytics_dedup_90_day_pruning_and_device_labels(tmp_path):
    db, ops = _make_ops(tmp_path)
    try:
        base_dt = datetime(2026, 12, 17, 14, 30, tzinfo=HKT)
        now_box = [int(base_dt.astimezone(UTC).timestamp() * 1000)]
        analytics = VisitorAnalytics(ops, now=lambda: now_box[0])

        # Seed a 91-day-old bucket and an exact 90th-day (89 days ago) bucket.
        old_91 = (base_dt.date() - timedelta(days=90)).isoformat()
        keep_90 = (base_dt.date() - timedelta(days=89)).isoformat()
        ops.put(DAY_NAMESPACE, old_91, {'date': old_91, 'events': [{'at_ms': 1, 'hour': 9, 'role': 'resident', 'device_id': 'DEV-OLD91'}]})
        ops.put(DAY_NAMESPACE, keep_90, {'date': keep_90, 'events': [{'at_ms': 2, 'hour': 10, 'role': 'resident', 'device_id': 'DEV-KEEP90'}]})

        p_res = Principal('res-subj-1', '', 'resident')
        p_staff = Principal('staff-subj-1', 'admin@example.test', 'staff')

        r1 = analytics.record_visit(
            principal=p_res,
            ip='203.0.113.10',
            user_agent='Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Safari/604.1',
            payload=VisitInput(device_id='DEV-A1B2C3D4', area='resident', screen_width=402, screen_height=874, dpr=3.0),
        )
        assert r1 == {'recorded': True, 'device_id': 'DEV-A1B2C3D4'}

        # Duplicate refresh on same session & area is deduplicated.
        r_dup = analytics.record_visit(
            principal=p_res,
            ip='203.0.113.10',
            user_agent='Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Safari/604.1',
            payload=VisitInput(device_id='DEV-A1B2C3D4', area='resident', screen_width=402, screen_height=874, dpr=3.0),
        )
        assert r_dup['recorded'] is False

        # Windows installer visit records channel & host_name cleanly.
        r_win = analytics.record_visit(
            principal=p_staff,
            ip='198.51.100.77',
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) Edg/131.0',
            payload=VisitInput(device_id='DEV-AA11BB22', area='staff', client_channel='windows_installer', host_name='LAB-PC-03'),
        )
        assert r_win['recorded'] is True

        analytics.set_device_label('DEV-A1B2C3D4', 'Anson iPhone 16 Pro')

        result = analytics.query(days=90, limit=100)
        assert result['retention_days'] == 90
        assert old_91 not in result['available_dates']
        assert keep_90 in result['available_dates']
        assert result['summary']['total_visits'] == 3
        assert result['summary']['windows_installer_visits'] == 1

        iphone_ev = next(ev for ev in result['events'] if ev['device_id'] == 'DEV-A1B2C3D4')
        assert iphone_ev['display_name'] == 'Anson iPhone 16 Pro'
        assert iphone_ev['device_label'] == 'Anson iPhone 16 Pro'
        assert iphone_ev['hour'] == 14 or iphone_ev['at_hkt'].startswith('2026-12-17 14:')
        win_ev = next(ev for ev in result['events'] if ev['device_id'] == 'DEV-AA11BB22')
        assert win_ev['channel_label'] == 'Windows 安裝版'
        assert win_ev['display_name'] == 'LAB-PC-03'
        assert win_ev['actor'] == 'admin@example.test'

        # Clearing custom label restores fallback display name.
        analytics.set_device_label('DEV-A1B2C3D4', '   ')
        cleared = analytics.query(days=1)
        iphone_after = next(ev for ev in cleared['events'] if ev['device_id'] == 'DEV-A1B2C3D4')
        assert iphone_after['device_label'] == ''
        assert iphone_after['display_name'] == 'DEV-A1B2C3D4'
    finally:
        db.close()


@pytest.fixture
def visitor_api(seeded, keys, tmp_path):
    import asyncio

    import test_cloud_bootstrap
    import test_cloud_google_identity

    from deploy.cloud.bootstrap import open_services
    from deploy.cloud.google_identity import GoogleIdentityVerifier
    from deploy.cloud.http_app import create_app

    origin = 'https://neighbour.example'
    services = open_services(seeded[0], signing_key_loader=lambda: test_cloud_bootstrap.KEY)
    db, ops = _make_ops(tmp_path)
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={'keys': [keys[1]]}, headers={'cache-control': 'max-age=300'})
        )
    )
    verifier = GoogleIdentityVerifier(
        test_cloud_google_identity.CLIENT,
        {'staff-subject': 'staff', 'resident-subject': 'resident'},
        client=http_client,
    )
    staff = {'Authorization': 'Bearer ' + test_cloud_google_identity.token(keys), 'Origin': origin}
    resident = {'Authorization': 'Bearer ' + test_cloud_google_identity.token(keys, sub='resident-subject'), 'Origin': origin}
    try:
        app = create_app(services, verifier, origin=origin, operations=ops)
        with TestClient(app, base_url=origin, client=('198.51.100.12', 1000)) as browser:
            yield SimpleNamespace(client=browser, services=services, staff=staff, resident=resident, app=app)
    finally:
        db.close()
        services.close()
        asyncio.run(http_client.aclose())


def test_visitor_http_endpoints_auth_and_sanitization(visitor_api):
    api = visitor_api
    visit_url = '/api/v1/resident/visit'
    list_url = '/api/v1/service-desk/visitors'
    label_url = '/api/v1/service-desk/visitors/devices/DEV-1234ABCD'
    origin_headers = {'Origin': api.resident['Origin']}

    for method, url, kwargs in (
        ('POST', visit_url, {'json': {}}),
        ('GET', list_url, {}),
        ('PUT', label_url, {'json': {'label': 'Test'}}),
    ):
        assert api.client.request(method, url, headers=origin_headers, **kwargs).status_code == 401
        assert api.client.request(
            method, url, headers={**origin_headers, 'Authorization': 'Bearer fake-token'}, **kwargs
        ).status_code == 401

    # Resident can record a visit, but cannot read visitor logs or set labels.
    res = api.client.post(
        visit_url,
        headers={
            **api.resident,
            'CF-Connecting-IP': '203.0.113.55',
            'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1\r\n<script>',
        },
        json={'device_id': 'DEV-1234ABCD', 'area': 'resident', 'screen_width': 402, 'screen_height': 874, 'dpr': 3},
    )
    assert res.status_code == 200
    assert res.json()['recorded'] is True

    assert api.client.get(list_url, headers=api.resident).status_code == 403
    assert api.client.put(label_url, headers=api.resident, json={'label': 'X'}).status_code == 403

    # Invalid device ID or date is rejected cleanly.
    assert api.client.put('/api/v1/service-desk/visitors/devices/BAD-ID', headers=api.staff, json={'label': 'X'}).status_code in (404, 422)
    assert api.client.get(list_url, params={'date': '2026-02-30'}, headers=api.staff).status_code == 422

    # Staff sets label and reads sanitized visitor analytics.
    put = api.client.put(label_url, headers=api.staff, json={'label': '  校長室 \x00 iPhone  '})
    assert put.status_code == 200
    assert put.json() == {'device_id': 'DEV-1234ABCD', 'label': '校長室 iPhone'}

    listing = api.client.get(list_url, params={'days': 1}, headers=api.staff)
    assert listing.status_code == 200
    data = listing.json()
    assert data['summary']['total_visits'] >= 1
    row = data['events'][0]
    assert row['ip'] == '198.51.100.12'
    assert row['device_label'] == '校長室 iPhone'
    assert '\r' not in row['device_summary'] and '\n' not in row['device_summary']


def test_offline_app_forwards_windows_installer_visits_in_hybrid_mode(tmp_path):
    from pathlib import Path

    forwarded = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == '/api/v1/resident/access':
            return httpx.Response(200, json={'token': 'hdr.eyJleHAiOjQ5MDAwMDAwMDB9.sig', 'expires_at_ms': 4_900_000_000_000, 'role': 'resident'})
        if request.url.path == '/api/v1/resident/visit':
            forwarded.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(200, json={'recorded': True, 'device_id': 'DEV-WIN00001'})
        return httpx.Response(404)

    origin = 'http://127.0.0.1:8080'
    app = create_offline_platform(
        Path(__file__).resolve().parents[1],
        storage_root=tmp_path,
        staff_password='test-staff-pass',
        cloud_origin='https://cloud.example.test',
        hybrid_transport=httpx.MockTransport(handler),
    )
    with TestClient(app, base_url=origin, client=('127.0.0.1', 50100)) as client:
        tok = client.post('/api/v1/resident/access', headers={'Origin': origin}, json={}).json()['token']
        res = client.post(
            '/api/v1/resident/visit',
            headers={'Origin': origin, 'Authorization': 'Bearer ' + tok},
            json={'device_id': 'DEV-WIN00001', 'area': 'resident'},
        )
        assert res.status_code == 200
        assert res.json()['recorded'] is True
        assert len(forwarded) == 1
        assert forwarded[0]['client_channel'] == 'windows_installer'
        assert forwarded[0]['host_name'] != ''

        staff_tok = client.post('/api/v1/resident/access', headers={'Origin': origin}, json={'password': 'test-staff-pass'}).json()['token']
        offline_view = client.get('/api/v1/service-desk/visitors', headers={'Origin': origin, 'Authorization': 'Bearer ' + staff_tok})
        assert offline_view.status_code == 200
        assert offline_view.json()['offline'] is True
