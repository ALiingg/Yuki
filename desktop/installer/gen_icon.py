import math
import struct
import zlib
from pathlib import Path


def png_bytes(w: int, h: int, rgba: bytearray) -> bytes:
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        row = y * w * 4
        raw.extend(rgba[row : row + w * 4])

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def draw_snowflake(size: int) -> bytes:
    buf = bytearray(size * size * 4)
    cx = cy = (size - 1) / 2.0
    r_bg = size * 0.46
    for y in range(size):
        for x in range(size):
            dx, dy = x - cx, y - cy
            d = math.hypot(dx, dy)
            idx = (y * size + x) * 4
            if d <= r_bg:
                t = min(1.0, d / r_bg)
                r = int(12 + (1 - t) * 20)
                g = int(26 + (1 - t) * 42)
                b = int(48 + (1 - t) * 62)
                a = 255
                if d > r_bg - 1.2:
                    a = max(0, min(255, int(255 * (r_bg - d) / 1.2)))
                buf[idx : idx + 4] = bytes((r, g, b, a))

    def blend(px: float, py: float, col: tuple[int, int, int], alpha: float) -> None:
        ix, iy = int(round(px)), int(round(py))
        if 0 <= ix < size and 0 <= iy < size and alpha > 0:
            i = (iy * size + ix) * 4
            sr, sg, sb = col
            dr, dg, db, da = buf[i], buf[i + 1], buf[i + 2], buf[i + 3]
            buf[i] = int(sr * alpha + dr * (1 - alpha))
            buf[i + 1] = int(sg * alpha + dg * (1 - alpha))
            buf[i + 2] = int(sb * alpha + db * (1 - alpha))
            buf[i + 3] = max(da, int(255 * alpha))

    def draw_seg(x0: float, y0: float, x1: float, y1: float, thickness: float, col: tuple[int, int, int]) -> None:
        steps = max(2, int(math.hypot(x1 - x0, y1 - y0) * 3))
        rad = max(1, int(math.ceil(thickness + 1)))
        for s in range(steps + 1):
            t = s / steps
            px = x0 + (x1 - x0) * t
            py = y0 + (y1 - y0) * t
            ix, iy = int(px), int(py)
            for oy in range(-rad, rad + 1):
                for ox in range(-rad, rad + 1):
                    dd = math.hypot((ix + ox) - px, (iy + oy) - py)
                    if dd <= thickness:
                        a = max(0.0, min(1.0, (thickness - dd) * 1.4))
                        blend(ix + ox, iy + oy, col, a)

    arm = size * 0.34
    thick = max(1.1, size * 0.042)
    ice = (125, 211, 252)
    white = (240, 249, 255)
    for k in range(6):
        ang = math.radians(k * 60 - 90)
        ex = cx + math.cos(ang) * arm
        ey = cy + math.sin(ang) * arm
        draw_seg(cx, cy, ex, ey, thick, ice)
        draw_seg(cx, cy, ex, ey, thick * 0.55, white)
        for frac, blen in ((0.55, 0.36), (0.78, 0.24)):
            bx = cx + math.cos(ang) * arm * frac
            by = cy + math.sin(ang) * arm * frac
            for side in (-1, 1):
                ba = ang + side * math.radians(48)
                draw_seg(
                    bx,
                    by,
                    bx + math.cos(ba) * arm * blen,
                    by + math.sin(ba) * arm * blen,
                    thick * 0.72,
                    ice,
                )
    return png_bytes(size, size, buf)


def main() -> None:
    sizes = [256, 64, 48, 32, 16]
    pngs = [draw_snowflake(s) for s in sizes]
    out = bytearray(struct.pack("<HHH", 0, 1, len(sizes)))
    offset = 6 + 16 * len(sizes)
    for s, p in zip(sizes, pngs):
        w = 0 if s == 256 else s
        out.extend(struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(p), offset))
        offset += len(p)
    for p in pngs:
        out.extend(p)

    dest = Path(__file__).parent / "yuki.ico"
    dest.write_bytes(bytes(out))
    print(f"Wrote {dest} ({len(out)} bytes)")


if __name__ == "__main__":
    main()
