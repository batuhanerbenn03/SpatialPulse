# -*- coding: utf-8 -*-
"""SpatialPulse network + raster helpers (GPL-2.0). Standard library only, NO qgis imports (unit-testable)."""
import array
import concurrent.futures
import json
import math
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

UA = "SpatialPulse-QGIS/3.2"
OVERPASS_MIRRORS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
NODATA = -9999.0
KINDS = ("buildings", "roads", "trees", "parks", "water")


class FetchError(Exception):
    pass


def http_get(url, data=None, timeout=40):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- Overpass
def build_query(bbox, kinds, timeout=40):
    """bbox = (west, south, east, north) in EPSG:4326."""
    w, s, e, n = bbox
    bb = "(%.7f,%.7f,%.7f,%.7f)" % (s, w, n, e)
    q = []
    if "buildings" in kinds:
        q += ['way["building"]' + bb + ";", 'way["building:part"]' + bb + ";",
              'relation["building"]["type"="multipolygon"]' + bb + ";"]
    if "roads" in kinds:
        q += ['way["highway"]' + bb + ";"]
    if "trees" in kinds:
        q += ['node["natural"="tree"]' + bb + ";"]
    if "parks" in kinds:
        q += ['way["leisure"~"^(park|garden|pitch|playground|recreation_ground)$"]' + bb + ";",
              'relation["leisure"="park"]' + bb + ";", 'relation["landuse"="grass"]' + bb + ";",
              'way["landuse"~"^(grass|forest|meadow|recreation_ground|village_green|orchard)$"]' + bb + ";",
              'way["natural"~"^(wood|scrub|grassland)$"]' + bb + ";"]
    if "water" in kinds:
        q += ['way["natural"="water"]' + bb + ";", 'relation["natural"="water"]' + bb + ";",
              'way["waterway"~"^(river|stream|canal|drain)$"]' + bb + ";"]
    if not q:
        raise FetchError("No OSM kind selected")
    return "[out:json][timeout:%d];(%s);out tags geom;" % (timeout, "".join(q))


def fetch_overpass(query, mirrors=OVERPASS_MIRRORS, rounds=2, timeout=20, log=None, progress=None):
    """POST the query to each mirror in order; exponential backoff between full rounds."""
    body = urllib.parse.urlencode({"data": query}).encode("utf-8")
    errs = []
    for rnd in range(rounds):
        for m in mirrors:
            if progress:
                progress()
            try:
                raw = http_get(m, data=body, timeout=timeout)
                js = json.loads(raw.decode("utf-8"))
                rem = str(js.get("remark", "")).lower()
                if "elements" in js and "runtime error" not in rem and "timed out" not in rem:
                    return js
                errs.append("%s: %s" % (m, js.get("remark", "no elements")))
            except (urllib.error.URLError, OSError, ValueError) as exc:
                errs.append("%s: %s" % (m, exc))
            if log:
                log(errs[-1])
        if rnd < rounds - 1:
            time.sleep(2.0 * (2 ** rnd))
    raise FetchError("All Overpass mirrors failed: " + " | ".join(errs[-4:]))


def _num(v):
    if v is None:
        return None
    try:
        s = str(v).lower().replace("m", "").replace(",", ".").strip().split(";")[0]
        return float(s)
    except ValueError:
        return None


def _pip(x, y, ring):
    inside, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _join(ways):
    """Greedily join open ways (lists of (lon,lat)) into closed rings."""
    ways, rings = [list(w) for w in ways if len(w) > 1], []
    while ways:
        cur = ways.pop(0)
        while cur[0] != cur[-1]:
            for i, w in enumerate(ways):
                if w[0] == cur[-1]:
                    cur += w[1:]
                elif w[-1] == cur[-1]:
                    cur += w[::-1][1:]
                elif w[-1] == cur[0]:
                    cur = w[:-1] + cur
                elif w[0] == cur[0]:
                    cur = w[::-1][:-1] + cur
                else:
                    continue
                ways.pop(i)
                break
            else:
                break
        if len(cur) >= 4 and cur[0] == cur[-1]:
            rings.append(cur[:-1])
    return rings


def _geom_pts(el):
    return [(p["lon"], p["lat"]) for p in el.get("geometry", [])]


def classify(tags):
    if "building" in tags or "building:part" in tags:
        return "buildings"
    if "highway" in tags and tags.get("area") != "yes":
        return "roads"
    if tags.get("natural") == "tree":
        return "trees"
    if tags.get("natural") == "water" or "waterway" in tags:
        return "water"
    if tags.get("leisure") or tags.get("landuse") or tags.get("natural"):
        return "parks"
    return None


def props_for(kind, t):
    if kind == "buildings":
        return {"height": _num(t.get("height")), "building_levels": _num(t.get("building:levels")),
                "roof_shape": t.get("roof:shape"), "roof_height": _num(t.get("roof:height")),
                "material": t.get("building:material") or t.get("building:facade:material"),
                "name": t.get("name"), "building": t.get("building") or "part",
                "is_part": 1 if "building:part" in t and "building" not in t else 0}
    if kind == "roads":
        return {"highway": t.get("highway"), "lanes": _num(t.get("lanes")), "width": _num(t.get("width")),
                "oneway": t.get("oneway"), "name": t.get("name"), "surface": t.get("surface"),
                "tunnel": t.get("tunnel")}
    if kind == "trees":
        return {"leaf_type": t.get("leaf_type"), "genus": t.get("genus"), "species": t.get("species"),
                "height": _num(t.get("height"))}
    return {"natural": t.get("natural"), "waterway": t.get("waterway"), "water": t.get("water"),
            "leisure": t.get("leisure"), "landuse": t.get("landuse"), "name": t.get("name")}


def parse_overpass(js, kinds=KINDS):
    """-> {kind: [{"gtype": Polygon|LineString|Point, "coords": ..., "props": {...}}]}.
    Polygon coords = [outer, hole, ...] as lists of (lon, lat); LineString = [(lon,lat)]; Point = (lon,lat)."""
    out = {k: [] for k in KINDS}
    for el in js.get("elements", []):
        tags = el.get("tags") or {}
        kind = classify(tags)
        if kind is None or kind not in kinds:
            continue
        props = props_for(kind, tags)
        if el["type"] == "node":
            if kind == "trees":
                out[kind].append({"gtype": "Point", "coords": (el["lon"], el["lat"]), "props": props})
        elif el["type"] == "way":
            pts = _geom_pts(el)
            if len(pts) < 2:
                continue
            closed = pts[0] == pts[-1] and len(pts) >= 4
            if kind in ("roads",) or (kind == "water" and "waterway" in tags) or (not closed):
                if kind in ("roads", "water"):
                    out[kind].append({"gtype": "LineString", "coords": pts, "props": props})
            else:
                out[kind].append({"gtype": "Polygon", "coords": [pts[:-1]], "props": props})
        elif el["type"] == "relation" and kind in ("buildings", "water", "parks"):
            outers = _join([_geom_pts(m) for m in el.get("members", []) if m.get("role") == "outer"
                            and m.get("type") == "way"])
            inners = _join([_geom_pts(m) for m in el.get("members", []) if m.get("role") == "inner"
                            and m.get("type") == "way"])
            for o in outers:
                holes = [h for h in inners if _pip(h[0][0], h[0][1], o)]
                out[kind].append({"gtype": "Polygon", "coords": [o] + holes, "props": dict(props)})
    return out


# ------------------------------------------------------------- PNG decoder
def decode_png(data):
    """8-bit, non-interlaced PNG (gray/RGB/palette/GA/RGBA) -> (width, height, channels, [row bytes])."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    pos, idat, plte, hdr = 8, [], None, None
    while pos + 8 <= len(data):
        ln, tag = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if tag == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body)
        elif tag == b"PLTE":
            plte = body
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
    if hdr is None:
        raise ValueError("PNG without IHDR")
    w, h, depth, ctype, _, _, interlace = hdr
    if depth != 8 or interlace != 0:
        raise ValueError("unsupported PNG (bit depth %d, interlace %d)" % (depth, interlace))
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride, bpp = w * ch, ch
    rows, prev = [], bytearray(stride)
    p = 0
    for _ in range(h):
        ft = raw[p]
        cur = bytearray(raw[p + 1:p + 1 + stride])
        p += 1 + stride
        if ft == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 255
        elif ft == 2:
            cur = bytearray((a + b) & 255 for a, b in zip(cur, prev))
        elif ft == 3:
            for i in range(stride):
                left = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 255
        elif ft != 0:
            raise ValueError("bad PNG filter %d" % ft)
        rows.append(bytes(cur))
        prev = cur
    if ctype == 3:  # palette -> RGB
        pal = [plte[i:i + 3] for i in range(0, len(plte), 3)]
        rows = [b"".join(pal[v] for v in r) for r in rows]
        ch = 3
    return w, h, ch, rows


# --------------------------------------------------------------- Terrarium
def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    lat = max(-85.05112878, min(85.05112878, lat))
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_bounds_merc(x, y, z):
    o = 20037508.342789244
    size = 2 * o / (2 ** z)
    return -o + x * size, o - (y + 1) * size, -o + (x + 1) * size, o - y * size  # minx, miny, maxx, maxy


def terrarium_decode_rows(rows, ch):
    """Rows of RGB(A) bytes -> list of rows of metres: (R*256 + G + B/256) - 32768."""
    return [[r[i] * 256.0 + r[i + 1] + r[i + 2] / 256.0 - 32768.0 for i in range(0, len(r), ch)] for r in rows]


def fetch_terrarium(bbox, zmax=14, max_tiles=4, log=None, progress=None):
    """Mosaic of Terrarium tiles covering bbox (w,s,e,n). -> (width, height, rows, (minx,miny,maxx,maxy) EPSG:3857)."""
    w, s, e, n = bbox
    for z in range(zmax, 5, -1):
        x0, y1 = lonlat_to_tile(w, s, z)
        x1, y0 = lonlat_to_tile(e, n, z)
        if (x1 - x0 + 1) <= max_tiles and (y1 - y0 + 1) <= max_tiles:
            break
    nx, ny = x1 - x0 + 1, y1 - y0 + 1
    grid = [[NODATA] * (nx * 256) for _ in range(ny * 256)]
    got = 0

    def get_tile(url):  # worker thread: network + decode only, never touches Qt or the callbacks
        tw, th, ch, rows = decode_png(http_get(url, timeout=20))
        return th, terrarium_decode_rows(rows, ch)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        jobs = [(tx, ty, ex.submit(get_tile, TERRARIUM_URL.format(z=z, x=tx, y=ty)))
                for ty in range(y0, y1 + 1) for tx in range(x0, x1 + 1)]
        while progress:  # keep the GUI alive: pump events every 0.2 s from the calling thread while workers download
            progress()
            if not concurrent.futures.wait([j[2] for j in jobs], timeout=0.2)[1]:
                break
        for tx, ty, fut in jobs:  # mosaic assembled in submit order
            try:
                th, el = fut.result()
            except (urllib.error.URLError, OSError, ValueError, zlib.error, KeyError, IndexError) as exc:
                if log:
                    log("tile %d/%d/%d: %s" % (z, tx, ty, exc))
                continue
            got += 1
            for r in range(th):
                grid[(ty - y0) * 256 + r][(tx - x0) * 256:(tx - x0) * 256 + len(el[r])] = el[r]
    if not got:
        raise FetchError("No Terrarium tile could be downloaded")
    a = tile_bounds_merc(x0, y1, z)
    b = tile_bounds_merc(x1, y0, z)
    return nx * 256, ny * 256, grid, (a[0], a[1], b[2], b[3])


# ----------------------------------------------------------------- GeoTIFF
def write_geotiff(path, width, height, rows, merc_bounds):
    """Single-band Float32 little-endian uncompressed GeoTIFF, EPSG:3857, NoData -9999."""
    minx, miny, maxx, maxy = merc_bounds
    pix = array.array("f")
    for r in rows:
        pix.extend(r)
    if sys.byteorder != "little":
        pix.byteswap()
    img = pix.tobytes()
    nodata = b"-9999\x00"
    geokeys = (1, 1, 0, 3, 1024, 0, 1, 1, 1025, 0, 1, 1, 3072, 0, 1, 3857)
    scale = (maxx - minx) / width, (maxy - miny) / height, 0.0
    tie = (0.0, 0.0, 0.0, minx, maxy, 0.0)
    n_ent = 14
    ifd_len = 2 + n_ent * 12 + 4
    ext = {}
    blob = b""

    def put(key, b):
        nonlocal blob
        ext[key] = 8 + ifd_len + len(blob)
        blob += b + (b"\x00" if len(b) % 2 else b"")

    put("scale", struct.pack("<3d", *scale))
    put("tie", struct.pack("<6d", *tie))
    put("geo", struct.pack("<%dH" % len(geokeys), *geokeys))
    put("nodata", nodata)
    img_off = 8 + ifd_len + len(blob)
    # (tag, type, count, value-or-offset); types: 3 SHORT, 4 LONG, 12 DOUBLE, 2 ASCII
    ents = [(256, 4, 1, width), (257, 4, 1, height), (258, 3, 1, 32), (259, 3, 1, 1), (262, 3, 1, 1),
            (273, 4, 1, img_off), (277, 3, 1, 1), (278, 4, 1, height), (279, 4, 1, len(img)),
            (339, 3, 1, 3), (33550, 12, 3, ext["scale"]), (33922, 12, 6, ext["tie"]),
            (34735, 3, len(geokeys), ext["geo"]), (42113, 2, len(nodata), ext["nodata"])]
    ents.sort()
    ifd = struct.pack("<H", len(ents))
    for tag, typ, cnt, val in ents:
        ifd += struct.pack("<HHII", tag, typ, cnt, val)
    ifd += struct.pack("<I", 0)
    with open(path, "wb") as f:
        f.write(b"II*\x00" + struct.pack("<I", 8) + ifd + blob + img)
    return path
