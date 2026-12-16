"""Draws icon.icns: a sun over a solar panel on a dark blue macOS-style squircle."""
import math
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

SIZE = 1024
SCALE = 4  # supersampling for smooth edges
ROOT = Path(__file__).resolve().parent


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def draw(size):
    s = size * SCALE
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    # background: vertical gradient inside a rounded square (macOS grid: 824/1024 with margins)
    margin, radius = round(s * 0.0977), round(s * 0.18)
    gradient = Image.new("RGBA", (s, s))
    g = ImageDraw.Draw(gradient)
    for y in range(s):
        g.line([(0, y), (s, y)], fill=lerp((22, 44, 92), (8, 16, 38), y / s) + (255,))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([margin, margin, s - margin, s - margin], radius, fill=255)
    img.paste(gradient, (0, 0), mask)

    # sun glow
    cx, cy, r = s * 0.5, s * 0.42, s * 0.14
    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([cx - r * 2, cy - r * 2, cx + r * 2, cy + r * 2], fill=(255, 170, 40, 90))
    glow = glow.filter(ImageFilter.GaussianBlur(s * 0.06))
    img.alpha_composite(Image.composite(glow, Image.new("RGBA", (s, s)), mask))

    d = ImageDraw.Draw(img)
    # rays
    for i in range(12):
        a = math.radians(i * 30)
        inner, outer, w = r * 1.35, r * (1.95 if i % 2 == 0 else 1.7), s * 0.022
        d.line(
            [(cx + inner * math.cos(a), cy + inner * math.sin(a)), (cx + outer * math.cos(a), cy + outer * math.sin(a))],
            fill=(255, 196, 61, 255), width=round(w),
        )
    for i in range(12):  # round caps
        a = math.radians(i * 30)
        for dist in (r * 1.35, r * (1.95 if i % 2 == 0 else 1.7)):
            px, py, cr = cx + dist * math.cos(a), cy + dist * math.sin(a), s * 0.011
            d.ellipse([px - cr, py - cr, px + cr, py + cr], fill=(255, 196, 61, 255))
    # sun disc
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 208, 70, 255))
    d.ellipse([cx - r * 0.82, cy - r * 0.82, cx + r * 0.82, cy + r * 0.82], fill=(255, 222, 110, 255))

    # solar panel in perspective at the bottom
    top_y, bot_y = s * 0.66, s * 0.82
    top_l, top_r, bot_l, bot_r = s * 0.30, s * 0.70, s * 0.20, s * 0.80
    d.polygon([(top_l, top_y), (top_r, top_y), (bot_r, bot_y), (bot_l, bot_y)], fill=(40, 110, 220, 255))
    grid = (150, 200, 255, 255)
    lw = round(s * 0.006)
    for i in range(5):  # columns
        t = i / 4
        d.line([(top_l + (top_r - top_l) * t, top_y), (bot_l + (bot_r - bot_l) * t, bot_y)], fill=grid, width=lw)
    for t in (0, 0.45, 1):  # rows (perspective-ish)
        y = top_y + (bot_y - top_y) * t
        xl, xr = top_l + (bot_l - top_l) * t, top_r + (bot_r - top_r) * t
        d.line([(xl, y), (xr, y)], fill=grid, width=lw)

    return img.resize((size, size), Image.LANCZOS)


def main():
    base = draw(SIZE)
    base.save(ROOT / "icon.png")
    iconset = ROOT / "build" / "icon.iconset"
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir(parents=True)
    for px in (16, 32, 128, 256, 512):
        base.resize((px, px), Image.LANCZOS).save(iconset / f"icon_{px}x{px}.png")
        base.resize((px * 2, px * 2), Image.LANCZOS).save(iconset / f"icon_{px}x{px}@2x.png")
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(ROOT / "icon.icns")], check=True)
    print("icon.icns ready")


if __name__ == "__main__":
    main()
