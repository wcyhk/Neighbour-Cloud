"""Unpublished, hardware-free authenticated API candidate, not a full cloud UI.

No default app/server or auth enrolment. Callers must provision a real Google
OAuth audience and pinned subjects, and pass already opened CloudServices.
The native app/loopback rules are unchanged. No EP/WebSocket or local model.
"""
import asyncio
import os
import re
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from deploy.cloud.avatar_api import PREPARE as AVATAR_PREPARE
from deploy.cloud.avatar_api import UPLOAD as AVATAR_UPLOAD
from deploy.cloud.avatar_api import AvatarWork, avatar_router
from deploy.cloud.avatar_assets import AvatarAssets
from deploy.cloud.bootstrap import CloudServices
from deploy.cloud.gallery_sources import SourceCatalogue, SourceStore, sources_router
from deploy.cloud.google_identity import (
    GoogleIdentityVerifier,
    IdentityUnavailable,
    InvalidIdentity,
    Principal,
)
from deploy.cloud.maintenance import CloudMaintenance
from deploy.cloud.model_discovery import ModelDiscovery, discovery_router
from deploy.cloud.patrol_ingest import INGEST, RECEIPT, PatrolIngest, patrol_router
from deploy.cloud.photo_api import PHOTO_PATH, photo_router
from deploy.cloud.presentation import PUBLIC_PATH as PRESENTATION_PUBLIC_PATH
from deploy.cloud.presentation import STAFF_PATH as PRESENTATION_STAFF_PATH
from deploy.cloud.presentation import Presentation, PresentationEdit
from deploy.cloud.quota_api import QUOTA_PATH, CloudQuotas, quota_router
from deploy.cloud.rate_limit import (
    CloudflareAutoDefense,
    RateLimiter,
    SecurityAuditLog,
    SecurityEmailNotifier,
    security_router,
)
from deploy.cloud.reviewed_model_api import PATH as REVIEWED_MODELS_PATH
from deploy.cloud.reviewed_model_api import reviewed_model_router
from deploy.cloud.reviewed_model_imports import ReviewedModelImporter
from deploy.cloud.robot_proxy import robot_path, robot_router
from deploy.cloud.site_access import PATH as ACCESS_PATH
from deploy.cloud.site_access import AccessInput, SiteSessions
from deploy.cloud.staff_api import staff_path, staff_router
from deploy.cloud.staff_push import StaffPush, push_router
from deploy.cloud.transcription_api import PATH as TRANSCRIPTION_PATH
from deploy.cloud.transcription_api import (
    CloudTranscriptionBodyLimit,
    Transcription,
    transcription_router,
)
from deploy.cloud.visitor_analytics import extract_client_ip_from_headers
from deploy.cloud.voice_api import STREAM_PATHS, CloudVoiceBodyLimit, voice_router
from deploy.cloud.vroid_api import VroidClient
from deploy.cloud.vroid_library import Library, library_router
from deploy.cloud.web_assets import CloudWebAssets
from edge_hub import azure_voice, cloudflare_gemma
from edge_hub.browser_timing import BrowserTimings, timing_router
from edge_hub.csv_export import ExportPreparationError, PreparedEventExport
from edge_hub.estate_services import estate_router
from edge_hub.governance import private_staff_path
from edge_hub.resident_adapter import resident_adapter_router
from edge_hub.resident_cloud import CloudUnavailable
from edge_hub.resident_inference import RESIDENT_LOCAL_PROMPT
from edge_hub.resident_models import GEMMA_MODEL
from edge_hub.service_desk import ServiceBodyLimitMiddleware, service_desk_router

_principal = ContextVar('cloud_verified_principal', default=None)


def current_principal():
    return _principal.get()


def require_staff(_ignored_client_key=None):
    principal = current_principal()
    if principal is None or principal.role != 'staff':
        raise HTTPException(403, '需要已核准的職員身份。')


def verified_resident_request(_request):
    return current_principal() is not None


def storage_failure(request, *, not_attempted=False):
    """A missing DB acknowledgement never proves a mutation was rolled back."""
    if not_attempted:
        outcome, policy = 'not_attempted', 'manual_retry'
        message = '查閱紀錄暫時未能保存，這次操作尚未執行。'
    elif request.method in ('GET', 'HEAD', 'OPTIONS'):
        outcome, policy = 'read_unavailable', 'manual_retry'
        message = '暫時未能讀取資料，請稍後再查看。'
    else:
        outcome, policy = 'unknown', 'review_before_retry'
        message = '暫時未能確認保存結果，請先核對現有資料。'
        if request.method == 'POST' and request.url.path == '/api/v1/service-desk/requests':
            policy = 'same_submission_id_same_content'
            message = '未能確認求助單是否收妥；請保留原內容，重試時沿用同一次傳送。'
        elif request.method == 'PATCH' and request.url.path.startswith('/api/v1/service-desk/requests/'):
            policy = 'read_current_revision'
            message = '未能確認更新結果，請重新查看個案狀態後再處理。'
    return JSONResponse({'detail': message, 'code': 'storage_unavailable',
        'operation_outcome': outcome, 'retry_policy': policy}, status_code=503,
        headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


def validate_origin(origin):
    if not isinstance(origin, str):
        raise TypeError('exact_https_cloud_origin_required')
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.port is not None or parsed.path or parsed.query or parsed.fragment
            or not parsed.hostname.isascii() or not re.fullmatch(r'[a-z0-9.-]{1,253}', parsed.hostname)
            or any(not label or len(label) > 63 or label.startswith('-') or label.endswith('-')
                   for label in parsed.hostname.split('.')) or origin != 'https://' + parsed.hostname):
        raise ValueError('exact_https_cloud_origin_required')
    return parsed.hostname


def _schedule_security_email(
    email_notifier: SecurityEmailNotifier | None,
    task_bucket: set[asyncio.Task],
    *,
    rule: str,
    ip: str,
    method: str,
    path: str,
    forensics: dict[str, str] | None = None,
    summary_note: str = '',
) -> None:
    if email_notifier is None or not email_notifier.should_notify(rule, ip):
        return
    task = asyncio.create_task(
        email_notifier.send_alert(
            rule=rule,
            ip=ip,
            method=method,
            path=path,
            forensics=forensics,
            summary_note=summary_note,
        )
    )
    task_bucket.add(task)
    task.add_done_callback(task_bucket.discard)


class CloudBoundary:
    def __init__(self, app, services, verifier, origin, *, storage_acceptance=False, web_assets=None,
                 maintenance=None, site_access=None, patrol_ingest=None, extra_origins=None,
                 rate_limiter=None, security_log=None, trust_cf_headers=None, auto_defense=None,
                 email_notifier=None):
        host = validate_origin(origin)
        allowed_origins = {host: origin}
        for extra in (extra_origins or ()):
            extra_host = validate_origin(extra)
            allowed_origins[extra_host] = extra
        self.app, self.services, self.verifier = app, services, verifier
        self.origin, self.host = origin, host
        self.allowed_origins = allowed_origins
        self.storage_acceptance = storage_acceptance
        self.web_assets = web_assets or CloudWebAssets(governance=maintenance is not None)
        self.maintenance = maintenance
        self.site_access = site_access
        self.patrol_ingest = patrol_ingest
        self.rate_limiter = rate_limiter
        self.security_log = security_log
        self.trust_cf_headers = trust_cf_headers
        self.auto_defense = auto_defense
        self.email_notifier = email_notifier
        self._defense_tasks: set[asyncio.Task] = set()

    async def _escalate_cloudflare(self, *, ip: str, method: str, path: str, forensics: dict[str, str]) -> None:
        if self.auto_defense is None:
            return
        ok = await self.auto_defense.set_security_level('under_attack')
        if ok:
            if self.security_log is not None:
                with suppress(OSError, sqlite3.Error, RuntimeError, ValueError):
                    await run_in_threadpool(
                        self.security_log.record,
                        ip=ip,
                        rule='auto_under_attack_on',
                        method=method,
                        path=path,
                        **forensics,
                    )
            _schedule_security_email(
                self.email_notifier,
                self._defense_tasks,
                rule='auto_under_attack_on',
                ip=ip,
                method=method,
                path=path,
                forensics=forensics,
                summary_note='已自動為 wcy.hk 全域開啟 Cloudflare Under Attack Mode（15 分鐘無新異常將自動解除）。',
            )

    async def _log_security_incident(self, *, ip: str, rule: str, method: str, path: str,
                                      forensics: dict[str, str]) -> None:
        if self.security_log is not None:
            with suppress(OSError, sqlite3.Error, RuntimeError, ValueError):
                await run_in_threadpool(
                    self.security_log.record,
                    ip=ip,
                    rule=rule,
                    method=method,
                    path=path,
                    **forensics,
                )
        escalate = (
            self.auto_defense is not None
            and rule not in ('auto_under_attack_on', 'auto_under_attack_off')
            and self.auto_defense.record_incident(ip) == 'escalate'
        )
        if rule not in ('auto_under_attack_on', 'auto_under_attack_off'):
            _schedule_security_email(
                self.email_notifier,
                self._defense_tasks,
                rule=rule,
                ip=ip,
                method=method,
                path=path,
                forensics=forensics,
            )
        if escalate:
            task = asyncio.create_task(
                self._escalate_cloudflare(ip=ip, method=method, path=path, forensics=forensics)
            )
            self._defense_tasks.add(task)
            task.add_done_callback(self._defense_tasks.discard)

    def _collect_forensics(self, headers, client_tuple) -> tuple[str, dict[str, str]]:
        def header_value(name: str) -> str:
            target = name.lower().encode('ascii')
            for k, v in headers:
                if k.lower() == target:
                    return v.decode('latin-1', errors='replace')
            return ''

        client_host = str(client_tuple[0]) if isinstance(client_tuple, (tuple, list)) and client_tuple else ''
        client_ip = extract_client_ip_from_headers(header_value, client_host, trust_cf_headers=self.trust_cf_headers)
        forensics = {
            'user_agent': header_value('user-agent'),
            'cf_ray': header_value('cf-ray'),
            'cf_country': header_value('cf-ipcountry'),
            'xff_chain': header_value('x-forwarded-for'),
            'accept_language': header_value('accept-language'),
            'sec_ch_ua_platform': header_value('sec-ch-ua-platform'),
            'sec_ch_ua_model': header_value('sec-ch-ua-model'),
            'host': header_value('host'),
            'origin': header_value('origin'),
        }
        return client_ip, forensics

    async def _reject_rate_limited(self, scope, receive, send, *, retry_after: int,
                                   ip: str, rule: str, method: str, path: str,
                                   forensics: dict[str, str]) -> None:
        await self._log_security_incident(
            ip=ip, rule=rule, method=method, path=path, forensics=forensics,
        )
        await JSONResponse(
            {'detail': '請求過於頻繁，請稍後再試。', 'code': 'rate_limited'},
            status_code=429,
            headers={
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
                'Retry-After': str(max(1, retry_after)),
            },
        )(scope, receive, send)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            return await self.app(scope, receive, send)
        if scope['type'] == 'websocket':
            return await send({'type': 'websocket.close', 'code': 1008})
        if scope['type'] != 'http':
            return

        async def reject(status, message):
            await JSONResponse({'detail': message}, status_code=status, headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})(scope, receive, send)

        headers = scope.get('headers', [])
        path, method = scope.get('path', ''), scope.get('method', '')
        client_ip, forensics = self._collect_forensics(headers, scope.get('client'))

        async def reject_forbidden(message):
            if self.rate_limiter is not None and self.rate_limiter.record_forbidden(client_ip):
                await self._log_security_incident(
                    ip=client_ip, rule='host_origin_reject', method=method, path=path, forensics=forensics,
                )
            return await reject(403, message)

        hosts = [v for k, v in headers if k.lower() == b'host']
        origins = [v for k, v in headers if k.lower() == b'origin']
        if scope.get('scheme') != 'https' or len(hosts) != 1:
            return await reject_forbidden('請使用已核准的安全入口。')
        try:
            req_host = hosts[0].decode('ascii')
        except UnicodeDecodeError:
            return await reject_forbidden('請使用已核准的安全入口。')
        expected_origin = self.allowed_origins.get(req_host)
        if expected_origin is None or len(origins) > 1 or (origins and origins != [expected_origin.encode('ascii')]):
            return await reject_forbidden('請使用已核准的安全入口。')
        if method not in ('GET', 'HEAD', 'OPTIONS') and not origins:
            return await reject_forbidden('請從同一個服務頁面操作。')
        if path == '/health' and method in ('GET', 'HEAD'):
            return await self.app(scope, receive, send)
        if method in ('GET', 'HEAD'):
            public = self.web_assets.response(path, storage_acceptance=self.storage_acceptance,
                                              client_id=self.verifier.client_id)
            if public is not None:
                if self.services.closed or not self.app.state.started:
                    return await reject(503, '服務暫時未能使用。')
                return await public(scope, receive, send)
        if self.storage_acceptance and method in ('GET', 'HEAD') and path in ('/', '/stage-login.js', '/login-config'):
            if self.services.closed or not self.app.state.started:
                return await reject(503, '服務暫時未能使用。')
            assets = Path(__file__).with_name('stage-login')
            if path == '/login-config':
                response = JSONResponse({'client_id': self.verifier.client_id})
            elif path == '/':
                response = HTMLResponse((assets / 'index.html').read_text(encoding='utf-8'))
            else:
                response = Response((assets / 'login.js').read_bytes(), media_type='text/javascript')
            response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                'Permissions-Policy': 'microphone=(), camera=(), autoplay=()',
                'Cross-Origin-Opener-Policy': 'same-origin-allow-popups',
                'Content-Security-Policy': "default-src 'none'; script-src 'self' https://accounts.google.com/gsi/client; "
                    "style-src 'unsafe-inline' https://accounts.google.com/gsi/style; "
                    "frame-src https://accounts.google.com/gsi/; connect-src 'self' https://accounts.google.com/gsi/; "
                    "img-src 'self' data: https://*.googleusercontent.com; frame-ancestors 'none'; base-uri 'none'"})
            return await response(scope, receive, send)
        if not (path.startswith(('/api/v1/resident/', '/api/v1/service-desk/'))
                or path == INGEST or RECEIPT.fullmatch(path) or path == '/api/v1/events.csv' or path in STREAM_PATHS or PHOTO_PATH.fullmatch(path) or staff_path(path) or robot_path(path)
                or (self.maintenance is not None and path in ('/api/v1/governance/retention', '/api/v1/governance/audit'))):
            return await reject(404, '此雲端入口未提供這項功能。')
        if self.services.closed or not self.app.state.started:
            return await reject(503, '服務暫時未能使用。')

        if self.rate_limiter is not None:
            allowed, rule_name, retry_after = self.rate_limiter.check(client_ip, method, path)
            if not allowed:
                return await self._reject_rate_limited(
                    scope, receive, send, retry_after=retry_after, ip=client_ip,
                    rule=rule_name, method=method, path=path, forensics=forensics,
                )

        if self.site_access is not None and path == ACCESS_PATH and method == 'POST':
            return await self.app(scope, receive, send)

        async def handle_auth_failure(message: str):
            if self.rate_limiter is not None:
                locked, lock_retry = self.rate_limiter.is_auth_locked(client_ip)
                if locked:
                    return await self._reject_rate_limited(
                        scope, receive, send, retry_after=lock_retry, ip=client_ip,
                        rule='auth_fail', method=method, path=path, forensics=forensics,
                    )
                if self.rate_limiter.record_auth_failure(client_ip):
                    await self._log_security_incident(
                        ip=client_ip, rule='auth_fail', method=method, path=path, forensics=forensics,
                    )
            return await reject(401, message)

        credentials = [v for k, v in headers if k.lower() == b'authorization']
        if (len(credentials) != 1 or not credentials[0].startswith(b'Bearer ')
                or not 8 <= len(credentials[0]) <= 16391):
            return await handle_auth_failure('請先使用已核准的 Google 帳戶登入。')
        try:
            token = credentials[0][7:].decode('ascii')
            site = (await run_in_threadpool(self.patrol_ingest.identity, token)
                    if ((path == INGEST and method == 'POST') or (RECEIPT.fullmatch(path) and method == 'GET'))
                    and self.patrol_ingest is not None else None)
            principal = (Principal(site, '', 'patrol-site') if site else await (self.site_access.verify(token)
                if self.site_access is not None and self.site_access.owns(token) else self.verifier.verify(token)))
        except (InvalidIdentity, UnicodeError):
            return await handle_auth_failure('登入憑證未獲接納，請重新登入。')
        except IdentityUnavailable:
            return await reject(503, '暫時未能核對登入身份，請稍後再試。')
        identity = _principal.set(principal)
        try:
            if self.storage_acceptance and method not in ('GET', 'HEAD'):
                return await reject(423, '正式資料尚未切換；目前只供核對登入及資料，未開放居民操作。')
            if self.maintenance is not None:
                if path == '/api/v1/governance/retention' and method == 'GET':
                    if principal.role != 'staff':
                        return await reject(403, '需要已核准的職員身份。')
                    # Only cached operational state: no SQL/audit writes while
                    # a coordinated maintenance snapshot owns the writer gate.
                    return await JSONResponse(self.maintenance.public_status(), headers={
                        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})(scope, receive, send)
                if not await self.maintenance.gate.enter():
                    return await JSONResponse({'detail': '系統正在整理服務資料，正在為你重新連接。',
                        'code': 'service_maintenance', 'operation_outcome': 'not_attempted'}, status_code=503,
                        headers={'Cache-Control': 'no-store'})(scope, receive, send)
            try:
                with self.services.scope():
                    await self.app(scope, receive, send)
            finally:
                if self.maintenance is not None:
                    await self.maintenance.gate.leave()
        finally:
            _principal.reset(identity)


def include_selected(app, router, prefixes):
    selected = APIRouter()
    selected.routes.extend(route for route in router.routes if getattr(route, 'path', '').startswith(prefixes))
    app.include_router(selected)


class CloudServiceBodyLimit(ServiceBodyLimitMiddleware):
    def matches(self, scope):
        return (scope.get('path') not in (TRANSCRIPTION_PATH, AVATAR_PREPARE, INGEST) and not AVATAR_UPLOAD.fullmatch(scope.get('path', ''))
                and super().matches(scope))


def create_app(services, verifier, *, origin, model_client=None, voice_client=None, quota_client=None,
               storage_acceptance=False, web_assets=None, maintenance=None, release_probe=None, site_access=None,
               presentation=None, operations=None, vroid_client=None, extra_origins=None, rate_limiter=None,
               trust_cf_headers=None, auto_defense=None, email_notifier=None):
    if (not isinstance(services, CloudServices) or services.closed
            or not isinstance(verifier, GoogleIdentityVerifier) or type(storage_acceptance) is not bool):
        raise ValueError('explicit_open_cloud_services_and_google_verifier_required')
    if site_access is not None and (not isinstance(site_access, SiteSessions) or storage_acceptance):
        raise ValueError('explicit_formal_site_access_required')
    if presentation is not None and not isinstance(presentation, Presentation):
        raise ValueError('explicit_cloud_presentation_required')
    if maintenance is not None and (not isinstance(maintenance, CloudMaintenance)
            or maintenance.services is not services or storage_acceptance):
        raise ValueError('explicit_matching_formal_cloud_maintenance_required')
    if release_probe is not None and (maintenance is None or not callable(release_probe)):
        raise ValueError('formal_maintenance_required_for_release_acceptance')

    @asynccontextmanager
    async def lifespan(app):
        owned = model_client is None
        client = model_client or httpx.AsyncClient(trust_env=False, follow_redirects=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4, keepalive_expiry=60))
        async with AsyncExitStack() as cleanup:
            cleanup.callback(services.close)
            if site_access is not None:
                cleanup.callback(site_access.close)
            cleanup.push_async_callback(verifier.aclose)
            if owned:
                cleanup.push_async_callback(client.aclose)
            voice = voice_client or httpx.Client(trust_env=False, follow_redirects=False, timeout=15,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=120))
            if voice_client is None:
                cleanup.callback(voice.close)
            quota = quota_client or httpx.AsyncClient(trust_env=False, follow_redirects=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=60))
            if quota_client is None:
                cleanup.push_async_callback(quota.aclose)
            app.state.resident_cloud_client = client
            app.state.resident_voice_client = voice
            app.state.quota_client = quota
            app.state.gallery_client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                limits=httpx.Limits(max_connections=2, max_keepalive_connections=2, keepalive_expiry=30))
            cleanup.push_async_callback(app.state.gallery_client.aclose)
            app.state.vroid_client = vroid_client or VroidClient()
            if vroid_client is None:
                cleanup.push_async_callback(app.state.vroid_client.close)
            if app.state.vroid_library is not None:
                cleanup.push_async_callback(app.state.vroid_library.close)
            app.state.robot_client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=30))
            cleanup.push_async_callback(app.state.robot_client.aclose)
            cleanup.push_async_callback(app.state.resident_transcription.close)
            cleanup.push_async_callback(app.state.avatar_work.close)
            cleanup.push_async_callback(app.state.model_discovery.close)
            if app.state.gallery_catalogue is not None:
                cleanup.push_async_callback(app.state.gallery_catalogue.close)
            if maintenance is not None:
                maintenance.scheduled = True

                def pending_work():
                    return [item['task'] for item in app.state.resident_transcription.entries.values()
                            if not item['task'].done()] + list(services.residents.search_pending.values()) + list(app.state.avatar_work.pending) + list(app.state.model_discovery.tasks) + (list(app.state.gallery_catalogue.tasks) if app.state.gallery_catalogue else []) + (list(app.state.vroid_library.pending) if app.state.vroid_library else [])

                async def run_maintenance():
                    while not maintenance.gate.stopping:
                        delay = 3600
                        try:
                            await maintenance.cycle(pending_work, after=release_probe)
                        except (OSError, ValueError, RuntimeError, sqlite3.Error):
                            delay = 60  # Read/reconcile durable state; never reset a pending backup.
                        await asyncio.sleep(delay)

                maintenance_task = asyncio.create_task(run_maintenance())

                async def stop_maintenance():
                    maintenance.gate.stopping = True
                    maintenance_task.cancel()
                    try:
                        await maintenance_task
                    except asyncio.CancelledError:
                        pass
                    maintenance.scheduled = False

                cleanup.push_async_callback(stop_maintenance)
            app.state.started = True
            if operations is not None:
                async def push_loop():
                    # Same writer gate as requests/backup; no timer network probes.
                    while True:
                        await asyncio.sleep(30)
                        if maintenance is not None and not await maintenance.gate.enter():
                            continue
                        try:
                            with services.scope():
                                # Shield the bounded sender until it releases the
                                # writer gate, including process cancellation.
                                def resume_delivery():
                                    patrol_ingest.followup.flush_pending()
                                    app.state.staff_push.tick()
                                operation = asyncio.create_task(asyncio.to_thread(resume_delivery))
                                try:
                                    await asyncio.shield(operation)
                                except asyncio.CancelledError:
                                    await operation
                                    raise
                        except (OSError, ValueError, RuntimeError, sqlite3.Error):
                            pass  # Durable cursor remains; no subscription text logged.
                        finally:
                            if maintenance is not None:
                                await maintenance.gate.leave()
                push_task = asyncio.create_task(push_loop())
                async def stop_push():
                    push_task.cancel()
                    await asyncio.gather(push_task, return_exceptions=True)
                cleanup.push_async_callback(stop_push)
            if active_defense.enabled:
                async def defense_relax_loop():
                    while app.state.started:
                        await asyncio.sleep(60)
                        if not app.state.started:
                            break
                        if active_defense.should_relax():
                            ok = await active_defense.set_security_level('medium')
                            if ok:
                                if app.state.security_log is not None:
                                    with suppress(OSError, sqlite3.Error, RuntimeError, ValueError):
                                        await run_in_threadpool(
                                            app.state.security_log.record,
                                            ip='cloudflare-auto',
                                            rule='auto_under_attack_off',
                                            method='PATCH',
                                            path='/settings/security_level',
                                        )
                                _schedule_security_email(
                                    active_email_notifier,
                                    app.state.alert_tasks,
                                    rule='auto_under_attack_off',
                                    ip='cloudflare-auto',
                                    method='PATCH',
                                    path='/settings/security_level',
                                    summary_note='已連續 15 分鐘無新異常，自動將 Cloudflare 恢復至一般防護（medium）。',
                                )
                relax_task = asyncio.create_task(defense_relax_loop())
                async def stop_relax():
                    relax_task.cancel()
                    await asyncio.gather(relax_task, return_exceptions=True)
                cleanup.push_async_callback(stop_relax)
            try:
                yield
            finally:
                app.state.started = False
                tasks = list(services.residents.search_pending.values())
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.started = False
    patrol_ingest = None
    app.state.vroid_library = None
    app.state.security_log = None
    active_limiter = rate_limiter if rate_limiter is not None else RateLimiter()
    app.state.rate_limiter = active_limiter
    active_defense = auto_defense if auto_defense is not None else CloudflareAutoDefense(
        zone_id=os.environ.get('NEIGHBOUR_CF_ZONE_ID', ''),
        api_token=os.environ.get('NEIGHBOUR_CF_AUTO_DEFENSE_TOKEN', ''),
    )
    app.state.auto_defense = active_defense
    active_email_notifier = email_notifier if email_notifier is not None else SecurityEmailNotifier(
        webhook_url=os.environ.get('NEIGHBOUR_ALERT_WEBHOOK_URL', ''),
        webhook_secret=os.environ.get('NEIGHBOUR_ALERT_WEBHOOK_SECRET', ''),
        recipients=os.environ.get('NEIGHBOUR_ALERT_TO', ''),
        enable_rdap=True,
    )
    active_email_notifier.attach_context(auto_defense=active_defense, rate_limiter=active_limiter)
    app.state.email_notifier = active_email_notifier
    app.state.alert_tasks = set()
    if operations is not None:
        from deploy.cloud.case_photo import router as case_photo_router
        from deploy.cloud.patrol_planner import planning_router
        from deploy.cloud.visitor_analytics import VisitorAnalytics, visitor_router
        app.include_router(case_photo_router(services, operations, current_principal, require_staff))
        app.include_router(planning_router(operations, require_staff))
        app.state.visitor_analytics = VisitorAnalytics(operations)
        app.include_router(visitor_router(app.state.visitor_analytics, current_principal, require_staff))
        app.state.security_log = SecurityAuditLog(operations)
        active_email_notifier.attach_context(
            security_log=app.state.security_log,
            visitor_analytics=app.state.visitor_analytics,
        )
        app.include_router(
            security_router(
                app.state.security_log,
                require_staff,
                visitor_analytics=app.state.visitor_analytics,
                origin=origin,
                auto_defense=active_defense,
                email_notifier=active_email_notifier,
            )
        )
        patrol_ingest = PatrolIngest(services, operations)
        app.state.staff_push = StaffPush(operations, services.cases, origin)
        app.include_router(patrol_router(patrol_ingest, require_staff, current_principal))
        app.include_router(push_router(app.state.staff_push, require_staff))
        app.state.vroid_library = Library(operations, lambda: app.state.vroid_client)
        app.include_router(library_router(require_staff, app.state.vroid_library))
    app.state.browser_timings = BrowserTimings()
    app.state.resident_transcription = Transcription(lambda: app.state.resident_cloud_client)
    app.state.avatar_work = AvatarWork()
    app.state.reviewed_models = ReviewedModelImporter()
    app.state.gallery_catalogue = None
    if presentation is not None:
        services.residents.runtime_settings = presentation.runtime
        def model_connection(readonly):
            return services.storage.connect(services.estate.path.as_uri() + ('?mode=ro' if readonly else '?mode=rw'),
                                            uri=True, timeout=20, check_same_thread=False)
        app.include_router(avatar_router(AvatarAssets(model_connection), presentation, require_staff, current_principal,
                                         app.state.avatar_work))
        app.include_router(reviewed_model_router(require_staff, app.state.reviewed_models, app.state.avatar_work))
        app.state.gallery_catalogue = SourceCatalogue(SourceStore(model_connection), lambda: app.state.gallery_client, operations=operations)
        app.include_router(sources_router(require_staff, app.state.gallery_catalogue))

        @app.get('/api/v1/service-desk/airi-services')
        def airi_services():
            require_staff()
            from deploy.cloud.airi_runtime import catalog
            return catalog()

        @app.get(PRESENTATION_PUBLIC_PATH)
        def resident_presentation():
            value = presentation.public()
            credit = app.state.vroid_library.credit(value['airi']['stage_model']) if app.state.vroid_library else None
            credit = credit or app.state.reviewed_models.credit(value['airi']['stage_model'])
            if credit:
                value['model_credit'] = credit
            return value

        @app.get(PRESENTATION_STAFF_PATH)
        def staff_presentation():
            require_staff()
            return presentation.current(refresh=True)

        @app.put(PRESENTATION_STAFF_PATH)
        def save_presentation(payload: PresentationEdit):
            require_staff()
            return presentation.save(payload)
    if site_access is not None:
        @app.post(ACCESS_PATH)
        async def site_login(request: Request, payload: AccessInput):
            if payload.password is None:
                result = await run_in_threadpool(site_access.resident)
            else:
                try:
                    result = await run_in_threadpool(lambda: site_access.login(payload.password))
                except HTTPException:
                    client_host = str(getattr(getattr(request, 'client', None), 'host', '') or '')
                    ip = extract_client_ip_from_headers(request.headers.get, client_host, trust_cf_headers=trust_cf_headers)
                    forensics = {
                        'user_agent': request.headers.get('user-agent', ''),
                        'cf_ray': request.headers.get('cf-ray', ''),
                        'cf_country': request.headers.get('cf-ipcountry', ''),
                        'xff_chain': request.headers.get('x-forwarded-for', ''),
                        'accept_language': request.headers.get('accept-language', ''),
                        'sec_ch_ua_platform': request.headers.get('sec-ch-ua-platform', ''),
                        'sec_ch_ua_model': request.headers.get('sec-ch-ua-model', ''),
                        'host': request.headers.get('host', ''),
                        'origin': request.headers.get('origin', ''),
                    }
                    if app.state.security_log is not None:
                        with suppress(OSError, sqlite3.Error, RuntimeError, ValueError):
                            await run_in_threadpool(
                                app.state.security_log.record,
                                ip=ip,
                                rule='login_fail',
                                method='POST',
                                path=ACCESS_PATH,
                                **forensics,
                            )
                    _schedule_security_email(
                        active_email_notifier,
                        app.state.alert_tasks,
                        rule='login_fail',
                        ip=ip,
                        method='POST',
                        path=ACCESS_PATH,
                        forensics=forensics,
                    )
                    raise
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})
    app.include_router(timing_router(resident_request=verified_resident_request, timings=app.state.browser_timings))
    app.add_middleware(CloudServiceBodyLimit)
    app.add_middleware(CloudVoiceBodyLimit)
    app.add_middleware(CloudTranscriptionBodyLimit)
    app.include_router(transcription_router(app.state.resident_transcription, current_principal))

    @app.exception_handler(RequestValidationError)
    async def validation(_request, _error):
        return JSONResponse({'detail': '請檢查必填內容及字數。'}, status_code=422,
                            headers={'Cache-Control': 'no-store'})

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def unavailable_storage(request, _error):
        # No SQL, paths, keys, request bodies or exception strings in a reply.
        return storage_failure(request)

    @app.middleware('http')
    async def audit(request: Request, call_next):
        private = (private_staff_path(request.url.path, request.method)
                   or request.url.path.startswith('/api/v1/service-desk/vroid/')
                   or request.url.path.startswith('/api/v1/service-desk/visitors/devices/')
                   or request.url.path in (
                       '/api/v1/service-desk/security/rate-limits',
                       '/api/v1/service-desk/security/evidence.json',
                       '/api/v1/service-desk/security/evidence.csv',
                       '/api/v1/service-desk/security/test-alert',
                   )
                   or request.url.path.startswith(REVIEWED_MODELS_PATH)
                   or request.url.path in ('/api/v1/events.csv', QUOTA_PATH, '/api/v1/governance/audit', PRESENTATION_STAFF_PATH) or staff_path(request.url.path))
        identity = None
        if private:
            try:
                identity = await run_in_threadpool(services.journal.begin, request.method, request.url.path,
                                                  'cloud_' + current_principal().role)
            except (OSError, sqlite3.Error):
                return storage_failure(request, not_attempted=True)
        try:
            response = await call_next(request)
        except BaseException:
            if identity is not None:
                try:
                    await run_in_threadpool(services.journal.finish, identity, 500)
                except (OSError, sqlite3.Error):
                    pass  # Keep the durable unfinished intent and original error.
            raise
        if identity is not None:
            try:
                await run_in_threadpool(services.journal.finish, identity, response.status_code)
            except (OSError, sqlite3.Error):
                pass  # Durable intent remains; do not misreport a committed write.
        if request.url.path != '/health':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    @app.get('/health')
    def health():
        ready = (maintenance is not None and maintenance.state['last_success'] is True
                 and not maintenance.gate.blocked and not maintenance.gate.stopping)
        return JSONResponse({'status': 'ready' if ready else 'candidate', 'public_ready': ready, 'site_hardware': False},
                            status_code=503 if services.closed or not app.state.started else 200)

    @app.get('/api/v1/resident/session')
    def session():
        principal = current_principal()
        if principal is None:
            raise HTTPException(401)
        result = {'authenticated': True, 'role': principal.role, 'storage_acceptance': storage_acceptance}
        if maintenance is not None:
            result['governance_supported'] = True
        return result

    @app.get('/api/v1/resident/readiness')
    async def resident_readiness():
        if current_principal() is None:
            raise HTTPException(401)
        from deploy.cloud.airi_runtime import catalog
        if app.state.gallery_catalogue is not None:
            app.state.gallery_catalogue.schedule()
        if app.state.vroid_library is not None and current_principal().role == 'staff':
            app.state.vroid_library.schedule_refresh()
        result = catalog()
        return {'configured': result['configured'], 'check': 'configuration_only',
                'provider_requests': 0, 'site_hardware': False}

    async def strict_completion(payload, *, prompt, context='', client=None, model=GEMMA_MODEL):
        if model != GEMMA_MODEL:
            raise CloudUnavailable('fixed_gemma_only')
        return await cloudflare_gemma.complete(payload, prompt=prompt, context=context, client=client)

    async def chat(payload):
        if payload.get('_local_only'):
            raise HTTPException(503, '這段私人記憶的雲端對話仍待驗證，未轉交其他模型。')
        try:
            return await strict_completion(payload, prompt=RESIDENT_LOCAL_PROMPT,
                context=payload.get('_service_context', ''), client=app.state.resident_cloud_client)
        except CloudUnavailable:
            raise HTTPException(503, 'Gemma 暫時未能回覆，未轉用其他模型。') from None

    static = Path(__file__).resolve().parents[2] / 'edge_hub/static'
    desk = service_desk_router(services.cases, require_staff, static, chat, services.residents,
                               resident_request=verified_resident_request, delivery_scope='cloud_staff_workbench_only',
                               resident_persona=presentation.prompt if presentation is not None else None)
    include_selected(app, desk, ('/api/v1/resident/', '/api/v1/service-desk/'))
    app.include_router(resident_adapter_router(resident_request=verified_resident_request, completion=strict_completion))
    include_selected(app, estate_router(services.estate, require_staff),
        ('/api/v1/service-desk/knowledge', '/api/v1/service-desk/resident-memories'))
    app.include_router(voice_router(lambda text: azure_voice.pcm_chunks(
        text, client=app.state.resident_voice_client), runtime=presentation.runtime if presentation is not None else None,
        options_chunks_factory=lambda text, options: azure_voice.pcm_chunks(
            text, client=app.state.resident_voice_client, options=options),
        staff_preview=lambda: current_principal() is not None and current_principal().role == 'staff'))
    app.include_router(photo_router(services, require_staff))
    app.include_router(staff_router(services, require_staff))
    app.include_router(robot_router(presentation, require_staff, lambda: app.state.robot_client))
    app.state.quotas = CloudQuotas(lambda: app.state.quota_client)
    app.include_router(quota_router(require_staff, app.state.quotas))
    app.state.model_discovery = ModelDiscovery(app.state.quotas, lambda: app.state.quota_client)
    app.include_router(discovery_router(require_staff, app.state.model_discovery))

    if maintenance is not None:
        @app.get('/api/v1/governance/audit')
        def cloud_audit(limit: int = 50):
            require_staff()
            if type(limit) is not int or not 1 <= limit <= 100:
                raise HTTPException(422, '請選擇有效紀錄數目。')
            return {'items': services.journal.recent(limit)}

    @app.get('/api/v1/events.csv')
    def csv_export():
        require_staff()
        try:
            prepared = PreparedEventExport(services.events)
        except ExportPreparationError:
            return JSONResponse({'detail': 'event export temporarily unavailable'}, status_code=503)
        return StreamingResponse(prepared, media_type='text/csv',
            headers={'Content-Disposition': 'attachment; filename="events.csv"'}, background=BackgroundTask(prepared.close))

    return CloudBoundary(app, services, verifier, origin, storage_acceptance=storage_acceptance,
                         web_assets=web_assets, maintenance=maintenance, site_access=site_access,
                         patrol_ingest=patrol_ingest, extra_origins=extra_origins,
                         rate_limiter=active_limiter, security_log=app.state.security_log,
                         trust_cf_headers=trust_cf_headers, auto_defense=active_defense,
                         email_notifier=active_email_notifier)
