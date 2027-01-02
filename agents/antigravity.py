"""Antigravity.

Antigravity 가 ~/.gemini/antigravity/daemon/hub_<port>.json 에 남기는 포트·CSRF 토큰으로
127.0.0.1 의 language server 를 호출한다. 외부 전송 없음.

- 세션: GetAllCascadeTrajectories(데스크톱) / conversation_summaries.db(CLI)
- 한도: GetUserStatus / RetrieveUserQuotaSummary (데스크톱 꺼짐 시 `agy usage --json` CLI 폴백)
- 포커스: antigravity:// 딥링크로 창을 앞으로, 로컬 디버그 포트(CDP)로 대화 이동 (CLI는 herdr)
"""

from __future__ import annotations

import glob
import json
import math
import os
import platform
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

from .base import (HOME, AgentSession, Limit, Window, display_used_percent, format_model_effort, iso, project_name,
                   process_exists, process_name_exists, split_model_effort, window)
from .watch import WATCH

KEY = "agy"
LABEL = "Antigravity"
SHORT = "AGY"
COLOR = "#4285f4"
BG = "#0a0f1e"
APP_TITLE = "Antigravity"

_HUB_GLOB = f"{HOME}/.gemini/antigravity/daemon/hub_*.json"
_ACTIVITY_GLOBS = (
    f"{HOME}/.gemini/antigravity/conversations/*.db",
    f"{HOME}/.gemini/antigravity/brain/*/.system_generated/tasks/*.log",
    f"{HOME}/.gemini/antigravity-cli/conversations/*.db",
    f"{HOME}/.gemini/antigravity-cli/log/*.lock",
    f"{HOME}/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl",
)
_SERVICE = "exa.language_server_pb.LanguageServerService"
_DEVTOOLS_PORT = f"{HOME}/AppData/Roaming/Antigravity/DevToolsActivePort"
_CLI_FALLBACK_WIN = f"{HOME}/AppData/Local/agy/bin/agy.exe"
_CLI_DB = f"{HOME}/.gemini/antigravity-cli/conversation_summaries.db"
_CLI_BRAIN = f"{HOME}/.gemini/antigravity-cli/brain"
_CLI_SETTINGS = f"{HOME}/.gemini/antigravity-cli/settings.json"
_CLI_LOOKBACK_SEC = 86400
_CLI_STALE_SEC = 1800
_USAGE_TTL = 300
_USAGE_FAIL_TTL = 30
_usage_cache: tuple[float, AgyUsage | None] | None = None
_usage_cache_ttl: float = _USAGE_TTL


def refresh() -> None:
    global _usage_cache
    _usage_cache = None


# ---- language server ----

# 접속 거부된 포트 → 거부된 시각. Windows 는 거부까지 2초가 걸리고, 죽은 hub 파일의 pid 가
# 다른 프로세스에 재사용되면 살아 있는 것처럼 보여 매번 2초를 버린다.
_dead_ports: dict[int, float] = {}
_DEAD_PORT_SEC = 300


def _hub() -> dict | None:
    for f in sorted(glob.glob(_HUB_GLOB), key=os.path.getmtime, reverse=True):
        try:
            h = json.load(open(f, encoding="utf-8"))
            refused = _dead_ports.get(h["httpPort"])
            if refused is not None and time.monotonic() - refused < _DEAD_PORT_SEC:
                continue
            if process_exists(int(h["pid"])):
                return h
        except (OSError, ValueError, KeyError):
            continue
    return None


def ls_call(method: str, body: dict | None = None, timeout: float = 4) -> dict | None:
    """language server RPC 호출. Antigravity 가 꺼져 있거나 실패하면 None."""
    h = _hub()
    if not h:
        return None
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{h['httpPort']}/{_SERVICE}/{method}",
            data=json.dumps(body or {}).encode(),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "X-Codeium-Csrf-Token": h["csrfToken"],
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            _dead_ports[h["httpPort"]] = time.monotonic()
        return None


def activity_mtime() -> float:
    """GUI/CLI 구분 없이 최근 Antigravity 대화·작업 로그의 시각."""
    paths = (f for pattern in _ACTIVITY_GLOBS for f in glob.glob(pattern))
    return max((os.path.getmtime(f) for f in paths), default=0.0)


# ---- 세션 ----

_meta_cache: dict[str, tuple[int, tuple[str, float | None]]] = {}
_gui_model_cache: tuple[float, str, str] = (0.0, "", "")
_cli_settings_cache: tuple[float, tuple[str, str]] = (0.0, ("", ""))
_sessions_cache: tuple[float, list[AgentSession]] = (0.0, [])
META_LOOKBACK_SEC = 86400  # 이보다 오래된 대화는 모델·컨텍스트를 조회하지 않는다


def _find(o, key: str):
    """중첩 dict/list 에서 key 의 첫 값."""
    if isinstance(o, dict):
        if key in o:
            return o[key]
        o = o.values()
    if isinstance(o, (list, type({}.values()))):
        for v in o:
            r = _find(v, key)
            if r is not None:
                return r
    return None


def _meta(cid: str, steps: int) -> tuple[str, float | None]:
    """(모델 이름, 컨텍스트 사용률) — 마지막 생성 메타데이터. 응답이 커서 step 수가 바뀔 때만 조회."""
    hit = _meta_cache.get(cid)
    if hit and hit[0] == steps:
        return hit[1]
    d = ls_call("GetCascadeTrajectoryGeneratorMetadata", {"cascadeId": cid}, timeout=10)
    gm = (d or {}).get("generatorMetadata") or []
    result: tuple[str, float | None] = hit[1] if hit else ("", None)
    if gm:
        last = gm[-1]
        cw = _find(last, "contextWindowMetadata") or {}
        used, limit = cw.get("estimatedTokensUsed"), cw.get("maxContextTokens")
        name = _find(last, "modelDisplayName") or ""
        m_name, m_eff = split_model_effort(name)
        if m_name:
            global _gui_model_cache
            _gui_model_cache = (time.time(), m_name, m_eff)
        result = (m_name, min(1.0, int(used) / int(limit)) if used and limit else None)
    _meta_cache[cid] = (steps, result)
    return result


def _cli_alive() -> bool:
    try:
        return process_name_exists({"agy.exe", "agy"})
    except Exception:
        return False


def _uri_to_path(uri: str) -> str:
    if not uri:
        return ""
    parsed = urlparse(uri)
    path = unquote(parsed.path) if parsed.scheme == "file" else unquote(uri)
    if platform.system() == "Windows" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return path


def _cli_model_name(mid: str) -> str:
    if not mid:
        return ""
    parts = [p for p in mid.split("-") if p not in ("none", "low", "medium", "high", "xhigh", "max")]
    return " ".join(p.title() for p in parts[:3])


def _cli_context_metadata(lines: list[str]) -> tuple[str, float | None]:
    """Latest valid local MODEL measurement; malformed usage cannot mask it."""
    token_fields = ("input_tokens", "cache_read_tokens")
    fallback: tuple[str, float | None] = ("", None)
    for line in reversed(lines):
        if '"MODEL"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("source") != "MODEL":
            continue
        mid = record.get("model")
        if mid is None:
            mid = ""
        if not isinstance(mid, str):
            continue
        if not fallback[0]:
            fallback = (_cli_model_name(mid), None)
        if not any(key in record for key in token_fields):
            continue
        counts = [record.get(key, 0) for key in token_fields]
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
        # Preserve the existing model-capacity heuristic; do not infer
        # a measured context from absent or malformed token fields.
        limit = 200_000 if "claude" in mid.lower() and used <= 200_000 else 1_000_000
        return _cli_model_name(mid), 1.0 if used >= limit else used / limit
    return fallback


def _cli_context(cid: str) -> tuple[str, float | None]:
    path = f"{_CLI_BRAIN}/{cid}/.system_generated/logs/transcript.jsonl"
    return WATCH.read_tail_cached(path, _cli_context_metadata, size=262144,
                                  retention_days=1, reader_key="agy-cli-context") or ("", None)


def _cli_sessions() -> list[AgentSession]:
    if not os.path.isfile(_CLI_DB):
        return []
    now = time.time()
    alive = _cli_alive()
    out: list[AgentSession] = []
    try:
        conn = sqlite3.connect(f"file:{_CLI_DB}?mode=ro", uri=True, timeout=2)
        try:
            rows = conn.execute(
                "SELECT conversation_id, title, status, not_fully_idle, last_modified_time, workspace_uris"
                " FROM conversation_summaries"
                " WHERE killed = 0 AND COALESCE(parent_conversation_id, '') = ''"
                " ORDER BY last_modified_time DESC LIMIT 30"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []

    seen_cwds: set[str] = set()
    for cid, title, status, not_fully_idle, last_mod, uris_raw in rows:
        if not isinstance(cid, str) or not cid:
            continue
        mod = iso(last_mod)
        if not mod or now - mod > _CLI_LOOKBACK_SEC:
            continue
        # SQLite's dynamic types can contain malformed summary fields. A
        # broken row or workspace URI must not discard the other local rows.
        title = title if isinstance(title, str) else ""
        status = status if isinstance(status, str) else ""
        cwd = ""
        try:
            uris = json.loads(uris_raw or "[]")
        except (ValueError, TypeError, RecursionError):
            uris = []
        if isinstance(uris, list):
            for uri in uris:
                if not isinstance(uri, str) or not uri:
                    continue
                try:
                    cwd = _uri_to_path(uri)
                except (ValueError, UnicodeError):
                    continue
                if cwd:
                    break
        active_flag = type(not_fully_idle) in (int, bool) and bool(not_fully_idle)
        if "WAITING" in status:
            state = "needs_input"
        elif (status == "CASCADE_RUN_STATUS_RUNNING" or active_flag) and alive and now - mod <= _CLI_STALE_SEC:
            state = "running"
        else:
            state = "done"
        cwd_key = os.path.normcase(os.path.normpath(cwd)) if cwd else ""
        # 같은 폴더에서 새 대화가 이미 시작된 이전 대화는 이미 확인한 것으로 본다
        superseded = bool(cwd_key and cwd_key in seen_cwds)
        if cwd_key:
            seen_cwds.add(cwd_key)
        model, ctx = _cli_context(cid) if now - mod < META_LOOKBACK_SEC else ("", None)
        out.append(AgentSession(
            KEY, cid, project_name(cwd) if cwd else ((title or "")[:14] or "AGY"), mod,
            state=state,
            title=title or "",
            model=model, context=ctx,
            cwd=cwd,
            seen=superseded,
        ))
    return out


def _cli_model_setting() -> tuple[float, str, str]:
    global _cli_settings_cache
    try:
        mtime = os.path.getmtime(_CLI_SETTINGS)
        if mtime != _cli_settings_cache[0]:
            d = json.load(open(_CLI_SETTINGS, encoding="utf-8"))
            _cli_settings_cache = (mtime, split_model_effort(d.get("model") or ""))
        return _cli_settings_cache[0], *_cli_settings_cache[1]
    except (OSError, ValueError, TypeError):
        return 0.0, "", ""


def current_model() -> str:
    """현재 설정된 모델과 effort (예: 'Gem4-Hydro·M')."""
    cli_mtime, cli_m, cli_e = _cli_model_setting()
    gui_ts, gui_m, gui_e = _gui_model_cache
    if gui_m and gui_ts >= cli_mtime and _hub() is not None:
        return format_model_effort(gui_m, gui_e)
    if cli_m:
        return format_model_effort(cli_m, cli_e)
    if gui_m:
        return format_model_effort(gui_m, gui_e)
    return ""


def sessions() -> list[AgentSession]:
    global _sessions_cache
    if time.monotonic() - _sessions_cache[0] < 2:
        return _sessions_cache[1]
    by_id: dict[str, AgentSession] = {}
    for s in _cli_sessions():
        by_id[s.session_id] = s

    d = ls_call("GetAllCascadeTrajectories")
    if d:
        for cid, v in (d.get("trajectorySummaries") or {}).items():
            try:
                mod = iso(v.get("lastModifiedTime"))
                running = v.get("status") == "CASCADE_RUN_STATUS_RUNNING"
                viewed = iso((v.get("annotations") or {}).get("lastUserViewTime"))
                ws = v.get("workspaces") or []
                uri = ws[0].get("workspaceFolderAbsoluteUri", "") if ws else ""
                cwd = _uri_to_path(uri)
                title = v.get("summary") or ""
                pid = (v.get("trajectoryMetadata") or {}).get("projectId") or "outside-of-project"
                model, ctx = (_meta(cid, v.get("stepCount") or 0)
                              if time.time() - mod < META_LOOKBACK_SEC else ("", None))
                by_id[cid] = AgentSession(
                    KEY, cid, project_name(cwd) if cwd else (title[:14] or "AGY"), mod,
                    state="running" if running else "done",
                    title=title,
                    model=model, context=ctx,
                    branch=(ws[0].get("branchName") or "") if ws else "",
                    cwd=cwd,
                    # 창 제목이 대화 제목이라 제목으로는 못 찾는다: 딥링크로 창을 앞으로 가져온다
                    focus_url="antigravity://focus",
                    nav=f"/c/{cid}?project={pid}",
                    seen=viewed >= mod,  # Antigravity 에서 이미 열어봄
                )
            except (AttributeError, TypeError):
                pass
    _sessions_cache = (time.monotonic(), list(by_id.values()))
    return _sessions_cache[1]


# ---- 포커스 ----

def _ws_send(ws_url: str, payload: str) -> None:
    """웹소켓으로 텍스트 프레임 하나를 보내고 응답 하나를 기다린다 (의존성 없는 최소 구현)."""
    import base64
    import socket
    import struct
    from urllib.parse import urlparse

    u = urlparse(ws_url)
    with socket.create_connection((u.hostname, u.port), timeout=3) as s:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\n"
                   f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                   "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        if b" 101 " not in s.recv(4096):
            raise OSError("websocket handshake failed")
        data, mask = payload.encode(), os.urandom(4)
        n = len(data)
        head = bytes([0x81, 0x80 | n]) if n < 126 else bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        s.recv(4096)  # 명령이 처리될 때까지 대기


def navigate(path: str) -> bool:
    """Antigravity 창을 앱 내부 경로(/c/<대화 id>)로 이동시킨다.

    Antigravity 가 항상 열어두는 로컬 디버그 포트(CDP)로 라우터 이동을 실행한다.
    """
    try:
        port = open(_DEVTOOLS_PORT).read().split()[0]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
            targets = json.loads(r.read())
        page = next(t for t in targets
                    if t.get("type") == "page" and t.get("url", "").startswith("https://127.0.0.1:"))
        js = (f"history.pushState({{}}, '', {json.dumps(path)});"
              "window.dispatchEvent(new PopStateEvent('popstate', {state: history.state}))")
        _ws_send(page["webSocketDebuggerUrl"],
                 json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": js}}))
        return True
    except Exception:
        return False


def focus(s: AgentSession) -> None:
    if s.nav:
        navigate(s.nav)


# ---- 한도 ----

@dataclass
class AgyUsage:
    """창별 한도. 모델군별 값과 호환용 집계 값을 함께 보관한다."""
    five_hour: Window = field(default_factory=Window)
    weekly: Window = field(default_factory=Window)
    gemini_five_hour: Window = field(default_factory=Window)
    gemini_weekly: Window = field(default_factory=Window)
    claude_five_hour: Window = field(default_factory=Window)
    claude_weekly: Window = field(default_factory=Window)
    login_required: bool = False
    note: str = ""

    @property
    def limits(self) -> list[Limit]:
        return [Limit("5H", self.five_hour, 5),
                Limit("주간", self.weekly, 168)]

    def deck_bars(self, show_used: bool) -> list[tuple]:
        """D200에서 agy 내부 Gemini/Claude quota를 한 줄씩 함께 표시한다."""
        rows = [("5H", self.gemini_five_hour, self.claude_five_hour),
                ("7D", self.gemini_weekly, self.claude_weekly)]
        bars = []
        for label, gemini, claude in rows:
            labels = []
            display_values = []
            for prefix, w in (("G", gemini), ("C", claude)):
                value = _display_percent(w, show_used)
                if value is not None:
                    labels.append(f"{prefix}{value:.0f}")
                    display_values.append(value)
            if not labels:
                continue
            ratio = (max(display_values) if show_used else min(display_values)) / 100
            bars.append((label, ratio, "#8aadf4", " ".join(labels)))
        return bars

    def deck_weekly_title(self, show_used: bool) -> str:
        """D200 한 칸 타일의 큰 7D 퍼센트 두 줄."""
        values = []
        for prefix, w in (("G", self.gemini_weekly), ("C", self.claude_weekly)):
            value = _display_percent(w, show_used)
            if value is not None:
                values.append(f"{prefix} {value:.0f}%")
        return "\n".join(values)


def _display_percent(w: Window, show_used: bool) -> float | None:
    """AGY 타일의 남음/사용 표시를 공통으로 변환한다."""
    value = display_used_percent(w)
    if value is None:
        return None
    return value if show_used else 100 - value


def _has_oauth_creds() -> bool:
    try:
        creds = json.load(open(f"{HOME}/.gemini/oauth_creds.json", encoding="utf-8"))
        return bool(creds.get("access_token") or creds.get("refresh_token"))
    except (OSError, ValueError, TypeError):
        return False


def _cli_bin() -> str | None:
    cmd = shutil.which("agy")
    if cmd:
        return cmd
    if platform.system() == "Windows" and os.path.isfile(_CLI_FALLBACK_WIN):
        return _CLI_FALLBACK_WIN
    return None


def _cli_quota() -> list[dict] | None:
    """Antigravity 데스크톱 앱이 꺼져 있을 때 `agy usage --json` 으로 한도를 조회한다."""
    cmd = _cli_bin()
    if not cmd:
        return None
    try:
        kwargs: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 25,
        }
        if platform.system() == "Windows":
            kwargs["creationflags"] = 0x08000000
        res = subprocess.run([cmd, "usage", "--json"], **kwargs)
        if res.returncode != 0 or not res.stdout.strip():
            print(f"{time.strftime('%H:%M:%S')} agy cli quota failed: rc={res.returncode}", flush=True)
            return None
        d = json.loads(res.stdout)
        command = d.get("command") or {}
        data = command.get("data") or command.get("response") or {}
        groups = data.get("groups")
        if not isinstance(groups, list):
            groups = (d.get("response") or {}).get("groups")
        if not isinstance(groups, list):
            print(f"{time.strftime('%H:%M:%S')} agy cli quota failed: no groups", flush=True)
            return None
        return groups
    except subprocess.TimeoutExpired:
        print(f"{time.strftime('%H:%M:%S')} agy cli quota timed out", flush=True)
        return None
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as e:
        print(f"{time.strftime('%H:%M:%S')} agy cli quota error: {type(e).__name__}", flush=True)
        return None


def _usage_from_groups(groups: list[dict]) -> AgyUsage:
    g = AgyUsage()
    for grp in groups:
        group_text = json.dumps(grp, ensure_ascii=False).lower()
        kind = "claude" if any(name in group_text for name in
                                ("claude", "sonnet", "opus", "3p")) else "gemini"
        for b in grp.get("buckets") or []:
            slot = {
                "5h": "five_hour", "5-hour": "five_hour", "five_hour": "five_hour",
                "fiveHour": "five_hour", "weekly": "weekly", "7d": "weekly",
            }.get(str(b.get("window") or "").strip())
            rem = b.get("remainingFraction")
            if rem is None:
                rem = b.get("remaining_fraction")
            if not slot or rem is None:
                continue
            reset = b.get("resetTime") or b.get("reset_time")
            w = window({"p": (1 - float(rem)) * 100, "r": reset}, "p", "r")
            model_slot = f"{kind}_{slot}"
            cur = getattr(g, model_slot)
            if cur.used_percent is None or w.used_percent > cur.used_percent:
                setattr(g, model_slot, w)
            aggregate = getattr(g, slot)
            if aggregate.used_percent is None or w.used_percent > aggregate.used_percent:
                setattr(g, slot, w)
    return g


def usage() -> AgyUsage | None:
    """RetrieveUserQuotaSummary(데스크톱) 또는 `agy usage --json`(CLI)의 5h / weekly 버킷."""
    global _usage_cache, _usage_cache_ttl
    now = time.monotonic()
    if _usage_cache is not None and now - _usage_cache[0] < _usage_cache_ttl:
        return _usage_cache[1]
    d = ls_call("RetrieveUserQuotaSummary", {"metadata": {"ideName": "antigravity",
                                                          "extensionName": "antigravity"}})
    groups = (d.get("response") or d).get("groups") if d else None
    used_cli = False
    if not groups:
        groups = _cli_quota()
        used_cli = True
    parsed = _usage_from_groups(groups) if groups else None
    if (not used_cli and groups
            and (not parsed or not any(l.window.used_percent is not None for l in parsed.limits))):
        cli_groups = _cli_quota()
        if cli_groups:
            groups = cli_groups
            parsed = _usage_from_groups(groups)
    if not groups or not parsed:
        if _hub() is not None:
            result = AgyUsage(note="한도 조회 실패")
        else:
            result = None if _has_oauth_creds() else AgyUsage(login_required=True)
        _usage_cache = (now, result)
        _usage_cache_ttl = _USAGE_FAIL_TTL
        return result
    if not any(l.window.used_percent is not None for l in parsed.limits):
        result = AgyUsage(note="한도 조회 실패")
        _usage_cache_ttl = _USAGE_FAIL_TTL
    else:
        result = parsed
        _usage_cache_ttl = _USAGE_TTL
    _usage_cache = (now, result)
    return result
