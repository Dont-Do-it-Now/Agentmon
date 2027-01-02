"""에이전트 모듈 공통 타입·도우미."""

from __future__ import annotations

import glob
import json
import os
import re
import time
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Protocol, runtime_checkable

from .watch import WATCH

HOME = os.path.expanduser("~")
LOOKBACK_DAYS = 8


def process_exists(pid: int) -> bool:
    if os.name != "nt":
        return False
    kernel = ctypes.windll.kernel32
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if handle:
        kernel.CloseHandle(handle)
        return True
    return False


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD),
                ("pid", wintypes.DWORD), ("default_heap", ctypes.c_void_p),
                ("module", wintypes.DWORD),
                ("threads", wintypes.DWORD), ("parent", wintypes.DWORD),
                ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                ("name", wintypes.WCHAR * 260)]


def process_name_exists(names: set[str]) -> bool:
    if os.name != "nt":
        return False
    kernel = ctypes.windll.kernel32
    snap = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap == ctypes.c_void_p(-1).value:
        return False
    try:
        entry = _ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        if not kernel.Process32FirstW(snap, ctypes.byref(entry)):
            return False
        wanted = {n.lower() for n in names}
        while True:
            if entry.name.lower() in wanted:
                return True
            if not kernel.Process32NextW(snap, ctypes.byref(entry)):
                return False
    finally:
        kernel.CloseHandle(snap)


@dataclass
class Window:
    used_percent: float | None = None
    resets_at: datetime | None = None


def display_used_percent(window: Window) -> float | int | None:
    """A renderable measurement, without treating invalid data as usage."""
    value = window.used_percent
    return value if type(value) in (int, float) and 0 <= value <= 100 else None


@dataclass
class Limit:
    """한도 창 하나 (패널의 바 하나)."""
    label: str            # 넓은 패널용 라벨
    window: Window
    hours: float          # 창 길이 (페이스 계산용)
    short: str = ""       # 타일용 짧은 라벨 (없으면 label)
    alt: str = ""         # 사용률을 모를 때 대신 보여줄 값


SessionState = Literal["running", "needs_input", "done"]


@dataclass
class AgentSession:
    agent: str
    session_id: str
    project: str
    mtime: float              # 마지막 상태 변경 시각 (완료면 완료 시각)
    state: SessionState = "done"
    title: str = ""
    focus_url: str | None = None  # 누르면 여는 딥링크
    seen: bool = False        # 완료 후 사용자가 확인했는지
    nav: str = ""             # 에이전트 모듈의 focus() 가 쓰는 앱 내부 경로
    model: str = ""           # 표시용 모델 이름
    branch: str = ""          # git 브랜치
    context: float | None = None  # 컨텍스트 사용률 0~1 (모르면 None)
    cwd: str = ""             # 작업 폴더 전체 경로 (herdr 터미널 매칭용)
    pid: int = 0              # 에이전트 프로세스 pid (알면)

    @property
    def key(self) -> str:
        return f"{self.agent}:{self.session_id}"

    @property
    def is_running(self) -> bool:
        return self.state == "running"

    @property
    def needs_input(self) -> bool:
        return self.state == "needs_input"

    @property
    def needs_attention(self) -> bool:
        return self.needs_input

    @property
    def is_waiting(self) -> bool:
        """완료됐지만 아직 확인하지 않음."""
        return self.state == "done" and not self.seen

    @property
    def age_text(self) -> str:
        sec = int(time.time() - self.mtime)
        if sec < 60:
            return "방금"
        if sec < 3600:
            return f"{sec // 60}분 전"
        if sec < 86400:
            return f"{sec // 3600}시간 전"
        return f"{sec // 86400}일 전"


class AgentUsage(Protocol):
    @property
    def limits(self) -> list[Limit]: ...


@runtime_checkable
class AgentModule(Protocol):
    KEY: str
    LABEL: str
    SHORT: str
    COLOR: str
    BG: str
    APP_TITLE: str

    def sessions(self) -> list[AgentSession]: ...
    def usage(self) -> AgentUsage | None: ...


def tail_lines(path: str, size: int, nbytes: int = 262144) -> list[str]:
    """파일 끝 nbytes 를 줄 단위로."""
    with open(path, "rb") as f:
        f.seek(max(0, size - nbytes))
        return f.read().decode("utf-8", errors="ignore").splitlines()


def project_name(path: str) -> str:
    """경로 마지막 폴더명. '(Compose + Kotlin) VPP' → 'VPP'."""
    last = path.replace("\\", "/").rstrip("/").split("/")[-1]
    name = re.sub(r"\([^)]*\)", "", last).strip(" []{}+")
    return (name or last)[:14]


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(s: str | None) -> float:
    """ISO 시각 → epoch. 실패하면 0."""
    if not isinstance(s, str) or not s:
        return 0.0
    try:
        # 나노초 자릿수는 마이크로초로 자른다
        return parse_ts(re.sub(r"(\.\d{6})\d+", r"\1", s)).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def window(raw: dict | None, pct_key: str, reset_key: str) -> Window:
    if not isinstance(raw, dict):
        return Window()

    # A malformed field must not discard the other known measurement.
    # Accept the existing numeric-string format but never invent usage
    # from booleans, non-finite values or values outside a percentage.
    pct = raw.get(pct_key)
    reset = raw.get(reset_key)
    if pct is None and reset is None:
        return Window()
    used = None
    if type(pct) is float:
        if 0 <= pct <= 100:
            used = pct
    elif type(pct) in (int, str):
        try:
            number = float(pct)
            if 0 <= number <= 100:
                used = number
        except (ValueError, OverflowError):
            pass

    reset_dt = None
    try:
        if type(reset) in (int, float):
            reset_dt = datetime.fromtimestamp(reset, timezone.utc)
        elif isinstance(reset, str):
            candidate = parse_ts(reset)
            # A local timestamp with no offset has no known timezone;
            # do not compare it to an aware UTC clock or guess its zone.
            if candidate.tzinfo is not None:
                reset_dt = candidate
    except (ValueError, OverflowError, OSError):
        pass
    return Window(used, reset_dt)


def http_json(url: str, headers: dict, body: dict | None = None, timeout: float = 10) -> dict:
    import ssl
    import urllib.request

    ctx = ssl.create_default_context()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "agentmon", **headers})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read())


_cache: dict[str, tuple[float, int, list]] = {}


def recent_files(pattern: str) -> list[str]:
    cutoff = time.time() - LOOKBACK_DAYS * 86400
    return WATCH.files(pattern, cutoff)


def incremental_jsonl(path: str, parser, key: str = "") -> list:
    """변경된 JSONL의 새 줄만 파싱하고, 파일별 결과를 캐시한다."""
    return WATCH.read_jsonl(path, parser, key, retention_days=LOOKBACK_DAYS)


def parse_cached(path: str, parser) -> list:
    st = os.stat(path)
    hit = _cache.get(path)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    recs = parser(path)
    _cache[path] = (st.st_mtime, st.st_size, recs)
    return recs


def aware_reset(dt: datetime | None) -> bool:
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        return False
    try:
        return dt.utcoffset() is not None
    except (ValueError, OverflowError, TypeError, OSError):
        return False


def remaining_seconds(dt: datetime | None, now: datetime | None = None) -> float | None:
    if not aware_reset(dt):
        return None
    now = datetime.now(timezone.utc) if now is None else now
    if not aware_reset(now):
        return None
    try:
        return (dt - now).total_seconds()
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def until(dt: datetime | None, now: datetime | None = None) -> str:
    sec = remaining_seconds(dt, now)
    if sec is None:
        return "-"
    if sec <= 0:
        return "리셋됨"
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return f"{d}d{h}h" if d else (f"{h}h{m:02d}m" if h else f"{m}m")


_EFFORT_SHORT = {
    "none": "N",
    "minimal": "Min",
    "low": "L",
    "medium": "M",
    "med": "M",
    "high": "H",
    "xhigh": "XH",
    "max": "Max",
}

_MODEL_WORDS = {
    "Hydrogen": "Hydro",
    "Helium": "He",
    "Lithium": "Li",
    "Nitrogen": "Nitro",
    "Oxygen": "Oxy",
    "Titanium": "Titan",
    "Platinum": "Plat",
    "Thinking": "Think",
}


def short_effort(effort: str) -> str:
    """effort 문자열을 한두 글자 약어로 변환 (medium → M)."""
    e = (effort or "").strip().lower()
    if not e:
        return ""
    return _EFFORT_SHORT.get(e, e[0].upper())


def split_model_effort(text: str) -> tuple[str, str]:
    """'Gemini 4 Hydrogen (Medium)' → ('Gemini 4 Hydrogen', 'Medium')."""
    s = (text or "").strip()
    m = re.search(r"\s*\(([^)]+)\)\s*$", s)
    if not m:
        return s, ""
    tail = m.group(1).strip()
    if tail.lower() in _EFFORT_SHORT:
        return s[:m.start()].strip(), tail
    return s, ""


def short_model_name(name: str) -> str:
    """긴 모델명을 타일 하단에 들어갈 짧은 이름으로 축약."""
    s = (name or "").strip()
    if not s:
        return ""
    s = re.sub(r"^Claude\s+", "", s, flags=re.IGNORECASE)
    if re.match(r"^Gemini\b", s, re.IGNORECASE):
        s = re.sub(r"^Gemini\s*", "Gem ", s, flags=re.IGNORECASE)
        parts = [_MODEL_WORDS.get(p, p) for p in s.split()]
        return "-".join(parts)
    if s.lower().startswith("gpt"):
        parts = s.split("-")
        return "-".join("GPT" if p.lower() == "gpt" else (p.title() if p.isalpha() else p) for p in parts)
    return re.sub(r"\s+", "-", s)


def format_model_effort(model: str, effort: str = "") -> str:
    """'모델명 · E' 형식으로 조합."""
    m = short_model_name(model)
    e = short_effort(effort)
    if m and e:
        return f"{m} · {e}"
    return m or ""
