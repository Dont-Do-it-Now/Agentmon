"""Claude Code / Codex / Gemini 에이전트 모니터링 대시보드 (Ulanzi D200).

버튼 배치 (넓은 패널은 항상 에이전트별 한도):
  0~8  : 세션 타일 (페이지당 9개)
  9    : → 다음 세션 페이지 (마지막 페이지에서 누르면 1페이지)
  10~11: 고정 에이전트 2개의 한도 타일 (누르면 남은/사용 전환 + 한도 갱신)
  12   : AGY / Cursor 한도 타일 순환

실행: python dashboard.py
"""

from __future__ import annotations

import atexit
import json
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import traceback

import psutil

from d200 import SMALL_BACKGROUND, WRITE_STALL_SEC, Button, D200, InputEvent
from agents import (AGENT_COLOR, AGENT_LABEL, AGENTS, MODULES, AgentSession, Limit,
                    Window, merge_sessions, until)
from agents import herdr as _herdr
from agents.metrics import METRICS
from panel import render_usage_panel_wide
from loading import PacmanLoading

BASE = os.path.dirname(os.path.abspath(__file__))
SESSION_SEC = 2   # 세션 상태 갱신 주기
ANIMATION_SEC = 0.2
BLINK_SEC = 1.0   # 미확인 완료 타일 깜박임 주기
USAGE_SEC = 60    # 한도 갱신 주기
BRIGHTNESS = 80
SESSIONS_PER_PAGE = 9
NEXT_BUTTON = 9
LIMIT_BUTTONS = (10, 11, 12)
DYNAMIC_LIMIT_BUTTON = 12
# 확인 기록(acks)·처음 실행 시각(baseline). 재시작해도 미확인 알림이 사라지지 않게 저장한다.
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "state.json")
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "dashboard.log")
RUNTIME_PATH = os.path.join(os.path.dirname(LOG_PATH), "runtime.json")
ACK_KEEP_SEC = 2 * 86400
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
    print(line, flush=True)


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
atexit.register(_log_process_exit)


def _load_state() -> tuple[dict[str, float], float]:
    try:
        d = json.load(open(STATE_PATH, encoding="utf-8"))
        return {k: float(v) for k, v in d.get("acks", {}).items()}, float(d["baseline"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, time.time()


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


# ---- 데이터 수집 ----

def _focus(s: AgentSession) -> None:
    """세션이 속한 앱을 앞으로 가져오고, 가능하면 해당 세션을 연다."""
    if s.agent == "codex" and _herdr.alive():
        _herdr.activate(s)
        return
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
    return [l for l in (u.limits if u else []) if l.window.used_percent is not None or l.alt]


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
        ratio=s.context,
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
        self.stop = threading.Event()
        self.fetch_now = threading.Event()
        self.render_requested = threading.Event()
        self.render_lock = threading.Lock()

        self.sessions: list[AgentSession] = []
        self.page = 0
        self.usages: dict = {}        # 에이전트 key → 한도 객체 (없으면 None)
        self.usage_stamp = 0          # 한도 데이터가 바뀔 때마다 증가
        self.show_used = False        # 한도 타일: False=남은 %, True=사용 %
        self.dynamic_key: str | None = None  # 하단 12번: 사용자가 고른 선택 에이전트
        self._optional_cache_key: str | None = None
        # acks: 세션 key → 확인한 시각. baseline: 처음 실행 전에 끝난 세션은 확인한 것으로 본다
        self.acks, self.baseline = _load_state()
        _save_state(self.acks, self.baseline)
        self.blink_on = True
        self.loading = PacmanLoading(SESSIONS_PER_PAGE)
        self._states: dict[str, tuple] = {}
        self._session_futures = {}
        self._module_sessions = {}
        self._merge_future = None
        self._session_due = {m.KEY: 0.0 for m in MODULES}
        self._sig: tuple | None = None  # 마지막 전체 렌더 내용
        self.pressed_at: dict[int, float] = {}
        psutil.cpu_percent(interval=None)  # 다음 조회부터 현재 CPU 사용률을 반환하게 한다.
        self._process = psutil.Process(os.getpid())
        self._process.cpu_percent(interval=None)
        self._cpu_samples: list[float] = []
        self._perf_last = time.monotonic()
        self._runtime_last = time.monotonic()

    @property
    def total_session_pages(self) -> int:
        n = len(self.sessions)
        return max(1, (n + SESSIONS_PER_PAGE - 1) // SESSIONS_PER_PAGE)

    def on_event(self, ev: InputEvent) -> None:
        if ev.kind != "button":
            return
        if ev.action == "press":
            self.pressed_at[ev.index] = time.time()
            return
        if ev.action != "release":
            return
        self.pressed_at.pop(ev.index, None)

        if ev.index < SESSIONS_PER_PAGE:
            i = self.page * SESSIONS_PER_PAGE + ev.index
            if i < len(self.sessions):
                s = self.sessions[i]
                self.acks[s.key] = time.time()
                _save_state(self.acks, self.baseline)
                s.seen = True
                _focus(s)
                self.request_render()
        elif ev.index == NEXT_BUTTON:
            self.page = (self.page + 1) % self.total_session_pages
            self.request_render()
        elif ev.index in LIMIT_BUTTONS:
            if ev.index == DYNAMIC_LIMIT_BUTTON:
                self._cycle_optional()
            else:
                self.show_used = not self.show_used
            self.request_render()
            self.fetch_now.set()

    def _optional_modules(self) -> list:
        return MODULES[2:]

    def _selected_optional(self):
        options = self._optional_modules()
        if not options:
            return None
        if self.dynamic_key:
            return next((m for m in options if m.KEY == self.dynamic_key), options[0])
        if self._optional_cache_key:
            return next((m for m in options if m.KEY == self._optional_cache_key), options[0])
        available = next((m for m in options if self.usages.get(m.KEY) is not None), options[0])
        self._optional_cache_key = available.KEY
        return available

    @staticmethod
    def _activity_mtime(module) -> float:
        try:
            return float(module.activity_mtime())
        except (AttributeError, OSError, TypeError, ValueError):
            return 0.0

    def _cycle_optional(self) -> None:
        options = self._optional_modules()
        if not options:
            return
        current = self._selected_optional()
        pos = next((i for i, m in enumerate(options) if m.KEY == current.KEY), -1)
        self.dynamic_key = options[(pos + 1) % len(options)].KEY

    def fetch_sessions(self) -> None:
        METRICS.add("session_refreshes")
        try:
            now = time.monotonic()
            for m in MODULES:
                if m.KEY not in self._session_futures and now >= self._session_due[m.KEY]:
                    self._session_futures[m.KEY] = self.session_pool.submit(self._load_sessions, m)
            completed = False
            for key, future in list(self._session_futures.items()):
                if not future.done():
                    continue
                self._session_futures.pop(key, None)
                self._session_due[key] = time.monotonic() + SESSION_SEC
                try:
                    self._module_sessions[key] = future.result()
                except Exception as e:
                    print(f"{datetime.now():%H:%M:%S} {key} session error: {e}", flush=True)
                completed = True
            if self._merge_future is not None and self._merge_future.done():
                try:
                    self.sessions = self._merge_future.result()
                except Exception as e:
                    print(f"{datetime.now():%H:%M:%S} session merge error: {e}", flush=True)
                self._merge_future = None
            if completed and self._merge_future is None:
                found = [s for items in self._module_sessions.values() for s in items]
                self._merge_future = self.session_pool.submit(
                    merge_sessions, found, dict(self.acks), self.baseline, 50)
            if not completed and self.sessions:
                return
            # 상태 전환을 로그에 남긴다 (감지 문제 추적용)
            states = {s.key: (s.state, s.agent, s.project, s.seen) for s in self.sessions}
            for k, v in states.items():
                if self._states.get(k, (None,))[0] != v[0]:
                    print(f"{datetime.now():%H:%M:%S} {v[1]} {v[2]}: {v[0]}", flush=True)
                    if v[0] == "running" or (v[0] == "needs_input" and not v[3]):
                        self.page = 0  # 실행 중 세션은 1페이지 맨 앞에 온다: 다른 페이지를 보고 있으면 놓친다
            self._states = states
            if self.page >= self.total_session_pages:
                self.page = max(0, self.total_session_pages - 1)
        except Exception as e:
            print(f"{datetime.now():%H:%M:%S} session error: {e}", flush=True)

    @staticmethod
    def _load_sessions(module):
        with METRICS.measure(f"sessions.{module.KEY}"):
            return module.sessions()

    def _usage_loop(self) -> None:
        """한도 조회는 느리므로 별도 스레드에서 돈다."""
        pending = {}
        next_due = {m.KEY: 0.0 for m in MODULES}
        backoff = {m.KEY: 5.0 for m in MODULES}
        while not self.stop.is_set():
            now = time.monotonic()
            wanted = list(MODULES[:2])
            if (optional := self._selected_optional()) is not None:
                wanted.append(optional)
            for m in wanted:
                if m.KEY not in pending and now >= next_due[m.KEY]:
                    pending[m.KEY] = (m, self.pool.submit(self._load_usage, m), now)

            for key, (m, future, started) in list(pending.items()):
                if not future.done():
                    continue
                pending.pop(key, None)
                try:
                    self.usages[key] = future.result()
                    backoff[key] = 5.0
                    next_due[key] = time.monotonic() + USAGE_SEC
                    self.usage_stamp += 1
                except Exception as e:
                    delay = backoff[key]
                    backoff[key] = min(300.0, delay * 2)
                    next_due[key] = time.monotonic() + delay
                    print(f"{datetime.now():%H:%M:%S} {key} usage error: {e}", flush=True)

            if self.fetch_now.wait(0.5):
                self.fetch_now.clear()
                for module in MODULES:
                    refresh = getattr(module, "refresh", None)
                    if refresh is not None:
                        refresh()
                for key in next_due:
                    if key not in pending:
                        next_due[key] = 0.0

    @staticmethod
    def _load_usage(module):
        with METRICS.measure(f"usage.{module.KEY}"):
            return module.usage()

    def _panel_rows(self) -> list[tuple]:
        """넓은 패널용 (이름, 색, 한도 목록) — 에이전트당 한 줄."""
        modules = list(MODULES[:2])
        if (m := self._selected_optional()) is not None:
            modules.append(m)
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

    def _limit_buttons(self) -> dict[int, Button]:
        """하단 2칸 고정 + 1칸 선택 에이전트의 한도."""
        body: dict[int, Button] = {}
        modules = list(MODULES[:2])
        if (m := self._selected_optional()) is not None:
            modules.append(m)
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
                 None if l.window.used_percent is None else
                 (l.window.used_percent if self.show_used else 100 - l.window.used_percent) / 100,
                 m.COLOR,
                 until(l.window.resets_at) if l.window.used_percent is not None else l.alt)
                for l in _limits(u)
            ]
            if bars:
                ls = _limits(u)
                known = [l for l in ls if l.window.used_percent is not None]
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
                         (l.window.used_percent if self.show_used else 100 - l.window.used_percent) / 100,
                         m.COLOR,
                         until(l.window.resets_at))
                        for l in ls
                    ]
                longest = max(range(len(ls)), key=lambda i: ls[i].hours)
                if m.KEY == "agy" and hasattr(u, "deck_weekly_title"):
                    body[idx] = Button(header=f"{m.SHORT} {'사용' if self.show_used else '남음'}",
                                       title=u.deck_weekly_title(self.show_used),
                                       bars=bars, sub=_agent_model(m),
                                       bg=m.BG, fg="#ffffff", accent=m.COLOR,
                                       agent=m.KEY)
                else:
                    body[idx] = _llm_tile(m.SHORT, m.COLOR, m.BG, bars,
                                          sub=_agent_model(m), agent=m.KEY,
                                          show_used=self.show_used,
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
        METRICS.add("render.enter")
        offset = self.page * SESSIONS_PER_PAGE
        visible = self.sessions[offset: offset + SESSIONS_PER_PAGE]
        METRICS.add("render.before_cpu")
        cpu = psutil.cpu_percent(interval=None)
        METRICS.add("render.after_cpu")
        memory = psutil.virtual_memory().percent
        METRICS.add("render.after_memory")

        opt = self._selected_optional()
        METRICS.add("render.after_optional")
        limit_mods = list(MODULES[:2]) + ([opt] if opt else [])
        sig = ("sessions", self.page, self.total_session_pages, self.usage_stamp, self.show_used,
               opt.KEY if opt else None,
               tuple(_agent_model(m) for m in limit_mods),
               self.loading.signature if not visible else None,
               tuple((s.key, s.state, s.seen, s.project, s.title, s.model,
                      None if s.context is None else round(s.context, 2),
                      "" if s.is_running or s.needs_attention or s.is_waiting else s.age_text) for s in visible))
        if sig == self._sig:
            partial_updates: dict[int, Button] = {}
            stats_sig = (round(cpu), round(memory))
            if stats_sig != getattr(self, "_stats_sig", None):
                self._stats_sig = stats_sig
                partial_updates[NEXT_BUTTON] = Button(
                    title="→", stats=[("CPU", f"{cpu:.0f}%"), ("MEM", f"{memory:.0f}%")],
                    sub=f"{self.page + 1}/{self.total_session_pages}",
                    bg="#1a1b26" if self.total_session_pages > 1 else "#0c0d14",
                    fg="#ffffff" if self.total_session_pages > 1 else "#a9b1d6",
                )
            # 내용은 그대로: 미확인 완료 타일만 깜박임 상태가 바뀔 때 부분 갱신한다
            if self.blink_on != getattr(self, "_last_blink_on", None):
                self._last_blink_on = self.blink_on
                for i, s in enumerate(visible):
                    if s.needs_attention or s.is_waiting:
                        partial_updates[i] = _session_button(s, self.blink_on)
            if partial_updates:
                self.deck.set_buttons(partial_updates, partial=True)
            return
        loading_only = (
            self._sig is not None
            and not visible
            and sig[:7] == self._sig[:7]
            and sig[8:] == self._sig[8:]
        )
        previous_loading = self._sig[7] if self._sig is not None else None
        previous_stats_sig = getattr(self, "_stats_sig", None)
        stats_sig = (round(cpu), round(memory))
        self._sig = sig
        self._stats_sig = stats_sig
        self._last_blink_on = self.blink_on
        METRICS.add("render.after_signature")

        if loading_only:
            changed = {self.loading.index - 1, self.loading.index, self.loading.index + 1}
            if previous_loading is not None:
                prev_idx = previous_loading[0]
                changed.update((prev_idx - 1, prev_idx, prev_idx + 1))
            partial_updates = {
                i: self.loading.button(i) for i in changed if 0 <= i < SESSIONS_PER_PAGE
            }
            if stats_sig != previous_stats_sig:
                pages = self.total_session_pages
                partial_updates[NEXT_BUTTON] = Button(
                    title="→",
                    stats=[("CPU", f"{cpu:.0f}%"), ("MEM", f"{memory:.0f}%")],
                    sub=f"{self.page + 1}/{pages}",
                    bg="#1a1b26" if pages > 1 else "#0c0d14",
                    fg="#ffffff" if pages > 1 else "#a9b1d6",
                )
            self.deck.set_buttons(partial_updates, partial=True)
            return

        body: dict[int, Button] = {}
        for i in range(SESSIONS_PER_PAGE):
            if i < len(visible):
                body[i] = _session_button(visible[i], self.blink_on)
            elif not visible:
                body[i] = self.loading.button(i)
            else:
                body[i] = Button(bg="#0c0d14")

        pages = self.total_session_pages
        body[NEXT_BUTTON] = Button(
            title="→",
            stats=[("CPU", f"{cpu:.0f}%"), ("MEM", f"{memory:.0f}%")],
            sub=f"{self.page + 1}/{pages}",
            bg="#1a1b26" if pages > 1 else "#0c0d14",
            fg="#ffffff" if pages > 1 else "#a9b1d6",
        )
        body.update(self._limit_buttons())
        METRICS.add("render.after_buttons")

        rows = self._panel_rows()
        METRICS.add("render.after_rows")
        small = render_usage_panel_wide(rows)
        METRICS.add("render.after_panel")
        self.deck.set_buttons(body, small_png=small)
        METRICS.add("render.after_d200_queue")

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

    def run(self) -> None:
        global _exit_reason
        self.deck.start()
        self.deck.set_brightness(BRIGHTNESS)
        self.deck.set_small_window(mode=SMALL_BACKGROUND)
        print(f"{datetime.now():%H:%M:%S} agentmon 시작 (Ctrl+C 종료)", flush=True)

        threading.Thread(target=self._usage_loop, daemon=True).start()
        threading.Thread(target=self._render_loop, name="agentmon-render", daemon=True).start()
        tick = 0
        while not self.stop.is_set() and not self.deck.disconnected.is_set():
            if self.deck.write_stalled():
                _log_event(f"D200 쓰기 {WRITE_STALL_SEC:.0f}초 이상 정지, 내부 재연결 시작")
                if self.deck.reconnect():
                    _log_event("D200 내부 재연결 완료")
                    self.deck.set_brightness(BRIGHTNESS)
                    self.deck.set_small_window(mode=SMALL_BACKGROUND)
                    self._sig = None
                    self._stats_sig = None
                    self._last_blink_on = None
                    self.request_render()
                else:
                    _log_event("D200 내부 재연결 실패")
                    break
            if tick % int(SESSION_SEC / ANIMATION_SEC) == 0:
                self.fetch_sessions()
            loading_changed = not self.sessions
            self.loading.tick(loading_changed)
            blink_changed = tick % int(BLINK_SEC / ANIMATION_SEC) == 0
            if blink_changed:
                self.blink_on = not self.blink_on
            if loading_changed or blink_changed or tick % int(SESSION_SEC / ANIMATION_SEC) == 0:
                self.request_render()
            self._performance_tick()
            now = time.monotonic()
            if now - self._runtime_last >= 10:
                _write_runtime("running")
                self._runtime_last = now
            tick += 1
            self.stop.wait(ANIMATION_SEC)

        self.deck.close()
        if self.deck.disconnected.is_set():
            _exit_reason = "D200 장치 연결 끊김"
            _log_event(_exit_reason)
            raise SystemExit(1)


def main() -> None:
    global _exit_reason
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
    main()
