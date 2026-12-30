"""세션이 없을 때 표시하는 픽맨 로딩 애니메이션."""

from __future__ import annotations

from d200 import Button

_TEXT_TILES = (1, 2, 3, 4, 6)
_TEXT = dict(zip(_TEXT_TILES, "불러오는중"))


class PacmanLoading:
    _STEPS_PER_TILE = 4

    def __init__(self, count: int) -> None:
        self.count = count
        self.index = 0
        self.facing = 1
        self.mouth_phase = 0
        self.substep = 0

    @property
    def pos(self) -> float:
        """현재 타일 내 가로 위치 (0.0 ~ 1.0)."""
        frac = (self.substep + 0.5) / self._STEPS_PER_TILE
        return frac if self.facing > 0 else 1.0 - frac

    @property
    def signature(self) -> tuple[int, int, int, int]:
        return self.index, self.facing, self.mouth_phase, self.substep

    def tick(self, active: bool) -> None:
        if not active:
            return
        self.mouth_phase = (self.mouth_phase + 1) % 4
        self.substep += 1
        if self.substep < self._STEPS_PER_TILE:
            return
        self.substep = 0
        next_index = self.index + self.facing
        if next_index < 0 or next_index >= self.count:
            self.facing *= -1
            return
        self.index = next_index

    def button(self, index: int) -> Button:
        pos = self.pos
        if self.facing > 0:
            eaten = tuple(
                i for i in _TEXT_TILES
                if i < self.index or (i == self.index and pos >= 0.5)
            )
        else:
            eaten = tuple(
                i for i in _TEXT_TILES
                if i > self.index or (i == self.index and pos <= 0.5)
            )
        char = _TEXT.get(index, "") if index not in eaten else ""
        if abs(index - self.index) > 1:
            return Button(bg="#14151c", loading=bool(char), loading_phase=-2, loading_char=char)
        return Button(bg="#14151c", loading=True, loading_phase=self.index,
                       loading_index=index, loading_target=self.index,
                       loading_facing=self.facing,
                       loading_mouth_phase=self.mouth_phase,
                       loading_pos=pos,
                       loading_char=char)
