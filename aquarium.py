"""세션이 없는 idle 상태에 띄우는 픽셀아트 어항.

위 두 줄 10칸(0~9)을 한 화면으로 쓴다. 9번 칸에는 CPU/MEM 을 희미하게 겹친다.
움직임은 전부 frame 번호의 함수다.
"""

from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw

from d200 import BOLD_PATH, COLS, ICON, Button, _font

_TILES = 10
_STATS_TILE = 9
_SCALE = 4                      # 도트 1개 = 화면 4px
_CELL = ICON // _SCALE
_W, _H = _CELL * COLS, _CELL * (_TILES // COLS)


def _sprite(rows: tuple[str, ...], palette: dict[str, str]) -> Image.Image:
    """문자 도안 → 오른쪽을 보는 RGBA 스프라이트. palette 에 없는 문자는 투명."""
    img = Image.new("RGBA", (max(map(len, rows)), len(rows)))
    d = ImageDraw.Draw(img)
    for y, row in enumerate(rows):
        for x, ch in enumerate(row):
            if ch in palette:
                d.point((x, y), fill=palette[ch])
    return img


def _fish(body: str, fin: str) -> Image.Image:
    return _sprite((
        "....ff.....",
        "f..bbbbb...",
        "ff.bbbbbbb.",
        "fffbbbbbkbb",
        "ff.bbbbbbb.",
        "f..bbbbb...",
        "....ff.....",
    ), {"b": body, "f": fin, "k": "#10131f"})


_FISH = [_fish(*c) for c in (
    ("#ff9e3d", "#ffd166"), ("#f7768e", "#c0486a"), ("#7ee0c3", "#3fa58c"),
    ("#e8e8f0", "#ff9e3d"), ("#bb9af7", "#7d5fc4"), ("#ffd84d", "#d9a21b"),
)]
# (스프라이트, 시작 x, y, 프레임당 이동 도트. 음수면 왼쪽으로)
_SCHOOL = (
    (0, 10, 12, 1.1), (1, 90, 30, -0.8), (2, 150, 52, 0.6), (3, 200, 18, -1.3),
    (4, 60, 66, 0.9), (5, 120, 8, -0.5), (0, 220, 44, 0.7), (2, 30, 40, -1.0),
)

_TURTLE = _sprite((
    "......sssss......",
    "....ssdssdsss....",
    "...sdssssssdss...",
    "..sssssdsssssss.gg.",
    ".gsssssssssssssgggkg",
    "....gg......gg..ggg.",
    "...gg........gg.....",
), {"s": "#4f8f4a", "d": "#35692f", "g": "#a8c66c", "k": "#10131f"})

_SHARK = _sprite((
    "...............g..............",
    "..g...........ggg.............",
    "..gg.........ggggg............",
    "...ggg...gggggggggggggg.......",
    "....ggggggggggggggggggggkgg...",
    "...gggwwwwwwwwwwwwwwggggggggg.",
    "..gg......wwwwwwwwwwwwwwwwww..",
    "..g..........gg...............",
), {"g": "#7f8fa6", "w": "#d5dbe6", "k": "#10131f"})

_WHALE = _sprite((
    "bb....................................",
    "bbb.............bbbbbbbbbbbbb.........",
    ".bbb.........bbbbbbbbbbbbbbbbbbb......",
    "..bbb......bbbbbbbbbbbbbbbbbbbbbbb....",
    "...bbbb..bbbbbbbbbbbbbbbbbbbbbbbbbb...",
    "...bbbbbbbbbbbbbbbbbbbbbbbbbbbbkbbbb..",
    "..bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.",
    "..bb....bbbbbbbbbbbbbbwwwwwwwwwwwwwww.",
    ".bb........wwwwwwwwwwwwwwwwwwwwwwwww..",
    "..............wwwwbbbwwwwwwwwwwwww....",
    "...................bbb................",
), {"b": "#4a7fc4", "w": "#c4d8f0", "k": "#10131f"})

# 가오리: 위에서 본 마름모꼴과 긴 꼬리. 두 장을 번갈아 날개를 젓는다
_RAY = tuple(_sprite(rows, {"r": "#a28fc4", "d": "#6f5c93", "k": "#10131f"}) for rows in (
    (".............rr..........",
     ".............rrrr........",
     "............rrrrrr.......",
     "...........rrrrrrrr......",
     "..........rrrdrrrrrr.....",
     ".........rrrrrrrdrrkr....",
     "dddddddddrrrrdrrrrrrrrr..",
     ".........rrrrrrrdrrkr....",
     "..........rrrdrrrrrr.....",
     "...........rrrrrrrr......",
     "............rrrrrr.......",
     ".............rrrr........",
     ".............rr.........."),
    (".........................",
     ".........................",
     "............rrr..........",
     "...........rrrrr.........",
     "..........rrrdrrrr.......",
     ".........rrrrrrrdrrkr....",
     "dddddddddrrrrdrrrrrrrrr..",
     ".........rrrrrrrdrrkr....",
     "..........rrrdrrrr.......",
     "...........rrrrr.........",
     "............rrr..........",
     ".........................",
     "........................."),
))

_ANGEL = _sprite((
    "....yy.....",
    "....yky....",
    "...yykyy...",
    "y..ykykyy..",
    "yyyykykyKy.",
    "y..ykykyy..",
    "...yykyy...",
    "....yky....",
    "....yy.....",
), {"y": "#f4e285", "k": "#4a4a6a", "K": "#10131f"})

_CLOWN = _sprite((
    "....ooo....",
    "o..wooowo..",
    "oo.wooowoo.",
    "ooowooowoko",
    "oo.wooowoo.",
    "o..wooowo..",
    "....ooo....",
), {"o": "#ff7b25", "w": "#ffffff", "k": "#10131f"})

_TETRA = _sprite(("c.bbb.", "ccrrkb", "c.bbb."), {"b": "#5fd7ff", "c": "#2f8fb5", "r": "#ff5c7a", "k": "#10131f"})

_PUFFER = tuple(_sprite(rows, {"p": "#d8b45a", "w": "#f3ead0", "s": "#8a6a2a", "k": "#10131f"}) for rows in (
    (".............",
     ".............",
     "....ppppp....",
     "s..pppppkp...",
     "sspppppppppp.",
     "s..wwwwwwww..",
     "....wwwww....",
     ".............",
     "............."),
    ("..s..s..s....",
     "....ppppp....",
     ".sppppppppps.",
     "s.ppppppkpp..",
     "sspppppppppps",
     "s.wwwwwwwww..",
     ".swwwwwwwwws.",
     "....wwwww....",
     "..s..s..s...."),
))

_SEAHORSE = _sprite((
    "..ooo..",
    ".ookoo.",
    ".oo.ooo",
    "..oo...",
    "f.ooo..",
    "ffoooo.",
    "f.oooo.",
    "...ooo.",
    "...oo..",
    "..oo...",
    "..o..o.",
    "..o..o.",
    "...oo..",
), {"o": "#f2a33c", "f": "#ffd98a", "k": "#10131f"})

_OCTOPUS = tuple(_sprite(rows, {"o": "#d9596f", "w": "#ffffff", "k": "#10131f"}) for rows in (
    ("...ooooo...",
     "..ooooooo..",
     ".ooooooooo.",
     ".owkooowko.",
     ".ooooooooo.",
     "..ooooooo..",
     ".o.o.o.o.o.",
     "o..o.o.o..o"),
    ("...ooooo...",
     "..ooooooo..",
     ".ooooooooo.",
     ".owkooowko.",
     ".ooooooooo.",
     "..ooooooo..",
     "..o.o.o.o..",
     "..o.o.o.o.."),
))

_CRAB = tuple(_sprite(rows, {"r": "#e4572e", "k": "#10131f"}) for rows in (
    ("rr.......rr", "r..k...k..r", ".r.rrrrr.r.", "..rrrrrrr..", "..rrrrrrr..", ".r.r...r.r."),
    ("r.r.....r.r", "rrrk...krrr", ".r.rrrrr.r.", "..rrrrrrr..", "..rrrrrrr..", "..r.r.r.r.."),
))

def _jelly(cap: str, shine: str, tail: str) -> tuple[Image.Image, ...]:
    """갓을 펼친 모양과 오므린 모양."""
    return tuple(_sprite(rows, {"j": cap, "s": shine, "t": tail}) for rows in (
        ("....jjjjj....", "..jjssjjjjj..", ".jjsjjjjjjjj.", "jjjjjjjjjjjjj", "jj.jj.j.jj.jj",
         "..t..t.t..t..", ".t..t..t..t..", ".t..t...t..t.", "..t..t.t..t..", "..t..t.t..t..", ".t......t...."),
        (".....jjj.....", "...jjsjjjj...", "..jjsjjjjjj..", "..jjjjjjjjj..", "..jjjjjjjjj..",
         "...j.j.j.j...", "...t.t.t.t...", "...t.t.t.t...", "....t.t.t....", "....t.t.t....", "....t...t...."),
    ))


# (스프라이트, x, y, 위아래 진폭, 위상)
_JELLIES = (
    (_jelly("#f2a7d8", "#ffe0f4", "#c77fc9"), 130, 24, 14, 0),
    (_jelly("#9fc8ff", "#e6f2ff", "#6f8fd8"), 48, 40, 18, 2),
    (_jelly("#c9a5ff", "#efe2ff", "#9a78d6"), 205, 16, 10, 4),
)


def _background() -> Image.Image:
    img = Image.new("RGB", (_W, _H), "#0b2a4a")
    d = ImageDraw.Draw(img)
    for i, color in enumerate(("#155e86", "#12517a", "#10456c", "#0e395e", "#0c3054")):
        d.rectangle((0, i * 14, _W, i * 14 + 13), fill=color)
    for x in range(_W):
        d.line((x, _H - 8 + round(2 * math.sin(x / 17)), x, _H), fill="#b99a62")
    for x in range(3, _W, 11):
        d.point((x, _H - 2 - x % 4), fill="#8f7446")
    return img


_BACKGROUND = _background()


class Aquarium:
    def __init__(self) -> None:
        self.frame = 0
        self._tile_cache: dict[int, tuple[tuple, Button]] = {}

    def tick(self) -> None:
        self.frame += 1

    @staticmethod
    def _paste(img: Image.Image, sprite: Image.Image, x: float, y: float, left: bool = False) -> None:
        if left:
            sprite = sprite.transpose(Image.FLIP_LEFT_RIGHT)
        img.paste(sprite, (round(x), round(y)), sprite)

    @staticmethod
    def _swim(start: float, speed: float, t: int, width: int) -> float:
        """화면 밖으로 완전히 나간 뒤 반대쪽에서 다시 들어온다."""
        return (start + speed * t) % (_W + width) - width

    def _scene(self) -> Image.Image:
        t = self.frame
        img = _BACKGROUND.copy()
        d = ImageDraw.Draw(img)

        for n, (x, height) in enumerate(((8, 34), (14, 24), (76, 18), (170, 28), (177, 40), (232, 22))):
            color = "#2f9e6b" if n % 2 else "#4bbf73"
            points = [(x + round(3 * math.sin(t / 7 + n + i / 5) * i / height), _H - 6 - i)
                      for i in range(height)]
            d.line(points, fill=color, width=2)

        for n, x in enumerate((24, 27, 112, 190, 193, 215)):
            y = _H - 10 - (t * (0.8 + n % 3 * 0.3) + n * 31) % _H
            bx = x + round(math.sin(t / 4 + n) * 1.5)
            d.ellipse((bx, y, bx + 2, y + 2), outline="#a9d8f0")

        # 고래는 2분마다 오른쪽에서 왼쪽으로 천천히 지나가며 물을 뿜는다 (물고기 뒤)
        whale_at = t % 600
        if whale_at < 420:
            x, y = _W - whale_at * 0.7, 20 + 4 * math.sin(t / 30)
            self._paste(img, _WHALE, x, y, left=True)
            if t % 50 < 15:  # 뒤집힌 스프라이트의 머리(왼쪽) 위
                for i in range(t % 50 // 3 + 1):
                    d.point((x + 9 - i, y - i * 2), fill="#d8efff")
                    d.point((x + 9 + i, y - i * 2), fill="#d8efff")

        # 해파리: 오므릴 때 솟고 천천히 가라앉으며 왼쪽으로 떠간다
        for frames, x, y, amp, phase in _JELLIES:
            beat = t // 6 + phase
            self._paste(img, frames[beat % 2], self._swim(x, -0.15, t, 13),
                        y + amp * math.sin(t / 20 + phase) - (2 if beat % 2 else 0))
        self._paste(img, _TURTLE, self._swim(40, 0.35, t, 20), 58 + 5 * math.sin(t / 25))

        # 다른 어종: (스프라이트, x, y, 속도)
        for sprite, x, y, speed in (
            (_RAY[t // 6 % 2], 180, 58, -0.45),
            (_ANGEL, 30, 22, 0.4),
            (_CLOWN, 100, 72, -0.55),
            (_PUFFER[1 if t % 150 < 40 else 0], 210, 34, 0.25),  # 30초마다 가시를 세운다
        ):
            self._paste(img, sprite, self._swim(x, speed, t, sprite.width),
                        y + 3 * math.sin(t / 15 + x), left=speed < 0)

        # 테트라 떼
        for n, (dx, dy) in enumerate(((0, 0), (8, -4), (9, 5), (17, 1), (25, -3), (24, 6))):
            self._paste(img, _TETRA, self._swim(70 + dx, 1.0, t, 40),
                        44 + dy + 4 * math.sin(t / 12 + n))

        # 해마는 수초 옆에서 위아래로, 문어는 바닥을 천천히 기어 다닌다
        self._paste(img, _SEAHORSE, 160, 68 + 3 * math.sin(t / 11))
        crawl = (t // 5) % 80
        self._paste(img, _OCTOPUS[t // 5 % 2], 45 + min(crawl, 80 - crawl), _H - 14)

        for n, (kind, x, y, speed) in enumerate(_SCHOOL):
            self._paste(img, _FISH[kind], self._swim(x, speed, t, 11),
                        y + 3 * math.sin(t / 9 + n * 2), left=speed < 0)

        # 상어는 60초마다 한 번 지나간다
        pass_at = (t + 200) % 300
        if pass_at < 100:
            self._paste(img, _SHARK, pass_at * 3 - 30, 34)

        # 게: 모래 위를 좌우로 옆걸음
        span = _W - 11
        walk = (t // 2) % (span * 2)
        self._paste(img, _CRAB[int(t // 3) % 2], min(walk, span * 2 - walk), _H - 9)
        return img

    def buttons(self, cpu: float, mem: float) -> dict[int, Button]:
        scene = self._scene()
        body: dict[int, Button] = {}
        for i in range(_TILES):
            x, y = i % COLS * _CELL, i // COLS * _CELL
            tile = scene.crop((x, y, x + _CELL, y + _CELL))
            signature = (tile.tobytes(),)
            if i == _STATS_TILE:
                signature += (f"{cpu:.0f}", f"{mem:.0f}")
            cached = self._tile_cache.get(i)
            if cached and cached[0] == signature:
                body[i] = cached[1]
                continue
            tile = tile.resize((ICON, ICON), Image.NEAREST)
            if i == _STATS_TILE:
                tile = _overlay_stats(tile, cpu, mem)
            buf = io.BytesIO()
            tile.save(buf, "PNG")
            body[i] = Button(image=buf.getvalue())
            self._tile_cache[i] = signature, body[i]
        return body


def _overlay_stats(tile: Image.Image, cpu: float, mem: float) -> Image.Image:
    """물빛이 비치는 반투명 글씨. 더 흐리게/진하게는 alpha 값으로 조절한다."""
    layer = Image.new("RGBA", tile.size)
    d = ImageDraw.Draw(layer)
    label, value = _font(BOLD_PATH, 22), _font(BOLD_PATH, 40)
    for y, name, v in ((60, "CPU", cpu), (116, "MEM", mem)):
        d.text((14, y), name, font=label, fill=(255, 255, 255, 110), anchor="lm")
        d.text((182, y), f"{v:.0f}%", font=value, fill=(255, 255, 255, 130), anchor="rm")
    return Image.alpha_composite(tile.convert("RGBA"), layer).convert("RGB")


if __name__ == "__main__":  # 장치 없이 확인: logs/aquarium.png 에 10칸을 이어 붙여 저장
    import os

    aquarium = Aquarium()
    for _ in range(1300):  # 실제처럼 tick 으로 진행시켜 자료형 오류를 잡는다
        aquarium.tick()
        aquarium.buttons(12, 34)
    tiles = aquarium.buttons(12, 34)
    assert sorted(tiles) == list(range(_TILES))
    sheet = Image.new("RGB", (ICON * COLS, ICON * 2))
    for i, button in tiles.items():
        sheet.paste(Image.open(io.BytesIO(button.image)), (i % COLS * ICON, i // COLS * ICON))
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "aquarium.png")
    sheet.save(path)
    print(path)
