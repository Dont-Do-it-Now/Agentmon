"""세션이 없을 때 표시하는 픽맨 로딩 애니메이션."""

from __future__ import annotations

from d200 import Button

_TEXT_TILES = (1, 2, 3, 4, 6)
_TEXT = dict(zip(_TEXT_TILES, "불러오는중"))


class PacmanLoading:
    def __init__(self, count: int) -> None:
        self.count = count
        self.index = 0
        self.facing = 1
        self.mouth_phase = 0

    @property
    def signature(self) -> tuple[int, int, int]:
        return self.index, self.facing, self.mouth_phase

    def tick(self, active: bool) -> None:
        if not active:
            return
        if self.index in _TEXT_TILES:
            self.mouth_phase = (self.mouth_phase + 1) % 4
            if self.mouth_phase != 0:
                return
        else:
            self.mouth_phase = 0
        next_index = self.index + self.facing
        if next_index < 0 or next_index >= self.count:
            self.facing *= -1
            return
        self.index = next_index

    def button(self, index: int) -> Button:
        if self.facing > 0:
            eaten = tuple(i for i in _TEXT_TILES if i <= self.index)
        else:
            eaten = tuple(i for i in _TEXT_TILES if i >= self.index)
        return Button(bg="#14151c", loading=True, loading_phase=self.index,
                       loading_index=index, loading_target=self.index,
                       loading_facing=self.facing,
                       loading_mouth_phase=self.mouth_phase,
                       loading_char=_TEXT.get(index, ""),
                       loading_eaten=eaten)
