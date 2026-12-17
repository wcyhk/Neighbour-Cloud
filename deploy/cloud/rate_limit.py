"""Per-IP API rate limiting and 90-day signed security incident forensics backed by Operations."""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from deploy.cloud.visitor_analytics import DATE_RE, HKT, RETENTION_DAYS, sanitize_text

SECURITY_DAY_NAMESPACE = 'security_rate_limit_day'
MAX_SECURITY_EVENTS_PER_DAY = 500
MAX_TRACKED_KEYS = 4096
MAX_AGG_CACHE = 512
FLUSH_INTERVAL_SECONDS = 15.0
AUTH_FAIL_WINDOW_SECONDS = 60.0
AUTH_FAIL_THRESHOLD = 25
AUTH_FAIL_LOCK_SECONDS = 60.0
FORBIDDEN_WINDOW_SECONDS = 60.0
FORBIDDEN_THRESHOLD = 15
EVIDENCE_FORMAT = 'neighbour-security-evidence-v1'
EVIDENCE_DOMAIN = b'neighbour-security-evidence-v1\0'
_CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


@dataclass(frozen=True)
class RateLimitRule:
    """Sliding-window request limit for an endpoint or API prefix."""

    name: str
    max_requests: int
    window_seconds: float
    method: str = '*'
    exact_paths: tuple[str, ...] = ()
    prefix: str = ''

    def matches(self, method: str, path: str) -> bool:
        if self.method != '*' and method.upper() != self.method:
            return False
        if self.exact_paths:
            return path in self.exact_paths
        if self.prefix:
            return path.startswith(self.prefix)
        return False


DEFAULT_RULES: tuple[RateLimitRule, ...] = (
    RateLimitRule('access', 60, 60.0, method='POST', exact_paths=('/api/v1/resident/access',)),
    RateLimitRule('chat', 45, 60.0, method='POST', exact_paths=('/api/v1/resident/chat',)),
    RateLimitRule('transcription', 40, 60.0, method='POST', exact_paths=('/api/v1/resident/transcription',)),
    RateLimitRule(
        'voice',
        60,
        60.0,
        method='POST',
        exact_paths=('/_audio/v1/audio/resident-stream', '/_audio/v1/audio/stream'),
    ),
    RateLimitRule('visit', 60, 60.0, method='POST', exact_paths=('/api/v1/resident/visit',)),
    RateLimitRule('api_burst', 240, 60.0, method='*', prefix='/api/v1/'),
    RateLimitRule('api_burst', 240, 60.0, method='*', prefix='/_audio/v1/'),
)


class RateLimiter:
    """Thread-safe in-memory sliding-window per-IP rate limiter and abuse detector."""

    def __init__(
        self,
        rules: tuple[RateLimitRule, ...] = DEFAULT_RULES,
        *,
        now=None,
        auth_fail_threshold: int = AUTH_FAIL_THRESHOLD,
        auth_fail_window: float = AUTH_FAIL_WINDOW_SECONDS,
        auth_lock_seconds: float = AUTH_FAIL_LOCK_SECONDS,
        forbidden_threshold: int = FORBIDDEN_THRESHOLD,
        forbidden_window: float = FORBIDDEN_WINDOW_SECONDS,
    ):
        self.rules = rules
        self.now = now or time.monotonic
        self.auth_fail_threshold = auth_fail_threshold
        self.auth_fail_window = auth_fail_window
        self.auth_lock_seconds = auth_lock_seconds
        self.forbidden_threshold = forbidden_threshold
        self.forbidden_window = forbidden_window
        self.lock = threading.RLock()
        self._windows: dict[tuple[str, str], deque[float]] = {}
        self._auth_failures: dict[str, deque[float]] = {}
        self._auth_locked_until: dict[str, float] = {}
        self._forbidden_hits: dict[str, deque[float]] = {}

    def matching_rules(self, method: str, path: str) -> list[RateLimitRule]:
        """Return all matching rules for method+path (specific rules first, then burst)."""
        if path == '/health':
            return []
        return [rule for rule in self.rules if rule.matches(method, path)]

    def _evict_if_needed(self, store: dict[Any, Any]) -> None:
        if len(store) < MAX_TRACKED_KEYS:
            return
        for old_key in list(store.keys())[: MAX_TRACKED_KEYS // 2]:
            store.pop(old_key, None)

    def _record_sliding_hit(self, store: dict[str, deque[float]], ip: str, window: float) -> int:
        stamp = float(self.now())
        client_ip = ip or 'unknown'
        bucket = store.get(client_ip)
        if bucket is None:
            self._evict_if_needed(store)
            bucket = deque()
            store[client_ip] = bucket
        cutoff = stamp - window
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        bucket.append(stamp)
        return len(bucket)

    def check(self, ip: str, method: str, path: str) -> tuple[bool, str, int]:
        """Check and record one request against all matching sliding-window rules."""
        rules = self.matching_rules(method, path)
        if not rules:
            return True, '', 0
        stamp = float(self.now())
        client_ip = ip or 'unknown'
        with self.lock:
            queues: list[tuple[RateLimitRule, deque[float]]] = []
            for rule in rules:
                key = (rule.name, client_ip)
                bucket = self._windows.get(key)
                if bucket is None:
                    self._evict_if_needed(self._windows)
                    bucket = deque()
                    self._windows[key] = bucket
                cutoff = stamp - rule.window_seconds
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if len(bucket) >= rule.max_requests:
                    oldest = bucket[0] if bucket else stamp
                    retry_after = max(1, math.ceil(rule.window_seconds - (stamp - oldest)))
                    return False, rule.name, retry_after
                queues.append((rule, bucket))
            for _rule, bucket in queues:
                bucket.append(stamp)
            return True, '', 0

    def is_auth_locked(self, ip: str) -> tuple[bool, int]:
        """Return whether ip is currently locked due to repeated 401 failures."""
        stamp = float(self.now())
        client_ip = ip or 'unknown'
        with self.lock:
            until = self._auth_locked_until.get(client_ip, 0.0)
            if until > stamp:
                return True, max(1, math.ceil(until - stamp))
            if client_ip in self._auth_locked_until:
                self._auth_locked_until.pop(client_ip, None)
            return False, 0

    def record_auth_failure(self, ip: str) -> bool:
        """Record a 401 auth failure and return True when the IP crosses into a new lock."""
        stamp = float(self.now())
        client_ip = ip or 'unknown'
        with self.lock:
            already_locked = self._auth_locked_until.get(client_ip, 0.0) > stamp
            count = self._record_sliding_hit(self._auth_failures, client_ip, self.auth_fail_window)
            if count >= self.auth_fail_threshold:
                self._auth_locked_until[client_ip] = stamp + self.auth_lock_seconds
                return not already_locked
            return False

    def record_forbidden(self, ip: str) -> bool:
        """Record a 403 host/origin rejection and return True once it reaches threshold."""
        with self.lock:
            count = self._record_sliding_hit(self._forbidden_hits, ip or 'unknown', self.forbidden_window)
            return count >= self.forbidden_threshold


class CloudflareAutoDefense:
    """Automatic Cloudflare Under Attack Mode escalation & timed relaxation controller."""

    def __init__(
        self,
        zone_id: str = '',
        api_token: str = '',
        *,
        trigger_threshold: int = 20,
        unique_ip_threshold: int = 3,
        window_seconds: float = 60.0,
        relax_seconds: float = 900.0,
        now=None,
        now_ms=None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.zone_id = str(zone_id or '').strip()
        self.api_token = str(api_token or '').strip()
        self.trigger_threshold = trigger_threshold
        self.unique_ip_threshold = unique_ip_threshold
        self.window_seconds = window_seconds
        self.relax_seconds = relax_seconds
        self.now = now or time.monotonic
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.transport = transport
        self.lock = threading.RLock()
        self._hits: deque[tuple[float, str]] = deque()
        self._under_attack_active = False
        self._escalating = False
        self._last_incident_mono = 0.0
        self._last_incident_ms = 0
        self._escalated_at_ms = 0

    @property
    def enabled(self) -> bool:
        return bool(self.zone_id and self.api_token)

    def record_incident(self, ip: str) -> Literal['escalate', '']:
        """Record a confirmed attack/limit event; return 'escalate' when crossing threshold."""
        stamp = float(self.now())
        wall_ms = int(self.now_ms())
        client_ip = ip or 'unknown'
        with self.lock:
            self._last_incident_mono = stamp
            self._last_incident_ms = wall_ms
            if not self.enabled:
                return ''
            cutoff = stamp - self.window_seconds
            while self._hits and self._hits[0][0] <= cutoff:
                self._hits.popleft()
            self._hits.append((stamp, client_ip))
            if self._under_attack_active or self._escalating:
                return ''
            unique_ips = {item_ip for _ts, item_ip in self._hits}
            if len(self._hits) >= self.trigger_threshold or len(unique_ips) >= self.unique_ip_threshold:
                self._escalating = True
                self._under_attack_active = True
                self._escalated_at_ms = wall_ms
                return 'escalate'
            return ''

    def should_relax(self) -> bool:
        """Return True when Under Attack Mode has been idle past relax_seconds."""
        stamp = float(self.now())
        with self.lock:
            return (
                self.enabled
                and self._under_attack_active
                and not self._escalating
                and self._last_incident_mono > 0.0
                and (stamp - self._last_incident_mono) >= self.relax_seconds
            )

    async def set_security_level(self, level: Literal['under_attack', 'medium']) -> bool:
        """Call Cloudflare Zone Settings API to set security_level without leaking token."""
        if not self.enabled:
            return False
        url = f'https://api.cloudflare.com/client/v4/zones/{self.zone_id}/settings/security_level'
        headers = {
            'Authorization': f'Bearer {self.api_token}',
            'Content-Type': 'application/json',
        }
        success = False
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                trust_env=False,
                timeout=8.0,
            ) as client:
                resp = await client.patch(url, headers=headers, json={'value': level})
                if resp.status_code == 200:
                    data = resp.json()
                    success = bool(isinstance(data, dict) and data.get('success'))
        except (httpx.HTTPError, ValueError, OSError):
            success = False

        with self.lock:
            if level == 'under_attack':
                self._escalating = False
                if not success:
                    self._under_attack_active = False
                    self._escalated_at_ms = 0
            elif level == 'medium' and success:
                self._under_attack_active = False
                self._escalated_at_ms = 0
        return success

    def status(self) -> dict[str, Any]:
        """Return non-secret status summary for the staff workbench."""
        with self.lock:
            return {
                'configured': self.enabled,
                'under_attack_active': self._under_attack_active,
                'escalated_at_utc': _format_utc_ms(self._escalated_at_ms) if self._escalated_at_ms else '',
                'last_incident_at_utc': _format_utc_ms(self._last_incident_ms) if self._last_incident_ms else '',
            }


_GAS_PREFIX = 'https://script.google.com/macros/s/'
_EMAIL_RE = re.compile(r'^[^@\s<>]{1,64}@[^@\s<>]{1,128}\.[^@\s<>]{2,32}$')
_RULE_LABELS = {
    'auto_under_attack_on': '已自動開啟 Cloudflare Under Attack Mode',
    'auto_under_attack_off': '已自動解除 Under Attack Mode（恢復一般防護）',
    'login_fail': '管理員口令猜測失敗（撞密碼嘗試）',
    'auth_fail': '連續無效憑證（401）鎖定',
    'host_origin_reject': '非法跨站／Host 腳本攻擊（403）',
    'access': '頻繁索取訪客通行（429）',
    'chat': '高頻對話請求（429）',
    'transcription': '高頻語音轉錄請求（429）',
    'voice': '高頻語音合成串流請求（429）',
    'visit': '高頻訪客統計寫入（429）',
    'api_burst': 'API 整體突發洪水（429）',
}


def _parse_recipients(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        candidates = re.split(r'[,;]', raw)
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        return ()
    seen: list[str] = []
    for item in candidates:
        addr = sanitize_text(str(item or ''), 160)
        if addr and _EMAIL_RE.fullmatch(addr) and addr not in seen:
            seen.append(addr)
    return tuple(seen)


class SecurityEmailNotifier:
    """Rate-limited HTTPS email alerts via Google Apps Script Web App (avoids SMTP ports)."""

    def __init__(
        self,
        webhook_url: str = '',
        webhook_secret: str = '',
        recipients: Any = '',
        *,
        cooldown_seconds: float = 900.0,
        window_seconds: float = 60.0,
        login_fail_threshold: int = 2,
        burst_threshold: int = 5,
        max_daily_emails: int = 40,
        now=None,
        now_ms=None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        clean_url = str(webhook_url or '').strip()
        self.webhook_url = (
            clean_url
            if (clean_url.startswith(_GAS_PREFIX) and len(clean_url) <= 512 and not any(c.isspace() for c in clean_url))
            else ''
        )
        clean_secret = str(webhook_secret or '').strip()
        self.webhook_secret = clean_secret if len(clean_secret) >= 16 else ''
        self.recipients = _parse_recipients(recipients)
        self.cooldown_seconds = cooldown_seconds
        self.window_seconds = window_seconds
        self.login_fail_threshold = login_fail_threshold
        self.burst_threshold = burst_threshold
        self.max_daily_emails = max_daily_emails
        self.now = now or time.monotonic
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.transport = transport
        self.lock = threading.RLock()
        self._hits: dict[str, deque[float]] = {}
        self._cooldown_until: dict[str, float] = {}
        self._day_key = ''
        self._sent_today = 0
        self._last_sent_ms = 0

    @property
    def enabled(self) -> bool:
        return bool(self.webhook_url and self.webhook_secret and self.recipients)

    def _sync_day(self, wall_ms: int) -> None:
        day = datetime.fromtimestamp(wall_ms / 1000, tz=UTC).astimezone(HKT).date().isoformat()
        if self._day_key != day:
            self._day_key = day
            self._sent_today = 0

    def _channel_for_rule(self, rule: str) -> tuple[str, int] | None:
        if rule == 'auto_under_attack_on':
            return 'auto_defense:on', 1
        if rule == 'auto_under_attack_off':
            return 'auto_defense:off', 1
        if rule == 'login_fail':
            return 'login_fail', self.login_fail_threshold
        if rule in _RULE_LABELS:
            return 'abuse_burst', self.burst_threshold
        return None

    def should_notify(self, rule: str, ip: str = '') -> bool:
        """Check threshold, per-channel cooldown, and daily quota before sending."""
        _ = ip
        mapped = self._channel_for_rule(rule)
        if mapped is None or not self.enabled:
            return False
        channel, threshold = mapped
        stamp = float(self.now())
        wall_ms = int(self.now_ms())
        with self.lock:
            self._sync_day(wall_ms)
            if self._sent_today >= self.max_daily_emails:
                return False
            if stamp < self._cooldown_until.get(channel, 0.0):
                return False
            bucket = self._hits.setdefault(channel, deque())
            cutoff = stamp - self.window_seconds
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            bucket.append(stamp)
            if len(bucket) < threshold:
                return False
            bucket.clear()
            self._cooldown_until[channel] = stamp + self.cooldown_seconds
            self._sent_today += 1
            self._last_sent_ms = wall_ms
            return True

    async def _post_webhook(self, *, subject: str, body: str) -> bool:
        if not self.enabled:
            return False
        payload = {
            'secret': self.webhook_secret,
            'to': ','.join(self.recipients),
            'subject': subject,
            'body': body,
        }
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                follow_redirects=True,
                trust_env=False,
                timeout=10.0,
            ) as client:
                resp = await client.post(self.webhook_url, json=payload)
                if resp.status_code != 200:
                    return False
                data = resp.json()
                return bool(isinstance(data, dict) and data.get('ok') is True)
        except (httpx.HTTPError, ValueError, OSError):
            return False

    async def send_alert(
        self,
        *,
        rule: str,
        ip: str,
        method: str,
        path: str,
        forensics: dict[str, str] | None = None,
        summary_note: str = '',
    ) -> bool:
        """Send a formatted Traditional Chinese security alert email via Apps Script."""
        if not self.enabled:
            return False
        wall_ms = int(self.now_ms())
        utc_iso = _format_utc_ms(wall_ms)
        hkt_str = datetime.fromtimestamp(wall_ms / 1000, tz=UTC).astimezone(HKT).strftime('%Y-%m-%d %H:%M:%S')
        meta = forensics or {}
        rule_label = _RULE_LABELS.get(rule, sanitize_text(rule, 40) or '異常安全事件')
        clean_ip = sanitize_text(ip or 'unknown', 64) or 'unknown'
        subject = f'【鄰伴安全告警】{rule_label}（{clean_ip}）'
        lines = [
            f'事件類型：{rule_label}（{rule}）',
            f'時間（香港）：{hkt_str}',
            f'時間（UTC）：{utc_iso}',
            f'來源 IP：{clean_ip}',
            f'目標請求：{sanitize_text(method, 12).upper()} {sanitize_text(path, 160)}',
            f"CF-Ray：{sanitize_text(meta.get('cf_ray', ''), 48) or '—'}（地區：{sanitize_text(meta.get('cf_country', ''), 8) or '—'}）",
            f"XFF 代理鏈：{sanitize_text(meta.get('xff_chain', ''), 160) or '—'}",
            f"User-Agent：{sanitize_text(meta.get('user_agent', ''), 160) or '—'}",
        ]
        if summary_note:
            lines.append(f'備註：{sanitize_text(summary_note, 200)}')
        lines.extend([
            '',
            '管理工作台查看與匯出防竄改取證包：',
            'https://neighbour.wcy.hk/cloud/admin#panel-usage',
        ])
        return await self._post_webhook(subject=subject, body='\n'.join(lines))

    async def send_test_alert(self) -> bool:
        """Send an on-demand staff verification email without triggering incident cooldown."""
        if not self.enabled:
            return False
        wall_ms = int(self.now_ms())
        with self.lock:
            self._sync_day(wall_ms)
            if self._sent_today >= self.max_daily_emails:
                return False
            self._sent_today += 1
            self._last_sent_ms = wall_ms
        hkt_str = datetime.fromtimestamp(wall_ms / 1000, tz=UTC).astimezone(HKT).strftime('%Y-%m-%d %H:%M:%S')
        utc_iso = _format_utc_ms(wall_ms)
        subject = '【鄰伴安全測試】自動電郵告警連線正常'
        body = '\n'.join([
            '這是一封由鄰伴智慧社區平台主動寄出的測試安全告警電郵。',
            f'時間（香港）：{hkt_str}',
            f'時間（UTC）：{utc_iso}',
            '',
            '當偵測到管理員口令猜測失敗、高頻限流異常，或自動啟動 Cloudflare Under Attack Mode 時，系統會主動寄信至此信箱。',
            'https://neighbour.wcy.hk/cloud/admin#panel-usage',
        ])
        return await self._post_webhook(subject=subject, body=body)

    def status(self) -> dict[str, Any]:
        """Return non-secret alert status for the staff workbench."""
        wall_ms = int(self.now_ms())
        with self.lock:
            self._sync_day(wall_ms)
            return {
                'configured': self.enabled,
                'recipients_count': len(self.recipients),
                'sent_today': self._sent_today,
                'last_sent_at_utc': _format_utc_ms(self._last_sent_ms) if self._last_sent_ms else '',
            }


def _format_utc_ms(stamp_ms: int) -> str:
    return datetime.fromtimestamp(stamp_ms / 1000, tz=UTC).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _canonical_json(value: Any) -> bytes:
    import json

    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def verify_evidence_bundle(bundle: dict[str, Any], evidence_key: bytes) -> bool:
    """Verify payload SHA-256 and server HMAC-SHA256 signature on an exported forensic bundle."""
    if not isinstance(bundle, dict) or not isinstance(evidence_key, (bytes, bytearray)):
        return False
    if bundle.get('format') != EVIDENCE_FORMAT:
        return False
    payload = bundle.get('payload')
    payload_sha = bundle.get('payload_sha256')
    signature = bundle.get('server_hmac_sha256')
    if not isinstance(payload, dict) or not isinstance(payload_sha, str) or not isinstance(signature, str):
        return False
    canonical = _canonical_json(payload)
    if hashlib.sha256(canonical).hexdigest() != payload_sha:
        return False
    expected = hmac.new(bytes(evidence_key), EVIDENCE_DOMAIN + canonical, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _csv_safe_cell(value: Any) -> str:
    text = str(value if value is not None else '')
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return "'" + text
    return text


def format_evidence_csv(bundle: dict[str, Any]) -> str:
    """Format an exported forensic evidence bundle as UTF-8-BOM CSV with formula neutralization."""
    payload = bundle.get('payload') if isinstance(bundle.get('payload'), dict) else {}
    events = payload.get('events') if isinstance(payload.get('events'), list) else []
    correlated = (
        payload.get('correlated_visitors_by_ip')
        if isinstance(payload.get('correlated_visitors_by_ip'), dict)
        else {}
    )
    buf = io.StringIO()
    buf.write('\ufeff')
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow([
        'evidence_format',
        'generated_at_utc',
        'generated_at_hkt',
        'origin',
        'payload_sha256',
        'server_hmac_sha256',
    ])
    writer.writerow([
        _csv_safe_cell(bundle.get('format', '')),
        _csv_safe_cell(payload.get('generated_at_utc', '')),
        _csv_safe_cell(payload.get('generated_at_hkt', '')),
        _csv_safe_cell(payload.get('origin', '')),
        _csv_safe_cell(bundle.get('payload_sha256', '')),
        _csv_safe_cell(bundle.get('server_hmac_sha256', '')),
    ])
    writer.writerow([])
    writer.writerow([
        'incident_id',
        'first_at_utc',
        'last_at_utc',
        'at_hkt',
        'ip',
        'rule',
        'method',
        'path',
        'blocked_count',
        'cf_ray',
        'cf_country',
        'xff_chain',
        'host',
        'origin',
        'sec_ch_ua_platform',
        'sec_ch_ua_model',
        'accept_language',
        'user_agent',
        'correlated_visitors',
    ])
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ip = str(ev.get('ip') or '')
        linked = correlated.get(ip) or []
        linked_text = ' | '.join(
            f"{v.get('at_hkt', '')} {v.get('actor', '')} {v.get('display_name', '')} ({v.get('device_summary', '')})"
            for v in linked
            if isinstance(v, dict)
        )
        writer.writerow([
            _csv_safe_cell(ev.get('incident_id', '')),
            _csv_safe_cell(ev.get('first_at_utc', ev.get('at_utc', ''))),
            _csv_safe_cell(ev.get('last_at_utc', ev.get('at_utc', ''))),
            _csv_safe_cell(ev.get('at_hkt', '')),
            _csv_safe_cell(ip),
            _csv_safe_cell(ev.get('rule', '')),
            _csv_safe_cell(ev.get('method', '')),
            _csv_safe_cell(ev.get('path', '')),
            _csv_safe_cell(ev.get('blocked_count', 1)),
            _csv_safe_cell(ev.get('cf_ray', '')),
            _csv_safe_cell(ev.get('cf_country', '')),
            _csv_safe_cell(ev.get('xff_chain', '')),
            _csv_safe_cell(ev.get('host', '')),
            _csv_safe_cell(ev.get('origin', '')),
            _csv_safe_cell(ev.get('sec_ch_ua_platform', '')),
            _csv_safe_cell(ev.get('sec_ch_ua_model', '')),
            _csv_safe_cell(ev.get('accept_language', '')),
            _csv_safe_cell(ev.get('user_agent', '')),
            _csv_safe_cell(linked_text),
        ])
    return buf.getvalue()


class SecurityAuditLog:
    """90-day aggregated rate-limit & abuse forensics stored in Operations."""

    def __init__(self, operations, *, now_ms=None, flush_interval: float = FLUSH_INTERVAL_SECONDS):
        if operations is None:
            raise ValueError('explicit_operations_store_required')
        self.operations = operations
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.flush_interval_ms = int(max(0.0, flush_interval) * 1000)
        self.lock = threading.RLock()
        self._agg: dict[tuple[str, str, str, int], dict[str, Any]] = {}
        self._last_flushed_ms: dict[tuple[str, str, str, int], int] = {}
        self._last_pruned_date = ''

    def _hkt_dt(self, stamp_ms: int) -> datetime:
        return datetime.fromtimestamp(stamp_ms / 1000, tz=UTC).astimezone(HKT)

    def _cutoff_date(self, stamp_ms: int) -> str:
        today = self._hkt_dt(stamp_ms).date()
        return (today - timedelta(days=RETENTION_DAYS - 1)).isoformat()

    def prune_expired(self, stamp_ms: int | None = None) -> int:
        stamp = self.now_ms() if stamp_ms is None else stamp_ms
        cutoff = self._cutoff_date(stamp)
        removed = 0
        with self.lock:
            for key, _bucket in self.operations.items(SECURITY_DAY_NAMESPACE):
                if not DATE_RE.fullmatch(key) or key < cutoff:
                    self.operations.delete(SECURITY_DAY_NAMESPACE, key)
                    removed += 1
        return removed

    def record(
        self,
        *,
        ip: str,
        rule: str,
        method: str,
        path: str,
        user_agent: str = '',
        cf_ray: str = '',
        cf_country: str = '',
        xff_chain: str = '',
        accept_language: str = '',
        sec_ch_ua_platform: str = '',
        sec_ch_ua_model: str = '',
        host: str = '',
        origin: str = '',
    ) -> dict[str, Any]:
        """Aggregate blocked/abusive requests per (ip, rule, path, minute) and flush safely."""
        stamp = int(self.now_ms())
        utc_iso = _format_utc_ms(stamp)
        hkt_dt = self._hkt_dt(stamp)
        day_key = hkt_dt.date().isoformat()
        minute_bucket = stamp // 60000
        clean_ip = sanitize_text(ip or 'unknown', 64) or 'unknown'
        clean_rule = sanitize_text(rule or 'unknown', 32) or 'unknown'
        clean_method = sanitize_text(method or 'GET', 12).upper()
        clean_path = sanitize_text(path or '/', 160)
        clean_ua = sanitize_text(user_agent, 160)
        clean_ray = sanitize_text(cf_ray, 48)
        clean_country = sanitize_text(cf_country, 8).upper()
        clean_xff = sanitize_text(xff_chain, 160)
        clean_lang = sanitize_text(accept_language, 64)
        clean_plat = sanitize_text(sec_ch_ua_platform, 32).strip('"')
        clean_model = sanitize_text(sec_ch_ua_model, 64).strip('"')
        clean_host = sanitize_text(host, 80)
        clean_origin = sanitize_text(origin, 120)
        agg_key = (clean_ip, clean_rule, clean_path, minute_bucket)

        with self.lock:
            if len(self._agg) >= MAX_AGG_CACHE:
                for old_key in list(self._agg.keys())[: MAX_AGG_CACHE // 2]:
                    self._agg.pop(old_key, None)
                    self._last_flushed_ms.pop(old_key, None)

            entry = self._agg.get(agg_key)
            first_seen = entry is None
            if first_seen:
                entry = {
                    'incident_id': f'{minute_bucket}:{clean_ip}:{clean_rule}:{clean_path}',
                    'at_ms': stamp,
                    'last_at_ms': stamp,
                    'at_hkt': hkt_dt.strftime('%Y-%m-%d %H:%M:%S'),
                    'at_utc': utc_iso,
                    'first_at_utc': utc_iso,
                    'last_at_utc': utc_iso,
                    'ip': clean_ip,
                    'rule': clean_rule,
                    'method': clean_method,
                    'path': clean_path,
                    'blocked_count': 1,
                    'user_agent': clean_ua,
                    'cf_ray': clean_ray,
                    'cf_country': clean_country,
                    'xff_chain': clean_xff,
                    'accept_language': clean_lang,
                    'sec_ch_ua_platform': clean_plat,
                    'sec_ch_ua_model': clean_model,
                    'host': clean_host,
                    'origin': clean_origin,
                }
                self._agg[agg_key] = entry
            else:
                entry['blocked_count'] += 1
                entry['last_at_ms'] = stamp
                entry['last_at_utc'] = utc_iso
                entry['at_utc'] = utc_iso
                entry['at_hkt'] = hkt_dt.strftime('%Y-%m-%d %H:%M:%S')
                for field, val in (
                    ('cf_ray', clean_ray),
                    ('cf_country', clean_country),
                    ('xff_chain', clean_xff),
                    ('user_agent', clean_ua),
                    ('accept_language', clean_lang),
                    ('sec_ch_ua_platform', clean_plat),
                    ('sec_ch_ua_model', clean_model),
                    ('host', clean_host),
                    ('origin', clean_origin),
                ):
                    if not entry.get(field) and val:
                        entry[field] = val

            last_flush = self._last_flushed_ms.get(agg_key, 0)
            should_flush = first_seen or (stamp - last_flush >= self.flush_interval_ms)
            if should_flush:
                bucket = self.operations.get(SECURITY_DAY_NAMESPACE, day_key, {'date': day_key, 'events': []})
                events = list(bucket.get('events') or []) if isinstance(bucket, dict) else []
                iid = entry['incident_id']
                replaced = False
                for idx in range(len(events) - 1, -1, -1):
                    if isinstance(events[idx], dict) and events[idx].get('incident_id') == iid:
                        events[idx] = dict(entry)
                        replaced = True
                        break
                if not replaced:
                    events.append(dict(entry))
                    if len(events) > MAX_SECURITY_EVENTS_PER_DAY:
                        events = events[-MAX_SECURITY_EVENTS_PER_DAY:]
                self.operations.put(SECURITY_DAY_NAMESPACE, day_key, {'date': day_key, 'events': events})
                self._last_flushed_ms[agg_key] = stamp
                if self._last_pruned_date != day_key:
                    self.prune_expired(stamp)
                    self._last_pruned_date = day_key

            return {'flushed': should_flush, 'blocked_count': entry['blocked_count']}

    def query(self, *, days: int = 7, limit: int = 100) -> dict[str, Any]:
        """Return aggregated security incident summary and recent events within 90 days."""
        if not 1 <= days <= RETENTION_DAYS:
            raise ValueError('invalid_days')
        if not 1 <= limit <= 200:
            raise ValueError('invalid_limit')
        stamp = int(self.now_ms())
        today = self._hkt_dt(stamp).date()
        cutoff = self._cutoff_date(stamp)
        target_dates = [(today - timedelta(days=offset)).isoformat() for offset in range(days)]

        with self.lock:
            available_dates = sorted(
                (key for key, _ in self.operations.items(SECURITY_DAY_NAMESPACE) if DATE_RE.fullmatch(key) and key >= cutoff),
                reverse=True,
            )
            all_events: list[dict[str, Any]] = []
            for day in target_dates:
                bucket = self.operations.get(SECURITY_DAY_NAMESPACE, day)
                if isinstance(bucket, dict) and isinstance(bucket.get('events'), list):
                    for ev in bucket['events']:
                        if isinstance(ev, dict):
                            all_events.append(dict(ev))

        all_events.sort(key=lambda item: int(item.get('last_at_ms') or item.get('at_ms') or 0), reverse=True)
        ip_stats: dict[str, dict[str, Any]] = {}
        by_rule: dict[str, int] = {}
        total_blocked = 0
        for ev in all_events:
            cnt = int(ev.get('blocked_count') or 1)
            total_blocked += cnt
            rule = str(ev.get('rule') or 'unknown')
            by_rule[rule] = by_rule.get(rule, 0) + cnt
            ip = str(ev.get('ip') or 'unknown')
            stat = ip_stats.setdefault(ip, {'ip': ip, 'blocked_requests': 0, 'incidents': 0})
            stat['blocked_requests'] += cnt
            stat['incidents'] += 1

        top_ips = sorted(ip_stats.values(), key=lambda x: x['blocked_requests'], reverse=True)[:10]
        return {
            'retention_days': RETENTION_DAYS,
            'available_dates': available_dates,
            'summary': {
                'total_incidents': len(all_events),
                'total_blocked_requests': total_blocked,
                'unique_ips': len(ip_stats),
                'top_ips': top_ips,
                'by_rule': by_rule,
            },
            'events': all_events[:limit],
        }

    def build_evidence_bundle(
        self,
        *,
        days: int = 7,
        limit: int = 200,
        visitor_analytics=None,
        origin: str = '',
    ) -> dict[str, Any]:
        """Build a signed tamper-evident forensic bundle with cross-IP visitor correlation."""
        report = self.query(days=days, limit=limit)
        stamp = int(self.now_ms())
        hkt_dt = self._hkt_dt(stamp)
        events = report['events']
        incident_ips = {str(ev.get('ip') or '') for ev in events if ev.get('ip') and ev.get('ip') != 'unknown'}

        correlated: dict[str, list[dict[str, Any]]] = {}
        if visitor_analytics is not None and incident_ips:
            vis = visitor_analytics.query(days=days, limit=500)
            for v in vis.get('events') or []:
                if not isinstance(v, dict):
                    continue
                vip = str(v.get('ip') or '')
                if vip in incident_ips:
                    correlated.setdefault(vip, []).append({
                        'at_hkt': v.get('at_hkt', ''),
                        'role': v.get('role', ''),
                        'actor': v.get('actor', ''),
                        'client_channel': v.get('client_channel', ''),
                        'device_id': v.get('device_id', ''),
                        'display_name': v.get('display_name', ''),
                        'host_name': v.get('host_name', ''),
                        'device_summary': v.get('device_summary', ''),
                    })

        payload = {
            'generated_at_ms': stamp,
            'generated_at_utc': _format_utc_ms(stamp),
            'generated_at_hkt': hkt_dt.strftime('%Y-%m-%d %H:%M:%S'),
            'origin': origin,
            'days': days,
            'retention_days': report['retention_days'],
            'summary': report['summary'],
            'events': events,
            'correlated_visitors_by_ip': correlated,
        }
        canonical = _canonical_json(payload)
        payload_sha = hashlib.sha256(canonical).hexdigest()
        key = getattr(self.operations, 'evidence_key', None)
        signature = (
            hmac.new(bytes(key), EVIDENCE_DOMAIN + canonical, hashlib.sha256).hexdigest()
            if isinstance(key, (bytes, bytearray))
            else ''
        )
        return {
            'format': EVIDENCE_FORMAT,
            'payload_sha256': payload_sha,
            'server_hmac_sha256': signature,
            'payload': payload,
        }


def security_router(
    security_log: SecurityAuditLog,
    require_staff,
    *,
    visitor_analytics=None,
    origin: str = '',
    auto_defense: CloudflareAutoDefense | None = None,
    email_notifier: SecurityEmailNotifier | None = None,
) -> APIRouter:
    """Staff-only endpoints for rate-limit, forensic export, and email alert testing."""
    router = APIRouter()

    @router.get('/api/v1/service-desk/security/rate-limits')
    async def list_rate_limits(
        days: int = Query(default=7, ge=1, le=RETENTION_DAYS),
        limit: int = Query(default=100, ge=1, le=200),
    ):
        require_staff()
        try:
            report = await run_in_threadpool(security_log.query, days=days, limit=limit)
        except ValueError:
            raise HTTPException(422, '請選擇有效的安全紀錄查詢範圍。') from None
        report['auto_defense'] = (
            auto_defense.status()
            if auto_defense is not None
            else {'configured': False, 'under_attack_active': False, 'escalated_at_utc': '', 'last_incident_at_utc': ''}
        )
        report['email_alert'] = (
            email_notifier.status()
            if email_notifier is not None
            else {'configured': False, 'recipients_count': 0, 'sent_today': 0, 'last_sent_at_utc': ''}
        )
        return report

    @router.post('/api/v1/service-desk/security/test-alert')
    async def send_test_security_alert():
        require_staff()
        if email_notifier is None or not email_notifier.enabled:
            raise HTTPException(503, '尚未完成安全告警電郵設定。')
        ok = await email_notifier.send_test_alert()
        if not ok:
            raise HTTPException(502, '告警電郵測試寄送失敗，請檢查 Google Apps Script 連線。')
        return {'sent': True, 'status': email_notifier.status()}

    @router.get('/api/v1/service-desk/security/evidence.json')
    async def export_evidence_json(
        days: int = Query(default=7, ge=1, le=RETENTION_DAYS),
        limit: int = Query(default=200, ge=1, le=200),
    ):
        require_staff()
        try:
            bundle = await run_in_threadpool(
                security_log.build_evidence_bundle,
                days=days,
                limit=limit,
                visitor_analytics=visitor_analytics,
                origin=origin,
            )
        except ValueError:
            raise HTTPException(422, '請選擇有效的取證查詢範圍。') from None
        return JSONResponse(
            bundle,
            headers={
                'Cache-Control': 'no-store',
                'Content-Disposition': 'attachment; filename="neighbour-security-evidence.json"',
            },
        )

    @router.get('/api/v1/service-desk/security/evidence.csv')
    async def export_evidence_csv(
        days: int = Query(default=7, ge=1, le=RETENTION_DAYS),
        limit: int = Query(default=200, ge=1, le=200),
    ):
        require_staff()
        try:
            bundle = await run_in_threadpool(
                security_log.build_evidence_bundle,
                days=days,
                limit=limit,
                visitor_analytics=visitor_analytics,
                origin=origin,
            )
        except ValueError:
            raise HTTPException(422, '請選擇有效的取證查詢範圍。') from None
        csv_text = format_evidence_csv(bundle)
        return Response(
            content=csv_text.encode('utf-8'),
            media_type='text/csv; charset=utf-8',
            headers={
                'Cache-Control': 'no-store',
                'Content-Disposition': 'attachment; filename="neighbour-security-evidence.csv"',
            },
        )

    return router
