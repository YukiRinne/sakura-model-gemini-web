"""Per-character persistent Gemini Web session tracking and naming."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_MAX_TURNS_PER_SESSION = 100
PERSONA_KEY_VERSION = 2
_CONV_PATH_RE = re.compile(r"/app/([A-Za-z0-9_-]{6,})")


def extract_conversation_id(url: str) -> str:
    """Extract the Gemini Web conversation ID from a URL or path like /app/<id>."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    path = urlparse(raw).path if "://" in raw else raw
    match = _CONV_PATH_RE.search(path)
    return match.group(1) if match else ""


def canonical_session_url(url: str) -> str:
    """Normalize a Gemini Web conversation URL to https://gemini.google.com/app/<id>."""
    conv_id = extract_conversation_id(url)
    return f"https://gemini.google.com/app/{conv_id}" if conv_id else ""


def sanitize_character_name(name: str) -> str:
    """Clean character display name for use as a Gemini conversation title prefix."""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(name or "")).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    if len(cleaned) > 40:
        cleaned = cleaned[:40].rstrip()
    return cleaned or "Sakura"


def format_session_title(character_name: str, session_index: int) -> str:
    """Build conversation title like '朱雀院椿1', '朱雀院椿2'."""
    index = max(1, int(session_index or 1))
    return f"{sanitize_character_name(character_name)}{index}"


def parse_sidebar_character_sessions(
    items: list[dict[str, Any]],
    character_name: str,
) -> dict[str, Any] | None:
    """Find the highest-numbered Gemini sidebar conversation matching '<characterName><N>'."""
    prefix = sanitize_character_name(character_name)
    if not prefix:
        return None
    pattern = re.compile(rf"^{re.escape(prefix)}\s*(\d+)$")
    best: dict[str, Any] | None = None
    for item in items or ():
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        href = str(item.get("href") or "").strip()
        conv_url = canonical_session_url(href)
        if not title or not conv_url:
            continue
        match = pattern.match(title)
        if not match:
            continue
        index = int(match.group(1))
        if index < 1:
            continue
        if best is None or index > best["sessionIndex"]:
            best = {
                "sessionIndex": index,
                "sessionUrl": conv_url,
                "title": format_session_title(prefix, index),
            }
    return best


class CharacterSessionStore:
    """Atomic JSON store persisting per-character Gemini Web session URL, index, and turn count."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if not self._path.is_file():
                self._records = {}
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._records = {}
                return
            chars = raw.get("characters") if isinstance(raw, dict) else None
            if not isinstance(chars, dict):
                self._records = {}
                return
            loaded: dict[str, dict[str, Any]] = {}
            for key, item in chars.items():
                if not isinstance(key, str) or not isinstance(item, dict):
                    continue
                session_url = canonical_session_url(str(item.get("sessionUrl") or ""))
                session_index = max(1, int(item.get("sessionIndex") or 1))
                character_name = sanitize_character_name(str(item.get("characterName") or ""))
                loaded[key] = {
                    "characterKey": key,
                    "characterId": str(item.get("characterId") or ""),
                    "characterName": character_name,
                    "personaKey": str(item.get("personaKey") or ""),
                    "personaKeyVersion": max(1, int(item.get("personaKeyVersion") or 1)),
                    "sessionIndex": session_index,
                    "sessionUrl": session_url,
                    "title": str(item.get("title") or format_session_title(character_name, session_index)),
                    "turnCount": max(0, int(item.get("turnCount") or 0)),
                    "renamed": bool(item.get("renamed", False)),
                    "updatedAt": int(item.get("updatedAt") or 0),
                }
            self._records = loaded

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "characters": self._records}
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp_path, self._path)

    def get(self, character_key: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._records.get(character_key)
            return deepcopy(rec) if rec is not None else None

    def upsert(
        self,
        character_key: str,
        *,
        character_id: str = "",
        character_name: str,
        persona_key: str,
        session_index: int,
        session_url: str,
        turn_count: int,
        renamed: bool,
    ) -> dict[str, Any]:
        clean_name = sanitize_character_name(character_name)
        idx = max(1, int(session_index or 1))
        record = {
            "characterKey": character_key,
            "characterId": str(character_id or ""),
            "characterName": clean_name,
            "personaKey": str(persona_key or ""),
            "personaKeyVersion": PERSONA_KEY_VERSION,
            "sessionIndex": idx,
            "sessionUrl": canonical_session_url(session_url),
            "title": format_session_title(clean_name, idx),
            "turnCount": max(0, int(turn_count or 0)),
            "renamed": bool(renamed),
            "updatedAt": int(time.time()),
        }
        with self._lock:
            self._records[character_key] = record
            self._save_locked()
            return deepcopy(record)

    def list_records(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [deepcopy(item) for item in self._records.values()]
        items.sort(key=lambda r: int(r.get("updatedAt") or 0), reverse=True)
        return items
