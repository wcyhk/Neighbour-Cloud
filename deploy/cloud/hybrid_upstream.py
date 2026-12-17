"""Hybrid cloud-first upstream proxy with automatic offline fallback."""
from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import httpx
from fastapi.responses import JSONResponse, Response, StreamingResponse

SAFE_CHAT_KEYS = (
    'messages',
    'stream',
    'session_id',
    'submission_id',
    'profile',
    'native_settings',
    'temperature',
    'max_tokens',
)
CLOUD_MODEL_ID = re.compile(r'^cloud-(?:vrm|live2d|rigby)-[a-f0-9]{64}$')


class HybridCloudUpstream:
    """Forwards resident AI, voice, and avatar queries to cloud when reachable."""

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

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _origin_headers(self, token: str | None = None) -> dict[str, str]:
        headers = {'Origin': self.origin}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        return headers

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

    async def chat(self, payload: dict[str, Any]) -> Response | None:
        if not self.enabled or self.in_cooldown() or payload.get('_local_only'):
            return None
        forward = {key: payload[key] for key in SAFE_CHAT_KEYS if key in payload}
        if 'messages' not in forward:
            return None
        is_stream = bool(forward.get('stream'))
        timeout = httpx.Timeout(connect=self._connect_timeout, read=self._chat_timeout, write=5.0, pool=2.0)
        response = await self._send_with_refresh(
            'POST',
            '/api/v1/resident/chat',
            stream=is_stream,
            timeout=timeout,
            headers={'Content-Type': 'application/json'},
            json_body=forward,
        )
        if response is None:
            return None
        if response.status_code != 200:
            await response.aclose()
            self._trip_cooldown()
            return None
        if not is_stream:
            try:
                data = response.json()
            except ValueError:
                await response.aclose()
                self._trip_cooldown()
                return None
            await response.aclose()
            if not isinstance(data, dict):
                self._trip_cooldown()
                return None
            self._clear_cooldown()
            return JSONResponse(data)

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

        async def _relay_stream():
            try:
                yield first_chunk
                async for chunk in iterator:
                    if chunk:
                        yield chunk
            finally:
                await response.aclose()

        media_type = response.headers.get('content-type', 'text/event-stream').split(';', 1)[0].strip()
        return StreamingResponse(_relay_stream(), media_type=media_type or 'text/event-stream')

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

    async def fetch_live_avatar_bundle(self) -> tuple[dict[str, Any], bytes] | None:
        if not self.enabled or self._client is None:
            return None
        timeout = httpx.Timeout(connect=self._connect_timeout, read=12.0, write=5.0, pool=2.0)
        pres_resp = await self._send_with_refresh('GET', '/api/v1/resident/presentation', timeout=timeout)
        if pres_resp is None or pres_resp.status_code != 200:
            if pres_resp is not None:
                await pres_resp.aclose()
            return None
        try:
            pres = pres_resp.json()
        except ValueError:
            await pres_resp.aclose()
            return None
        await pres_resp.aclose()
        model_id = str(pres.get('airi', {}).get('stage_model', '')).strip()
        if not CLOUD_MODEL_ID.fullmatch(model_id):
            return None
        model_resp = await self._send_with_refresh(
            'GET',
            f'/api/v1/resident/airi-models/{model_id}',
            timeout=httpx.Timeout(connect=self._connect_timeout, read=30.0, write=5.0, pool=2.0),
        )
        if model_resp is None:
            return None
        if model_resp.status_code != 200 or not model_resp.content:
            await model_resp.aclose()
            return None
        model_bytes = model_resp.content
        await model_resp.aclose()
        return pres, model_bytes
