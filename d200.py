"""Ulanzi D200 직접 제어 드라이버 (공식 앱 불필요).

프로토콜 출처: redphx/strmdck (MIT), jcalado/companion-surface-d200 (USBPcap 분석).
패킷: [7c 7c][cmd:2 BE][length:4 LE][data → 1024 바이트 패딩]
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import random
import string
import threading
import time
import zipfile
import queue
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

from agents.metrics import METRICS

import hid
from PIL import Image, ImageDraw, ImageFont

VID, PID = 0x2207, 0x0019
PACKET = 1024
HEADER = 8
WRITE_STALL_SEC = 10.0
COLS, ROWS = 5, 3
BUTTON_COUNT = 13  # 5 + 5 + 3, 마지막 줄 3_2~4_2 는 작은 창(458x196)
ICON = 196

CMD_SET_BUTTONS = 0x0001
CMD_SMALL_WINDOW = 0x0006
CMD_BRIGHTNESS = 0x000A
CMD_LABEL_STYLE = 0x000B
CMD_PARTIAL_UPDATE = 0x000D
SMALL_BACKGROUND = 2  # 작은 창 모드: 배경 이미지
IN_BUTTON = 0x0101
IN_DEVICE_INFO = 0x0303
IN_BUTTONS_ACK = 0x010B  # 덱이 버튼 화면 1장을 처리할 때마다 보낸다 (로그로 확인)
ACK_WAIT_SEC = 5.0

if os.name == "nt":
    _WIN_FONTS = os.path.join(os.environ.get("SystemRoot", "C:/Windows"), "Fonts")
    FONT_PATH = os.path.join(_WIN_FONTS, "malgun.ttf")
else:
    FONT_PATH = "/System/Library/Fonts/AppleSDGothicNeo.ttc"
BOLD_PATH = FONT_PATH.replace("malgun.ttf", "malgunbd.ttf")

_ASSETS_DIR = os.path.join(os.path.dirname(__file__), "assets")

# 화면을 그릴 때마다 글꼴·아이콘 파일을 다시 읽지 않는다
_font = lru_cache(maxsize=64)(ImageFont.truetype)


@lru_cache(maxsize=16)
def _load_agent_icon(agent: str, size: int) -> Image.Image | None:
    """assets/<agent>.png 를 로드해 size x size RGBA로 반환. 없으면 None."""
    paths = [os.path.join(_ASSETS_DIR, f"{agent}.png")]
    if agent == "cursor":
        for product in ("cursor", "Cursor"):
            paths.append(os.path.join(
                os.environ.get("LOCALAPPDATA", ""), "Programs", product,
                "resources", "app", "out", "media", "logo.png"))
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            return Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
        except Exception:
            continue
    return None




@dataclass
class InputEvent:
    index: int
    kind: str  # "button" | "encoder"
    action: str  # "press" | "release" | "left" | "right"
    state: int


@dataclass
class Button:
    """버튼 하나의 표시 내용."""

    title: str = ""
    sub: str = ""
    header: str = ""
    bg: str = "#1e1e2e"
    fg: str = "#ffffff"
    accent: str | None = None
    ratio: float | None = None
    bars: list[tuple] | None = None
    border: str | None = None
    header_fg: str | None = None
    raw_header: bool = False
    image: bytes | None = None
    fill: float | None = None
    fill_color: str = "#f7768e"
    footer: str = ""          # 세션 타일: 하단 상태 문구 (있으면 세션 레이아웃)
    dot: str | None = None    # 세션 타일: 헤더 앞 에이전트 색 점
    muted: str = "#a9b1d6"    # 세션 타일: 보조 글자색
    track: str = "#3a3a4a"    # 세션 타일: 컨텍스트 바 바탕색
    agent: str = ""           # 한도 타일: 에이전트 로고 아이콘 ("claude"|"codex"|"agy")
    status_icon: str = ""     # 상태 타일용 직접 그린 아이콘 ("quota" 등)
    stats: list[tuple[str, str]] | None = None  # 시스템 상태 타일: (라벨, 값)
    loading: bool = False      # 세션이 없을 때 로딩 애니메이션
    loading_phase: int = 0
    loading_index: int = 0
    loading_target: int = 0
    loading_facing: int = 1
    loading_mouth_phase: int = 0
    loading_pos: float = 0.5
    loading_char: str = ""
    loading_eaten: tuple[int, ...] = ()


def _draw_agent_icon(d: ImageDraw.ImageDraw, agent: str, cx: float, cy: float, r: float, color: str) -> None:
    """에이전트별 로고 아이콘을 PIL로 그린다."""
    if agent == "claude":
        # Claude 꽃잎 별표 (6개 타원 회전)
        from PIL import Image as _Img
        overlay = _Img.new("RGBA", (ICON, ICON), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        rw, rh = int(r * 0.32), int(r)
        for i in range(6):
            angle = math.radians(i * 60)
            petal = _Img.new("RGBA", (ICON, ICON), (0, 0, 0, 0))
            pd = ImageDraw.Draw(petal)
            pd.ellipse((cx - rw, cy - rh, cx + rw, cy + rh), fill=color)
            petal = petal.rotate(math.degrees(angle), center=(cx, cy))
            overlay = _Img.alpha_composite(overlay, petal)
        # 중앙 원
        od.ellipse((cx - r * 0.22, cy - r * 0.22, cx + r * 0.22, cy + r * 0.22), fill=color)
        d._image.paste(overlay, mask=overlay.split()[3])  # type: ignore[attr-defined]
    elif agent == "codex":
        # Codex: 중앙 원 + 6각 외곽선 (OpenAI 스타일 근사)
        pts = [(cx + r * math.cos(math.pi * i / 3 - math.pi / 6),
                cy + r * math.sin(math.pi * i / 3 - math.pi / 6)) for i in range(6)]
        d.polygon(pts, outline=color, width=3)
        inner = [(cx + r * 0.55 * math.cos(math.pi * i / 3 - math.pi / 6),
                  cy + r * 0.55 * math.sin(math.pi * i / 3 - math.pi / 6)) for i in range(6)]
        d.polygon(inner, fill=color)
    elif agent == "agy":
        # AGY: Gemini 스타일 — 위아래로 긴 별 (4각)
        pts_outer = [
            (cx, cy - r), (cx + r * 0.28, cy - r * 0.28),
            (cx + r * 0.6, cy), (cx + r * 0.28, cy + r * 0.28),
            (cx, cy + r), (cx - r * 0.28, cy + r * 0.28),
            (cx - r * 0.6, cy), (cx - r * 0.28, cy - r * 0.28),
        ]
        d.polygon(pts_outer, fill=color)


def _draw_status_icon(d: ImageDraw.ImageDraw, status: str,
                      cx: float, cy: float, color: str) -> None:
    """폰트 글리프에 의존하지 않는 상태 아이콘."""
    if status != "quota":
        return
    # 돋보기 안에 3단계 막대를 넣어 '한도 조회'를 표현한다.
    d.ellipse((cx - 24, cy - 24, cx + 18, cy + 18), outline=color, width=5)
    d.line((cx + 14, cy + 14, cx + 34, cy + 34), fill=color, width=6)
    for x, h in ((cx - 12, 12), (cx - 2, 22), (cx + 8, 31)):
        d.rounded_rectangle((x, cy + 10 - h, x + 6, cy + 10), 2, fill=color)


def _fit(d: ImageDraw.ImageDraw, text: str, size: int, max_w: int,
         path: str = FONT_PATH, *, minimum: int | None = None) -> ImageFont.FreeTypeFont:
    lower_size = 12 if minimum is None else minimum
    while size > lower_size:
        f = _font(path, size)
        if d.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return _font(path, size if minimum is None else max(size, minimum))


def _clip(d: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    """폭을 넘으면 말줄임."""
    if d.textlength(text, font=font) <= max_w:
        return text
    while text and d.textlength(text + "…", font=font) > max_w:
        text = text[:-1]
    return text + "…"


def _render_session(d: ImageDraw.ImageDraw, btn: Button) -> None:
    """세션 타일: 프로젝트 / 제목 / 모델 / 컨텍스트 바 / 상태."""
    pad, w = 16, ICON - 32
    x = pad
    if btn.dot:
        d.ellipse((pad, 18, pad + 8, 26), fill=btn.dot)
        x += 16
    head = _font(BOLD_PATH, 18)
    d.text((x, 22), _clip(d, btn.header, head, ICON - pad - x), font=head,
           fill=btn.header_fg or btn.fg, anchor="lm")
    if btn.title:
        # 제목은 24pt 아래로 작아지지 않는다. 표시하지 않을 크기는
        # 측정하지 않고 바로 24pt에서 말줄임한다.
        f = _fit(d, btn.title, 30, w, BOLD_PATH, minimum=24)
        d.text((ICON / 2, 64), _clip(d, btn.title, f, w), font=f, fill=btn.fg, anchor="mm")
    if btn.sub:
        f = _font(FONT_PATH, 17)
        d.text((ICON / 2, 98), _clip(d, btn.sub, f, w), font=f, fill=btn.muted, anchor="mm")
    if btn.ratio is not None:
        r = max(0.0, min(1.0, btn.ratio))
        f = _font(FONT_PATH, 15)
        d.text((pad, 126), "컨텍스트", font=f, fill=btn.muted, anchor="lm")
        d.text((ICON - pad, 126), f"{r * 100:.0f}%", font=f, fill=btn.fg, anchor="rm")
        d.rounded_rectangle((pad, 138, ICON - pad, 146), 4, fill=btn.track)
        if r > 0:
            d.rounded_rectangle((pad, 138, pad + w * r, 146), 4, fill=btn.accent or btn.fg)
    if btn.footer:
        f = _fit(d, btn.footer, 20, w, BOLD_PATH)
        d.text((ICON / 2, 172), btn.footer, font=f, fill=btn.fg, anchor="mm")


def _render_bars(d: ImageDraw.ImageDraw, btn: Button) -> None:
    lab = _font(FONT_PATH, 18 if btn.agent else 19)
    if btn.agent:
        # 왼쪽 아이콘 + 오른쪽 텍스트
        icon_size, ix, iy = 42, 10, 6
        icon_img = _load_agent_icon(btn.agent, icon_size)
        if icon_img is not None:
            d._image.paste(icon_img, (ix, iy), mask=icon_img.split()[3])  # type: ignore[attr-defined]
        else:
            _draw_agent_icon(d, btn.agent, ix + icon_size // 2, iy + icon_size // 2,
                             icon_size // 2, btn.accent or btn.fg)
        text_x = ix + icon_size + 8
        if btn.header:
            d.text((text_x, iy + icon_size // 2), btn.header,
                   font=_fit(d, btn.header, 21, ICON - text_x - 10, BOLD_PATH), fill=btn.accent or btn.fg, anchor="lm")
    elif btn.header:
        d.text((ICON / 2, 24), btn.header, font=_fit(d, btn.header, 22, ICON - 20), fill=btn.accent or btn.fg, anchor="mm")
    if btn.title:
        title_lines = btn.title.splitlines()
        if btn.agent and len(title_lines) == 2:
            label_font = _font(FONT_PATH, 16)
            value_font = _font(BOLD_PATH, 32)
            parts = [title.split(" ", 1) for title in title_lines]
            for center, (label, value) in zip((ICON * 0.24, ICON * 0.76), parts):
                gap = 4
                label_w = d.textlength(label, font=label_font)
                value_w = d.textlength(value, font=value_font)
                start = center - (label_w + gap + value_w) / 2
                d.text((start, 70), label, font=label_font,
                       fill="#a9b1d6", anchor="lm")
                d.text((start + label_w + gap, 70), value, font=value_font,
                       fill=btn.fg, anchor="lm")
            d.line((98, 61, 98, 79), fill="#8aadf4", width=2)
            y, step, bar_h = 104, 24, 12
        else:
            big_size = (38 if len(btn.title) <= 4 else 30) if btn.agent else (46 if len(btn.title) <= 4 else 34)
            big = _font(BOLD_PATH if btn.agent else FONT_PATH, big_size)
            d.text((ICON / 2, 70), btn.title, font=big, fill=btn.fg, anchor="mm")
            y, step, bar_h = (104, 24, 12) if btn.agent else (112, 26, 14)
    else:
        y, step, bar_h = 54, 36, 14
    label_w = max((d.textlength(b[0], font=lab) for b in btn.bars or []), default=0)
    for bar in btn.bars or []:
        label, ratio, color = bar[:3]
        value = bar[3] if len(bar) > 3 else None
        d.text((12, y + bar_h / 2), label, font=lab, fill="#a9b1d6", anchor="lm")
        x0, x1 = int(12 + label_w + 8), ICON - (68 if value else 14)
        bg_rgb = tuple(int(btn.bg[i:i + 2], 16) for i in (1, 3, 5))
        accent = btn.accent or btn.fg
        accent_rgb = tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5))
        track = tuple(round(bg * 0.65 + fg * 0.35) for bg, fg in zip(bg_rgb, accent_rgb))
        d.rounded_rectangle((x0, y, x1, y + bar_h), bar_h // 2, fill=track)
        if ratio is not None and ratio > 0:
            d.rounded_rectangle((x0, y, x0 + (x1 - x0) * min(1.0, ratio), y + bar_h), bar_h // 2, fill=color)
        if value:
            d.text((ICON - 10, y + bar_h / 2), value, font=lab, fill="#c0caf5", anchor="rm")
        y += step
    if btn.sub:
        sub_y = 169 if btn.agent else min(y + 10, ICON - 16)
        sub_path = BOLD_PATH if btn.agent else FONT_PATH
        sub_font = _fit(d, btn.sub, 19, ICON - 12, sub_path)
        d.text((ICON / 2, sub_y), _clip(d, btn.sub, sub_font, ICON - 12),
               font=sub_font, fill="#ffffff" if btn.agent else "#a9b1d6", anchor="mm")


def _render_stats(d: ImageDraw.ImageDraw, btn: Button) -> None:
    """CPU·메모리 상태 타일: 두 줄의 큰 수치와 하단 페이지 이동."""
    label_font = _font(FONT_PATH, 22)
    value_font = _font(BOLD_PATH, 40)
    for y, (label, value) in zip((43, 91), btn.stats or []):
        d.text((14, y), label, font=label_font, fill="#a9b1d6", anchor="lm")
        d.text((182, y), value, font=value_font, fill="#ffffff", anchor="rm")
    d.text((ICON / 2, 143), btn.title, font=_font(BOLD_PATH, 34),
           fill=btn.fg, anchor="mm")
    if btn.sub:
        d.text((ICON / 2, 180), btn.sub, font=_font(FONT_PATH, 20),
               fill=btn.fg, anchor="mm")


def _render_loading(d: ImageDraw.ImageDraw, btn: Button) -> None:
    """빈 세션 페이지에 표시하는 픽맨 로딩 애니메이션 (타일 간 연속 이동)."""
    text_font = _font(BOLD_PATH, 30)
    if btn.loading_char and btn.loading_index not in btn.loading_eaten:
        d.text((ICON / 2, 104), btn.loading_char,
               font=text_font, fill="#a9b1d6", anchor="mm")
    # 현재 타일뿐 아니라 경계를 건너는 인접 타일에도 픽맨을 그려 끊김을 줄인다.
    delta = btn.loading_phase - btn.loading_index
    if abs(delta) > 1:
        return
    radius = 48
    x = (btn.loading_pos + delta) * ICON
    y = 104
    if x + radius < 0 or x - radius > ICON:
        return
    # 입 각도: 0~3 단계를 부드럽게 왕복 (0=닫힘, 2=최대 열림)
    half_angle = (8, 28, 46, 28)[btn.loading_mouth_phase % 4]
    if btn.loading_facing > 0:
        start, end = half_angle, 360 - half_angle
    else:
        start, end = 180 + half_angle, 180 - half_angle
    d.pieslice((x - radius, y - radius, x + radius, y + radius),
               start, end, fill="#f6c945", outline="#d3a62a", width=4)
    eye_x = x + (radius * 0.28 if btn.loading_facing > 0 else -radius * 0.28)
    d.ellipse((eye_x - 5, y - radius * 0.55, eye_x + 5,
               y - radius * 0.38), fill="#14151c")


def render_icon(btn: Button) -> bytes:
    if btn.image is not None:
        return btn.image
    img = Image.new("RGB", (ICON, ICON), btn.bg)
    d = ImageDraw.Draw(img)
    if btn.fill is not None and btn.fill > 0:
        top = int(ICON * (1 - min(1.0, btn.fill)))
        d.rectangle((0, top, ICON, ICON), fill=btn.fill_color)
    if btn.loading:
        _render_loading(d, btn)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    if btn.border:
        d.rounded_rectangle((2, 2, ICON - 3, ICON - 3), 18, outline=btn.border, width=5)
    if btn.footer:
        _render_session(d, btn)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    if btn.stats:
        _render_stats(d, btn)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    if btn.bars:
        _render_bars(d, btn)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    big = _font(FONT_PATH, 52 if len(btn.title) <= 5 else 34)
    small = _font(FONT_PATH, 24)
    if btn.agent:
        icon_size, ix, iy = 54, 10, 8
        icon_img = _load_agent_icon(btn.agent, icon_size)
        if icon_img is not None:
            d._image.paste(icon_img, (ix, iy), mask=icon_img.split()[3])  # type: ignore[attr-defined]
        else:
            _draw_agent_icon(d, btn.agent, ix + icon_size // 2, iy + icon_size // 2,
                             icon_size // 2, btn.accent or btn.fg)
    if btn.header:
        x = ICON / 2 if not btn.agent else 142
        d.text((x, 26), btn.header, font=_fit(d, btn.header, 22, ICON - 20), fill=btn.header_fg or btn.accent or btn.fg, anchor="mm")
    if btn.status_icon:
        _draw_status_icon(d, btn.status_icon, ICON / 2, 90, btn.accent or btn.fg)
        if btn.sub:
            d.text((ICON / 2, 148), btn.sub, font=_fit(d, btn.sub, small.size, ICON - 14),
                   fill="#a9b1d6", anchor="mm")
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()
    d.text((ICON / 2, 84), btn.title, font=_fit(d, btn.title, big.size, ICON - 16), fill=btn.fg, anchor="mm")
    if btn.sub:
        d.text((ICON / 2, 134), btn.sub, font=_fit(d, btn.sub, small.size, ICON - 14), fill="#a9b1d6" if btn.fg == "#ffffff" else btn.fg, anchor="mm")
    if btn.ratio is not None:
        r = max(0.0, min(1.0, btn.ratio))
        d.rounded_rectangle((16, 160, ICON - 16, 176), 8, fill="#3a3a4a")
        if r > 0:
            d.rounded_rectangle((16, 160, 16 + (ICON - 32) * r, 176), 8, fill=btn.accent or "#7aa2f7")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _frame(cmd: int, length: int, data: bytes) -> bytes:
    if len(data) > PACKET - HEADER:
        raise ValueError("data too large for one frame")
    head = b"\x7c\x7c" + cmd.to_bytes(2, "big") + length.to_bytes(4, "little")
    return (head + data).ljust(PACKET, b"\x00")


def _payload_safe(payload: bytes) -> bool:
    return all(payload[i] not in (0x00, 0x7C) for i in range(PACKET - HEADER, len(payload), PACKET))


def build_zip(buttons: dict[int, Button], small_png: bytes | None = None) -> bytes:
    icons: dict[str, bytes] = {}
    manifest: dict[str, dict] = {}
    for idx, btn in buttons.items():
        col, row = idx % COLS, idx // COLS
        png = render_icon(btn)
        name = f"Images/{hashlib.sha1(png).hexdigest()[:16]}.png"
        icons[name] = png
        manifest[f"{col}_{row}"] = {"State": 0, "ViewParam": [{"Icon": name, "Text": ""}]}
    if small_png:
        name = f"Images/{hashlib.sha1(small_png).hexdigest()[:16]}.png"
        icons[name] = small_png
        manifest["3_2"] = {"State": 0, "SmallViewMode": SMALL_BACKGROUND, "ViewParam": [{"Icon": name, "Text": ""}]}

    dummy = ""
    for _ in range(200):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as z:
            if dummy:
                z.writestr("dummy.txt", dummy)
            z.writestr("manifest.json", json.dumps(manifest, separators=(",", ":")))
            for name, data in icons.items():
                z.writestr(name, data)
        payload = buf.getvalue()
        if _payload_safe(payload):
            return payload
        dummy += "".join(random.choices(string.ascii_letters, k=8))
    raise RuntimeError("could not build firmware-safe zip")


class D200:
    def __init__(self) -> None:
        self.dev = self._open_device()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.disconnected = threading.Event()
        self._write_queue: queue.Queue[tuple[list[bytes], bool]] = queue.Queue(maxsize=32)
        self._write_started_at = 0.0
        self._write_in_flight = False
        self.stats: Counter = Counter()  # 진단용: 대시보드가 주기적으로 읽고 비운다
        self._screen_packets: list[bytes] | None = None
        self._screen_written_at = 0.0
        self._screen_retried = False
        self._screen_ack: Callable[[], None] | None = None
        self._screen_lock = threading.Lock()
        self._writer = threading.Thread(
            target=self._write_loop,
            args=(self.dev, self._lock, self._stop, self._write_queue),
            name="agentmon-d200-writer",
            daemon=True,
        )
        self._writer.start()
        self._reader: threading.Thread | None = None
        self._small = "1|0|0|00:00:00|0"
        self.on_event: Callable[[InputEvent], None] | None = None
        self.on_info: Callable[[str], None] | None = None

    @staticmethod
    def _open_device():
        info = next((d for d in hid.enumerate(VID, PID) if d["interface_number"] == 0), None)
        if not info:
            raise RuntimeError("D200 을 찾지 못했어요 (USB 연결과 Ulanzi Studio 종료를 확인하세요)")
        dev = hid.device()
        dev.open_path(info["path"])
        return dev

    def _write(self, packets: list[bytes], screen: bool = False) -> bool:
        if self._stop.is_set():
            return False
        try:
            self._write_queue.put_nowait((packets, screen))
        except queue.Full:
            self.stats["drop"] += 1
            return False
        return True

    def _write_loop(self, dev, lock: threading.Lock, stop: threading.Event,
                    write_queue: queue.Queue[tuple[list[bytes], bool]]) -> None:
        while not stop.is_set():
            try:
                packets, screen = write_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if stop is self._stop:
                self._write_started_at = time.monotonic()
                self._write_in_flight = True
            started = time.monotonic()
            try:
                with lock:
                    for p in packets:
                        if stop.is_set():
                            return
                        # hidapi 는 실패해도 예외 없이 음수를 돌려줄 수 있다
                        if dev.write(b"\x00" + p) < 0:
                            # 일부 패킷만 전송된 화면은 재연결 뒤 전체를 복원한다.
                            self.stats["fail"] += 1
                            if stop is self._stop:
                                self.disconnected.set()
                            stop.set()
                            return
                        self.stats["packets"] += 1
                if screen:
                    with self._screen_lock:
                        if not stop.is_set() and self._screen_packets is packets:
                            self._screen_written_at = time.monotonic()
                self.stats["write_max_ms"] = max(
                    self.stats["write_max_ms"], int((time.monotonic() - started) * 1000))
            except (OSError, ValueError) as e:
                print(f"{time.strftime('%H:%M:%S')} D200 쓰기 오류: {e}", flush=True)
                if stop is self._stop:
                    self.disconnected.set()
                stop.set()
                return
            finally:
                if stop is self._stop:
                    self._write_in_flight = False

    def busy(self) -> bool:
        """보낸 화면을 덱이 아직 처리하지 못했는지. 응답이 없으면 ACK_WAIT_SEC 뒤 다시 시도한다."""
        with self._screen_lock:
            return self._screen_packets is not None and (
                not self._screen_written_at or time.monotonic() - self._screen_written_at < ACK_WAIT_SEC)

    def screen_timed_out(self) -> bool:
        with self._screen_lock:
            return bool(self._screen_written_at
                        and time.monotonic() - self._screen_written_at >= ACK_WAIT_SEC)

    def write_stalled(self) -> bool:
        """USB 쓰기가 장시간 끝나지 않았는지 반환한다."""
        return self._write_in_flight and time.monotonic() - self._write_started_at >= WRITE_STALL_SEC

    def reconnect(self) -> bool:
        """현재 프로세스 안에서 정지한 HID 핸들을 닫고 D200을 다시 연결한다."""
        old_stop = self._stop
        old_dev = self.dev
        old_writer = self._writer
        if old_dev is not None:
            with self._screen_lock:
                old_stop.set()
                self._screen_packets = None
                self._screen_written_at = 0.0
                self._screen_retried = False
                self._screen_ack = None
            # 쓰기·읽기 중인 핸들은 두 스레드가 종료된 뒤 닫는다.
            threading.Thread(
                target=self._retire, args=(old_dev, old_writer, self._reader), daemon=True
            ).start()
            self.dev = None

        try:
            new_dev = self._open_device()
        except (OSError, RuntimeError, ValueError):
            self.disconnected.set()
            return False

        self.dev = new_dev
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.disconnected.clear()
        self._write_queue = queue.Queue(maxsize=32)
        self._write_started_at = 0.0
        self._write_in_flight = False
        self._writer = threading.Thread(
            target=self._write_loop,
            args=(self.dev, self._lock, self._stop, self._write_queue),
            name="agentmon-d200-writer",
            daemon=True,
        )
        self._writer.start()
        self.start()
        return True

    @staticmethod
    def _retire(dev, *threads: threading.Thread | None) -> None:
        for t in threads:
            if t is not None:
                t.join()
        try:
            dev.close()
        except (OSError, ValueError):
            pass

    def send(self, cmd: int, data: bytes) -> None:
        self._write([_frame(cmd, len(data), data)])

    def set_brightness(self, percent: int) -> None:
        self.send(CMD_BRIGHTNESS, str(max(0, min(100, percent))).encode())

    def set_small_window(self, mode: int = 1, cpu: int = 0, mem: int = 0, gpu: int = 0) -> None:
        self._small = f"{mode}|{cpu}|{mem}|{time.strftime('%H:%M:%S')}|{gpu}"
        self.send(CMD_SMALL_WINDOW, self._small.encode())

    def set_buttons(self, buttons: dict[int, Button], partial: bool = False,
                    small_png: bytes | None = None, on_ack: Callable[[], None] | None = None) -> bool:
        payload = build_zip(buttons, small_png)
        cmd = CMD_PARTIAL_UPDATE if partial else CMD_SET_BUTTONS
        first = payload[: PACKET - HEADER]
        packets = [_frame(cmd, len(payload), first)]
        for off in range(PACKET - HEADER, len(payload), PACKET):
            packets.append(payload[off : off + PACKET].ljust(PACKET, b"\x00"))
        with self._screen_lock:
            if self._screen_packets is not None:
                if not self._screen_written_at or time.monotonic() - self._screen_written_at < ACK_WAIT_SEC:
                    return False
                if self._screen_retried:
                    self.stats["ack_timeout"] += 1
                    self.disconnected.set()
                    self._stop.set()
                    return False
            if not self._write(packets, screen=True):
                return False
            self._screen_retried = self._screen_packets is not None
            self._screen_packets = packets
            self._screen_written_at = 0.0
            self._screen_ack = on_ack
        METRICS.add("d200_button_transfers")
        self.stats["partial" if partial else "full"] += 1
        self.stats["bytes"] += len(payload)
        return True

    def _parse(self, r: bytes, stop: threading.Event) -> None:
        if len(r) < HEADER or r[0] != 0x7C or r[1] != 0x7C:
            return
        cmd = int.from_bytes(r[2:4], "big")
        length = int.from_bytes(r[4:8], "little")
        data = r[HEADER : HEADER + length]
        self.stats[f"in_{cmd:04x}"] += 1  # 덱이 보내온 것
        if cmd == IN_BUTTONS_ACK:
            with self._screen_lock:
                if stop.is_set():
                    return
                if self._screen_ack is not None:
                    self._screen_ack()
                    self._screen_ack = None
                self._screen_packets = None
                self._screen_written_at = 0.0
                self._screen_retried = False
        if cmd == IN_BUTTON and len(data) >= 4:
            kind = "encoder" if data[2] == 0x02 else "button"
            action = {0x01: "press", 0x02: "left", 0x03: "right"}.get(data[3], "release")
            if self.on_event:
                self.on_event(InputEvent(data[1], kind, action, data[0]))
        elif cmd == IN_DEVICE_INFO and self.on_info:
            self.on_info(data.split(b"\x00")[0].decode("ascii", "replace"))

    def _read_loop(self, dev, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                r = dev.read(PACKET, 100)
            except (OSError, ValueError):
                if stop is self._stop:
                    self.disconnected.set()
                stop.set()
                return
            if r and not stop.is_set():
                self._parse(bytes(r), stop)

    def _keepalive_loop(self, stop: threading.Event) -> None:
        while not stop.wait(5):
            if stop is not self._stop:
                return
            mode = int(self._small.split("|")[0])
            self.set_small_window(mode)

    def start(self) -> None:
        self._reader = threading.Thread(
            target=self._read_loop, args=(self.dev, self._stop), daemon=True
        )
        self._reader.start()
        threading.Thread(
            target=self._keepalive_loop, args=(self._stop,), daemon=True
        ).start()

    def close(self) -> None:
        self._stop.set()
        if self.dev is None:  # 재연결 실패: 옛 핸들은 _retire 가 닫는다
            return
        threads = [t for t in (self._writer, self._reader) if t is not None]
        for t in threads:
            t.join(0.2)
        if not any(t.is_alive() for t in threads):
            self.dev.close()
