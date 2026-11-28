"""Generates the extension icons (extension/public/icon/<size>.png)."""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parents[2] / "extension" / "public" / "icon"
OUT.mkdir(parents=True, exist_ok=True)

for size in (16, 32, 48, 128):
    scale = 4  # draw big, then downsample for smooth edges
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = s * 0.06
    draw.rounded_rectangle((pad, s * 0.16, s - pad, s * 0.84), radius=s * 0.16, fill=(24, 24, 27))
    try:
        font = ImageFont.truetype("segoeuib.ttf", int(s * 0.42))
    except OSError:
        font = ImageFont.load_default()
    draw.text((s / 2, s / 2), "CC", fill=(255, 255, 255), font=font, anchor="mm")
    # Caption bar accent
    draw.rounded_rectangle((s * 0.3, s * 0.7, s * 0.7, s * 0.76), radius=s * 0.03, fill=(59, 130, 246))
    img.resize((size, size), Image.LANCZOS).save(OUT / f"{size}.png")
    print("wrote", OUT / f"{size}.png")
