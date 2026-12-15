"""Generate LANShare PWA icons (offline WhatsApp-style bubble logo) into web/icons/."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "web" / "icons"
TEAL = (0, 128, 105, 255)
WHITE = (255, 255, 255, 255)
SOFT = (217, 253, 211, 255)
DARK = (11, 20, 26, 255)
RED = (255, 90, 110, 255)
ICE = (233, 237, 239, 255)


def draw_icon(size: int) -> Image.Image:
    ss = 4
    px = size * ss
    img = Image.new("RGBA", (px, px), TEAL)
    d = ImageDraw.Draw(img)
    s = px * 0.64 / 40.0
    off = (px - 40 * s) / 2.0

    def P(x: float, y: float) -> tuple[float, float]:
        return (off + x * s, off + y * s)

    def line(a, b, w, col):
        d.line([P(*a), P(*b)], fill=col, width=max(1, int(w * s)))
        r = w * s / 2
        for q in (a, b):
            cx, cy = P(*q)
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)

    # Bubble + tail
    cx, cy = P(20, 19.5)
    r = 16 * s
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=WHITE)
    d.polygon([P(6.6, 26.5), P(4.7, 34.8), P(12.5, 32.6)], fill=WHITE)

    # Transfer arrows
    line((11, 14), (24, 14), 2.4, TEAL)
    line((24, 14), (20.8, 10.8), 2.4, TEAL)
    line((24, 14), (20.8, 17.2), 2.4, TEAL)
    line((23, 21), (10, 21), 2.4, TEAL)
    line((10, 21), (13.2, 24.2), 2.4, TEAL)
    line((10, 21), (13.2, 17.8), 2.4, TEAL)

    # Offline badge (Wi-Fi with slash)
    bx, by = P(31, 31)
    br = 8 * s
    d.ellipse([bx - br - 1.6 * s, by - br - 1.6 * s, bx + br + 1.6 * s, by + br + 1.6 * s], fill=WHITE)
    d.ellipse([bx - br, by - br, bx + br, by + br], fill=DARK)
    for (ccx, ccy, rr) in ((31, 33.5, 6.0), (31, 33.7, 3.4)):
        ax, ay = P(ccx, ccy)
        rad = rr * s
        d.arc([ax - rad, ay - rad, ax + rad, ay + rad], start=232, end=308, fill=ICE, width=max(1, int(1.5 * s)))
    dx, dy = P(31, 33.4)
    dr = 0.95 * s
    d.ellipse([dx - dr, dy - dr, dx + dr, dy + dr], fill=ICE)
    line((26.4, 26.4), (35.6, 35.6), 1.7, RED)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, size in (("icon-192.png", 192), ("icon-512.png", 512), ("apple-touch-icon.png", 180), ("favicon-32.png", 32)):
        draw_icon(size).save(OUT / name, optimize=True)
        print("wrote", OUT / name)


if __name__ == "__main__":
    main()
