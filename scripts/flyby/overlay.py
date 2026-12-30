"""Draw the animated title and callout layer over rendered flyby frames.

  python overlay.py <flyby.json> <in_dir> <out_dir> [jobs]

Reads <in_dir>/NNNN.png (frame numbers from 1) and writes the composited frame
to <out_dir>/NNNN.png. Needs Pillow. build_scene.py projects every callout's 3D
anchor for every frame, so leaders stay on the real part as the camera moves.
"""

import json
import os
import sys
from multiprocessing import Pool

from PIL import Image, ImageDraw, ImageFilter, ImageFont

SS = 2  # supersample
ACCENT = (255, 138, 60)
WHITE = (245, 245, 242)
SANS = "/System/Library/Fonts/SFNS.ttf"
MONO = "/System/Library/Fonts/SFNSMono.ttf"
URL = "github.com/jvanderberg/pico-stretch2"

META = None
_fonts = {}


def font(path, size, weight):
    key = (path, round(size), weight)
    if key not in _fonts:
        f = ImageFont.truetype(path, max(1, round(size)))
        try:
            vals = []
            for a in f.get_variation_axes():
                name = a["name"].decode() if isinstance(a["name"], bytes) else a["name"]
                vals.append(weight if "eight" in name else a["default"])
            f.set_variation_by_axes(vals)
        except (OSError, AttributeError):
            pass
        _fonts[key] = f
    return _fonts[key]


def clamp(x):
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def ease_out(x):
    x = clamp(x)
    return 1 - (1 - x) ** 3


def ease_io(x):
    x = clamp(x)
    return x * x * (3 - 2 * x)


def text_width(f, s, track):
    return sum(f.getlength(ch) for ch in s) + track * max(len(s) - 1, 0)


def draw_text(d, xy, s, f, rgb, alpha, track=0.0):
    if alpha <= 0:
        return
    x, y = xy
    fill = (*rgb, round(255 * clamp(alpha)))
    for ch in s:
        d.text((x, y), ch, font=f, fill=fill)
        x += f.getlength(ch) + track


def partial_polyline(d, pts, frac, fill, width):
    """Draw the first `frac` of a polyline by length."""
    if frac <= 0:
        return
    segs = [((pts[i + 1][0] - pts[i][0]) ** 2 + (pts[i + 1][1] - pts[i][1]) ** 2) ** 0.5 for i in range(len(pts) - 1)]
    left = sum(segs) * frac
    out = [pts[0]]
    for (a, b), L in zip(zip(pts, pts[1:]), segs):
        if left >= L:
            out.append(b)
            left -= L
        else:
            if L > 0:
                u = left / L
                out.append((a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u))
            break
    if len(out) > 1:
        d.line(out, fill=fill, width=width, joint="curve")


def callout(layer, W, H, c, f, fps):
    """One callout at frame f (0-based). Returns nothing; draws into layer."""
    u = H / 1080  # all sizes are authored for 1080p
    a = (f - c["f0"]) / fps
    out = clamp((c["f1"] - f) / fps / 0.3)
    if out <= 0:
        return
    tmp = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(tmp)
    i = f - c["f0"]
    anchors = [(t[i][0] * W, t[i][1] * H) for t in c["tracks"]]
    lx, ly = c["label"][0] * W, c["label"][1] * H
    ft, fs = font(SANS, 50 * u, 700), font(MONO, 28 * u, 500)
    gap = 18 * u  # keeps the type clear of the leader where it meets the rule
    wide = max(text_width(ft, c["title"], 2.2 * u), text_width(fs, c["sub"], 0.2 * u)) + gap
    sgn = c["dir"]
    x0 = lx + gap if sgn > 0 else lx - wide
    ex = lx + sgn * wide
    lw = max(1, round(1.6 * u))
    line = (*WHITE, 235)

    p = ease_io((a - 0.1) / 0.45)
    partial_polyline(d, [anchors[0], (lx, ly), (ex, ly)], p, line, lw)
    for extra in anchors[1:]:
        partial_polyline(d, [extra, (lx, ly)], ease_io((a - 0.3) / 0.45), line, lw)
    for ax, ay in anchors:
        s = ease_out(a / 0.25)
        r = 9 * u * (1.8 - 0.8 * s)
        d.ellipse([ax - r, ay - r, ax + r, ay + r], outline=(*ACCENT, round(255 * s)), width=max(1, round(2 * u)))
        r = 3 * u * s
        d.ellipse([ax - r, ay - r, ax + r, ay + r], fill=(*WHITE, 255))
    if p >= 1:
        r = 3.5 * u
        d.ellipse([ex - r, ly - r, ex + r, ly + r], fill=(*ACCENT, 255))

    r1 = ease_out((a - 0.3) / 0.4)
    r2 = ease_out((a - 0.5) / 0.4)
    slide = (1 - r1) * 18 * u
    ty = ly - 74 * u
    draw_text(d, (x0, ty + slide), c["title"], ft, WHITE, r1, 2.2 * u)
    draw_text(d, (x0, ly + 18 * u - (1 - r2) * 8 * u), c["sub"], fs, WHITE, 0.88 * r2, 0.2 * u)
    if out < 1:
        tmp.putalpha(tmp.getchannel("A").point(lambda v: int(v * out)))
    layer.alpha_composite(tmp)


def title_card(layer, W, H, kind, a, out):
    u = H / 1080
    tmp = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(tmp)
    x, y = 0.058 * W, 0.735 * H
    f1, f2, f3 = font(SANS, 96 * u, 800), font(MONO, 28 * u, 500), font(MONO, 22 * u, 600)
    draw_text(d, (x, y - 40 * u), "RP2350B DEV BOARD", f3, ACCENT, ease_out(a / 0.4), 3 * u)
    name = "PICO STRETCH 2"
    cx = x - 4 * u
    for i, ch in enumerate(name):
        r = ease_out((a - 0.1 - 0.03 * i) / 0.45)
        draw_text(d, (cx, y + (1 - r) * 34 * u), ch, f1, WHITE, r)
        cx += f1.getlength(ch) + 1.0 * u
    sub = "ALL 48 GPIO  ·  PICO FOOTPRINT  ·  82 × 21 mm" if kind == "title" else URL
    w = max(text_width(f1, name, 1.0 * u), text_width(f2, sub, 1.2 * u))
    g = ease_io((a - 0.45) / 0.5)
    if g > 0:
        d.line([(x, y + 128 * u), (x + w * g, y + 128 * u)], fill=(*WHITE, 120), width=max(1, round(1.5 * u)))
    draw_text(d, (x, y + 148 * u), sub, f2, WHITE, 0.88 * ease_out((a - 0.7) / 0.4), 1.2 * u)
    if out < 1:
        tmp.putalpha(tmp.getchannel("A").point(lambda v: int(v * out)))
    layer.alpha_composite(tmp)


def render_frame(args):
    src, dst, f = args
    fps, n = META["fps"], META["frames"]
    t = f / fps
    base = Image.open(src).convert("RGBA")
    W, H = base.size[0] * SS, base.size[1] * SS
    layer = None
    for c in META["callouts"]:
        if c["f0"] <= f <= c["f1"]:
            layer = layer or Image.new("RGBA", (W, H), (0, 0, 0, 0))
            callout(layer, W, H, c, f, fps)
    for tc in META["titles"]:
        if tc["t"][0] <= t <= tc["t"][1]:
            layer = layer or Image.new("RGBA", (W, H), (0, 0, 0, 0))
            title_card(layer, W, H, tc["kind"], t - tc["t"][0], clamp((tc["t"][1] - t) / 0.35))
    out = base
    if layer is not None:
        layer = layer.resize(base.size, Image.LANCZOS)
        # soft dark halo so type reads over the board as well as the backdrop
        blur = layer.getchannel("A").filter(ImageFilter.GaussianBlur(9 * base.size[1] / 1080))
        halo = Image.new("RGBA", base.size, (0, 0, 0, 0))
        halo.putalpha(blur.point(lambda v: min(255, int(v * 0.9))))
        out = Image.alpha_composite(Image.alpha_composite(base, halo), layer)
    fade = min(clamp(t / 0.4), clamp((n - 1 - f) / fps / 0.6))
    out = out.convert("RGB")
    if fade < 1:
        out = out.point(lambda v: int(v * fade))
    out.save(dst, compress_level=1)
    return f


def init(meta):
    global META
    META = meta


def main():
    meta = json.load(open(sys.argv[1]))
    src, dst = sys.argv[2], sys.argv[3]
    jobs = int(sys.argv[4]) if len(sys.argv) > 4 else 8
    os.makedirs(dst, exist_ok=True)
    work = []
    for name in sorted(os.listdir(src)):
        if name.endswith(".png") and name[:-4].isdigit():
            work.append((os.path.join(src, name), os.path.join(dst, name), int(name[:-4]) - 1))
    with Pool(jobs, initializer=init, initargs=(meta,)) as pool:
        for i, _ in enumerate(pool.imap_unordered(render_frame, work, chunksize=4), 1):
            if i % 200 == 0:
                print(f"{i}/{len(work)}", flush=True)


if __name__ == "__main__":
    main()
