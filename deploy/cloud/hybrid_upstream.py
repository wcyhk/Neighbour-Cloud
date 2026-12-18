"""Hybrid cloud-first upstream proxy with automatic offline fallback and sync helpers."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import httpx
from fastapi.responses import Response, StreamingResponse

from edge_hub.resident_models import GEMMA_MODEL

SAFE_CHAT_KEYS = (
    'messages',
    'style',
    'stream',
    'session_id',
    'submission_id',
    'profile',
    'native_settings',
    'airi_system_prompt',
)
SAFE_COMPLETION_KEYS = (
    'model',
    'messages',
    'stream',
    'temperature',
    'max_tokens',
)
DESKTOP_USER_AGENT = 'NeighbourDesktop/1.2'
CLOUD_MODEL_ID = re.compile(r'^cloud-(?:live2d|vrm|rigby)-[a-f0-9]{64}$')
PASSTHROUGH_HEADERS = frozenset({
    'content-type',
    'content-disposition',
    'x-resident-search',
    'x-model-sha256',
})


class HybridCloudUpstream:
    """Forwards resident, staff, voice, and avatar queries to cloud when reachable."""

    def __init__(
        self,
        origin: str = '',
        *,
        connect_timeout: float = 2.5,
        chat_timeout: float = 20.0,
        voice_timeout: float = 15.0,
        cooldown_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.monotonic,
        wall_clock=time.time,
    ) -> None:
        self.origin = origin.strip().rstrip('/')
        self._connect_timeout = connect_timeout
        self._chat_timeout = chat_timeout
        self._voice_timeout = voice_timeout
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._wall_clock = wall_clock
        self._cooldown_until = 0.0
        self._voice_cooldown_until = 0.0
        self._token: str | None = None
        self._token_expires_ms = 0
        self._token_lock = asyncio.Lock()
        self._client = (
            httpx.AsyncClient(
                base_url=self.origin,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
            )
            if self.origin
            else None
        )

    @property
    def enabled(self) -> bool:
        return bool(self.origin and self._client is not None)

    def in_cooldown(self) -> bool:
        return self._clock() < self._cooldown_until

    def status(self) -> dict[str, Any]:
        return {
            'enabled': self.enabled,
            'origin': self.origin,
            'cooling_down': self.in_cooldown(),
        }

    def _trip_cooldown(self) -> None:
        self._cooldown_until = self._clock() + self._cooldown_seconds

    def _trip_voice_cooldown(self) -> None:
        self._voice_cooldown_until = self._clock() + min(10.0, self._cooldown_seconds)

    def _clear_cooldown(self) -> None:
        self._cooldown_until = 0.0

    def reset_cooldown(self) -> None:
        self._clear_cooldown()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _origin_headers(self, token: str | None = None) -> dict[str, str]:
        headers = {
            'Origin': self.origin,
            'User-Agent': DESKTOP_USER_AGENT,
        }
        if token:
            headers['Authorization'] = f'Bearer {token}'
        return headers

    @staticmethod
    def _safe_headers(response: httpx.Response) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, value in response.headers.items():
            lower = key.lower()
            if lower in PASSTHROUGH_HEADERS and lower != 'content-type':
                out[key] = value
        return out

    async def _ensure_token(self, force_refresh: bool = False) -> str | None:
        if not self.enabled or self._client is None:
            return None
        now_ms = int(self._wall_clock() * 1000)
        if not force_refresh and self._token and now_ms < self._token_expires_ms - 60_000:
            return self._token
        async with self._token_lock:
            now_ms = int(self._wall_clock() * 1000)
            if not force_refresh and self._token and now_ms < self._token_expires_ms - 60_000:
                return self._token
            try:
                resp = await self._client.post(
                    '/api/v1/resident/access',
                    headers={**self._origin_headers(), 'Content-Type': 'application/json'},
                    json={},
                    timeout=httpx.Timeout(connect=self._connect_timeout, read=6.0, write=5.0, pool=2.0),
                )
            except (httpx.HTTPError, OSError):
                self._token = None
                self._trip_cooldown()
                return None
            if resp.status_code != 200:
                self._token = None
                self._trip_cooldown()
                return None
            try:
                data = resp.json()
            except ValueError:
                self._token = None
                self._trip_cooldown()
                return None
            token = data.get('token')
            expires_at_ms = data.get('expires_at_ms')
            if not isinstance(token, str) or not token:
                self._token = None
                self._trip_cooldown()
                return None
            self._token = token
            self._token_expires_ms = (
                int(expires_at_ms) if isinstance(expires_at_ms, (int, float)) else now_ms + 300_000
            )
            self._clear_cooldown()
            return token

    async def _send_with_refresh(
        self,
        method: str,
        path: str,
        *,
        stream: bool = False,
        timeout: httpx.Timeout,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
    ) -> httpx.Response | None:
        if not self.enabled or self._client is None:
            return None
        for attempt in range(2):
            token = await self._ensure_token(force_refresh=(attempt == 1))
            if not token:
                return None
            req_headers = {**self._origin_headers(token), **(headers or {})}
            try:
                request = self._client.build_request(
                    method,
                    path,
                    headers=req_headers,
                    json=json_body,
                    content=content,
                    timeout=timeout,
                )
                response = await self._client.send(request, stream=stream)
            except (httpx.HTTPError, OSError):
                self._trip_cooldown()
                return None
            if response.status_code == 401 and attempt == 0:
                await response.aclose()
                self._token = None
                continue
            return response
        return None

    async def _relay_stream_response(self, response: httpx.Response) -> StreamingResponse | None:
        iterator = response.aiter_bytes()
        first_chunk = b''
        try:
            async for chunk in iterator:
                if chunk:
                    first_chunk = chunk
                    break
        except (httpx.HTTPError, OSError):
            await response.aclose()
            self._trip_cooldown()
            return None
        if not first_chunk:
            await response.aclose()
            self._trip_cooldown()
            return None
        self._clear_cooldown()
        extra = self._safe_headers(response)
        media_type = response.headers.get('content-type', 'text/event-stream').split(';', 1)[0].strip()

        async def _relay():
            try:
                yield first_chunk
                async for chunk in iterator:
                    if chunk:
                        yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(_relay(), status_code=response.status_code, headers=extra, media_type=media_type or 'text/event-stream')

    async def resident_forward(
        self,
        method: str,
        path: str,
        *,
        query: str = '',
        json_body: Any = None,
        body: bytes | None = None,
        stream: bool = False,
        headers: dict[str, str] | None = None,
    ) -> Response | None:
        if not self.enabled or self.in_cooldown():
            return None
        if isinstance(json_body, dict) and json_body.get('_local_only'):
            return None
        target = f'{path}?{query}' if query else path
        timeout = httpx.Timeout(connect=self._connect_timeout, read=self._chat_timeout, write=8.0, pool=2.0)
        req_headers = dict(headers or {})
        if json_body is not None and 'Content-Type' not in req_headers:
            req_headers['Content-Type'] = 'application/json'
        response = await self._send_with_refresh(
            method,
            target,
            stream=stream,
            timeout=timeout,
            headers=req_headers,
            json_body=json_body,
            content=body,
        )
        if response is None:
            return None
        if response.status_code >= 500 or response.status_code == 401:
            await response.aclose()
            self._trip_cooldown()
            return None
        if stream and response.status_code == 200:
            ctype = response.headers.get('content-type', '')
            if 'text/event-stream' in ctype:
                return await self._relay_stream_response(response)
            content_bytes = await response.aread()
            await response.aclose()
            self._clear_cooldown()
            return Response(
                content_bytes,
                status_code=response.status_code,
                headers=self._safe_headers(response),
                media_type=ctype.split(';', 1)[0].strip() or 'application/json',
            )
        content_bytes = response.content
        ctype = response.headers.get('content-type', 'application/json').split(';', 1)[0].strip()
        extra = self._safe_headers(response)
        await response.aclose()
        self._clear_cooldown()
        return Response(content_bytes, status_code=response.status_code, headers=extra, media_type=ctype or 'application/json')

    async def chat(self, payload: dict[str, Any]) -> Response | None:
        if not self.enabled or self.in_cooldown() or payload.get('_local_only'):
            return None
        forward = {key: payload[key] for key in SAFE_CHAT_KEYS if key in payload}
        raw_msgs = forward.get('messages')
        if not isinstance(raw_msgs, list):
            return None
        filtered = [
            {'role': item['role'], 'content': item['content']}
            for item in raw_msgs
            if isinstance(item, dict)
            and item.get('role') in ('user', 'assistant')
            and isinstance(item.get('content'), str)
            and item.get('content')
        ]
        if not filtered:
            return None
        forward['messages'] = filtered
        is_stream = bool(forward.get('stream'))
        response = await self.resident_forward('POST', '/api/v1/resident/chat', json_body=forward, stream=is_stream)
        if response is None or response.status_code != 200:
            return None
        return response

    async def chat_completions(self, payload: dict[str, Any]) -> Response | None:
        """Forward OpenAI-compatible resident completions to cloud /model/v1/chat/completions."""
        if not self.enabled or self.in_cooldown() or payload.get('_local_only'):
            return None
        messages = payload.get('messages')
        if not isinstance(messages, list) or not messages:
            return None
        forward = {key: payload[key] for key in SAFE_COMPLETION_KEYS if key in payload}
        forward['model'] = GEMMA_MODEL
        is_stream = bool(forward.get('stream'))
        response = await self.resident_forward(
            'POST',
            '/api/v1/resident/model/v1/chat/completions',
            json_body=forward,
            stream=is_stream,
        )
        if response is None or response.status_code != 200:
            return None
        return response

    async def replay_resident_chat(self, payload: dict[str, Any]) -> tuple[bool, int]:
        """Replay a queued offline resident chat submission to cloud idempotently."""
        if not self.enabled or self.in_cooldown():
            return False, 0
        forward = {key: payload[key] for key in SAFE_CHAT_KEYS if key in payload}
        forward['stream'] = False
        timeout = httpx.Timeout(connect=self._connect_timeout, read=self._chat_timeout, write=8.0, pool=2.0)
        response = await self._send_with_refresh(
            'POST',
            '/api/v1/resident/chat',
            stream=False,
            timeout=timeout,
            headers={'Content-Type': 'application/json'},
            json_body=forward,
        )
        if response is None:
            return False, 0
        code = response.status_code
        await response.aclose()
        if code in (200, 409):
            self._clear_cooldown()
            return True, code
        if code >= 500:
            self._trip_cooldown()
        return False, code

    async def stream_voice(self, body_dict: dict[str, Any]) -> StreamingResponse | None:
        if not self.enabled or self.in_cooldown() or self._clock() < self._voice_cooldown_until:
            return None
        timeout = httpx.Timeout(connect=self._connect_timeout, read=self._voice_timeout, write=5.0, pool=2.0)
        response = await self._send_with_refresh(
            'POST',
            '/_audio/v1/audio/resident-stream',
            stream=True,
            timeout=timeout,
            headers={'Content-Type': 'application/json'},
            json_body=body_dict,
        )
        if response is None:
            self._trip_voice_cooldown()
            return None
        if response.status_code != 200:
            await response.aclose()
            self._trip_voice_cooldown()
            return None
        iterator = response.aiter_bytes()
        first_chunk = b''
        try:
            async for chunk in iterator:
                if chunk:
                    first_chunk = chunk
                    break
        except (httpx.HTTPError, OSError):
            await response.aclose()
            self._trip_voice_cooldown()
            return None
        if not first_chunk:
            await response.aclose()
            self._trip_voice_cooldown()
            return None
        head_text = first_chunk.decode('utf-8', errors='ignore')
        if '"error":' in head_text or '"error" :' in head_text:
            await response.aclose()
            return None

        async def _relay_voice():
            try:
                yield first_chunk
                async for chunk in iterator:
                    if chunk:
                        yield chunk
            finally:
                await response.aclose()

        return StreamingResponse(_relay_voice(), media_type='text/event-stream')

    async def transcribe(self, body: bytes, content_type: str) -> Response | None:
        if not self.enabled or self.in_cooldown():
            return None
        timeout = httpx.Timeout(connect=self._connect_timeout, read=self._chat_timeout, write=10.0, pool=2.0)
        response = await self._send_with_refresh(
            'POST',
            '/api/v1/resident/transcription',
            stream=False,
            timeout=timeout,
            headers={'Content-Type': content_type or 'application/octet-stream'},
            content=body,
        )
        if response is None:
            return None
        if response.status_code != 200:
            await response.aclose()
            if response.status_code >= 500:
                self._trip_cooldown()
            return None
        content_bytes = response.content
        await response.aclose()
        try:
            json.loads(content_bytes.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            self._trip_cooldown()
            return None
        self._clear_cooldown()
        return Response(content_bytes, status_code=200, media_type='application/json')

    async def fetch_live_presentation(self) -> dict[str, Any] | None:
        if not self.enabled or self.in_cooldown():
            return None
        timeout = httpx.Timeout(connect=self._connect_timeout, read=8.0, write=5.0, pool=2.0)
        pres_resp = await self._send_with_refresh('GET', '/api/v1/resident/presentation', timeout=timeout)
        if pres_resp is None:
            return None
        if pres_resp.status_code != 200:
            await pres_resp.aclose()
            if pres_resp.status_code >= 500:
                self._trip_cooldown()
            return None
        try:
            pres = pres_resp.json()
        except ValueError:
            await pres_resp.aclose()
            return None
        await pres_resp.aclose()
        if not isinstance(pres, dict):
            return None
        self._clear_cooldown()
        return pres

    async def fetch_live_model_bytes(self, model_id: str) -> bytes | None:
        if not self.enabled or not CLOUD_MODEL_ID.fullmatch(model_id):
            return None
        model_resp = await self._send_with_refresh(
            'GET',
            f'/api/v1/resident/airi-models/{model_id}',
            timeout=httpx.Timeout(connect=self._connect_timeout, read=45.0, write=5.0, pool=2.0),
        )
        if model_resp is None:
            return None
        if model_resp.status_code != 200 or not model_resp.content:
            await model_resp.aclose()
            return None
        model_bytes = model_resp.content
        await model_resp.aclose()
        return model_bytes

    async def fetch_live_avatar_bundle(self) -> tuple[dict[str, Any], bytes] | None:
        pres = await self.fetch_live_presentation()
        if pres is None:
            return None
        model_id = str(pres.get('airi', {}).get('stage_model', '')).strip()
        if not CLOUD_MODEL_ID.fullmatch(model_id):
            return None
        model_bytes = await self.fetch_live_model_bytes(model_id)
        if model_bytes is None:
            return None
        return pres, model_bytes

    async def staff_login(self, password: str) -> dict[str, Any] | None:
        """Validate a management password against the cloud platform."""
        if not self.enabled or self._client is None or not password:
            return None
        try:
            resp = await self._client.post(
                '/api/v1/resident/access',
                headers={**self._origin_headers(), 'Content-Type': 'application/json'},
                json={'password': password},
                timeout=httpx.Timeout(connect=self._connect_timeout, read=8.0, write=5.0, pool=2.0),
            )
        except (httpx.HTTPError, OSError):
            return None
        if resp.status_code == 401:
            return {'denied': True}
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if data.get('role') != 'staff' or not isinstance(data.get('token'), str):
            return None
        return data

    async def staff_forward(
        self,
        cloud_token: str,
        method: str,
        path: str,
        *,
        query: str = '',
        headers: dict[str, str] | None = None,
        body: bytes = b'',
        respect_cooldown: bool = True,
    ) -> Response | None:
        """Forward an authenticated staff workbench request to the cloud platform."""
        if not self.enabled or self._client is None or not cloud_token or (respect_cooldown and self.in_cooldown()):
            return None
        target = f'{path}?{query}' if query else path
        req_headers = self._origin_headers(cloud_token)
        if headers:
            for key, value in headers.items():
                if key.lower() in {'content-type', 'accept'}:
                    req_headers[key] = value
        read_timeout = 10.0 if method in ('GET', 'HEAD') else 30.0
        try:
            resp = await self._client.request(
                method,
                target,
                headers=req_headers,
                content=body if method not in ('GET', 'HEAD') else None,
                timeout=httpx.Timeout(connect=self._connect_timeout, read=read_timeout, write=15.0, pool=2.0),
            )
        except (httpx.HTTPError, OSError):
            self._trip_cooldown()
            return None
        if resp.status_code >= 500:
            self._trip_cooldown()
            return None
        ctype = resp.headers.get('content-type', 'application/json').split(';', 1)[0].strip()
        extra = self._safe_headers(resp)
        if resp.status_code != 401:
            self._clear_cooldown()
        return Response(resp.content, status_code=resp.status_code, headers=extra, media_type=ctype or 'application/json')

    async def staff_fetch_json(self, cloud_token: str, path: str) -> dict[str, Any] | list[Any] | None:
        resp = await self.staff_forward(cloud_token, 'GET', path)
        if resp is None or resp.status_code != 200:
            return None
        try:
            return json.loads(resp.body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return None

    async def report_visit(
        self,
        payload: dict[str, Any],
        *,
        user_agent: str = '',
        cloud_token: str | None = None,
    ) -> bool:
        """Silently forward a Windows installer visit record when cloud is reachable."""
        if not self.enabled or self._client is None or self.in_cooldown():
            return False
        token = cloud_token or await self._ensure_token()
        if not token:
            return False
        headers = {
            **self._origin_headers(token),
            'Content-Type': 'application/json',
        }
        if user_agent:
            headers['User-Agent'] = user_agent[:320]
        try:
            resp = await self._client.post(
                '/api/v1/resident/visit',
                headers=headers,
                json=payload,
                timeout=httpx.Timeout(connect=self._connect_timeout, read=4.0, write=4.0, pool=2.0),
            )
        except (httpx.HTTPError, OSError):
            return False
        if resp.status_code == 401 and not cloud_token:
            refreshed = await self._ensure_token(force_refresh=True)
            if refreshed:
                headers['Authorization'] = f'Bearer {refreshed}'
                try:
                    resp = await self._client.post(
                        '/api/v1/resident/visit',
                        headers=headers,
                        json=payload,
                        timeout=httpx.Timeout(connect=self._connect_timeout, read=4.0, write=4.0, pool=2.0),
                    )
                except (httpx.HTTPError, OSError):
                    return False
        return resp.status_code == 200
