"""에이전트 레지스트리와 세션 병합."""

from __future__ import annotations

import copy
import time

from . import antigravity, claude, codex, cursor
from . import herdr as _herdr
from .base import AgentModule, AgentSession, Limit, Window, until
from .metrics import METRICS

MODULES: tuple[AgentModule, ...] = (claude, codex, antigravity, cursor)
AGENTS = {m.KEY: m for m in MODULES}

AGENT_LABEL = {m.KEY: m.LABEL for m in MODULES}
AGENT_COLOR = {m.KEY: m.COLOR for m in MODULES}
AGENT_BG = {m.KEY: m.BG for m in MODULES}

LOOKBACK_SEC = 86400  # 이보다 오래된 세션은 무시
RECENT_SEC = 3600     # 확인한 완료 세션을 목록에 남겨두는 시간


def merge_sessions(found: list[AgentSession], acks: dict[str, float] | None = None,
                   baseline: float = 0.0, limit: int = 50, *,
                   limit_per_agent: bool = False) -> list[AgentSession]:
    """에이전트별 수집 결과를 화면용 세션 목록으로 합친다.

    필터 화면에서는 에이전트마다 같은 표시 한도를 확보한다.
    """
    acks = acks or {}
    now = time.time()
    # herdr 안의 세션은 herdr 의 읽음 표시를 따른다 (unread = herdr 화면의 done, read = idle)
    # _module_sessions 에 재사용되는 원본 객체를 덮어쓰지 않도록 복사해서 사용한다.
    items = [copy.copy(s) for s in found]
    herdr_status = _herdr.statuses(items)
    herdr_active = herdr_status is not None
    for s in items:
        acked = s.mtime <= acks.get(s.key, 0.0)
        st = herdr_status.get(s.key) if herdr_active else None
        if s.state == "done":
            if st == "error":
                s.state = "needs_input"
                s.seen = False
            elif st == "closed":
                s.seen = True
            elif st == "unread":
                s.seen = acked
            elif st == "idle":
                s.seen = True
            elif st in ("working", "running", "busy", "thinking"):
                # Herdr가 작업 중으로 보는 세션은 DB의 오래된 done 상태보다 우선한다.
                s.state = "running"
                s.seen = False
            elif st == "read" or acked or s.mtime <= baseline:
                s.seen = True
        elif herdr_active and st is not None:
            # DB가 running/needs_input 이어도 Herdr의 실제 상태를 우선한다.
            if st == "closed":
                s.state = "done"
                s.seen = True
            elif st in ("idle", "read"):
                s.state = "done"
                s.seen = True
            elif st == "unread":
                s.state = "done"
                s.seen = acked
            elif st == "error":
                s.state = "needs_input"
                s.seen = False

    out = []
    latest: dict[str, AgentSession] = {}  # 에이전트별 가장 최근 세션
    for s in items:
        if herdr_active and s.agent in ("claude", "codex", "agy") and s.key not in herdr_status:
            continue
        if s.agent not in latest or s.mtime > latest[s.agent].mtime:
            latest[s.agent] = s
        if now - s.mtime > LOOKBACK_SEC and not s.is_running:
            continue
        if s.is_running or s.needs_attention or s.is_waiting:
            out.append(s)
    shown = {s.agent for s in out}
    out += [s for a, s in latest.items() if a not in shown and not s.seen]
    out.sort(key=lambda s: (not s.is_running, not s.needs_attention, not s.is_waiting, -s.mtime))
    if not limit_per_agent:
        return out[:limit]
    # 전역 순서를 보존하되 한 에이전트가 다른 에이전트의 슬롯을 모두 차지하지 않게 한다.
    counts: dict[str, int] = {}
    bounded = []
    for s in out:
        if counts.get(s.agent, 0) < limit:
            bounded.append(s)
            counts[s.agent] = counts.get(s.agent, 0) + 1
    return bounded


def list_sessions(acks: dict[str, float] | None = None, baseline: float = 0.0,
                  limit: int = 50) -> list[AgentSession]:
    """동기 호환용 세션 수집 함수."""
    found: list[AgentSession] = []
    for m in MODULES:
        try:
            with METRICS.measure(f"sessions.{m.KEY}"):
                found += m.sessions()
        except Exception as e:
            print(f"{time.strftime('%H:%M:%S')} {m.KEY} session error: {e}", flush=True)
    return merge_sessions(found, acks, baseline, limit)
