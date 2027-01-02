"""Cursor.

Cursor가 남기는 ~/.cursor/projects/**/agent-transcripts 의 JSONL을 읽는다.
- 세션: 최근 transcript 파일의 마지막 사용자 요청과 수정 시각
- 한도: Cursor 로컬 파일에 확인 가능한 한도 값이 없어 앱 실행 상태만 표시
- 포커스: Cursor 창 활성화는 dashboard의 APP_TITLE 경로를 사용
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass

from .base import HOME, LOOKBACK_DAYS, AgentSession, Limit, Window, process_name_exists, recent_files
from .watch import WATCH

KEY = "cursor"
LABEL = "Cursor"
SHORT = "CUR"
COLOR = "#8b9cff"
BG = "#101326"
APP_TITLE = "Cursor"

_TRANSCRIPT_GLOB = f"{HOME}/.cursor/projects/**/agent-transcripts/**/*.jsonl"
_STALE_SEC = 90
_sessions_cache: tuple[float, list[AgentSession]] = (0.0, [])
_login_cache: tuple[float, bool] | None = None
_LOGIN_TTL = 300


def refresh() -> None:
    global _login_cache
    _login_cache = None


def _alive() -> bool:
    try:
        return process_name_exists({"cursor.exe"})
    except Exception:
        return False


def activity_mtime() -> float:
    """GUI/CLI 구분 없이 최근 Cursor transcript의 시각."""
    paths = (f for f in glob.glob(_TRANSCRIPT_GLOB, recursive=True)
             if os.sep + "subagents" + os.sep not in f)
    return max((os.path.getmtime(f) for f in paths), default=0.0)


def _project(path: str) -> str:
    name = os.path.basename(os.path.dirname(os.path.dirname(os.path.dirname(path))))
    return name.replace("-", " ")[-14:] or "Cursor"


_TITLE_FIRST_VISIBLE = re.compile(r"\S")
_TITLE_LINE_BREAK = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _first_title_line(text: str) -> str:
    # Small prompts need no regex search or large allocation safeguard.
    if len(text) <= 128:
        for line in text.splitlines():
            visible = line.strip()
            if visible:
                return "" if visible.startswith("<timestamp>") else visible[:48].rstrip()
        return ""
    first = _TITLE_FIRST_VISIBLE.search(text)
    if first is None or text.startswith("<timestamp>", first.start()):
        return ""
    # Only the visible line prefix is required. Do not split and allocate
    # every line of a long pasted request just to display 48 characters.
    start = first.start()
    end = min(len(text), start + 48)
    line_break = _TITLE_LINE_BREAK.search(text, start, end)
    return text[start:line_break.start() if line_break else end].rstrip()


def _title_from_lines(lines: list[str]) -> str:
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(d, dict) or d.get("role") != "user":
            continue
        message = d.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            text = item.get("text", "") if isinstance(item, dict) else ""
            if isinstance(text, str) and (title := _first_title_line(text)):
                return title
    return ""


def _title(path: str) -> str:
    try:
        return WATCH.read_tail_cached(path, _title_from_lines, retention_days=LOOKBACK_DAYS,
                                      reader_key="cursor-title") or ""
    except (ValueError, TypeError, AttributeError):
        return ""


def sessions() -> list[AgentSession]:
    global _sessions_cache
    if time.monotonic() - _sessions_cache[0] < 30:
        return _sessions_cache[1]
    now = time.time()
    alive = _alive()
    out = []
    for path in recent_files(_TRANSCRIPT_GLOB):
        if os.sep + "subagents" + os.sep in path:
            continue
        try:
            mtime = os.path.getmtime(path)
            session_id = os.path.basename(os.path.dirname(path))
            running = alive and now - mtime <= _STALE_SEC
            out.append(AgentSession(
                KEY, session_id, _project(path), mtime,
                state="running" if running else "done",
                title=_title(path),
                focus_url="cursor://",
            ))
        except OSError:
            continue
    _sessions_cache = (time.monotonic(), out)
    return out


@dataclass
class CursorUsage:
    """Cursor 계정 상태. Cursor는 로컬 한도 원본이 없어 실행/로그인 상태만 표시한다."""
    login_required: bool = False

    @property
    def limits(self) -> list[Limit]:
        alt = "로그인 필요" if self.login_required else "한도 미지원"
        return [Limit("5H", Window(), 5, alt=alt),
                Limit("주간", Window(), 168, alt=alt)]


def _logged_in() -> bool:
    """Cursor CLI의 인증 상태만 읽고 토큰 값은 보관·출력하지 않는다."""
    global _login_cache
    now = time.monotonic()
    if _login_cache is not None and now - _login_cache[0] < _LOGIN_TTL:
        return _login_cache[1]
    command = shutil.which("cursor-agent")
    if command:
        try:
            result = subprocess.run(
                [command, "status", "--format", "json"],
                capture_output=True, text=True, timeout=5,
                creationflags=0x08000000,
            )
            status = json.loads(result.stdout)
            if isinstance(status, dict) and "isAuthenticated" in status:
                _login_cache = (now, bool(status["isAuthenticated"]))
                return _login_cache[1]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        config = json.load(open(f"{HOME}/.cursor/cli-config.json", encoding="utf-8"))
        _login_cache = (now, bool(config.get("authInfo")))
        return _login_cache[1]
    except (OSError, ValueError, TypeError):
        _login_cache = (now, False)
        return False


def usage() -> CursorUsage | None:
    if not _logged_in():
        return CursorUsage(login_required=True)
    return CursorUsage() if _alive() else None
