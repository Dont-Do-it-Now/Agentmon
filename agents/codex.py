"""Codex (데스크톱 / CLI).

- 세션: ~/.codex/state_5.sqlite(threads) + thread_history_1.sqlite(thread_turns) 의 턴 상태
- 읽음: state_5.sqlite thread_read_receipts.first_unread_turn (NULL = 앱에서 읽음)
- 한도: ChatGPT 백엔드 실시간 조회 (실패 시 로그의 token_count 이벤트)
"""

from __future__ import annotations

import glob
import json
import math
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .base import (HOME, LOOKBACK_DAYS, AgentSession, Limit, Window, format_model_effort, http_json, iso,
                   incremental_jsonl, parse_ts, process_name_exists, project_name, recent_files,
                   window)
from .watch import WATCH

KEY = "codex"
LABEL = "Codex"
SHORT = "CODEX"
COLOR = "#10a37f"
BG = "#081a0f"
APP_TITLE = "Codex"

LOG_GLOB = f"{HOME}/.codex/sessions/**/*.jsonl"
STATE_DB = f"{HOME}/.codex/state_5.sqlite"            # threads: cwd, updated_at, thread_source
HISTORY_DB = f"{HOME}/.codex/thread_history_1.sqlite"  # thread_turns: status (inProgress/completed/...)
CONFIG_TOML = f"{HOME}/.codex/config.toml"
USAGEBAR = os.path.join(HOME, ".local", "bin", "usagebar.exe" if os.name == "nt" else "usagebar")
LOOKBACK_SEC = 86400  # 이보다 오래 갱신 없는 스레드는 세션으로 보지 않는다
STALE_SEC = 1800      # 실행 중인데 이 시간 동안 스레드 갱신이 없으면 완료로 간주
_DB_CACHE_SEC = 10    # 열린 WAL에 파일 변경 시각이 늦게 반영되어도 다시 읽는다
_sessions_cache: list[AgentSession] = []
_sessions_cache_marker = None
_sessions_cache_at = 0.0


# ---- 세션 ----
# jsonl 은 Codex 가 연 채로 쓰기 때문에 Windows 에서 mtime 이 갱신되지 않는다.
# 그래서 앱이 관리하는 sqlite 의 스레드·턴 상태를 읽는다.


def _db(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)


def _db_marker(path: str) -> tuple:
    return tuple(_file_marker(name) for name in (path, path + "-wal"))


def _file_marker(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return st.st_ino, st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


def _context_ratio(lines: list[str]) -> float | None:
    """Read the newest structurally valid token-count record."""
    for line in reversed(lines):
        if '"token_count"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        usage = info.get("last_token_usage")
        if not isinstance(usage, dict):
            continue
        used, limit = usage.get("input_tokens"), info.get("model_context_window")
        if any(type(number) not in (int, float)
               or (isinstance(number, float) and not math.isfinite(number))
               for number in (used, limit)):
            continue
        if used < 0 or limit <= 0:
            continue
        try:
            # Zero input tokens is a real measurement, not a missing value.
            return 1.0 if used >= limit else used / limit
        except OverflowError:
            continue
    return None


def _context(path: str) -> float | None:
    """롤아웃 마지막 token_count 의 입력 토큰 / model_context_window."""
    path = path.removeprefix("\\\\?\\")
    return WATCH.read_tail_cached(path, _context_ratio, size=262144,
                                  retention_days=LOOKBACK_DAYS, reader_key="codex-context")


def _alive() -> bool:
    try:
        return process_name_exists({"codex.exe"})
    except Exception:
        return False


_config_cache: tuple[float, tuple[str, str]] = (0.0, ("", ""))


def _config_model() -> tuple[str, str]:
    global _config_cache
    try:
        mtime = os.path.getmtime(CONFIG_TOML)
        if mtime == _config_cache[0]:
            return _config_cache[1]
        text = open(CONFIG_TOML, encoding="utf-8").read()
        m = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.M)
        e = re.search(r'^\s*model_reasoning_effort\s*=\s*"([^"]+)"', text, re.M)
        res = (m.group(1) if m else "", e.group(1) if e else "")
        _config_cache = (mtime, res)
        return res
    except OSError:
        return "", ""


def current_model() -> str:
    """최근 스레드 또는 config.toml 의 모델과 effort (예: 'GPT-5.6-Luna·M')."""
    model, effort = "", ""
    try:
        st = _db(STATE_DB)
        try:
            row = st.execute(
                "SELECT model, reasoning_effort FROM threads"
                " WHERE archived = 0 AND COALESCE(thread_source, '') != 'subagent'"
                " ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if row:
                model, effort = row[0] or "", row[1] or ""
        finally:
            st.close()
    except sqlite3.Error:
        pass
    if not model:
        model, effort = _config_model()
    elif not effort:
        _, effort = _config_model()
    return format_model_effort(model, effort)


def sessions() -> list[AgentSession]:
    global _sessions_cache, _sessions_cache_marker, _sessions_cache_at
    alive = _alive()
    now = time.time()
    checked_at = time.monotonic()
    try:
        state_marker = _db_marker(STATE_DB)
        history_marker = _db_marker(HISTORY_DB)
    except OSError:
        return _sessions_cache
    if state_marker[0] is None or history_marker[0] is None:
        _sessions_cache_marker = None
        _sessions_cache = []
        return _sessions_cache
    marker = (alive, state_marker, history_marker)
    if marker == _sessions_cache_marker and checked_at - _sessions_cache_at < _DB_CACHE_SEC:
        return _sessions_cache
    out = []
    try:
        with closing(_db(STATE_DB)) as st, closing(_db(HISTORY_DB)) as hi:
            threads = st.execute(
                "SELECT id, cwd, updated_at, rollout_path, model, git_branch, name FROM threads WHERE archived = 0 AND updated_at > ?"
                " AND COALESCE(thread_source, '') != 'subagent'",
                (int(now - LOOKBACK_SEC),)).fetchall()
            # 앱의 읽음 표시: first_unread_turn 이 NULL 이면 앱에서 다 읽은 스레드
            # 영수증이 없거나 NULL이면 Codex가 미읽음으로 표시하지 않는 상태다.
            # first_unread_turn 값이 있는 스레드만 실제 미읽음 완료로 남긴다.
            unread = {r[0] for r in st.execute(
                "SELECT thread_id FROM thread_read_receipts WHERE first_unread_turn IS NOT NULL")}
            for tid, cwd, updated, rollout, model, branch, name in threads:
                turn = hi.execute(
                    "SELECT status, started_at, completed_at FROM thread_turns"
                    " WHERE thread_id = ? ORDER BY rollout_ordinal DESC LIMIT 1", (tid,)).fetchone()
                if not turn:
                    continue  # 턴이 한 번도 없음
                status, started, completed = turn
                if status == "inProgress" and alive and now - updated <= STALE_SEC:
                    state, ts = "running", float(started or updated)
                else:
                    state, ts = "done", float(completed or updated)
                out.append(AgentSession(
                    KEY, tid, project_name(cwd) if cwd else tid[:8], ts,
                    state=state, focus_url=f"codex://threads/{tid}",
                    title=name or "", cwd=cwd or "", model=(model or "").replace("gpt", "GPT"),
                    branch=branch or "", context=_context(rollout) if rollout else None,
                    seen=state == "done" and tid not in unread,
                ))
    except sqlite3.Error:
        return _sessions_cache
    _sessions_cache_marker = marker
    _sessions_cache = out
    _sessions_cache_at = checked_at
    return out


# ---- 한도 / 사용량 ----

@dataclass
class CodexUsage:
    today_tokens: int = 0
    week_tokens: int = 0
    primary: Window = field(default_factory=Window)
    secondary: Window = field(default_factory=Window)
    primary_window_min: int | None = None
    credits: str | None = None
    updated: datetime | None = None

    @property
    def limits(self) -> list[Limit]:
        m = self.primary_window_min
        return [Limit(f"{m or 300}분", self.primary, (m or 300) / 60,
                      short="5H" if m in (None, 300) else f"{m}분"),
                Limit("주간", self.secondary, 168)]


def _parse_log_line(line: str) -> list[tuple]:
    if '"token_count"' not in line:
        return []
    try:
        d = json.loads(line)
    except ValueError:
        return []
    p = d.get("payload") or {}
    if p.get("type") != "token_count":
        return []
    info = p.get("info") or {}
    last = (info.get("last_token_usage") or {}).get("total_tokens", 0) or 0
    return [(parse_ts(d["timestamp"]), last, p.get("rate_limits"))]


def from_logs(now: datetime | None = None) -> CodexUsage:
    now = now or datetime.now(timezone.utc)
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)
    c = CodexUsage()
    latest_rl: tuple[datetime, dict] | None = None
    for f in recent_files(LOG_GLOB):
        for ts, tokens, rl in incremental_jsonl(f, _parse_log_line, "codex-usage"):
            if ts >= week_start:
                c.week_tokens += tokens
            if ts >= local_midnight:
                c.today_tokens += tokens
            if rl and (latest_rl is None or ts > latest_rl[0]):
                latest_rl = (ts, rl)
    if latest_rl:
        ts, rl = latest_rl
        c.updated = ts
        c.primary = window(rl.get("primary"), "used_percent", "resets_at")
        c.secondary = window(rl.get("secondary"), "used_percent", "resets_at")
        c.primary_window_min = (rl.get("primary") or {}).get("window_minutes")
        credits = rl.get("credits") or {}
        if credits.get("unlimited"):
            c.credits = "무제한"
        elif credits.get("balance") is not None:
            c.credits = str(credits["balance"])
    return c


def live() -> CodexUsage | None:
    """ChatGPT 백엔드에서 Codex 한도를 실시간 조회."""
    try:
        tokens = json.load(open(f"{HOME}/.codex/auth.json"))["tokens"]
        d = http_json(
            "https://chatgpt.com/backend-api/wham/usage",
            {
                "Authorization": f"Bearer {tokens['access_token']}",
                "ChatGPT-Account-Id": tokens.get("account_id", ""),
                "User-Agent": "codex-cli",
                "Accept": "application/json",
            },
            timeout=8,
        )
    except Exception:
        return None

    def win(w: dict | None) -> tuple[Window, int | None]:
        if not w:
            return Window(), None
        reset = w.get("reset_at")
        return (
            Window(float(w["used_percent"]), datetime.fromtimestamp(reset, timezone.utc) if reset else None),
            (w.get("limit_window_seconds") or 0) // 60 or None,
        )

    rl = d.get("rate_limit") or {}
    c = CodexUsage()
    c.primary, c.primary_window_min = win(rl.get("primary_window"))
    c.secondary, _ = win(rl.get("secondary_window"))
    c.updated = datetime.now(timezone.utc)
    credits = d.get("credits") or {}
    c.credits = "무제한" if credits.get("unlimited") else credits.get("balance")
    return c


def _usagebar_live() -> CodexUsage | None:
    """설치된 Agent Usage 수집 결과를 우선 사용한다."""
    if not os.path.isfile(USAGEBAR):
        return None
    try:
        flags = 0x08000000 if os.name == "nt" else 0
        raw = subprocess.check_output(
            [USAGEBAR, "--config-dir", os.path.join(HOME, ".config", "agent-usage"),
             "collect", "--format", "v1", "--quotas-only", "--all", "--panes", "[]"],
            timeout=5, stderr=subprocess.DEVNULL, creationflags=flags)
        report = json.loads(raw)
        provider = next((p for p in report.get("providers", [])
                         if p.get("family") == "codex" and p.get("status") == "ok"), None)
        windows = (provider or {}).get("windows") or []
        if len(windows) < 2:
            return None
        c = CodexUsage()
        for attr, item in (("primary", windows[0]), ("secondary", windows[1])):
            percent = item.get("usedPercentage")
            reset = item.get("resetsAt")
            setattr(c, attr, Window(
                float(percent) if percent is not None else None,
                datetime.fromtimestamp(reset, timezone.utc) if reset else None,
            ))
        c.primary_window_min = windows[0].get("windowMinutes")
        c.updated = datetime.fromtimestamp(report["generatedAtMs"] / 1000, timezone.utc)
        return c
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def usage() -> CodexUsage:
    return _usagebar_live() or live() or from_logs()
