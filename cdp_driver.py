"""Self-contained Playwright CDP driver for Sakura's native Gemini Web ModelProvider."""

from __future__ import annotations

import ipaddress
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

try:
    from .sessions import (
        CharacterSessionStore,
        DEFAULT_MAX_TURNS_PER_SESSION,
        PERSONA_KEY_VERSION,
        canonical_session_url,
        extract_conversation_id,
        format_session_title,
        parse_sidebar_character_sessions,
    )
except ImportError:
    from sessions import (  # type: ignore[no-redef]
        CharacterSessionStore,
        DEFAULT_MAX_TURNS_PER_SESSION,
        PERSONA_KEY_VERSION,
        canonical_session_url,
        extract_conversation_id,
        format_session_title,
        parse_sidebar_character_sessions,
    )

T = TypeVar("T")

GEMINI_APP_URL = "https://gemini.google.com/app"
GEMINI_USAGE_URL = "https://gemini.google.com/usage"
DEFAULT_CDP_URL = "http://127.0.0.1:9333"
MAX_IMAGES_PER_PROMPT = 10

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PLAN_BADGE_RE = re.compile(r"^(?:AI\s+)?(ULTRA|PRO|PLUS|ADVANCED|FREE)$", re.IGNORECASE)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_REMAINING_HINT_RE = re.compile(r"(?:剩余|剩餘|remaining|left|残り)", re.IGNORECASE)
_RESET_LINE_RE = re.compile(
    r"^(?:重置时间|重設時間|reset\s*time|resets(?:\s+at|\s+in)?|リセット)\s*[:：]?\s*(.+)$",
    re.IGNORECASE,
)
_WINDOW_LABEL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:当前用量|目前用量|current\s+usage|session\s+usage|現在の使用量)$", re.IGNORECASE), "当前用量"),
    (re.compile(r"^(?:每周限额|每週限額|weekly\s+(?:limit|usage)|週間上限|週ごとの上限)$", re.IGNORECASE), "每周限额"),
    (re.compile(r"^(?:每日限额|每日限額|daily\s+(?:limit|usage)|1日の上限)$", re.IGNORECASE), "每日限额"),
)
_USAGE_STOP_LINE_RE = re.compile(
    r"^(?:用量设置|用量設定|usage\s+settings|使用\s*AI\s*Ultra|get\s+ai\s+ultra|升级|升級|upgrade|额外用量|額外用量|extra\s+usage)",
    re.IGNORECASE,
)
_EXTRA_USAGE_HEADER_RE = re.compile(r"^(?:额外用量|額外用量|extra\s+usage)$", re.IGNORECASE)


def parse_usage_page_text(
    body_text: str,
    *,
    account_label: str = "",
    updated_at: int | None = None,
) -> dict[str, Any]:
    """Parse Gemini Web's /usage page text into Sakura quota window format."""
    lines = [line.strip() for line in (body_text or "").splitlines() if line.strip()]
    email_match = _EMAIL_RE.search(account_label or "") or _EMAIL_RE.search(body_text or "")
    email = email_match.group(0) if email_match else ""

    plan = ""
    first_window_index = len(lines)
    for idx, line in enumerate(lines):
        if any(pattern.match(line) for pattern, _label in _WINDOW_LABEL_PATTERNS):
            first_window_index = idx
            break
    for line in lines[: min(first_window_index, 8)]:
        badge = _PLAN_BADGE_RE.match(line)
        if badge:
            plan = badge.group(1).upper()
            break
    if not plan and account_label:
        if "Google One" in account_label:
            plan = "Google One"

    windows: list[dict[str, Any]] = []
    current_window: dict[str, Any] | None = None
    in_usage_section = True
    extra_usage = ""

    for idx, line in enumerate(lines):
        if _EXTRA_USAGE_HEADER_RE.match(line):
            if current_window is not None:
                windows.append(current_window)
                current_window = None
            in_usage_section = False
            if idx + 1 < len(lines):
                candidate = lines[idx + 1]
                if candidate.lower() in {"on", "off", "开启", "关闭", "開啟", "關閉", "已开启", "已关闭"}:
                    extra_usage = candidate
            continue

        matched_label = None
        for pattern, canonical in _WINDOW_LABEL_PATTERNS:
            if pattern.match(line):
                matched_label = canonical
                break
        if matched_label is not None:
            if current_window is not None:
                windows.append(current_window)
            current_window = {"label": matched_label, "usedPercent": None, "resetText": ""}
            in_usage_section = True
            continue

        if current_window is None or not in_usage_section:
            continue

        if _USAGE_STOP_LINE_RE.match(line):
            windows.append(current_window)
            current_window = None
            in_usage_section = False
            continue

        reset_match = _RESET_LINE_RE.match(line)
        if reset_match and not current_window["resetText"]:
            current_window["resetText"] = reset_match.group(1).strip()
            continue

        pct_match = _PERCENT_RE.search(line)
        if pct_match and current_window["usedPercent"] is None:
            value = float(pct_match.group(1))
            if _REMAINING_HINT_RE.search(line):
                value = 100.0 - value
            current_window["usedPercent"] = round(max(0.0, min(100.0, value)), 1)

    if current_window is not None:
        windows.append(current_window)

    return {
        "email": email,
        "plan": plan,
        "windows": windows,
        "extraUsage": extra_usage,
        "updatedAt": int(updated_at if updated_at is not None else time.time()),
    }

_PASTE_IMAGE_JS = r"""(el, item) => {
    el.focus();
    const bin = atob(item.b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const file = new File([bytes], item.name || 'image.png', { type: item.mime || 'image/png' });
    const dt = new DataTransfer();
    dt.items.add(file);
    const ev = new ClipboardEvent('paste', {
        clipboardData: dt,
        bubbles: true,
        cancelable: true,
    });
    const notPrevented = el.dispatchEvent(ev);
    return !notPrevented;
}"""

_UPLOAD_STATUS_JS = r"""() => ({
    chips: document.querySelectorAll('uploader-file-preview').length,
    spinners: document.querySelectorAll(
        'uploader-file-preview mat-spinner, uploader-file-preview mat-progress-spinner, uploader-file-preview [role="progressbar"]'
    ).length,
    imgs: document.querySelectorAll('uploader-file-preview img').length,
})"""

_MODE_SWITCHER_SELECTORS = (
    '[data-test-id="bard-mode-menu-button"]',
    "bard-mode-switcher button",
    "button.input-area-switch",
)

_AUTO_MODEL_RE = re.compile(r"^(?:自动|自動|auto)(?:\b|\s|·|$)", re.IGNORECASE)
_THINKING_LEVEL_CANONICAL: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:低|low|fast|快速)(?:\b|\s|·|$)", re.IGNORECASE), "low"),
    (re.compile(r"^(?:中|medium|balanced|深度适中)(?:\b|\s|·|$)", re.IGNORECASE), "medium"),
    (re.compile(r"^(?:高|high|deep|超级详尽|超級詳盡)(?:\b|\s|·|$)", re.IGNORECASE), "high"),
)

_SIDEBAR_CONVERSATIONS_JS = r"""() => {
    const results = [];
    const seen = new Set();
    for (const link of document.querySelectorAll('a[href*="/app/"]')) {
        const href = (link.getAttribute('href') || '').trim();
        const title = (link.innerText || '').trim().split('\n')[0].trim();
        if (!href || !title || seen.has(href)) continue;
        seen.add(href);
        results.push({ href, title });
    }
    return results;
}"""

_LIST_WEB_MODELS_JS = r"""() => {
    const radios = [...document.querySelectorAll('[role="menuitemradio"], .bard-mode-list-button')];
    const models = [];
    const thinkingLevels = [];
    const seenModels = new Set();
    const seenThinking = new Set();
    for (const el of radios) {
        const testid = (el.getAttribute('data-test-id') || '').trim();
        const disabled = el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';
        if (disabled) continue;
        if (testid && /upsell/i.test(testid)) continue;
        const rawText = (el.innerText || '').trim();
        if (!rawText) continue;
        const selected = el.getAttribute('aria-checked') === 'true'
            || el.getAttribute('aria-selected') === 'true'
            || el.classList.contains('selected');
        const rect = el.getBoundingClientRect();
        const isModeOption = testid.startsWith('bard-mode-option-')
            || el.classList.contains('bard-mode-list-button');
        if (isModeOption) {
            const id = testid || rawText;
            if (seenModels.has(id)) continue;
            seenModels.add(id);
            models.push({ id, testid, rawText, selected });
        } else if (!testid && (rect.width === 0 || el.closest('[role="menu"]') !== null)) {
            const id = rawText;
            if (seenThinking.has(id)) continue;
            seenThinking.add(id);
            thinkingLevels.push({ id, testid, rawText, selected });
        }
    }
    const thinkingTrigger = document.querySelector('[role="menuitem"][aria-expanded]');
    return {
        models,
        thinkingLevels,
        hasThinkingMenu: Boolean(thinkingTrigger),
    };
}"""


def is_auto_web_model(label: str) -> bool:
    return bool(_AUTO_MODEL_RE.match((label or "").strip()))


def format_web_model_label(raw_text: str) -> str:
    """Turn multi-line Gemini mode option text into a compact single-line label."""
    parts = [line.strip() for line in (raw_text or "").splitlines() if line.strip()]
    filtered = [part for part in parts if not re.fullmatch(r"\d+", part)]
    if not filtered:
        filtered = parts
    deduped: list[str] = []
    for part in filtered:
        if part not in deduped:
            deduped.append(part)
    return " · ".join(deduped[:2]) if deduped else ""


def parse_web_model_items(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize raw DOM mode switcher options into clean selectable model entries."""
    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items or ():
        if not isinstance(item, dict):
            continue
        testid = str(item.get("testid") or "").strip()
        if testid and "upsell" in testid.lower():
            continue
        model_id = str(item.get("id") or testid or "").strip()
        label = format_web_model_label(str(item.get("rawText") or item.get("label") or ""))
        if not model_id or not label or model_id in seen:
            continue
        seen.add(model_id)
        models.append(
            {
                "id": model_id,
                "label": label,
                "selected": bool(item.get("selected")),
                "supportsThinking": not is_auto_web_model(label),
            }
        )
    return models


def _canonical_thinking_id(label: str) -> str:
    for pattern, canonical in _THINKING_LEVEL_CANONICAL:
        if pattern.match((label or "").strip()):
            return canonical
    return (label or "").strip().lower()


def parse_thinking_level_items(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize Gemini thinking-level submenu items (低/中/高, Low/Medium/High)."""
    levels: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items or ():
        if not isinstance(item, dict):
            continue
        label = format_web_model_label(str(item.get("rawText") or item.get("label") or ""))
        if not label:
            continue
        level_id = str(item.get("canonicalId") or _canonical_thinking_id(label)).strip()
        if not level_id or level_id in seen:
            continue
        seen.add(level_id)
        levels.append(
            {
                "id": level_id,
                "label": label,
                "selected": bool(item.get("selected")),
            }
        )
    return levels

INPUT_SELECTORS = (
    'rich-textarea .ql-editor[contenteditable="true"]',
    'div.ql-editor[contenteditable="true"]',
    'div[role="textbox"][contenteditable="true"]',
    "rich-textarea textarea",
    "textarea",
)

SEND_BUTTON_SELECTORS = (
    'button[aria-label*="Send" i]:not([disabled])',
    'button[aria-label*="发送"]:not([disabled])',
    'button[aria-label*="傳送"]:not([disabled])',
    'button[data-test-id="send-button"]:not([disabled])',
    "button.send-button:not([disabled])",
)

STOP_BUTTON_SELECTORS = (
    'button[aria-label*="Stop" i]',
    'button[aria-label*="停止"]',
    'button[data-test-id="stop-button"]',
    "mat-icon[fonticon='stop']",
)

RESPONSE_CONTAINER_SELECTORS = (
    "model-response",
    "message-content.model-response-text",
    ".model-response-text",
    "[data-message-author-role='model']",
)

_CLEAN_EXTRACT_JS = r"""(el) => {
    const target = el.querySelector('.markdown') || el.querySelector('message-content') || el;
    const SKIP = '.attachment-container, button, [role="button"], .code-block-decoration, mat-icon, style, script, noscript';
    const PARA = new Set(['P', 'BLOCKQUOTE', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6']);
    const LINE = new Set(['DIV', 'LI', 'TR', 'UL', 'OL', 'TABLE']);
    const out = [];
    function pushBreak(doubleBreak) {
        const joined = out.join('');
        if (!joined) return;
        if (doubleBreak) {
            if (!joined.endsWith('\n\n')) out.push(joined.endsWith('\n') ? '\n' : '\n\n');
        } else if (!joined.endsWith('\n')) {
            out.push('\n');
        }
    }
    function walk(node, isRoot) {
        if (node.nodeType === Node.TEXT_NODE) {
            const text = (node.nodeValue || '').replace(/\s+/g, ' ');
            if (!text.trim()) {
                const prev = out.length ? out[out.length - 1] : '';
                if (prev && !/[ \n]$/.test(prev)) out.push(' ');
                return;
            }
            const prev = out.length ? out[out.length - 1] : '';
            out.push(!prev || /[ \n]$/.test(prev) ? text.replace(/^ +/, '') : text);
            return;
        }
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        if (!isRoot && node.matches && node.matches(SKIP)) return;
        const tag = node.tagName;
        if (tag === 'BR') { out.push('\n'); return; }
        if (tag === 'PRE') {
            pushBreak(true);
            const codeText = (node.innerText || node.textContent || '').replace(/\r\n/g, '\n').trim();
            if (codeText) out.push(codeText);
            pushBreak(true);
            return;
        }
        const isPara = PARA.has(tag);
        const isLine = LINE.has(tag);
        if (isPara) pushBreak(true);
        else if (isLine) pushBreak(false);
        for (const child of node.childNodes) walk(child, false);
        if (isPara) pushBreak(true);
        else if (isLine) pushBreak(false);
    }
    walk(target, true);
    return out.join('').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}"""


class GeminiDriverError(RuntimeError):
    """Structured error raised by the Gemini Web CDP driver."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def validate_loopback_cdp_url(cdp_url: str) -> tuple[str, str, int]:
    """Validate and normalize a local loopback CDP HTTP URL."""
    raw = str(cdp_url or "").strip().rstrip("/")
    try:
        parsed = urlparse(raw)
        port = parsed.port or 9333
    except ValueError as error:
        raise GeminiDriverError("CDP_URL_INVALID", "CDP 地址格式无效。") from error
    host = (parsed.hostname or "").strip().lower()
    is_loopback = host == "localhost"
    if not is_loopback and host:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if parsed.scheme not in {"http", "https"} or not is_loopback or parsed.username or parsed.password:
        raise GeminiDriverError("CDP_URL_INVALID", "CDP 地址必须是本机回环地址（例如 http://127.0.0.1:9333）。")
    if not 1 <= port <= 65535:
        raise GeminiDriverError("CDP_URL_INVALID", "CDP 端口必须在 1–65535 之间。")
    normalized = f"{parsed.scheme}://{host}:{port}"
    return normalized, host, port


def find_browser_executable(choice: str = "auto") -> str | None:
    """Locate a standard desktop Edge or Chrome binary on the host machine."""
    normalized = (choice or "auto").strip().lower()
    pf86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
    pf = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
    local = os.environ.get("LOCALAPPDATA") or ""

    if sys.platform == "win32":
        edge = [
            str(Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        ]
        chrome = [
            str(Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            *(
                [str(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")]
                if local
                else []
            ),
        ]
    elif sys.platform == "darwin":
        edge = ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
        chrome = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
    else:
        edge = ["/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable"]
        chrome = ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]

    if normalized == "edge":
        candidates = edge
    elif normalized == "chrome":
        candidates = chrome
    else:
        candidates = edge + chrome

    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def _port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    connect_host = "127.0.0.1" if host == "localhost" else host
    try:
        with socket.create_connection((connect_host, port), timeout=timeout):
            return True
    except OSError:
        return False


def close_cdp_browser(cdp_url: str, *, wait_seconds: float = 5.0) -> bool:
    """Gracefully ask the local CDP browser to exit so its profile lock flushes cleanly."""
    normalized_url, host, port = validate_loopback_cdp_url(cdp_url)
    if not _port_open(host, port):
        return False
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(normalized_url, timeout=3000)
            try:
                session = browser.new_browser_cdp_session()
                session.send("Browser.close")
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception:
        return False

    deadline = time.monotonic() + max(0.5, float(wait_seconds))
    while time.monotonic() < deadline:
        if not _port_open(host, port, timeout=0.2):
            return True
        time.sleep(0.15)
    return not _port_open(host, port, timeout=0.2)


def launch_local_browser(
    cdp_url: str,
    profile_dir: Path,
    *,
    browser: str = "auto",
    headless: bool = False,
    restart_if_running: bool = False,
) -> dict[str, Any]:
    """Launch a desktop browser (visible or --headless=new) with local CDP enabled."""
    normalized_url, host, port = validate_loopback_cdp_url(cdp_url)
    if _port_open(host, port):
        if restart_if_running:
            closed = close_cdp_browser(normalized_url, wait_seconds=6.0)
            if not closed and _port_open(host, port):
                raise GeminiDriverError(
                    "CDP_RESTART_FAILED",
                    f"本机 {port} 端口已有浏览器运行且未能自动关闭，请先手动关闭该浏览器窗口后重试。",
                )
        else:
            return {
                "launched": False,
                "alreadyRunning": True,
                "headless": bool(headless),
                "cdpUrl": normalized_url,
                "message": f"检测到本机 {port} 端口已有浏览器在运行，可直接点击“检查连接”。",
            }

    executable = find_browser_executable(browser)
    if executable is None:
        raise GeminiDriverError(
            "BROWSER_NOT_FOUND",
            "未找到 Microsoft Edge 或 Google Chrome，请确认已安装浏览器。",
        )

    profile_path = Path(profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)
    bind_address = "127.0.0.1" if host in {"127.0.0.1", "localhost"} else host
    args = [
        executable,
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={bind_address}",
        f"--user-data-dir={profile_path}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]
    if headless:
        args.extend(["--headless=new", "--window-size=1280,900"])
    args.append(GEMINI_APP_URL)

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        if headless:
            flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kwargs["creationflags"] = flags
    subprocess.Popen(args, **popen_kwargs)

    if headless:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if _port_open(host, port, timeout=0.25):
                break
            time.sleep(0.2)
        message = "已在后台静默启动无头浏览器（无可见窗口），直接对话或刷新额度即可。"
    else:
        message = "已打开可见浏览器窗口，请在窗口中完成 Google 登录；登录完成后可切换为后台无头运行。"

    return {
        "launched": True,
        "alreadyRunning": False,
        "headless": bool(headless),
        "executable": executable,
        "cdpUrl": normalized_url,
        "message": message,
    }


class CompletionDetector:
    """Determines when Gemini Web streaming DOM output has stabilized."""

    def __init__(
        self,
        *,
        baseline_count: int,
        baseline_text: str,
        stable_seconds: float = 1.2,
        min_wait_seconds: float = 0.4,
    ) -> None:
        self.baseline_count = baseline_count
        self.baseline_text = baseline_text.strip()
        self.stable_seconds = max(0.2, float(stable_seconds))
        self.min_wait_seconds = max(0.0, float(min_wait_seconds))
        self._progressed = False
        self._first_progress_at: float | None = None
        self._last_text = ""
        self._last_change_at: float | None = None

    def observe(
        self,
        now: float,
        *,
        response_count: int,
        latest_text: str,
        is_generating: bool,
    ) -> str | None:
        text = (latest_text or "").strip()
        if not self._progressed:
            count_grew = response_count > self.baseline_count
            text_changed = bool(text) and text != self.baseline_text
            if not (count_grew or text_changed):
                return None
            self._progressed = True
            self._first_progress_at = now
            self._last_text = text
            self._last_change_at = now
            return None

        if is_generating:
            self._last_text = text
            self._last_change_at = now
            return None

        if text != self._last_text:
            self._last_text = text
            self._last_change_at = now
            return None

        if not text:
            return None

        assert self._last_change_at is not None
        assert self._first_progress_at is not None
        if (now - self._last_change_at) >= self.stable_seconds and (
            now - self._first_progress_at
        ) >= self.min_wait_seconds:
            return text
        return None


class _BrowserWorker:
    """Single-thread affinity executor required by Playwright sync API."""

    def __init__(self) -> None:
        self._tasks: queue.Queue[tuple[Future[Any], Callable[[], Any]] | None] = queue.Queue()
        self._closed = False
        self._lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run,
            name="sakura-gemini-cdp-worker",
            daemon=True,
        )
        self._thread_id: int | None = None
        self._thread.start()

    def submit(self, func: Callable[[], T]) -> T:
        if threading.get_ident() == self._thread_id:
            return func()
        future: Future[T] = Future()
        with self._lock:
            if self._closed:
                raise GeminiDriverError("DRIVER_CLOSED", "CDP 浏览器驱动已关闭。")
            self._tasks.put((future, func))
        return future.result()

    def shutdown(self, finalizer: Callable[[], None] | None = None) -> None:
        future: Future[None] = Future()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if finalizer is not None:
                self._tasks.put((future, finalizer))
            else:
                future.set_result(None)
            self._tasks.put(None)
        try:
            future.result(timeout=5.0)
        finally:
            if self._thread is not threading.current_thread():
                self._thread.join(timeout=2.0)

    def _run(self) -> None:
        self._thread_id = threading.get_ident()
        while True:
            item = self._tasks.get()
            if item is None:
                return
            future, func = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(func())
            except BaseException as error:  # noqa: BLE001
                future.set_exception(error)


def _is_gemini_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "gemini.google.com" or host.endswith(".gemini.google.com")


def _is_login_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "accounts.google.com" or host.endswith(".accounts.google.com")


class GeminiWebCDPDriver:
    """Drives a logged-in Gemini Web tab via CDP without spawning an HTTP proxy."""

    def __init__(
        self,
        cdp_url: str = DEFAULT_CDP_URL,
        *,
        stable_seconds: float = 1.2,
        profile_dir: Path | None = None,
        browser_choice: str = "auto",
        headless_auto_launch: bool = False,
    ) -> None:
        normalized_url, _host, _port = validate_loopback_cdp_url(cdp_url)
        self.cdp_url = normalized_url
        self.stable_seconds = stable_seconds
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        self._browser_choice = browser_choice or "auto"
        self._headless_auto_launch = bool(headless_auto_launch)
        self._launched_headless = False
        self._active_web_model_id = ""
        self._active_thinking_level = ""
        self._active_persona_key = ""
        self._worker = _BrowserWorker()
        self._busy_lock = threading.Lock()
        self._playwright: Any = None
        self._browser: Any = None
        self._page: Any = None
        self._turn_count = 0

    def configure_launch(
        self,
        *,
        profile_dir: Path | None = None,
        browser_choice: str | None = None,
        headless_auto_launch: bool | None = None,
        launched_headless: bool | None = None,
    ) -> None:
        if profile_dir is not None:
            self._profile_dir = Path(profile_dir)
        if browser_choice is not None:
            self._browser_choice = browser_choice or "auto"
        if headless_auto_launch is not None:
            self._headless_auto_launch = bool(headless_auto_launch)
        if launched_headless is not None:
            self._launched_headless = bool(launched_headless)

    @property
    def turn_count(self) -> int:
        return self._turn_count

    def disconnect(self) -> None:
        """Drop cached Playwright handles without stopping the worker thread."""
        def _drop() -> None:
            self._page = None
            self._active_web_model_id = ""
            self._active_thinking_level = ""
            self._active_persona_key = ""
            self._turn_count = 0
            if self._browser is not None:
                try:
                    self._browser.close()
                except Exception:
                    pass
                self._browser = None

        with self._busy_lock:
            self._worker.submit(_drop)

    def close(self) -> None:
        def cleanup() -> None:
            # Close the browser process ONLY if we spawned it in headless mode;
            # keep visible user browser windows open.
            self._page = None
            self._active_web_model_id = ""
            self._active_thinking_level = ""
            self._active_persona_key = ""
            self._turn_count = 0
            if self._browser is not None:
                if self._launched_headless:
                    try:
                        session = self._browser.new_browser_cdp_session()
                        session.send("Browser.close")
                    except Exception:
                        pass
                try:
                    self._browser.close()
                except Exception:
                    pass
                self._browser = None
            self._launched_headless = False
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None

        self._worker.shutdown(cleanup)

    def status(self) -> dict[str, Any]:
        return self._worker.submit(self._status_impl)

    def list_web_models(
        self,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._list_web_models_impl(cancel_checker=cancel_checker)
            )

    def select_web_model(
        self,
        mode_id: str,
        *,
        thinking_level: str = "",
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._select_web_model_impl(
                    mode_id,
                    thinking_level=str(thinking_level or "").strip(),
                    cancel_checker=cancel_checker,
                )
            )

    def fetch_usage(
        self,
        *,
        timeout_seconds: float = 25.0,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._fetch_usage_impl(
                    timeout_seconds=max(5.0, float(timeout_seconds)),
                    cancel_checker=cancel_checker,
                )
            )

    def run_connection_test(
        self,
        prompt: str = "只回复 OK 两个字母，不要附加其他内容。",
        *,
        web_model: str = "",
        thinking_level: str = "",
        timeout_seconds: float = 60.0,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Run a connection test in a temporary tab/chat and auto-delete it afterwards."""
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._run_connection_test_impl(
                    prompt,
                    web_model=str(web_model or "").strip(),
                    thinking_level=str(thinking_level or "").strip(),
                    timeout_seconds=max(5.0, float(timeout_seconds)),
                    cancel_checker=cancel_checker,
                )
            )

    @classmethod
    def _delete_conversation_on_page(
        cls,
        page: Any,
        conv_url: str,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> bool:
        conv_id = extract_conversation_id(conv_url)
        if not conv_id:
            return False
        cls._ensure_sidebar_open(page)
        link_sel = f'a[href*="/app/{conv_id}"]'
        link = page.locator(link_sel).first
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if cancel_checker is not None:
                cancel_checker()
            try:
                if link.count() > 0 and link.is_visible():
                    break
            except Exception:
                pass
            time.sleep(0.25)
        try:
            if link.count() == 0:
                return False
            item_container = link.locator(
                'xpath=ancestor::*[@data-test-id="conversation"][1]'
            ).first
            if item_container.count() == 0:
                item_container = link.locator("xpath=..").first
            item_container.hover(timeout=1500)
            time.sleep(0.15)
            actions_btn = item_container.locator(
                '[data-test-id="actions-menu-button"] button, button[aria-label*="更多"], button[aria-label*="More" i]'
            ).first
            if actions_btn.count() == 0:
                return False
            actions_btn.click(force=True, timeout=2000)

            delete_btn = page.locator('[data-test-id="delete-button"]').first
            btn_deadline = time.monotonic() + 2.0
            while time.monotonic() < btn_deadline:
                if delete_btn.count() > 0 and delete_btn.is_visible():
                    break
                time.sleep(0.1)
            if delete_btn.count() == 0:
                page.keyboard.press("Escape")
                return False
            delete_btn.click(timeout=2000)

            confirm_btn = page.locator(
                '[data-test-id="confirm-button"], '
                'mat-dialog-container button:has-text("删除"), '
                'mat-dialog-container button:has-text("刪除"), '
                'mat-dialog-container button:has-text("Delete"), '
                '[role="dialog"] button:has-text("删除"), '
                '[role="dialog"] button:has-text("Delete")'
            ).first
            dlg_deadline = time.monotonic() + 2.5
            while time.monotonic() < dlg_deadline:
                if confirm_btn.count() > 0 and confirm_btn.is_visible():
                    break
                time.sleep(0.1)
            if confirm_btn.count() == 0:
                page.keyboard.press("Escape")
                return False
            confirm_btn.click(timeout=2000)

            gone_deadline = time.monotonic() + 3.0
            while time.monotonic() < gone_deadline:
                try:
                    if page.locator(link_sel).count() == 0:
                        return True
                except Exception:
                    pass
                time.sleep(0.15)
            return True
        except Exception:
            try:
                page.keyboard.press("Escape")
                time.sleep(0.1)
                page.keyboard.press("Escape")
            except Exception:
                pass
            return False

    def _run_connection_test_impl(
        self,
        prompt: str,
        *,
        web_model: str,
        thinking_level: str,
        timeout_seconds: float,
        cancel_checker: Callable[[], None] | None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        browser = self._ensure_connected()
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        test_page = context.new_page()
        try:
            test_page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)
            current_url = str(getattr(test_page, "url", "") or "")
            if _is_login_url(current_url):
                raise GeminiDriverError(
                    "GEMINI_LOGIN_REQUIRED",
                    "访问 Gemini 时跳转到登录页，请先在浏览器窗口完成 Google 登录。",
                )
            input_box = self._find_input(test_page, timeout_ms=6000)
            if web_model or thinking_level:
                try:
                    self._apply_web_model_on_page(
                        test_page,
                        web_model,
                        thinking_level=thinking_level,
                        strict=False,
                        cancel_checker=cancel_checker,
                    )
                except GeminiDriverError:
                    pass
            baseline_count, baseline_text = self._snapshot_responses(test_page)
            reply_text = self._submit_and_wait_on_page(
                test_page,
                input_box,
                prompt,
                images=[],
                baseline_count=baseline_count,
                baseline_text=baseline_text,
                timeout_seconds=timeout_seconds,
                cancel_checker=cancel_checker,
                progress_callback=None,
            )

            created_url = canonical_session_url(str(getattr(test_page, "url", "") or ""))
            if not created_url:
                url_deadline = time.monotonic() + 3.0
                while time.monotonic() < url_deadline:
                    if cancel_checker is not None:
                        cancel_checker()
                    created_url = canonical_session_url(str(getattr(test_page, "url", "") or ""))
                    if created_url:
                        break
                    time.sleep(0.2)

            deleted = False
            if created_url:
                deleted = self._delete_conversation_on_page(
                    test_page,
                    created_url,
                    cancel_checker=cancel_checker,
                )
            return {
                "reply": reply_text,
                "deleted": deleted,
                "conversationUrl": created_url,
            }
        finally:
            try:
                test_page.close()
            except Exception:
                pass

    def prepare_character_session(
        self,
        *,
        character_key: str,
        character_id: str = "",
        character_name: str = "",
        persona_key: str = "",
        max_turns: int = DEFAULT_MAX_TURNS_PER_SESSION,
        store: CharacterSessionStore | None = None,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Resolve per-character Gemini Web session (resume, switch, or rotate at max_turns)."""
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._prepare_character_session_impl(
                    character_key=str(character_key or persona_key or "default"),
                    character_id=str(character_id or ""),
                    character_name=str(character_name or ""),
                    persona_key=str(persona_key or ""),
                    max_turns=max(0, int(max_turns)),
                    store=store,
                    cancel_checker=cancel_checker,
                )
            )

    def finalize_character_session(
        self,
        plan: dict[str, Any],
        *,
        store: CharacterSessionStore | None = None,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Persist updated turn count & URL, and auto-rename the Gemini conversation if needed."""
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._finalize_character_session_impl(
                    plan,
                    store=store,
                    cancel_checker=cancel_checker,
                )
            )

    @staticmethod
    def _ensure_sidebar_open(page: Any) -> None:
        try:
            links = page.locator('a[href*="/app/"]')
            if links.count() > 0 and links.first.is_visible():
                return
            toggle = page.locator(
                '[data-test-id="side-nav-menu-button"], button[aria-label*="主菜单"], button[aria-label*="Main menu" i]'
            ).first
            if toggle.count() > 0 and toggle.is_visible():
                toggle.click(timeout=1500)
                deadline = time.monotonic() + 1.2
                while time.monotonic() < deadline:
                    if links.count() > 0 and links.first.is_visible():
                        return
                    time.sleep(0.1)
        except Exception:
            pass

    @classmethod
    def _read_sidebar_conversations(cls, page: Any) -> list[dict[str, str]]:
        cls._ensure_sidebar_open(page)
        try:
            raw = page.evaluate(_SIDEBAR_CONVERSATIONS_JS) or []
            return [item for item in raw if isinstance(item, dict)]
        except Exception:
            return []

    @classmethod
    def _rename_conversation_on_page(
        cls,
        page: Any,
        conv_url: str,
        new_title: str,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> bool:
        conv_id = extract_conversation_id(conv_url)
        target_title = str(new_title or "").strip()
        if not conv_id or not target_title:
            return False

        cls._ensure_sidebar_open(page)
        link_sel = f'a[href*="/app/{conv_id}"]'
        deadline = time.monotonic() + 5.0
        link = page.locator(link_sel).first
        while time.monotonic() < deadline:
            if cancel_checker is not None:
                cancel_checker()
            try:
                if link.count() > 0 and link.is_visible():
                    break
            except Exception:
                pass
            time.sleep(0.25)
        try:
            if link.count() == 0:
                return False
            current_title = str(link.inner_text() or "").strip().splitlines()[0].strip()
            if current_title == target_title:
                return True
        except Exception:
            return False

        try:
            item_container = link.locator(
                'xpath=ancestor::*[@data-test-id="conversation"][1]'
            ).first
            if item_container.count() == 0:
                item_container = link.locator("xpath=..").first
            item_container.hover(timeout=1500)
            time.sleep(0.15)
            actions_btn = item_container.locator(
                '[data-test-id="actions-menu-button"] button, button[aria-label*="更多"], button[aria-label*="More" i]'
            ).first
            if actions_btn.count() == 0:
                return False
            actions_btn.click(force=True, timeout=2000)

            rename_btn = page.locator('[data-test-id="rename-button"]').first
            btn_deadline = time.monotonic() + 2.0
            while time.monotonic() < btn_deadline:
                if rename_btn.count() > 0 and rename_btn.is_visible():
                    break
                time.sleep(0.1)
            if rename_btn.count() == 0:
                page.keyboard.press("Escape")
                return False
            rename_btn.click(timeout=2000)

            dialog_input = page.locator('mat-dialog-container input, [role="dialog"] input').first
            inp_deadline = time.monotonic() + 2.0
            while time.monotonic() < inp_deadline:
                if dialog_input.count() > 0 and dialog_input.is_visible():
                    break
                time.sleep(0.1)
            if dialog_input.count() == 0:
                page.keyboard.press("Escape")
                return False
            dialog_input.fill(target_title)
            time.sleep(0.15)

            confirm_btn = page.locator(
                'mat-dialog-container button:has-text("重命名"), '
                'mat-dialog-container button:has-text("Rename"), '
                'mat-dialog-container button:has-text("保存"), '
                'mat-dialog-container button:has-text("Save"), '
                '[role="dialog"] button:has-text("重命名"), '
                '[role="dialog"] button:has-text("Rename")'
            ).first
            if confirm_btn.count() > 0 and not confirm_btn.is_disabled():
                confirm_btn.click(timeout=2000)
            else:
                dialog_input.press("Enter")

            close_deadline = time.monotonic() + 2.0
            while time.monotonic() < close_deadline:
                if page.locator('mat-dialog-container input, [role="dialog"] input').count() == 0:
                    return True
                time.sleep(0.1)
            return True
        except Exception:
            try:
                page.keyboard.press("Escape")
                time.sleep(0.1)
                page.keyboard.press("Escape")
            except Exception:
                pass
            return False

    def _prepare_character_session_impl(
        self,
        *,
        character_key: str,
        character_id: str,
        character_name: str,
        persona_key: str,
        max_turns: int,
        store: CharacterSessionStore | None,
        cancel_checker: Callable[[], None] | None,
    ) -> dict[str, Any]:
        page = self._ensure_page(navigate_new_chat=False)
        self._find_input(page, timeout_ms=5000)

        record = store.get(character_key) if store is not None else None
        if record is None and character_name:
            sidebar_items = self._read_sidebar_conversations(page)
            matched = parse_sidebar_character_sessions(sidebar_items, character_name)
            if matched is not None:
                record = {
                    "characterKey": character_key,
                    "characterId": character_id,
                    "characterName": character_name,
                    "personaKey": persona_key,
                    "sessionIndex": matched["sessionIndex"],
                    "sessionUrl": matched["sessionUrl"],
                    "title": matched["title"],
                    "turnCount": 0,
                    "renamed": True,
                }

        def _fresh_plan(index: int, *, force_nav: bool | None = None) -> dict[str, Any]:
            if force_nav is None:
                cur_count, _ = self._snapshot_responses(page)
                need_nav = cur_count > 0 or bool(extract_conversation_id(str(getattr(page, "url", "") or "")))
            else:
                need_nav = force_nav
            return {
                "characterKey": character_key,
                "characterId": character_id,
                "characterName": character_name,
                "personaKey": persona_key,
                "sessionIndex": index,
                "targetTitle": format_session_title(character_name, index) if character_name else "",
                "baseTurnCount": 0,
                "openNewChat": need_nav,
                "includeHistory": True,
                "needsRename": bool(character_name),
                "sessionUrl": "",
            }

        if record is None or not record.get("sessionUrl"):
            start_idx = int(record["sessionIndex"]) if record else 1
            return _fresh_plan(start_idx)

        saved_turns = max(0, int(record.get("turnCount") or 0))
        saved_index = max(1, int(record.get("sessionIndex") or 1))
        if max_turns > 0 and saved_turns >= max_turns:
            return _fresh_plan(saved_index + 1, force_nav=True)

        target_url = canonical_session_url(record["sessionUrl"])
        target_conv_id = extract_conversation_id(target_url)
        current_conv_id = extract_conversation_id(str(getattr(page, "url", "") or ""))
        if target_conv_id and current_conv_id != target_conv_id:
            if cancel_checker is not None:
                cancel_checker()
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            self._find_input(page, timeout_ms=6000)
            # Give Angular a moment to hydrate conversation history messages.
            wait_deadline = time.monotonic() + 2.5
            while time.monotonic() < wait_deadline:
                live_count, _ = self._snapshot_responses(page)
                if live_count > 0:
                    break
                time.sleep(0.15)

        actual_conv_id = extract_conversation_id(str(getattr(page, "url", "") or ""))
        live_count, _ = self._snapshot_responses(page)
        if not actual_conv_id or actual_conv_id != target_conv_id or live_count == 0:
            # Conversation was deleted or redirected to a blank chat -> start a clean new one.
            next_index = saved_index + 1 if saved_turns > 0 else saved_index
            return _fresh_plan(next_index)

        effective_turns = max(saved_turns, live_count)
        if max_turns > 0 and effective_turns >= max_turns:
            return _fresh_plan(saved_index + 1, force_nav=True)

        saved_key_version = int(record.get("personaKeyVersion") or 1)
        persona_edited = bool(
            saved_key_version >= PERSONA_KEY_VERSION
            and persona_key
            and record.get("personaKey")
            and persona_key != record["personaKey"]
        )
        return {
            "characterKey": character_key,
            "characterId": character_id,
            "characterName": character_name,
            "personaKey": persona_key,
            "sessionIndex": saved_index,
            "targetTitle": format_session_title(character_name, saved_index) if character_name else record.get("title", ""),
            "baseTurnCount": effective_turns,
            "openNewChat": False,
            "includeHistory": persona_edited,
            "needsRename": bool(character_name) and (not record.get("renamed", False)),
            "sessionUrl": canonical_session_url(str(getattr(page, "url", "") or "")) or target_url,
        }

    def _finalize_character_session_impl(
        self,
        plan: dict[str, Any],
        *,
        store: CharacterSessionStore | None,
        cancel_checker: Callable[[], None] | None,
    ) -> dict[str, Any] | None:
        page = self._page
        final_url = canonical_session_url(str(getattr(page, "url", "") or "")) if page is not None else ""
        if page is not None and not final_url:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if cancel_checker is not None:
                    cancel_checker()
                final_url = canonical_session_url(str(getattr(page, "url", "") or ""))
                if final_url:
                    break
                time.sleep(0.2)
        if not final_url:
            final_url = str(plan.get("sessionUrl") or "")

        renamed = not bool(plan.get("needsRename"))
        target_title = str(plan.get("targetTitle") or "").strip()
        if page is not None and plan.get("needsRename") and final_url and target_title:
            renamed = self._rename_conversation_on_page(
                page,
                final_url,
                target_title,
                cancel_checker=cancel_checker,
            )

        new_turn_count = max(1, int(plan.get("baseTurnCount") or 0) + 1)
        self._turn_count = new_turn_count
        self._active_persona_key = str(plan.get("personaKey") or "")

        if store is not None and final_url:
            return store.upsert(
                str(plan["characterKey"]),
                character_id=str(plan.get("characterId") or ""),
                character_name=str(plan.get("characterName") or ""),
                persona_key=str(plan.get("personaKey") or ""),
                session_index=int(plan.get("sessionIndex") or 1),
                session_url=final_url,
                turn_count=new_turn_count,
                renamed=renamed,
            )
        return None

    def inspect_reuse_session(
        self,
        persona_key: str,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> tuple[bool, bool]:
        """Decide (open_new_chat, include_history) for reuse-tab mode.

        Ensures:
        - Switching character cards (persona_key changed) opens a clean new Gemini chat
          and injects the new character card instead of writing into the old character's chat.
        - Restarting Sakura/browser or landing on a blank new chat always injects the full
          character card + history instead of sending a bare user message.
        - Reconnecting to an old leftover browser chat on startup opens a fresh chat so a new
          character card never mixes into an old conversation.
        """
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._inspect_reuse_session_impl(str(persona_key or ""))
            )

    def _inspect_reuse_session_impl(self, persona_key: str) -> tuple[bool, bool]:
        page = self._ensure_page(navigate_new_chat=False)
        response_count, _latest = self._snapshot_responses(page)
        persona_changed = bool(
            persona_key and self._active_persona_key and persona_key != self._active_persona_key
        )
        if persona_changed:
            return True, True
        if self._turn_count == 0 or (persona_key and not self._active_persona_key):
            # If the browser tab already has messages from an earlier session before this
            # driver initialized (e.g. leftover old character chat), start a clean new chat.
            return (response_count > 0), True
        if response_count == 0:
            # User or browser restart landed on a blank new chat; re-inject character card.
            return False, True
        return False, False

    def send_message(
        self,
        prompt: str,
        *,
        images: list[dict[str, str]] | None = None,
        web_model: str = "",
        thinking_level: str = "",
        persona_key: str = "",
        new_chat: bool = False,
        timeout_seconds: float = 120.0,
        cancel_checker: Callable[[], None] | None = None,
        progress_callback: Callable[[str], None] | None = None,
    ) -> str:
        clean_images = [
            {
                "name": str(item.get("name") or f"image_{idx}.png"),
                "mime": str(item.get("mime") or "image/png"),
                "b64": str(item.get("b64") or ""),
            }
            for idx, item in enumerate(images or (), start=1)
            if isinstance(item, dict) and item.get("b64")
        ][-MAX_IMAGES_PER_PROMPT:]
        clean_prompt = prompt if isinstance(prompt, str) else ""
        if not clean_prompt.strip():
            if clean_images:
                clean_prompt = "请查看附带的图片并回复。"
            else:
                raise GeminiDriverError("PROMPT_EMPTY", "发送给 Gemini Web 的内容不能为空。")
        with self._busy_lock:
            if cancel_checker is not None:
                cancel_checker()
            return self._worker.submit(
                lambda: self._send_message_impl(
                    clean_prompt,
                    images=clean_images,
                    web_model=str(web_model or "").strip(),
                    thinking_level=str(thinking_level or "").strip(),
                    persona_key=str(persona_key or "").strip(),
                    new_chat=bool(new_chat),
                    timeout_seconds=max(5.0, float(timeout_seconds)),
                    cancel_checker=cancel_checker,
                    progress_callback=progress_callback,
                )
            )

    def _ensure_connected(self) -> Any:
        if self._browser is not None:
            try:
                if self._browser.is_connected():
                    return self._browser
            except Exception:
                pass
            self._browser = None
            self._page = None
            self._active_web_model_id = ""
            self._active_thinking_level = ""
            self._active_persona_key = ""
            self._turn_count = 0
        from playwright.sync_api import sync_playwright

        if self._playwright is None:
            self._playwright = sync_playwright().start()
        try:
            self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url, timeout=8000)
            return self._browser
        except Exception as first_error:
            if not (self._headless_auto_launch and self._profile_dir is not None):
                raise GeminiDriverError(
                    "CDP_UNAVAILABLE",
                    f"无法连接浏览器 CDP ({self.cdp_url})。请先点击“打开可见窗口登录”或“后台无头静默运行”。",
                ) from first_error

        launch_local_browser(
            self.cdp_url,
            self._profile_dir,
            browser=self._browser_choice,
            headless=True,
            restart_if_running=False,
        )
        self._launched_headless = True
        try:
            self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url, timeout=6000)
        except Exception as error:
            raise GeminiDriverError(
                "CDP_UNAVAILABLE",
                f"已尝试后台静默启动无头浏览器，但仍无法连接 CDP ({self.cdp_url})。",
            ) from error
        return self._browser

    def _ensure_page(self, *, navigate_new_chat: bool = False) -> Any:
        browser = self._ensure_connected()
        page = self._page
        if page is not None:
            try:
                if page.is_closed():
                    page = None
            except Exception:
                page = None

        if page is None:
            for context in browser.contexts:
                for candidate in context.pages:
                    try:
                        if _is_gemini_url(candidate.url):
                            page = candidate
                            break
                    except Exception:
                        continue
                if page is not None:
                    break

        if page is None:
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.new_page()
            page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)
        elif navigate_new_chat:
            page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)

        self._page = page
        current_url = str(getattr(page, "url", "") or "")
        if _is_login_url(current_url):
            raise GeminiDriverError(
                "GEMINI_LOGIN_REQUIRED",
                "浏览器当前停留在 Google 登录页，请先在打开的浏览器窗口中手动登录 Gemini。",
            )
        if not _is_gemini_url(current_url):
            page.goto(GEMINI_APP_URL, wait_until="domcontentloaded", timeout=30000)
            current_url = str(getattr(page, "url", "") or "")
            if _is_login_url(current_url):
                raise GeminiDriverError(
                    "GEMINI_LOGIN_REQUIRED",
                    "访问 Gemini 时跳转到登录页，请先在浏览器窗口中完成登录。",
                )
        return page

    def _find_input(self, page: Any, *, timeout_ms: int = 5000) -> Any:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while True:
            for selector in INPUT_SELECTORS:
                try:
                    locator = page.locator(selector).first
                    if locator.count() > 0 and locator.is_visible():
                        return locator
                except Exception:
                    continue
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)

        current_url = str(getattr(page, "url", "") or "")
        if _is_login_url(current_url) or self._page_needs_login(page):
            raise GeminiDriverError(
                "GEMINI_LOGIN_REQUIRED",
                "未检测到 Gemini 输入框，当前页面可能需要登录，请在浏览器窗口完成登录。",
            )
        raise GeminiDriverError(
            "GEMINI_INPUT_NOT_FOUND",
            "未找到 Gemini Web 输入框，请确认页面已加载完成。",
        )

    @staticmethod
    def _page_needs_login(page: Any) -> bool:
        try:
            return bool(
                page.evaluate(
                    """() => {
                        const text = (document.body?.innerText || "").toLowerCase();
                        const signInLinks = document.querySelectorAll('a[href*="accounts.google.com"]');
                        return signInLinks.length > 0 || text.includes("sign in to gemini");
                    }"""
                )
            )
        except Exception:
            return False

    @staticmethod
    def _snapshot_responses(page: Any) -> tuple[int, str]:
        for selector in RESPONSE_CONTAINER_SELECTORS:
            try:
                nodes = page.locator(selector)
                count = nodes.count()
                if count <= 0:
                    continue
                latest = nodes.nth(count - 1)
                extracted = str(latest.evaluate(_CLEAN_EXTRACT_JS) or "").strip()
                if not extracted:
                    extracted = str(latest.inner_text() or "").strip()
                return count, extracted
            except Exception:
                continue
        return 0, ""

    @staticmethod
    def _is_generating(page: Any) -> bool:
        for selector in (*STOP_BUTTON_SELECTORS, "pending-response", "thinking-dots-animation"):
            try:
                locator = page.locator(selector)
                if locator.count() > 0 and locator.first.is_visible():
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _try_stop_generation(page: Any) -> None:
        for selector in STOP_BUTTON_SELECTORS:
            try:
                locator = page.locator(selector).first
                if locator.count() > 0 and locator.is_visible():
                    locator.click(timeout=1000)
                    return
            except Exception:
                continue

    @staticmethod
    def _read_account_label(page: Any) -> str:
        try:
            return str(
                page.evaluate(
                    """() => {
                        const node = document.querySelector(
                            'a[aria-label*="@"], button[aria-label*="@"], [aria-label*="Google 账号"], [aria-label*="Google Account"]'
                        );
                        return (node?.getAttribute('aria-label') || '').trim();
                    }"""
                )
                or ""
            )
        except Exception:
            return ""

    def _fetch_usage_impl(
        self,
        *,
        timeout_seconds: float,
        cancel_checker: Callable[[], None] | None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        browser = self._ensure_connected()
        context = browser.contexts[0] if browser.contexts else browser.new_context()

        account_label = ""
        existing_usage_page = None
        for candidate in context.pages:
            try:
                url = str(candidate.url or "")
                if _is_gemini_url(url):
                    if not account_label:
                        account_label = self._read_account_label(candidate)
                    if "/usage" in url and existing_usage_page is None:
                        existing_usage_page = candidate
            except Exception:
                continue

        opened_temp = existing_usage_page is None
        usage_page = existing_usage_page or context.new_page()
        try:
            if cancel_checker is not None:
                cancel_checker()
            if opened_temp:
                usage_page.goto(GEMINI_USAGE_URL, wait_until="commit", timeout=int(timeout_seconds * 1000))
            else:
                usage_page.reload(wait_until="commit", timeout=int(timeout_seconds * 1000))

            deadline = time.monotonic() + timeout_seconds
            body_text = ""
            parsed: dict[str, Any] = {}
            while time.monotonic() < deadline:
                if cancel_checker is not None:
                    cancel_checker()
                current_url = str(getattr(usage_page, "url", "") or "")
                if _is_login_url(current_url):
                    raise GeminiDriverError(
                        "GEMINI_LOGIN_REQUIRED",
                        "访问 Gemini 用量页时跳转到登录页，请先在浏览器窗口完成 Google 登录。",
                    )
                try:
                    body_text = str(usage_page.evaluate("() => (document.body?.innerText || '').trim()") or "")
                except Exception:
                    body_text = ""
                if not account_label:
                    account_label = self._read_account_label(usage_page)
                if body_text:
                    parsed = parse_usage_page_text(body_text, account_label=account_label)
                    if parsed["windows"] and any(w.get("usedPercent") is not None for w in parsed["windows"]):
                        break
                time.sleep(0.3)

            if not account_label:
                account_label = self._read_account_label(usage_page)
            if not parsed:
                parsed = parse_usage_page_text(body_text, account_label=account_label)
            elif not parsed.get("email") and account_label:
                parsed = parse_usage_page_text(body_text, account_label=account_label)

            if not parsed.get("windows"):
                if _is_login_url(str(getattr(usage_page, "url", "") or "")) or self._page_needs_login(usage_page):
                    raise GeminiDriverError(
                        "GEMINI_LOGIN_REQUIRED",
                        "请先在浏览器窗口完成 Google 账号登录后再刷新额度。",
                    )
                raise GeminiDriverError(
                    "GEMINI_USAGE_UNAVAILABLE",
                    "未能在 gemini.google.com/usage 解析到额度窗口（可能当前账号类型未展示用量限额或页面仍在加载）。",
                )
            return parsed
        except GeminiDriverError:
            raise
        except Exception as error:
            raise GeminiDriverError("GEMINI_USAGE_FAILED", f"获取 Gemini 官方额度失败：{error}") from error
        finally:
            if opened_temp:
                try:
                    usage_page.close()
                except Exception:
                    pass

    @staticmethod
    def _find_mode_switcher(page: Any) -> Any | None:
        for selector in _MODE_SWITCHER_SELECTORS:
            try:
                locator = page.locator(selector).first
                if locator.count() > 0 and locator.is_visible():
                    return locator
            except Exception:
                continue
        return None

    @classmethod
    def _read_current_web_model(cls, page: Any) -> str:
        switcher = cls._find_mode_switcher(page)
        if switcher is None:
            return ""
        try:
            text = str(switcher.inner_text() or "").strip()
            return " ".join(text.split())
        except Exception:
            return ""

    @staticmethod
    def _is_headless_page(page: Any) -> bool:
        try:
            return bool(page.evaluate("() => /HeadlessChrome/i.test(navigator.userAgent || '')"))
        except Exception:
            return False

    @staticmethod
    def _close_mode_menu(page: Any) -> None:
        try:
            page.keyboard.press("Escape")
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                remaining = page.evaluate(
                    "() => document.querySelectorAll('[role=\"menuitemradio\"], .bard-mode-list-button').length"
                )
                if not remaining:
                    break
                time.sleep(0.08)
        except Exception:
            pass

    @classmethod
    def _open_mode_menu(
        cls,
        page: Any,
        switcher: Any,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        snapshot = page.evaluate(_LIST_WEB_MODELS_JS) or {}
        if isinstance(snapshot, dict) and snapshot.get("models"):
            return snapshot
        for _attempt in range(2):
            if cancel_checker is not None:
                cancel_checker()
            switcher.click(timeout=2000)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if cancel_checker is not None:
                    cancel_checker()
                snapshot = page.evaluate(_LIST_WEB_MODELS_JS) or {}
                if isinstance(snapshot, dict) and snapshot.get("models"):
                    return snapshot
                time.sleep(0.12)
        return {"models": [], "thinkingLevels": [], "hasThinkingMenu": False}

    def _list_web_models_impl(
        self,
        *,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        page = self._ensure_page(navigate_new_chat=False)
        self._find_input(page, timeout_ms=5000)
        switcher = self._find_mode_switcher(page)
        if switcher is None:
            raise GeminiDriverError("GEMINI_MODE_SWITCHER_NOT_FOUND", "未在 Gemini 页面找到模型切换按钮。")

        current_label = self._read_current_web_model(page)
        try:
            snapshot = self._open_mode_menu(page, switcher, cancel_checker=cancel_checker)
        finally:
            self._close_mode_menu(page)

        models = parse_web_model_items(list(snapshot.get("models") or ()))
        thinking_levels = parse_thinking_level_items(list(snapshot.get("thinkingLevels") or ()))
        selected = next((m["id"] for m in models if m.get("selected")), "")
        selected_thinking = next((t["id"] for t in thinking_levels if t.get("selected")), "")
        if selected:
            self._active_web_model_id = selected
        if selected_thinking:
            self._active_thinking_level = selected_thinking
        return {
            "current": current_label,
            "selectedId": selected,
            "models": models,
            "thinkingLevels": thinking_levels,
            "selectedThinkingLevel": selected_thinking,
            "hasThinkingMenu": bool(snapshot.get("hasThinkingMenu")),
        }

    def _apply_web_model_on_page(
        self,
        page: Any,
        mode_id: str,
        *,
        thinking_level: str = "",
        strict: bool,
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        target_id = str(mode_id or "").strip()
        target_thinking = str(thinking_level or "").strip().lower()
        if not target_id and not target_thinking:
            return {"switched": False, "current": self._read_current_web_model(page), "selectedId": ""}
        if (
            not strict
            and (not target_id or self._active_web_model_id == target_id)
            and (not target_thinking or self._active_thinking_level == target_thinking)
        ):
            return {
                "switched": False,
                "current": self._read_current_web_model(page),
                "selectedId": self._active_web_model_id,
                "selectedThinkingLevel": self._active_thinking_level,
            }

        switcher = self._find_mode_switcher(page)
        if switcher is None:
            if strict:
                raise GeminiDriverError("GEMINI_MODE_SWITCHER_NOT_FOUND", "未在 Gemini 页面找到模型切换按钮。")
            return {"switched": False, "current": "", "selectedId": ""}

        menu_open = False
        switched_any = False
        chosen_model: dict[str, Any] | None = None
        chosen_thinking: dict[str, Any] | None = None
        models: list[dict[str, Any]] = []
        thinking_levels: list[dict[str, Any]] = []

        try:
            snapshot = self._open_mode_menu(page, switcher, cancel_checker=cancel_checker)
            menu_open = bool(snapshot.get("models"))
            models = parse_web_model_items(list(snapshot.get("models") or ()))
            thinking_levels = parse_thinking_level_items(list(snapshot.get("thinkingLevels") or ()))

            if target_id:
                matched = next((m for m in models if m["id"] == target_id or m["label"] == target_id), None)
                if matched is None:
                    if strict:
                        raise GeminiDriverError(
                            "GEMINI_WEB_MODEL_NOT_FOUND",
                            "未在当前 Gemini 网页菜单中找到目标模型，请先点击“同步网页模型”。",
                        )
                    return {"switched": False, "current": self._read_current_web_model(page), "selectedId": ""}
                chosen_model = matched
                if not matched.get("selected"):
                    option = page.locator(f'[data-test-id="{matched["id"]}"]').first
                    if option.count() == 0:
                        option = page.locator('[role="menuitemradio"]', has_text=matched["label"].split(" · ")[0]).first
                    if option.count() == 0:
                        if strict:
                            raise GeminiDriverError("GEMINI_WEB_MODEL_NOT_FOUND", "无法定位目标 Gemini 网页模型选项。")
                        return {"switched": False, "current": self._read_current_web_model(page), "selectedId": ""}
                    option.click(timeout=2000)
                    menu_open = False
                    switched_any = True
                    time.sleep(0.45)
                    self._close_mode_menu(page)
                    for item in models:
                        item["selected"] = item["id"] == matched["id"]
                self._active_web_model_id = matched["id"]
            else:
                chosen_model = next((m for m in models if m.get("selected")), None)

            # Apply thinking level ONLY when selected model supports it (Auto has no thinking levels).
            supports_thinking = True if chosen_model is None else bool(chosen_model.get("supportsThinking", True))
            if target_thinking and supports_thinking:
                if not menu_open:
                    snapshot = self._open_mode_menu(page, switcher, cancel_checker=cancel_checker)
                    menu_open = bool(snapshot.get("models"))
                    thinking_levels = parse_thinking_level_items(list(snapshot.get("thinkingLevels") or ()))
                if snapshot.get("hasThinkingMenu"):
                    matched_level = next(
                        (t for t in thinking_levels if t["id"] == target_thinking or t["label"].lower() == target_thinking),
                        None,
                    )
                    if matched_level is not None:
                        chosen_thinking = matched_level
                        if not matched_level.get("selected"):
                            trigger = page.locator('[role="menuitem"][aria-expanded]').first
                            if trigger.count() > 0:
                                if trigger.get_attribute("aria-expanded") != "true":
                                    trigger.click(timeout=2000)
                                    time.sleep(0.25)
                                first_word = matched_level["label"].split(" · ")[0]
                                radio = page.locator(
                                    '[role="menuitemradio"]:not([data-test-id^="bard-mode-option-"])',
                                    has_text=first_word,
                                ).first
                                if radio.count() > 0:
                                    radio.click(timeout=2000)
                                    menu_open = False
                                    switched_any = True
                                    time.sleep(0.35)
                                    self._close_mode_menu(page)
                                    for item in thinking_levels:
                                        item["selected"] = item["id"] == matched_level["id"]
                        self._active_thinking_level = matched_level["id"]
            elif not supports_thinking:
                self._active_thinking_level = ""

            return {
                "switched": switched_any,
                "current": self._read_current_web_model(page),
                "selectedId": chosen_model["id"] if chosen_model else "",
                "label": chosen_model["label"] if chosen_model else "",
                "selectedThinkingLevel": chosen_thinking["id"] if chosen_thinking else "",
                "thinkingLabel": chosen_thinking["label"] if chosen_thinking else "",
                "models": models,
                "thinkingLevels": thinking_levels,
            }
        finally:
            if menu_open:
                self._close_mode_menu(page)

    def _select_web_model_impl(
        self,
        mode_id: str,
        *,
        thinking_level: str = "",
        cancel_checker: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if cancel_checker is not None:
            cancel_checker()
        page = self._ensure_page(navigate_new_chat=False)
        self._find_input(page, timeout_ms=5000)
        return self._apply_web_model_on_page(
            page,
            mode_id,
            thinking_level=thinking_level,
            strict=True,
            cancel_checker=cancel_checker,
        )

    def _status_impl(self) -> dict[str, Any]:
        try:
            page = self._ensure_page(navigate_new_chat=False)
        except GeminiDriverError as error:
            return {
                "connected": error.code != "CDP_UNAVAILABLE",
                "cdp_url": self.cdp_url,
                "logged_in": False,
                "input_ready": False,
                "headless": False,
                "error_code": error.code,
                "message": error.message,
            }
        try:
            self._find_input(page, timeout_ms=1500)
            input_ready = True
            logged_in = True
            error_code = ""
            message = "Gemini Web 已就绪。"
        except GeminiDriverError as error:
            input_ready = False
            logged_in = error.code != "GEMINI_LOGIN_REQUIRED"
            error_code = error.code
            message = error.message
        headless = bool(self._launched_headless or self._is_headless_page(page))
        current_web_model = self._read_current_web_model(page) if input_ready else ""
        if headless and input_ready:
            message = "Gemini Web 无头后台已就绪。"
        return {
            "connected": True,
            "cdp_url": self.cdp_url,
            "url": str(getattr(page, "url", "") or ""),
            "title": str(page.title() or ""),
            "logged_in": logged_in,
            "input_ready": input_ready,
            "headless": headless,
            "current_web_model": current_web_model,
            "turn_count": self._turn_count,
            **({"error_code": error_code} if error_code else {}),
            "message": message,
        }

    @staticmethod
    def _attach_images(
        page: Any,
        input_box: Any,
        images: list[dict[str, str]],
        *,
        timeout_seconds: float,
        cancel_checker: Callable[[], None] | None,
    ) -> None:
        if not images:
            return
        baseline = page.evaluate(_UPLOAD_STATUS_JS)
        baseline_chips = int(baseline.get("chips", 0)) if isinstance(baseline, dict) else 0
        expected_chips = baseline_chips + len(images)

        for index, item in enumerate(images, start=1):
            target_chips = baseline_chips + index
            attached = False
            for _attempt in range(8):
                if cancel_checker is not None:
                    cancel_checker()
                try:
                    input_box.click(timeout=1500)
                except Exception:
                    pass
                handled = bool(input_box.evaluate(_PASTE_IMAGE_JS, item))
                confirm_deadline = time.monotonic() + (1.2 if handled else 0.5)
                while time.monotonic() < confirm_deadline:
                    if cancel_checker is not None:
                        cancel_checker()
                    status = page.evaluate(_UPLOAD_STATUS_JS)
                    chips = int(status.get("chips", 0)) if isinstance(status, dict) else 0
                    if chips >= target_chips:
                        attached = True
                        break
                    time.sleep(0.15)
                if attached:
                    break
                time.sleep(0.35)
            if not attached:
                raise GeminiDriverError(
                    "GEMINI_IMAGE_UPLOAD_FAILED",
                    "未能将屏幕截图粘贴到 Gemini Web 输入框，请确认当前账号支持图片上传。",
                )

        upload_deadline = time.monotonic() + min(30.0, max(10.0, timeout_seconds * 0.5))
        while time.monotonic() < upload_deadline:
            if cancel_checker is not None:
                cancel_checker()
            status = page.evaluate(_UPLOAD_STATUS_JS)
            chips = int(status.get("chips", 0)) if isinstance(status, dict) else 0
            spinners = int(status.get("spinners", 0)) if isinstance(status, dict) else 0
            if chips >= expected_chips and spinners == 0:
                time.sleep(0.3)
                return
            time.sleep(0.2)

        raise GeminiDriverError(
            "GEMINI_IMAGE_UPLOAD_TIMEOUT",
            "等待 Gemini Web 上传屏幕截图超时，请稍后重试。",
        )

    def _submit_and_wait_on_page(
        self,
        page: Any,
        input_box: Any,
        prompt: str,
        *,
        images: list[dict[str, str]],
        baseline_count: int,
        baseline_text: str,
        timeout_seconds: float,
        cancel_checker: Callable[[], None] | None,
        progress_callback: Callable[[str], None] | None,
    ) -> str:
        try:
            input_box.click()
            input_box.evaluate(
                """el => {
                    el.focus();
                    if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
                        el.value = '';
                    } else {
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                    }
                }"""
            )
            if images:
                self._attach_images(
                    page,
                    input_box,
                    images,
                    timeout_seconds=timeout_seconds,
                    cancel_checker=cancel_checker,
                )
                input_box.click()
            page.keyboard.insert_text(prompt)
            time.sleep(0.15)
        except GeminiDriverError:
            raise
        except Exception as error:
            raise GeminiDriverError("GEMINI_SEND_FAILED", f"输入提示词失败：{error}") from error

        if cancel_checker is not None:
            cancel_checker()

        sent = False
        send_deadline = time.monotonic() + (5.0 if images else 3.0)
        while not sent and time.monotonic() < send_deadline:
            for selector in SEND_BUTTON_SELECTORS:
                try:
                    button = page.locator(selector).first
                    if button.count() > 0 and button.is_visible():
                        button.click()
                        sent = True
                        break
                except Exception:
                    continue
            if not sent:
                time.sleep(0.1)
        if not sent:
            try:
                page.keyboard.press("Enter")
                sent = True
            except Exception as error:
                raise GeminiDriverError("GEMINI_SEND_FAILED", f"触发发送失败：{error}") from error

        detector = CompletionDetector(
            baseline_count=baseline_count,
            baseline_text=baseline_text,
            stable_seconds=self.stable_seconds,
        )
        deadline = time.monotonic() + timeout_seconds
        emitted_text = ""
        while time.monotonic() < deadline:
            if cancel_checker is not None:
                try:
                    cancel_checker()
                except BaseException:
                    self._try_stop_generation(page)
                    raise
            count, latest_text = self._snapshot_responses(page)
            generating = self._is_generating(page)
            if (
                progress_callback is not None
                and latest_text
                and (count > baseline_count or latest_text != baseline_text)
                and latest_text != emitted_text
                and latest_text.startswith(emitted_text)
            ):
                delta = latest_text[len(emitted_text) :]
                if delta:
                    progress_callback(delta)
                emitted_text = latest_text

            completed = detector.observe(
                time.monotonic(),
                response_count=count,
                latest_text=latest_text,
                is_generating=generating,
            )
            if completed is not None:
                return completed
            time.sleep(0.25)

        self._try_stop_generation(page)
        raise GeminiDriverError(
            "GEMINI_RESPONSE_TIMEOUT",
            f"等待 Gemini Web 回复超时（{timeout_seconds:.0f}s）。",
        )

    def _send_message_impl(
        self,
        prompt: str,
        *,
        images: list[dict[str, str]],
        web_model: str,
        thinking_level: str,
        persona_key: str,
        new_chat: bool,
        timeout_seconds: float,
        cancel_checker: Callable[[], None] | None,
        progress_callback: Callable[[str], None] | None,
    ) -> str:
        if cancel_checker is not None:
            cancel_checker()
        page = self._ensure_page(navigate_new_chat=new_chat)
        if new_chat:
            self._turn_count = 0
            self._active_persona_key = ""
        input_box = self._find_input(page, timeout_ms=6000)
        if web_model or thinking_level:
            try:
                self._apply_web_model_on_page(
                    page,
                    web_model,
                    thinking_level=thinking_level,
                    strict=False,
                    cancel_checker=cancel_checker,
                )
            except GeminiDriverError:
                pass
        baseline_count, baseline_text = self._snapshot_responses(page)
        completed = self._submit_and_wait_on_page(
            page,
            input_box,
            prompt,
            images=images,
            baseline_count=baseline_count,
            baseline_text=baseline_text,
            timeout_seconds=timeout_seconds,
            cancel_checker=cancel_checker,
            progress_callback=progress_callback,
        )
        if persona_key:
            self._active_persona_key = persona_key
            self._turn_count += 1
        elif not new_chat:
            self._turn_count += 1
        return completed
