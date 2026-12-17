import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import test_cloud_bootstrap
import test_cloud_google_identity
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from deploy.cloud.bootstrap import open_services
from deploy.cloud.google_identity import GoogleIdentityVerifier, Principal
from deploy.cloud.http_app import create_app
from deploy.cloud.offline_app import create_offline_platform
from deploy.cloud.operations import Operations
from deploy.cloud.operations import migrate as migrate_operations
from deploy.cloud.rate_limit import (
    SECURITY_DAY_NAMESPACE,
    CloudflareAutoDefense,
    RateLimiter,
    RateLimitRule,
    SecurityAuditLog,
    SecurityEmailNotifier,
    format_evidence_csv,
    parse_rdap_ip_info,
    verify_evidence_bundle,
)
from deploy.cloud.site_access import SiteSessions, password_hash
from deploy.cloud.visitor_analytics import (
    HKT,
    VisitInput,
    VisitorAnalytics,
    extract_client_ip_from_headers,
)
from edge_hub import cloudflare_gemma
from edge_hub.chat_gateway import completion_payload

prepared = test_cloud_bootstrap.prepared
seeded = test_cloud_bootstrap.seeded
keys = test_cloud_google_identity.keys

ORIGIN = 'https://neighbour.example'
CUSTOM_ORIGIN = 'https://neighbour.wcy.hk'


def _make_ops(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(tmp_path / 'ops.sqlite3', check_same_thread=False)
    migrate_operations(db)
    return db, Operations(db, b'e' * 32)


def _open_test_cloud(
    seeded,
    keys,
    monkeypatch,
    tmp_path,
    *,
    rate_limiter=None,
    extra_origins=None,
    trust_cf_headers=None,
    site_access=None,
    email_notifier=None,
):
    profile = seeded[0]
    services = open_services(profile, signing_key_loader=lambda: test_cloud_bootstrap.KEY)
    db, ops = _make_ops(tmp_path)

    def jwks(_request):
        return httpx.Response(200, json={'keys': [keys[1]]}, headers={'cache-control': 'max-age=300'})

    async def complete(_payload, **_kwargs):
        return JSONResponse(completion_payload('測試回覆。', 'gemma-cloudflare-free'))

    client = httpx.AsyncClient(transport=httpx.MockTransport(jwks))
    verifier = GoogleIdentityVerifier(
        test_cloud_google_identity.CLIENT,
        {'staff-subject': 'staff', 'resident-subject': 'resident'},
        client=client,
    )
    monkeypatch.setattr(cloudflare_gemma, 'complete', complete)
    app = create_app(
        services,
        verifier,
        origin=ORIGIN,
        operations=ops,
        rate_limiter=rate_limiter,
        extra_origins=extra_origins,
        trust_cf_headers=trust_cf_headers,
        site_access=site_access,
        email_notifier=email_notifier,
    )
    staff_headers = {'Authorization': 'Bearer ' + test_cloud_google_identity.token(keys), 'Origin': ORIGIN}
    resident_headers = {
        'Authorization': 'Bearer ' + test_cloud_google_identity.token(keys, sub='resident-subject'),
        'Origin': ORIGIN,
    }
    return SimpleNamespace(
        app=app,
        services=services,
        db=db,
        ops=ops,
        client_http=client,
        staff=staff_headers,
        resident=resident_headers,
    )


def test_extract_client_ip_anti_spoofing_matrix():
    assert extract_client_ip_from_headers(
        {'cf-connecting-ip': '198.51.100.1', 'x-forwarded-for': '203.0.113.5'},
        '192.0.2.10',
        trust_cf_headers=False,
    ) == '192.0.2.10'
    # Behind trusted internal proxy, leftmost spoofed XFF is ignored and rightmost public XFF wins.
    assert extract_client_ip_from_headers(
        {'x-forwarded-for': '8.8.8.8, 198.51.100.45, 10.1.2.3'},
        '100.64.0.8',
    ) == '198.51.100.45'
    # CF-Connecting-IP ignored unless trust_cf_headers=True.
    assert extract_client_ip_from_headers(
        {'cf-connecting-ip': '203.0.113.99', 'true-client-ip': '198.51.100.88'},
        '10.0.0.1',
        trust_cf_headers=False,
    ) == '198.51.100.88'
    assert extract_client_ip_from_headers(
        {'cf-connecting-ip': '203.0.113.99', 'true-client-ip': '198.51.100.88'},
        '10.0.0.1',
        trust_cf_headers=True,
    ) == '203.0.113.99'


def test_extract_client_ip_direct_public_peer_always_wins():
    assert extract_client_ip_from_headers(
        {'cf-connecting-ip': '198.51.100.1', 'true-client-ip': '198.51.100.2', 'x-forwarded-for': '203.0.113.5'},
        '192.0.2.10',
        trust_cf_headers=True,
    ) == '192.0.2.10'


def test_rate_limiter_sliding_window_isolation_and_health():
    clock = [100.0]
    limiter = RateLimiter(
        rules=(
            RateLimitRule('chat', 2, 60.0, method='POST', exact_paths=('/api/v1/resident/chat',)),
            RateLimitRule('api_burst', 5, 60.0, method='*', prefix='/api/v1/'),
        ),
        now=lambda: clock[0],
        auth_fail_threshold=3,
        forbidden_threshold=3,
    )
    assert limiter.check('198.51.100.1', 'GET', '/health') == (True, '', 0)
    for _ in range(10):
        assert limiter.check('198.51.100.1', 'GET', '/health') == (True, '', 0)

    assert limiter.check('198.51.100.1', 'POST', '/api/v1/resident/chat') == (True, '', 0)
    assert limiter.check('198.51.100.1', 'POST', '/api/v1/resident/chat') == (True, '', 0)
    ok, rule, retry = limiter.check('198.51.100.1', 'POST', '/api/v1/resident/chat')
    assert ok is False and rule == 'chat' and retry >= 1
    # Different IP remains unaffected.
    assert limiter.check('198.51.100.2', 'POST', '/api/v1/resident/chat') == (True, '', 0)

    # Window recovery after 61s.
    clock[0] += 61.0
    assert limiter.check('198.51.100.1', 'POST', '/api/v1/resident/chat') == (True, '', 0)

    # Auth failures & forbidden threshold.
    assert limiter.record_auth_failure('198.51.100.3') is False
    assert limiter.record_auth_failure('198.51.100.3') is False
    assert limiter.record_auth_failure('198.51.100.3') is True
    assert limiter.is_auth_locked('198.51.100.3')[0] is True
    assert limiter.record_forbidden('198.51.100.4') is False
    assert limiter.record_forbidden('198.51.100.4') is False
    assert limiter.record_forbidden('198.51.100.4') is True


def test_security_audit_log_aggregation_pruning_correlation_and_hmac(tmp_path):
    db, ops = _make_ops(tmp_path)
    try:
        base_dt = datetime(2026, 12, 17, 15, 2, 10, tzinfo=HKT)
        clock_ms = [int(base_dt.astimezone(UTC).timestamp() * 1000)]

        # Seed a 91-day-old bucket and an exact 90th-day bucket.
        old_91 = (base_dt.date() - timedelta(days=90)).isoformat()
        keep_90 = (base_dt.date() - timedelta(days=89)).isoformat()
        ops.put(SECURITY_DAY_NAMESPACE, old_91, {'date': old_91, 'events': [{'at_ms': 1, 'ip': '192.0.2.91', 'blocked_count': 1}]})
        ops.put(SECURITY_DAY_NAMESPACE, keep_90, {'date': keep_90, 'events': [{'at_ms': 2, 'ip': '192.0.2.90', 'blocked_count': 1}]})

        analytics = VisitorAnalytics(ops, now=lambda: clock_ms[0])
        analytics.record_visit(
            principal=Principal('res-1', '', 'resident'),
            ip='198.51.100.66',
            user_agent='Mozilla/5.0 Chrome/131.0',
            payload=VisitInput(device_id='DEV-CAFE1234', area='resident', host_name='LAB-PC-01'),
        )
        analytics.set_device_label('DEV-CAFE1234', '現場電腦一號')

        sec_log = SecurityAuditLog(ops, now_ms=lambda: clock_ms[0], flush_interval=15.0)
        first = sec_log.record(
            ip='198.51.100.66',
            rule='chat',
            method='POST',
            path='/api/v1/resident/chat',
            user_agent='AttackBot/1.0',
            cf_ray='8f1234567890abcd-HKG',
            cf_country='HK',
            xff_chain='1.2.3.4, 198.51.100.66',
        )
        assert first == {'flushed': True, 'blocked_count': 1}
        # Within 15s flush interval: aggregated in memory without extra DB write.
        clock_ms[0] += 5000
        second = sec_log.record(ip='198.51.100.66', rule='chat', method='POST', path='/api/v1/resident/chat')
        assert second == {'flushed': False, 'blocked_count': 2}
        # After 15s in the same minute: flushes updated count=3.
        clock_ms[0] += 11000
        third = sec_log.record(ip='198.51.100.66', rule='chat', method='POST', path='/api/v1/resident/chat')
        assert third == {'flushed': True, 'blocked_count': 3}

        # Verify 91-day-old bucket was pruned while 90-day bucket remains.
        assert ops.get(SECURITY_DAY_NAMESPACE, old_91) is None
        assert ops.get(SECURITY_DAY_NAMESPACE, keep_90) is not None

        bundle = sec_log.build_evidence_bundle(days=7, visitor_analytics=analytics, origin=ORIGIN)
        assert verify_evidence_bundle(bundle, ops.evidence_key) is True
        assert bundle['payload']['summary']['total_blocked_requests'] == 3
        ev = bundle['payload']['events'][0]
        assert ev['first_at_utc'].endswith('Z') and '.' in ev['first_at_utc']
        assert ev['xff_chain'] == '1.2.3.4, 198.51.100.66'
        assert ev['cf_ray'] == '8f1234567890abcd-HKG'
        assert ev['cf_country'] == 'HK'
        correlated = bundle['payload']['correlated_visitors_by_ip']['198.51.100.66']
        assert len(correlated) == 1 and correlated[0]['display_name'] == '現場電腦一號'

        # Tampering with even one field breaks HMAC verification.
        tampered = json.loads(json.dumps(bundle))
        tampered['payload']['events'][0]['ip'] = '203.0.113.1'
        assert verify_evidence_bundle(tampered, ops.evidence_key) is False

        # CSV export contains UTF-8 BOM and neutralizes Excel formula injection.
        sec_log.record(
            ip='198.51.100.77',
            rule='api_burst',
            method='GET',
            path='/api/v1/resident/readiness',
            user_agent='=CMD("calc")',
        )
        bundle_csv = sec_log.build_evidence_bundle(days=7, visitor_analytics=analytics, origin=ORIGIN)
        csv_text = format_evidence_csv(bundle_csv)
        assert csv_text.startswith('\ufeff')
        assert "'=CMD" in csv_text
        assert bundle_csv['server_hmac_sha256'] in csv_text
    finally:
        db.close()


def test_http_app_rate_limit_login_fail_forbidden_extra_origins_and_export(seeded, keys, monkeypatch, tmp_path):
    limiter = RateLimiter(
        rules=(
            RateLimitRule('chat', 2, 60.0, method='POST', exact_paths=('/api/v1/resident/chat',)),
            RateLimitRule('api_burst', 50, 60.0, method='*', prefix='/api/v1/'),
        ),
        auth_fail_threshold=3,
        forbidden_threshold=2,
    )
    site_sessions = SiteSessions(password_hash('secret-pass-2026'))
    ctx = _open_test_cloud(
        seeded,
        keys,
        monkeypatch,
        tmp_path,
        rate_limiter=limiter,
        extra_origins=[CUSTOM_ORIGIN],
        trust_cf_headers=True,
        site_access=site_sessions,
    )
    try:
        with TestClient(ctx.app, base_url=ORIGIN, client=('10.0.0.2', 1234)) as browser:
            # 1. Extra origin strict same-origin allowed; mismatched Host/Origin rejected with 403 -> host_origin_reject.
            ok_custom = browser.get(
                '/api/v1/resident/readiness',
                headers={
                    'Host': 'neighbour.wcy.hk',
                    'Origin': CUSTOM_ORIGIN,
                    'Authorization': ctx.resident['Authorization'],
                    'CF-Connecting-IP': '198.51.100.200',
                },
            )
            assert ok_custom.status_code == 200

            for _ in range(2):
                bad_origin = browser.get(
                    '/api/v1/resident/readiness',
                    headers={
                        'Host': 'neighbour.wcy.hk',
                        'Origin': ORIGIN,
                        'Authorization': ctx.resident['Authorization'],
                        'CF-Connecting-IP': '198.51.100.201',
                    },
                )
                assert bad_origin.status_code == 403

            # 2. Wrong management password logged immediately as login_fail without storing plaintext password.
            wrong_pw = browser.post(
                '/api/v1/resident/access',
                headers={'Origin': ORIGIN, 'CF-Connecting-IP': '198.51.100.202'},
                json={'password': 'WrongPassword!999'},
            )
            assert wrong_pw.status_code == 401

            # 3. Chat endpoint rate limiting triggers 429 + Retry-After and records forensic event.
            chat_headers = {**ctx.resident, 'CF-Connecting-IP': '198.51.100.203', 'CF-Ray': 'ray-attack-01'}
            assert browser.post('/api/v1/resident/chat', headers=chat_headers, json={'messages': [{'role': 'user', 'content': 'hi'}]}).status_code == 200
            assert browser.post('/api/v1/resident/chat', headers=chat_headers, json={'messages': [{'role': 'user', 'content': 'hi2'}]}).status_code == 200
            limited = browser.post('/api/v1/resident/chat', headers=chat_headers, json={'messages': [{'role': 'user', 'content': 'hi3'}]})
            assert limited.status_code == 429
            assert limited.json()['code'] == 'rate_limited'
            assert int(limited.headers['retry-after']) >= 1

            # 4. Repeated 401 locks unauthenticated IP at 429 while valid resident/staff on other endpoints remains unaffected.
            bad_headers = {'Origin': ORIGIN, 'CF-Connecting-IP': '198.51.100.204', 'Authorization': 'Bearer invalid'}
            for _ in range(3):
                assert browser.get('/api/v1/service-desk/requests', headers=bad_headers).status_code == 401
            locked_resp = browser.get('/api/v1/service-desk/requests', headers=bad_headers)
            assert locked_resp.status_code == 429

            # 5. Unauthenticated / resident calls to security endpoints remain strictly forbidden (401 / 403).
            for ep in (
                '/api/v1/service-desk/security/rate-limits',
                '/api/v1/service-desk/security/evidence.json',
                '/api/v1/service-desk/security/evidence.csv',
            ):
                assert browser.get(ep, headers={'Origin': ORIGIN, 'CF-Connecting-IP': '198.51.100.210'}).status_code == 401
                assert browser.get(ep, headers={**ctx.resident, 'CF-Connecting-IP': '198.51.100.211'}).status_code == 403

            # 6. Staff can inspect security log and export signed JSON + CSV evidence without leaking password.
            sec_resp = browser.get('/api/v1/service-desk/security/rate-limits?days=7', headers=ctx.staff)
            assert sec_resp.status_code == 200
            rules_seen = {ev['rule'] for ev in sec_resp.json()['events']}
            assert {'chat', 'auth_fail', 'login_fail', 'host_origin_reject'}.issubset(rules_seen)

            ev_json = browser.get('/api/v1/service-desk/security/evidence.json?days=7', headers=ctx.staff)
            assert ev_json.status_code == 200
            assert 'attachment;' in ev_json.headers['content-disposition']
            bundle = ev_json.json()
            assert verify_evidence_bundle(bundle, ctx.ops.evidence_key) is True
            assert 'WrongPassword!999' not in ev_json.text

            ev_csv = browser.get('/api/v1/service-desk/security/evidence.csv?days=7', headers=ctx.staff)
            assert ev_csv.status_code == 200
            assert 'text/csv' in ev_csv.headers['content-type']
            assert 'attachment;' in ev_csv.headers['content-disposition']
            assert ev_csv.text.startswith('\ufeff')
            assert 'neighbour-security-evidence-v1' in ev_csv.text
            assert 'host_origin_reject' in ev_csv.text
            assert 'login_fail' in ev_csv.text
            assert 'WrongPassword!999' not in ev_csv.text
    finally:
        ctx.services.close()
        ctx.db.close()
        asyncio.run(ctx.client_http.aclose())


def test_offline_app_security_endpoints_fallback(tmp_path):
    origin = 'http://127.0.0.1:8080'
    app = create_offline_platform(storage_root=tmp_path, cloud_origin='')
    with TestClient(app, base_url=origin) as client:
        assert client.get('/api/v1/service-desk/security/rate-limits').status_code == 401
        login = client.post('/api/v1/resident/access', headers={'Origin': origin}, json={'password': 'neighbour'})
        assert login.status_code == 200
        headers = {'Authorization': f"Bearer {login.json()['token']}"}

        listed = client.get('/api/v1/service-desk/security/rate-limits', headers=headers)
        assert listed.status_code == 200 and listed.json()['offline'] is True
        assert client.get('/api/v1/service-desk/security/evidence.json', headers=headers).status_code == 503
        assert client.get('/api/v1/service-desk/security/evidence.csv', headers=headers).status_code == 503
        assert client.post('/api/v1/service-desk/security/test-alert', headers={'Origin': origin, **headers}).status_code == 503


def test_cloudflare_auto_defense_escalation_relaxation_and_fault_tolerance():
    calls = []
    fail_mode = [False]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({
            'method': request.method,
            'url': str(request.url),
            'body': json.loads(request.content.decode('utf-8')),
            'auth': request.headers.get('authorization'),
        })
        if fail_mode[0]:
            return httpx.Response(500, json={'success': False})
        return httpx.Response(200, json={'success': True})

    clock = [1000.0]
    wall_ms = [1_765_980_000_000]
    defense = CloudflareAutoDefense(
        zone_id='d85117014e5b537a6a368ac3bc949b8e',
        api_token='cf-test-token',
        trigger_threshold=3,
        unique_ip_threshold=2,
        window_seconds=60.0,
        relax_seconds=900.0,
        now=lambda: clock[0],
        now_ms=lambda: wall_ms[0],
        transport=httpx.MockTransport(handler),
    )

    # First hit from IP A does not escalate yet.
    assert defense.record_incident('198.51.100.1') == ''
    assert defense.should_relax() is False

    # Second distinct IP hits unique_ip_threshold=2 -> triggers escalation once.
    assert defense.record_incident('198.51.100.2') == 'escalate'
    # Subsequent hits while escalating / active do NOT emit duplicate escalations.
    assert defense.record_incident('198.51.100.3') == ''
    assert asyncio.run(defense.set_security_level('under_attack')) is True
    assert len(calls) == 1 and calls[0]['body'] == {'value': 'under_attack'}
    assert calls[0]['auth'] == 'Bearer cf-test-token'

    status = defense.status()
    assert status['configured'] is True and status['under_attack_active'] is True
    assert 'cf-test-token' not in json.dumps(status)

    # Before 900s idle -> should not relax.
    clock[0] += 899.0
    assert defense.should_relax() is False

    # Past 900s idle -> relaxes back to medium.
    clock[0] += 2.0
    assert defense.should_relax() is True
    assert asyncio.run(defense.set_security_level('medium')) is True
    assert len(calls) == 2 and calls[1]['body'] == {'value': 'medium'}
    assert defense.status()['under_attack_active'] is False

    # API error during escalation resets active flag safely so future attacks can retry.
    fail_mode[0] = True
    assert defense.record_incident('198.51.100.4') == ''
    assert defense.record_incident('198.51.100.5') == 'escalate'
    assert asyncio.run(defense.set_security_level('under_attack')) is False
    assert defense.status()['under_attack_active'] is False

    # Unconfigured controller makes zero network calls.
    unconfigured = CloudflareAutoDefense(zone_id='', api_token='', transport=httpx.MockTransport(handler))
    assert unconfigured.enabled is False
    assert unconfigured.record_incident('198.51.100.6') == ''
    assert asyncio.run(unconfigured.set_security_level('under_attack')) is False
    assert len(calls) == 3


def test_security_email_notifier_allowlist_channels_cooldown_and_quota():
    sent_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_payloads.append(json.loads(request.content.decode('utf-8')))
        return httpx.Response(200, json={'ok': True})

    # Rejects non-Google-Apps-Script URLs to prevent SSRF.
    bad_url = SecurityEmailNotifier(
        webhook_url='https://evil.example/hook',
        webhook_secret='secret-token-at-least-16-chars',
        recipients='wongchunyuen1@gmail.com',
        transport=httpx.MockTransport(handler),
    )
    assert bad_url.enabled is False
    assert bad_url.should_notify('auto_under_attack_on', '198.51.100.1') is False

    clock = [2000.0]
    wall_ms = [1_766_000_000_000]
    notifier = SecurityEmailNotifier(
        webhook_url='https://script.google.com/macros/s/AKfycbTestWebhook123/exec',
        webhook_secret='super-secret-webhook-key-999',
        recipients='wongchunyuen1@gmail.com, cywong@twghfwfts.edu.hk',
        cooldown_seconds=900.0,
        window_seconds=60.0,
        login_fail_threshold=2,
        burst_threshold=5,
        max_daily_emails=5,
        now=lambda: clock[0],
        now_ms=lambda: wall_ms[0],
        transport=httpx.MockTransport(handler),
    )
    assert notifier.enabled is True
    assert notifier.status()['recipients_count'] == 2

    # 1. auto_under_attack_on triggers immediately; auto_under_attack_off has an independent channel.
    assert notifier.should_notify('auto_under_attack_on', '198.51.100.10') is True
    assert notifier.should_notify('auto_under_attack_on', '198.51.100.11') is False  # cooled down
    assert notifier.should_notify('auto_under_attack_off', 'cloudflare-auto') is True

    # 2. login_fail triggers at 2 attempts, then cools down for 15 minutes.
    assert notifier.should_notify('login_fail', '198.51.100.20') is False
    assert notifier.should_notify('login_fail', '198.51.100.20') is True
    assert notifier.should_notify('login_fail', '198.51.100.20') is False

    # 3. abuse_burst triggers at 5 hits, then cools down.
    for _ in range(4):
        assert notifier.should_notify('chat', '198.51.100.30') is False
    assert notifier.should_notify('auth_fail', '198.51.100.30') is True
    assert notifier.should_notify('host_origin_reject', '198.51.100.30') is False

    # Send formatted alert and verify payload.
    assert asyncio.run(
        notifier.send_alert(
            rule='login_fail',
            ip='198.51.100.20',
            method='POST',
            path='/api/v1/resident/access',
            forensics={'cf_ray': 'ray-999', 'cf_country': 'HK'},
        )
    ) is True
    assert len(sent_payloads) == 1
    assert sent_payloads[0]['to'] == 'wongchunyuen1@gmail.com,cywong@twghfwfts.edu.hk'
    assert sent_payloads[0]['secret'] == 'super-secret-webhook-key-999'
    assert '198.51.100.20' in sent_payloads[0]['body']

    # Daily quota max_daily_emails=5: already sent 4 counted via should_notify; 1 left for send_test_alert.
    assert asyncio.run(notifier.send_test_alert()) is True
    assert notifier.status()['sent_today'] == 5
    # Quota exhausted -> further alerts & tests blocked until next HKT day.
    clock[0] += 1000.0
    assert notifier.should_notify('auto_under_attack_on', '198.51.100.99') is False
    assert asyncio.run(notifier.send_test_alert()) is False

    # Advance 24h (next HKT day) -> quota resets cleanly.
    wall_ms[0] += 86_400_000
    assert notifier.should_notify('auto_under_attack_on', '198.51.100.99') is True


def test_http_app_test_alert_endpoint_auth_and_status(seeded, keys, monkeypatch, tmp_path):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content.decode('utf-8')))
        return httpx.Response(200, json={'ok': True})

    notifier = SecurityEmailNotifier(
        webhook_url='https://script.google.com/macros/s/AKfycbTestAppEndPoint/exec',
        webhook_secret='another-valid-secret-key-1234',
        recipients='wongchunyuen1@gmail.com',
        transport=httpx.MockTransport(handler),
    )
    ctx_unconfigured = _open_test_cloud(seeded, keys, monkeypatch, tmp_path / 'a')
    ctx_configured = _open_test_cloud(seeded, keys, monkeypatch, tmp_path / 'b', email_notifier=notifier)
    try:
        with TestClient(ctx_unconfigured.app, base_url=ORIGIN, client=('10.0.0.2', 1234)) as b_unconf:
            assert b_unconf.post('/api/v1/service-desk/security/test-alert', headers={'Origin': ORIGIN}).status_code == 401
            assert b_unconf.post('/api/v1/service-desk/security/test-alert', headers=ctx_unconfigured.resident).status_code == 403
            assert b_unconf.post('/api/v1/service-desk/security/test-alert', headers=ctx_unconfigured.staff).status_code == 503

        with TestClient(ctx_configured.app, base_url=ORIGIN, client=('10.0.0.2', 1234)) as b_conf:
            res = b_conf.post('/api/v1/service-desk/security/test-alert', headers=ctx_configured.staff)
            assert res.status_code == 200
            assert res.json()['sent'] is True
            assert res.json()['status']['configured'] is True
            assert 'another-valid-secret-key-1234' not in res.text
            assert 'AKfycbTestAppEndPoint' not in res.text
            assert len(sent) == 1
    finally:
        ctx_unconfigured.services.close()
        ctx_unconfigured.db.close()
        ctx_configured.services.close()
        ctx_configured.db.close()
        asyncio.run(ctx_unconfigured.client_http.aclose())
        asyncio.run(ctx_configured.client_http.aclose())


def test_security_email_threat_source_defense_analysis(tmp_path):
    parsed = parse_rdap_ip_info({
        'name': 'APNIC-HK-NET',
        'country': 'HK',
        'cidr0_cidrs': [{'v4prefix': '1.2.3.0', 'length': 24}],
        'entities': [{'vcardArray': ['vcard', [['fn', {}, 'text', 'HKT Broadband Ltd']]]}],
    })
    assert parsed['org'] == 'HKT Broadband Ltd'
    assert parsed['cidr'] == '1.2.3.0/24'
    assert parsed['country'] == 'HK'
    assert '一般電訊商' in parsed['network_type']

    db, ops = _make_ops(tmp_path)
    try:
        clock = [3000.0]
        base_dt = datetime(2026, 12, 18, 1, 0, 0, tzinfo=HKT)
        wall_ms = [int(base_dt.astimezone(UTC).timestamp() * 1000)]

        analytics = VisitorAnalytics(ops, now=lambda: wall_ms[0])
        analytics.record_visit(
            principal=Principal('staff-1', 'cywong@twghfwfts.edu.hk', 'staff'),
            ip='8.8.8.8',
            user_agent='Mozilla/5.0 Chrome/131.0',
            payload=VisitInput(device_id='DEV-FEED1234', area='staff', host_name='OFFICE-PC-01'),
        )
        analytics.set_device_label('DEV-FEED1234', '接待處電腦')

        sec_log = SecurityAuditLog(ops, now_ms=lambda: wall_ms[0], flush_interval=0.0)
        sec_log.record(
            ip='8.8.8.8',
            rule='login_fail',
            method='POST',
            path='/api/v1/resident/access',
            cf_ray='8fabc123-HKG',
            cf_country='HK',
            user_agent='python-requests/2.32.0',
        )

        limiter = RateLimiter(now=lambda: clock[0], auth_fail_threshold=1, auth_lock_seconds=60.0)
        limiter.record_auth_failure('8.8.8.8')
        auto_defense = CloudflareAutoDefense(
            zone_id='zone-1',
            api_token='cf-token-ok',
            trigger_threshold=20,
            unique_ip_threshold=3,
            now=lambda: clock[0],
            now_ms=lambda: wall_ms[0],
        )
        auto_defense.record_incident('8.8.8.8')

        rdap_calls = []
        sent_emails = []
        rdap_mode = ['ok']

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url.startswith('https://rdap.org/ip/'):
                rdap_calls.append(url)
                if rdap_mode[0] == 'timeout':
                    raise httpx.ReadTimeout('rdap timed out', request=request)
                if rdap_mode[0] == 'error':
                    return httpx.Response(500, json={'error': 'server'})
                return httpx.Response(200, json={
                    'name': 'AMAZON-02',
                    'country': 'US',
                    'cidr0_cidrs': [{'v4prefix': '8.8.8.0', 'length': 24}],
                    'entities': [{'vcardArray': ['vcard', [['fn', {}, 'text', 'Amazon Web Services Inc']]]}],
                })
            sent_emails.append(json.loads(request.content.decode('utf-8')))
            return httpx.Response(200, json={'ok': True})

        notifier = SecurityEmailNotifier(
            webhook_url='https://script.google.com/macros/s/AKfycbTestEnrich123/exec',
            webhook_secret='super-secret-webhook-key-999',
            recipients='wongchunyuen1@gmail.com, cywong@twghfwfts.edu.hk',
            now=lambda: clock[0],
            now_ms=lambda: wall_ms[0],
            transport=httpx.MockTransport(handler),
            security_log=sec_log,
            visitor_analytics=analytics,
            auto_defense=auto_defense,
            rate_limiter=limiter,
            enable_rdap=True,
        )

        # 1. Enriched alert includes threat, source (RDAP + CF + cross-IP visitor), and defense status.
        ok = asyncio.run(
            notifier.send_alert(
                rule='login_fail',
                ip='8.8.8.8',
                method='POST',
                path='/api/v1/resident/access',
                forensics={
                    'cf_ray': '8fabc123-HKG',
                    'cf_country': 'HK',
                    'user_agent': 'python-requests/2.32.0',
                    'xff_chain': '8.8.8.8, 172.70.1.2',
                    'accept_language': 'zh-HK',
                },
            )
        )
        assert ok is True
        assert len(rdap_calls) == 1
        email1 = sent_emails[-1]
        assert '【鄰伴安全告警｜高】' in email1['subject']
        assert '8.8.8.8｜香港' in email1['subject']
        body1 = email1['body']
        for expected_fragment in (
            '【一、威脅研判：收到什麼威脅】',
            '【二、威脅來源分析：來源是哪裡】',
            '【三、現已啟動的防禦：系統做了什麼】',
            '【四、建議動作與取證入口】',
            'python-requests',
            '香港節點（HKG）',
            'Amazon Web Services Inc',
            '8.8.8.0/24',
            '疑似雲端伺服器／機房 IP',
            'DEV-FEED1234',
            '接待處電腦',
            'OFFICE-PC-01',
            '認證鎖定中',
            '1/20',
        ):
            assert expected_fragment in body1

        # 2. Second lookup for same IP hits RDAP cache (no additional RDAP call).
        assert asyncio.run(
            notifier.send_alert(rule='chat', ip='8.8.8.8', method='POST', path='/api/v1/resident/chat')
        ) is True
        assert len(rdap_calls) == 1

        # 3. Private/TEST-NET IPs and internal markers never hit rdap.org.
        for non_public_ip in ('10.0.0.9', '203.0.113.55', 'cloudflare-auto'):
            assert asyncio.run(
                notifier.send_alert(rule='auto_under_attack_off', ip=non_public_ip, method='PATCH', path='/settings')
            ) is True
        assert len(rdap_calls) == 1
        assert '已解除' in sent_emails[-1]['subject']

        # 4. RDAP 500 or timeout degrades gracefully without failing email delivery.
        rdap_mode[0] = 'error'
        assert asyncio.run(
            notifier.send_alert(rule='api_burst', ip='1.1.1.1', method='GET', path='/api/v1/resident/readiness')
        ) is True
        assert 'RDAP 即時查詢暫無資料或逾時' in sent_emails[-1]['body']

        rdap_mode[0] = 'timeout'
        assert asyncio.run(
            notifier.send_alert(rule='api_burst', ip='1.0.0.1', method='GET', path='/api/v1/resident/readiness')
        ) is True
        assert 'RDAP 即時查詢暫無資料或逾時' in sent_emails[-1]['body']

        # 5. Test alert uses the updated briefing preview format.
        assert asyncio.run(notifier.send_test_alert()) is True
        test_email = sent_emails[-1]
        assert test_email['subject'] == '【鄰伴安全測試】自動分析告警電郵連線正常'
        assert '【一、威脅研判：測試簡報預覽】' in test_email['body']
        assert '【三、現已啟動的防禦：目前系統防護現況】' in test_email['body']
    finally:
        db.close()
