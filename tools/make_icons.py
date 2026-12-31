#!/usr/bin/env python3
"""Generate the app + tray icons into assets/ (pure Pillow, no network)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SS = 4  # supersampling factor


def draw_mic(d: ImageDraw.ImageDraw, size: int, fg=(255, 255, 255, 255), scale=1.0):
    """Draw a simple microphone glyph centred in a size x size box."""
    s = size
    cx = s / 2

    def sc(v):
        return cx + (v - 0.5) * s * scale

    # capsule
    cap_w = 0.22 * s * scale
    cap_top = sc(0.30)
    cap_bot = sc(0.58)
    d.rounded_rectangle(
        [cx - cap_w / 2, cap_top, cx + cap_w / 2, cap_bot],
        radius=cap_w / 2,
        fill=fg,
    )
    # cradle arc
    box = [sc(0.27), sc(0.38), sc(0.73), sc(0.70)]
    d.arc(box, start=10, end=170, fill=fg, width=max(2, int(0.055 * s * scale)))
    # stem
    d.line(
        [(cx, sc(0.68)), (cx, sc(0.78))],
        fill=fg,
        width=max(2, int(0.055 * s * scale)),
    )
    # base
    d.line(
        [(sc(0.40), sc(0.80)), (sc(0.60), sc(0.80))],
        fill=fg,
        width=max(2, int(0.055 * s * scale)),
    )


def badge(color, with_dots=False, out_size=64, with_ring=False):
    size = out_size * SS
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(size * 0.06)
    d.ellipse([pad, pad, size - pad, size - pad], fill=color)
    if with_ring:
        w = max(2, int(size * 0.045))
        d.ellipse([pad, pad, size - pad, size - pad], outline=(255, 255, 255, 60), width=w)
    if with_dots:
        for i, dx in enumerate((-0.16, 0.0, 0.16)):
            r = size * 0.055
            cx = size * (0.5 + dx)
            cy = size * 0.5
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(255, 255, 255, 255))
    else:
        draw_mic(d, size, fg=(255, 255, 255, 255), scale=1.0)
    return img.resize((out_size, out_size), Image.LANCZOS)


def app_icon(out_size=256):
    size = out_size * SS
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(size * 0.045)
    d.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=int(size * 0.24),
        fill=(26, 115, 232, 255),
    )
    draw_mic(d, size, fg=(255, 255, 255, 255), scale=1.08)
    # small red "recording" dot in the corner
    r = size * 0.085
    cx, cy = size * 0.76, size * 0.24
    d.ellipse([cx - r - size * 0.02, cy - r - size * 0.02, cx + r + size * 0.02, cy + r + size * 0.02], fill=(26, 115, 232, 255))
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(234, 67, 53, 255))
    return img.resize((out_size, out_size), Image.LANCZOS)


def main():
    ASSETS.mkdir(parents=True, exist_ok=True)
    app_icon(256).save(ASSETS / "icon.png")
    badge((69, 90, 100, 255), out_size=64).save(ASSETS / "tray-idle.png")
    badge((229, 57, 53, 255), out_size=64).save(ASSETS / "tray-recording.png")
    badge((249, 168, 37, 255), with_dots=True, out_size=64).save(ASSETS / "tray-processing.png")
    # 256 versions for HiDPI panels
    badge((69, 90, 100, 255), out_size=256).save(ASSETS / "tray-idle@2x.png")
    print("Icons written to", ASSETS)


if __name__ == "__main__":
    main()
