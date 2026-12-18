"""Builds spatialpulse_qgis.zip (QGIS Plugin Repository layout). Standard library only."""
import os
import struct
import zipfile
import zlib

ROOT = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(ROOT, "spatialpulse_qgis")


def make_icon(path, n=32):
    """Geometric 32x32 RGBA PNG: three city blocks on a dark tile plus a green pulse dot."""
    bg, dot = (22, 60, 100, 255), (90, 200, 120, 255)
    bars = [(5, 11, 20, (240, 245, 250, 255)), (12, 19, 12, (120, 170, 220, 255)), (20, 26, 16, (70, 140, 210, 255))]
    rows = []
    for y in range(n):
        row = bytearray([0])
        for x in range(n):
            c = bg
            for x0, x1, top, col in bars:
                if x0 <= x <= x1 and top <= y <= 27:
                    c = col
            if (x - 25) ** 2 + (y - 6) ** 2 <= 9:
                c = dot
            row += bytes(c)
        rows.append(bytes(row))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def main():
    icon = os.path.join(PLUGIN, "icon.png")
    if not os.path.exists(icon):
        make_icon(icon)
    out = os.path.join(ROOT, "spatialpulse_qgis.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(PLUGIN):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in files:
                if fn.endswith((".pyc", ".tmp")):
                    continue
                full = os.path.join(base, fn)
                z.write(full, os.path.relpath(full, ROOT).replace(os.sep, "/"))
    print("Built", out)
    with zipfile.ZipFile(out) as z:
        names = sorted(z.namelist())
    expected = sorted("spatialpulse_qgis/" + f for f in os.listdir(PLUGIN) if f != "__pycache__")
    for n in names:
        print("  ", n)
    assert "spatialpulse_qgis/fetchers.py" in names, "fetchers.py missing from the zip"
    assert names == expected, "zip does not match the plugin folder: %s vs %s" % (names, expected)
    print("Zip OK: %d files incl. fetchers.py" % len(names))


if __name__ == "__main__":
    main()
