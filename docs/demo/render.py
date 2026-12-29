"""Turns a recording of record.py into a video. Everything shown is from the recording, in real time.

    uv run --with pillow python3 docs/demo/render.py recording.json demo.mp4      (needs ffmpeg)
"""
import bisect
import json
import os
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

W, H, FPS, END = 1920, 1080, 30, 4.0
BG, CARD, LINE, TEXT, DIM, RED, OK = "#0e0c0f", "#19161b", "#332d36", "#f4f0f2", "#968c98", "#f0464e", "#57c98a"
# IBM Plex Sans as a variable font, and any monospaced one.
SANS = os.environ.get("SANS", os.path.expanduser("~/Library/Fonts/IBMPlexSans-VariableFont_wdth,wght.ttf"))
MONO = os.environ.get("MONO", "/System/Library/Fonts/Menlo.ttc")
d = json.load(open(sys.argv[1]))
when = {name: t for t, name in d["events"]}
total, length = len(d["confirmed"]), d["length"]


def sans(size, weight=400):
    f = ImageFont.truetype(SANS, size)
    f.set_variation_by_axes([100, weight] if f.get_variation_axes()[0]["name"] in (b"Width", "Width") else [weight, 100])
    return f


BIG, MID, SMALL, TINY, HUGE = sans(76, 650), sans(38, 600), sans(28), sans(24), sans(150, 700)
CODE, CHIP = ImageFont.truetype(MONO, 32), sans(26, 600)

# Writes per second, over a sliding window.
WINDOW = 0.4
rate = lambda t: (bisect.bisect(d["confirmed"], t) - bisect.bisect(d["confirmed"], t - WINDOW)) / WINDOW
TOP = max(rate(k / 20) for k in range(0, int(length * 20))) * 1.15
answers = sorted(d["states"])
first_of_3 = min((t for t, i, _ in answers if i == 3), default=length)


def cluster(t):
    """What the servers said last: for each partition who leads and who has a copy."""
    known = {}
    for at, i, parts in answers:
        if at > t:
            break
        for p, leader, members in parts:
            old = known.get(p, (None, -9, []))
            # A server without a copy does not know the leader.
            known[p] = (leader, at, members) if leader is not None else (old[0] if at - old[1] < 0.5 else None, old[1], members)
    return known


def state(i, t):
    if i == 3 and t < when["add"]:
        return None
    if i == 3 and t < first_of_3:
        return "joining"
    if i == 1 and when["kill"] <= t < when["restart"]:
        return "down"
    return "up"


# The rate looks back a little, so it first has to fall before it can recover.
fell = next((k / 20 for k in range(int(when["kill"] * 20), int(length * 20)) if rate(k / 20) < 500), when["kill"])
recovered = next(k / 20 for k in range(int(fell * 20), int(length * 20)) if rate(k / 20) > 1200)
seven = min((t for t, _, parts in answers if len(parts) == 7), default=length)
CAPTIONS = [
    (0, "Three servers, 144 clients writing", "every write is synced to disk by a majority"),
    (when["add"], "Add a fourth server", "POST /cluster/servers"),
    (when["kill"], "Kill a server", "kill -9"),
    (recovered, "The others take over", f"after {recovered - when['kill']:.1f} seconds"),
    (when["restart"], "It comes back and catches up", ""),
    (when["split"], "Split a partition under load", "POST /cluster/partitions/0/split"),
    (seven + 0.8, "Seven partitions, and the writes went on", ""),
]


def fade(color, amount):
    a, b = (tuple(int(c[k:k + 2], 16) for k in (1, 3, 5)) for c in (color, BG))
    return tuple(round(x * amount + y * (1 - amount)) for x, y in zip(a, b))


def draw_server(g, x, y, w, h, i, t, known):
    s = state(i, t)
    if s is None:
        g.rounded_rectangle((x, y, x + w, y + h), 22, outline=fade(LINE, 0.6), width=2)
        return
    strong = 0.35 if s == "down" else 1
    g.rounded_rectangle((x, y, x + w, y + h), 22, fill=fade(CARD, 1), outline=RED if s == "down" else LINE, width=3)
    g.ellipse((x + 28, y + 36, x + 46, y + 54), fill={"up": OK, "down": RED, "joining": DIM}[s])
    g.text((x + 62, y + 22), f"Server {i}", font=MID, fill=fade(TEXT, strong if s != "down" else 0.6))
    if s != "up":
        g.text((x + w - 28, y + 30), s, font=SMALL, fill=RED if s == "down" else DIM, anchor="ra")
    size, gap = 78, 14
    for n, p in enumerate(p for p in sorted(known) if i in known[p][2]):
        cx, cy = x + 28 + (n % 4) * (size + gap), y + 96 + (n // 4) * (size + gap)
        leads = known[p][0] == i and s == "up"
        box = (cx, cy, cx + size, cy + size)
        g.rounded_rectangle(box, 14, fill=RED if leads else None, outline=RED if leads else fade(DIM, 0.75 * strong), width=3)
        g.text((cx + size / 2, cy + size / 2), str(p), font=CHIP, fill=TEXT if leads else fade(TEXT, 0.75 * strong), anchor="mm")


def draw_chart(g, t):
    x0, y0, x1, y1 = 96, 716, W - 96, 984
    px = lambda s: x0 + (x1 - x0) * s / length
    py = lambda r: y1 - (y1 - y0) * min(r / TOP, 1)
    for r in (1000, 2000):
        g.line((x0, py(r), x1, py(r)), fill=LINE, width=2)
        g.text((x0 - 14, py(r)), f"{r:,}", font=TINY, fill=DIM, anchor="rm")
    g.line((x0, y1, x1, y1), fill=LINE, width=2)
    steps = [k / 20 for k in range(int(WINDOW * 20) * 0, int(t * 20) + 1)] + [t]
    line = [(px(s), py(rate(s))) for s in steps]
    if len(line) > 1:
        g.polygon([(line[0][0], y1), *line, (line[-1][0], y1)], fill=fade(RED, 0.22))
        g.line(line, fill=RED, width=5, joint="curve")
        g.ellipse((line[-1][0] - 8, line[-1][1] - 8, line[-1][0] + 8, line[-1][1] + 8), fill=TEXT)
    for name, label in (("add", "server added"), ("kill", "server killed"), ("restart", "server back"), ("split", "split")):
        if t >= when[name]:
            g.line((px(when[name]), y0 - 6, px(when[name]), y1), fill=fade(TEXT, 0.35), width=2)
            g.text((px(when[name]) + 10, y1 + 12), label, font=TINY, fill=DIM)


def frame(t):
    im = Image.new("RGB", (W, H), BG)
    g = ImageDraw.Draw(im)
    begin, title, detail = [c for c in CAPTIONS if c[0] <= t][-1]
    shown = min(1, (t - begin) / 0.25) if begin else 1
    g.text((96, 62), title, font=BIG, fill=fade(TEXT, shown))
    code = detail.startswith(("POST", "kill"))
    g.text((98, 164), detail, font=CODE if code else sans(32), fill=fade(RED if code else DIM, shown))
    known = cluster(t)
    w = (W - 192 - 3 * 28) / 4
    for i in range(4):
        draw_server(g, 96 + i * (w + 28), 246, w, 300, i, t, known)
    g.rounded_rectangle((98, 578, 122, 602), 6, fill=RED)
    g.text((134, 572), "partition this server leads", font=TINY, fill=DIM)
    g.rounded_rectangle((452, 578, 476, 602), 6, outline=DIM, width=3)
    g.text((488, 572), "copy", font=TINY, fill=DIM)
    g.text((96, 640), "Confirmed writes per second", font=SMALL, fill=DIM)
    g.text((W - 96, 632), f"{bisect.bisect(d['confirmed'], t):,} confirmed", font=MID, fill=TEXT, anchor="ra")
    draw_chart(g, t)
    g.text((W - 96, 80), "one laptop, real time", font=SMALL, fill=DIM, anchor="ra")
    return im


def ending(last, k):
    im = Image.blend(last, Image.new("RGB", (W, H), BG), min(1, k / 0.4))
    a = max(0, min(1, (k - 0.25) / 0.4))
    g = ImageDraw.Draw(im)
    g.text((W / 2, 300), f"{total:,} confirmed writes", font=BIG, fill=fade(TEXT, a), anchor="mm")
    g.text((W / 2, 470), f"{d['missing']} lost, {d['twice']} duplicated", font=HUGE, fill=fade(RED, a), anchor="mm")
    g.text((W / 2, 690), "Bloodbank", font=sans(64, 700), fill=fade(TEXT, a), anchor="mm")
    g.text((W / 2, 760), "a distributed document database written in Blood", font=sans(36), fill=fade(DIM, a), anchor="mm")
    g.text((W / 2, 852), "github.com/danielgtmn/bloodbank", font=CODE, fill=fade(TEXT, a), anchor="mm")
    g.text((W / 2, 930), "an experiment, not for production data", font=TINY, fill=fade(DIM, a), anchor="mm")
    return im


if __name__ == "__main__":
    if len(sys.argv) > 3:
        t = float(sys.argv[3])
        (frame(t) if t <= length else ending(frame(length), t - length)).save(sys.argv[2])
        sys.exit()
    out = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                            "-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", sys.argv[2]], stdin=subprocess.PIPE)
    for n in range(int(length * FPS)):
        out.stdin.write(frame(n / FPS).tobytes())
    last = frame(length)
    for n in range(int(END * FPS)):
        out.stdin.write(ending(last, n / FPS).tobytes())
    out.stdin.close()
    sys.exit(out.wait())
