"""Generate the FPK / app-center icons from index.html's brand mark.

Brand mark (.brand .mark in static/index.html):
  rounded square, background linear-gradient(135deg,#2563eb,#60a5fa)
  white monitor outline: <rect x=3 y=4 w=18 h=14 rx=2 stroke-width=2>
  white stand:           M8 21h8  M12 18v3  (stroke-width=2)

Pure-Python PNG writer (no Pillow dependency), with 4x supersampling for
smooth edges. Run: python FPK/mkicon.py
"""
import math
import os
import struct
import zlib

SS = 4  # supersampling factor

# gradient end colors (#2563eb -> #60a5fa)
C0 = (0x25, 0x63, 0xEB)
C1 = (0x60, 0xA5, 0xFA)


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else (hi if v > hi else v)


def sd_round_rect(px, py, cx, cy, hx, hy, r):
    """Signed distance to a rounded rectangle (negative inside)."""
    qx = abs(px - cx) - (hx - r)
    qy = abs(py - cy) - (hy - r)
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def seg_dist(px, py, x1, y1, x2, y2):
    """Distance from a point to a line segment."""
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    t = clamp(((px - x1) * dx + (py - y1) * dy) / l2) if l2 else 0.0
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def sample(px, py, size):
    """Return (r,g,b,a) at a logical pixel position, or None if transparent."""
    half = size / 2.0
    radius = size * 0.22
    if sd_round_rect(px, py, half, half, half, half, radius) > 0:
        return None

    # linear-gradient(135deg, C0, C1): top-left -> bottom-right
    t = clamp((px + py) / (2.0 * size))
    r = C0[0] + (C1[0] - C0[0]) * t
    g = C0[1] + (C1[1] - C0[1]) * t
    b = C0[2] + (C1[2] - C0[2]) * t

    # SVG viewBox 0..24 is drawn centered at 60% of the canvas
    u = (px / size - 0.2) * 40.0
    v = (py / size - 0.2) * 40.0
    white = (
        abs(sd_round_rect(u, v, 12, 11, 9, 7, 2)) <= 1.0  # screen outline
        or seg_dist(u, v, 12, 18, 12, 21) <= 1.0          # stand stem
        or seg_dist(u, v, 8, 21, 16, 21) <= 1.0           # stand base
    )
    if white:
        return 255, 255, 255, 255
    return r, g, b, 255


def make_png(path, size):
    rows = bytearray()
    n = SS * SS
    for y in range(size):
        rows.append(0)  # PNG filter type 0
        line = bytearray()
        for x in range(size):
            sr = sg = sb = sa = 0.0
            for dy in range(SS):
                py = y + (dy + 0.5) / SS
                for dx in range(SS):
                    px = x + (dx + 0.5) / SS
                    c = sample(px, py, size)
                    if c is None:
                        continue
                    # premultiplied alpha for correct edge blending
                    sr += c[0] * 255
                    sg += c[1] * 255
                    sb += c[2] * 255
                    sa += 255
            if sa <= 0:
                line.extend((0, 0, 0, 0))
            else:
                line.extend((int(sr / sa), int(sg / sa), int(sb / sa), int(sa / n)))
        rows.extend(line)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(rows), 9))
    png += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)
    print(path, os.path.getsize(path), "bytes")


base = os.path.dirname(os.path.abspath(__file__))
for name, size in (
    ("ui/images/icon_64.png", 64),
    ("ui/images/icon_256.png", 256),
    ("ICON.PNG", 64),
    ("ICON_256.PNG", 256),
):
    make_png(os.path.join(base, name), size)
