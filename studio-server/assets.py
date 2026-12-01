"""Validate user materials before they are stored in Postgres."""

from __future__ import annotations

import base64
import binascii

KINDS = {"photo", "logo", "character"}
MAX_BYTES = 1_500_000


def parse_asset(body: dict) -> tuple[str, str, str, bytes]:
    kind = str(body.get("kind") or "photo").strip().lower()
    if kind not in KINDS:
        raise ValueError("Тип материала: photo, logo или character.")
    name = str(body.get("name") or "").strip()[:80]
    if not name:
        raise ValueError("Нужно имя материала.")
    raw = str(body.get("dataUrl") or "")
    if not raw.startswith("data:image/") or ";base64," not in raw:
        raise ValueError("Нужна картинка data URL.")
    header, encoded = raw.split(";base64,", 1)
    content_type = header[5:]
    if content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise ValueError("Допустимы PNG, JPEG и WebP.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Не удалось прочитать картинку.") from exc
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Картинка пустая или больше 1.5 МБ.")
    return kind, name, content_type, data
