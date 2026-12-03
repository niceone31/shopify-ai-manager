"""
Generates the demo product images in images/ from catalog.json.

The images are original illustrations drawn with Pillow (no stock photos),
so there are no copyright issues. Not needed to run the app: the PNGs are
already included. Run only if you change catalog.json:

    pip install pillow
    python tools/make_product_images.py
"""
import json
import os
import re
import textwrap

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "images")
S = 1000  # image size
FONT_DIRS = ["/usr/share/fonts/truetype/dejavu", "C:/Windows/Fonts", "/Library/Fonts"]


def font(names, size):
    for d in FONT_DIRS:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
    return ImageFont.load_default()


BOLD = ["DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"]
REG = ["DejaVuSans.ttf", "arial.ttf", "Arial.ttf"]


def hex2rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def shade(rgb, f):
    return tuple(max(0, min(255, int(c * f))) for c in rgb)


def slug(title):
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


def background(bg):
    img = Image.new("RGB", (S, S), bg)
    glow = Image.new("L", (S, S), 0)
    ImageDraw.Draw(glow).ellipse((150, 80, 850, 780), fill=110)
    glow = glow.filter(ImageFilter.GaussianBlur(140))
    img.paste(Image.new("RGB", (S, S), (255, 255, 255)), (0, 0), glow)
    return img


def shadow(img, box):
    sh = Image.new("L", (S, S), 0)
    ImageDraw.Draw(sh).ellipse(box, fill=90)
    sh = sh.filter(ImageFilter.GaussianBlur(22))
    img.paste(Image.new("RGB", (S, S), (0, 0, 0)), (0, 0), sh)


def fit(d, text, names, size, max_w, min_size=18):
    """Largest font (<= size) at which text fits in max_w pixels."""
    while size > min_size:
        f = font(names, size)
        if d.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return font(names, min_size)


def label(d, box, title, tag, color, max_chars=12, size=50):
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=18, fill=(255, 253, 248))
    inner = (x1 - x0) - 36
    lines = textwrap.wrap(title, max_chars)
    # shrink the title until the longest line fits inside the label
    f = fit(d, max(lines, key=lambda ln: d.textlength(ln, font=font(BOLD, size))), BOLD, size, inner)
    size = f.size
    ft = fit(d, tag, REG, max(20, size // 2), inner, 14)
    line_h = size + 8
    total = line_h * len(lines) + 24 + ft.size
    y = y0 + ((y1 - y0) - total) // 2
    for ln in lines:
        w = d.textlength(ln, font=f)
        d.text(((x0 + x1 - w) / 2, y), ln, font=f, fill=color)
        y += line_h
    d.line(((x0 + x1) / 2 - 40, y + 4, (x0 + x1) / 2 + 40, y + 4), fill=color, width=3)
    tw = d.textlength(tag, font=ft)
    d.text(((x0 + x1 - tw) / 2, y + 16), tag, font=ft, fill=(90, 90, 90))


def draw_product(p):
    c = hex2rgb(p["color"])
    dark, light = shade(c, 0.75), shade(c, 1.25)
    img = background(hex2rgb(p["bg"]))
    shape = p["shape"]
    shadow(img, (230, 730, 770, 820) if shape == "bar" else (280, 830, 720, 900))
    d = ImageDraw.Draw(img)
    t, tag = p["title"], p["tag"]

    if shape == "bottle":
        d.rounded_rectangle((420, 150, 580, 250), 20, fill=dark)                  # cap
        d.rectangle((450, 240, 550, 290), fill=shade(c, 0.9))                     # neck
        d.rounded_rectangle((300, 280, 700, 860), 70, fill=c)                     # body
        d.rounded_rectangle((320, 300, 360, 820), 20, fill=light)                 # highlight
        label(d, (340, 420, 660, 700), t, tag, dark, 11, 44)
    elif shape == "tall":
        d.rounded_rectangle((440, 110, 560, 190), 16, fill=dark)
        d.polygon([(460, 190), (540, 190), (600, 300), (400, 300)], fill=shade(c, 0.9))
        d.rounded_rectangle((350, 290, 650, 870), 50, fill=c)
        d.rounded_rectangle((368, 310, 400, 840), 16, fill=light)
        label(d, (380, 430, 620, 720), t, tag, dark, 9, 40)
    elif shape == "tube":
        d.polygon([(330, 200), (670, 200), (630, 760), (370, 760)], fill=c)       # body
        d.rectangle((320, 170, 680, 215), fill=dark)                              # crimp
        d.rounded_rectangle((400, 755, 600, 870), 18, fill=dark)                  # cap
        d.polygon([(350, 230), (385, 230), (395, 740), (380, 740)], fill=light)
        label(d, (390, 330, 610, 620), t, tag, dark, 9, 40)
    elif shape == "pouch":
        d.rounded_rectangle((290, 180, 710, 870), 40, fill=c)
        d.rectangle((290, 180, 710, 250), fill=dark)                              # zip seal
        for x in range(300, 710, 24):
            d.line((x, 185, x + 10, 245), fill=shade(c, 0.6), width=3)
        d.rounded_rectangle((310, 270, 350, 840), 18, fill=light)
        label(d, (330, 400, 670, 700), t, tag, dark, 12, 46)
    elif shape == "bar":
        d.rounded_rectangle((230, 420, 770, 760), 60, fill=c)
        d.rounded_rectangle((250, 440, 750, 500), 30, fill=light)
        label(d, (300, 510, 700, 730), t, tag, dark, 16, 42)
    elif shape == "dropper":
        d.ellipse((440, 90, 560, 230), fill=(40, 40, 40))                         # bulb
        d.rectangle((420, 220, 580, 300), fill=(60, 60, 60))                      # collar
        d.rounded_rectangle((340, 290, 660, 870), 60, fill=c)
        d.rounded_rectangle((360, 310, 395, 840), 16, fill=light)
        label(d, (370, 430, 630, 720), t, tag, dark, 10, 42)
    elif shape == "jar":
        d.rounded_rectangle((270, 260, 730, 380), 26, fill=(212, 175, 55))        # gold lid
        d.rounded_rectangle((250, 370, 750, 870), 70, fill=c)
        d.rounded_rectangle((270, 390, 310, 840), 18, fill=light)
        label(d, (310, 470, 690, 780), t, tag, dark, 14, 48)
    elif shape == "smalljar":
        d.rounded_rectangle((330, 380, 670, 470), 22, fill=(212, 175, 55))
        d.rounded_rectangle((310, 460, 690, 870), 60, fill=c)
        label(d, (350, 530, 650, 800), t, tag, dark, 10, 42)
    elif shape == "tub":
        d.rounded_rectangle((250, 170, 750, 280), 24, fill=dark)
        d.polygon([(270, 270), (730, 270), (700, 870), (300, 870)], fill=c)
        d.polygon([(290, 290), (330, 290), (345, 850), (318, 850)], fill=light)
        label(d, (320, 400, 680, 720), t, tag, dark, 12, 48)
    elif shape == "tee":
        body = [(330, 220), (420, 190), (460, 230), (540, 230), (580, 190), (670, 220), (790, 330),
                (720, 420), (670, 380), (670, 860), (330, 860), (330, 380), (280, 420), (210, 330)]
        d.polygon(body, fill=c)
        d.arc((440, 160, 560, 260), 20, 160, fill=dark, width=10)
        label(d, (370, 470, 630, 700), t, tag, dark, 10, 38)
    return img


def main():
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(ROOT, "catalog.json"), encoding="utf-8") as f:
        catalog = json.load(f)
    for p in catalog:
        path = os.path.join(OUT, slug(p["title"]) + ".png")
        draw_product(p).save(path, optimize=True)
        print("wrote", os.path.relpath(path, ROOT))


if __name__ == "__main__":
    main()
