"""Pilot's floating AI cursor: drawing code (PIL only), Ultron's "ion comet" design.

One call draws a whole overlay frame: the trail, the target-lock brackets, the
click ripple, the chevron cursor and its step label. pilot_cursor.py draws it
into a small layered window that follows the cursor (per-pixel alpha, click-through).
ponytail: plain functions, one colour table, no classes, no theme system.
"""

from __future__ import annotations

import math
import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

CYAN, AMBER, GREEN, GREY = (0, 229, 255), (255, 176, 32), (48, 209, 88), (150, 150, 158)
COLOUR = {
    "idle": CYAN,
    "thinking": CYAN,
    "flying": CYAN,
    "click": CYAN,
    "typing": CYAN,
    "confirm": AMBER,
    "done": GREEN,
    "stopped": GREY,
    "error": (255, 69, 58),
}
_FONTS = {
    "mono": [
        "C:/Windows/Fonts/CascadiaMono.ttf",
        "C:/Windows/Fonts/consola.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ],
    "bold": [
        "C:/Windows/Fonts/consolab.ttf",
        "C:/Windows/Fonts/CascadiaMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    ],
}
_fc: dict = {}


def font(kind: str, px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if (kind, px) not in _fc:
        path = next((p for p in _FONTS[kind] if os.path.exists(p)), None)
        _fc[(kind, px)] = (
            ImageFont.truetype(path, px) if path else ImageFont.load_default(px)
        )
    return _fc[(kind, px)]


def ease(t: float) -> float:  # ease-in-out, 0..1
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def flight_ms(dist: float) -> float:
    return 90 + min(110, dist / 12)  # 90-200 ms


def flight(p0, p1, t: float):  # noqa: ANN001, ANN201
    """A swooping curve from p0 to p1: quick launch, tiny overshoot, exact landing."""
    t = max(0.0, min(1.0, t))
    if t >= 1:
        return (p1[0], p1[1])
    u = t * t * (3 - 2 * t) * 0.35 + (1 - (1 - t) ** 3) * 0.65
    u += 0.9 * t**3 * (1 - t) ** 2  # the overshoot
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    d = math.hypot(dx, dy) or 1.0
    side = (1 if dx >= 0 else -1) * min(90.0, d * 0.16) * math.sin(math.pi * t)
    return (p0[0] + dx * u + dy / d * side, p0[1] + dy * u - dx / d * side)


ION = ((255, 61, 172), (139, 92, 246), (0, 229, 255))  # tail to head


def _ion(f: float) -> tuple[int, int, int]:
    a, b = (ION[0], ION[1]) if f < 0.5 else (ION[1], ION[2])
    m = (f * 2) % 1 if f < 1 else 1.0
    return tuple(round(x + (y - x) * m) for x, y in zip(a, b, strict=True))


def _smooth(pts, n: int = 6):  # noqa: ANN001, ANN202
    """Catmull-Rom through the samples, so a fast flight leaves a curve, not corners."""
    if len(pts) < 2:
        return list(pts)
    ext = [pts[0], *pts, pts[-1]]
    out = []
    for p0, p1, p2, p3 in zip(ext, ext[1:], ext[2:], ext[3:]):
        for j in range(n):
            t = j / n
            out.append(
                tuple(
                    0.5
                    * (
                        2 * b
                        + (c - a) * t
                        + (2 * a - 5 * b + 4 * c - d) * t**2
                        + (3 * b - a - 3 * c + d) * t**3
                    )
                    for a, b, c, d in zip(p0, p1, p2, p3)
                )
            )
    return [*out, pts[-1]]


def _arrow(x, y, k):  # noqa: ANN001, ANN202
    """The cursor: a long chevron, tip at (x, y)."""
    return [
        (x + px * k, y + py * k) for px, py in ((0, 0), (25, 13), (12, 14), (8, 27))
    ]


def draw_overlay(  # noqa: PLR0913
    img: Image.Image,
    k: float,
    *,
    tip,  # noqa: ANN001
    state: str,
    t: float,
    trail=(),  # noqa: ANN001
    target=None,  # noqa: ANN001
    lock: float = 0.0,
    ripple: float = -1.0,
    label: str = "",
    verb: str = "",
    step: int = 0,
    typed: str = "",
) -> None:
    """Draw one overlay frame onto img (RGBA). Coordinates are in img pixels.

    tip: cursor tip. trail: recent tips, oldest first. target: (x0, y0, x1, y1) of the
    control being acted on; lock 0..1 animates the brackets in. ripple 0..1 after a
    click. label/verb/step: the chip beside the cursor. typed: text being typed.
    """
    c = COLOUR.get(state, ION[2])
    live = state in ("idle", "thinking", "flying", "click", "typing")
    # the glow is drawn at half size: blurring it is the slowest part of a frame
    glow = Image.new("RGBA", (img.width // 2, img.height // 2), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    d = ImageDraw.Draw(img)
    half = lambda pts: [(px / 2, py / 2) for px, py in pts]  # noqa: E731

    # comet tail: a tapering ribbon, magenta to violet to cyan
    pts = _smooth([*trail, tip])
    for i in range(1, len(pts)):
        f = i / (len(pts) - 1)
        col = _ion(f) if live else c
        wide = max(1, round(11 * k * f**1.4))
        d.line((*pts[i - 1], *pts[i]), fill=(*col, int(235 * f)), width=wide)
        d.ellipse(
            (
                pts[i][0] - wide / 2,
                pts[i][1] - wide / 2,
                pts[i][0] + wide / 2,
                pts[i][1] + wide / 2,
            ),
            fill=(*col, int(235 * f)),
        )
        g.line(half(pts[i - 1 : i + 1]), fill=(*col, int(200 * f)), width=wide)

    # target lock: corner brackets snap from 1.35x to 1x around the control
    if target and lock > 0:
        x0, y0, x1, y1 = target
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        s = 1 + 0.35 * (1 - ease(lock))
        hw, hh = (x1 - x0) / 2 * s + 5 * k, (y1 - y0) / 2 * s + 5 * k
        ln = min(hw, hh) * 0.55
        a = int(255 * ease(lock))
        w = max(1, round(2 * k))
        for sx, sy in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
            px, py = cx + sx * hw, cy + sy * hh
            d.line((px, py, px - sx * ln, py), fill=(*c, a), width=w)
            d.line((px, py, px, py - sy * ln), fill=(*c, a), width=w)
        g.rectangle(
            half([(cx - hw, cy - hh), (cx + hw, cy + hh)]),
            fill=(*c, int(22 * ease(lock))),
        )

    # click: two shockwave rings and a burst of sparks
    if 0 <= ripple <= 1:
        for delay, col in ((0.0, ION[2]), (0.2, ION[0])):
            p = (ripple - delay) / (1 - delay)
            if p > 0:
                r = (5 + 40 * (1 - (1 - p) ** 3)) * k
                d.ellipse(
                    (tip[0] - r, tip[1] - r, tip[0] + r, tip[1] + r),
                    outline=(*col, int(255 * (1 - p))),
                    width=max(1, round(3 * k * (1 - p))),
                )
        for i in range(8):
            an = i * math.pi / 4 + 0.4
            r0, r1 = (12 + 34 * ripple) * k, (18 + 44 * ease(ripple)) * k
            d.line(
                (
                    tip[0] + r0 * math.cos(an),
                    tip[1] + r0 * math.sin(an),
                    tip[0] + r1 * math.cos(an),
                    tip[1] + r1 * math.sin(an),
                ),
                fill=(*_ion(i / 7), int(255 * (1 - ripple))),
                width=max(1, round(2 * k)),
            )

    # thinking: three arcs orbiting the tip
    if state == "thinking":
        for i, col in enumerate(ION):
            r = (17 + 4 * i) * k
            a0 = (t * (200 + 90 * i) * (-1 if i == 1 else 1) + i * 120) % 360
            box = (tip[0] - r, tip[1] - r, tip[0] + r, tip[1] + r)
            d.arc(box, a0, a0 + 75, fill=(*col, 235), width=max(1, round(2 * k)))

    # the arrow: dark glass, glowing gradient edge; squashes on click, shakes on error
    sq = 1 - 0.22 * math.sin(math.pi * ripple) if 0 <= ripple <= 1 else 1.0
    jx = 4 * k * math.sin(t * 60) if state == "error" else 0
    arrow = _arrow(tip[0] + jx, tip[1], k * sq)
    g.polygon(half(arrow), fill=(*(ION[1] if live else c), 235))
    img.alpha_composite(
        glow.filter(ImageFilter.GaussianBlur(4 * k)).resize(img.size, Image.BILINEAR)
    )
    d = ImageDraw.Draw(img)
    d.polygon(arrow, fill=(18, 16, 34, 245))
    edges = ION[::-1] + (ION[1],) if live else (c,) * 4
    for i in range(4):
        d.line(
            (*arrow[i], *arrow[(i + 1) % 4]),
            fill=(*edges[i], 255),
            width=max(2, round(2.2 * k)),
        )
    d.line((*arrow[0], *arrow[2]), fill=(255, 255, 255, 210), width=max(1, round(k)))

    # the step label chip, beside and below the tip
    if label or typed or verb:
        f, fb, fs = (
            font("mono", round(13 * k)),
            font("bold", round(13 * k)),
            font("mono", round(11 * k)),
        )
        x, y = tip[0] + 26 * k, tip[1] + 30 * k
        parts = []
        if step:
            parts.append((f"{step:02d}", fs, (130, 130, 140, 255)))
        if verb:
            parts.append((verb, fb, (*c, 255)))
        parts.append((label + typed, f, (238, 238, 242, 255)))
        gap = 8 * k
        widths = [d.textlength(s, font=ft) for s, ft, _ in parts]
        caret = bool(typed) and (t * 2) % 1 < 0.6
        w_ = sum(widths) + gap * (len(parts) - 1) + 34 * k + (8 * k if typed else 0)
        h_ = 26 * k
        d.rounded_rectangle(
            (x, y, x + w_, y + h_),
            h_ / 2,
            fill=(18, 16, 34, 235),
            outline=(*(ION[1] if live else c), 170),
            width=max(1, round(k)),
        )
        d.ellipse((x + 10 * k, y + 10 * k, x + 16 * k, y + 16 * k), fill=(*c, 255))
        cx = x + 22 * k
        for (s, ft, col), wd in zip(parts, widths, strict=True):
            d.text((cx, y + h_ / 2), s, font=ft, fill=col, anchor="lm")
            cx += wd + gap
        if caret:
            d.rectangle(
                (cx - gap + 2 * k, y + 7 * k, cx - gap + 3.6 * k, y + h_ - 7 * k),
                fill=(*c, 255),
            )


if __name__ == "__main__":  # self-check: every state draws; the arc starts and ends
    assert flight((0, 0), (100, 50), 0) == (0, 0)
    assert flight((0, 0), (100, 50), 1) == (100, 50)
    for st in COLOUR:
        im = Image.new("RGBA", (560, 240), (0, 0, 0, 0))
        draw_overlay(
            im,
            1,
            tip=(70, 60),
            state=st,
            t=0.3,
            trail=[(20, 20), (40, 40)],
            target=(50, 45, 120, 80),
            lock=0.6,
            ripple=0.4,
            label="Clear",
            verb="click",
            step=2,
        )
        assert im.getbbox()  # something was drawn
    print("cursor render ok")
