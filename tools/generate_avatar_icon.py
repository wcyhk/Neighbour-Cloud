"""Generate a Windows multi-size .ico from the active live cloud avatar head."""
from __future__ import annotations

import argparse
import base64
import io
import json
import struct
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

ICO_SIZES = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
DEFAULT_CLOUD_ORIGIN = 'https://neighbour-yuenhk-live.onrender.com'
DEFAULT_FALLBACK_IMAGE = 'cloud_frontend/assets/preview-BifEn9T1.png'


def extract_vrm_thumbnail(vrm_bytes: bytes) -> tuple[bytes, dict[str, str]] | None:
    """Extract embedded thumbnail PNG/JPEG bytes and meta credit from a VRM GLB binary."""
    if len(vrm_bytes) < 28 or vrm_bytes[:4] != b'glTF':
        return None
    offset = 12
    gltf_json: dict[str, Any] | None = None
    bin_chunk = b''
    while offset + 8 <= len(vrm_bytes):
        chunk_len, chunk_type = struct.unpack_from('<II', vrm_bytes, offset)
        offset += 8
        chunk_data = vrm_bytes[offset : offset + chunk_len]
        offset += chunk_len
        if chunk_type == 0x4E4F534A:  # JSON
            try:
                gltf_json = json.loads(chunk_data.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                return None
        elif chunk_type == 0x004E4942:  # BIN
            bin_chunk = chunk_data
    if not isinstance(gltf_json, dict):
        return None

    extensions = gltf_json.get('extensions') or {}
    vrm0 = (extensions.get('VRM') or {}).get('meta') or {}
    vrm1 = (extensions.get('VRMC_vrm') or {}).get('meta') or {}

    img_idx: int | None = None
    tex_idx = vrm0.get('texture')
    textures = gltf_json.get('textures') or []
    if isinstance(tex_idx, int) and 0 <= tex_idx < len(textures):
        src = textures[tex_idx].get('source')
        if isinstance(src, int):
            img_idx = src
    if img_idx is None and isinstance(vrm1.get('thumbnailImage'), int):
        img_idx = vrm1['thumbnailImage']

    images = gltf_json.get('images') or []
    if img_idx is None or not 0 <= img_idx < len(images):
        return None

    image_obj = images[img_idx]
    raw: bytes | None = None
    if isinstance(image_obj.get('bufferView'), int):
        views = gltf_json.get('bufferViews') or []
        bv_idx = image_obj['bufferView']
        if 0 <= bv_idx < len(views):
            bv = views[bv_idx]
            bv_off = int(bv.get('byteOffset', 0))
            bv_len = int(bv.get('byteLength', 0))
            if bv_len > 0 and bv_off + bv_len <= len(bin_chunk):
                raw = bin_chunk[bv_off : bv_off + bv_len]
    elif isinstance(image_obj.get('uri'), str) and image_obj['uri'].startswith('data:'):
        _, _, b64_part = image_obj['uri'].partition(',')
        if b64_part:
            raw = base64.b64decode(b64_part)

    if not raw:
        return None

    meta = {
        'title': str(vrm0.get('title') or vrm1.get('name') or 'Neighbour Avatar').strip(),
        'author': str(
            vrm0.get('author')
            or (', '.join(vrm1.get('authors') or []) if isinstance(vrm1.get('authors'), list) else '')
            or ''
        ).strip(),
    }
    return raw, meta


def _head_crop_box(width: int, height: int, crop_head_ratio: float | None = None) -> tuple[int, int, int, int]:
    """Select a square crop centered on the avatar head."""
    if crop_head_ratio is not None:
        side = max(1, round(min(width, height) * crop_head_ratio))
        left = max(0, (width - side) // 2)
        top = max(0, round(height * 0.04))
        if top + side > height:
            top = max(0, height - side)
        return (left, top, left + side, top + side)

    if height > round(width * 1.15):
        # Tall portrait / full-body preview -> zoom into upper head/face region
        side = max(1, round(min(width * 0.72, height * 0.48)))
        left = max(0, (width - side) // 2)
        top = max(0, round(height * 0.05))
        return (left, top, left + side, top + side)

    side = min(width, height)
    left = max(0, (width - side) // 2)
    return (left, 0, left + side, side)


def render_head_icon_ico(
    image_bytes: bytes,
    output_ico: Path,
    *,
    crop_head_ratio: float | None = None,
) -> None:
    """Render a rounded-square Windows multi-resolution .ico icon from avatar bytes."""
    with Image.open(io.BytesIO(image_bytes)) as src:
        rgba = src.convert('RGBA')

    box = _head_crop_box(rgba.width, rgba.height, crop_head_ratio=crop_head_ratio)
    head = rgba.crop(box).resize((256, 256), Image.Resampling.LANCZOS)

    # Soft warm-tinted backdrop ensures crisp icon readability on dark & light Windows themes.
    backdrop = Image.new('RGBA', (256, 256), (244, 248, 245, 255))
    composed = Image.alpha_composite(backdrop, head)

    mask_hi = Image.new('L', (1024, 1024), 0)
    draw = ImageDraw.Draw(mask_hi)
    draw.rounded_rectangle((0, 0, 1023, 1023), radius=220, fill=255)
    mask = mask_hi.resize((256, 256), Image.Resampling.LANCZOS)

    final_icon = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
    final_icon.paste(composed, (0, 0), mask)

    output_ico.parent.mkdir(parents=True, exist_ok=True)
    final_icon.save(output_ico, format='ICO', sizes=ICO_SIZES)


def fetch_live_avatar_thumbnail(
    cloud_origin: str = DEFAULT_CLOUD_ORIGIN,
    *,
    timeout: float = 20.0,
) -> tuple[bytes, dict[str, str]] | None:
    """Read-only fetch of the active live cloud avatar thumbnail and credit."""
    origin = cloud_origin.strip().rstrip('/')
    if not origin:
        return None
    try:
        access_req = urllib.request.Request(
            f'{origin}/api/v1/resident/access',
            data=b'{}',
            headers={'Origin': origin, 'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(access_req, timeout=timeout) as resp:
            token = json.loads(resp.read().decode('utf-8'))['token']

        headers = {'Authorization': f'Bearer {token}', 'Origin': origin}
        pres_req = urllib.request.Request(f'{origin}/api/v1/resident/presentation', headers=headers)
        with urllib.request.urlopen(pres_req, timeout=timeout) as resp:
            pres = json.loads(resp.read().decode('utf-8'))

        model_id = str(pres.get('airi', {}).get('stage_model', '')).strip()
        if not model_id.startswith('cloud-vrm-'):
            return None

        model_req = urllib.request.Request(f'{origin}/api/v1/resident/airi-models/{model_id}', headers=headers)
        with urllib.request.urlopen(model_req, timeout=max(timeout, 30.0)) as resp:
            vrm_bytes = resp.read()
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
        return None

    extracted = extract_vrm_thumbnail(vrm_bytes)
    if extracted is None:
        return None
    raw_img, meta = extracted
    credit = pres.get('model_credit') or {}
    return raw_img, {
        'model_id': model_id,
        'title': str(credit.get('name') or meta.get('title') or 'Neighbour Avatar').strip(),
        'author': str(credit.get('author') or meta.get('author') or '').strip(),
        'source': str(credit.get('source') or '').strip(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description='Generate Windows avatar head .ico icon.')
    parser.add_argument('--output', required=True, help='Output .ico file path')
    parser.add_argument('--credit-out', default='', help='Optional output path for avatar credit notice')
    parser.add_argument('--cloud-origin', default=DEFAULT_CLOUD_ORIGIN)
    parser.add_argument('--fallback-image', default=DEFAULT_FALLBACK_IMAGE)
    args = parser.parse_args()

    out_path = Path(args.output).resolve()
    live = fetch_live_avatar_thumbnail(args.cloud_origin)
    if live is not None:
        raw_bytes, info = live
        render_head_icon_ico(raw_bytes, out_path)
        source_note = (
            f"Avatar icon source: live cloud model ({info.get('model_id', '')})\n"
            f"Model: {info.get('title', '')}\n"
            f"Author: {info.get('author', '')}\n"
            f"Source: {info.get('source', '')}\n"
        )
        print(f"[avatar-icon] Built from live cloud avatar: {info.get('title')} ({out_path})")
    else:
        fallback_path = Path(args.fallback_image).resolve()
        if not fallback_path.is_file():
            raise FileNotFoundError(f'Fallback preview image not found: {fallback_path}')
        render_head_icon_ico(fallback_path.read_bytes(), out_path, crop_head_ratio=0.58)
        source_note = (
            f'Avatar icon source: local built-in fallback ({fallback_path.name})\n'
            'Model: Hiyori Momose (Sample)\n'
            'Author: Kani Biimu / Live2D Inc.\n'
        )
        print(f'[avatar-icon] Cloud unavailable; built from fallback {fallback_path.name} ({out_path})')

    if args.credit_out:
        credit_path = Path(args.credit_out).resolve()
        credit_path.parent.mkdir(parents=True, exist_ok=True)
        credit_path.write_text(source_note, encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
