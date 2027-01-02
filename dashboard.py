"""Claude Code / Codex / Gemini 에이전트 모니터링 대시보드 (Ulanzi D200).

버튼 배치 (넓은 패널은 항상 에이전트별 한도):
  0~8  : 세션 타일 (페이지당 9개)
  9    : → 다음 세션 페이지 (길게 누르면 에이전트 필터 순환)
  10~11: 고정 에이전트 2개의 한도 타일 (누르면 남은/사용 전환 + 한도 갱신)
  12   : AGY / Cursor 한도 타일 순환

실행: python dashboard.py
"""

from __future__ import annotations

import atexit
import ctypes
import faulthandler
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
import traceback

import psutil

from d200 import SMALL_BACKGROUND, WRITE_STALL_SEC, Button, D200, InputEvent
from agents import (AGENT_COLOR, AGENT_LABEL, AGENTS, MODULES, AgentSession, Limit,
                    Window, merge_sessions, until)
from agents import herdr as _herdr
from agents.base import LOOKBACK_DAYS, display_used_percent
from agents.metrics import METRICS
from panel import render_usage_panel_wide
from aquarium import Aquarium
from loading import PacmanLoading

BASE = os.path.dirname(os.path.abspath(__file__))
SESSION_SEC = 2   # 세션 상태 갱신 주기
ANIMATION_SEC = 0.2
BLINK_SEC = 1.0   # 미확인 완료 타일 깜박임 주기
USAGE_SEC = 60    # 한도 갱신 주기
MANUAL_USAGE_SEC = 10  # 연속 조작으로 조회가 반복되지 않게 하는 최소 간격
BRIGHTNESS = 80
SESSIONS_PER_PAGE = 9
MAX_VISIBLE_SESSIONS = 50
FILTER_HOLD_SEC = 0.7
NEXT_BUTTON = 9
LIMIT_BUTTONS = (10, 11, 12)
DYNAMIC_LIMIT_BUTTON = 12
# 확인 기록(acks)·처음 실행 시각(baseline). 재시작해도 미확인 알림이 사라지지 않게 저장한다.
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "state.json")
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "dashboard.log")
RUNTIME_PATH = os.path.join(os.path.dirname(LOG_PATH), "runtime.json")
ACK_KEEP_SEC = LOOKBACK_DAYS * 86400  # 확인한 세션 버전(mtime)을 수집 범위 동안 보존
_exit_reason = "정상 종료 경로 미확인"
_runtime_started_at = ""


def _log_event(message: str) -> None:
    """표준 출력과 파일에 종료 원인을 남긴다."""
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _log_process_exit() -> None:
    _log_event(f"프로세스 종료 기록: {_exit_reason}")
    _write_runtime("stopped", _exit_reason)


def _write_runtime(status: str, reason: str = "") -> None:
    try:
        os.makedirs(os.path.dirname(RUNTIME_PATH), exist_ok=True)
        row = {
            "pid": os.getpid(),
            "started_at": _runtime_started_at,
            "heartbeat_at": datetime.now().isoformat(timespec="seconds"),
            "status": status,
            "reason": reason,
        }
        with open(RUNTIME_PATH, "w", encoding="utf-8") as f:
            json.dump(row, f, ensure_ascii=False)
    except OSError:
        pass


def _start_runtime_log() -> None:
    global _runtime_started_at
    previous = None
    try:
        with open(RUNTIME_PATH, encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError, TypeError):
        pass
    if previous and previous.get("status") == "running":
        _log_event(
            f"이전 실행 비정상 종료 추정: pid={previous.get('pid')}, "
            f"heartbeat={previous.get('heartbeat_at')}"
        )
    _runtime_started_at = datetime.now().isoformat(timespec="seconds")
    _write_runtime("running")


def _log_thread_exception(args) -> None:
    _log_event(
        f"백그라운드 스레드 예외: {args.exc_type.__name__}: {args.exc_value}\n"
        + "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
    )


threading.excepthook = _log_thread_exception


def _state_timestamp(value: object) -> float | None:
    # JSON numbers and older numeric strings are supported. Booleans and
    # non-finite/negative values are not valid completion timestamps.
    if type(value) not in (int, float, str):
        return None
    try:
        stamp = float(value)
    except (ValueError, OverflowError):
        return None
    return stamp if math.isfinite(stamp) and stamp >= 0 else None


def _load_state() -> tuple[dict[str, float], float]:
    try:
        with open(STATE_PATH, encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError, TypeError, RecursionError):
        return {}, time.time()
    if not isinstance(data, dict):
        return {}, time.time()

    # A single malformed field must not discard unrelated valid local
    # completion markers or reset a known baseline.
    baseline = _state_timestamp(data.get("baseline"))
    acks: dict[str, float] = {}
    raw_acks = data.get("acks")
    if isinstance(raw_acks, dict):
        upper = math.inf
        for key, value in raw_acks.items():
            # Normally saved markers are already floats. Avoid conversion
            # and helper dispatch while still rejecting NaN and infinity.
            if type(value) is float:
                if 0 <= value < upper:
                    acks[key] = value
            else:
                stamp = _state_timestamp(value)
                if stamp is not None:
                    acks[key] = stamp
    return acks, time.time() if baseline is None else baseline


def _save_state(acks: dict[str, float], baseline: float) -> None:
    now = time.time()
    acks = {k: v for k, v in acks.items() if now - v < ACK_KEEP_SEC}
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"acks": acks, "baseline": baseline}, f)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        print(f"{datetime.now():%H:%M:%S} state save error: {e}", flush=True)


def _idle_sec() -> int:
    """마지막 키보드·마우스 입력 뒤 지난 시간 (Windows 가 아니면 -1)."""
    if os.name != "nt":
        return -1

    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint), ("tick", ctypes.c_uint)]

    info = LastInput(ctypes.sizeof(LastInput))
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return -1
    return ((ctypes.windll.kernel32.GetTickCount() - info.tick) & 0xFFFFFFFF) // 1000


# ---- 데이터 수집 ----

def _focus(s: AgentSession) -> None:
    """세션이 속한 앱을 앞으로 가져오고, 가능하면 해당 세션을 연다."""
    if _herdr.activate(s):
        return
    mod = AGENTS[s.agent]
    if s.focus_url:
        try:
            os.startfile(s.focus_url)  # 에이전트 딥링크
        except OSError:
            pass
    if hasattr(mod, "focus"):
        mod.focus(s)  # 에이전트별 추가 동작 (예: Antigravity 대화 이동)
        return
    subprocess.Popen(
        ["powershell", "-WindowStyle", "Hidden", "-Command",
         "Add-Type -AssemblyName Microsoft.VisualBasic; "
         f"[Microsoft.VisualBasic.Interaction]::AppActivate('{mod.APP_TITLE}')"],
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )


def _limits(u) -> list:
    """사용률이 있거나, 대체 텍스트(alt)가 있는 한도만."""
    return [l for l in (u.limits if u else []) if display_used_percent(l.window) is not None or l.alt]


def _agent_model(mod) -> str:
    fn = getattr(mod, "current_model", None)
    if not fn:
        return ""
    try:
        return fn() or ""
    except Exception:
        return ""


def _llm_tile(name: str, color: str, bg: str,
              bars: list[tuple], sub: str = "", agent: str = "", show_used: bool = False,
              main: float | None = None) -> Button:
    # bars 의 비율은 표시 모드(남은/사용)에 맞춰 이미 변환돼 있다.
    # 큰 숫자는 main(가장 긴 창 = 주간), 모르면 가장 빠듯한 창
    valid = [b[1] for b in bars if b[1] is not None]
    if main is None and valid:
        main = max(valid) if show_used else min(valid)
    title = f"{main * 100:.0f}%" if main is not None else ""
    return Button(
        header=f"{name} {'사용' if show_used else '남음'}", title=title,
        bars=bars if bars else None,
        sub=sub,
        bg=bg, fg="#ffffff", accent=color,
        agent=agent,
    )


# ---- 세션 타일 ----

@lru_cache(maxsize=128)
def _mix(hex_color: str, other: str, t: float) -> str:
    """두 색을 t(0~1) 비율로 섞는다."""
    a = [int(hex_color[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(other[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def _session_button(s: AgentSession, blink_on: bool = True) -> Button:
    color = AGENT_COLOR[s.agent]  # Claude 주황 / Codex 초록 / AGY 파랑
    dark = _mix(color, "#000000", 0.82)
    if s.is_running or ((s.needs_attention or s.is_waiting) and blink_on):
        # 실행 중: 에이전트 색으로 채움. 완료·미확인: 같은 색으로 깜박
        bg, fg, muted, bar, track = color, "#ffffff", _mix(color, "#ffffff", 0.7), color, _mix(color, "#000000", 0.4)
        if bar.lower() == bg.lower():
            bar = "#ffffff"
        footer = "WORKING" if s.is_running else ("NEEDS YOU" if s.needs_attention else "DONE")
    elif s.needs_attention or s.is_waiting:
        footer = "NEEDS YOU" if s.needs_attention else "DONE"
        bg, fg, muted, bar, track = dark, _mix(color, "#ffffff", 0.6), _mix(color, "#000000", 0.2), color, _mix(color, "#000000", 0.6)
    else:
        # 확인한 완료: 어둡게, 경과 시간
        bg, fg, muted, bar, track, footer = "#14151c", "#c0caf5", "#6b7089", color, "#2a2b36", f"READY · {s.age_text}"
    return Button(
        header=s.project,
        title=s.title or AGENT_LABEL[s.agent],
        sub=" · ".join(x for x in (s.model, s.branch if s.title else "") if x) or AGENT_LABEL[s.agent],
        ratio=None if s.context is None else round(s.context, 2),
        footer=footer,
        dot="#ffffff" if bg == color else color,
        bg=bg, fg=fg, muted=muted, accent=bar, track=track,
    )


# ---- 대시보드 ----

class Dashboard:
    def __init__(self) -> None:
        self.deck = D200()
        self.deck.on_event = self.on_event
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.session_pool = ThreadPoolExecutor(max_workers=4)
        self.focus_pool = ThreadPoolExecutor(max_workers=1)
        self._focus_future = None
        self.stop = threading.Event()
        self.fetch_now = threading.Event()
        self.render_requested = threading.Event()
        self.render_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.sessions: list[AgentSession] = []
        self.page = 0
        self.session_filter: str | None = None  # None=전체, 나머지는 에이전트 key
        self._next_pressed_at: float | None = None
        self.usages: dict = {}        # 에이전트 key → 한도 객체 (없으면 None)
        self.usage_stamp = 0          # 한도 데이터가 바뀔 때마다 증가
        self.models: dict[str, str] = {}
        self._optional_activity: dict[str, float] = {}
        self.show_used = False        # 한도 타일: False=남은 %, True=사용 %
        self.dynamic_key: str | None = None  # 하단 12번: 사용자가 고른 선택 에이전트
        # acks: 세션 key → 확인한 완료 버전 mtime. baseline: 처음 실행 전에 끝난 세션은 확인한 것으로 본다
        self.acks, self.baseline = _load_state()
        _save_state(self.acks, self.baseline)
        self.blink_on = True
        self.loading = PacmanLoading(SESSIONS_PER_PAGE)
        self.aquarium = Aquarium()
        self.idle = False  # 첫 조회가 끝났는데 세션이 없음 → 어항
        self.loaded = False  # 첫 세션 조회 완료. 그 전에만 픽맨을 보여준다
        self._states: dict[str, tuple] = {}
        self._session_futures = {}
        self._module_sessions = {}
        self._merge_future = None
        self._merge_dirty = False
        self._session_due = {m.KEY: 0.0 for m in MODULES}
        self._sent_buttons: dict[int, Button] = {}
        self._sent_panel: bytes | None = None
        self._sent_aqua = False
        self._render_deferred = False
        self._panel_sig: tuple | None = None
        self._panel_png: bytes | None = None
        self._quota_sig: tuple | None = None
        self._quota_buttons: dict[int, Button] = {}
        self._visible_sessions: list[AgentSession] = []
        self._pressed_sessions: dict[int, AgentSession] = {}
        self._stats_at = 0.0
        self._cpu = self._memory = 0.0
        self._process = psutil.Process(os.getpid())
        self._process.cpu_percent(interval=None)
        self._cpu_samples: list[float] = []
        self._perf_last = time.monotonic()
        self._runtime_last = time.monotonic()

    def _session_view(self) -> list[AgentSession]:
        """호출자가 state_lock을 보유한다. 표시만 거르며 수집/확인 기록은 유지한다."""
        if self.session_filter is None:
            return self.sessions[:MAX_VISIBLE_SESSIONS]
        return [s for s in self.sessions if s.agent == self.session_filter][:MAX_VISIBLE_SESSIONS]

    @property
    def total_session_pages(self) -> int:
        n = len(self._session_view())
        return max(1, (n + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)

    def on_event(self, ev: InputEvent) -> None:
        if ev.kind != "button":
            return
        if ev.action == "press":
            if ev.index < SESSIONS_PER_PAGE:
                with self.state_lock:
                    if ev.index < len(self._visible_sessions):
                        self._pressed_sessions[ev.index] = self._visible_sessions[ev.index]
                    else:
                        self._pressed_sessions.pop(ev.index, None)
            elif ev.index == NEXT_BUTTON:
                with self.state_lock:
                    if self._next_pressed_at is None:
                        self._next_pressed_at = time.monotonic()
            return
        if ev.action != "release":
            return

        if ev.index < SESSIONS_PER_PAGE:
            with self.state_lock:
                s = self._pressed_sessions.pop(ev.index, None)
                if s is None:
                    return
                # A press can span a session state change. Acknowledge only
                # the completed version that was actually visible at press.
                if s.state == "done":
                    self.acks[s.key] = max(self.acks.get(s.key, 0.0), s.mtime)
                    for current in self.sessions:
                        if (current.key == s.key and current.mtime == s.mtime
                                and current.state == "done"):
                            current.seen = True
                            break
                acks = dict(self.acks)
            if self._focus_future is not None:
                self._focus_future.cancel()
            self._focus_future = self.focus_pool.submit(self._open_session, s, acks)
            self.request_render()
        elif ev.index == NEXT_BUTTON:
            with self.state_lock:
                pressed = self._next_pressed_at
                self._next_pressed_at = None
                if pressed is not None and time.monotonic() - pressed >= FILTER_HOLD_SEC:
                    filters = [None] + [m.KEY for m in MODULES]
                    self.session_filter = filters[(filters.index(self.session_filter) + 1) % len(filters)]
                    self.page = 0
                else:
                    self.page = (self.page + 1) % self.total_session_pages
            self.request_render()
        elif ev.index in LIMIT_BUTTONS:
            if ev.index == DYNAMIC_LIMIT_BUTTON:
                self._cycle_optional()
            else:
                self.show_used = not self.show_used
                self.fetch_now.set()
            self.request_render()

    def _open_session(self, session: AgentSession, acks: dict[str, float]) -> None:
        _save_state(acks, self.baseline)
        try:
            _focus(session)
        except Exception as e:
            print(f"{datetime.now():%H:%M:%S} {session.agent} focus error: {e}", flush=True)

    def _optional_modules(self) -> list:
        return MODULES[2:]

    def _selected_optional(self):
        options = self._optional_modules()
        if not options:
            return None
        if self.dynamic_key:
            return next((m for m in options if m.KEY == self.dynamic_key), options[0])
        return max(options, key=lambda m: (
            self._optional_activity.get(m.KEY, 0.0), self.usages.get(m.KEY) is not None))

    def _cycle_optional(self) -> None:
        options = self._optional_modules()
        if not options:
            return
        current = self._selected_optional()
        pos = next((i for i, m in enumerate(options) if m.KEY == current.KEY), -1)
        self.dynamic_key = options[(pos + 1) % len(options)].KEY

    def fetch_sessions(self) -> None:
        try:
            now = time.monotonic()
            for m in MODULES:
                if m.KEY not in self._session_futures and now >= self._session_due[m.KEY]:
                    self._session_futures[m.KEY] = self.session_pool.submit(self._load_sessions, m)
                    METRICS.add("session_submissions")
            for key, future in list(self._session_futures.items()):
                if not future.done():
                    continue
                self._session_futures.pop(key, None)
                self._session_due[key] = time.monotonic() + SESSION_SEC
                try:
                    self._module_sessions[key], self.models[key] = future.result()
                    self._optional_activity[key] = max(
                        (s.mtime for s in self._module_sessions[key]), default=0.0)
                except Exception as e:
                    print(f"{datetime.now():%H:%M:%S} {key} session error: {e}", flush=True)
                self._merge_dirty = True
            if self._merge_future is not None:
                future, loaded = self._merge_future
                if future.done():
                    self._merge_future = None
                    self._apply_sessions(future.result(), loaded)
            if self._merge_dirty and self._merge_future is None:
                found = [s for items in self._module_sessions.values() for s in items]
                with self.state_lock:
                    acks = dict(self.acks)
                future = self.session_pool.submit(
                    merge_sessions, found, acks, self.baseline, MAX_VISIBLE_SESSIONS,
                    limit_per_agent=True)
                self._merge_future = future, all(self._session_due.values())
                self._merge_dirty = False
        except Exception as e:
            print(f"{datetime.now():%H:%M:%S} session error: {e}", flush=True)

    def _apply_sessions(self, sessions: list[AgentSession], loaded: bool) -> None:
        with self.state_lock:
            # 병합 도중 덱에서 확인한 완료 세션이 다시 나타나지 않게 한다.
            sessions = [s for s in sessions if not (
                s.is_waiting and s.mtime <= self.acks.get(s.key, 0.0))]
            sessions_changed = sessions != self.sessions
            redraw = sessions_changed or loaded != self.loaded
            # Keep the visible page's identities before replacing the list.
            # A passive removal can shift every later item by a full page.
            prior_keys = set()
            if self.page and sessions_changed:
                offset = self.page * SESSIONS_PER_PAGE
                prior_keys = {s.key for s in self._session_view()[offset:offset + SESSIONS_PER_PAGE]}
            self.sessions = sessions
            self.loaded = loaded
            states = {s.key: (s.state, s.agent, s.project, s.seen) for s in self.sessions}
            changed = [(k, v) for k, v in states.items() if self._states.get(k, (None,))[0] != v[0]]
            view = self._session_view()
            shown_keys = {s.key for s in view}
            if any(k in shown_keys and (v[0] == "running" or (v[0] == "needs_input" and not v[3]))
                   for k, v in changed):
                self.page = 0
            elif prior_keys:
                # Stay on the page containing most previously visible items.
                # A one-item shift should not jump back just because its first
                # item crossed a page boundary; prefer the current page on ties.
                overlap: dict[int, int] = {}
                for index, item in enumerate(view):
                    if item.key in prior_keys:
                        page = index // SESSIONS_PER_PAGE
                        overlap[page] = overlap.get(page, 0) + 1
                if overlap:
                    self.page = max(overlap, key=lambda page: (
                        overlap[page], -abs(page - self.page)))
            pages = max(1, (len(view) + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)
            self.page = min(self.page, pages - 1)
            self._states = states
        for _, (state, agent, project, _) in changed:
            print(f"{datetime.now():%H:%M:%S} {agent} {project}: {state}", flush=True)
        if redraw:
            self.request_render()

    @staticmethod
    def _load_sessions(module):
        with METRICS.measure(f"sessions.{module.KEY}"):
            return module.sessions(), _agent_model(module)

    def _usage_loop(self) -> None:
        """한도 조회는 느리므로 별도 스레드에서 돈다."""
        pending = {}
        next_due = {m.KEY: 0.0 for m in MODULES}
        backoff = {m.KEY: 5.0 for m in MODULES}
        last_success = {}
        while not self.stop.is_set():
            now = time.monotonic()
            wanted = list(MODULES[:2])
            if (optional := self._selected_optional()) is not None:
                wanted.append(optional)
            for m in wanted:
                if m.KEY not in pending and now >= next_due[m.KEY]:
                    pending[m.KEY] = self.pool.submit(self._load_usage, m)

            for key, future in list(pending.items()):
                if not future.done():
                    continue
                pending.pop(key, None)
                try:
                    self.usages[key] = future.result()
                    backoff[key] = 5.0
                    last_success[key] = time.monotonic()
                    next_due[key] = last_success[key] + USAGE_SEC
                    self.usage_stamp += 1
                    self.request_render()
                except Exception as e:
                    delay = backoff[key]
                    backoff[key] = min(300.0, delay * 2)
                    next_due[key] = time.monotonic() + delay
                    print(f"{datetime.now():%H:%M:%S} {key} usage error: {e}", flush=True)

            if self.fetch_now.wait(0.5):
                self.fetch_now.clear()
                for m in wanted:
                    key = m.KEY
                    if key in last_success and key not in pending and backoff[key] == 5.0:
                        next_due[key] = min(next_due[key], last_success[key] + MANUAL_USAGE_SEC)

    @staticmethod
    def _load_usage(module):
        with METRICS.measure(f"usage.{module.KEY}"):
            return module.usage()

    def _panel_rows(self, modules: list) -> list[tuple]:
        """넓은 패널용 (이름, 색, 한도 목록) — 에이전트당 한 줄."""
        rows = []
        for m in modules:
            METRICS.add(f"panel.before.{m.KEY}")
            loaded = m.KEY in self.usages
            u = self.usages.get(m.KEY)
            limits = u.limits if u else []
            if m is modules[-1] and getattr(u, "login_required", False):
                limits = [Limit("상태", Window(), 0, alt="↪ 로그인 필요")]
            elif not loaded:
                limits = [Limit("상태", Window(), 0, alt="한도 조회")]
            elif u is None:
                limits = [Limit("상태", Window(), 0, alt="▶ 실행 필요")]
            if not limits:
                limits = [Limit("상태", Window(), 0,
                                alt=getattr(u, "note", "") or "▶ 실행 필요")]
            model_windows = None
            if m.KEY == "agy" and loaded and hasattr(u, "gemini_five_hour"):
                model_windows = (u.gemini_five_hour, u.claude_five_hour)
            rows.append((m.SHORT, m.COLOR, m.BG, limits, model_windows))
            METRICS.add(f"panel.after.{m.KEY}")
        return rows

    def _limit_buttons(self, modules: list, show_used: bool) -> dict[int, Button]:
        """하단 2칸 고정 + 1칸 선택 에이전트의 한도."""
        body: dict[int, Button] = {}
        for idx, m in zip(LIMIT_BUTTONS, modules):
            loaded = m.KEY in self.usages
            u = self.usages.get(m.KEY)
            if idx == DYNAMIC_LIMIT_BUTTON and getattr(u, "login_required", False):
                body[idx] = Button(header=m.SHORT, title="↪", sub="로그인 필요",
                                   bg=m.BG, fg="#ffffff", accent=m.COLOR, agent=m.KEY)
                continue
            if not loaded:
                body[idx] = Button(header=m.SHORT, sub="한도 조회", status_icon="quota",
                                   bg=m.BG, fg="#ffffff", accent=m.COLOR,
                                   agent=m.KEY)
                continue
            bars = [
                (l.short or l.label,
                 None if display_used_percent(l.window) is None else
                 (display_used_percent(l.window) if show_used else 100 - display_used_percent(l.window)) / 100,
                 m.COLOR,
                 until(l.window.resets_at) if display_used_percent(l.window) is not None else l.alt)
                for l in _limits(u)
            ]
            if bars:
                ls = _limits(u)
                known = [l for l in ls if display_used_percent(l.window) is not None]
                if not known:
                    alt = next((l.alt for l in ls if l.alt), "") or "데이터 없음"
                    body[idx] = Button(header=m.SHORT, title="—", sub=alt,
                                       bg=m.BG, fg="#565f89", accent=m.COLOR,
                                       agent=m.KEY)
                    continue
                if len(known) != len(ls):
                    ls = known
                    bars = [
                        (l.short or l.label,
                         (display_used_percent(l.window) if show_used else 100 - display_used_percent(l.window)) / 100,
                         m.COLOR,
                         until(l.window.resets_at))
                        for l in ls
                    ]
                longest = max(range(len(ls)), key=lambda i: ls[i].hours)
                if m.KEY == "agy" and hasattr(u, "deck_weekly_title"):
                    body[idx] = Button(header=f"{m.SHORT} {'사용' if show_used else '남음'}",
                                       title=u.deck_weekly_title(show_used),
                                       bars=bars, sub=self.models.get(m.KEY, ""),
                                       bg=m.BG, fg="#ffffff", accent=m.COLOR,
                                       agent=m.KEY)
                else:
                    body[idx] = _llm_tile(m.SHORT, m.COLOR, m.BG, bars,
                                          sub=self.models.get(m.KEY, ""), agent=m.KEY,
                                          show_used=show_used,
                                          main=bars[longest][1])
            elif u is None and idx == DYNAMIC_LIMIT_BUTTON:
                body[idx] = Button(header=m.SHORT, title="▶", sub="실행 필요",
                                   bg=m.BG, fg="#ffffff", accent=m.COLOR, agent=m.KEY)
            elif u is None:
                body[idx] = Button(header=m.SHORT, title="○", sub="꺼짐",
                                   bg=m.BG, fg="#565f89", accent=m.COLOR, agent=m.KEY)
            else:
                body[idx] = Button(header=m.SHORT, title="?",
                                   sub=getattr(u, "note", "") or "데이터 없음",
                                   bg=m.BG, fg="#565f89", accent=m.COLOR, agent=m.KEY)
        return body

    def _render_session_page(self) -> None:
        self._render_deferred = True
        if self.deck.disconnected.is_set():
            return
        if self.deck.busy():
            self.deck.stats["skip"] += 1
            METRICS.add("render.deferred")
            return
        self._render_deferred = False

        with self.state_lock:
            page = self.page
            selected = self.session_filter
            sessions = self._session_view()
            pages = max(1, (len(sessions) + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)
            offset = page * SESSIONS_PER_PAGE
            visible = sessions[offset: offset + SESSIONS_PER_PAGE]

        now = time.monotonic()
        if now - self._stats_at >= 1:
            self._cpu = psutil.cpu_percent(interval=None)
            self._memory = psutil.virtual_memory().percent
            self._stats_at = now
        cpu, memory = self._cpu, self._memory

        opt = self._selected_optional()
        modules = list(MODULES[:2]) + ([opt] if opt else [])
        panel_sig = (self.usage_stamp, opt.KEY if opt else None, int(time.time() // 60))
        if panel_sig != self._panel_sig:
            self._panel_png = render_usage_panel_wide(self._panel_rows(modules))
            self._panel_sig = panel_sig

        show_used = self.show_used
        quota_sig = (panel_sig, show_used, tuple(self.models.get(m.KEY, "") for m in modules))
        if quota_sig != self._quota_sig:
            self._quota_buttons = self._limit_buttons(modules, show_used)
            self._quota_sig = quota_sig

        aqua = self.idle and not visible and selected is None
        if aqua:
            body = self.aquarium.buttons(cpu, memory)
        else:
            body = {}
            for i in range(SESSIONS_PER_PAGE):
                if i < len(visible):
                    body[i] = _session_button(visible[i], self.blink_on)
                elif not visible and not self.loaded:
                    body[i] = self.loading.button(i)
                elif not visible and selected is not None and i == 0:
                    body[i] = Button(title="No sessions", sub=AGENTS[selected].SHORT, bg="#0c0d14")
                else:
                    body[i] = Button(bg="#0c0d14")
            body[NEXT_BUTTON] = Button(
                title="→", stats=[("CPU", f"{cpu:.0f}%"), ("MEM", f"{memory:.0f}%")],
                sub=(f"{AGENTS[selected].SHORT} " if selected is not None else "") + f"{page + 1}/{pages}",
                bg="#1a1b26" if pages > 1 else "#0c0d14",
                fg="#ffffff" if pages > 1 else "#a9b1d6",
            )
        body.update(self._quota_buttons)
        changed = {i: btn for i, btn in body.items() if btn != self._sent_buttons.get(i)}
        full = (self._panel_png != self._sent_panel or self.deck.screen_timed_out()
                or aqua != self._sent_aqua)
        if full:
            updates = body
        elif aqua and changed:
            # 어항은 부분 갱신하면 검정 화면이 깜박인다.
            updates = {i: btn for i, btn in body.items() if i < LIMIT_BUTTONS[0]}
            updates.update(changed)
        else:
            updates = changed

        if not updates:
            self._set_visible_sessions(visible)
        elif self.deck.set_buttons(updates, partial=not full and not aqua,
                                   small_png=self._panel_png if full else None,
                                   on_ack=lambda: self._screen_ack(visible)):
            self._sent_buttons = body
            self._sent_panel = self._panel_png
            self._sent_aqua = aqua

    def _set_visible_sessions(self, sessions: list[AgentSession]) -> None:
        with self.state_lock:
            self._visible_sessions = sessions

    def _screen_ack(self, sessions: list[AgentSession]) -> None:
        self._set_visible_sessions(sessions)
        if self._render_deferred:
            self.request_render()

    def render(self) -> None:
        METRICS.add("renders")
        with self.render_lock:
            try:
                self._render_session_page()
            except Exception as e:
                print(f"{datetime.now():%H:%M:%S} render error: {e}", flush=True)

    def request_render(self) -> None:
        self.render_requested.set()

    def _render_loop(self) -> None:
        while not self.stop.is_set():
            if not self.render_requested.wait(1):
                continue
            self.render_requested.clear()
            self.render()

    def _performance_tick(self) -> None:
        try:
            self._cpu_samples.append(self._process.cpu_percent(interval=None))
            if len(self._cpu_samples) > 600:
                del self._cpu_samples[:-600]
            now = time.monotonic()
            if now - self._perf_last < 60:
                return
            values = sorted(self._cpu_samples)
            p95 = values[min(len(values) - 1, int(len(values) * 0.95))] if values else 0.0
            cores = psutil.cpu_count(logical=True) or 1
            row = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "logical_cores": cores,
                "process_cpu_raw_avg": round(sum(values) / len(values), 2) if values else 0.0,
                "process_cpu_raw_p95": round(p95, 2),
                "process_cpu_raw_max": round(max(values), 2) if values else 0.0,
                "process_cpu_avg": round(sum(values) / len(values) / cores, 2) if values else 0.0,
                "process_cpu_p95": round(p95 / cores, 2),
                "process_cpu_max": round(max(values) / cores, 2) if values else 0.0,
                "threads": self._process.num_threads(),
                "memory_mb": round(self._process.memory_info().rss / 1048576, 2),
                "metrics": METRICS.snapshot(),
            }
            perf_path = os.path.join(os.path.dirname(LOG_PATH), "performance.jsonl")
            with open(perf_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._cpu_samples.clear()
            self._perf_last = now
        except (OSError, psutil.Error):
            pass

    def _log_usb(self) -> None:
        """10초 동안의 USB 통계. 어항이 돌거나 이상이 있을 때만 남긴다."""
        stats, self.deck.stats = self.deck.stats, type(self.deck.stats)()
        if not (self.idle or stats["fail"] or stats["drop"] or stats["ack_timeout"]
                or stats["write_max_ms"] >= 1000):
            return
        received = {k: v for k, v in stats.items() if k.startswith("in_")}
        _log_event(f"USB {'어항' if self.idle else '세션'} full={stats['full']} partial={stats['partial']}"
                   f" KB={stats['bytes'] // 1024} packets={stats['packets']}"
                   f" write_max={stats['write_max_ms']}ms fail={stats['fail']} drop={stats['drop']} skip={stats['skip']}"
                   f" ack_timeout={stats['ack_timeout']} 수신={received}")

    def run(self) -> None:
        self.deck.start()
        self.deck.set_brightness(BRIGHTNESS)
        self.deck.set_small_window(mode=SMALL_BACKGROUND)
        print(f"{datetime.now():%H:%M:%S} agentmon 시작 (Ctrl+C 종료)", flush=True)

        threading.Thread(target=self._usage_loop, daemon=True).start()
        threading.Thread(target=self._render_loop, name="agentmon-render", daemon=True).start()
        tick = 0
        reconnect_after = 0.0
        reconnect_delay = 1.0
        while not self.stop.is_set():
            stalled = self.deck.write_stalled()
            if (stalled or self.deck.disconnected.is_set()) and time.monotonic() >= reconnect_after:
                reason = f"쓰기 {WRITE_STALL_SEC:.0f}초 이상 정지" if stalled else "연결 끊김"
                _log_event(f"D200 {reason}, 내부 재연결 시작"
                           f" (입력 없음 {_idle_sec()}초, 세션 {len(self.sessions)}개)")
                with self.render_lock:
                    reconnected = self.deck.reconnect()
                    if reconnected:
                        with self.state_lock:
                            self._visible_sessions = []
                            self._pressed_sessions.clear()
                            self._next_pressed_at = None
                        self.deck.set_brightness(BRIGHTNESS)
                        self.deck.set_small_window(mode=SMALL_BACKGROUND)
                        self._sent_buttons.clear()
                        self._sent_panel = None
                if reconnected:
                    _log_event("D200 내부 재연결 완료")
                    reconnect_delay = 1.0
                    reconnect_after = time.monotonic() + reconnect_delay
                    self.request_render()
                else:
                    _log_event(f"D200 내부 재연결 실패, {reconnect_delay:.0f}초 뒤 재시도")
                    reconnect_after = time.monotonic() + reconnect_delay
                    reconnect_delay = min(30.0, reconnect_delay * 2)
            self.fetch_sessions()
            loading_changed = not self.sessions and not self.loaded
            idle = not self.sessions and self.loaded and self.session_filter is None
            if idle != self.idle:
                _log_event("어항 시작" if idle else f"어항 종료 (세션 {len(self.sessions)}개)")
            self.idle = idle
            self.loading.tick(loading_changed)
            if self.idle:
                self.aquarium.tick()
            blink_changed = tick % int(BLINK_SEC / ANIMATION_SEC) == 0
            if blink_changed:
                self.blink_on = not self.blink_on
            if loading_changed or self.idle or blink_changed:
                self.request_render()
            self._performance_tick()
            now = time.monotonic()
            if now - self._runtime_last >= 10:
                _write_runtime("running")
                self._runtime_last = now
                self._log_usb()
            tick += 1
            self.stop.wait(ANIMATION_SEC)

        self.deck.close()
        self.focus_pool.shutdown(wait=False)


def _already_running() -> bool:
    """감시 프로세스는 하나만 둔다. 둘이 D200 에 같이 쓰면 전송 패킷이 섞인다."""
    if os.name != "nt":
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel.CreateMutexW(None, False, "agentmon-dashboard")
    # 핸들은 닫지 않는다: 프로세스가 끝날 때 풀린다. 관리자 권한 쪽이 먼저면 handle 이 없다.
    return not handle or ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def _supervise() -> None:
    """대시보드를 자식 프로세스로 돌리고, 비정상 종료하면 다시 띄운다.

    네이티브 크래시는 자식 안에서 기록할 수 없어 여기서 종료 코드를 남긴다.
    """
    delay = 5
    while True:
        started = time.monotonic()
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as log:
                code = subprocess.call(
                    [sys.executable, "-u", "-X", "utf8", os.path.abspath(__file__), "--child"],
                    stdout=log, stderr=log, creationflags=0x08000000 if os.name == "nt" else 0)
            if code == 0:
                return
            if time.monotonic() - started > 60:
                delay = 5
            _log_event(f"대시보드 비정상 종료 (exit_code={code & 0xFFFFFFFF:#x}), {delay}초 뒤 다시 시작")
            time.sleep(delay)
        except KeyboardInterrupt:
            return
        delay = min(delay * 2, 60)


def main() -> None:
    global _exit_reason
    atexit.register(_log_process_exit)
    faulthandler.enable()  # 네이티브 크래시 때 파이썬 스택을 로그에 남긴다
    _start_runtime_log()
    try:
        dash = Dashboard()
    except RuntimeError as e:
        _exit_reason = f"초기화 실패: {e}"
        _log_event(_exit_reason)
        raise SystemExit(1)

    def _quit(*_):
        global _exit_reason
        _exit_reason = "종료 신호 수신"
        _log_event(_exit_reason)
        dash.stop.set()
        dash.fetch_now.set()

    signal.signal(signal.SIGINT, _quit)
    signal.signal(signal.SIGTERM, _quit)
    try:
        dash.run()
        if _exit_reason == "정상 종료 경로 미확인":
            _exit_reason = "대시보드 실행 루프 종료"
    except BaseException as e:
        _exit_reason = f"처리되지 않은 예외: {type(e).__name__}: {e}"
        _log_event(_exit_reason + "\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    if "--child" in sys.argv:
        # 물려받은 핸들은 덧붙이기 모드가 아니라서 _log_event 가 쓴 줄을 덮어쓴다: 직접 다시 연다
        sys.stdout = sys.stderr = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        main()
    elif not _already_running():
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        _supervise()
