"""Claude Code (데스크톱 / CLI).

- 세션: ~/.claude/sessions/<pid>.json 의 status (busy / idle)
- 읽음: %APPDATA%/Claude/claude-code-sessions/*/*/<hostSessionId>.json 의 lastFocusedAt >= lastTurnEdgeAt
- 한도: Anthropic OAuth 사용량 API (실패 시 statusline 스냅샷 → ccusage 추정)
- 토큰: ~/.claude/projects/**/*.jsonl 의 assistant 메시지 usage
"""

from __future__ import annotations

import glob
import json
import math
import os
import platform
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .base import (HOME, LOOKBACK_DAYS, AgentSession, Limit, Window, format_model_effort, http_json,
                   incremental_jsonl, parse_ts, process_exists, project_name, recent_files,
                   window)
from .watch import WATCH

KEY = "claude"
LABEL = "Claude"
SHORT = "CLAUDE"
COLOR = "#d97757"
BG = "#1e1208"
APP_TITLE = "Claude"

_NPX = ["npx.cmd" if platform.system() == "Windows" else "npx"]
SESSION_GLOB = f"{HOME}/.claude/sessions/*.json"
LOG_GLOB = f"{HOME}/.claude/projects/**/*.jsonl"
STATUS_SNAPSHOT = f"{HOME}/.cache/d200/claude_status.json"
USAGE_CACHE = f"{HOME}/.cache/d200/claude_usage.json"
CRED = f"{HOME}/.claude/.credentials.json"
# 데스크톱 앱의 세션 메타: lastFocusedAt(앱에서 연 시각), lastTurnEdgeAt(턴 끝난 시각), ms 단위
APP_SESSIONS = os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions")
_sessions_cache: tuple[tuple, list[AgentSession]] = ((), [])
BLOCK = timedelta(hours=5)

_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # Claude Code 공개 OAuth client
_LIVE_TTL = 120  # 사용량 API 는 자주 부르면 429
_USAGE_CACHE_TTL = 130  # 재시작 직후 마지막 정상 한도를 즉시 표시 (live TTL+10s)
# True 면 만료된 토큰을 refresh token 으로 갱신하고 .credentials.json 에 덮어쓴다.
# Claude Code 자체 갱신과 겹치면 refresh token 이 무효가 되어 로그아웃될 수 있어 기본은 끈다.
# 꺼져 있으면 토큰이 만료된 동안 마지막 사용량을 그대로 보여주고, Claude Code 가 갱신하면 다시 조회한다.
TOKEN_REFRESH = False
_live_cache: tuple[float, tuple[Window, Window] | None] = (0.0, None)
_token_expired = False
_ccusage_cache: tuple[float, Window, Window, float | None] | None = None
_CCUSAGE_TTL = 300


def refresh() -> None:
    global _live_cache, _ccusage_cache
    _live_cache = (0.0, None)
    _ccusage_cache = None


# ---- 세션 ----

_path_cache: dict[str, str] = {}


def _model_name(mid: str) -> str:
    """claude-sonnet-5 → Sonnet-5.0, claude-opus-4-6 → Opus-4.6"""
    clean = mid.split("[")[0]
    parts = [p for p in clean.replace("claude-", "").split("-") if not (p.isdigit() and len(p) == 8)]
    if not parts:
        return ""
    name = parts[0].title()
    ver = ".".join(parts[1:])
    if ver and "." not in ver:
        ver += ".0"
    return f"{name}-{ver}" if ver else name


_SETTINGS = f"{HOME}/.claude/settings.json"
_settings_cache: tuple[float, dict] = (0.0, {})


def _read_settings() -> dict:
    global _settings_cache
    try:
        mtime = os.path.getmtime(_SETTINGS)
        if mtime == _settings_cache[0]:
            return _settings_cache[1]
        data = json.load(open(_SETTINGS, encoding="utf-8"))
        if isinstance(data, dict):
            _settings_cache = (mtime, data)
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {}


def current_model() -> str:
    """현재 설정된 모델과 effort (예: 'Sonnet 5·H')."""
    cfg = _read_settings()
    mid = cfg.get("model") or ""
    if not mid:
        return ""
    ms = cfg.get("modelSettings") or {}
    entry = ms.get(mid) or ms.get(mid.split("[")[0]) or {}
    effort = entry.get("effortLevel") or cfg.get("effortLevel") or ""
    return format_model_effort(_model_name(mid), effort)


def _context_metadata(lines: list[str]) -> tuple[str, str, float | None]:
    """Read the latest valid local assistant context measurement."""
    token_fields = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    for line in reversed(lines):
        if '"assistant"' not in line or '"usage"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        message = record.get("message") if isinstance(record, dict) else None
        if not isinstance(message, dict):
            continue
        kind = record.get("type")
        if kind != "assistant" and not (kind is None and message.get("role") == "assistant"):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict) or not any(key in usage for key in token_fields):
            continue
        counts = [usage.get(key, 0) for key in token_fields]
        if any(type(number) not in (int, float)
               or (isinstance(number, float) and not math.isfinite(number))
               or number < 0 for number in counts):
            continue
        try:
            used = sum(counts)
        except OverflowError:
            continue
        if isinstance(used, float) and not math.isfinite(used):
            continue
        model = message.get("model")
        mid = model if isinstance(model, str) else ""
        branch = record.get("gitBranch")
        branch = branch if isinstance(branch, str) else ""
        limit = 1_000_000 if "[1m]" in mid or used > 200_000 else 200_000
        ratio = 1.0 if used >= limit else used / limit
        return _model_name(mid), branch, ratio
    return "", "", None


def _context(sid: str) -> tuple[str, str, float | None]:
    """(모델, 브랜치, 컨텍스트 사용률) — 트랜스크립트 마지막 assistant 메시지 기준."""
    path = _path_cache.get(sid)
    if not path:
        hits = glob.glob(f"{HOME}/.claude/projects/*/{sid}.jsonl")
        if not hits:
            return "", "", None
        path = _path_cache[sid] = hits[0]
    return WATCH.read_tail_cached(path, _context_metadata, size=262144,
                                  retention_days=LOOKBACK_DAYS, reader_key="claude-context") or ("", "", None)


def _app_viewed(host: str) -> bool:
    """데스크톱 앱에서 마지막 턴이 끝난 뒤 그 세션을 열어봤는지 (lastFocusedAt >= lastTurnEdgeAt)."""
    if not host.startswith("local_"):
        return False
    for f in glob.glob(f"{APP_SESSIONS}/*/*/{host}.json"):
        try:
            d = json.load(open(f, encoding="utf-8"))
            return (d.get("lastFocusedAt") or 0) >= (d.get("lastTurnEdgeAt") or 0) > 0
        except (OSError, ValueError):
            pass
    return False


def sessions() -> list[AgentSession]:
    global _sessions_cache
    files = glob.glob(SESSION_GLOB)
    try:
        marker = tuple((f, os.stat(f).st_mtime_ns, os.stat(f).st_size) for f in files)
    except OSError:
        marker = tuple(files)
    if marker == _sessions_cache[0]:
        return _sessions_cache[1]
    out = []
    for f in files:
        try:
            d = json.load(open(f, encoding="utf-8"))
            if not d.get("cwd") or not process_exists(int(d["pid"])):
                continue
            started = (d.get("startedAt") or 0) / 1000
            ts = (d.get("statusUpdatedAt") or d.get("updatedAt") or d.get("startedAt") or 0) / 1000
            running = d.get("status") == "busy"
            host = d.get("hostSessionId") or ""
            sid = d.get("sessionId") or str(d["pid"])
            model, branch, ctx = _context(sid)
            out.append(AgentSession(
                KEY, sid, project_name(d["cwd"]), ts,
                model=model, branch=branch, context=ctx,
                state="running" if running else "done",
                title=d.get("name") or "",
                cwd=d["cwd"], pid=int(d["pid"]),
                focus_url=f"claude://code/continue?session={host}" if host.startswith("local_") else None,
                # 띄우기만 하고 아직 작업한 적 없는 세션은 알릴 게 없다
                seen=not running and (ts - started < 5 or _app_viewed(host)),
            ))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    _sessions_cache = (marker, out)
    return out


# ---- 한도 / 사용량 ----

@dataclass
class ClaudeUsage:
    today_tokens: int = 0
    today_output: int = 0
    today_cache_read: int = 0
    today_messages: int = 0
    today_sessions: int = 0
    week_tokens: int = 0
    block_tokens: int = 0
    block_end: datetime | None = None
    by_model: dict[str, int] = field(default_factory=dict)
    five_hour: Window = field(default_factory=Window)
    seven_day: Window = field(default_factory=Window)
    seven_day_cost: float | None = None
    token_expired: bool = False

    @property
    def limits(self) -> list[Limit]:
        cost = f"${self.seven_day_cost:.1f}" if self.seven_day_cost is not None else ""
        # 토큰이 만료돼 보여줄 값이 전혀 없을 때 빈칸 대신 상태를 표시한다 (alt 는 사용률이 없을 때만 쓰인다)
        expired = "토큰 만료" if self.token_expired else ""
        return [Limit("5H", self.five_hour, 5, alt=expired),
                Limit("주간", self.seven_day, 168, alt=cost or expired)]

    @property
    def note(self) -> str:
        return f"오늘 {self.today_messages}건" if self.today_messages else ""


class TokenExpired(RuntimeError):
    pass


def _token() -> str:
    """~/.claude/.credentials.json 의 access token. 만료됐으면 Claude Code 와 같은 방식으로 갱신해 저장."""
    cred = json.load(open(CRED, encoding="utf-8"))
    o = cred["claudeAiOauth"]
    if o.get("expiresAt", 0) / 1000 < time.time() + 60:
        if not TOKEN_REFRESH:
            raise TokenExpired("토큰 만료 (TOKEN_REFRESH 꺼짐, Claude Code 가 갱신하면 다시 조회)")
        d = http_json(
            "https://platform.claude.com/v1/oauth/token",
            {"Content-Type": "application/json"},
            {"grant_type": "refresh_token", "refresh_token": o["refreshToken"],
             "client_id": _CLIENT_ID},
        )
        o["accessToken"] = d["access_token"]
        o["refreshToken"] = d.get("refresh_token") or o["refreshToken"]
        o["expiresAt"] = int((time.time() + d.get("expires_in", 3600)) * 1000)
        tmp = CRED + ".agentmon.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cred, f)
        os.replace(tmp, CRED)
    return o["accessToken"]


def _load_usage_cache() -> tuple[float, tuple[Window, Window]] | None:
    try:
        with open(USAGE_CACHE, encoding="utf-8") as stream:
            d = json.load(stream)
        if not isinstance(d, dict):
            return None
        raw_saved = d.get("saved_at")
        if type(raw_saved) not in (int, float, str):
            return None
        saved = float(raw_saved)
        if not math.isfinite(saved) or saved < 0:
            return None
        rows = d.get("limits")
        if not isinstance(rows, list) or len(rows) != 2:
            return None
        # The writer deliberately stores null percentages and empty reset
        # strings. Read each known field independently, just as live metadata
        # is normalized, instead of losing both windows on one missing value.
        primary = window(rows[0], "used_percent", "resets_at")
        secondary = window(rows[1], "used_percent", "resets_at")
        if primary.used_percent is None and secondary.used_percent is None:
            return None
        return saved, (primary, secondary)
    except (OSError, ValueError, OverflowError, TypeError):
        return None


def _save_usage_cache(limits: tuple[Window, Window]) -> None:
    try:
        os.makedirs(os.path.dirname(USAGE_CACHE), exist_ok=True)
        with open(USAGE_CACHE, "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.time(), "limits": [
                {"used_percent": w.used_percent, "resets_at": w.resets_at.isoformat() if w.resets_at else ""}
                for w in limits
            ]}, f)
    except OSError:
        pass


def live() -> tuple[Window, Window] | None:
    """Anthropic OAuth 사용량 API 에서 (5시간, 주간) 한도를 조회. 실패 시 마지막 성공값."""
    global _live_cache, _token_expired
    at, last = _live_cache
    if time.time() - at < _LIVE_TTL:
        return last
    cached = _load_usage_cache()
    if cached:
        saved, limits = cached
        reset = limits[0].resets_at
        if time.time() - saved < _USAGE_CACHE_TTL and (reset is None or reset > datetime.now(timezone.utc)):
            _live_cache = (time.time(), limits)
            return limits
    try:
        d = http_json(
            "https://api.anthropic.com/api/oauth/usage",
            {"Authorization": f"Bearer {_token()}", "anthropic-beta": "oauth-2025-04-20"},
        )
        last = (window(d.get("five_hour"), "utilization", "resets_at"),
                window(d.get("seven_day"), "utilization", "resets_at"))
        _save_usage_cache(last)
        _token_expired = False
    except TokenExpired as e:
        # 만료 상태가 이어지는 동안 같은 로그를 반복하지 않는다
        if not _token_expired:
            print(f"{datetime.now():%H:%M:%S} claude usage: {e}", flush=True)
        _token_expired = True
        if cached:
            last = cached[1]
    except Exception as e:
        print(f"{datetime.now():%H:%M:%S} claude usage error: {type(e).__name__}", flush=True)
        if cached:
            last = cached[1]
    _live_cache = (time.time(), last)
    return last


def _parse_log_line(line: str) -> list[tuple]:
    if '"usage"' not in line:
        return []
    try:
        d = json.loads(line)
    except ValueError:
        return []
    m = d.get("message")
    if not isinstance(m, dict) or "usage" not in m or not d.get("timestamp"):
        return []
    u = m["usage"]
    key = f"{m.get('id')}:{d.get('requestId')}"
    return [(key, parse_ts(d["timestamp"]), m.get("model") or "?",
             u.get("input_tokens", 0) or 0,
             u.get("cache_creation_input_tokens", 0) or 0,
             u.get("cache_read_input_tokens", 0) or 0,
             u.get("output_tokens", 0) or 0, d.get("sessionId"))]


def _ccusage_fill(u: ClaudeUsage) -> None:
    """ccusage CLI로 Claude 5H / 7-day 사용률을 채운다."""
    global _ccusage_cache
    now = time.monotonic()
    if _ccusage_cache is not None and now - _ccusage_cache[0] < _CCUSAGE_TTL:
        _, five_hour, seven_day, seven_day_cost = _ccusage_cache
        if u.five_hour.used_percent is None:
            u.five_hour = five_hour
        if u.seven_day.used_percent is None and seven_day_cost is None:
            u.seven_day = seven_day
        if u.seven_day_cost is None:
            u.seven_day_cost = seven_day_cost
        return

    five_hour = u.five_hour
    seven_day = u.seven_day
    seven_day_cost = u.seven_day_cost
    import subprocess

    # ── 5H: ccusage claude blocks --json ──────────────────────────────
    if u.five_hour.used_percent is None:
        try:
            r = subprocess.run(
                _NPX + ["--yes", "ccusage", "claude", "blocks", "--json"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip():
                d = json.loads(r.stdout)
                blocks = d.get("blocks") or (d if isinstance(d, list) else [])
                active = next((b for b in blocks if b.get("isActive")), None)
                if active:
                    proj = active.get("projection") or {}
                    remaining_min = proj.get("remainingMinutes")
                    if remaining_min is not None:
                        used_pct = max(0.0, min(100.0, (1 - remaining_min / 300) * 100))
                        start = active.get("startTime")
                        reset_dt = parse_ts(start) + timedelta(hours=5) if start else None
                        five_hour = Window(used_pct, reset_dt)
        except Exception:
            pass

    # ── 7-day 비용: ccusage claude weekly --json (현재 주 totalCost) ────
    if u.seven_day.used_percent is None and u.seven_day_cost is None:
        try:
            r = subprocess.run(
                _NPX + ["--yes", "ccusage", "claude", "weekly", "--json"],
                capture_output=True, text=True, timeout=15,
            )
            if r.returncode == 0 and r.stdout.strip():
                d = json.loads(r.stdout)
                weekly = d.get("weekly", [])
                if weekly:
                    seven_day_cost = weekly[-1].get("totalCost")
        except Exception:
            pass

    _ccusage_cache = (now, five_hour, seven_day, seven_day_cost)
    if u.five_hour.used_percent is None:
        u.five_hour = five_hour
    if u.seven_day.used_percent is None and seven_day_cost is None:
        u.seven_day = seven_day
    if u.seven_day_cost is None:
        u.seven_day_cost = seven_day_cost


def usage(now: datetime | None = None) -> ClaudeUsage:
    now = now or datetime.now(timezone.utc)
    local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)

    seen: set[str] = set()
    recs = []
    for f in recent_files(LOG_GLOB):
        for r in incremental_jsonl(f, _parse_log_line, "claude-usage"):
            if r[0] in seen:
                continue
            seen.add(r[0])
            recs.append(r)
    recs.sort(key=lambda r: r[1])

    u = ClaudeUsage()
    sids: set[str] = set()
    block_start: datetime | None = None
    block_tokens = 0
    last_ts: datetime | None = None
    for _, ts, model, inp, cc, cr, outp, sid in recs:
        billable = inp + cc + outp
        if ts >= week_start:
            u.week_tokens += billable
        if ts >= local_midnight:
            u.today_tokens += billable
            u.today_output += outp
            u.today_cache_read += cr
            u.today_messages += 1
            u.by_model[model] = u.by_model.get(model, 0) + billable
            if sid:
                sids.add(sid)
        if block_start is None or ts - block_start >= BLOCK or (last_ts and ts - last_ts >= BLOCK):
            block_start = ts.replace(minute=0, second=0, microsecond=0)
            block_tokens = 0
        block_tokens += billable
        last_ts = ts
    u.today_sessions = len(sids)
    if block_start and now - block_start < BLOCK:
        u.block_tokens = block_tokens
        u.block_end = block_start + BLOCK

    try:
        snap = json.load(open(STATUS_SNAPSHOT))
        rl = snap.get("rate_limits") or {}
        u.five_hour = window(rl.get("five_hour"), "used_percentage", "resets_at")
        u.seven_day = window(rl.get("seven_day"), "used_percentage", "resets_at")
    except (OSError, ValueError):
        pass

    lv = live()
    if lv:
        u.five_hour, u.seven_day = lv
    u.token_expired = _token_expired

    # 실시간 조회도 스냅샷도 없을 때만 ccusage 로 추정 (5H 는 경과 시간 기준이라 부정확)
    if u.five_hour.used_percent is None or u.seven_day.used_percent is None:
        _ccusage_fill(u)

    return u
