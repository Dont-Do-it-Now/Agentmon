"""오른쪽 넓은 칸(458x196px) — Claude / Codex / AGY 사용량 패널."""

from __future__ import annotations

import io
import os
import platform
from datetime import datetime
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from agents.base import aware_reset, display_used_percent, remaining_seconds

W, H = 458, 196

if platform.system() == "Windows":
    _WIN = os.path.join(os.environ.get("SystemRoot", "C:/Windows"), "Fonts")
    _REG = os.path.join(_WIN, "malgun.ttf")
    _BOLD = os.path.join(_WIN, "malgunbd.ttf")
else:
    _REG = "/System/Library/Fonts/AppleSDGothicNeo.ttc"
    _BOLD = _REG


@lru_cache(maxsize=32)
def _f(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(_BOLD if bold else _REG, size)


@lru_cache(maxsize=128)
def _bar_palette(color: str, track: str) -> tuple[int, int, int]:
    bg_rgb = tuple(int(track[i:i + 2], 16) for i in (1, 3, 5))
    color_rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    return tuple(round(bg * 0.65 + fg * 0.35) for bg, fg in zip(bg_rgb, color_rgb))


def _bar(d: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int,
         ratio: float | None, color: str, track: str) -> None:
    d.rounded_rectangle((x0, y0, x1, y1), 5, fill=_bar_palette(color, track))
    if ratio and ratio > 0:
        w = int((x1 - x0) * min(1.0, ratio))
        if w > 0:
            d.rounded_rectangle((x0, y0, x0 + w, y1), 5, fill=color)


def _until(dt: datetime | None) -> str:
    sec = remaining_seconds(dt)
    if sec is None:
        return ""
    if sec <= 0:
        return "리셋됨"
    h, rem = divmod(int(sec), 3600)
    m = rem // 60
    return f"{h}h{m:02d}m" if h else f"{m}m"


def _until_ko(dt: datetime | None) -> str:
    """초기화까지 남은 시간."""
    sec = remaining_seconds(dt)
    if sec is None:
        return ""
    if sec <= 0:
        return "초기화됨"
    h, rem = divmod(int(sec), 3600)
    m = rem // 60
    return f"{h}시간 {m}분" if h else f"{m}분"


def _reset_time_ko(dt: datetime | None) -> str:
    """현지 시간 기준 초기화 시각."""
    if not aware_reset(dt):
        return ""
    try:
        return dt.astimezone().strftime("초기화 %H시 %M분")
    except (ValueError, OverflowError, TypeError, OSError):
        return ""


def _draw_quota_icon(d: ImageDraw.ImageDraw, cx: int, cy: int, color: str) -> None:
    d.ellipse((cx - 20, cy - 20, cx + 15, cy + 15), outline=color, width=4)
    d.line((cx + 12, cy + 12, cx + 29, cy + 29), fill=color, width=5)
    for x, h in ((cx - 10, 10), (cx - 1, 18), (cx + 8, 26)):
        d.rounded_rectangle((x, cy + 8 - h, x + 5, cy + 8), 2, fill=color)


def render_usage_panel_wide(rows: list[tuple]) -> bytes:
    """사용량 대시보드 넓은 패널 (458x196) — 에이전트당 한 줄, 가장 짧은 창(5H)만 크게.

    rows: (이름, 색, 배경색, limits, model_windows) 목록.
    model_windows 는 agy의 (Gemini 5H, Claude 5H)이며 없을 수 있다.
    """
    img = Image.new("RGB", (W, H), "#0a0b10")
    d = ImageDraw.Draw(img)

    RH = H // max(3, len(rows))  # 행 높이 (3행이면 ~65px)
    NW = 78  # 이름 영역 너비

    for row_i, row in enumerate(rows):
        name, color, bg, limits = row[:4]
        model_windows = row[4] if len(row) > 4 else None
        y0 = row_i * RH
        cy = y0 + RH // 2
        # 구분선
        if row_i:
            d.line([(8, y0), (W - 8, y0)], fill="#1e2235", width=1)
        # 이름
        d.text((12, cy), name, font=_f(17, bold=True), fill=color, anchor="lm")

        # 가장 짧은 창(5H)만 크게: 남은 % / 바 / 초기화까지 남은 시간 (주간은 하단 타일에 있다)
        known = [l for l in limits if display_used_percent(l.window) is not None]
        lim = min(known, key=lambda l: l.hours) if known else None
        if lim is None:
            alt = next((l.alt for l in limits if l.alt), "") or "▶ 실행 필요"
            if alt == "한도 조회":
                _draw_quota_icon(d, W // 2 - 58, cy, color)
                d.text((W // 2 - 18, cy), alt, font=_f(20, bold=True), fill="#c0caf5", anchor="lm")
            elif alt.startswith("↪"):
                d.text((W // 2, cy), alt, font=_f(20, bold=True), fill="#c0caf5", anchor="mm")
            else:
                d.text((NW + 6, cy), alt, font=_f(20, bold=True), fill="#565f89", anchor="lm")
            continue
        left = 100 - display_used_percent(lim.window)
        has_model_values = model_windows and any(
            display_used_percent(w) is not None for w in model_windows)
        if has_model_values:
            values = [(label, 100 - display_used_percent(w))
                      for label, w in (("G", model_windows[0]), ("C", model_windows[1]))
                      if display_used_percent(w) is not None]
            for line, (label, value) in enumerate(values[:2]):
                y = cy - 11 + line * 22
                d.text((NW - 22, y), label, font=_f(15),
                       fill="#a9b1d6", anchor="lm")
                d.text((NW + 4, y), f"{value:.0f}%",
                       font=_f(25, bold=True), fill="#ffffff", anchor="lm")
        else:
            d.text((NW + 4, cy), f"{left:.0f}%", font=_f(34, bold=True), fill="#ffffff", anchor="lm")
        # 창 이름은 길이로 통일 (Codex '300분' → '5H')
        tag = f"{lim.hours:g}H" if lim.hours < 24 else lim.label
        d.text((190, cy - 12), f"{tag} 남음", font=_f(14, bold=True), fill="#a9b1d6", anchor="lm")
        _bar(d, 190, cy + 3, 300, cy + 17, left / 100, color, bg)
        d.text((W - 12, cy - 9), f"남은 시간 {_until_ko(lim.window.resets_at) or '-'}",
               font=_f(16, bold=True), fill="#ffffff", anchor="rm")
        d.text((W - 12, cy + 15), _reset_time_ko(lim.window.resets_at),
               font=_f(16, bold=True), fill="#c0caf5", anchor="rm")

    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
