"""Profile persistence, browser lifecycle, and ModelProvider integration for Gemini Web."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sakura_cancellation import OperationCancelled
from sakura_model import ModelError

try:
    from .cdp_driver import (
        DEFAULT_CDP_URL,
        GeminiDriverError,
        GeminiWebCDPDriver,
        _port_open,
        is_auto_web_model,
        launch_local_browser,
        validate_loopback_cdp_url,
    )
    from .sessions import CharacterSessionStore, DEFAULT_MAX_TURNS_PER_SESSION
    from .transport import DEFAULT_MODELS, MODEL_NEW_CHAT
except ImportError:
    from cdp_driver import (  # type: ignore[no-redef]
        DEFAULT_CDP_URL,
        GeminiDriverError,
        GeminiWebCDPDriver,
        _port_open,
        is_auto_web_model,
        launch_local_browser,
        validate_loopback_cdp_url,
    )
    from sessions import CharacterSessionStore, DEFAULT_MAX_TURNS_PER_SESSION  # type: ignore[no-redef]
    from transport import DEFAULT_MODELS, MODEL_NEW_CHAT  # type: ignore[no-redef]

SERVICE_KEY = "sakura.model.gemini_web"
ALLOWED_BROWSERS = ("auto", "edge", "chrome")
USAGE_AUTO_REFRESH_INTERVAL_SECONDS = 300.0


@dataclass
class ProfileOperation:
    result: dict[str, Any]
    cancelled: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = None


def _normalize_models(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        return deepcopy(list(DEFAULT_MODELS))
    builtin_defaults = {item["modelId"]: item for item in DEFAULT_MODELS}
    normalized = []
    seen = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        model_id = str(item.get("modelId") or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        modalities = [str(m) for m in (item.get("inputModalities") or ["text"]) if str(m)]
        if model_id in builtin_defaults:
            for required_modality in builtin_defaults[model_id]["inputModalities"]:
                if required_modality not in modalities:
                    modalities.append(required_modality)
        normalized.append(
            {
                "modelId": model_id,
                "label": str(
                    builtin_defaults[model_id]["label"]
                    if model_id in builtin_defaults
                    else (item.get("label") or model_id)
                ),
                "contextWindowTokens": int(item.get("contextWindowTokens") or 128000),
                "inputModalities": modalities or ["text"],
                "supportsTools": bool(item.get("supportsTools", False)),
            }
        )
    return normalized or deepcopy(list(DEFAULT_MODELS))


def _looks_like_legacy_thinking_item(model_id: str, label: str) -> bool:
    if model_id.startswith("bard-mode-option-"):
        return False
    lowered = label.strip().lower()
    return any(
        lowered.startswith(prefix)
        for prefix in ("低", "中", "高", "low", "medium", "high")
    )


def _normalize_web_models(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        model_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or model_id).strip()
        if not model_id or not label or model_id in seen:
            continue
        if _looks_like_legacy_thinking_item(model_id, label):
            continue
        seen.add(model_id)
        supports_thinking = (
            bool(item["supportsThinking"])
            if "supportsThinking" in item
            else (not is_auto_web_model(label))
        )
        result.append(
            {
                "id": model_id,
                "label": label,
                "selected": bool(item.get("selected", False)),
                "supportsThinking": supports_thinking,
            }
        )
    return result


def _normalize_thinking_levels(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        level_id = str(item.get("id") or "").strip().lower()
        label = str(item.get("label") or level_id).strip()
        if not level_id or not label or level_id in seen:
            continue
        seen.add(level_id)
        result.append(
            {
                "id": level_id,
                "label": label,
                "selected": bool(item.get("selected", False)),
            }
        )
    return result


def _coerce_max_turns(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_TURNS_PER_SESSION
    return max(0, min(1000, parsed))


def _normalize_profiles(raw_profiles: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_profiles, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_profiles:
        if not isinstance(item, Mapping):
            continue
        profile_id = str(item.get("profileId") or "").strip()
        if not profile_id or profile_id in seen:
            continue
        seen.add(profile_id)
        try:
            cdp_url, _host, _port = validate_loopback_cdp_url(str(item.get("cdpUrl") or DEFAULT_CDP_URL))
        except GeminiDriverError:
            cdp_url = DEFAULT_CDP_URL
        browser = str(item.get("browser") or "auto").strip().lower()
        if browser not in ALLOWED_BROWSERS:
            browser = "auto"
        web_models = _normalize_web_models(item.get("webModels"))
        web_model = str(item.get("webModel") or "").strip()
        if web_model and _looks_like_legacy_thinking_item(web_model, web_model):
            web_model = ""
        max_turns = (
            _coerce_max_turns(item["maxTurnsPerSession"])
            if "maxTurnsPerSession" in item
            else DEFAULT_MAX_TURNS_PER_SESSION
        )
        result.append(
            {
                "profileId": profile_id,
                "label": str(item.get("label") or "Gemini Web").strip() or "Gemini Web",
                "cdpUrl": cdp_url,
                "browser": browser,
                "headless": bool(item.get("headless", False)),
                "webModel": web_model,
                "webModels": web_models,
                "thinkingLevel": str(item.get("thinkingLevel") or "").strip().lower(),
                "thinkingLevels": _normalize_thinking_levels(item.get("thinkingLevels")),
                "maxTurnsPerSession": max_turns,
                "createdAt": item.get("createdAt", 0),
                "models": _normalize_models(item.get("models")),
            }
        )
    return result


class GeminiWebProfiles:
    """Manages Gemini Web CDP profiles, status probes, and Sakura settings UI."""

    def __init__(self, context: Any) -> None:
        self.context = context
        self.lock = threading.RLock()
        raw = dict(context.config.get() or {})
        self.active: dict[str, Any] = {
            "timeout_seconds": int(raw.get("timeout_seconds", 120) or 120),
            "profiles": _normalize_profiles(raw.get("profiles")),
        }
        self.drivers: dict[str, tuple[str, GeminiWebCDPDriver]] = {}
        self.session_stores: dict[str, CharacterSessionStore] = {}
        self.operations: dict[str, ProfileOperation] = {}
        self.connection_states: dict[str, dict[str, Any]] = {}
        self.usage: dict[str, dict[str, Any]] = {}
        self.service: Any = None
        self.closed = False
        self._stop_event = threading.Event()
        self._usage_refresher: threading.Thread | None = None
        self._active_character: tuple[str, str] = ("", "")
        self.logger = context.get("sakura.host.logging")
        self._chat_host: Any = None
        try:
            self._chat_host = context.get("sakura.host.chat")
        except Exception:
            self._chat_host = None
        try:
            context.on("sakura.host.chat.state.changed", self._on_chat_state_changed)
        except Exception:
            pass
        context.config.on_change(self.apply_config)
        if "profiles" not in raw:
            if context.config.replace(deepcopy(self.active)) == "error":
                raise ModelError("CONFIG_APPLY_FAILED", "Gemini Web 连接配置初始化失败。")

    def apply_config(self, values: Mapping[str, Any]) -> str:
        with self.lock:
            self.active = {
                "timeout_seconds": int(values.get("timeout_seconds", 120) or 120),
                "profiles": _normalize_profiles(values.get("profiles")),
            }
            valid_ids = {p["profileId"]: p["cdpUrl"] for p in self.active["profiles"]}
            for pid in list(self.drivers):
                cached_url, driver = self.drivers[pid]
                if pid not in valid_ids or valid_ids[pid] != cached_url:
                    self.drivers.pop(pid, None)
                    driver.close()
        return "applied"

    def set_service(self, service: Any) -> None:
        self.service = service
        self.context.effect(self.close)
        if self._usage_refresher is None and USAGE_AUTO_REFRESH_INTERVAL_SECONDS > 0:
            self._usage_refresher = threading.Thread(
                target=self._usage_refresh_loop,
                name="gemini-web-usage-refresh",
                daemon=True,
            )
            self._usage_refresher.start()

    def _refresh_usage_once(self) -> None:
        if self.closed or self._stop_event.is_set() or self.service is None:
            return
        with self.lock:
            profiles = deepcopy(self.active["profiles"])
            timeout_seconds = int(self.active.get("timeout_seconds", 120) or 120)
        for profile in profiles:
            if self.closed or self._stop_event.is_set():
                return
            profile_id = profile["profileId"]
            with self.lock:
                op = self.operations.get(profile_id)
                if op is not None and op.result.get("state") == "running":
                    continue
                last_usage = self.usage.get(profile_id)
            if last_usage and (time.time() - float(last_usage.get("updatedAt") or 0)) < (
                USAGE_AUTO_REFRESH_INTERVAL_SECONDS * 0.8
            ):
                continue
            try:
                normalized_url, host, port = validate_loopback_cdp_url(profile["cdpUrl"])
            except GeminiDriverError:
                continue
            # Avoid force-launching a closed browser just for periodic quota polling.
            if not _port_open(host, port):
                continue

            def check() -> None:
                if self.closed or self._stop_event.is_set():
                    raise OperationCancelled()

            try:
                response = self.service.execute(
                    {
                        "profileId": profile_id,
                        "cdpUrl": normalized_url,
                        "browser": profile["browser"],
                        "headless": bool(profile.get("headless", False)),
                        "model": "",
                        "timeout_seconds": min(30, timeout_seconds),
                    },
                    {},
                    cancel_checker=check,
                    progress=lambda _event: None,
                    operation="usage",
                )
                usage_data = response.get("usage")
                if isinstance(usage_data, Mapping) and usage_data.get("windows"):
                    with self.lock:
                        if not self.closed and any(
                            p["profileId"] == profile_id for p in self.active["profiles"]
                        ):
                            self.usage[profile_id] = dict(usage_data)
            except OperationCancelled:
                return
            except Exception:
                # Keep previous cached snapshot silently; manual refresh surfaces full diagnostics.
                continue

    def _usage_refresh_loop(self) -> None:
        while not self._stop_event.wait(max(0.01, float(USAGE_AUTO_REFRESH_INTERVAL_SECONDS))):
            if self.closed:
                return
            self._refresh_usage_once()

    def _on_chat_state_changed(self, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            return
        char_id = str(payload.get("characterId") or "").strip()
        char_name = str(payload.get("characterName") or "").strip()
        if char_id or char_name:
            with self.lock:
                self._active_character = (char_id, char_name)

    def current_character(self) -> tuple[str, str]:
        if self._chat_host is not None:
            try:
                facts = self._chat_host.current()
                if isinstance(facts, Mapping):
                    char_id = str(facts.get("characterId") or "").strip()
                    char_name = str(facts.get("characterName") or "").strip()
                    if char_id or char_name:
                        with self.lock:
                            self._active_character = (char_id, char_name)
                        return char_id, char_name
            except Exception:
                pass
        with self.lock:
            return self._active_character

    def session_store_for(self, profile_id: str) -> CharacterSessionStore:
        with self.lock:
            store = self.session_stores.get(profile_id)
            if store is None:
                store = CharacterSessionStore(self.context.data_path(f"sessions/{profile_id}.json"))
                self.session_stores[profile_id] = store
            return store

    def _profile(self, profile_id: str) -> dict[str, Any]:
        profile = next((item for item in self.active["profiles"] if item["profileId"] == profile_id), None)
        if profile is None:
            raise ModelError("MODEL_REFERENCE_INVALID", "此 Gemini Web 模型服务已不存在，请重新选择。")
        return profile

    def driver_for(self, profile_id: str, cdp_url: str | None = None) -> GeminiWebCDPDriver:
        with self.lock:
            if self.closed:
                raise OperationCancelled()
            profile = next((item for item in self.active["profiles"] if item["profileId"] == profile_id), None)
            if cdp_url is None:
                if profile is None:
                    raise ModelError("MODEL_REFERENCE_INVALID", "此 Gemini Web 模型服务已不存在，请重新选择。")
                cdp_url = profile["cdpUrl"]
            normalized_url, _host, _port = validate_loopback_cdp_url(cdp_url)
            profile_dir = self.context.data_path(f"browser_profiles/{profile_id}")
            browser_choice = profile["browser"] if profile else "auto"
            headless_auto = bool(profile.get("headless", False)) if profile else False
            cached = self.drivers.get(profile_id)
            if cached is not None:
                if cached[0] == normalized_url:
                    driver = cached[1]
                    if hasattr(driver, "configure_launch"):
                        driver.configure_launch(
                            profile_dir=profile_dir,
                            browser_choice=browser_choice,
                            headless_auto_launch=headless_auto,
                        )
                    return driver
                self.drivers.pop(profile_id, None)
                cached[1].close()
            driver = GeminiWebCDPDriver(
                normalized_url,
                profile_dir=profile_dir,
                browser_choice=browser_choice,
                headless_auto_launch=headless_auto,
            )
            self.drivers[profile_id] = (normalized_url, driver)
            return driver

    def catalog(self) -> list[dict[str, Any]]:
        with self.lock:
            return [
                {
                    "profileId": p["profileId"],
                    "label": p["label"],
                    "models": [
                        {
                            key: deepcopy(value)
                            for key, value in model.items()
                            if key in {"modelId", "label", "contextWindowTokens", "inputModalities", "supportsTools"}
                        }
                        for model in p["models"]
                    ],
                }
                for p in self.active["profiles"]
            ]

    def describe(self, profile_id: str, model_id: str) -> dict[str, Any]:
        with self.lock:
            profile = self._profile(profile_id)
            model = next((m for m in profile["models"] if m["modelId"] == model_id), None)
            if model is None:
                raise ModelError("MODEL_REFERENCE_INVALID", "此模型不在当前连接的目录中，请重新选择模型。")
            window = model.get("contextWindowTokens")
            return {
                "contextWindowTokens": window or 128000,
                "contextWindowSource": "provider" if window else "fallback",
                "inputModalities": list(model.get("inputModalities") or ["text"]),
                "supportsTools": model.get("supportsTools"),
            }

    def resolve(self, profile_id: str, model_id: str) -> dict[str, Any]:
        character_id, character_name = self.current_character()
        with self.lock:
            profile = self._profile(profile_id)
            self.describe(profile_id, model_id)
            web_model = str(profile.get("webModel") or "")
            thinking_level = str(profile.get("thinkingLevel") or "")
            selected_info = next((m for m in profile.get("webModels", []) if m["id"] == web_model), None)
            if selected_info is not None and not selected_info.get("supportsThinking", True):
                thinking_level = ""
            return {
                "profileId": profile_id,
                "cdpUrl": profile["cdpUrl"],
                "browser": profile["browser"],
                "headless": bool(profile.get("headless", False)),
                "webModel": web_model,
                "thinkingLevel": thinking_level,
                "maxTurnsPerSession": _coerce_max_turns(
                    profile.get("maxTurnsPerSession", DEFAULT_MAX_TURNS_PER_SESSION)
                ),
                "characterId": character_id,
                "characterName": character_name,
                "model": model_id,
                "timeout_seconds": int(self.active.get("timeout_seconds", 120) or 120),
            }

    def resolve_probe(
        self,
        profile_id: str | None,
        values: Mapping[str, Any],
        require_model: bool = False,
    ) -> dict[str, Any]:
        with self.lock:
            saved = self._profile(profile_id) if profile_id else {}
            raw_cdp = values.get("cdpUrl", saved.get("cdpUrl", DEFAULT_CDP_URL))
            try:
                cdp_url, _host, _port = validate_loopback_cdp_url(str(raw_cdp))
            except GeminiDriverError as error:
                raise ModelError(error.code, error.message) from error
            model = str(values.get("modelId") or values.get("model") or "").strip()
            if require_model and not model:
                model = MODEL_NEW_CHAT
            timeout = int(values.get("timeout_seconds", self.active.get("timeout_seconds", 120)) or 120)
            browser = str(values.get("browser", saved.get("browser", "auto")) or "auto").strip().lower()
            if browser not in ALLOWED_BROWSERS:
                browser = "auto"
            headless = bool(values["headless"]) if "headless" in values else bool(saved.get("headless", False))
            web_model = str(
                values["webModel"] if "webModel" in values else saved.get("webModel", "")
            ).strip()
            thinking_level = str(
                values["thinkingLevel"] if "thinkingLevel" in values else saved.get("thinkingLevel", "")
            ).strip().lower()
            return {
                "profileId": profile_id or "probe",
                "cdpUrl": cdp_url,
                "browser": browser,
                "headless": headless,
                "webModel": web_model,
                "thinkingLevel": thinking_level,
                "model": model,
                "timeout_seconds": timeout,
            }

    def _update_config(self, patch: Mapping[str, Any]) -> None:
        if self.context.config.update(dict(patch)) == "error":
            raise ModelError("CONFIG_APPLY_FAILED", "Gemini Web 配置未能应用，请重试。")

    def load(self) -> dict[str, Any]:
        return {"operationRequest": {}, **self.status({})["values"]}

    def status(self, _values: Mapping[str, Any]) -> dict[str, Any]:
        with self.lock:
            profiles = []
            for profile in self.active["profiles"]:
                pid = profile["profileId"]
                operation = self.operations.get(pid)
                conn = self.connection_states.get(pid)
                profiles.append(
                    {
                        **deepcopy(profile),
                        "connection": deepcopy(conn) if conn else {"checked": False, "inputReady": False},
                        "usage": deepcopy(self.usage.get(pid)),
                        "characterSessions": self.session_store_for(pid).list_records(),
                        "operationResult": deepcopy(operation.result) if operation else {},
                    }
                )
            return {"values": {"profiles": profiles}}

    def add(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else {}
        request = request if isinstance(request, Mapping) else {}
        with self.lock:
            profiles = deepcopy(self.active["profiles"])
            labels = {p["label"] for p in profiles}
            label, number = "Gemini Web", 1
            while label in labels:
                number += 1
                label = f"Gemini Web {number}"
            profiles.append(
                {
                    "profileId": uuid.uuid4().hex,
                    "label": label,
                    "cdpUrl": DEFAULT_CDP_URL,
                    "browser": "auto",
                    "headless": False,
                    "webModel": "",
                    "webModels": [],
                    "thinkingLevel": "",
                    "thinkingLevels": [],
                    "maxTurnsPerSession": DEFAULT_MAX_TURNS_PER_SESSION,
                    "createdAt": request.get("createdAt", int(time.time() * 1000)),
                    "models": deepcopy(list(DEFAULT_MODELS)),
                }
            )
            self._update_config({"profiles": profiles})
            return self.status({})

    def update_profile(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else None
        if not isinstance(request, Mapping):
            raise ModelError("INVALID_REQUEST", "请求参数无效。")
        profile_id = str(request.get("profileId") or "").strip()
        with self.lock:
            current = self._profile(profile_id)
            label = str(request.get("label", current["label"]) or "").strip()
            if not label:
                raise ModelError("FIELD_REQUIRED", "请填写模型服务名称。")
            raw_cdp = str(request.get("cdpUrl", current["cdpUrl"]) or "").strip()
            try:
                cdp_url, _host, _port = validate_loopback_cdp_url(raw_cdp)
            except GeminiDriverError as error:
                raise ModelError(error.code, error.message) from error
            browser = str(request.get("browser", current["browser"]) or "auto").strip().lower()
            if browser not in ALLOWED_BROWSERS:
                browser = "auto"
            headless = bool(request["headless"]) if "headless" in request else bool(current.get("headless", False))
            web_model = str(
                request["webModel"] if "webModel" in request else current.get("webModel", "")
            ).strip()
            thinking_level = str(
                request["thinkingLevel"] if "thinkingLevel" in request else current.get("thinkingLevel", "")
            ).strip().lower()
            max_turns = (
                _coerce_max_turns(request["maxTurnsPerSession"])
                if "maxTurnsPerSession" in request
                else _coerce_max_turns(current.get("maxTurnsPerSession", DEFAULT_MAX_TURNS_PER_SESSION))
            )

            updated_profiles = []
            for item in self.active["profiles"]:
                if item["profileId"] == profile_id:
                    updated_profiles.append(
                        {
                            **deepcopy(item),
                            "label": label,
                            "cdpUrl": cdp_url,
                            "browser": browser,
                            "headless": headless,
                            "webModel": web_model,
                            "thinkingLevel": thinking_level,
                            "maxTurnsPerSession": max_turns,
                        }
                    )
                else:
                    updated_profiles.append(deepcopy(item))
            self._update_config({"profiles": updated_profiles})
            cached = self.drivers.get(profile_id)
            if cached is not None and hasattr(cached[1], "configure_launch"):
                cached[1].configure_launch(
                    profile_dir=self.context.data_path(f"browser_profiles/{profile_id}"),
                    browser_choice=browser,
                    headless_auto_launch=headless,
                )
            return self.status({})

    def remove(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else {}
        profile_id = str((request or {}).get("profileId") or "").strip()
        with self.lock:
            self._profile(profile_id)
            self._update_config(
                {"profiles": [p for p in self.active["profiles"] if p["profileId"] != profile_id]}
            )
            operation = self.operations.pop(profile_id, None)
            if operation is not None:
                operation.cancelled.set()
            driver_entry = self.drivers.pop(profile_id, None)
            self.session_stores.pop(profile_id, None)
            self.connection_states.pop(profile_id, None)
            self.usage.pop(profile_id, None)
        if driver_entry is not None:
            driver_entry[1].close()
        if operation is not None and operation.worker is not None:
            operation.worker.join(2.0)
        return self.status({})

    def launch_browser(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else None
        if not isinstance(request, Mapping):
            raise ModelError("INVALID_REQUEST", "请求参数无效。")
        profile_id = str(request.get("profileId") or "").strip()
        mode = str(request.get("mode") or "").strip().lower()
        with self.lock:
            profile = self._profile(profile_id)
            cdp_url = str(request.get("cdpUrl") or profile["cdpUrl"])
            browser = str(request.get("browser") or profile["browser"])
            if mode == "headless":
                headless = True
            elif mode == "visible":
                headless = False
            else:
                headless = bool(request["headless"]) if "headless" in request else bool(profile.get("headless", False))
            conn = self.connection_states.get(profile_id) or {}
            cached = self.drivers.get(profile_id)
            currently_headless = bool(conn.get("headless")) or bool(
                cached is not None and getattr(cached[1], "_launched_headless", False)
            )
            restart_if_running = bool(request.get("restartIfRunning", False)) or mode == "headless" or (
                mode == "visible" and currently_headless
            )
            profile_dir = self.context.data_path(f"browser_profiles/{profile_id}")
            if mode in {"headless", "visible"} and bool(profile.get("headless", False)) != headless:
                self._update_config(
                    {
                        "profiles": [
                            dict(p, headless=headless) if p["profileId"] == profile_id else deepcopy(p)
                            for p in self.active["profiles"]
                        ]
                    }
                )
        if restart_if_running and cached is not None and hasattr(cached[1], "disconnect"):
            try:
                cached[1].disconnect()
            except Exception:
                pass
        try:
            launch_info = launch_local_browser(
                cdp_url,
                profile_dir,
                browser=browser,
                headless=headless,
                restart_if_running=restart_if_running,
            )
        except GeminiDriverError as error:
            raise ModelError(error.code, error.message) from error
        with self.lock:
            cached = self.drivers.get(profile_id)
            if cached is not None and hasattr(cached[1], "configure_launch"):
                cached[1].configure_launch(
                    profile_dir=profile_dir,
                    browser_choice=browser,
                    headless_auto_launch=headless,
                    launched_headless=bool(launch_info.get("launched") and headless),
                )
            if launch_info.get("launched"):
                self.connection_states[profile_id] = {
                    "checked": False,
                    "connected": bool(headless),
                    "loggedIn": False,
                    "inputReady": False,
                    "headless": bool(headless),
                    "message": str(launch_info.get("message") or ""),
                }
        self.logger.info(
            "Gemini Web 浏览器启动操作完成",
            fields={
                "profile_id": profile_id,
                "launched": bool(launch_info.get("launched")),
                "headless": bool(headless),
            },
        )
        return {**self.status({}), "message": str(launch_info.get("message") or "")[:240]}

    def start(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else None
        if not isinstance(request, Mapping):
            raise ModelError("INVALID_REQUEST", "请求参数无效。")
        kind = str(request.get("operation") or "")
        identity = str(request.get("requestId") or uuid.uuid4().hex)
        profile_id = str(request.get("profileId") or "").strip()
        if kind not in {"check_status", "test_connection", "sync_models", "usage", "sync_web_models", "switch_web_model"}:
            raise ModelError("INVALID_OPERATION", f"不支持的操作类型：{kind}")

        with self.lock:
            if self.closed:
                raise OperationCancelled()
            self._profile(profile_id)
            previous = self.operations.get(profile_id)
            if previous is not None:
                previous.cancelled.set()
            operation = ProfileOperation({"requestId": identity, "state": "running", "operation": kind})
            self.operations[profile_id] = operation

            def check() -> None:
                if operation.cancelled.is_set() or self.closed:
                    raise OperationCancelled()

            def run() -> None:
                started = time.monotonic()
                failure = None
                try:
                    settings = self.resolve_probe(
                        profile_id,
                        request,
                        require_model=(kind == "test_connection"),
                    )
                    if kind == "check_status":
                        response = self.service.execute(
                            settings,
                            {},
                            cancel_checker=check,
                            progress=lambda _event: None,
                            operation="check_status",
                        )
                        conn_status = response["status"]
                        with self.lock:
                            check()
                            self.connection_states[profile_id] = {
                                "checked": True,
                                "connected": bool(conn_status.get("connected")),
                                "loggedIn": bool(conn_status.get("logged_in")),
                                "inputReady": bool(conn_status.get("input_ready")),
                                "headless": bool(conn_status.get("headless")),
                                "currentWebModel": str(conn_status.get("current_web_model") or ""),
                                "url": str(conn_status.get("url") or ""),
                                "errorCode": str(conn_status.get("error_code") or ""),
                                "message": str(conn_status.get("message") or ""),
                            }
                        if conn_status.get("input_ready"):
                            mode_note = "（无头后台）" if conn_status.get("headless") else ""
                            model_note = (
                                f" · 当前网页模型：{conn_status['current_web_model']}"
                                if conn_status.get("current_web_model")
                                else ""
                            )
                            result = {"state": "completed", "message": f"Gemini Web{mode_note}已登录并就绪{model_note}。"}
                        else:
                            result = {
                                "state": "failed",
                                "code": str(conn_status.get("error_code") or "GEMINI_NOT_READY"),
                                "message": str(conn_status.get("message") or "Gemini Web 尚未就绪。"),
                            }
                    elif kind == "sync_web_models":
                        response = self.service.execute(
                            settings,
                            {},
                            cancel_checker=check,
                            progress=lambda _event: None,
                            operation="list_web_models",
                        )
                        payload = response["webModels"]
                        discovered = _normalize_web_models(payload.get("models"))
                        discovered_thinking = _normalize_thinking_levels(payload.get("thinkingLevels"))
                        with self.lock:
                            check()
                            self._update_config(
                                {
                                    "profiles": [
                                        dict(
                                            p,
                                            webModels=discovered,
                                            thinkingLevels=discovered_thinking or p.get("thinkingLevels", []),
                                        )
                                        if p["profileId"] == profile_id
                                        else deepcopy(p)
                                        for p in self.active["profiles"]
                                    ]
                                }
                            )
                            existing_conn = self.connection_states.get(profile_id) or {}
                            self.connection_states[profile_id] = {
                                **existing_conn,
                                "checked": True,
                                "connected": True,
                                "loggedIn": True,
                                "inputReady": True,
                                "currentWebModel": str(payload.get("current") or existing_conn.get("currentWebModel") or ""),
                            }
                        thinking_note = f"、{len(discovered_thinking)} 个思考档位" if discovered_thinking else ""
                        result = {
                            "state": "completed",
                            "message": f"已同步 {len(discovered)} 个 Gemini 网页模型{thinking_note}。",
                        }
                    elif kind == "switch_web_model":
                        target_web_model = str(request.get("webModel") or "").strip()
                        target_thinking = str(request.get("thinkingLevel") or "").strip().lower()
                        with self.lock:
                            check()
                            current_profile = self._profile(profile_id)
                            selected_meta = next(
                                (m for m in current_profile.get("webModels", []) if m["id"] == target_web_model),
                                None,
                            )
                            effective_thinking = (
                                ""
                                if (selected_meta is not None and not selected_meta.get("supportsThinking", True))
                                else target_thinking
                            )
                            self._update_config(
                                {
                                    "profiles": [
                                        dict(p, webModel=target_web_model, thinkingLevel=effective_thinking)
                                        if p["profileId"] == profile_id
                                        else deepcopy(p)
                                        for p in self.active["profiles"]
                                    ]
                                }
                            )
                        if not target_web_model and not effective_thinking:
                            result = {"state": "completed", "message": "已设为跟随 Gemini 网页当前模型与思考档位。"}
                        else:
                            response = self.service.execute(
                                {**settings, "webModel": target_web_model, "thinkingLevel": effective_thinking},
                                {},
                                cancel_checker=check,
                                progress=lambda _event: None,
                                operation="switch_web_model",
                            )
                            switched = response["webModelSwitch"]
                            updated_list = _normalize_web_models(switched.get("models"))
                            updated_thinking = _normalize_thinking_levels(switched.get("thinkingLevels"))
                            with self.lock:
                                check()
                                self._update_config(
                                    {
                                        "profiles": [
                                            dict(
                                                p,
                                                webModel=target_web_model,
                                                thinkingLevel=effective_thinking,
                                                webModels=updated_list or p.get("webModels", []),
                                                thinkingLevels=updated_thinking or p.get("thinkingLevels", []),
                                            )
                                            if p["profileId"] == profile_id
                                            else deepcopy(p)
                                            for p in self.active["profiles"]
                                        ]
                                    }
                                )
                                existing_conn = self.connection_states.get(profile_id) or {}
                                self.connection_states[profile_id] = {
                                    **existing_conn,
                                    "checked": True,
                                    "connected": True,
                                    "loggedIn": True,
                                    "inputReady": True,
                                    "currentWebModel": str(switched.get("current") or existing_conn.get("currentWebModel") or ""),
                                }
                            parts = []
                            if switched.get("label") or switched.get("current"):
                                parts.append(str(switched.get("label") or switched.get("current")))
                            if switched.get("thinkingLabel"):
                                parts.append(f"思考档位：{switched['thinkingLabel']}")
                            result = {"state": "completed", "message": f"已切换为：{' · '.join(parts) or target_web_model}"}
                    elif kind == "usage":
                        response = self.service.execute(
                            settings,
                            {},
                            cancel_checker=check,
                            progress=lambda _event: None,
                            operation="usage",
                        )
                        usage_data = response["usage"]
                        with self.lock:
                            check()
                            self.usage[profile_id] = usage_data
                            existing_conn = self.connection_states.get(profile_id)
                            if not existing_conn or not existing_conn.get("connected"):
                                self.connection_states[profile_id] = {
                                    "checked": True,
                                    "connected": True,
                                    "loggedIn": True,
                                    "inputReady": bool(existing_conn.get("inputReady")) if existing_conn else True,
                                    "message": "Gemini Web 已就绪。",
                                }
                        result = {"state": "completed", "message": "额度已更新。"}
                    elif kind == "test_connection":
                        response = self.service.execute(
                            settings,
                            {},
                            cancel_checker=check,
                            progress=lambda _event: None,
                            operation="test_connection",
                        )
                        with self.lock:
                            check()
                            self.connection_states[profile_id] = {
                                "checked": True,
                                "connected": True,
                                "loggedIn": True,
                                "inputReady": True,
                                "message": "Gemini Web 已就绪。",
                            }
                        deleted = bool((response.get("diagnostics") or {}).get("deleted"))
                        result = {
                            "state": "completed",
                            "message": "模型测试成功（临时会话已自动删除）。" if deleted else "模型测试成功。",
                            "modelId": settings["model"],
                            "reply": response["message"]["content"],
                        }
                    else:
                        response = self.service.execute(
                            settings,
                            {},
                            cancel_checker=check,
                            progress=lambda _event: None,
                            operation="list_models",
                        )
                        models = _normalize_models(response["models"])
                        with self.lock:
                            check()
                            self._update_config(
                                {
                                    "profiles": [
                                        dict(p, models=models) if p["profileId"] == profile_id else deepcopy(p)
                                        for p in self.active["profiles"]
                                    ]
                                }
                            )
                        result = {"state": "completed", "message": f"已同步 {len(models)} 个模型。"}
                except OperationCancelled:
                    result = {"state": "cancelled", "message": "已取消。"}
                except Exception as error:
                    diagnostics = self.context.exception_diagnostics(error, secrets=())
                    failure = diagnostics
                    result = {
                        "state": "failed",
                        "code": getattr(error, "code", "GEMINI_WEB_OPERATION_FAILED"),
                        "message": diagnostics["diagnostic"],
                        "diagnostics": diagnostics,
                    }

                with self.lock:
                    if operation.cancelled.is_set():
                        result = {"state": "cancelled", "message": "已取消。"}
                    result["elapsedMs"] = round((time.monotonic() - started) * 1000)
                    operation.result = {"requestId": identity, "operation": kind, **result}

                if failure and result["state"] != "cancelled":
                    self.logger.warning(
                        "Gemini Web 操作失败",
                        fields={"operation_id": identity, "profile_id": profile_id, "stage": kind, **failure},
                    )
                else:
                    self.logger.info(
                        "Gemini Web 操作完成",
                        fields={"operation_id": identity, "profile_id": profile_id, "stage": kind, "state": result["state"]},
                    )

            operation.worker = threading.Thread(target=run, name="gemini-web-settings", daemon=True)
            operation.worker.start()
        return self.status({})

    def cancel(self, values: Mapping[str, Any]) -> dict[str, Any]:
        request = values.get("operationRequest") if isinstance(values, Mapping) else {}
        request = request if isinstance(request, Mapping) else {}
        with self.lock:
            operation = self.operations.get(str(request.get("profileId") or ""))
            if operation is not None and request.get("requestId") == operation.result.get("requestId"):
                operation.cancelled.set()
        return {}

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self._stop_event.set()
            for operation in self.operations.values():
                operation.cancelled.set()
            drivers = [entry[1] for entry in self.drivers.values()]
            self.drivers.clear()
            workers = [operation.worker for operation in self.operations.values()]
            refresher = self._usage_refresher
            self._usage_refresher = None
        for driver in drivers:
            driver.close()
        for worker in workers:
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=2.0)
        if refresher is not None and refresher is not threading.current_thread():
            refresher.join(timeout=2.0)

    def register_settings(self) -> None:
        settings = self.context.get("sakura.host.settings")
        settings.register(
            {
                "sectionId": "account",
                "title": "Gemini Web",
                "order": 25,
                "presentation": {
                    "component": "module",
                    "standalone": True,
                    "source": Path(__file__).with_name("frontend").joinpath("account.js").read_text(encoding="utf-8"),
                },
                "fields": [
                    {"key": "profiles", "label": "连接", "type": "data", "default": [], "readonly": True},
                    {"key": "operationRequest", "label": "操作", "type": "data", "default": {}},
                ],
                "actions": [
                    {"actionId": action_id, "label": label}
                    for action_id, label in (
                        ("add", "添加模型服务"),
                        ("updateProfile", "更新配置"),
                        ("remove", "删除模型服务"),
                        ("launchBrowser", "启动浏览器登录 Gemini"),
                        ("start", "开始"),
                        ("status", "查看状态"),
                        ("cancel", "取消"),
                    )
                ],
            },
            load=self.load,
            save=lambda _values: {"applicationState": "applied"},
            actions={
                "add": self.add,
                "updateProfile": self.update_profile,
                "remove": self.remove,
                "launchBrowser": self.launch_browser,
                "start": self.start,
                "status": self.status,
                "cancel": self.cancel,
            },
        )
        settings.place("account", page_id="host:providers", order=25)
