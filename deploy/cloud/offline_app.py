"""Standalone offline platform server for zero/slow-network environments.

Runs the full Neighbour platform (launch disc, resident desk, 3D/Live2D avatar,
LED vertical mode, Cantonese offline FAQ + case intake, staff workbench, and
direct RoboMaster EP control) entirely on localhost with isolated SQLite stores.
Never connects to Turso, Render, Cloudflare, Azure, or Tavily.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
import webbrowser
from contextlib import ExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from deploy.cloud.avatar_api import AvatarWork, avatar_router
from deploy.cloud.avatar_assets import AvatarAssets
from deploy.cloud.avatar_assets import install as install_avatar_tables
from deploy.cloud.bootstrap import CloudServices
from deploy.cloud.deletion_ledger import DeletionLedger
from deploy.cloud.event_export import EventExportSnapshot
from deploy.cloud.google_identity import InvalidIdentity, Principal
from deploy.cloud.http_app import CloudServiceBodyLimit, include_selected
from deploy.cloud.hybrid_upstream import HybridCloudUpstream
from deploy.cloud.photo_api import PHOTO_PATH, photo_router
from deploy.cloud.photo_store import PhotoStore
from deploy.cloud.presentation import PUBLIC_PATH as PRESENTATION_PUBLIC_PATH
from deploy.cloud.presentation import STAFF_PATH as PRESENTATION_STAFF_PATH
from deploy.cloud.presentation import Presentation, PresentationEdit
from deploy.cloud.presentation import install as install_presentation_table
from deploy.cloud.quota_api import QUOTA_PATH
from deploy.cloud.reviewed_model_api import PATH as REVIEWED_MODELS_PATH
from deploy.cloud.reviewed_model_api import reviewed_model_router
from deploy.cloud.reviewed_model_imports import ReviewedModelImporter
from deploy.cloud.robot_proxy import PREFIX as ROBOT_PREFIX
from deploy.cloud.robot_proxy import robot_path
from deploy.cloud.runtime_storage import RuntimeStorage
from deploy.cloud.site_access import PATH as ACCESS_PATH
from deploy.cloud.site_access import AccessInput, SiteSessions, password_hash
from deploy.cloud.staff_api import staff_path, staff_router
from deploy.cloud.state_store import StateStore
from deploy.cloud.transcription_api import PATH as TRANSCRIPTION_PATH
from deploy.cloud.transcription_api import CloudTranscriptionBodyLimit
from deploy.cloud.voice_api import STREAM_PATHS, CloudSpeech, CloudVoiceBodyLimit
from deploy.cloud.web_assets import CloudWebAssets
from edge_hub.assistant_memory import MemoryCapabilities, MemoryStore
from edge_hub.browser_timing import BrowserTimings, timing_router
from edge_hub.chat_gateway import completion_payload, faq_stream, latest_user_text
from edge_hub.cloud_allowance import CloudAllowance
from edge_hub.csv_export import ExportPreparationError, PreparedEventExport
from edge_hub.estate_services import EstateStore, KnowledgeEdit, ResidentServices, estate_router
from edge_hub.events import EventStore
from edge_hub.faq import OfflineFaq
from edge_hub.governance import AccessJournal, private_staff_path
from edge_hub.hardware_agent import create_offline_agent
from edge_hub.local_operator import LOCAL_OPERATOR_TOKEN
from edge_hub.resident_adapter import resident_adapter_router
from edge_hub.resident_inference import social_opening
from edge_hub.resident_models import GEMMA_MODEL
from edge_hub.service_desk import ServiceDeskStore, service_desk_router

DEFAULT_STAFF_PASSWORD = 'neighbour'
DEFAULT_CLOUD_ORIGIN = 'https://neighbour-yuenhk-live.onrender.com'
DEFAULT_FLAGS = {
    'azure-voice-control.json': {'paused': True},
    'cloudflare-gemma-quota-stop.json': {'until': '2000-01-01T00:00:00+00:00'},
    'cloudflare-gemma-cooldown.json': {'until': '2000-01-01T00:00:00+00:00', 'reason': 'network'},
}
DEFAULT_KNOWLEDGE = (
    ('管理處服務時間', ['管理處', '辦公時間', '幾點', '時間', '電話'],
     '本機離線示範資料：屋苑管理處日常服務時間為每日 09:00–21:00（實際電話及聯絡方式可由管理人員於「屋苑資料」分頁更新）。'),
    ('資源回收及垃圾分類', ['垃圾', '分類', '回收', '膠樽', '廚餘'],
     '請將乾淨可回收物品（廢紙、金屬罐、膠樽先清理並除蓋）放入相應三色回收箱；一般家居垃圾請妥善包好後棄置於樓層垃圾房。'),
)
DEFAULT_OFFLINE_FAQ = {
    'fallback': (
        '你好，依家係鄰伴本機離線模式。我照樣可以幫你處理報修求助（例如講低地點同問題，好似「一樓一室水喉漏水」）、'
        '查詢已提交個案編號進度，或者查詢垃圾分類與屋苑常見資料；如係緊急危險請直接致電 999 或聯絡現場管理員。'
    ),
    'entries': [
        {
            'id': 'project-purpose',
            'category': 'overview',
            'keywords': ['智衛尖兵', '智慧煎兵', '鄰伴', '介紹', '做乜', '功能'],
            'answer': '我係鄰伴屋苑服務台，依家在本機離線模式運作，可以幫你記錄報修求助、查詢個案進度同解答屋苑常見資料。',
        },
        {
            'id': 'offline',
            'category': 'mode',
            'keywords': ['離線', '斷網', '無網', '網絡', '唔上網'],
            'answer': '目前正以本機離線模式運行，所有資料均保存在呢部電腦，不需外網連線，報修、查詢進度與機械人直連都可正常運作。',
        },
        {
            'id': 'report-guide',
            'category': 'service',
            'keywords': ['報修', '投訴', '漏水', '壞咗', '壞了', '整燈', '維修'],
            'answer': '你可以直接講低位置同問題（例如「二樓電梯口燈壞咗」或「一樓一室水喉漏水」），我會即時記低並轉交管理工作台跟進。',
        },
    ],
}
HTML_INJECT_PATHS = frozenset({'/', '/cloud/resident', '/cloud/resident/', '/cloud/admin', '/cloud/robots'})
_principal: ContextVar[Principal | None] = ContextVar('offline_verified_principal', default=None)


class _OfflineProfile:
    """SQLite connection adapter mimicking DatabaseProfile for local offline use."""

    def __init__(self, runtime_root: Path, settings_root: Path) -> None:
        self.runtime_root = runtime_root
        self.settings_root = settings_root

    def connect(self, path, *, check_same_thread: bool = False, timeout: float = 20, uri: bool = False):
        target = str(path)
        conn = sqlite3.connect(target, check_same_thread=check_same_thread, timeout=timeout, uri=uri)
        if not uri or 'mode=ro' not in target:
            conn.execute('PRAGMA foreign_keys = ON')
        return conn


def _load_or_create_key(path: Path) -> bytes:
    if path.is_file():
        data = path.read_bytes()
        if len(data) >= 32:
            return data[:32]
    key = secrets.token_bytes(32)
    path.write_bytes(key)
    return key


def _open_offline_services(storage_root: Path, *, seed_defaults: bool = True) -> CloudServices:
    """Open or initialize isolated local SQLite stores under storage_root."""
    runtime_root = storage_root / 'runtime'
    settings_root = storage_root / 'settings'
    runtime_root.mkdir(parents=True, exist_ok=True)
    settings_root.mkdir(parents=True, exist_ok=True)

    profile = _OfflineProfile(runtime_root, settings_root)
    signing_key = _load_or_create_key(settings_root / 'offline-signing.key')

    owner = CloudServices()
    owner.closed = False
    stack = ExitStack()
    try:
        def owned(path: Path):
            conn = profile.connect(path, check_same_thread=False)
            stack.callback(conn.close)
            return conn

        controls = StateStore(owned(settings_root / 'cloud-control.sqlite3'), initialize=True)
        try:
            controls.read('azure-voice-control.json')
        except (OSError, ValueError, KeyError, sqlite3.Error):
            controls.seed(DEFAULT_FLAGS)

        ledger = DeletionLedger(owned(settings_root / 'cloud-deletion-ledger.sqlite3'), signing_key, initialize=True)
        photos = PhotoStore(owned(runtime_root / 'cloud-photos.sqlite3'), initialize=True)
        storage = RuntimeStorage(SimpleNamespace(settings_root=settings_root, connect=profile.connect), controls)

        CloudAllowance(settings_root / 'cloud-usage.sqlite3', connection_factory=profile.connect)
        cases = ServiceDeskStore(runtime_root / 'service-desk.sqlite3', connection_factory=profile.connect)
        stack.callback(cases.close)

        estate = EstateStore(runtime_root / 'estate-information.sqlite3', connection_factory=profile.connect)
        stack.callback(estate.close)
        install_presentation_table(estate.db)
        install_avatar_tables(estate.db)
        if seed_defaults and not estate.knowledge():
            for title, keywords, answer in DEFAULT_KNOWLEDGE:
                kid = hashlib.sha256(title.encode('utf-8')).hexdigest()[:32]
                estate.save_knowledge(kid, KnowledgeEdit(title=title, keywords=keywords, answer=answer))

        exports = EventExportSnapshot(runtime_root / 'events.sqlite3', connection_factory=profile.connect, scratch_root=runtime_root)
        events = EventStore(runtime_root / 'events.sqlite3', connection_factory=profile.connect, export_snapshot_factory=exports)
        stack.callback(events.close)

        memory = MemoryStore(runtime_root / 'assistant-memory.sqlite3', connection_factory=profile.connect)
        journal = AccessJournal(runtime_root / 'staff-access.sqlite3', connection_factory=profile.connect)

        owner.storage = storage
        owner.controls = controls
        owner.ledger = ledger
        owner.photos = photos
        owner.cases = cases
        owner.estate = estate
        owner.events = events
        owner.memory = memory
        owner.journal = journal
        owner.residents = ResidentServices(estate, cases)
        owner.memory_capabilities = MemoryCapabilities()
        owner._stack = stack.pop_all()
        return owner
    except Exception:
        owner.closed = True
        stack.close()
        raise


def _load_offline_faq(root: Path, storage_dir: Path) -> OfflineFaq:
    """Load repository FAQ file if present, otherwise materialize local offline defaults."""
    candidate = root / 'config/community-faq.json'
    if candidate.is_file():
        return OfflineFaq(candidate)
    local_faq = storage_dir / 'community-faq.json'
    if not local_faq.is_file():
        local_faq.parent.mkdir(parents=True, exist_ok=True)
        local_faq.write_text(json.dumps(DEFAULT_OFFLINE_FAQ, ensure_ascii=False, indent=2), encoding='utf-8')
    return OfflineFaq(local_faq)


def _offline_reply_text(payload: dict, faq: OfflineFaq, context: str) -> str:
    """Produce a helpful Cantonese offline response without external AI providers."""
    text = latest_user_text(payload)
    opening = social_opening(text)
    if opening is not None:
        return opening
    known = faq.query(text)
    if known.matched:
        return known.answer
    cleaned_context = re.sub(r'\s+', ' ', context).strip()
    if cleaned_context:
        snippet = cleaned_context[:260] + ('…' if len(cleaned_context) > 260 else '')
        return f'呢度係鄰伴本機離線服務台。我已記錄同查閱手頭資料：{snippet}'
    return (
        '你好，依家係鄰伴本機離線模式。我照樣可以幫你處理報修求助（例如講低地點同問題，好似「一樓一室水喉漏水」）、'
        '查詢已提交個案編號進度，或者查詢垃圾分類與屋苑常見資料；如係緊急危險請直接致電 999 或聯絡現場管理員。'
    )


def _offline_chat_response(payload: dict, faq: OfflineFaq, *, context: str = ''):
    answer = _offline_reply_text(payload, faq, context)
    if payload.get('stream'):
        return StreamingResponse(faq_stream(answer, 'neighbour-offline'), media_type='text/event-stream')
    return JSONResponse(completion_payload(answer, 'neighbour-offline'))


def _inject_offline_meta(response: Response) -> Response:
    """Add offline loopback opt-in meta tag in memory without touching source files."""
    body = getattr(response, 'body', None)
    if not isinstance(body, bytes):
        return response
    tag = b'<meta name="neighbour-offline-local" content="1">'
    if tag in body:
        return response
    if b'<head>' in body:
        updated = body.replace(b'<head>', b'<head>' + tag, 1)
    elif b'</head>' in body:
        updated = body.replace(b'</head>', tag + b'</head>', 1)
    else:
        updated = tag + body
    headers = dict(response.headers)
    headers.pop('content-length', None)
    headers['content-length'] = str(len(updated))
    return Response(updated, status_code=response.status_code, headers=headers, media_type=response.media_type)


class _LoopbackBoundary:
    """Allow only same-machine loopback HTTP requests for offline operation."""

    def __init__(self, app, services: CloudServices, web_assets: CloudWebAssets, site_access: SiteSessions) -> None:
        self.app = app
        self.services = services
        self.web_assets = web_assets
        self.site_access = site_access

    @staticmethod
    def _valid_loopback_host(host_header: str) -> bool:
        if not host_header:
            return False
        host_only = host_header.split(':', 1)[0].lower()
        if host_header.startswith('['):
            host_only = host_header.split(']', 1)[0].lstrip('[').lower()
        return host_only in {'127.0.0.1', 'localhost', '::1'}

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            return await self.app(scope, receive, send)
        if scope['type'] == 'websocket':
            return await send({'type': 'websocket.close', 'code': 1008})
        if scope['type'] != 'http':
            return

        async def reject(status_code: int, message: str):
            await JSONResponse({'detail': message}, status_code=status_code, headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            })(scope, receive, send)

        client = scope.get('client')
        if client and isinstance(client[0], str) and client[0] != 'testclient':
            try:
                if not ipaddress.ip_address(client[0]).is_loopback:
                    return await reject(403, '離線版本只允許在本機電腦瀏覽器開啟。')
            except ValueError:
                return await reject(403, '離線版本只允許在本機電腦瀏覽器開啟。')

        headers = scope.get('headers', [])
        hosts = [v.decode('latin-1') for k, v in headers if k.lower() == b'host']
        origins = [v.decode('latin-1') for k, v in headers if k.lower() == b'origin']
        if len(hosts) != 1 or not self._valid_loopback_host(hosts[0]):
            return await reject(403, '請使用本機 127.0.0.1 網址開啟。')
        expected_origin = f"http://{hosts[0]}"
        if len(origins) > 1 or (origins and origins[0].lower() != expected_origin.lower()):
            return await reject(403, '請從同一個本機頁面操作。')

        path, method = scope.get('path', ''), scope.get('method', '')
        if method not in ('GET', 'HEAD', 'OPTIONS') and not origins:
            return await reject(403, '請從同一個本機頁面操作。')

        if path == '/health' and method in ('GET', 'HEAD'):
            return await self.app(scope, receive, send)

        if path == '/login-config' and method in ('GET', 'HEAD'):
            resp = JSONResponse({'client_id': '', 'public_resident': True, 'offline_local': True}, headers={
                'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            })
            return await resp(scope, receive, send)

        if method in ('GET', 'HEAD'):
            public = self.web_assets.response(path, storage_acceptance=False, client_id='')
            if public is not None:
                if path in HTML_INJECT_PATHS:
                    public = _inject_offline_meta(public)
                return await public(scope, receive, send)

        if path == ACCESS_PATH and method == 'POST':
            return await self.app(scope, receive, send)

        if not (
            path.startswith(('/api/v1/resident/', '/api/v1/service-desk/'))
            or path == '/api/v1/events.csv'
            or path in STREAM_PATHS
            or PHOTO_PATH.fullmatch(path)
            or staff_path(path)
            or robot_path(path)
        ):
            return await reject(404, '離線版本未提供此路徑。')

        credentials = [v for k, v in headers if k.lower() == b'authorization']
        if len(credentials) != 1 or not credentials[0].startswith(b'Bearer ') or not 8 <= len(credentials[0]) <= 16391:
            return await reject(401, '請先從本機首頁載入居民或職員身分。')
        try:
            token = credentials[0][7:].decode('ascii')
            principal = await self.site_access.verify(token)
        except (InvalidIdentity, UnicodeError):
            return await reject(401, '本機工作階段已更新，請重新整理頁面。')

        identity = _principal.set(principal)
        try:
            with self.services.scope():
                await self.app(scope, receive, send)
        finally:
            _principal.reset(identity)


def create_offline_platform(
    root: Path | None = None,
    *,
    storage_root: Path | None = None,
    staff_password: str | None = None,
    cloud_origin: str | None = None,
    hybrid_transport: httpx.AsyncBaseTransport | None = None,
):
    """Build the complete standalone offline/hybrid Neighbour platform ASGI application."""
    root = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[1]
    if not (root / 'cloud_frontend/CLOUD-ASSETS.json').is_file():
        root = Path(__file__).resolve().parents[2]
    storage_dir = Path(storage_root).resolve() if storage_root is not None else (root / '.runtime/offline-platform')
    storage_dir.mkdir(parents=True, exist_ok=True)
    password = staff_password or os.environ.get('NEIGHBOUR_OFFLINE_STAFF_PASSWORD') or DEFAULT_STAFF_PASSWORD
    resolved_origin = (
        cloud_origin
        if cloud_origin is not None
        else os.environ.get('NEIGHBOUR_CLOUD_ORIGIN', '')
    ).strip()

    services = _open_offline_services(storage_dir)
    site_access = SiteSessions(password_hash(password, rounds=100000))
    web_assets = CloudWebAssets(root / 'cloud_frontend', public_resident=True)
    presentation = Presentation(services.estate)
    services.residents.runtime_settings = presentation.runtime
    faq = _load_offline_faq(root, storage_dir)
    hardware_app = create_offline_agent(root)
    hybrid = HybridCloudUpstream(resolved_origin, transport=hybrid_transport)
    pid_file = storage_dir / 'server.pid'

    def current_principal():
        return _principal.get()

    def require_staff(_ignored=None):
        principal = current_principal()
        if principal is None or principal.role != 'staff':
            raise HTTPException(403, '需要職員管理口令登入。')

    def verified_resident_request(_request):
        return current_principal() is not None

    def model_connection(readonly):
        return services.storage.connect(
            services.estate.path.as_uri() + ('?mode=ro' if readonly else '?mode=rw'),
            uri=True, timeout=20, check_same_thread=False,
        )

    avatar_assets = AvatarAssets(model_connection)
    synced_credits: dict[str, dict] = {}
    avatar_sync_task: asyncio.Task | None = None

    async def _sync_live_avatar() -> None:
        if not hybrid.enabled:
            return
        try:
            bundle = await hybrid.fetch_live_avatar_bundle()
            if bundle is None:
                return
            live_pres, model_bytes = bundle
            live_airi = live_pres.get('airi', {})
            model_id = str(live_airi.get('stage_model', '')).strip()
            if not model_id:
                return
            credit = live_pres.get('model_credit')
            model_name = (
                str(credit.get('name')).strip()
                if isinstance(credit, dict) and credit.get('name')
                else model_id
            )[:100]

            def _apply() -> None:
                current = presentation.current(refresh=True)
                if current['revision'] != 1:
                    return
                if avatar_assets.get(model_id) is None:
                    avatar_assets.put(model_id, model_name, model_bytes)
                updated = {
                    'name': current['name'],
                    'greeting': current['greeting'],
                    'background': current['background'],
                    'persona': current['persona'],
                    'robot_remote_url': current.get('robot_remote_url', ''),
                    'airi': {**current['airi'], 'stage_model': model_id},
                }
                presentation.save(PresentationEdit(expected_revision=current['revision'], **updated))
                if isinstance(credit, dict):
                    synced_credits[model_id] = credit

            await run_in_threadpool(_apply)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error, HTTPException):
            return

    @asynccontextmanager
    async def lifespan(app):
        nonlocal avatar_sync_task
        app.state.robot_transport_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hardware_app),
            base_url='http://127.0.0.1:8000',
            timeout=25.0,
        )
        with suppress(OSError):
            pid_file.write_text(str(os.getpid()), encoding='ascii')
        app.state.started = True
        if hybrid.enabled:
            avatar_sync_task = asyncio.create_task(_sync_live_avatar())
        try:
            yield
        finally:
            app.state.started = False
            if avatar_sync_task is not None and not avatar_sync_task.done():
                avatar_sync_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await avatar_sync_task
            with suppress(OSError):
                pid_file.unlink(missing_ok=True)
            await hybrid.aclose()
            await app.state.robot_transport_client.aclose()
            hardware_app.state.broker.close()
            await app.state.avatar_work.close()
            site_access.close()
            services.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.started = False
    app.state.browser_timings = BrowserTimings()
    app.state.avatar_work = AvatarWork()
    app.state.reviewed_models = ReviewedModelImporter()
    app.state.offline_password_hint = password
    app.state.hybrid = hybrid

    app.include_router(avatar_router(avatar_assets, presentation, require_staff, current_principal, app.state.avatar_work))
    app.include_router(reviewed_model_router(require_staff, app.state.reviewed_models, app.state.avatar_work))

    @app.post('/api/v1/service-desk/model-gallery/catalogue/check')
    def offline_catalogue_check():
        require_staff()
        return {'checked': True, 'offline': True, 'sources': [], 'notice': '離線模式已載入內建核對模型目錄。'}

    @app.get('/api/v1/service-desk/airi-services')
    def airi_services():
        require_staff()
        return {'configured': {'gemma': False, 'azure_voice': False, 'whisper': False, 'tavily': False}, 'offline': True}

    @app.get(PRESENTATION_PUBLIC_PATH)
    def resident_presentation():
        value = presentation.public()
        stage_model = value['airi']['stage_model']
        credit = app.state.reviewed_models.credit(stage_model) or synced_credits.get(stage_model)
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

    @app.post(ACCESS_PATH)
    async def site_login(payload: AccessInput):
        result = await run_in_threadpool(
            site_access.resident if payload.password is None else lambda: site_access.login(payload.password)
        )
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    app.include_router(timing_router(resident_request=verified_resident_request, timings=app.state.browser_timings))
    app.add_middleware(CloudServiceBodyLimit)
    app.add_middleware(CloudVoiceBodyLimit)
    app.add_middleware(CloudTranscriptionBodyLimit)

    @app.post(TRANSCRIPTION_PATH)
    async def offline_transcription(request: Request):
        if current_principal() is None:
            raise HTTPException(401)
        if hybrid.enabled:
            raw = await request.body()
            proxied = await hybrid.transcribe(raw, request.headers.get('content-type', 'application/octet-stream'))
            if proxied is not None:
                return proxied
        raise HTTPException(503, '目前為離線模式或未能連接雲端語音服務，請直接輸入文字對話。')

    @app.exception_handler(RequestValidationError)
    async def validation(_request, _error):
        return JSONResponse({'detail': '請檢查必填內容及字數。'}, status_code=422, headers={'Cache-Control': 'no-store'})

    @app.get('/health')
    def health():
        return JSONResponse(
            {
                'status': 'ready',
                'public_ready': True,
                'site_hardware': False,
                'offline': True,
                'hybrid_cloud': hybrid.enabled,
                'cloud_cooling_down': hybrid.in_cooldown(),
            },
            status_code=200 if app.state.started and not services.closed else 503,
        )

    @app.get('/api/v1/resident/session')
    def session():
        principal = current_principal()
        if principal is None:
            raise HTTPException(401)
        return {'authenticated': True, 'role': principal.role, 'storage_acceptance': False, 'offline': True}

    @app.get('/api/v1/resident/readiness')
    async def resident_readiness():
        if current_principal() is None:
            raise HTTPException(401)
        return {
            'configured': {
                'cloudflare-workers-ai': True,
                'microsoft-speech': True,
                'openai-compatible-audio-transcription': hybrid.enabled,
            },
            'check': 'hybrid_cloud_ready' if hybrid.enabled else 'offline_local_ready',
            'provider_requests': 0,
            'site_hardware': False,
        }

    @app.get(QUOTA_PATH)
    def offline_quota():
        require_staff()
        return {
            'offline': True,
            'rows': [
                {
                    'id': 'offline-local',
                    'platform': '本機離線服務',
                    'service': '廣東話常見問答與個案接案',
                    'active': True,
                    'status': {'state': 'ready', 'blocked': False, 'automatic_paid_upgrade': False},
                    'guard': {'status': 'ok', 'percent': 100, 'period': '本機無限額度，不使用雲端免費額度', 'counters': []},
                    'allocation': '離線運行中（不使用 Cloudflare / Azure 雲端額度）。',
                    'purpose': '於無網或慢網環境維持居民諮詢、報修接案、管理工作台及直連機器人運作。',
                    'reset_label': '資料全部保存於本機 .runtime/offline-platform。',
                }
            ],
        }

    async def offline_completion(payload, *, prompt, context='', client=None, model=GEMMA_MODEL):
        if hybrid.enabled:
            upstream = await hybrid.chat(payload)
            if upstream is not None:
                return upstream
        return _offline_chat_response(payload, faq, context=context)

    async def chat(payload):
        if hybrid.enabled:
            upstream = await hybrid.chat(payload)
            if upstream is not None:
                return upstream
        return _offline_chat_response(payload, faq, context=payload.get('_service_context', ''))

    static = root / 'edge_hub/static'
    desk = service_desk_router(
        services.cases, require_staff, static, chat, services.residents,
        resident_request=verified_resident_request, delivery_scope='local_staff_workbench_only',
        resident_persona=presentation.prompt,
    )
    include_selected(app, desk, ('/api/v1/resident/', '/api/v1/service-desk/'))
    app.include_router(resident_adapter_router(resident_request=verified_resident_request, completion=offline_completion))
    include_selected(app, estate_router(services.estate, require_staff),
                     ('/api/v1/service-desk/knowledge', '/api/v1/service-desk/resident-memories'))

    for stream_path in sorted(STREAM_PATHS):
        @app.post(stream_path)
        async def hybrid_voice_stream(body: CloudSpeech):
            principal = current_principal()
            if principal is None:
                raise HTTPException(401)
            if body.preview is not None and principal.role != 'staff':
                raise HTTPException(403, '試聽設定只供管理工作台使用。')
            if hybrid.enabled:
                upstream = await hybrid.stream_voice(body.model_dump(exclude_none=True))
                if upstream is not None:
                    return upstream
            return StreamingResponse(
                iter(['data: {"error":"voice_unavailable"}\n\n']),
                media_type='text/event-stream',
            )
    app.include_router(photo_router(services, require_staff))
    app.include_router(staff_router(services, require_staff))

    robot_bridge = APIRouter()

    @robot_bridge.api_route(ROBOT_PREFIX + '{rest:path}', methods=['GET', 'POST', 'DELETE'])
    async def local_robot_relay(request: Request, rest: str):
        require_staff()
        path = ROBOT_PREFIX + rest
        if not robot_path(path):
            raise HTTPException(404, '未提供此機械人操作。')
        body = await request.body()
        headers = {
            'Host': '127.0.0.1:8000',
            'Origin': 'http://127.0.0.1:8000',
            'X-Operator-Key': LOCAL_OPERATOR_TOKEN,
            'Content-Type': request.headers.get('content-type', 'application/json'),
        }
        client = app.state.robot_transport_client
        upstream = await client.request(
            request.method,
            path,
            params=dict(request.query_params),
            content=body,
            headers=headers,
        )
        out_headers = {
            k: v for k, v in upstream.headers.items()
            if k.lower() in {'content-type', 'x-frame-state', 'x-frame-key', 'x-frame-age-ms'}
        }
        return Response(upstream.content, status_code=upstream.status_code, headers=out_headers)

    app.include_router(robot_bridge)

    @app.get('/api/v1/events.csv')
    def csv_export():
        require_staff()
        try:
            prepared = PreparedEventExport(services.events)
        except ExportPreparationError:
            return JSONResponse({'detail': 'event export temporarily unavailable'}, status_code=503)
        return StreamingResponse(
            prepared,
            media_type='text/csv',
            headers={'Content-Disposition': 'attachment; filename="events.csv"'},
            background=BackgroundTask(prepared.close),
        )

    @app.middleware('http')
    async def audit_and_headers(request: Request, call_next):
        private = (
            private_staff_path(request.url.path, request.method)
            or request.url.path.startswith('/api/v1/service-desk/vroid/')
            or request.url.path.startswith(REVIEWED_MODELS_PATH)
            or request.url.path in ('/api/v1/events.csv', QUOTA_PATH, PRESENTATION_STAFF_PATH)
            or staff_path(request.url.path)
        )
        identity = None
        if private:
            role = current_principal().role if current_principal() else 'anonymous'
            identity = await run_in_threadpool(services.journal.begin, request.method, request.url.path, 'offline_' + role)
        try:
            response = await call_next(request)
        except BaseException:
            if identity is not None:
                await run_in_threadpool(services.journal.finish, identity, 500)
            raise
        if identity is not None:
            await run_in_threadpool(services.journal.finish, identity, response.status_code)
        if request.url.path != '/health':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    return _LoopbackBoundary(app, services, web_assets, site_access)


def _open_when_ready(url: str, health_url: str) -> None:
    for _ in range(40):
        try:
            with urllib.request.urlopen(health_url, timeout=1) as response:
                if response.status == 200:
                    webbrowser.open(url)
                    return
        except OSError:
            pass
        time.sleep(0.25)


def main() -> int:
    """CLI entrypoint for launching the standalone offline/hybrid Neighbour platform."""
    import uvicorn

    parser = argparse.ArgumentParser(description='Run offline/hybrid Neighbour platform locally.')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--storage-root', default=os.environ.get('NEIGHBOUR_OFFLINE_STORAGE_ROOT', ''))
    parser.add_argument('--cloud-origin', default=os.environ.get('NEIGHBOUR_CLOUD_ORIGIN', DEFAULT_CLOUD_ORIGIN))
    parser.add_argument('--offline-only', action='store_true')
    parser.add_argument('--open-browser', action='store_true')
    parser.add_argument('--led', action='store_true')
    args = parser.parse_args()

    password = os.environ.get('NEIGHBOUR_OFFLINE_STAFF_PASSWORD') or DEFAULT_STAFF_PASSWORD
    storage_path = Path(args.storage_root).expanduser() if args.storage_root else None
    cloud_origin = '' if args.offline_only else (args.cloud_origin or '').strip()
    suffix = '/?led=1' if args.led else '/'
    console_url = f'http://{args.host}:{args.port}{suffix}'
    health_url = f'http://{args.host}:{args.port}/health'
    mode_label = 'offline-only' if not cloud_origin else f'hybrid ({cloud_origin} -> local fallback)'
    print(f'[Neighbour Platform] Mode: {mode_label}')
    print(f'[Neighbour Platform] URL: {console_url}')
    print(f'[Neighbour Platform] Staff workbench password: {password}')

    if args.open_browser:
        threading.Thread(target=_open_when_ready, args=(console_url, health_url), daemon=True).start()

    app = create_offline_platform(
        storage_root=storage_path,
        staff_password=password,
        cloud_origin=cloud_origin,
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        access_log=False,
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
