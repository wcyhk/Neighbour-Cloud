"""Visitor traffic analytics and staff device-labeling backed by existing Operations."""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

RETENTION_DAYS = 90
DAY_NAMESPACE = 'visitor_traffic_day'
LABELS_NAMESPACE = 'visitor_devices'
LABELS_KEY = 'labels'
MAX_EVENTS_PER_DAY = 2000
MAX_DEVICE_LABELS = 500
MAX_SEEN_CACHE = 1024
HKT = timezone(timedelta(hours=8))
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
DEVICE_ID_RE = re.compile(r'^DEV-[A-F0-9]{4,12}$')

# Common iPhone logical CSS viewport + DPR signatures -> model reference.
# Apple intentionally hides the exact hardware string from browsers, so this
# provides an accurate best-effort reference without overclaiming certainty.
IPHONE_SCREEN_MODELS: dict[tuple[int, int, int], str] = {
    (402, 874, 3): 'iPhone 16 Pro / 17 Pro',
    (440, 956, 3): 'iPhone 16 Pro Max / 17 Pro Max',
    (393, 852, 3): 'iPhone 14 Pro / 15 / 15 Pro / 16',
    (430, 932, 3): 'iPhone 14 Pro Max / 15 Plus / 15 Pro Max / 16 Plus',
    (390, 844, 3): 'iPhone 12 / 13 / 14 / 16e',
    (428, 926, 3): 'iPhone 12 Pro Max / 13 Pro Max / 14 Plus',
    (375, 812, 3): 'iPhone X / XS / 11 Pro / 12 mini / 13 mini',
    (414, 896, 2): 'iPhone XR / 11',
    (414, 896, 3): 'iPhone XS Max / 11 Pro Max',
    (375, 667, 2): 'iPhone SE (2/3代) / 8',
    (320, 568, 2): 'iPhone SE (1代)',
}


def sanitize_text(value: Any, max_len: int = 80) -> str:
    if not isinstance(value, str):
        return ''
    cleaned = ''.join(ch for ch in value if 32 <= ord(ch) != 127)
    return re.sub(r'\s+', ' ', cleaned).strip()[:max_len]


_INTERNAL_V4 = (
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.168.0.0/16'),
)
_INTERNAL_V6 = (
    ipaddress.ip_network('::/128'),
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
)


def _is_proxy_or_internal_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    nets = _INTERNAL_V4 if isinstance(addr, ipaddress.IPv4Address) else _INTERNAL_V6
    return any(addr in net for net in nets)


def _parse_ip_candidate(raw: str) -> str | None:
    candidate = raw.strip().strip('"').strip("'")
    if not candidate:
        return None
    if candidate.startswith('['):
        end = candidate.find(']')
        if end != -1:
            candidate = candidate[1:end]
    elif candidate.count(':') == 1 and '.' in candidate:
        candidate = candidate.split(':', 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _read_header(headers: Mapping[str, str] | Callable[[str], str], name: str) -> str:
    if callable(headers):
        return headers(name) or ''
    val = headers.get(name)
    if val:
        return val
    target = name.casefold()
    for key, item in headers.items():
        if isinstance(key, str) and key.casefold() == target:
            return item or ''
    return ''


def extract_client_ip_from_headers(
    headers: Mapping[str, str] | Callable[[str], str],
    client_host: str = '',
    *,
    trust_cf_headers: bool | None = None,
) -> str:
    peer = _parse_ip_candidate(str(client_host or ''))
    if peer is not None and not _is_proxy_or_internal_ip(peer):
        # Direct public peer connection without a reverse proxy: never trust forwarding headers.
        return peer

    use_cf = (
        os.environ.get('NEIGHBOUR_TRUST_CF_HEADERS') == '1'
        if trust_cf_headers is None
        else bool(trust_cf_headers)
    )
    if use_cf:
        cf_ip = _parse_ip_candidate(_read_header(headers, 'cf-connecting-ip'))
        if cf_ip is not None:
            return cf_ip

    true_client = _parse_ip_candidate(_read_header(headers, 'true-client-ip'))
    if true_client is not None:
        return true_client

    xff = _read_header(headers, 'x-forwarded-for')
    if xff:
        parsed_chain = [
            parsed
            for part in xff.split(',')
            if (parsed := _parse_ip_candidate(part)) is not None
        ]
        # Walk right-to-left so client-spoofed leftmost entries are ignored in favour of proxy-appended IP.
        for candidate in reversed(parsed_chain):
            if not _is_proxy_or_internal_ip(candidate):
                return candidate
        if parsed_chain:
            return parsed_chain[-1]

    if peer is not None:
        return peer
    return 'unknown'


def extract_client_ip(request: Request, *, trust_cf_headers: bool | None = None) -> str:
    headers = request.headers
    client_host = str(getattr(getattr(request, 'client', None), 'host', '') or '')
    return extract_client_ip_from_headers(headers.get, client_host, trust_cf_headers=trust_cf_headers)


def _detect_browser(ua: str) -> str:
    low = ua.casefold()
    if 'micromessenger' in low:
        return 'WeChat'
    if ' line/' in low:
        return 'LINE'
    if 'edg/' in low or 'edgios/' in low or 'edga/' in low:
        return 'Edge'
    if 'opr/' in low or 'opera' in low:
        return 'Opera'
    if 'firefox/' in low or 'fxios/' in low:
        return 'Firefox'
    if 'crios/' in low or 'chrome/' in low:
        return 'Chrome'
    if 'safari/' in low:
        return 'Safari'
    if 'headlesschrome' in low:
        return 'Headless Chrome'
    return '其他'


def _detect_os(ua: str, platform_hint: str, platform_version: str) -> tuple[str, str, str]:
    low = ua.casefold()
    p_low = platform_hint.casefold()
    if 'iphone' in low or 'ipod' in low:
        m = re.search(r'OS (\d+(?:[._]\d+)?)', ua)
        ver = f"iOS {m.group(1).replace('_', '.')}" if m else 'iOS'
        return 'iPhone', ver, '手機'
    if 'ipad' in low:
        m = re.search(r'OS (\d+(?:[._]\d+)?)', ua)
        ver = f"iPadOS {m.group(1).replace('_', '.')}" if m else 'iPadOS'
        return 'iPad', ver, '平板'
    if 'android' in low or p_low == 'android':
        m = re.search(r'Android (\d+(?:\.\d+)?)', ua, re.IGNORECASE)
        ver_num = m.group(1) if m else platform_version.split('.', 1)[0]
        ver = f'Android {ver_num}'.strip() if ver_num else 'Android'
        device_type = '平板' if ('tablet' in low or ('android' in low and 'mobile' not in low)) else '手機'
        return 'Android', ver, device_type
    if 'windows' in low or p_low == 'windows':
        return 'Windows', 'Windows', '電腦'
    if 'cros' in low or 'chrome os' in p_low:
        return 'ChromeOS', 'ChromeOS', '電腦'
    if 'macintosh' in low or 'mac os' in low or p_low == 'macos':
        return 'macOS', 'macOS', '電腦'
    if 'linux' in low or p_low == 'linux':
        return 'Linux', 'Linux', '電腦'
    return '其他', '未知系統', '其他'


def parse_device_info(
    user_agent: str,
    *,
    model_hint: str = '',
    platform_hint: str = '',
    platform_version: str = '',
    screen_width: int | None = None,
    screen_height: int | None = None,
    dpr: float | None = None,
) -> dict[str, str]:
    ua = sanitize_text(user_agent, 320)
    clean_model = sanitize_text(model_hint, 64).strip('"')
    clean_platform = sanitize_text(platform_hint, 32).strip('"')
    clean_pver = sanitize_text(platform_version, 32).strip('"')
    os_family, os_label, device_type = _detect_os(ua, clean_platform, clean_pver)
    browser = _detect_browser(ua)

    screen_text = ''
    if screen_width and screen_height:
        dpr_text = f'@{dpr:g}x' if dpr else ''
        screen_text = f'{screen_width}×{screen_height}{dpr_text}'

    model_guess = ''
    confidence = 'basic'
    if clean_model and os_family in ('Android', 'Windows', 'Linux', 'ChromeOS', '其他'):
        model_guess = clean_model
        confidence = 'reported'
        summary = f'{os_label} · {clean_model} · {browser}'
    elif os_family == 'iPhone':
        if screen_width and screen_height and dpr:
            short_side = min(screen_width, screen_height)
            long_side = max(screen_width, screen_height)
            key = (short_side, long_side, round(dpr))
            inferred = IPHONE_SCREEN_MODELS.get(key)
            if inferred:
                model_guess = inferred
                confidence = 'inferred'
                summary = f'iPhone · {os_label} · {browser}（推算參考：{inferred}，{screen_text}）'
            else:
                confidence = 'screen_only'
                summary = f'iPhone · {os_label} · {browser}（{screen_text}）'
        else:
            summary = f'iPhone · {os_label} · {browser}'
    elif os_family == 'iPad':
        summary = f'iPad · {os_label} · {browser}' + (f'（{screen_text}）' if screen_text else '')
    else:
        summary = f'{os_label} · {browser}' + (f'（{screen_text}）' if screen_text else '')

    return {
        'device_type': device_type,
        'os': os_label,
        'browser': browser,
        'model_guess': model_guess,
        'model_confidence': confidence,
        'device_summary': sanitize_text(summary, 140),
    }


class VisitInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    device_id: str | None = Field(default=None, max_length=24)
    area: Literal['resident', 'staff', 'led'] = 'resident'
    client_channel: Literal['web', 'windows_installer'] = 'web'
    host_name: str = Field(default='', max_length=64)
    screen_width: int | None = Field(default=None, ge=1, le=16384)
    screen_height: int | None = Field(default=None, ge=1, le=16384)
    dpr: float | None = Field(default=None, ge=0.5, le=8.0)
    model_hint: str = Field(default='', max_length=64)
    platform_hint: str = Field(default='', max_length=32)
    platform_version: str = Field(default='', max_length=32)


class DeviceLabelInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    label: str = Field(default='', max_length=40)


class VisitorAnalytics:
    """Thread-safe 90-day visitor traffic store built on existing Operations."""

    def __init__(self, operations, *, now=None):
        if operations is None:
            raise ValueError('explicit_operations_store_required')
        self.operations = operations
        self.now = now or (lambda: int(time.time() * 1000))
        self.lock = threading.RLock()
        self._seen_sessions: dict[tuple[str, str, str, str], int] = {}
        self._last_pruned_date = ''

    def _hkt_dt(self, now_ms: int) -> datetime:
        return datetime.fromtimestamp(now_ms / 1000, tz=UTC).astimezone(HKT)

    def _cutoff_date(self, now_ms: int) -> str:
        today = self._hkt_dt(now_ms).date()
        return (today - timedelta(days=RETENTION_DAYS - 1)).isoformat()

    def prune_expired(self, now_ms: int | None = None) -> int:
        stamp = self.now() if now_ms is None else now_ms
        cutoff = self._cutoff_date(stamp)
        removed = 0
        with self.lock:
            for key, _bucket in self.operations.items(DAY_NAMESPACE):
                if not DATE_RE.fullmatch(key) or key < cutoff:
                    self.operations.delete(DAY_NAMESPACE, key)
                    removed += 1
        return removed

    def _resolve_device_id(self, raw_id: str | None, ip: str, user_agent: str, host_name: str) -> str:
        if isinstance(raw_id, str):
            candidate = raw_id.strip().upper()
            if DEVICE_ID_RE.fullmatch(candidate):
                return candidate
        digest = hashlib.sha256(f'{ip}|{user_agent}|{host_name}'.encode('utf-8', errors='replace')).hexdigest()[:8].upper()
        return f'DEV-{digest}'

    def _actor_name(self, principal, area: str) -> str:
        email = sanitize_text(getattr(principal, 'email', ''), 80)
        if email:
            return email
        if getattr(principal, 'role', '') == 'staff':
            return '管理員'
        if area == 'led':
            return '居民（LED直屏）'
        return '居民'

    def record_visit(
        self,
        *,
        principal,
        ip: str,
        user_agent: str,
        payload: VisitInput,
        header_model: str = '',
        header_platform: str = '',
    ) -> dict[str, Any]:
        stamp = self.now()
        dt = self._hkt_dt(stamp)
        day_key = dt.date().isoformat()
        host_name = sanitize_text(payload.host_name, 64)
        device_id = self._resolve_device_id(payload.device_id, ip, user_agent, host_name)
        subject = sanitize_text(getattr(principal, 'subject', ''), 80) or device_id
        seen_key = (subject, payload.area, payload.client_channel, day_key)

        with self.lock:
            if seen_key in self._seen_sessions:
                return {'recorded': False, 'device_id': device_id}

            model_hint = sanitize_text(payload.model_hint or header_model, 64)
            platform_hint = sanitize_text(payload.platform_hint or header_platform, 32)
            info = parse_device_info(
                user_agent,
                model_hint=model_hint,
                platform_hint=platform_hint,
                platform_version=payload.platform_version,
                screen_width=payload.screen_width,
                screen_height=payload.screen_height,
                dpr=payload.dpr,
            )
            if payload.client_channel == 'windows_installer' and host_name:
                info['device_summary'] = sanitize_text(
                    f"Windows 安裝版 · {host_name} · {info['browser']}",
                    140,
                )

            bucket = self.operations.get(DAY_NAMESPACE, day_key, {'date': day_key, 'events': []})
            events = list(bucket.get('events') or []) if isinstance(bucket, dict) else []
            events.append({
                'at_ms': stamp,
                'hour': dt.hour,
                'role': 'staff' if getattr(principal, 'role', '') == 'staff' else 'resident',
                'area': payload.area,
                'client_channel': payload.client_channel,
                'actor': self._actor_name(principal, payload.area),
                'device_id': device_id,
                'host_name': host_name,
                'ip': ip,
                'device_type': info['device_type'],
                'os': info['os'],
                'browser': info['browser'],
                'device_summary': info['device_summary'],
                'model_guess': info['model_guess'],
            })
            if len(events) > MAX_EVENTS_PER_DAY:
                events = events[-MAX_EVENTS_PER_DAY:]
            self.operations.put(DAY_NAMESPACE, day_key, {'date': day_key, 'events': events})

            if len(self._seen_sessions) >= MAX_SEEN_CACHE:
                for old_key in list(self._seen_sessions.keys())[: MAX_SEEN_CACHE // 2]:
                    self._seen_sessions.pop(old_key, None)
            self._seen_sessions[seen_key] = stamp

            if self._last_pruned_date != day_key:
                self.prune_expired(stamp)
                self._last_pruned_date = day_key

            return {'recorded': True, 'device_id': device_id}

    def set_device_label(self, device_id: str, label: str) -> dict[str, str]:
        normalized = device_id.strip().upper()
        if not DEVICE_ID_RE.fullmatch(normalized):
            raise ValueError('invalid_device_id')
        cleaned = sanitize_text(label, 40)
        with self.lock:
            labels = dict(self.operations.get(LABELS_NAMESPACE, LABELS_KEY, {}) or {})
            if not cleaned:
                labels.pop(normalized, None)
            else:
                if normalized not in labels and len(labels) >= MAX_DEVICE_LABELS:
                    raise ValueError('device_label_capacity_reached')
                labels[normalized] = cleaned
            self.operations.put(LABELS_NAMESPACE, LABELS_KEY, labels)
        return {'device_id': normalized, 'label': cleaned}

    def query(self, *, date: str | None = None, days: int = 1, limit: int = 200) -> dict[str, Any]:
        stamp = self.now()
        today = self._hkt_dt(stamp).date()
        cutoff = self._cutoff_date(stamp)
        if date is not None:
            if not DATE_RE.fullmatch(date):
                raise ValueError('invalid_visitor_date')
            try:
                datetime.strptime(date, '%Y-%m-%d')
            except ValueError as exc:
                raise ValueError('invalid_visitor_date') from exc
        if type(days) is not int or not 1 <= days <= RETENTION_DAYS:
            raise ValueError('invalid_visitor_days')
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('invalid_visitor_limit')

        with self.lock:
            self.prune_expired(stamp)
            all_buckets = [
                (key, val)
                for key, val in self.operations.items(DAY_NAMESPACE)
                if DATE_RE.fullmatch(key) and key >= cutoff and isinstance(val, dict)
            ]
            labels = dict(self.operations.get(LABELS_NAMESPACE, LABELS_KEY, {}) or {})

        all_buckets.sort(key=lambda pair: pair[0], reverse=True)
        available_dates = [key for key, _ in all_buckets]

        if date is not None:
            selected_buckets = [(k, v) for k, v in all_buckets if k == date]
            range_mode = 'date'
        else:
            range_start = (today - timedelta(days=days - 1)).isoformat()
            selected_buckets = [(k, v) for k, v in all_buckets if k >= range_start]
            range_mode = 'days'

        hourly_counts = [0] * 24
        daily_rows: list[dict[str, Any]] = []
        raw_events: list[dict[str, Any]] = []
        unique_devices: set[str] = set()
        unique_ips: set[str] = set()
        resident_visits = 0
        staff_visits = 0
        windows_installer_visits = 0

        for day_str, bucket in selected_buckets:
            day_events = [item for item in (bucket.get('events') or []) if isinstance(item, dict)]
            day_devices: set[str] = set()
            for item in day_events:
                hour = item.get('hour')
                if isinstance(hour, int) and 0 <= hour <= 23:
                    hourly_counts[hour] += 1
                dev_id = str(item.get('device_id') or '')
                if dev_id:
                    unique_devices.add(dev_id)
                    day_devices.add(dev_id)
                ip = str(item.get('ip') or '')
                if ip and ip != 'unknown':
                    unique_ips.add(ip)
                if item.get('role') == 'staff':
                    staff_visits += 1
                else:
                    resident_visits += 1
                if item.get('client_channel') == 'windows_installer':
                    windows_installer_visits += 1
                raw_events.append(item)
            daily_rows.append({
                'date': day_str,
                'visits': len(day_events),
                'unique_devices': len(day_devices),
            })

        raw_events.sort(key=lambda item: int(item.get('at_ms') or 0), reverse=True)
        enriched_events: list[dict[str, Any]] = []
        for item in raw_events[:limit]:
            dev_id = str(item.get('device_id') or '')
            host_name = str(item.get('host_name') or '')
            custom_label = str(labels.get(dev_id, '') or '')
            channel = str(item.get('client_channel') or 'web')
            at_ms = int(item.get('at_ms') or 0)
            at_hkt = self._hkt_dt(at_ms).strftime('%Y-%m-%d %H:%M:%S') if at_ms > 0 else ''
            enriched_events.append({
                'at_ms': at_ms,
                'at_hkt': at_hkt,
                'hour': item.get('hour'),
                'role': item.get('role', 'resident'),
                'area': item.get('area', 'resident'),
                'client_channel': channel,
                'channel_label': 'Windows 安裝版' if channel == 'windows_installer' else '網頁版',
                'actor': item.get('actor', '居民'),
                'device_id': dev_id,
                'device_label': custom_label,
                'host_name': host_name,
                'display_name': custom_label or host_name or dev_id,
                'ip': item.get('ip', 'unknown'),
                'device_type': item.get('device_type', '其他'),
                'os': item.get('os', ''),
                'browser': item.get('browser', ''),
                'device_summary': item.get('device_summary', ''),
                'model_guess': item.get('model_guess', ''),
            })

        return {
            'retention_days': RETENTION_DAYS,
            'today_hkt': today.isoformat(),
            'range_mode': range_mode,
            'selected_date': date,
            'days': days,
            'available_dates': available_dates,
            'summary': {
                'total_visits': len(raw_events),
                'unique_devices': len(unique_devices),
                'unique_ips': len(unique_ips),
                'resident_visits': resident_visits,
                'staff_visits': staff_visits,
                'windows_installer_visits': windows_installer_visits,
            },
            'hourly': [{'hour': h, 'count': hourly_counts[h]} for h in range(24)],
            'daily': daily_rows,
            'events': enriched_events,
        }


def visitor_router(analytics: VisitorAnalytics, current_principal, require_staff) -> APIRouter:
    router = APIRouter()

    @router.post('/api/v1/resident/visit')
    async def record_visit(request: Request, payload: VisitInput):
        principal = current_principal()
        if principal is None:
            raise HTTPException(401, '需要先建立平台工作階段。')
        ip = extract_client_ip(request)
        user_agent = request.headers.get('user-agent', '')
        header_model = request.headers.get('sec-ch-ua-model', '')
        header_platform = request.headers.get('sec-ch-ua-platform', '')
        return await run_in_threadpool(
            analytics.record_visit,
            principal=principal,
            ip=ip,
            user_agent=user_agent,
            payload=payload,
            header_model=header_model,
            header_platform=header_platform,
        )

    @router.get('/api/v1/service-desk/visitors')
    def list_visitors(
        date: str | None = Query(default=None),
        days: int = Query(default=1, ge=1, le=RETENTION_DAYS),
        limit: int = Query(default=200, ge=1, le=500),
    ):
        require_staff()
        try:
            return analytics.query(date=date, days=days, limit=limit)
        except ValueError:
            raise HTTPException(422, '請選擇有效的日期與查詢範圍。') from None

    @router.put('/api/v1/service-desk/visitors/devices/{device_id}')
    def label_device(
        payload: DeviceLabelInput,
        device_id: str = Path(pattern=r'^DEV-[A-F0-9]{4,12}$'),
    ):
        require_staff()
        try:
            return analytics.set_device_label(device_id, payload.label)
        except ValueError as err:
            if str(err) == 'device_label_capacity_reached':
                raise HTTPException(409, '自訂裝置名稱數量已達上限。') from None
            raise HTTPException(422, '裝置編號或名稱格式不正確。') from None

    return router
