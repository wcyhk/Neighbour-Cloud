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
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
import webbrowser
from contextlib import ExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from deploy.cloud.airi_runtime import AiriRuntime
from deploy.cloud.auto_updater import (
    check_and_stage_update,
    read_installed_version,
    read_staged_update,
)
from deploy.cloud.avatar_api import RESIDENT as AVATAR_RESIDENT_PATH
from deploy.cloud.avatar_api import AvatarWork, avatar_router
from deploy.cloud.avatar_assets import MODEL_ID, AvatarAssets, model_digest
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
from deploy.cloud.presentation import AiriCharacter, AiriPreferences, Presentation, PresentationEdit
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
from deploy.cloud.sync_store import SyncStore
from deploy.cloud.transcription_api import PATH as TRANSCRIPTION_PATH
from deploy.cloud.transcription_api import CloudTranscriptionBodyLimit
from deploy.cloud.visitor_analytics import DeviceLabelInput, VisitInput, sanitize_text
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
from edge_hub.service_desk import ResidentChat, ServiceDeskStore, service_desk_router

DEFAULT_STAFF_PASSWORD = 'neighbour'
DEFAULT_CLOUD_ORIGIN = 'https://neighbour-yuenhk-live.onrender.com'
PRESENTATION_CACHE_TTL_SECONDS = 600.0
BACKGROUND_LOOP_INTERVAL_SECONDS = 60.0
UPDATE_CHECK_INITIAL_DELAY_SECONDS = 45.0
UPDATE_CHECK_INTERVAL_SECONDS = 21600.0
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
_token_key: ContextVar[str | None] = ContextVar('offline_bearer_token_key', default=None)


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
        token_digest = _token_key.set(hashlib.sha256(token.encode('ascii')).hexdigest())
        try:
            with self.services.scope():
                await self.app(scope, receive, send)
        finally:
            _token_key.reset(token_digest)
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
    sync_store = SyncStore(storage_dir / 'runtime/offline-sync.sqlite3')
    pid_file = storage_dir / 'server.pid'
    cloud_staff_tokens: dict[str, str] = {}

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
    model_downloads: dict[str, asyncio.Task[bytes | None]] = {}
    model_dl_lock = asyncio.Lock()
    pres_sync_lock = asyncio.Lock()
    flush_lock = asyncio.Lock()
    last_pres_check = [0.0]
    bg_tasks: set[asyncio.Task] = set()
    sync_loop_task: asyncio.Task | None = None

    def _track_bg(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
        return task

    def _persist_live_presentation(live_pres: dict) -> None:
        current = presentation.current(refresh=True)
        live_airi = live_pres.get('airi') or {}
        model_id = str(live_airi.get('stage_model') or current['airi']['stage_model']).strip()
        if model_id.startswith(('cloud-live2d-', 'cloud-vrm-', 'cloud-rigby-')) and avatar_assets.get(model_id) is None:
            return
        raw_runtime = live_airi.get('runtime') or current['airi']['runtime']
        try:
            runtime_obj = AiriRuntime.model_validate(raw_runtime)
        except (ValueError, TypeError):
            runtime_obj = AiriRuntime.model_validate(current['airi']['runtime'])
        raw_card = live_airi.get('card') or current['airi'].get('card')
        card_obj = None
        if isinstance(raw_card, dict):
            try:
                card_obj = AiriCharacter.model_validate(raw_card)
            except (ValueError, TypeError):
                card_obj = None
        bg = live_pres.get('background', current['background'])
        if bg not in ('mint', 'sky', 'warm'):
            bg = current['background']
        scene_bg = live_airi.get('scene_background', current['airi'].get('scene_background', 'none'))
        if scene_bg not in ('none', 'builtin:cozy-tea-corner', 'builtin:cute-streaming-room'):
            scene_bg = 'none'
        try:
            edit = PresentationEdit(
                expected_revision=current['revision'],
                name=str(live_pres.get('name') or current['name'])[:40],
                greeting=str(live_pres.get('greeting') or current['greeting'])[:200],
                persona=current['persona'],
                background=bg,
                robot_remote_url=current.get('robot_remote_url', ''),
                airi=AiriPreferences(
                    stage_model=model_id,
                    scene_background=scene_bg,
                    card=card_obj,
                    runtime=runtime_obj,
                ),
            )
            presentation.save(edit)
            services.residents.runtime_settings = presentation.runtime
        except (ValueError, TypeError, sqlite3.Error, HTTPException):
            return

    async def _ensure_model_cached(model_id: str, model_name: str | None = None) -> bytes | None:
        existing = await run_in_threadpool(avatar_assets.get, model_id)
        if existing is not None:
            return existing
        if not hybrid.enabled or MODEL_ID.fullmatch(model_id) is None:
            return None

        async with model_dl_lock:
            existing = await run_in_threadpool(avatar_assets.get, model_id)
            if existing is not None:
                return existing
            task = model_downloads.get(model_id)
            if task is None or task.done():
                async def _download() -> bytes | None:
                    raw = await hybrid.fetch_live_model_bytes(model_id)
                    if raw is None:
                        return None
                    label = (model_name or model_id).strip()[:100] or model_id

                    def _save() -> bytes:
                        if avatar_assets.get(model_id) is None:
                            avatar_assets.put(model_id, label, raw)
                        cached_pres = sync_store.get_live_presentation()
                        if cached_pres and str(cached_pres.get('airi', {}).get('stage_model', '')) == model_id:
                            _persist_live_presentation(cached_pres)
                        return raw

                    try:
                        return await run_in_threadpool(_save)
                    except (ValueError, OSError, sqlite3.Error):
                        return raw

                task = asyncio.create_task(_download())
                model_downloads[model_id] = task

        try:
            return await asyncio.shield(task)
        except (asyncio.CancelledError, OSError, ValueError, RuntimeError):
            return None

    async def _sync_live_presentation(force: bool = False) -> dict | None:
        if not hybrid.enabled or hybrid.in_cooldown():
            return None
        now = time.monotonic()
        if not force and now - last_pres_check[0] < PRESENTATION_CACHE_TTL_SECONDS and sync_store.has_synced_presentation():
            return sync_store.get_live_presentation()
        async with pres_sync_lock:
            now = time.monotonic()
            if not force and now - last_pres_check[0] < PRESENTATION_CACHE_TTL_SECONDS and sync_store.has_synced_presentation():
                return sync_store.get_live_presentation()
            live_pres = await hybrid.fetch_live_presentation()
            last_pres_check[0] = time.monotonic()
            if live_pres is None:
                return None
            await run_in_threadpool(sync_store.save_live_presentation, live_pres)
            model_id = str(live_pres.get('airi', {}).get('stage_model', '')).strip()
            credit = live_pres.get('model_credit')
            model_name = str(credit.get('name')) if isinstance(credit, dict) and credit.get('name') else model_id
            if model_id.startswith(('cloud-vrm-', 'cloud-live2d-', 'cloud-rigby-')):
                cached = await run_in_threadpool(avatar_assets.get, model_id)
                if cached is None:
                    _track_bg(_ensure_model_cached(model_id, model_name))
                else:
                    await run_in_threadpool(_persist_live_presentation, live_pres)
            else:
                await run_in_threadpool(_persist_live_presentation, live_pres)
            return live_pres

    async def _flush_pending_offline_cases(force: bool = False) -> int:
        if not hybrid.enabled:
            return 0
        if force:
            hybrid.reset_cooldown()
        elif hybrid.in_cooldown():
            return 0
        async with flush_lock:
            pending = await run_in_threadpool(sync_store.list_pending)
            if not pending:
                return 0
            synced_count = 0
            for item in pending:
                if hybrid.in_cooldown():
                    break
                ok, code = await hybrid.replay_resident_chat(item['payload'])
                if ok:
                    await run_in_threadpool(sync_store.mark_synced, item['submission_id'])
                    synced_count += 1
                else:
                    await run_in_threadpool(sync_store.record_error, item['submission_id'], f'http_{code}')
                    if code == 0 or code >= 500:
                        break
            return synced_count

    def _mirror_knowledge_to_local(items: list[dict]) -> None:
        sync_store.save_mirror('knowledge', {'items': items})
        with services.estate.lock, services.estate.db:
            now = int(time.time() * 1000)
            for row in items:
                kid = str(row.get('id') or '').strip()
                if not re.fullmatch(r'[a-f0-9]{32}', kid):
                    continue
                services.estate.db.execute(
                    'INSERT INTO estate_knowledge VALUES (?,?,?,?,?,?,?) '
                    'ON CONFLICT(id) DO UPDATE SET title=excluded.title,keywords=excluded.keywords,'
                    'answer=excluded.answer,enabled=excluded.enabled,revision=excluded.revision,updated_ms=excluded.updated_ms',
                    (
                        kid,
                        str(row.get('title') or '')[:120],
                        json.dumps(row.get('keywords') or [], ensure_ascii=True),
                        str(row.get('answer') or '')[:4000],
                        int(bool(row.get('enabled', True))),
                        int(row.get('revision') or 1),
                        int(row.get('updated_ms') or now),
                    ),
                )
            services.estate._facts_version = None

    def _merge_requests_with_mirror(local_payload: dict, mirror_payload: dict | None) -> dict:
        local_items = list(local_payload.get('items') or [])
        pending_ids = {item['submission_id'] for item in sync_store.list_pending(200)}
        seen_ids: set[str] = set()
        seen_subs: set[str] = set()
        merged: list[dict] = []
        for item in local_items:
            cid = str(item.get('id') or '')
            if cid:
                seen_ids.add(cid)
            sub_id = str(item.get('submission_id') or '')
            if sub_id:
                seen_subs.add(sub_id)
            enriched = dict(item)
            if sub_id in pending_ids:
                enriched['sync_pending'] = True
            merged.append(enriched)
        for item in (mirror_payload or {}).get('items') or []:
            cid = str(item.get('id') or '')
            sub_id = str(item.get('submission_id') or '')
            if (cid and cid in seen_ids) or (sub_id and sub_id in seen_subs):
                continue
            merged.append(item)
        merged.sort(key=lambda r: int(r.get('updated_at_ms') or r.get('created_at_ms') or 0), reverse=True)
        out = dict(local_payload)
        out['items'] = merged
        out['total'] = max(int(local_payload.get('total') or 0), len(merged))
        return out

    async def _background_sync_loop() -> None:
        update_checked_at = 0.0
        boot_at = time.monotonic()
        while app.state.started:
            with suppress(asyncio.CancelledError):
                await asyncio.sleep(BACKGROUND_LOOP_INTERVAL_SECONDS)
                if not app.state.started:
                    break
                if hybrid.enabled:
                    try:
                        if await run_in_threadpool(sync_store.pending_count) > 0:
                            await _flush_pending_offline_cases()
                        now = time.monotonic()
                        if (
                            (root / 'VERSION.txt').is_file()
                            and now - boot_at >= UPDATE_CHECK_INITIAL_DELAY_SECONDS
                            and (update_checked_at == 0.0 or now - update_checked_at >= UPDATE_CHECK_INTERVAL_SECONDS)
                        ):
                            update_checked_at = now
                            await check_and_stage_update(root, storage_dir)
                    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
                        pass

    @asynccontextmanager
    async def lifespan(app):
        nonlocal sync_loop_task
        app.state.robot_transport_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=hardware_app),
            base_url='http://127.0.0.1:8000',
            timeout=25.0,
        )
        with suppress(OSError):
            pid_file.write_text(str(os.getpid()), encoding='ascii')
        app.state.started = True
        if hybrid.enabled:
            _track_bg(_sync_live_presentation(force=False))
            sync_loop_task = asyncio.create_task(_background_sync_loop())
        try:
            yield
        finally:
            app.state.started = False
            if sync_loop_task is not None and not sync_loop_task.done():
                sync_loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await sync_loop_task
            for task in list(bg_tasks) + list(model_downloads.values()):
                if not task.done():
                    task.cancel()
                with suppress(asyncio.CancelledError, OSError, ValueError, RuntimeError):
                    await task
            with suppress(OSError):
                pid_file.unlink(missing_ok=True)
            await hybrid.aclose()
            await app.state.robot_transport_client.aclose()
            hardware_app.state.broker.close()
            await app.state.avatar_work.close()
            sync_store.close()
            site_access.close()
            services.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.started = False
    app.state.browser_timings = BrowserTimings()
    app.state.avatar_work = AvatarWork()
    app.state.reviewed_models = ReviewedModelImporter()
    app.state.offline_password_hint = password
    app.state.hybrid = hybrid
    app.state.sync_store = sync_store

    @app.get(AVATAR_RESIDENT_PATH + '/{identity}')
    async def download_avatar_with_cloud_cache(identity: str):
        principal = current_principal()
        if principal is None:
            raise HTTPException(401, '需要平台登入狀態。')
        if MODEL_ID.fullmatch(identity) is None:
            raise HTTPException(404, '模型不存在。')
        content = await run_in_threadpool(avatar_assets.get, identity)
        if content is None and hybrid.enabled:
            live_pres = await run_in_threadpool(sync_store.get_live_presentation)
            credit = (live_pres or {}).get('model_credit') or {}
            model_name = str(credit.get('name') or identity)
            content = await _ensure_model_cached(identity, model_name)
        if content is None:
            raise HTTPException(404, '模型不存在。')
        vrm = identity.startswith('cloud-vrm-')
        return Response(
            content,
            media_type='model/gltf-binary' if vrm else 'application/zip',
            headers={
                'Cache-Control': 'no-store',
                'X-Content-Type-Options': 'nosniff',
                'Content-Disposition': 'attachment; filename="model.vrm"' if vrm else 'attachment; filename="model.zip"',
                'X-Model-SHA256': model_digest(identity),
            },
        )

    app.include_router(avatar_router(avatar_assets, presentation, require_staff, current_principal, app.state.avatar_work))
    app.include_router(reviewed_model_router(require_staff, app.state.reviewed_models, app.state.avatar_work))

    @app.get('/api/v1/service-desk/sync-status')
    def sync_status():
        require_staff()
        token_key = _token_key.get()
        live = sync_store.get_live_presentation()
        return {
            'hybrid_cloud': hybrid.enabled,
            'cloud_cooling_down': hybrid.in_cooldown(),
            'cloud_staff_session': bool(token_key and token_key in cloud_staff_tokens),
            'pending_sync_count': sync_store.pending_count(),
            'synced_live_model': (live or {}).get('airi', {}).get('stage_model', ''),
        }

    @app.post('/api/v1/service-desk/sync-now')
    async def sync_now():
        require_staff()
        flushed = await _flush_pending_offline_cases(force=True)
        live = await _sync_live_presentation(force=True)
        return {
            'flushed': flushed,
            'pending_sync_count': sync_store.pending_count(),
            'synced_live_model': (live or {}).get('airi', {}).get('stage_model', ''),
        }

    @app.post('/api/v1/service-desk/model-gallery/catalogue/check')
    def offline_catalogue_check():
        require_staff()
        return {'checked': True, 'offline': True, 'sources': [], 'notice': '離線模式已載入內建核對模型目錄。'}

    @app.get('/api/v1/service-desk/airi-services')
    def airi_services():
        require_staff()
        return {
            'configured': {
                'gemma': hybrid.enabled,
                'azure_voice': hybrid.enabled,
                'whisper': hybrid.enabled,
                'tavily': hybrid.enabled,
            },
            'offline': not hybrid.enabled,
            'hybrid': hybrid.enabled,
        }

    @app.get(PRESENTATION_PUBLIC_PATH)
    async def resident_presentation():
        cached = await run_in_threadpool(sync_store.get_live_presentation)
        if cached is None and hybrid.enabled and not hybrid.in_cooldown():
            fetched = await _sync_live_presentation(force=True)
            if fetched is not None:
                cached = fetched
        elif hybrid.enabled and not hybrid.in_cooldown():
            _track_bg(_sync_live_presentation(force=False))

        if cached is not None:
            return cached

        value = presentation.public()
        stage_model = value['airi']['stage_model']
        credit = app.state.reviewed_models.credit(stage_model)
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
        saved = presentation.save(payload)
        services.residents.runtime_settings = presentation.runtime
        sync_store.save_live_presentation(presentation.public())
        return saved

    @app.post(ACCESS_PATH)
    async def site_login(payload: AccessInput):
        if payload.password is None:
            result = await run_in_threadpool(site_access.resident)
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})

        cloud_auth = None
        if hybrid.enabled:
            cloud_auth = await hybrid.staff_login(payload.password)

        if isinstance(cloud_auth, dict) and cloud_auth.get('role') == 'staff':
            def _issue_bound_staff() -> dict:
                with site_access.lock:
                    local_res = site_access._issue('staff')
                digest = hashlib.sha256(local_res['token'].encode('ascii')).hexdigest()
                cloud_staff_tokens[digest] = cloud_auth['token']
                return local_res

            result = await run_in_threadpool(_issue_bound_staff)
            result['cloud_synced'] = True
            _track_bg(_flush_pending_offline_cases())
            return JSONResponse(result, headers={'Cache-Control': 'no-store'})

        result = await run_in_threadpool(lambda: site_access.login(payload.password))
        result['cloud_synced'] = False
        if isinstance(cloud_auth, dict) and cloud_auth.get('denied'):
            result['cloud_auth_denied'] = True
        return JSONResponse(result, headers={'Cache-Control': 'no-store'})

    app.include_router(timing_router(resident_request=verified_resident_request, timings=app.state.browser_timings))
    app.add_middleware(CloudServiceBodyLimit)
    app.add_middleware(CloudVoiceBodyLimit)
    app.add_middleware(CloudTranscriptionBodyLimit)

    @app.post('/api/v1/resident/visit')
    async def offline_record_visit(request: Request, payload: VisitInput):
        principal = current_principal()
        if principal is None:
            raise HTTPException(401, '需要先建立平台工作階段。')
        data = payload.model_dump()
        data['client_channel'] = 'windows_installer'
        if not data.get('host_name'):
            data['host_name'] = sanitize_text(socket.gethostname(), 64)
        token_key = _token_key.get()
        cloud_tok = cloud_staff_tokens.get(token_key) if (token_key and principal.role == 'staff') else None
        recorded = False
        if hybrid.enabled:
            recorded = await hybrid.report_visit(
                data,
                user_agent=request.headers.get('user-agent', ''),
                cloud_token=cloud_tok,
            )
        return {'recorded': recorded, 'offline': not hybrid.enabled, 'device_id': data.get('device_id') or ''}

    @app.get('/api/v1/service-desk/visitors')
    def offline_list_visitors():
        require_staff()
        return {
            'retention_days': 90,
            'offline': True,
            'notice': '目前為本機離線模式，連線至雲端後可查看訪客統計。',
            'available_dates': [],
            'summary': {
                'total_visits': 0,
                'unique_devices': 0,
                'unique_ips': 0,
                'resident_visits': 0,
                'staff_visits': 0,
                'windows_installer_visits': 0,
            },
            'hourly': [{'hour': h, 'count': 0} for h in range(24)],
            'daily': [],
            'events': [],
        }

    @app.put('/api/v1/service-desk/visitors/devices/{device_id}')
    def offline_label_device(device_id: str, payload: DeviceLabelInput):
        require_staff()
        raise HTTPException(503, '目前為本機離線模式，未能更新雲端裝置名稱。')

    @app.get('/api/v1/service-desk/security/rate-limits')
    def offline_list_rate_limits():
        require_staff()
        return {
            'retention_days': 90,
            'offline': True,
            'notice': '目前為本機離線模式，連線至雲端後可查看異常流量與限流攔截紀錄。',
            'available_dates': [],
            'summary': {
                'total_incidents': 0,
                'total_blocked_requests': 0,
                'unique_ips': 0,
                'top_ips': [],
                'by_rule': {},
            },
            'auto_defense': {
                'configured': False,
                'under_attack_active': False,
                'escalated_at_utc': '',
                'last_incident_at_utc': '',
            },
            'email_alert': {
                'configured': False,
                'recipients_count': 0,
                'sent_today': 0,
                'last_sent_at_utc': '',
            },
            'events': [],
        }

    @app.get('/api/v1/service-desk/security/evidence.json')
    def offline_export_evidence_json():
        require_staff()
        raise HTTPException(503, '目前為本機離線模式，連線至雲端後可匯出防竄改取證報告。')

    @app.get('/api/v1/service-desk/security/evidence.csv')
    def offline_export_evidence_csv():
        require_staff()
        raise HTTPException(503, '目前為本機離線模式，連線至雲端後可匯出防竄改取證報告。')

    @app.post('/api/v1/service-desk/security/test-alert')
    def offline_test_security_alert():
        require_staff()
        raise HTTPException(503, '目前為本機離線模式，連線至雲端後可測試告警電郵。')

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
        live = sync_store.get_live_presentation()
        staged = read_staged_update(storage_dir)
        return JSONResponse(
            {
                'status': 'ready',
                'public_ready': True,
                'site_hardware': False,
                'offline': True,
                'hybrid_cloud': hybrid.enabled,
                'cloud_cooling_down': hybrid.in_cooldown(),
                'pending_sync_count': sync_store.pending_count(),
                'synced_live_model': (live or {}).get('airi', {}).get('stage_model', ''),
                'installed_version': read_installed_version(root),
                'staged_update_version': str(staged.get('version') or '') if staged else '',
            },
            status_code=200 if app.state.started and not services.closed else 503,
        )

    @app.get('/api/v1/resident/session')
    def session():
        principal = current_principal()
        if principal is None:
            raise HTTPException(401)
        token_key = _token_key.get()
        return {
            'authenticated': True,
            'role': principal.role,
            'storage_acceptance': False,
            'offline': True,
            'cloud_synced_staff': bool(token_key and token_key in cloud_staff_tokens),
        }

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
                    'platform': '本機離線／混合服務',
                    'service': '廣東話常見問答與個案接案',
                    'active': True,
                    'status': {'state': 'ready', 'blocked': False, 'automatic_paid_upgrade': False},
                    'guard': {'status': 'ok', 'percent': 100, 'period': '斷網時以本機運行；有網可同步線上平台', 'counters': []},
                    'allocation': '支援斷網降級與連線後自動補同步。',
                    'purpose': '於無網或慢網環境維持居民諮詢、報修接案、管理工作台及直連機器人運作。',
                    'reset_label': '本機快取及待補送資料保存於本機資料夾。',
                }
            ],
        }

    async def offline_completion(payload, *, prompt, context='', client=None, model=GEMMA_MODEL):
        if hybrid.enabled:
            upstream = await hybrid.chat_completions(payload)
            if upstream is not None:
                return upstream
        return _offline_chat_response(payload, faq, context=context)

    async def chat(payload):
        if hybrid.enabled:
            upstream = await hybrid.chat_completions(payload)
            if upstream is not None:
                return upstream
        return _offline_chat_response(payload, faq, context=payload.get('_service_context', ''))

    static = root / 'edge_hub/static'
    desk = service_desk_router(
        services.cases, require_staff, static, chat, services.residents,
        resident_request=verified_resident_request, delivery_scope='local_staff_workbench_only',
        resident_persona=presentation.prompt,
    )
    desk_endpoints = {
        (next(iter(r.methods)), r.path): r.endpoint
        for r in desk.routes
        if hasattr(r, 'methods') and hasattr(r, 'path') and r.methods
    }
    local_search_settings = desk_endpoints[('GET', '/api/v1/resident/search-settings')]
    local_search = desk_endpoints[('POST', '/api/v1/resident/search')]
    local_chat = desk_endpoints[('POST', '/api/v1/resident/chat')]

    @app.get('/api/v1/resident/search-settings')
    async def resident_search_settings(request: Request):
        if not verified_resident_request(request):
            raise HTTPException(403)
        if hybrid.enabled and not hybrid.in_cooldown():
            upstream = await hybrid.resident_forward('GET', '/api/v1/resident/search-settings')
            if upstream is not None:
                return upstream
        return await run_in_threadpool(local_search_settings, request)

    @app.post('/api/v1/resident/search')
    async def resident_search(payload: dict, request: Request):
        if not verified_resident_request(request):
            raise HTTPException(403)
        if hybrid.enabled and not hybrid.in_cooldown():
            upstream = await hybrid.resident_forward('POST', '/api/v1/resident/search', json_body=payload)
            if upstream is not None:
                return upstream
        return await local_search(payload, request)

    @app.post('/api/v1/resident/chat')
    async def resident_chat_proxy(body: ResidentChat, request: Request):
        if not verified_resident_request(request):
            raise HTTPException(403, '請使用本機屋苑服務台。')
        payload_dict = body.model_dump(exclude_none=True)
        local_only = bool(body.profile) and not body.native_settings
        if hybrid.enabled and not hybrid.in_cooldown() and not local_only:
            upstream = await hybrid.resident_forward(
                'POST',
                '/api/v1/resident/chat',
                json_body=payload_dict,
                stream=body.stream,
            )
            if upstream is not None:
                if sync_store.pending_count() > 0:
                    _track_bg(_flush_pending_offline_cases())
                return upstream

        # Offline fallback: run local service desk and queue any newly created/updated case for later cloud sync.
        def _snapshot_case_state() -> tuple[int, int]:
            row = services.cases.db.execute(
                'SELECT COUNT(*), COALESCE(MAX(updated_at_ms), 0) FROM service_cases'
            ).fetchone()
            return (int(row[0]), int(row[1]))

        before_count, before_max_ts = await run_in_threadpool(_snapshot_case_state)
        local_response = await local_chat(body, request)
        if not local_only and hybrid.enabled:
            after_count, after_max_ts = await run_in_threadpool(_snapshot_case_state)
            if after_count > before_count or after_max_ts > before_max_ts:
                row = await run_in_threadpool(
                    lambda: services.cases.db.execute(
                        'SELECT submission_id FROM service_cases ORDER BY updated_at_ms DESC LIMIT 1'
                    ).fetchone()
                )
                sub_key = body.submission_id or (row[0] if row else uuid4().hex)
                await run_in_threadpool(
                    sync_store.enqueue_pending_chat,
                    sub_key,
                    body.session_id or '',
                    payload_dict,
                )
        local_response.headers['X-Neighbour-Sync-Mode'] = 'offline-local'
        return local_response

    include_selected(app, desk, ('/api/v1/service-desk/',))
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
        req_path = request.url.path
        private = (
            private_staff_path(req_path, request.method)
            or req_path.startswith(('/api/v1/service-desk/vroid/', '/api/v1/service-desk/visitors/devices/', REVIEWED_MODELS_PATH))
            or req_path in (
                '/api/v1/service-desk/security/rate-limits',
                '/api/v1/service-desk/security/evidence.json',
                '/api/v1/service-desk/security/evidence.csv',
                '/api/v1/service-desk/security/test-alert',
            )
            or req_path in ('/api/v1/events.csv', QUOTA_PATH, PRESENTATION_STAFF_PATH)
            or staff_path(req_path)
        )
        identity = None
        if private:
            role = current_principal().role if current_principal() else 'anonymous'
            identity = await run_in_threadpool(services.journal.begin, request.method, req_path, 'offline_' + role)

        response: Response | None = None
        try:
            is_cloud_staff_scope = (
                (req_path.startswith('/api/v1/service-desk/') or req_path == '/api/v1/events.csv' or PHOTO_PATH.fullmatch(req_path))
                and not req_path.startswith('/api/v1/service-desk/sync-')
                and not req_path.startswith(ROBOT_PREFIX)
            )
            token_key = _token_key.get()
            cloud_tok = cloud_staff_tokens.get(token_key) if token_key else None

            if is_cloud_staff_scope and cloud_tok and hybrid.enabled:
                if req_path == '/api/v1/service-desk/requests' and request.method == 'GET' and not hybrid.in_cooldown() and sync_store.pending_count() > 0:
                    await _flush_pending_offline_cases()
                req_body = await request.body() if request.method not in ('GET', 'HEAD') else b''
                upstream = await hybrid.staff_forward(
                    cloud_tok,
                    request.method,
                    req_path,
                    query=request.url.query,
                    headers=dict(request.headers),
                    body=req_body,
                )
                if upstream is not None:
                    if upstream.status_code == 401:
                        cloud_staff_tokens.pop(token_key, None)
                        response = upstream
                    else:
                        if request.method == 'GET' and upstream.status_code == 200:
                            try:
                                parsed = json.loads(upstream.body.decode('utf-8'))
                            except (UnicodeDecodeError, ValueError):
                                parsed = None
                            if parsed is not None:
                                if req_path == '/api/v1/service-desk/requests':
                                    await run_in_threadpool(sync_store.save_mirror, 'requests', parsed)
                                elif req_path == '/api/v1/service-desk/summary':
                                    await run_in_threadpool(sync_store.save_mirror, 'summary', parsed)
                                elif req_path == '/api/v1/service-desk/knowledge':
                                    await run_in_threadpool(_mirror_knowledge_to_local, parsed.get('items') or [])
                                elif req_path == PRESENTATION_STAFF_PATH:
                                    await run_in_threadpool(sync_store.save_mirror, 'staff_presentation', parsed)
                        elif req_path == PRESENTATION_STAFF_PATH and request.method == 'PUT' and upstream.status_code == 200:
                            _track_bg(_sync_live_presentation(force=True))
                        response = upstream
                elif request.method not in ('GET', 'HEAD'):
                    response = JSONResponse(
                        {'detail': '目前未能連接網上平台，為免資料不一致，這次修改未套用；請恢復網絡後重試。'},
                        status_code=503,
                    )

            if response is None:
                response = await call_next(request)
                if req_path == '/api/v1/service-desk/requests' and request.method == 'GET' and response.status_code == 200:
                    mirror = await run_in_threadpool(sync_store.get_mirror, 'requests')
                    if isinstance(mirror, dict) and mirror.get('items'):
                        chunks = [chunk async for chunk in response.body_iterator]
                        try:
                            local_data = json.loads(b''.join(chunks).decode('utf-8'))
                        except (UnicodeDecodeError, ValueError):
                            local_data = None
                        if isinstance(local_data, dict):
                            merged = await run_in_threadpool(_merge_requests_with_mirror, local_data, mirror)
                            response = JSONResponse(merged, status_code=200)
                            response.headers['X-Neighbour-Sync-Mode'] = 'offline-mirror'
                        else:
                            response = Response(b''.join(chunks), status_code=200, headers=dict(response.headers), media_type=response.media_type)
                elif req_path == '/api/v1/service-desk/summary' and request.method == 'GET' and response.status_code == 200 and cloud_tok:
                    mirror_sum = await run_in_threadpool(sync_store.get_mirror, 'summary')
                    if isinstance(mirror_sum, dict):
                        response = JSONResponse(mirror_sum, status_code=200)
                        response.headers['X-Neighbour-Sync-Mode'] = 'offline-mirror'
        except BaseException:
            if identity is not None:
                await run_in_threadpool(services.journal.finish, identity, 500)
            raise
        if identity is not None:
            await run_in_threadpool(services.journal.finish, identity, response.status_code)
        if req_path != '/health':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    return _LoopbackBoundary(app, services, web_assets, site_access)


def _redirect_stdio_to_log(log_path: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    """Direct stdout/stderr directly to a bounded log file without parent-process pipes."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size > max_bytes:
        log_path.write_text('', encoding='utf-8')
    stream = log_path.open('a', encoding='utf-8', buffering=1, errors='replace')
    sys.stdout = stream
    sys.stderr = stream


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
    parser.add_argument('--log-file', default=os.environ.get('NEIGHBOUR_OFFLINE_LOG_FILE', ''))
    args = parser.parse_args()

    if args.log_file:
        _redirect_stdio_to_log(Path(args.log_file).expanduser())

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
