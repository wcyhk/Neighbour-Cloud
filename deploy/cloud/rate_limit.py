"""Per-IP API rate limiting and 90-day signed security incident forensics backed by Operations."""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import ipaddress
import math
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from deploy.cloud.visitor_analytics import (
    DATE_RE,
    HKT,
    RETENTION_DAYS,
    parse_device_info,
    sanitize_text,
)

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

    def recent_window_summary(self) -> dict[str, Any]:
        """Return live sliding-window attack tally without revealing credentials."""
        stamp = float(self.now())
        with self.lock:
            cutoff = stamp - self.window_seconds
            while self._hits and self._hits[0][0] <= cutoff:
                self._hits.popleft()
            return {
                'configured': self.enabled,
                'under_attack_active': self._under_attack_active,
                'recent_incidents': len(self._hits),
                'recent_unique_ips': len({item_ip for _ts, item_ip in self._hits}),
                'trigger_threshold': self.trigger_threshold,
                'unique_ip_threshold': self.unique_ip_threshold,
                'window_seconds': int(self.window_seconds),
                'relax_minutes': max(1, round(self.relax_seconds / 60)),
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

_COUNTRY_NAMES = {
    'HK': '香港',
    'MO': '澳門',
    'TW': '台灣',
    'CN': '中國內地',
    'SG': '新加坡',
    'JP': '日本',
    'KR': '南韓',
    'US': '美國',
    'CA': '加拿大',
    'GB': '英國',
    'DE': '德國',
    'FR': '法國',
    'NL': '荷蘭',
    'AU': '澳洲',
    'IN': '印度',
    'RU': '俄羅斯',
    'VN': '越南',
    'TH': '泰國',
    'MY': '馬來西亞',
    'PH': '菲律賓',
    'ID': '印尼',
    'T1': 'Tor 匿名網路',
    'XX': '未知地區',
}

_CF_POP_NAMES = {
    'HKG': '香港',
    'SIN': '新加坡',
    'TPE': '台北',
    'KHH': '高雄',
    'NRT': '東京',
    'KIX': '大阪',
    'ICN': '首爾',
    'LAX': '洛杉磯',
    'SJC': '聖荷西',
    'IAD': '華盛頓',
    'LHR': '倫敦',
    'FRA': '法蘭克福',
    'AMS': '阿姆斯特丹',
    'SYD': '雪梨',
}

_AUTOMATED_TOOL_PATTERNS = (
    'curl',
    'wget',
    'python-requests',
    'python-urllib',
    'httpx',
    'aiohttp',
    'go-http-client',
    'java/',
    'okhttp',
    'wrk',
    'apachebench',
    'ab/',
    'hey/',
    'k6/',
    'locust',
    'jmeter',
    'vegeta',
    'siege',
    'nuclei',
    'sqlmap',
    'nikto',
    'nmap',
    'masscan',
    'zgrab',
    'scrapy',
    'headlesschrome',
    'playwright',
    'puppeteer',
    'selenium',
)

_CLOUD_HOSTING_KEYWORDS = (
    'amazon',
    'aws',
    'google',
    'microsoft',
    'azure',
    'digitalocean',
    'linode',
    'akamai',
    'vultr',
    'hetzner',
    'alibaba',
    'aliyun',
    'tencent',
    'oracle',
    'ovh',
    'choopa',
    'cloudflare',
    'fastly',
    'scaleway',
    'leaseweb',
    'contabo',
)

_THREAT_PROFILES: dict[str, dict[str, str]] = {
    'auto_under_attack_on': {
        'severity': '嚴重',
        'title': '偵測持續性攻擊，已全自動升級 Cloudflare 防護',
        'explain': '60 秒內累積異常請求或來源 IP 達到自動升級門檻，系統判斷正遭遇高頻洪水或分散式試探攻擊。',
        'backend_action': '已全自動呼叫 Cloudflare API 將整個 wcy.hk 網域（含個人主頁與鄰伴）切換至 Under Attack Mode，所有訪客必須先通過五秒盾驗證。',
        'recommendation': '目前雙重自動防禦已全開，建議先開啟工作台「用量與額度」檢視近分鐘流量，若持續惡化可一鍵匯出防竄改取證 JSON。',
    },
    'auto_under_attack_off': {
        'severity': '已解除',
        'title': '連續 15 分鐘無新異常，已自動解除 Under Attack Mode',
        'explain': '攻擊高峰已平息，過去 15 分鐘未再偵測到新的限流攔截或認證異常事件。',
        'backend_action': '已自動呼叫 Cloudflare API 將 wcy.hk 網域恢復為一般標準防護（medium），正常居民與訪客已免除五秒盾等待。',
        'recommendation': '目前毋須手動操作；建議有空時到工作台「用量與額度」匯出本次事件取證包留底即可。',
    },
    'login_fail': {
        'severity': '高',
        'title': '管理員口令撞庫／暴力猜測嘗試',
        'explain': '同一來源連續輸入錯誤口令嘗試登入，疑似人手試探或自動化腳本暴力撞密碼。',
        'backend_action': '已拒絕所有錯誤口令請求（未儲存密碼明文）並記入 90 日安全取證日誌，若進一步達限流或錯誤門檻將自動鎖定該 IP。',
        'recommendation': '若該 IP 非您本人或同校職員測試，建議於工作台確認是否需要封鎖或留存取證；如屬同場地職員誤輸入請放心。',
    },
    'auth_fail': {
        'severity': '高',
        'title': '連續無效憑證嘗試（已觸發 IP 認證鎖定）',
        'explain': '來源在 60 秒內持續以無效 Token 或未登入狀態試探受保護 API（累積達 401 門檻），疑似爬蟲掃描或憑證試探。',
        'backend_action': '已將該來源 IP 暫時鎖定 60 秒，期間所有需認證請求一律直接擋下並列入自動升級監察。',
        'recommendation': '無效憑證已被後端擋截，系統會自動監察是否需要進一步觸發 Cloudflare 五秒盾，目前無須人工干預。',
    },
    'host_origin_reject': {
        'severity': '中',
        'title': '非法跨站／偽造 Host 或 Origin 請求（403 攔截）',
        'explain': '來源以偽造的 Host／Origin 標頭或缺少同源標頭直接呼叫後端狀態變更 API，常見於跨站腳本試探或直接打源站腳本。',
        'backend_action': '邊緣界線已直接拒絕（HTTP 403）並記錄超過 15 次違規之來源資訊與代理鏈。',
        'recommendation': '同源檢查已完全擋下未經授權的外部請求，建議留意是否同時出現高頻攻擊。',
    },
    'access': {
        'severity': '中',
        'title': '頻繁索取訪客通行（疑似刷口令／入口洪峰）',
        'explain': '來源在 60 秒內密集請求訪客登入端點並觸發 429 限流上限，可能影響正常入口回應。',
        'backend_action': '已對該來源實施滑動視窗限流（HTTP 429＋Retry-After），保護 Turso 資料庫與登入路徑。',
        'recommendation': '若為活動現場共用 Wi-Fi 多人同時掃碼請持續觀察；若非現場活動時段則屬異常試探，可於工作台查看來源裝置關聯。',
    },
    'chat': {
        'severity': '中',
        'title': 'AI 對話高頻刷流量（疑似 CC／額度耗盡攻擊）',
        'explain': '來源在短時間內超額狂打對話 API，意圖消耗 Cloudflare Gemma 免費額度或拖慢單實例回應。',
        'backend_action': '已於對話模型呼叫前直接攔截（HTTP 429），保護 AI 免費額度完全不被耗盡。',
        'recommendation': '限流已成功保住 AI 額度，目前無須手動操作；若攻擊者換多個 IP 輪番打擊，系統會自動開啟 Cloudflare 五秒盾。',
    },
    'transcription': {
        'severity': '中',
        'title': '高頻語音轉錄請求（疑似消耗 STT 額度）',
        'explain': '來源在 60 秒內超額上傳或請求語音轉錄 API，意圖擠佔 Whisper 免費運算配額。',
        'backend_action': '已於轉錄執行前攔截超額請求（HTTP 429），避免不必要的外呼與資源消耗。',
        'recommendation': '超額請求已被阻斷，目前毋須出手；可稍後於工作台檢查是否有同一現場正常裝置誤觸。',
    },
    'voice': {
        'severity': '中',
        'title': '高頻語音合成串流請求（疑似消耗 TTS 配額）',
        'explain': '來源密集呼叫語音朗讀／串流 API，可能試圖耗盡 Azure 曉曼免費語音額度。',
        'backend_action': '已對該來源實施 HTTP 429 限流攔截，保障正常居民朗讀服務不受影響。',
        'recommendation': 'TTS 配額已受保護，若出現連續爆發系統將自動協調 Cloudflare 升級防護。',
    },
    'visit': {
        'severity': '中',
        'title': '高頻偽造訪客統計寫入（429 攔截）',
        'explain': '來源密集重複呼叫訪客登記端點，疑似試圖灌水訪客統計或填滿儲存空間。',
        'backend_action': '已直接限流攔截超額寫入（HTTP 429），避免污染 90 日訪客統計紀錄。',
        'recommendation': '假流量已被阻擋在統計庫之外，建議稍後檢視近期異常來源清單。',
    },
    'api_burst': {
        'severity': '高',
        'title': 'API 整體突發洪水（疑似自動化 CC／DDoS 壓力測試）',
        'explain': '來源在 60 秒內對系統整體 API 發出超過總量上限的密集請求（超過 240 req/min），屬於典型的應用程式層壓力測試或洪水攻擊。',
        'backend_action': '已對該來源全面啟動 HTTP 429 總量熔斷，並同步納入自動升級 Cloudflare Under Attack Mode 計數。',
        'recommendation': '如非授權測試，建議於工作台「用量與額度」匯出簽章取證 JSON 與 CSV 以便追查或向主辦單位舉證。',
    },
}


def _format_country(code: str) -> str:
    clean = sanitize_text(code or '', 8).upper()
    if not clean:
        return '未提供'
    zh = _COUNTRY_NAMES.get(clean, '')
    return f'{zh}（{clean}）' if zh else clean


def _extract_cf_pop(cf_ray: str) -> str:
    clean = sanitize_text(cf_ray or '', 48)
    if '-' not in clean:
        return '—'
    pop = clean.rsplit('-', 1)[-1].upper()
    if not pop:
        return '—'
    zh = _CF_POP_NAMES.get(pop, '')
    return f'{zh}節點（{pop}）' if zh else f'{pop} 節點'


def _classify_client(forensics: dict[str, str]) -> tuple[str, str]:
    ua = sanitize_text(forensics.get('user_agent', ''), 240)
    if not ua:
        return '極高機率為自動化腳本或掃描器（未帶瀏覽器 User-Agent）', '未提供 User-Agent'
    lower_ua = ua.lower()
    for pattern in _AUTOMATED_TOOL_PATTERNS:
        if pattern in lower_ua:
            label = pattern.rstrip('/')
            return f'極高機率為自動化腳本／壓測或掃描工具（特徵：{label}）', f'自動化工具（{label}）'
    info = parse_device_info(
        user_agent=ua,
        platform_hint=forensics.get('sec_ch_ua_platform', ''),
        model_hint=forensics.get('sec_ch_ua_model', ''),
    )
    summary = info.get('device_summary') or '未識別裝置'
    return '一般瀏覽器（或偽裝瀏覽器標頭之程式）', summary


def parse_rdap_ip_info(data: dict[str, Any]) -> dict[str, str]:
    """Extract ISP/organization, CIDR block, country, and hosting heuristic from RDAP JSON."""
    if not isinstance(data, dict):
        return {}
    org = ''
    entities = data.get('entities')
    if isinstance(entities, list):
        for ent in entities:
            if not isinstance(ent, dict):
                continue
            vcard = ent.get('vcardArray')
            if isinstance(vcard, list) and len(vcard) >= 2 and isinstance(vcard[1], list):
                for prop in vcard[1]:
                    if isinstance(prop, list) and len(prop) >= 4 and prop[0] == 'fn':
                        candidate = sanitize_text(str(prop[3] or ''), 96)
                        if candidate:
                            org = candidate
                            break
            if org:
                break
    net_name = sanitize_text(str(data.get('name') or ''), 64)
    if not org and net_name:
        org = net_name
    cidr = ''
    cidrs = data.get('cidr0_cidrs')
    if isinstance(cidrs, list):
        for item in cidrs:
            if isinstance(item, dict):
                prefix = item.get('v4prefix') or item.get('v6prefix')
                length = item.get('length')
                if prefix and length is not None:
                    cidr = sanitize_text(f'{prefix}/{length}', 64)
                    break
    if not cidr:
        start_addr = sanitize_text(str(data.get('startAddress') or ''), 48)
        end_addr = sanitize_text(str(data.get('endAddress') or ''), 48)
        if start_addr and end_addr:
            cidr = f'{start_addr} - {end_addr}'
    country = sanitize_text(str(data.get('country') or ''), 8).upper()
    combined = f'{org} {net_name}'.lower()
    if any(kw in combined for kw in _CLOUD_HOSTING_KEYWORDS):
        network_type = '疑似雲端伺服器／機房 IP（非一般家用寬頻）'
    elif org or cidr:
        network_type = '一般電訊商／機構寬頻網路'
    else:
        network_type = '未識別'
    if not (org or cidr or country):
        return {}
    return {
        'org': org or '未列明',
        'net_name': net_name,
        'cidr': cidr or '—',
        'country': country,
        'network_type': network_type,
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
        security_log: SecurityAuditLog | None = None,
        visitor_analytics: Any = None,
        auto_defense: CloudflareAutoDefense | None = None,
        rate_limiter: RateLimiter | None = None,
        enable_rdap: bool = False,
        rdap_timeout: float = 2.5,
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
        self.security_log = security_log
        self.visitor_analytics = visitor_analytics
        self.auto_defense = auto_defense
        self.rate_limiter = rate_limiter
        self.enable_rdap = bool(enable_rdap)
        self.rdap_timeout = float(rdap_timeout)
        self.lock = threading.RLock()
        self._hits: dict[str, deque[float]] = {}
        self._cooldown_until: dict[str, float] = {}
        self._rdap_cache: dict[str, tuple[float, dict[str, str]]] = {}
        self._day_key = ''
        self._sent_today = 0
        self._last_sent_ms = 0

    def attach_context(
        self,
        *,
        security_log: SecurityAuditLog | None = None,
        visitor_analytics: Any = None,
        auto_defense: CloudflareAutoDefense | None = None,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        """Register live security stores and controllers for automatic alert enrichment."""
        if security_log is not None:
            self.security_log = security_log
        if visitor_analytics is not None:
            self.visitor_analytics = visitor_analytics
        if auto_defense is not None:
            self.auto_defense = auto_defense
        if rate_limiter is not None:
            self.rate_limiter = rate_limiter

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

    @staticmethod
    def _parse_public_ip(ip: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
        try:
            addr = ipaddress.ip_address(str(ip or '').strip())
        except ValueError:
            return None
        return addr if addr.is_global else None

    async def _lookup_rdap(self, ip: str) -> dict[str, str]:
        """Look up public IP ISP/CIDR info via free rdap.org with caching and graceful degradation."""
        if not self.enable_rdap:
            return {}
        addr = self._parse_public_ip(ip)
        if addr is None:
            return {}
        key = str(addr)
        stamp = float(self.now())
        with self.lock:
            cached = self._rdap_cache.get(key)
            if cached is not None and cached[0] > stamp:
                return dict(cached[1])
        rdap_url = f'https://rdap.org/ip/{key}'
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                follow_redirects=True,
                max_redirects=3,
                trust_env=False,
                timeout=self.rdap_timeout,
            ) as client:
                resp = await client.get(rdap_url, headers={'Accept': 'application/rdap+json, application/json'})
                if resp.status_code == 200:
                    parsed = parse_rdap_ip_info(resp.json())
                    ttl = 21600.0 if parsed else 600.0
                    self._cache_rdap(key, stamp + ttl, parsed)
                    return dict(parsed)
                if resp.status_code == 404:
                    self._cache_rdap(key, stamp + 600.0, {})
                return {}
        except (httpx.HTTPError, ValueError, OSError):
            return {}

    def _cache_rdap(self, key: str, expires_at: float, info: dict[str, str]) -> None:
        with self.lock:
            if len(self._rdap_cache) >= 256:
                for old_key in list(self._rdap_cache.keys())[:128]:
                    self._rdap_cache.pop(old_key, None)
            self._rdap_cache[key] = (expires_at, dict(info))

    def _collect_local_context(self, ip: str) -> dict[str, Any]:
        """Gather recent security tally, cross-IP visitor match, and live defense status."""
        clean_ip = sanitize_text(ip or '', 64)
        is_real_ip = False
        if clean_ip and clean_ip not in ('unknown', 'cloudflare-auto'):
            try:
                ipaddress.ip_address(clean_ip)
                is_real_ip = True
            except ValueError:
                is_real_ip = False

        ctx: dict[str, Any] = {
            'total_blocked_today': 0,
            'unique_ips_today': 0,
            'top_ips': [],
            'ip_blocked_today': 0,
            'ip_rules': [],
            'ip_paths': [],
            'correlated_visitors': [],
            'defense': None,
            'auth_locked': False,
            'auth_lock_retry_after': 0,
        }

        if self.security_log is not None:
            with suppress(OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, AttributeError):
                report = self.security_log.query(days=1, limit=200)
                summary = report.get('summary') or {}
                ctx['total_blocked_today'] = int(summary.get('total_blocked_requests') or 0)
                ctx['unique_ips_today'] = int(summary.get('unique_ips') or 0)
                ctx['top_ips'] = list(summary.get('top_ips') or [])[:3]
                if is_real_ip:
                    seen_rules: list[str] = []
                    seen_paths: list[str] = []
                    ip_total = 0
                    for ev in report.get('events') or []:
                        if not isinstance(ev, dict) or str(ev.get('ip') or '') != clean_ip:
                            continue
                        ip_total += int(ev.get('blocked_count') or 1)
                        ev_rule = str(ev.get('rule') or '')
                        ev_label = _RULE_LABELS.get(ev_rule, ev_rule)
                        if ev_label and ev_label not in seen_rules and len(seen_rules) < 4:
                            seen_rules.append(ev_label)
                        ev_path = str(ev.get('path') or '')
                        if ev_path and ev_path not in seen_paths and len(seen_paths) < 4:
                            seen_paths.append(ev_path)
                    ctx['ip_blocked_today'] = ip_total
                    ctx['ip_rules'] = seen_rules
                    ctx['ip_paths'] = seen_paths

        if self.visitor_analytics is not None and is_real_ip:
            with suppress(OSError, sqlite3.Error, RuntimeError, ValueError, TypeError, AttributeError):
                vis = self.visitor_analytics.query(days=7, limit=500)
                seen_devices: set[str] = set()
                matches: list[dict[str, str]] = []
                for v in vis.get('events') or []:
                    if not isinstance(v, dict) or str(v.get('ip') or '') != clean_ip:
                        continue
                    dev_key = str(v.get('device_id') or '') or (
                        f"{v.get('host_name', '')}:{v.get('device_summary', '')}:{v.get('actor', '')}"
                    )
                    if dev_key in seen_devices:
                        continue
                    seen_devices.add(dev_key)
                    matches.append({
                        'device_id': sanitize_text(str(v.get('device_id') or ''), 24),
                        'display_name': sanitize_text(str(v.get('display_name') or ''), 48),
                        'host_name': sanitize_text(str(v.get('host_name') or ''), 64),
                        'role': sanitize_text(str(v.get('role') or ''), 24),
                        'actor': sanitize_text(str(v.get('actor') or ''), 64),
                        'client_channel': sanitize_text(str(v.get('client_channel') or ''), 24),
                        'device_summary': sanitize_text(str(v.get('device_summary') or ''), 120),
                        'at_hkt': sanitize_text(str(v.get('at_hkt') or ''), 32),
                    })
                    if len(matches) >= 3:
                        break
                ctx['correlated_visitors'] = matches

        if self.auto_defense is not None:
            with suppress(RuntimeError, ValueError, TypeError, AttributeError):
                ctx['defense'] = self.auto_defense.recent_window_summary()

        if self.rate_limiter is not None and is_real_ip:
            with suppress(RuntimeError, ValueError, TypeError, AttributeError):
                locked, retry_after = self.rate_limiter.is_auth_locked(clean_ip)
                ctx['auth_locked'] = bool(locked)
                ctx['auth_lock_retry_after'] = int(retry_after or 0)

        return ctx

    def _build_defense_lines(self, *, rule: str, backend_action: str, local_ctx: dict[str, Any], summary_note: str) -> list[str]:
        defense = local_ctx.get('defense')
        lines: list[str] = []
        if isinstance(defense, dict):
            relax_mins = int(defense.get('relax_minutes') or 15)
            win_secs = int(defense.get('window_seconds') or 60)
            recent_cnt = int(defense.get('recent_incidents') or 0)
            recent_ips = int(defense.get('recent_unique_ips') or 0)
            trig = int(defense.get('trigger_threshold') or 20)
            uniq_trig = int(defense.get('unique_ip_threshold') or 3)
            if not defense.get('configured'):
                cf_status = '未設定自動切換 Token（目前依靠 Cloudflare 常駐規則防護）'
            elif rule == 'auto_under_attack_off':
                cf_status = '剛自動解除 Under Attack Mode，已恢復為一般防護（medium）'
            elif defense.get('under_attack_active'):
                cf_status = f'已開啟「Under Attack Mode（五秒盾）」；將於連續 {relax_mins} 分鐘無新異常後自動解除'
            else:
                cf_status = (
                    f'一般防護（medium）；近 {win_secs} 秒累積 {recent_cnt}/{trig} 次異常、'
                    f'{recent_ips}/{uniq_trig} 個來源 IP（達標即自動升級五秒盾）'
                )
        else:
            cf_status = '依賴 Cloudflare 邊緣規則待命（未連結控制器狀態）'

        lines.append(f'• Cloudflare 全域防護：{cf_status}')
        lines.append('• Cloudflare 常駐規則：Bot Fight Mode、Edge Rate Limiting（每 10 秒 40 次）、Custom WAF 挑戰高風險／壓測工具')
        lines.append(f'• 鄰伴後端處置：{backend_action}')
        if local_ctx.get('auth_locked'):
            lines.append(f"• 來源鎖定狀態：該 IP 目前處於認證鎖定中（剩餘約 {local_ctx.get('auth_lock_retry_after', 60)} 秒）")
        if summary_note:
            lines.append(f'• 系統補充：{sanitize_text(summary_note, 240)}')
        return lines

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
        """Send an enriched Traditional Chinese threat/source/defense briefing email."""
        if not self.enabled:
            return False
        wall_ms = int(self.now_ms())
        utc_iso = _format_utc_ms(wall_ms)
        hkt_str = datetime.fromtimestamp(wall_ms / 1000, tz=UTC).astimezone(HKT).strftime('%Y-%m-%d %H:%M:%S')
        meta = forensics or {}
        clean_ip = sanitize_text(ip or 'unknown', 64) or 'unknown'
        local_ctx, rdap_info = await asyncio.gather(
            asyncio.to_thread(self._collect_local_context, clean_ip),
            self._lookup_rdap(clean_ip),
        )

        profile = _THREAT_PROFILES.get(rule)
        rule_label = _RULE_LABELS.get(rule, sanitize_text(rule, 40) or '異常安全事件')
        severity = profile['severity'] if profile else '中'
        threat_title = profile['title'] if profile else rule_label
        explain = profile['explain'] if profile else f'偵測到觸發 {rule_label}（{rule}）的異常存取行為。'
        backend_action = profile['backend_action'] if profile else '已依安全邊界規則攔截並寫入 90 日取證日誌。'
        recommendation = profile['recommendation'] if profile else '建議前往工作台「用量與額度」檢視明細及匯出取證包。'

        cf_country = sanitize_text(meta.get('cf_country', ''), 8).upper() or rdap_info.get('country', '')
        country_text = _format_country(cf_country)
        country_part = f'｜{_COUNTRY_NAMES[cf_country]}' if cf_country in _COUNTRY_NAMES else (f'｜{cf_country}' if cf_country else '')

        if rule == 'auto_under_attack_off':
            subject = '【鄰伴安全通知｜已解除】已自動恢復一般防護'
        else:
            subject = sanitize_text(f'【鄰伴安全告警｜{severity}】{threat_title}（{clean_ip}{country_part}）', 180)

        client_verdict, device_summary = _classify_client(meta)
        cf_ray = sanitize_text(meta.get('cf_ray', ''), 48) or '—'
        cf_pop = _extract_cf_pop(cf_ray)
        xff_chain = sanitize_text(meta.get('xff_chain', ''), 160)
        xff_hops = len([x for x in xff_chain.split(',') if x.strip()]) if xff_chain else 0
        accept_lang = sanitize_text(meta.get('accept_language', ''), 64) or '未提供'

        ip_blocked = max(1, int(local_ctx.get('ip_blocked_today') or 0)) if clean_ip != 'cloudflare-auto' else int(local_ctx.get('ip_blocked_today') or 0)
        total_blocked = int(local_ctx.get('total_blocked_today') or 0)
        unique_ips = int(local_ctx.get('unique_ips_today') or 0)
        if unique_ips >= 3:
            attack_pattern = f'多 IP 分散式試探／攻擊（今日全站共 {unique_ips} 個異常 IP、累計攔截 {total_blocked} 次）'
        elif total_blocked > 0:
            attack_pattern = f'單一或少數來源高頻行為（今日全站共 {unique_ips} 個異常 IP、累計攔截 {total_blocked} 次）'
        else:
            attack_pattern = '即時觸發事件（系統已立即記錄並啟動防護）'

        ip_rules_text = '、'.join(local_ctx.get('ip_rules') or [rule_label])
        ip_paths_text = '、'.join(local_ctx.get('ip_paths') or [sanitize_text(path, 120) or '/'])

        if rdap_info:
            isp_line = f"{rdap_info.get('org', '未列明')}｜網段 {rdap_info.get('cidr', '—')}｜{rdap_info.get('network_type', '未識別')}"
        elif self._parse_public_ip(clean_ip) is None:
            isp_line = '系統內部事件或非公網 IP（不適用公網 WHOIS/RDAP 查詢）'
        elif self.enable_rdap:
            isp_line = 'RDAP 即時查詢暫無資料或逾時（可稍後於取證包覆核）'
        else:
            isp_line = '未啟用即時 RDAP 查詢'

        correlated = local_ctx.get('correlated_visitors') or []
        if correlated:
            corr_items: list[str] = []
            for item in correlated:
                parts = [p for p in (item.get('device_id'), item.get('display_name'), item.get('host_name'), item.get('role'), item.get('actor')) if p]
                desc = ' / '.join(parts)
                if item.get('device_summary'):
                    desc = f"{desc}（{item['device_summary']}）" if desc else item['device_summary']
                corr_items.append(desc)
            corr_text = '；'.join(corr_items)
        elif clean_ip == 'cloudflare-auto':
            corr_text = '不適用（雲端自動防禦排程事件）'
        else:
            corr_text = '近 7 日無同 IP 正常訪客紀錄（傾向外部匿名／陌生來源，或尚未曾正常開啟頁面）'

        top_ips = local_ctx.get('top_ips') or []
        top_ips_text = '、'.join(f"{t.get('ip')}（{t.get('blocked_requests')} 次）" for t in top_ips if isinstance(t, dict))

        lines = [
            '【一、威脅研判：收到什麼威脅】',
            f'• 風險等級：{severity}',
            f'• 威脅類型：{threat_title}（規則：{rule}）',
            f'• 情況說明：{explain}',
            f'• 攻擊規模與模式：{attack_pattern}',
            f'• 該來源今日累積：共攔截 {ip_blocked} 次（觸及：{ip_rules_text}；路徑：{ip_paths_text}）',
            f'• 客戶端行為判斷：{client_verdict}',
            f'• 發生時間：{hkt_str}（香港）／ {utc_iso}',
            '',
            '【二、威脅來源分析：來源是哪裡】',
            f'• 真實來源 IP：{clean_ip}',
            f'• 地理位置與邊緣節點：{country_text} ｜ Cloudflare {cf_pop}（CF-Ray：{cf_ray}）',
            f'• 電訊商與網路性質：{isp_line}',
            f'• 裝置與語系特徵：{device_summary} ｜ 語系：{accept_lang}',
            f"• 代理跳數與鏈路：{f'經過 {xff_hops} 個節點（{xff_chain}）' if xff_chain else '直達 Cloudflare／單跳'}",
            f'• 站內同 IP 正常訪客關聯（近 7 日）：{corr_text}',
        ]
        if top_ips_text:
            lines.append(f'• 今日全站異常來源排行：{top_ips_text}')

        lines.extend([
            '',
            '【三、現已啟動的防禦：系統做了什麼】',
            *self._build_defense_lines(
                rule=rule,
                backend_action=backend_action,
                local_ctx=local_ctx,
                summary_note=summary_note,
            ),
            '',
            '【四、建議動作與取證入口】',
            f'• 建議處理：{recommendation}',
            f'• 觸發請求：{sanitize_text(method, 12).upper()} {sanitize_text(path, 160)}',
            f"• 原始 User-Agent：{sanitize_text(meta.get('user_agent', ''), 200) or '—'}",
            '• 管理工作台查看與一鍵匯出防竄改取證 CSV／簽章 JSON：',
            'https://neighbour.wcy.hk/cloud/admin#panel-usage',
        ])
        return await self._post_webhook(subject=subject, body='\n'.join(lines))

    async def send_test_alert(self) -> bool:
        """Send an on-demand staff verification email previewing the automated analysis layout."""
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
        local_ctx = await asyncio.to_thread(self._collect_local_context, '')
        total_blocked = int(local_ctx.get('total_blocked_today') or 0)
        unique_ips = int(local_ctx.get('unique_ips_today') or 0)
        subject = '【鄰伴安全測試】自動分析告警電郵連線正常'
        lines = [
            '【一、威脅研判：測試簡報預覽】',
            '• 狀態：系統正常運作中（此信為手動觸發之實戰簡報格式預覽，無真實攻擊發生）',
            f'• 今日目前累計攔截：{total_blocked} 次（來自 {unique_ips} 個獨立來源 IP）',
            f'• 發送時間：{hkt_str}（香港）／ {utc_iso}',
            '',
            '【二、真實攻擊時本信會自動附上的來源分析】',
            '• 真實來源 IP 與國家地區（CF-IPCountry）及 Cloudflare 邊緣節點（CF-Ray POP）',
            '• 自動透過免費 RDAP 查詢來源電訊商／組織、IP 網段（CIDR）及識別是否來自雲端機房／VPS',
            '• 自動辨識攻擊工具（如 curl／python-requests／壓測器或掃描器）或裝置作業系統與瀏覽器',
            '• 自動交叉比對近 7 日同 IP 正常訪客紀錄（裝置編號 DEV-XXXX、自訂名稱、Windows 電腦名與角色）',
            '',
            '【三、現已啟動的防禦：目前系統防護現況】',
            *self._build_defense_lines(
                rule='test',
                backend_action='後端滑動視窗限流（RateLimiter）、認證鎖定及 90 日 HMAC 取證紀錄持續待命中。',
                local_ctx=local_ctx,
                summary_note='',
            ),
            '',
            '【四、建議動作與取證入口】',
            '• 建議處理：一切正常，毋須手動操作。日後收到實戰告警時，直接按電郵內三段分析判斷或匯出取證即可。',
            '• 管理工作台「用量與額度」／匯出取證包：',
            'https://neighbour.wcy.hk/cloud/admin#panel-usage',
        ]
        return await self._post_webhook(subject=subject, body='\n'.join(lines))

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
