"""Tests for the native Sakura ModelProvider plugin sakura.model.gemini_web."""

from __future__ import annotations

import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAKURA_ROOT = ROOT / "Sakura"
PLUGIN_DIR = ROOT
for path in (
    SAKURA_ROOT / "app" / "plugin_sdk",
    SAKURA_ROOT,
    ROOT,
):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from app.plugins.inventory import PluginInventory
from sakura_model import ModelError
from cdp_driver import (
    GeminiDriverError,
    format_web_model_label,
    parse_thinking_level_items,
    parse_usage_page_text,
    parse_web_model_items,
    validate_loopback_cdp_url,
)
from plugin import GeminiWebModelPlugin
from profiles import _normalize_models, _normalize_web_models
from sessions import (
    CharacterSessionStore,
    format_session_title,
    parse_sidebar_character_sessions,
)
from transport import (
    MAX_IMAGES_PER_REQUEST,
    MODEL_NEW_CHAT,
    MODEL_REUSE_TAB,
    build_request_payload,
    compute_persona_key,
    execute as execute_transport,
    extract_json_payload,
)


class _FakeDriver:
    def __init__(self, reply: str = "OK") -> None:
        self.reply = reply
        self.turn_count = 0
        self.closed = False
        self.calls: list[dict[str, Any]] = []

    def status(self) -> dict[str, Any]:
        return {
            "connected": True,
            "cdp_url": "http://127.0.0.1:9333",
            "url": "https://gemini.google.com/app",
            "title": "Google Gemini",
            "logged_in": True,
            "input_ready": True,
            "turn_count": self.turn_count,
            "message": "Gemini Web 已就绪。",
        }

    def fetch_usage(self, *, timeout_seconds: float = 25.0, cancel_checker: Any = None) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        return {
            "email": "sakura.demo@gmail.com",
            "plan": "PRO",
            "windows": [
                {"label": "当前用量", "usedPercent": 32.0, "resetText": "17:41"},
                {"label": "每周限额", "usedPercent": 3.0, "resetText": "12月2日9:41"},
            ],
            "extraUsage": "Off",
            "updatedAt": 1764321000,
        }

    def list_web_models(self, *, cancel_checker: Any = None) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        return {
            "current": "Gemini Hydrogen",
            "selectedId": "bard-mode-option-hydrogen",
            "models": [
                {"id": "bard-mode-option-auto", "label": "自动 · 根据需求调整回答", "selected": False, "supportsThinking": False},
                {"id": "bard-mode-option-hydrogen", "label": "日常帮助 · Hydrogen", "selected": True, "supportsThinking": True},
                {"id": "bard-mode-option-neon", "label": "更深入的分析 · Neon", "selected": False, "supportsThinking": True},
            ],
            "thinkingLevels": [
                {"id": "low", "label": "低 · 快速、高效", "selected": True},
                {"id": "medium", "label": "中 · 深度适中", "selected": False},
                {"id": "high", "label": "高 · 超级详尽", "selected": False},
            ],
            "selectedThinkingLevel": "low",
            "hasThinkingMenu": True,
        }

    def select_web_model(
        self,
        mode_id: str,
        *,
        thinking_level: str = "",
        cancel_checker: Any = None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        return {
            "switched": True,
            "current": "Gemini Neon",
            "selectedId": mode_id,
            "label": "更深入的分析 · Neon",
            "selectedThinkingLevel": thinking_level,
            "thinkingLabel": "中 · 深度适中" if thinking_level == "medium" else "",
            "models": [
                {"id": "bard-mode-option-auto", "label": "自动 · 根据需求调整回答", "selected": False, "supportsThinking": False},
                {"id": "bard-mode-option-hydrogen", "label": "日常帮助 · Hydrogen", "selected": False, "supportsThinking": True},
                {"id": "bard-mode-option-neon", "label": "更深入的分析 · Neon", "selected": True, "supportsThinking": True},
            ],
            "thinkingLevels": [
                {"id": "low", "label": "低 · 快速、高效", "selected": thinking_level == "low"},
                {"id": "medium", "label": "中 · 深度适中", "selected": thinking_level == "medium"},
                {"id": "high", "label": "高 · 超级详尽", "selected": thinking_level == "high"},
            ],
        }

    def run_connection_test(
        self,
        prompt: str = "只回复 OK 两个字母，不要附加其他内容。",
        *,
        web_model: str = "",
        thinking_level: str = "",
        timeout_seconds: float = 60.0,
        cancel_checker: Any = None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        self.calls.append(
            {
                "prompt": prompt,
                "web_model": web_model,
                "thinking_level": thinking_level,
                "temporary_test": True,
                "timeout": timeout_seconds,
            }
        )
        return {
            "reply": self.reply,
            "deleted": True,
            "conversationUrl": "https://gemini.google.com/app/testtemp01",
        }

    def send_message(
        self,
        prompt: str,
        *,
        images: list[dict[str, str]] | None = None,
        web_model: str = "",
        thinking_level: str = "",
        new_chat: bool = False,
        timeout_seconds: float = 120.0,
        cancel_checker: Any = None,
        progress_callback: Any = None,
    ) -> str:
        if cancel_checker is not None:
            cancel_checker()
        self.calls.append(
            {
                "prompt": prompt,
                "images": list(images or ()),
                "web_model": web_model,
                "thinking_level": thinking_level,
                "new_chat": new_chat,
                "timeout": timeout_seconds,
            }
        )
        if progress_callback is not None:
            half = max(1, len(self.reply) // 2)
            progress_callback(self.reply[:half])
            if half < len(self.reply):
                progress_callback(self.reply[half:])
        self.turn_count += 1
        return self.reply

    def close(self) -> None:
        self.closed = True


class _MockConfig:
    def __init__(self, initial: dict[str, Any]) -> None:
        self._data = dict(initial)
        self._handlers: list[Any] = []

    def get(self) -> dict[str, Any]:
        return dict(self._data)

    def replace(self, values: dict[str, Any]) -> str:
        self._data = dict(values)
        return self._notify()

    def update(self, patch: dict[str, Any]) -> str:
        self._data.update(patch)
        return self._notify()

    def _notify(self) -> str:
        res = "applied"
        for handler in self._handlers:
            res = handler(dict(self._data))
        return res

    def on_change(self, handler: Any) -> None:
        self._handlers.append(handler)


class _MockArtifacts:
    def __init__(self, tmp_path: Path) -> None:
        self._root = tmp_path / "artifacts"
        self._root.mkdir(parents=True, exist_ok=True)
        self._items: dict[str, dict[str, Any]] = {}

    def allocate(self, descriptor: dict[str, Any]) -> dict[str, Any]:
        aid = f"art-{len(self._items) + 1}"
        path = self._root / f"{aid}{descriptor.get('suffix', '.bin')}"
        self._items[aid] = {"path": path, "mediaType": descriptor["mediaType"]}
        return {"artifactId": aid, "path": str(path)}

    def commit(self, artifact_id: str) -> dict[str, Any]:
        item = self._items[artifact_id]
        return {
            "artifactId": artifact_id,
            "mediaType": item["mediaType"],
            "byteLength": item["path"].stat().st_size,
        }

    def deliver(self, artifact_id: str, target: dict[str, Any], operation_id: str) -> dict[str, Any]:
        return {"artifactId": artifact_id, "target": target, "operationId": operation_id}

    def release(self, artifact_id: str) -> dict[str, Any]:
        return {"released": self._items.pop(artifact_id, None) is not None}

    def release_delivered(self, _artifact_id: str, _operation_id: str) -> dict[str, Any]:
        return {"released": True}

    def release_received(self, _artifact_id: str) -> dict[str, Any]:
        return {"released": True}


class _MockContext:
    def __init__(self, tmp_path: Path) -> None:
        self.plugin_id = "sakura.model.gemini_web"
        self.caller_id = "sakura.assistant"
        self.caller_scope = "scope-1"
        self._data_root = tmp_path / "data"
        self._data_root.mkdir(parents=True, exist_ok=True)
        self.config = _MockConfig({"timeout_seconds": 60})
        self.artifacts = _MockArtifacts(tmp_path)
        self.settings_registrations: list[dict[str, Any]] = []
        self.placements: list[dict[str, Any]] = []
        self.providers: list[dict[str, Any]] = []
        self.provided: dict[str, tuple[Any, tuple[str, ...]]] = {}
        self.effects: list[Any] = []
        self.events: dict[str, list[Any]] = {}
        self.logs: list[tuple[str, str]] = []

        ctx = self

        class _Logger:
            def info(self, msg: str, *, fields=None) -> bool:
                ctx.logs.append(("info", msg))
                return True

            def warning(self, msg: str, *, fields=None) -> bool:
                ctx.logs.append(("warning", msg))
                return True

            def error(self, msg: str, *, fields=None) -> bool:
                ctx.logs.append(("error", msg))
                return True

        class _Settings:
            def register(self, descriptor, *, load=None, save=None, actions=None) -> None:
                ctx.settings_registrations.append(
                    {
                        "descriptor": descriptor,
                        "load": load,
                        "save": save,
                        "actions": dict(actions or {}),
                    }
                )

            def place(self, section_id: str, *, page_id: str, order: int = 100) -> None:
                ctx.placements.append({"sectionId": section_id, "pageId": page_id, "order": order})

        class _ModelSlots:
            def register_provider(self, descriptor: dict[str, Any], *, catalog: Any) -> None:
                ctx.providers.append({"descriptor": descriptor, "catalog": catalog})

        self.active_character = {"characterId": "char_tsubaki", "characterName": "朱雀院椿"}

        class _ChatHost:
            def current(self) -> dict[str, Any]:
                return {"sessionId": "sess-1", **ctx.active_character, "idle": True}

        self._logger = _Logger()
        self._settings = _Settings()
        self._model_slots = _ModelSlots()
        self._chat = _ChatHost()

    def data_path(self, relative: str) -> Path:
        return self._data_root / relative

    def exception_diagnostics(self, error: BaseException, *, secrets=()) -> dict[str, Any]:
        return {"diagnostic": str(error), "reason_code": getattr(error, "code", "ERROR")}

    def get(self, key: str) -> Any:
        return {
            "sakura.host.artifacts": self.artifacts,
            "sakura.host.model_slots.v2": self._model_slots,
            "sakura.host.settings": self._settings,
            "sakura.host.logging": self._logger,
            "sakura.host.chat": self._chat,
        }[key]

    def provide(self, key: str, service: Any, *, exports=()) -> None:
        self.provided[key] = (service, tuple(exports))

    def on(self, event_name: str, handler: Any) -> None:
        self.events.setdefault(event_name, []).append(handler)

    def effect(self, cleanup: Any) -> None:
        self.effects.append(cleanup)


def test_gemini_web_plugin_manifest_passes_sakura_inventory(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "user" / "sakura.model.gemini_web"
    target.mkdir(parents=True)
    for item in (
        "plugin.yaml",
        "plugin.py",
        "profiles.py",
        "cdp_driver.py",
        "transport.py",
        "sessions.py",
        "config.json",
        "requirements.txt",
        "LICENSE",
        "README.md",
    ):
        shutil.copy2(PLUGIN_DIR / item, target / item)
    shutil.copytree(PLUGIN_DIR / "frontend", target / "frontend")

    snapshot = PluginInventory(tmp_path).scan()
    assert len(snapshot.records) == 1
    record = snapshot.records[0]
    assert record.plugin_id == "sakura.model.gemini_web"
    assert record.runtime_eligible is True
    assert record.reason_code == "READY"
    assert record.provides == ("sakura.model.gemini_web",)
    assert "sakura.model.openai_compatible" in record.requires
    assert record.presentation_kind == "provider"
    assert record.presentation_category == "model"
    assert record.presentation_icon == "sparkles"


def test_model_provider_lifecycle_streaming_and_profile_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed_action_keys = {"values", "message", "applicationState"}

    def assert_valid_action_result(res: Any) -> dict[str, Any]:
        assert isinstance(res, dict)
        assert set(res.keys()) <= allowed_action_keys
        if "message" in res:
            assert isinstance(res["message"], str) and len(res["message"]) <= 240
        return res

    ctx = _MockContext(tmp_path)
    plugin = GeminiWebModelPlugin()
    plugin.setup(ctx)
    try:
        assert "sakura.model.gemini_web" in ctx.provided
        assert ctx.placements == [{"sectionId": "account", "pageId": "host:providers", "order": 25}]
        reg = ctx.settings_registrations[0]
        declared_actions = {a["actionId"] for a in reg["descriptor"]["actions"]}
        assert declared_actions == set(reg["actions"].keys())

        added = assert_valid_action_result(reg["actions"]["add"]({"operationRequest": {"createdAt": 123456}}))
        profiles = added["values"]["profiles"]
        assert len(profiles) == 1
        pid = profiles[0]["profileId"]

        import profiles as profiles_mod

        launch_calls: list[dict[str, Any]] = []

        def fake_launch(
            cdp_url: str,
            profile_dir: Path,
            browser: str = "auto",
            headless: bool = False,
            restart_if_running: bool = False,
        ) -> dict[str, Any]:
            launch_calls.append(
                {
                    "cdp_url": cdp_url,
                    "browser": browser,
                    "headless": headless,
                    "restart_if_running": restart_if_running,
                }
            )
            return {
                "launched": True,
                "alreadyRunning": False,
                "headless": headless,
                "cdpUrl": cdp_url,
                "message": "已在后台静默启动无头浏览器。" if headless else "已打开可见浏览器窗口。",
            }

        monkeypatch.setattr(profiles_mod, "launch_local_browser", fake_launch)
        launched = assert_valid_action_result(
            reg["actions"]["launchBrowser"](
                {
                    "operationRequest": {
                        "profileId": pid,
                        "cdpUrl": "http://127.0.0.1:9333",
                        "browser": "auto",
                        "mode": "visible",
                    }
                }
            )
        )
        assert "可见浏览器" in launched["message"]
        assert launch_calls[-1]["headless"] is False

        launched_headless = assert_valid_action_result(
            reg["actions"]["launchBrowser"](
                {
                    "operationRequest": {
                        "profileId": pid,
                        "cdpUrl": "http://127.0.0.1:9333",
                        "browser": "auto",
                        "mode": "headless",
                    }
                }
            )
        )
        assert "无头浏览器" in launched_headless["message"]
        assert launch_calls[-1]["headless"] is True
        assert launch_calls[-1]["restart_if_running"] is True
        assert launched_headless["values"]["profiles"][0]["headless"] is True

        catalog = plugin.catalog()
        assert catalog[0]["profileId"] == pid
        assert [m["modelId"] for m in catalog[0]["models"]] == [MODEL_NEW_CHAT, MODEL_REUSE_TAB]

        desc = plugin.describe(pid, MODEL_NEW_CHAT)
        assert desc["contextWindowTokens"] == 128000
        assert desc["inputModalities"] == ["text", "image"]
        assert desc["supportsTools"] is False

        # Reject non-loopback CDP addresses.
        with pytest.raises(ModelError, match="本机回环地址"):
            reg["actions"]["updateProfile"](
                {"operationRequest": {"profileId": pid, "label": "X", "cdpUrl": "http://192.168.1.50:9333"}}
            )

        fake_driver = _FakeDriver(
            '好的，给你 JSON：\n```json\n{"segments":[{"ja":"おかえりなさい！","zh":"欢迎回来！","tone":"开心","control":{"version":1,"resourceId":"main","payload":{"key":"smile"}}}]}\n```'
        )
        plugin.profiles.drivers[pid] = ("http://127.0.0.1:9333", fake_driver)  # type: ignore[assignment]

        # Run async begin -> poll -> result -> release through real ModelProvider.
        op_id = "op-test-1"
        plugin.begin(
            {
                "operationId": op_id,
                "profileId": pid,
                "modelId": MODEL_NEW_CHAT,
                "request": {
                    "messages": [{"role": "user", "content": "我回来了"}],
                    "responseFormat": {"type": "json_schema"},
                    "stream": True,
                },
            }
        )
        seq = 0
        deltas: list[str] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            polled = plugin.poll(op_id, seq, 250)
            seq = polled["sequence"]
            for event in polled["progress"]:
                if event.get("type") == "text_delta":
                    deltas.append(event["text"])
            if polled["state"] != "running":
                assert polled["state"] == "completed"
                break
        res = plugin.result(op_id)
        plugin.release(op_id)

        import json

        content = res["response"]["message"]["content"]
        assert "".join(deltas) == fake_driver.reply
        parsed = json.loads(content)
        assert isinstance(parsed["segments"], list) and len(parsed["segments"]) == 1
        segment = parsed["segments"][0]
        assert segment["ja"] == "おかえりなさい！"
        assert segment["zh"] == "欢迎回来！"
        assert segment["tone"] == "开心"
        assert segment["control"] == {
            "version": 1,
            "resourceId": "main",
            "payload": {"key": "smile"},
        }
        assert fake_driver.calls[-1]["new_chat"] is True

        # Check async settings probe actions (check_status & test_connection).
        fake_driver.reply = "OK"
        reg["actions"]["start"](
            {"operationRequest": {"profileId": pid, "operation": "check_status", "requestId": "req-check"}}
        )
        for _ in range(50):
            st = reg["actions"]["status"]({})["values"]["profiles"][0]["operationResult"]
            if st.get("state") in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert st["state"] == "completed"

        reg["actions"]["start"](
            {
                "operationRequest": {
                    "profileId": pid,
                    "operation": "test_connection",
                    "modelId": MODEL_REUSE_TAB,
                    "requestId": "req-conn",
                }
            }
        )
        for _ in range(50):
            st2 = reg["actions"]["status"]({})["values"]["profiles"][0]["operationResult"]
            if st2.get("state") in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert st2["state"] == "completed"
        assert st2["reply"] == "OK"
        assert "临时会话已自动删除" in st2["message"]
        assert fake_driver.calls[-1]["temporary_test"] is True

        # Check official usage fetch action.
        assert_valid_action_result(
            reg["actions"]["start"](
                {"operationRequest": {"profileId": pid, "operation": "usage", "requestId": "req-usage"}}
            )
        )
        usage_profile = None
        for _ in range(50):
            usage_profile = assert_valid_action_result(reg["actions"]["status"]({}))["values"]["profiles"][0]
            if usage_profile["operationResult"].get("state") in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert usage_profile is not None
        assert usage_profile["operationResult"]["state"] == "completed"
        assert usage_profile["usage"]["email"] == "sakura.demo@gmail.com"
        assert usage_profile["usage"]["plan"] == "PRO"
        assert len(usage_profile["usage"]["windows"]) == 2
        assert usage_profile["usage"]["windows"][0]["usedPercent"] == 32.0
        assert usage_profile["usage"]["windows"][0]["resetText"] == "17:41"

        # Check web model sync & live switch actions.
        assert_valid_action_result(
            reg["actions"]["start"](
                {"operationRequest": {"profileId": pid, "operation": "sync_web_models", "requestId": "req-wm"}}
            )
        )
        wm_profile = None
        for _ in range(50):
            wm_profile = assert_valid_action_result(reg["actions"]["status"]({}))["values"]["profiles"][0]
            if wm_profile["operationResult"].get("state") in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert wm_profile is not None
        assert wm_profile["operationResult"]["state"] == "completed"
        assert len(wm_profile["webModels"]) == 3

        assert_valid_action_result(
            reg["actions"]["start"](
                {
                    "operationRequest": {
                        "profileId": pid,
                        "operation": "switch_web_model",
                        "webModel": "bard-mode-option-neon",
                        "thinkingLevel": "medium",
                        "requestId": "req-switch",
                    }
                }
            )
        )
        sw_profile = None
        for _ in range(50):
            sw_profile = assert_valid_action_result(reg["actions"]["status"]({}))["values"]["profiles"][0]
            if sw_profile["operationResult"].get("state") in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert sw_profile is not None
        assert sw_profile["operationResult"]["state"] == "completed"
        assert sw_profile["webModel"] == "bard-mode-option-neon"
        assert sw_profile["thinkingLevel"] == "medium"
        resolved = plugin.profiles.resolve(pid, MODEL_NEW_CHAT)
        assert resolved["webModel"] == "bard-mode-option-neon"
        assert resolved["thinkingLevel"] == "medium"

        # Removing profile closes driver cleanly.
        reg["actions"]["remove"]({"operationRequest": {"profileId": pid}})
        assert fake_driver.closed is True
    finally:
        for cleanup in reversed(ctx.effects):
            cleanup()


def test_loopback_validation_and_json_extraction() -> None:
    url, host, port = validate_loopback_cdp_url("http://localhost:9333/")
    assert (url, host, port) == ("http://localhost:9333", "localhost", 9333)
    with pytest.raises(GeminiDriverError):
        validate_loopback_cdp_url("http://10.0.0.1:9333")

    wrapped = 'Here is the JSON:\n{"segments":[{"ja":"はい","zh":"好的"}]}\nHope that helps!'
    assert extract_json_payload(wrapped) == '{"segments":[{"ja":"はい","zh":"好的"}]}'

    # Regression: unescaped quote inside visual_observation.visible_texts must NOT cause
    # extract_json_payload to slice out an inner segment object and drop the outer "segments" key.
    malformed_outer = (
        '{"segments":[{"ja":"見えた","zh":"看到了","tone":"惊讶"}],'
        '"visual_observation":{"summary":"screenshot","visible_texts":["pe":","trol"],"confidence":0.95}}'
    )
    extracted_outer = extract_json_payload(malformed_outer)
    assert extracted_outer == malformed_outer
    assert extracted_outer.startswith('{"segments":')

    # Prose wrapping a malformed outer JSON must also keep the full outer object.
    wrapped_malformed = f"说明如下：\n```json\n{malformed_outer}\n```\n完成。"
    assert extract_json_payload(wrapped_malformed) == malformed_outer


def test_parse_gemini_official_usage_page_multilingual() -> None:
    zh_body = """
用量限额
PRO

方案的用量限额决定你在一段时间内可享受的 Gemini 用量。高级模型和功能可能会消耗更多额度。了解详情

刚刚更新

当前用量
info
已使用 32%
重置时间：17:41
每周限额
重置时间：12月2日9:41
已使用 3%
使用 AI Ultra，用量限额是原来的 5 倍
SGD 139.99/月
升级
用量设置
额外用量
Off
arrow_forward_ios
"""
    zh = parse_usage_page_text(
        zh_body,
        account_label="Google 账号： Test User (user@gmail.com), Google One 会员",
        updated_at=1764321000,
    )
    assert zh["email"] == "user@gmail.com"
    assert zh["plan"] == "PRO"
    assert zh["extraUsage"] == "Off"
    assert zh["updatedAt"] == 1764321000
    assert zh["windows"] == [
        {"label": "当前用量", "usedPercent": 32.0, "resetText": "17:41"},
        {"label": "每周限额", "usedPercent": 3.0, "resetText": "12月2日9:41"},
    ]

    en_body = """
Usage limits
AI Pro
Updated just now
Current usage
41.5% used
Resets at 5:41 PM
Weekly limit
Resets Dec 2, 9:41 AM
12% used
Usage settings
Extra usage
On
"""
    en = parse_usage_page_text(en_body, updated_at=1764321000)
    assert en["plan"] == "PRO"
    assert en["extraUsage"] == "On"
    assert en["windows"] == [
        {"label": "当前用量", "usedPercent": 41.5, "resetText": "5:41 PM"},
        {"label": "每周限额", "usedPercent": 12.0, "resetText": "Dec 2, 9:41 AM"},
    ]


def test_parse_gemini_web_model_items_filters_upsell_and_formats_labels() -> None:
    assert format_web_model_label("日常帮助\n4\nHydrogen") == "日常帮助 · Hydrogen"
    items = parse_web_model_items(
        [
            {"id": "bard-mode-option-auto", "testid": "bard-mode-option-auto", "rawText": "自动\n根据需求调整回答", "selected": False},
            {"id": "bard-mode-option-h", "testid": "bard-mode-option-h", "rawText": "日常帮助\n4\nHydrogen", "selected": True},
            {
                "id": "bard-mode-option-upsell_MODE_CATEGORY_ULTRA",
                "testid": "bard-mode-option-upsell_MODE_CATEGORY_ULTRA",
                "rawText": "代码和复杂工作\n4\nCarbon",
                "selected": False,
            },
        ]
    )
    assert items == [
        {"id": "bard-mode-option-auto", "label": "自动 · 根据需求调整回答", "selected": False, "supportsThinking": False},
        {"id": "bard-mode-option-h", "label": "日常帮助 · Hydrogen", "selected": True, "supportsThinking": True},
    ]

    levels = parse_thinking_level_items(
        [
            {"rawText": "低\n快速、高效", "selected": True},
            {"rawText": "中\n深度适中", "selected": False},
            {"rawText": "高\n超级详尽", "selected": False},
        ]
    )
    assert levels == [
        {"id": "low", "label": "低 · 快速、高效", "selected": True},
        {"id": "medium", "label": "中 · 深度适中", "selected": False},
        {"id": "high", "label": "高 · 超级详尽", "selected": False},
    ]

    # Legacy v0.4.0 cached webModels containing 低/中/高 must be cleaned automatically.
    cleaned = _normalize_web_models(
        [
            {"id": "bard-mode-option-auto", "label": "自动 · 根据需求调整回答", "selected": False},
            {"id": "bard-mode-option-h", "label": "日常帮助 · 4 Hydrogen", "selected": True},
            {"id": "低 快速、高效", "label": "低 快速、高效", "selected": True},
            {"id": "中 深度适中", "label": "中 深度适中", "selected": False},
        ]
    )
    assert [m["id"] for m in cleaned] == ["bard-mode-option-auto", "bard-mode-option-h"]
    assert cleaned[0]["supportsThinking"] is False
    assert cleaned[1]["supportsThinking"] is True


def test_usage_auto_refresh_periodic_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import profiles as profiles_mod

    monkeypatch.setattr(profiles_mod, "USAGE_AUTO_REFRESH_INTERVAL_SECONDS", 0.04)
    port_state = {"open": False}
    monkeypatch.setattr(profiles_mod, "_port_open", lambda _host, _port, timeout=0.3: port_state["open"])

    fetch_count = {"n": 0}

    class _CountingDriver(_FakeDriver):
        def fetch_usage(self, *, timeout_seconds: float = 25.0, cancel_checker: Any = None) -> dict[str, Any]:
            if cancel_checker is not None:
                cancel_checker()
            fetch_count["n"] += 1
            return {
                "email": "auto@gmail.com",
                "plan": "PRO",
                "windows": [{"label": "当前用量", "usedPercent": float(10 + fetch_count["n"]), "resetText": "18:00"}],
                "extraUsage": "Off",
                "updatedAt": int(time.time()) - 10,
            }

    ctx = _MockContext(tmp_path)
    plugin = GeminiWebModelPlugin()
    plugin.setup(ctx)
    try:
        reg = ctx.settings_registrations[0]
        pid = reg["actions"]["add"]({"operationRequest": {"createdAt": 1}})["values"]["profiles"][0]["profileId"]
        driver = _CountingDriver()
        plugin.profiles.drivers[pid] = ("http://127.0.0.1:9333", driver)  # type: ignore[assignment]

        # When CDP port is closed, periodic refresher skips without calling fetch_usage.
        time.sleep(0.12)
        assert fetch_count["n"] == 0

        # Once CDP port is open, periodic refresher updates usage automatically.
        port_state["open"] = True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and fetch_count["n"] < 2:
            time.sleep(0.03)
        assert fetch_count["n"] >= 2
        profile = reg["actions"]["status"]({})["values"]["profiles"][0]
        assert profile["usage"]["email"] == "auto@gmail.com"
        assert profile["usage"]["windows"][0]["usedPercent"] >= 11.0
    finally:
        for cleanup in reversed(ctx.effects):
            cleanup()


def test_reuse_tab_character_switch_and_blank_new_session_injection() -> None:
    class _StatefulReuseDriver:
        def __init__(self, initial_page_responses: int = 0) -> None:
            self.page_responses = initial_page_responses
            self.turn_count = 0
            self.active_persona_key = ""
            self.calls: list[dict[str, Any]] = []

        def inspect_reuse_session(self, persona_key: str, *, cancel_checker: Any = None) -> tuple[bool, bool]:
            if cancel_checker is not None:
                cancel_checker()
            persona_changed = bool(
                persona_key and self.active_persona_key and persona_key != self.active_persona_key
            )
            if persona_changed:
                return True, True
            if self.turn_count == 0 or (persona_key and not self.active_persona_key):
                return (self.page_responses > 0), True
            if self.page_responses == 0:
                return False, True
            return False, False

        def send_message(
            self,
            prompt: str,
            *,
            persona_key: str = "",
            new_chat: bool = False,
            **_kwargs: Any,
        ) -> str:
            if new_chat:
                self.page_responses = 0
                self.turn_count = 0
                self.active_persona_key = ""
            self.calls.append({"prompt": prompt, "new_chat": new_chat, "persona_key": persona_key})
            self.page_responses += 1
            if persona_key:
                self.active_persona_key = persona_key
                self.turn_count += 1
            return "OK"

    # Stable persona key ignores ISO timestamps.
    k1 = compute_persona_key([{"role": "system", "content": "你是角色A 当前时间 2026-11-29T01:50:00+08:00"}])
    k1_later = compute_persona_key([{"role": "system", "content": "你是角色A 当前时间 2026-11-29T02:10:00+08:00"}])
    k2 = compute_persona_key([{"role": "system", "content": "你是角色B（Ciallo）"}])
    assert k1 == k1_later and k1 != k2

    settings = {"model": MODEL_REUSE_TAB, "timeout_seconds": 60}
    char_a_msgs = [
        {"role": "system", "content": "你是角色A"},
        {"role": "assistant", "content": "角色A开场白"},
        {"role": "user", "content": "你好A"},
    ]
    char_b_msgs = [
        {"role": "system", "content": "你是角色B（Ciallo）"},
        {"role": "assistant", "content": "Ciallo开场白"},
        {"role": "user", "content": "ciallo"},
    ]

    # Case 1: Startup with leftover old chat on browser tab -> must open clean new chat & inject Character A.
    driver = _StatefulReuseDriver(initial_page_responses=5)
    execute_transport(driver, settings, {"messages": char_a_msgs}, cancel_checker=lambda: None, progress=None)
    assert driver.calls[-1]["new_chat"] is True
    assert "[System]\n你是角色A" in driver.calls[-1]["prompt"]

    # Case 2: Second turn with same Character A -> reuse tab, send only trailing user turn.
    execute_transport(
        driver,
        settings,
        {"messages": [*char_a_msgs, {"role": "assistant", "content": "A回复"}, {"role": "user", "content": "继续聊"}]},
        cancel_checker=lambda: None,
        progress=None,
    )
    assert driver.calls[-1]["new_chat"] is False
    assert "[System]" not in driver.calls[-1]["prompt"]
    assert "继续聊" in driver.calls[-1]["prompt"]

    # Case 3: Switch to Character B -> must open NEW chat (not inside A's chat!) and inject Character B!
    execute_transport(driver, settings, {"messages": char_b_msgs}, cancel_checker=lambda: None, progress=None)
    assert driver.calls[-1]["new_chat"] is True
    assert "[System]\n你是角色B（Ciallo）" in driver.calls[-1]["prompt"]

    # Case 4: Browser restarted / blank new chat opened -> must re-inject Character B instead of bare "ciallo"!
    driver.page_responses = 0
    execute_transport(driver, settings, {"messages": char_b_msgs}, cancel_checker=lambda: None, progress=None)
    assert driver.calls[-1]["new_chat"] is False
    assert "[System]\n你是角色B（Ciallo）" in driver.calls[-1]["prompt"]


def test_per_character_independent_sessions_naming_rotation_and_restart(tmp_path: Path) -> None:
    assert format_session_title("朱雀院椿", 1) == "朱雀院椿1"
    assert format_session_title("朱雀院椿", 2) == "朱雀院椿2"

    found = parse_sidebar_character_sessions(
        [
            {"href": "/app/1111111111", "title": "朱雀院椿1"},
            {"href": "/app/2222222222", "title": "朱雀院椿2"},
            {"href": "/app/3333333333", "title": "夜乃桜1"},
        ],
        "朱雀院椿",
    )
    assert found == {
        "sessionIndex": 2,
        "sessionUrl": "https://gemini.google.com/app/2222222222",
        "title": "朱雀院椿2",
    }

    store_path = tmp_path / "sessions" / "p1.json"
    store = CharacterSessionStore(store_path)

    class _MockMultiChatDriver:
        def __init__(self) -> None:
            self.chats: dict[str, dict[str, Any]] = {}
            self.current_url = "https://gemini.google.com/app"
            self.seq = 0
            self.calls: list[dict[str, Any]] = []
            self.renames: list[tuple[str, str]] = []

        def prepare_character_session(
            self,
            *,
            character_key: str,
            character_id: str,
            character_name: str,
            persona_key: str,
            max_turns: int,
            store: CharacterSessionStore | None,
            cancel_checker: Any = None,
        ) -> dict[str, Any]:
            rec = store.get(character_key) if store else None
            if rec is None or not rec.get("sessionUrl"):
                return {
                    "characterKey": character_key,
                    "characterId": character_id,
                    "characterName": character_name,
                    "personaKey": persona_key,
                    "sessionIndex": 1,
                    "targetTitle": format_session_title(character_name, 1),
                    "baseTurnCount": 0,
                    "openNewChat": True,
                    "includeHistory": True,
                    "needsRename": True,
                    "sessionUrl": "",
                }
            if max_turns > 0 and rec["turnCount"] >= max_turns:
                next_idx = rec["sessionIndex"] + 1
                return {
                    "characterKey": character_key,
                    "characterId": character_id,
                    "characterName": character_name,
                    "personaKey": persona_key,
                    "sessionIndex": next_idx,
                    "targetTitle": format_session_title(character_name, next_idx),
                    "baseTurnCount": 0,
                    "openNewChat": True,
                    "includeHistory": True,
                    "needsRename": True,
                    "sessionUrl": "",
                }
            self.current_url = rec["sessionUrl"]
            return {
                "characterKey": character_key,
                "characterId": character_id,
                "characterName": character_name,
                "personaKey": persona_key,
                "sessionIndex": rec["sessionIndex"],
                "targetTitle": format_session_title(character_name, rec["sessionIndex"]),
                "baseTurnCount": rec["turnCount"],
                "openNewChat": False,
                "includeHistory": False,
                "needsRename": not rec.get("renamed", False),
                "sessionUrl": rec["sessionUrl"],
            }

        def send_message(self, prompt: str, *, new_chat: bool = False, **_kwargs: Any) -> str:
            if new_chat or self.current_url == "https://gemini.google.com/app":
                self.seq += 1
                self.current_url = f"https://gemini.google.com/app/conv{self.seq:06d}"
                self.chats[self.current_url] = {"turns": 0, "title": ""}
            self.chats[self.current_url]["turns"] += 1
            self.calls.append({"url": self.current_url, "new_chat": new_chat, "prompt": prompt})
            return "OK"

        def finalize_character_session(
            self,
            plan: dict[str, Any],
            *,
            store: CharacterSessionStore | None,
            cancel_checker: Any = None,
        ) -> dict[str, Any] | None:
            if plan.get("needsRename"):
                self.chats[self.current_url]["title"] = plan["targetTitle"]
                self.renames.append((self.current_url, plan["targetTitle"]))
            assert store is not None
            return store.upsert(
                plan["characterKey"],
                character_id=plan["characterId"],
                character_name=plan["characterName"],
                persona_key=plan["personaKey"],
                session_index=plan["sessionIndex"],
                session_url=self.current_url,
                turn_count=plan["baseTurnCount"] + 1,
                renamed=True,
            )

    driver = _MockMultiChatDriver()
    tsubaki_msgs = [{"role": "system", "content": "你是朱雀院椿"}, {"role": "user", "content": "早上好"}]
    sakura_msgs = [{"role": "system", "content": "你是夜乃桜"}, {"role": "user", "content": "晚上好"}]

    # Turn 1 for 朱雀院椿 -> creates 朱雀院椿1 & injects character card.
    res1 = execute_transport(
        driver,
        {
            "model": MODEL_REUSE_TAB,
            "characterId": "c_tsubaki",
            "characterName": "朱雀院椿",
            "maxTurnsPerSession": 2,
            "sessionStore": store,
        },
        {"messages": tsubaki_msgs},
        cancel_checker=lambda: None,
        progress=None,
    )
    assert res1["diagnostics"]["sessionTitle"] == "朱雀院椿1"
    assert res1["diagnostics"]["sessionTurnCount"] == 1
    assert "[System]\n你是朱雀院椿" in driver.calls[-1]["prompt"]
    tsubaki_url_1 = driver.calls[-1]["url"]

    # Switch to 夜乃桜 -> creates separate 夜乃桜1 session.
    res2 = execute_transport(
        driver,
        {
            "model": MODEL_REUSE_TAB,
            "characterId": "c_sakura",
            "characterName": "夜乃桜",
            "maxTurnsPerSession": 2,
            "sessionStore": store,
        },
        {"messages": sakura_msgs},
        cancel_checker=lambda: None,
        progress=None,
    )
    assert res2["diagnostics"]["sessionTitle"] == "夜乃桜1"
    assert driver.calls[-1]["url"] != tsubaki_url_1

    # Switch back to 朱雀院椿 -> resumes 朱雀院椿1 (turn 2/2) without creating a new chat!
    res3 = execute_transport(
        driver,
        {
            "model": MODEL_REUSE_TAB,
            "characterId": "c_tsubaki",
            "characterName": "朱雀院椿",
            "maxTurnsPerSession": 2,
            "sessionStore": store,
        },
        {"messages": [*tsubaki_msgs, {"role": "assistant", "content": "早安"}, {"role": "user", "content": "第二轮"}]},
        cancel_checker=lambda: None,
        progress=None,
    )
    assert driver.calls[-1]["url"] == tsubaki_url_1
    assert driver.calls[-1]["new_chat"] is False
    assert res3["diagnostics"]["sessionTurnCount"] == 2

    # Simulate Sakura restart (reload store from disk!) -> Turn 3 hits maxTurns=2,
    # automatically opens 朱雀院椿2 and RE-INJECTS character card!
    reloaded_store = CharacterSessionStore(store_path)
    res4 = execute_transport(
        driver,
        {
            "model": MODEL_REUSE_TAB,
            "characterId": "c_tsubaki",
            "characterName": "朱雀院椿",
            "maxTurnsPerSession": 2,
            "sessionStore": reloaded_store,
        },
        {"messages": [*tsubaki_msgs, {"role": "assistant", "content": "早安"}, {"role": "user", "content": "第101轮"}]},
        cancel_checker=lambda: None,
        progress=None,
    )
    assert res4["diagnostics"]["sessionTitle"] == "朱雀院椿2"
    assert res4["diagnostics"]["sessionTurnCount"] == 1
    assert driver.calls[-1]["new_chat"] is True
    assert driver.calls[-1]["url"] != tsubaki_url_1
    assert "[System]\n你是朱雀院椿" in driver.calls[-1]["prompt"]
    assert [title for _url, title in driver.renames] == ["朱雀院椿1", "夜乃桜1", "朱雀院椿2"]


def test_multimodal_screen_awareness_payload_and_legacy_model_upgrade(tmp_path: Path) -> None:
    # Existing v0.1.0 profiles saved with ["text"] must auto-upgrade to ["text", "image"].
    upgraded = _normalize_models(
        [{"modelId": MODEL_NEW_CHAT, "label": "old", "inputModalities": ["text"], "supportsTools": False}]
    )
    assert upgraded[0]["inputModalities"] == ["text", "image"]

    sample_jpg = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgc="
    sample_png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1kAAAAASUVORK5CYII="
    schema = {
        "type": "object",
        "required": ["segments", "visual_observation"],
        "properties": {
            "segments": {"type": "array"},
            "visual_observation": {"type": "object", "properties": {"summary": {"type": "string"}}},
        },
    }
    prompt, images = build_request_payload(
        [
            {"role": "system", "content": "你是桌面宠物"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看看我屏幕上的内容"},
                    {"type": "image", "dataUrl": sample_jpg, "detail": "high"},
                    {"type": "image_url", "image_url": {"url": sample_png, "detail": "high"}},
                ],
            },
        ],
        include_history=True,
        response_format={"type": "json_schema", "json_schema": {"name": "sakura_reply", "schema": schema}},
    )
    assert len(images) == 2
    assert images[0]["name"] == "screen_1.jpg" and images[0]["mime"] == "image/jpeg"
    assert images[1]["name"] == "screen_2.png" and images[1]["mime"] == "image/png"
    assert "[附带图片 #1]" in prompt and "[附带图片 #2]" in prompt
    assert "visual_observation" in prompt

    # Cap at MAX_IMAGES_PER_REQUEST (10) keeping the most recent screenshots.
    many_parts = [{"type": "image", "dataUrl": sample_jpg} for _ in range(14)]
    _prompt_many, capped_images = build_request_payload(
        [{"role": "user", "content": many_parts}],
        include_history=True,
    )
    assert len(capped_images) == MAX_IMAGES_PER_REQUEST
    assert capped_images[0]["name"] == "screen_1.jpg"
    assert capped_images[-1]["name"] == f"screen_{MAX_IMAGES_PER_REQUEST}.jpg"

    # End-to-end ModelProvider path forwards extracted images and returns visual_observation JSON.
    ctx = _MockContext(tmp_path)
    plugin = GeminiWebModelPlugin()
    plugin.setup(ctx)
    try:
        reg = ctx.settings_registrations[0]
        pid = reg["actions"]["add"]({"operationRequest": {"createdAt": 1}})["values"]["profiles"][0]["profileId"]
        fake_driver = _FakeDriver(
            '{"segments":[{"ja":"コード書いてるね！","zh":"你在写代码呢！","tone":"开心"}],"visual_observation":{"summary":"VS Code editor","visible_texts":["main.py"],"uncertain_texts":[],"notable_elements":["code"],"confidence":0.9,"sensitive_redacted":false}}'
        )
        plugin.profiles.drivers[pid] = ("http://127.0.0.1:9333", fake_driver)  # type: ignore[assignment]
        op_id = "op-vision-1"
        plugin.begin(
            {
                "operationId": op_id,
                "profileId": pid,
                "modelId": MODEL_NEW_CHAT,
                "request": {
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "主动观察屏幕"},
                                {"type": "image", "dataUrl": sample_png, "detail": "high"},
                            ],
                        }
                    ],
                    "responseFormat": {"type": "json_schema", "json_schema": {"name": "sakura_reply", "schema": schema}},
                },
            }
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            polled = plugin.poll(op_id, 0, 250)
            if polled["state"] != "running":
                assert polled["state"] == "completed"
                break
        res = plugin.result(op_id)
        plugin.release(op_id)
        assert len(fake_driver.calls[-1]["images"]) == 1
        assert res["response"]["diagnostics"]["imageCount"] == 1
        assert "visual_observation" in res["response"]["message"]["content"]
    finally:
        for cleanup in reversed(ctx.effects):
            cleanup()


def test_persona_key_ignores_dynamic_sakura_suffixes_and_prevents_image_reinjection(tmp_path: Path) -> None:
    base_persona = "【人格设定】\n你正在扮演「朱雀院椿」，一个常驻桌面的桌宠陪伴人格。\n\n【桌宠运行规则】\n- 温柔陪伴。"
    segmented_suffix = (
        "\n\n你必须只返回 JSON，不要使用 Markdown 代码块，不要输出额外解释。\n"
        '回复 JSON 必须符合以下结构；{"type":"object"}'
    )
    visual_suffix = (
        "\n\n本轮消息包含图片时，最终 JSON 除 segments 外，必须额外包含顶层 visual_observation。\n"
        "visual_observation 只给系统保存短期视觉记忆。"
    )
    event_suffix = "\n\n你正在处理 Sakura 桌宠的主动事件。请用角色语气自然通知用户。"
    tool_suffix = "\n\n你现在是 Sakura 的桌面陪伴型 Agent。上下文不足时可以调用工具。"

    key_text = compute_persona_key([{"role": "system", "content": base_persona + segmented_suffix}])
    key_image = compute_persona_key(
        [{"role": "system", "content": base_persona + segmented_suffix + visual_suffix}]
    )
    key_event = compute_persona_key(
        [{"role": "system", "content": base_persona + event_suffix + segmented_suffix}]
    )
    key_tool = compute_persona_key([{"role": "system", "content": base_persona + tool_suffix}])
    key_edited = compute_persona_key(
        [{"role": "system", "content": base_persona + "\n新增加一条性格设定。" + segmented_suffix}]
    )

    assert key_text == key_image
    assert key_text == key_event
    assert key_text == key_tool
    assert key_edited != key_text

    # Regression: incremental mode (include_history=False) must NOT re-inject [System]
    # even when there is no assistant turn in the snippet, and must include a concise
    # visual_observation hint when schema requires it.
    schema = {
        "type": "object",
        "required": ["segments", "visual_observation"],
        "properties": {
            "segments": {"type": "array"},
            "visual_observation": {"type": "object"},
        },
    }
    prompt_img, images = build_request_payload(
        [
            {"role": "system", "content": base_persona + segmented_suffix + visual_suffix},
            {"role": "user", "content": "第一句"},
            {"role": "assistant", "content": '{"segments":[{"ja":"はい","zh":"好"}]}'},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "帮我看下这张图"},
                    {
                        "type": "image",
                        "dataUrl": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1kAAAAASUVORK5CYII=",
                    },
                ],
            },
        ],
        include_history=False,
        response_format={"type": "json_schema", "json_schema": {"name": "reply", "schema": schema}},
    )
    assert len(images) == 1
    assert "[System]" not in prompt_img
    assert "朱雀院椿" not in prompt_img
    assert "帮我看下这张图" in prompt_img
    assert "visual_observation" in prompt_img

    # Proactive event without assistant messages in the payload must also skip [System]
    # when reusing an existing session (include_history=False).
    prompt_evt, _ = build_request_payload(
        [
            {"role": "system", "content": base_persona + event_suffix + segmented_suffix},
            {"role": "user", "content": "提醒用户该休息了"},
        ],
        include_history=False,
    )
    assert "[System]" not in prompt_evt
    assert "朱雀院椿" not in prompt_evt
    assert "提醒用户该休息了" in prompt_evt

    # Legacy v0.5.1 store record (personaKeyVersion=1, old full-system hash) migrates cleanly
    # to personaKeyVersion=2 without falsely triggering persona_edited.
    import json

    store_path = tmp_path / "legacy_sessions.json"
    store_path.write_text(
        json.dumps(
            {
                "version": 1,
                "characters": {
                    "char-tsubaki": {
                        "characterKey": "char-tsubaki",
                        "characterId": "char-tsubaki",
                        "characterName": "朱雀院椿",
                        "personaKey": "legacy_v1_hash00",
                        "sessionIndex": 1,
                        "sessionUrl": "https://gemini.google.com/app/conv_tsubaki_1",
                        "title": "朱雀院椿1",
                        "turnCount": 5,
                        "renamed": True,
                        "updatedAt": 1700000000,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = CharacterSessionStore(store_path)
    loaded = store.get("char-tsubaki")
    assert loaded is not None
    assert loaded["personaKeyVersion"] == 1
    migrated = store.upsert(
        "char-tsubaki",
        character_id="char-tsubaki",
        character_name="朱雀院椿",
        persona_key=key_text,
        session_index=1,
        session_url="https://gemini.google.com/app/conv_tsubaki_1",
        turn_count=6,
        renamed=True,
    )
    assert migrated["personaKeyVersion"] == 2
    assert migrated["personaKey"] == key_text
