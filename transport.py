"""Protocol adapter translating Sakura ModelProvider requests to Gemini Web CDP."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from sakura_cancellation import OperationCancelled, check_cancelled
from sakura_model import ModelError

try:
    from .cdp_driver import GeminiDriverError
except ImportError:
    from cdp_driver import GeminiDriverError  # type: ignore[no-redef]

MODEL_NEW_CHAT = "gemini-web-newchat"
MODEL_REUSE_TAB = "gemini-web"
MAX_IMAGES_PER_REQUEST = 10
MAX_EMBEDDED_SCHEMA_CHARS = 12000

DEFAULT_MODELS: tuple[dict[str, Any], ...] = (
    {
        "modelId": MODEL_NEW_CHAT,
        "label": "Gemini Web（每次新对话）",
        "contextWindowTokens": 128000,
        "inputModalities": ["text", "image"],
        "supportsTools": False,
    },
    {
        "modelId": MODEL_REUSE_TAB,
        "label": "Gemini Web（推荐 · 角色独立会话 / 自动命名）",
        "contextWindowTokens": 128000,
        "inputModalities": ["text", "image"],
        "supportsTools": False,
    },
)

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)
_EMBEDDED_FENCE_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?\s*```", re.DOTALL | re.IGNORECASE)
_IMAGE_DATA_URL_RE = re.compile(
    r"^data:(image/[a-zA-Z0-9.+-]+)(?:;[a-zA-Z0-9.=+-]+)*;base64,(.+)$",
    re.DOTALL | re.IGNORECASE,
)
_ISO_TIMESTAMP_RE = re.compile(
    r"20\d{2}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
)

PERSONA_KEY_VERSION = 2

# Dynamic Sakura host suffixes appended after the character card in messages[0]
# (vary per turn depending on whether images, tools, or proactive events are active).
_DYNAMIC_SYSTEM_SUFFIX_MARKERS: tuple[str, ...] = (
    "你必须只返回 JSON，不要使用 Markdown 代码块，不要输出额外解释。",
    "本轮消息包含图片时，最终 JSON 除 segments 外，必须额外包含顶层 visual_observation。",
    "你现在是 Sakura 的桌面陪伴型 Agent。",
    "你会收到上一轮工具调用结果。",
    "你正在处理 Sakura 桌宠的主动事件。",
    "主动获取上下文策略：",
    "[Sakura runtime context supplied by the host;",
)


def extract_persona_core(system_text: str) -> str:
    """Strip Sakura's per-turn dynamic protocol/visual/tool/event suffixes from system prompt."""
    text = str(system_text or "").strip()
    if not text:
        return ""
    cutoff = len(text)
    for marker in _DYNAMIC_SYSTEM_SUFFIX_MARKERS:
        idx = text.find(marker)
        if idx > 0 and idx < cutoff:
            cutoff = idx
    return text[:cutoff].strip()


def compute_persona_key(messages: list[Mapping[str, Any]]) -> str:
    """Compute a stable hash of the character card core (ignoring dynamic suffixes & timestamps)."""
    for item in messages:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role in {"system", "developer"}:
            body = extract_persona_core(_flatten_content(item.get("content")))
            if body:
                normalized = _ISO_TIMESTAMP_RE.sub("<TS>", body)
                normalized = re.sub(r"\s+", " ", normalized).strip()
                return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return ""
_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def parse_image_data_url(url: str, index: int) -> dict[str, str] | None:
    """Decode a data:image/...;base64,... URL into an attachment descriptor for CDP paste."""
    raw = str(url or "").strip()
    match = _IMAGE_DATA_URL_RE.match(raw)
    if not match:
        return None
    mime = match.group(1).lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    b64 = re.sub(r"\s+", "", match.group(2))
    if not b64:
        return None
    ext = _MIME_EXTENSIONS.get(mime, ".png")
    return {
        "name": f"screen_{index}{ext}",
        "mime": mime,
        "b64": b64,
    }


def strip_code_fences(text: str) -> str:
    stripped = (text or "").strip()
    match = _CODE_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    embedded = _EMBEDDED_FENCE_RE.search(stripped)
    if embedded:
        candidate = embedded.group(1).strip()
        if candidate.startswith("{") or candidate.startswith("["):
            return candidate
    return stripped


def _looks_like_json_object_start(text: str, brace_index: int) -> bool:
    tail = text[brace_index + 1 :].lstrip()
    return tail.startswith('"') or tail.startswith("}")


def extract_json_payload(text: str) -> str:
    """Clean markdown fences and extract the outermost JSON object without truncating into nested dicts."""
    cleaned = strip_code_fences(text)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, (dict, list)):
            return cleaned
    except (TypeError, ValueError):
        pass

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace < 0 or last_brace <= first_brace:
        return cleaned

    decoder = json.JSONDecoder()
    try:
        obj, end = decoder.raw_decode(cleaned[first_brace:])
        if isinstance(obj, dict):
            return cleaned[first_brace : first_brace + end]
    except ValueError:
        pass

    # If the outermost slice clearly starts a JSON object (e.g. `{"segments": ...}`)
    # but has a minor escaping typo (such as unescaped quotes copied from screen code),
    # return the FULL outermost object intact so Sakura's json_repair can fix it
    # instead of slicing out a nested `{...}` child object.
    if _looks_like_json_object_start(cleaned, first_brace):
        return cleaned[first_brace : last_brace + 1]

    for index in range(first_brace + 1, last_brace):
        if cleaned[index] != "{":
            continue
        try:
            obj, end = decoder.raw_decode(cleaned[index:])
            if isinstance(obj, dict):
                return cleaned[index : index + end]
        except ValueError:
            continue
    return cleaned[first_brace : last_brace + 1]


def _extract_image_url(item: Mapping[str, Any]) -> str:
    item_type = item.get("type")
    if item_type == "image":
        if isinstance(item.get("dataUrl"), str):
            return item["dataUrl"]
        if isinstance(item.get("url"), str):
            return item["url"]
    elif item_type == "image_url":
        raw = item.get("image_url")
        if isinstance(raw, Mapping) and isinstance(raw.get("url"), str):
            return raw["url"]
        if isinstance(raw, str):
            return raw
    return ""


def _flatten_content(content: Any, collected_images: list[dict[str, str]] | None = None) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "text" and isinstance(item.get("text"), str):
                text = item["text"].strip()
                if text:
                    parts.append(text)
            elif item_type in {"image_url", "image"}:
                url = _extract_image_url(item)
                if collected_images is not None:
                    parsed = parse_image_data_url(url, len(collected_images) + 1)
                    if parsed is not None:
                        collected_images.append(parsed)
                        parts.append(f"[附带图片 #{len(collected_images)}]")
                        continue
                parts.append("[附带了无法解析的图片输入]")
        return "\n".join(parts).strip()
    return ""


def _extract_json_schema(response_format: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if not isinstance(response_format, Mapping):
        return None
    if response_format.get("type") != "json_schema":
        return None
    nested = response_format.get("json_schema")
    if isinstance(nested, Mapping) and isinstance(nested.get("schema"), Mapping):
        return nested["schema"]
    if isinstance(response_format.get("schema"), Mapping):
        return response_format["schema"]
    return None


def build_request_payload(
    messages: list[Mapping[str, Any]],
    *,
    include_history: bool,
    response_format: Mapping[str, Any] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    valid_messages = [item for item in messages if isinstance(item, Mapping)]
    if not valid_messages:
        return "", []

    if include_history:
        selected = valid_messages
        use_role_tags = True
    else:
        last_assistant = -1
        for idx, item in enumerate(valid_messages):
            if str(item.get("role") or "user").strip().lower() == "assistant":
                last_assistant = idx
        if last_assistant >= 0:
            selected = valid_messages[last_assistant + 1 :]
        elif (
            len(valid_messages) > 1
            and str(valid_messages[0].get("role") or "").strip().lower() in {"system", "developer"}
        ):
            selected = valid_messages[1:]
        else:
            selected = valid_messages
        use_role_tags = False

    images: list[dict[str, str]] = []
    normalized: list[tuple[str, str]] = []
    for item in selected:
        role = str(item.get("role") or "user").strip().lower()
        body = _flatten_content(item.get("content"), images)
        if body:
            normalized.append((role, body))

    if len(images) > MAX_IMAGES_PER_REQUEST:
        images = images[-MAX_IMAGES_PER_REQUEST:]
        for idx, img in enumerate(images, start=1):
            ext = _MIME_EXTENSIONS.get(img["mime"], ".png")
            img["name"] = f"screen_{idx}{ext}"

    if not normalized and not images:
        return "", []

    if not normalized and images:
        prompt = "请查看附带的图片并回复。"
    elif use_role_tags:
        blocks = []
        for role, body in normalized:
            tag = {
                "system": "[System]",
                "developer": "[System]",
                "user": "[User]",
                "assistant": "[Assistant]",
                "tool": "[Tool]",
            }.get(role, f"[{role}]")
            blocks.append(f"{tag}\n{body}")
        prompt = "\n\n".join(blocks)
    else:
        prompt = "\n\n".join(body for _role, body in normalized)

    json_mode = isinstance(response_format, Mapping) and response_format.get("type") in {
        "json_object",
        "json_schema",
    }
    if json_mode:
        requirement = (
            "\n\n[Output Requirement]\n"
            "Reply with ONLY a valid JSON object matching the requested schema. "
            "Properly escape any double quotes inside JSON string values (use \\\"). "
            "Do not wrap it in markdown code fences and do not add extra commentary."
        )
        schema = _extract_json_schema(response_format)
        if schema is not None:
            props = schema.get("properties")
            if not include_history and isinstance(props, Mapping) and "visual_observation" in props:
                requirement += (
                    "\nInclude top-level visual_observation with an objective factual summary of "
                    "the attached image(s) (not in-character; redact secrets/tokens as [REDACTED])."
                )
            compact_schema = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
            if len(compact_schema) <= MAX_EMBEDDED_SCHEMA_CHARS:
                requirement += f"\nJSON Schema:\n{compact_schema}"
        prompt += requirement
    return prompt.strip(), images


def build_prompt_from_messages(
    messages: list[Mapping[str, Any]],
    *,
    include_history: bool,
    json_mode: bool = False,
) -> str:
    fmt = {"type": "json_object"} if json_mode else None
    prompt, _images = build_request_payload(messages, include_history=include_history, response_format=fmt)
    return prompt


def execute(
    driver: Any,
    settings: Mapping[str, Any],
    request: Mapping[str, Any],
    *,
    cancel_checker: Any,
    progress: Any,
    operation: str = "generate",
) -> dict[str, Any]:
    check_cancelled(cancel_checker)

    if operation == "list_models":
        return {"models": deepcopy(list(DEFAULT_MODELS))}

    if operation == "check_status":
        return {"status": driver.status()}

    if operation == "usage":
        timeout_seconds = float(settings.get("timeout_seconds", 30) or 30)
        try:
            usage = driver.fetch_usage(
                timeout_seconds=min(30.0, max(10.0, timeout_seconds)),
                cancel_checker=cancel_checker,
            )
        except OperationCancelled:
            raise
        except GeminiDriverError as error:
            raise ModelError(error.code, error.message) from error
        except Exception as error:
            raise ModelError("GEMINI_USAGE_FAILED", str(error)) from error
        return {"usage": usage}

    if operation == "list_web_models":
        try:
            web_models = driver.list_web_models(cancel_checker=cancel_checker)
        except OperationCancelled:
            raise
        except GeminiDriverError as error:
            raise ModelError(error.code, error.message) from error
        except Exception as error:
            raise ModelError("GEMINI_WEB_MODELS_FAILED", str(error)) from error
        return {"webModels": web_models}

    if operation == "switch_web_model":
        target = str(settings.get("webModel") or "").strip()
        thinking_level = str(settings.get("thinkingLevel") or "").strip()
        try:
            switched = driver.select_web_model(
                target,
                thinking_level=thinking_level,
                cancel_checker=cancel_checker,
            )
        except OperationCancelled:
            raise
        except GeminiDriverError as error:
            raise ModelError(error.code, error.message) from error
        except Exception as error:
            raise ModelError("GEMINI_WEB_MODEL_SWITCH_FAILED", str(error)) from error
        return {"webModelSwitch": switched}

    timeout_seconds = float(settings.get("timeout_seconds", 120) or 120)
    model = str(settings.get("model") or MODEL_NEW_CHAT)
    stream_enabled = bool(request.get("stream"))
    response_format = request.get("responseFormat")
    json_mode = isinstance(response_format, Mapping) and response_format.get("type") in {
        "json_object",
        "json_schema",
    }
    images: list[dict[str, str]] = []

    persona_key = ""
    session_plan: dict[str, Any] | None = None
    session_store = settings.get("sessionStore")
    if operation == "test_connection":
        prompt = "只回复 OK 两个字母，不要附加其他内容。"
        test_fn = getattr(driver, "run_connection_test", None)
        if callable(test_fn):
            try:
                test_res = test_fn(
                    prompt,
                    web_model=str(settings.get("webModel") or "").strip(),
                    thinking_level=str(settings.get("thinkingLevel") or "").strip(),
                    timeout_seconds=min(60.0, timeout_seconds),
                    cancel_checker=cancel_checker,
                )
            except OperationCancelled:
                raise
            except GeminiDriverError as error:
                raise ModelError(error.code, error.message) from error
            except Exception as error:
                raise ModelError("MODEL_REQUEST_FAILED", str(error)) from error
            return {
                "message": {
                    "role": "assistant",
                    "content": str(test_res.get("reply") or ""),
                    "toolCalls": [],
                    "providerData": {},
                },
                "usage": {},
                "finishReason": "stop",
                "diagnostics": {
                    "transport": "cdp",
                    "model": MODEL_NEW_CHAT,
                    "sessionMode": "temporary_test",
                    "deleted": bool(test_res.get("deleted")),
                },
            }
        new_chat = True
        json_mode = False
    else:
        messages = list(request.get("messages") or [])
        persona_key = compute_persona_key(messages)
        if model != MODEL_REUSE_TAB:
            new_chat = True
            include_history = True
        else:
            prepare_fn = getattr(driver, "prepare_character_session", None)
            character_id = str(settings.get("characterId") or "").strip()
            character_name = str(settings.get("characterName") or "").strip()
            character_key = character_id or persona_key or "default"
            max_turns = int(settings.get("maxTurnsPerSession", 100) or 0)
            if callable(prepare_fn) and (session_store is not None or character_id or character_name):
                try:
                    session_plan = prepare_fn(
                        character_key=character_key,
                        character_id=character_id,
                        character_name=character_name,
                        persona_key=persona_key,
                        max_turns=max_turns,
                        store=session_store,
                        cancel_checker=cancel_checker,
                    )
                except OperationCancelled:
                    raise
                except GeminiDriverError as error:
                    raise ModelError(error.code, error.message) from error
                except Exception as error:
                    raise ModelError("MODEL_REQUEST_FAILED", str(error)) from error
                new_chat = bool(session_plan.get("openNewChat"))
                include_history = bool(session_plan.get("includeHistory"))
            else:
                inspect_fn = getattr(driver, "inspect_reuse_session", None)
                if callable(inspect_fn):
                    try:
                        new_chat, include_history = inspect_fn(persona_key, cancel_checker=cancel_checker)
                    except OperationCancelled:
                        raise
                    except GeminiDriverError as error:
                        raise ModelError(error.code, error.message) from error
                    except Exception as error:
                        raise ModelError("MODEL_REQUEST_FAILED", str(error)) from error
                else:
                    new_chat = False
                    include_history = getattr(driver, "turn_count", 0) == 0
        prompt, images = build_request_payload(
            messages,
            include_history=include_history,
            response_format=response_format if isinstance(response_format, Mapping) else None,
        )
        if not prompt and not images:
            raise ModelError("MODEL_REQUEST_INVALID", "请求消息为空，无法发送到 Gemini Web。")

    def on_delta(delta: str) -> None:
        if stream_enabled and progress is not None and delta:
            progress({"type": "text_delta", "text": delta})

    try:
        send_kwargs: dict[str, Any] = {
            "new_chat": new_chat,
            "timeout_seconds": timeout_seconds,
            "cancel_checker": cancel_checker,
            "progress_callback": on_delta if stream_enabled else None,
        }
        if images:
            send_kwargs["images"] = images
        web_model = str(settings.get("webModel") or "").strip()
        if web_model:
            send_kwargs["web_model"] = web_model
        thinking_level = str(settings.get("thinkingLevel") or "").strip()
        if thinking_level:
            send_kwargs["thinking_level"] = thinking_level
        if persona_key and callable(getattr(driver, "inspect_reuse_session", None)):
            send_kwargs["persona_key"] = persona_key
        reply_text = driver.send_message(prompt, **send_kwargs)
    except OperationCancelled:
        raise
    except GeminiDriverError as error:
        raise ModelError(error.code, error.message) from error
    except Exception as error:
        raise ModelError("MODEL_REQUEST_FAILED", str(error)) from error

    session_record: dict[str, Any] | None = None
    if session_plan is not None:
        finalize_fn = getattr(driver, "finalize_character_session", None)
        if callable(finalize_fn):
            try:
                session_record = finalize_fn(
                    session_plan,
                    store=session_store,
                    cancel_checker=cancel_checker,
                )
            except OperationCancelled:
                raise
            except Exception:
                session_record = None

    if json_mode:
        reply_text = extract_json_payload(reply_text)

    return {
        "message": {
            "role": "assistant",
            "content": reply_text,
            "toolCalls": [],
            "providerData": {},
        },
        "usage": {},
        "finishReason": "stop",
        "diagnostics": {
            "transport": "cdp",
            "model": model,
            "sessionMode": "new_chat" if new_chat else "reuse_tab",
            "imageCount": len(images),
            **(
                {
                    "sessionTitle": session_record["title"],
                    "sessionTurnCount": session_record["turnCount"],
                }
                if isinstance(session_record, Mapping)
                else {}
            ),
        },
    }
