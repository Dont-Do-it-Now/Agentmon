"""Herdr 연결.

herdr-app이 실행 중이고 세션이 herdr 터미널 안에서 돌고 있으면
- 누를 때 그 터미널로 화면을 옮기고 (dashboard.py의 _focus → activate)
- 읽음 여부를 herdr 터미널 상태로 판정한다 (list_sessions → statuses).
herdr에 없는 세션이면 아무것도 하지 않는다 → 기존 앱 딥링크 / 앱 읽음 표시.

- 터미널 목록: hc ls (status, turn), hc get (foreground pid, title, labels)
- 읽음: status 가 done 이고 labels["herdr.seen"] < turn 이면 안 봄 (herdr 화면의 done),
  herdr.seen >= turn 이면 봄 (herdr 화면의 idle)
- 이동: herdr-app do agent.focus --terminal <주소>
"""

from __future__ import annotations

import json
import os
import subprocess
import time

from .base import AgentSession, process_name_exists

APP_TITLE = "Herdr"
_LOCAL = os.environ.get("LOCALAPPDATA", "")
_APP = os.path.join(_LOCAL, "Programs", "herdr-app", "herdr-app.exe")
_HC = os.path.join(_LOCAL, "Programs", "herdr-core", "hc.exe")
_NO_WINDOW = 0x08000000

# agentmon KEY → herdr의 agent 이름
_AGENT_TYPE = {"claude": "claude-code", "codex": "codex", "agy": "antigravity"}

_LS_TTL = 2    # 터미널 목록·상태 캐시 (세션 갱신 주기 2초)
_GET_TTL = 10  # 터미널 상세(pid·제목) 캐시
_ls_cache: tuple[float, list[dict]] = (0.0, [])
_get_cache: dict[str, tuple[float, dict]] = {}


class _CoreNotRunning(RuntimeError):
    pass


def _core_alive() -> bool:
    try:
        return process_name_exists({"herdr-core.exe"})
    except Exception:
        return False


def alive() -> bool:
    """herdr-app 과 herdr-core 가 모두 실행 중일 때만 True.

    herdr-core 가 떠 있지 않을 때 hc.exe 를 호출하면 hc 가 core 를
    agentmon 의 권한/세션으로 자동 실행시켜 Named Pipe 접근 거부(OS Error 5)를 유발한다.
    """
    try:
        return process_name_exists({"herdr-app.exe"}) and _core_alive()
    except Exception:
        return False


def _hc(*args: str) -> dict:
    if not _core_alive():
        raise _CoreNotRunning("herdr-core.exe is not running")
    return json.loads(subprocess.check_output(
        [_HC, *args, "--json"], timeout=5, stderr=subprocess.DEVNULL,
        creationflags=_NO_WINDOW))


def _norm(path: str) -> str:
    path = path.removeprefix("\\\\?\\")
    return os.path.normcase(os.path.normpath(path)) if path else ""


def _terminals() -> list[dict]:
    """Herdr 터미널: address, agent, cwd, status, pid, title, state."""
    global _ls_cache
    now = time.time()
    if now - _ls_cache[0] < _LS_TTL:
        return _ls_cache[1]
    out = []
    for t in _hc("ls", "--all").get("terminals", []):
        if t.get("agent") not in (*_AGENT_TYPE.values(), "powershell.exe"):
            continue
        hit = _get_cache.get(t["address"])
        # done 상태에서는 labels["herdr.seen"] 이 바뀔 수 있으므로 즉시 다시 조회해
        # 사용자가 Herdr에서 확인한 직후 덱에서도 바로 사라지게 한다.
        need_get = not hit or (
            t.get("state") != "finished"
            and (t.get("status") == "done" or now - hit[0] > _GET_TTL)
        )
        if need_get:
            hit = _get_cache[t["address"]] = (now, _hc("get", t["address"]))
        d = hit[1]
        seen = int((d.get("labels") or {}).get("herdr.seen", -1))
        if t.get("status") == "done":
            status = "unread" if seen < (t.get("turn") or 0) else "read"
        else:
            status = t.get("status") or ""
        fg = d.get("foreground") or {}
        out.append({**t, "cwd": fg.get("cwd") or t.get("cwd") or "",
                    "status": status, "pid": fg.get("pid"),
                    "title": d.get("title") or ""})
    # Prune details for terminals no longer reported by a successful listing.
    active_addresses = {terminal["address"] for terminal in out}
    for address in _get_cache.keys() - active_addresses:
        del _get_cache[address]
    _ls_cache = (time.time(), out)
    return out


def _match(s: AgentSession, terms: list[dict], strict: bool) -> dict | None:
    """pid → 터미널 제목(Codex는 스레드 이름이 들어감) → 작업 폴더 순.
    strict 면 같은 폴더 터미널이 여럿일 때 폴더로는 고르지 않는다."""
    agent = _AGENT_TYPE.get(s.agent)
    cands = [t for t in terms if t["agent"] == agent]
    if s.agent == "codex":
        cands += [t for t in terms if t["agent"] == "powershell.exe"]
    if s.pid:
        for t in cands:
            if t["pid"] == s.pid:
                return t
    if s.title:
        for t in cands:
            if s.title in t["title"]:
                return t
    if s.cwd:
        same = [t for t in cands if _norm(t.get("cwd", "")) == _norm(s.cwd)]
        if same and (len(same) == 1 or not strict):
            return same[0]
    return None


def statuses(sessions: list[AgentSession]) -> dict[str, str] | None:
    """세션 key → herdr 터미널 status. herdr 밖 세션은 빠진다.
    한 터미널에는 가장 최근 세션 하나만 붙인다 (같은 폴더의 예전 세션이 되살아나지 않게)."""
    if not alive() or not os.path.isfile(_HC):
        return None
    try:
        terms = _terminals()
    except _CoreNotRunning:
        return None
    except Exception as e:
        print(f"herdr status error: {e}", flush=True)
        return None
    out: dict[str, str] = {}
    used: set[str] = set()
    for s in sorted(sessions, key=lambda s: -s.mtime):
        # 최신 세션부터 처리하고 address를 used로 막으므로, 같은 폴더의
        # 현재 idle 세션도 폴더 기준으로 연결할 수 있다.
        available = [t for t in terms if t["address"] not in used]
        t = _match(s, available, strict=False)
        if t:
            used.add(t["address"])
            if not s.title and t.get("title"):
                s.title = t["title"]
            out[s.key] = "closed" if t.get("state") == "finished" else t.get("status") or ""
    return out


def activate(s: AgentSession) -> bool:
    """herdr 안의 세션이면 그 터미널로 이동하고 True."""
    if s.agent not in _AGENT_TYPE or not alive() or not os.path.isfile(_HC):
        return False
    try:
        terms = [t for t in _terminals() if t.get("state") != "finished"]
        t = _match(s, terms, strict=True)
        if not t:
            return False
        subprocess.run([_APP, "do", "agent.focus", "--terminal", t["address"]],
                       timeout=5, capture_output=True, check=True, creationflags=_NO_WINDOW)
    except _CoreNotRunning:
        return False
    except Exception as e:
        print(f"herdr focus error: {e}", flush=True)
        return False
    subprocess.Popen(
        ["powershell", "-WindowStyle", "Hidden", "-Command",
         "Add-Type -AssemblyName Microsoft.VisualBasic; "
         f"[Microsoft.VisualBasic.Interaction]::AppActivate('{APP_TITLE}')"],
        creationflags=_NO_WINDOW,
    )
    return True
