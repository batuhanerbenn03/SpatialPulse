# -*- coding: utf-8 -*-
"""SpatialPulse network + raster helpers (GPL-2.0). Standard library only, NO qgis imports (unit-testable)."""
import array
import concurrent.futures
import gzip
import http.client
import json
import math
import ssl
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
OSM_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
TILE_SOURCES = {"osm": OSM_TILE_URL,  # (c) OpenStreetMap contributors
                "esri": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"}  # Esri, Maxar
TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
NODATA = -9999.0
KINDS = ("buildings", "roads", "trees", "parks", "water")


class FetchError(Exception):
    pass


OVERPASS_TIMEOUT, TILE_TIMEOUT = 20, 10
RETRY_STATUS = (429, 502, 503, 504)  # overloaded/rate-limited: go to the next mirror immediately, no sleep
NOTES = []  # visible warnings (e.g. SSL fallback) for the plugin to show in the message bar


def _open(req, timeout, context=None):
    return urllib.request.urlopen(req, timeout=timeout, context=context)


def _is_cert_error(exc):
    return isinstance(exc, ssl.SSLCertVerificationError) or isinstance(getattr(exc, "reason", None),
                                                                      ssl.SSLCertVerificationError)


def _http_fetch(url, data=None, timeout=OVERPASS_TIMEOUT, mirrors=None, log=None, validate=None, progress=None, headers=None):
    """The single entry point for every cloud call. Tries `mirrors` (or [url]) in order and returns the body bytes.
    Generic User-Agent only. Verified TLS first; ONLY after an ssl.SSLCertVerificationError one retry with an
    unverified context (read-only public data, never credentials) plus a visible warning. HTTP 429/502/503/504 and
    every other network error -> next mirror at once. Raises FetchError only (never a raw network exception)."""
    errs = []
    for u in (list(mirrors) if mirrors else [url]):
        if progress:
            progress()
        try:
            req = urllib.request.Request(u, data=data, headers=dict({"User-Agent": UA, "Accept": "*/*"}, **(headers or {})))
        except ValueError as exc:
            errs.append("%s: %s" % (u, exc))
            continue
        for ctx in (None, "unverified"):
            try:
                if ctx is None:
                    resp = _open(req, timeout)
                else:
                    resp = _open(req, timeout, ssl._create_unverified_context())
                with resp:
                    raw = resp.read()
                bad = validate(raw) if validate else None
                if bad:
                    errs.append("%s: %s" % (u, bad))
                    break
                return raw
            except urllib.error.HTTPError as exc:
                errs.append("%s: HTTP %d%s" % (u, exc.code, " (busy, next mirror)" if exc.code in RETRY_STATUS else ""))
                break
            except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
                if ctx is None and _is_cert_error(exc):
                    note = "WARNING: TLS certificate check failed for %s - retrying once WITHOUT verification " \
                           "(public read-only data)" % u.split("/")[2]
                    NOTES.append(note)
                    if log:
                        log(note)
                    continue
                errs.append("%s: %s" % (u, exc))
                break
        if log and errs:
            log(errs[-1])
    raise FetchError("; ".join(errs[-4:]) or "no target")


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


def _overpass_bad(raw):
    try:
        js = json.loads(raw.decode("utf-8"))
    except ValueError:
        return "not JSON"
    rem = str(js.get("remark", "")).lower()
    if "elements" not in js or "runtime error" in rem or "timed out" in rem:
        return js.get("remark", "no elements")
    return None


def fetch_overpass(query, mirrors=OVERPASS_MIRRORS, timeout=OVERPASS_TIMEOUT, log=None, progress=None):
    """POST the query to each mirror in order (immediate failover, no sleeping) -> parsed JSON."""
    body = urllib.parse.urlencode({"data": query}).encode("utf-8")
    raw = _http_fetch(None, data=body, timeout=timeout, mirrors=mirrors, log=log, validate=_overpass_bad,
                      progress=progress)
    return json.loads(raw.decode("utf-8"))


def _num(v):
    if v is None:
        return None
    try:
        s = str(v).lower().replace("m", "").replace(",", ".").strip().split(";")[0]
        n = float(s)
        return n if math.isfinite(n) and 0 < n <= 1000 else None
    except (TypeError, ValueError):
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
        tw, th, ch, rows = decode_png(_http_fetch(url, timeout=TILE_TIMEOUT, log=log))
        return th, terrarium_decode_rows(rows, ch)

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    try:
        jobs = [(tx, ty, ex.submit(get_tile, TERRARIUM_URL.format(z=z, x=tx, y=ty)))
                for ty in range(y0, y1 + 1) for tx in range(x0, x1 + 1)]
        while progress:  # keep the GUI alive: pump events every 0.2 s from the calling thread while workers download
            progress()
            if not concurrent.futures.wait([j[2] for j in jobs], timeout=0.2)[1]:
                break
        for tx, ty, fut in jobs:  # mosaic assembled in submit order
            try:
                th, el = fut.result()
            except (FetchError, urllib.error.URLError, OSError, ValueError, zlib.error, KeyError, IndexError,
                    TypeError, struct.error) as exc:
                if log:
                    log("tile %d/%d/%d: %s" % (z, tx, ty, exc))
                continue
            got += 1
            for r in range(th):
                grid[(ty - y0) * 256 + r][(tx - x0) * 256:(tx - x0) * 256 + len(el[r])] = el[r]
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        ex.shutdown(wait=True)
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


# ------------------------------------------------- height-source pure helpers
HEIGHT_SRC = ("USER_VERIFIED", "VLM_VERIFIED", "OSM_REAL", "SAT_GHSL_DSM", "ML_HEIGHT", "URBAN_EST", "DEFAULT_6M", "MANUAL")
HEIGHT_EDIT_FIELDS = ("height", "yukseklik", "h")
FLOOR_EDIT_FIELDS = ("building_levels", "kat", "kat_adedi", "floors", "levels")
ROAD_BONUS = {"motorway": 6.0, "trunk": 6.0, "primary": 6.0, "secondary": 4.0, "tertiary": 2.0, "unclassified": 0.0,
              "residential": 0.0, "living_street": -1.0, "service": -3.0, "footway": -3.0, "path": -3.0,
              "pedestrian": -2.0, "track": -3.0}


def lonlat_to_utm(lon, lat, zone=None):
    """WGS84 -> UTM metres (Snyder series). Returns (easting, northing, zone)."""
    a, f, k0 = 6378137.0, 1 / 298.257223563, 0.9996
    e2 = f * (2 - f)
    ep2 = e2 / (1 - e2)
    zone = zone or max(1, min(60, int((lon + 180.0) // 6.0) + 1))
    phi, lam = math.radians(lat), math.radians(lon) - math.radians((zone - 1) * 6 - 180 + 3)
    s, c, t = math.sin(phi), math.cos(phi), math.tan(phi)
    n = a / math.sqrt(1 - e2 * s * s)
    T, C, A = t * t, ep2 * c * c, c * lam
    m = a * ((1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256) * phi
             - (3 * e2 / 8 + 3 * e2 ** 2 / 32 + 45 * e2 ** 3 / 1024) * math.sin(2 * phi)
             + (15 * e2 ** 2 / 256 + 45 * e2 ** 3 / 1024) * math.sin(4 * phi) - 35 * e2 ** 3 / 3072 * math.sin(6 * phi))
    x = k0 * n * (A + (1 - T + C) * A ** 3 / 6 + (5 - 18 * T + T * T + 72 * C - 58 * ep2) * A ** 5 / 120) + 500000.0
    y = k0 * (m + n * t * (A * A / 2 + (5 - T + 9 * C + 4 * C * C) * A ** 4 / 24
                           + (61 - 58 * T + T * T + 600 * C - 330 * ep2) * A ** 6 / 720))
    return x, (y + 1e7 if lat < 0 else y), zone


def _shoelace(pts):
    return abs(0.5 * sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
                         for i in range(len(pts))))


def ring_area_m2(ring_lonlat):
    """True area in m2: project to metric UTM first (never shoelace on degrees)."""
    zone = lonlat_to_utm(ring_lonlat[0][0], ring_lonlat[0][1])[2]
    return _shoelace([lonlat_to_utm(x, y, zone)[:2] for x, y in ring_lonlat])


def _seg_dist(px, py, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    d2 = dx * dx + dy * dy
    t = 0.0 if d2 == 0 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / d2))
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def nearest_road_class(x, y, segs, radius=30.0):
    """segs = [(highway, [(x,y),...])] in metres. Class of the nearest road within `radius` m, else None."""
    best, cls = radius, None
    for hw, pts in segs:
        for a, b in zip(pts, pts[1:]):
            d = _seg_dist(x, y, a, b)
            if d <= best:
                best, cls = d, hw
    return cls


def urban_estimate(area_m2, road_class):
    """Plausible urban height 6..24 m from true footprint area (m2) and the neighbouring road class."""
    base = 6.0 if area_m2 < 40 else 9.0 if area_m2 < 120 else 12.0 if area_m2 < 300 else 15.0 if area_m2 < 800 else 18.0
    return max(6.0, min(24.0, base + ROAD_BONUS.get(road_class, 0.0)))


def decide_height(osm_height, osm_levels, mode, manual_floors=5, dsm_height=None, area_m2=0.0, road_class=None):
    """-> (height_m or None, height_src). height None = 'derive from the OSM attributes' (levels roof-on-top)."""
    osm_height = _num(osm_height)
    if osm_height is not None:
        return clamp_height(osm_height, "OSM_REAL"), "OSM_REAL"
    if osm_levels is not None:
        return None, "OSM_REAL"
    if mode == 2:
        return 6.0, "DEFAULT_6M"
    if mode == 3:
        return clamp_height(manual_floors * 3.0, "MANUAL"), "MANUAL"
    if dsm_height is not None and 2.0 <= dsm_height <= 300.0:
        return clamp_height(float(dsm_height), "SAT_GHSL_DSM"), "SAT_GHSL_DSM"
    return clamp_height(urban_estimate(area_m2, road_class), "URBAN_EST"), "URBAN_EST"


def decide_shape_src(roof_shape, height_src):
    if roof_shape:
        return "OSM_ROOF"
    return "FOOTPRINT_EST" if height_src in ("URBAN_EST", "SAT_GHSL_DSM") else "FLAT_DEFAULT"


def skirt_for(zs, skirt):
    """Buildings whose footprint touches coastal levels (DEM z <= 0.3 m) get a skirt of at least 1.5 m."""
    return max(skirt, 1.5) if zs and min(zs) <= 0.3 else skirt


def should_mark_verified(changed_names, current_src, locked):
    """Live-edit rule: a committed height/floors edit (not made by the plugin itself) -> USER_VERIFIED."""
    if locked or current_src == "USER_VERIFIED":
        return False
    names = {str(n).lower() for n in changed_names}
    return bool(names & set(HEIGHT_EDIT_FIELDS + FLOOR_EDIT_FIELDS))


# ------------------------------------------------------------ v3.5 layer / crossing rules (pure, unit-tested)
# Z of each TOP surface above the DEM (m). Strict stack: terrain < asphalt < markings < park < sidewalk < curb.
Z_OFF = {"asphalt": 0.15, "marking": 0.20, "park": 0.25, "sidewalk": 0.30, "bike": 0.30, "median": 0.30, "curb": 0.35}
SEA_LEVEL = 0.10  # DEM cells <= this are sea: flattened to 0.0 m and given D5_Water INSIDE the terrain mesh (no separate plane)
HEIGHT_MIN, HEIGHT_MAX = 3.0, 120.0
MARK_SKIRT, ZEBRA_MIN_CENTER = 0.03, 4.5
ZEBRA_SETBACK, STRIPE_W, STRIPE_PITCH, ZEBRA_LEN = 3.5, 0.5, 1.0, 3.0
FURNITURE_BUILDING_GAP = 1.5


def zebra_offsets(width):
    """Centre offsets (m) of 0.50 m stripes / 0.50 m gaps across a road of this width; [] when too narrow."""
    half = width / 2.0 - 0.35 - STRIPE_W / 2.0
    if width < 5.5 or half < STRIPE_PITCH:
        return []
    n = int(half // STRIPE_PITCH)
    return [k * STRIPE_PITCH for k in range(-n, n + 1)]


def zebra_span(seg_len, mouth, at_end):
    """Along-segment (d_start, d_end) of a crossing block whose near edge is ZEBRA_SETBACK behind the junction mouth.
    at_end: junction is at the segment end (else the start). None if the segment is too short to hold it."""
    near = max(ZEBRA_MIN_CENTER, mouth + ZEBRA_SETBACK)  # never closer than 4.5 m to the junction centre
    if seg_len < near + ZEBRA_LEN + 2.0:
        return None
    return (seg_len - near - ZEBRA_LEN, seg_len - near) if at_end else (near, near + ZEBRA_LEN)


def junction_angle_ok(d1, d2, min_deg=45.0):
    """False for acute (< 45 deg) junctions: direction vectors of the two roads leaving the junction node."""
    l1, l2 = math.hypot(*d1), math.hypot(*d2)
    if l1 == 0 or l2 == 0:
        return False
    return abs(d1[0] * d2[0] + d1[1] * d2[1]) / (l1 * l2) <= math.cos(math.radians(min_deg))


# Road widths (m) per OSM highway class. Pedestrian-type classes are drawn as walkway surface (WALK_CLASSES).
ROAD_WIDTH = {"motorway": 14.0, "trunk": 12.0, "primary": 10.0, "secondary": 8.5, "tertiary": 7.0, "unclassified": 5.0,
              "residential": 6.0, "service": 4.0, "living_street": 3.5, "pedestrian": 3.5, "path": 2.0, "steps": 2.0,
              "track": 2.0, "footway": 2.0, "motorway_link": 6.0, "trunk_link": 6.0, "primary_link": 6.0,
              "secondary_link": 5.0, "tertiary_link": 5.0}
WALK_CLASSES = ("pedestrian", "path", "steps", "track", "footway")
VEHICLE_MARKED = ("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential",
                  "motorway_link", "trunk_link", "primary_link", "secondary_link", "tertiary_link")


def road_width(hw, width_tag=None, lanes=None):
    """Realistic carriageway width: explicit width tag (>= 2 m) > lanes*3+0.6 (vehicle roads) > class table."""
    if width_tag and width_tag >= 2.0:
        w = width_tag
    elif lanes and hw not in WALK_CLASSES:
        w = lanes * 3.0 + 0.6
    else:
        w = ROAD_WIDTH.get(hw, 6.0)
    return max(2.0 if hw in WALK_CLASSES else MIN_ROAD_WIDTH, min(w, 24.0))


def markings_allowed(hw, width):
    """Centre line / crosswalk only on vehicle roads at least 5.5 m wide: never on alleys, service roads or paths."""
    return hw in VEHICLE_MARKED and width >= 5.5


def class_counts(items):
    """{highway class: count} of parsed road items (field diagnostic shown after a fetch)."""
    out = {}
    for it in items:
        k = (it.get("props") or {}).get("highway") or "?"
        out[k] = out.get(k, 0) + 1
    return out


def sea_flatten(z):
    """Coastal DEM: cells at/under SEA_LEVEL become exactly 0.0 m (they get the water material in Blender)."""
    return [0.0 if v <= SEA_LEVEL else v for v in z]


def grid_size(width, height, step=10.0, lo=64, hi=192):
    """DEM grid (cols, rows): one cell per ~10 m, at least 64x64, at most 192 per side."""
    f = lambda m: int(min(hi, max(lo, math.ceil(m / step) + 1)))
    return f(width), f(height)


def building_base(zs):
    """QGIS-only fallback (no terrain in Blender): flat footprint level = lowest terrain under it, no skirt, no plinth."""
    return min(zs)


def roof_level(zs, height):
    """Eave/roof level of a building = highest terrain under the footprint + its real height (height stays exact)."""
    return max(zs) + height


def upsample_factor(cols, rows, cell, target=5.0, max_verts=120000):
    """Integer grid refinement so DEM cells end up ~5 m wide (never more than max_verts vertices)."""
    k = max(1, round(cell / target))
    while k > 1 and ((cols - 1) * k + 1) * ((rows - 1) * k + 1) > max_verts:
        k -= 1
    return k


def _cr(p0, p1, p2, p3, t):
    """Catmull-Rom (bicubic basis) clamped to its 4 samples: smooth, passes through the data, never overshoots."""
    v = 0.5 * (2 * p1 + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t * t + (-p0 + 3 * p1 - 3 * p2 + p3) * t ** 3)
    return min(max(v, min(p0, p1, p2, p3)), max(p0, p1, p2, p3))


def bicubic_upsample(z, cols, rows, k):
    """Row-major grid -> (z2, cols2, rows2) refined k times with bicubic (Catmull-Rom) interpolation; original nodes kept."""
    if k <= 1:
        return list(z), cols, rows
    C, R = (cols - 1) * k + 1, (rows - 1) * k + 1

    def g0(i, j):  # in-range row j; linear extrapolation beyond the left/right edge (planes stay planes at the border)
        r = j * cols
        if i < 0:
            return 2 * z[r] - z[r + 1]
        if i >= cols:
            return 2 * z[r + cols - 1] - z[r + cols - 2]
        return z[r + i]

    def g(i, j):
        if j < 0:
            return 2 * g0(i, 0) - g0(i, 1)
        if j >= rows:
            return 2 * g0(i, rows - 1) - g0(i, rows - 2)
        return g0(i, j)
    out = [0.0] * (C * R)
    for J in range(R):
        j, fy = divmod(J, k)
        fy /= k
        for I in range(C):
            i, fx = divmod(I, k)
            fx /= k
            if fx == 0.0 and fy == 0.0:
                out[J * C + I] = g(i, j)
            else:
                out[J * C + I] = _cr(*[_cr(g(i - 1, jj), g(i, jj), g(i + 1, jj), g(i + 2, jj), fx)
                                       for jj in (j - 1, j, j + 1, j + 2)], fy)
    return out, C, R


def clamp_height(h, src):
    """Heights are locked to 3..120 m unless the user verified them by hand."""
    return h if (h is None or src == "USER_VERIFIED") else max(HEIGHT_MIN, min(HEIGHT_MAX, float(h)))


def tile_plan(bbox, zmax=17, max_tiles=4):
    """Largest zoom <= zmax whose tile block covering bbox (w,s,e,n) is <= max_tiles per side -> (z, x0, y0, x1, y1)."""
    w, s, e, n = bbox
    for z in range(zmax, 5, -1):
        x0, y1 = lonlat_to_tile(w, s, z)
        x1, y0 = lonlat_to_tile(e, n, z)
        if (x1 - x0 + 1) <= max_tiles and (y1 - y0 + 1) <= max_tiles:
            break
    return z, x0, y0, x1, y1


def fetch_osm_tiles(bbox, zmax=17, max_tiles=4, log=None, progress=None, source="osm"):
    """Raw OSM raster tiles (<= 16) for the basemap: -> (z, x0, y0, x1, y1, {(x, y): png_bytes}). Stitched by the plugin."""
    z, x0, y0, x1, y1 = tile_plan(bbox, zmax, max_tiles)
    tiles = {}
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            try:
                tiles[(x, y)] = _http_fetch(TILE_SOURCES.get(source, OSM_TILE_URL).format(z=z, x=x, y=y), timeout=20, log=log, progress=progress)
            except FetchError:
                continue
    if not tiles:
        raise FetchError("no OSM basemap tiles could be downloaded")
    return z, x0, y0, x1, y1, tiles


def furniture_ok(in_walkable, in_asphalt, dist_building):
    """Lamp/tree rule: on sidewalk/median/park only, never on asphalt/crossing, >= 1.5 m from any building.
    in_walkable=None means the batch has no sidewalk/park polygons (zone test skipped)."""
    return (in_walkable is not False) and not in_asphalt and dist_building >= FURNITURE_BUILDING_GAP


# ------------------------------------------------------------- v4.2 metric UTM helpers (pure, tested)
MIN_ROAD_WIDTH = 2.5  # carriageways are never narrower than this (walkway classes keep their own 2.0 m)


def utm_epsg(lat, lon):
    """EPSG code of the local metric UTM zone (Izmir 27.1E -> 32635). Every buffer/area/width is computed there."""
    zone = max(1, min(60, int((lon + 180.0) // 6.0) + 1))
    return (32600 if lat >= 0 else 32700) + zone


def mercator_scale(lat):
    """EPSG:3857 stretches lengths by 1/cos(lat): ~1.276 at 38.4 N (real distance is 21.7 % shorter than the screen says)."""
    return 1.0 / math.cos(math.radians(lat))


def merc_to_lonlat(mx, my):
    r = 6378137.0
    return math.degrees(mx / r), math.degrees(2.0 * math.atan(math.exp(my / r)) - math.pi / 2.0)


def lonlat_to_merc(lon, lat):
    r = 6378137.0
    return r * math.radians(lon), r * math.log(math.tan(math.pi / 4.0 + math.radians(lat) / 2.0))


# ----------------------------------------------------- v4.3 Overture Maps (PMTiles + MVT) - real open data, zero invention
OVERTURE_TILES = "https://overturemaps-extras-us-west-2.s3.us-west-2.amazonaws.com/tiles/{release}/{theme}.pmtiles"
OVERTURE_STAC = "https://stac.overturemaps.org/catalog.json"
OVERTURE_FALLBACK = ("2026-12-16.0", "2026-11-18.0", "2026-10-21.0")
OVERTURE_ZOOM = 14  # tiles carry full detail at z14 (buildings from z6, building_part from z8)
OVERTURE_ROADS = ("motorway", "trunk", "primary", "secondary", "tertiary", "residential", "living_street", "unclassified",
                  "service", "pedestrian", "footway", "steps", "path", "track", "cycleway")


def _pb_varint(b, i):
    v = s = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 127) << s
        s += 7
        if c < 128:
            return v, i


def _pb_fields(b):
    i = 0
    while i < len(b):
        k, i = _pb_varint(b, i)
        f, w = k >> 3, k & 7
        if w == 0:
            v, i = _pb_varint(b, i)
        elif w == 2:
            n, i = _pb_varint(b, i)
            v = b[i:i + n]
            i += n
        elif w == 1:
            v, i = b[i:i + 8], i + 8
        elif w == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise FetchError("unsupported protobuf wire type %d" % w)
        yield f, w, v


def _zz(n):
    return (n >> 1) ^ -(n & 1)


def tile_id(z, x, y):
    """PMTiles Hilbert tile id (z0 = 0, z1 = 1..4 in the order (0,0) (0,1) (1,1) (1,0))."""
    acc = ((1 << (2 * z)) - 1) // 3
    n, d, s = 1 << z, 0, (1 << z) // 2
    while s > 0:
        rx, ry = 1 if x & s else 0, 1 if y & s else 0
        d += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                x, y = n - 1 - x, n - 1 - y
            x, y = y, x
        s //= 2
    return acc + d


def _pm_dir(raw):
    n, i = _pb_varint(raw, 0)
    ids, prev = [], 0
    for _ in range(n):
        d, i = _pb_varint(raw, i)
        prev += d
        ids.append(prev)
    runs, lens, offs = [], [], []
    for _ in range(n):
        v, i = _pb_varint(raw, i)
        runs.append(v)
    for _ in range(n):
        v, i = _pb_varint(raw, i)
        lens.append(v)
    po = pl = 0
    for k in range(n):
        v, i = _pb_varint(raw, i)
        o = po + pl if (v == 0 and k > 0) else v - 1
        offs.append(o)
        po, pl = o, lens[k]
    return list(zip(ids, runs, lens, offs))


class PMTilesReader:
    """Minimal PMTiles v3 reader. fetch_range(offset, length) -> bytes is injected (HTTP Range in production)."""

    def __init__(self, fetch_range):
        self.fr = fetch_range
        h = fetch_range(0, 127)
        if len(h) < 127 or h[:7] != b"PMTiles" or h[7] != 3:
            raise FetchError("not a PMTiles v3 archive")
        (self.root_off, self.root_len, _mo, _ml, self.leaf_off, _ll, self.data_off, _dl) = struct.unpack("<8Q", h[8:72])
        self.internal, self.tile_comp, self.tile_type, self.minz, self.maxz = h[97], h[98], h[99], h[100], h[101]
        if self.tile_type != 1:
            raise FetchError("PMTiles archive does not hold vector tiles")
        self._dirs = {}

    def _unz(self, raw, comp):
        return gzip.decompress(raw) if comp == 2 else raw

    def _dir(self, off, ln):
        if (off, ln) not in self._dirs:
            self._dirs[(off, ln)] = _pm_dir(self._unz(self.fr(off, ln), self.internal))
        return self._dirs[(off, ln)]

    def tile(self, z, x, y):
        """Decompressed MVT bytes of tile z/x/y, or None when the archive has no such tile."""
        tid = tile_id(z, x, y)
        off, ln = self.root_off, self.root_len
        for _ in range(4):
            entries = self._dir(off, ln)
            lo, hi = 0, len(entries) - 1
            best = None
            while lo <= hi:
                mid = (lo + hi) // 2
                if entries[mid][0] <= tid:
                    best, lo = mid, mid + 1
                else:
                    hi = mid - 1
            if best is None:
                return None
            eid, run, length, o = entries[best]
            if run > 0:
                if tid >= eid + run:
                    return None
                return self._unz(self.fr(self.data_off + o, length), self.tile_comp)
            off, ln = self.leaf_off + o, length
        return None


def decode_mvt(data):
    """Mapbox Vector Tile -> {layer: {"extent": n, "features": [{"type": 1|2|3, "props": {...}, "geom": ...}]}}.
    geom: type 1 = [(x, y)], type 2 = [[(x, y)..]], type 3 = [[ring, hole..]] (rings open, tile units, y down)."""
    out = {}
    for f, _w, lb in _pb_fields(data):
        if f != 3:
            continue
        name, keys, vals, feats, extent = "", [], [], [], 4096
        for ff, _ww, v in _pb_fields(lb):
            if ff == 1:
                name = v.decode("utf-8", "replace")
            elif ff == 2:
                feats.append(v)
            elif ff == 3:
                keys.append(v.decode("utf-8", "replace"))
            elif ff == 4:
                val = None
                for f2, _w2, v2 in _pb_fields(v):
                    val = {1: lambda q: q.decode("utf-8", "replace"), 2: lambda q: struct.unpack("<f", q)[0],
                           3: lambda q: struct.unpack("<d", q)[0], 4: lambda q: q, 5: lambda q: q,
                           6: lambda q: _zz(q), 7: lambda q: bool(q)}.get(f2, lambda q: None)(v2)
                vals.append(val)
            elif ff == 5:
                extent = v
        layer = {"extent": extent, "features": []}
        for fb in feats:
            tags, gtype, geo = [], 0, b""
            for f3, _w3, v3 in _pb_fields(fb):
                if f3 == 2:
                    j = 0
                    while j < len(v3):
                        t, j = _pb_varint(v3, j)
                        tags.append(t)
                elif f3 == 3:
                    gtype = v3
                elif f3 == 4:
                    geo = v3
            props = {keys[tags[k]]: vals[tags[k + 1]] for k in range(0, len(tags) - 1, 2)}
            layer["features"].append({"type": gtype, "props": props, "geom": _mvt_geom(gtype, geo)})
        out[name] = layer
    return out


def _mvt_geom(gtype, geo):
    parts, cur, cx, cy, i = [], [], 0, 0, 0
    while i < len(geo):
        cmd, i = _pb_varint(geo, i)
        cmd, count = cmd & 7, cmd >> 3
        for _ in range(count):
            if cmd == 7:
                if cur:
                    parts.append(cur)
                    cur = []
                continue
            dx, i = _pb_varint(geo, i)
            dy, i = _pb_varint(geo, i)
            cx, cy = cx + _zz(dx), cy + _zz(dy)
            if cmd == 1 and gtype != 1 and cur:
                parts.append(cur)
                cur = []
            cur.append((cx, cy))
            if cmd == 1 and gtype == 1:
                parts.append(cur)
                cur = []
    if cur:
        parts.append(cur)
    if gtype == 1:
        return [p[0] for p in parts]
    if gtype == 2:
        return parts
    polys = []  # surveyor area > 0 = exterior ring, < 0 = hole of the previous exterior
    for ring in parts:
        a = sum(ring[k][0] * ring[(k + 1) % len(ring)][1] - ring[(k + 1) % len(ring)][0] * ring[k][1] for k in range(len(ring)))
        if a > 0 or not polys:
            polys.append([ring])
        else:
            polys[-1].append(ring)
    return polys


def mvt_to_lonlat(z, tx, ty, extent, px, py):
    minx, miny, maxx, maxy = tile_bounds_merc(tx, ty, z)
    return merc_to_lonlat(minx + px / extent * (maxx - minx), maxy - py / extent * (maxy - miny))


def _json_prop(v):
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None


def overture_latest_release():
    """Latest Overture release id from the STAC catalog; known recent releases when the catalog is unreachable."""
    try:
        latest = json.loads(_http_fetch(OVERTURE_STAC, timeout=15)).get("latest")
        if latest:
            return [latest] + [r for r in OVERTURE_FALLBACK if r != latest]
    except (FetchError, ValueError):
        pass
    return list(OVERTURE_FALLBACK)


def overture_building(feat, z, tx, ty, extent):
    """MVT building feature -> list of parse_overpass-style items ([] for OSM-sourced, underground, tile-clipped, malformed)."""
    p = feat["props"]
    if feat["type"] != 3 or p.get("is_underground") in (1, True):
        return []
    src = _json_prop(p.get("sources")) or []
    if not src or any((s_.get("provider") == "osm" or s_.get("dataset") == "OpenStreetMap") for s_ in src if isinstance(s_, dict)):
        return []  # OSM already has it (and our own OSM fetch is the authority)
    h, fl = _num(p.get("height")), _num(p.get("num_floors"))
    nm = (_json_prop(p.get("names")) or {}).get("primary") if p.get("names") else None
    out = []
    for poly in feat["geom"]:
        pts = [pt for ring in poly for pt in ring]
        if any(x <= 0 or y <= 0 or x >= extent or y >= extent for x, y in pts):
            continue  # clipped at the tile border: a partial footprint would be a fabricated shape
        rings = [[mvt_to_lonlat(z, tx, ty, extent, x, y) for x, y in ring] for ring in poly if len(ring) >= 3]
        if rings:
            out.append({"gtype": "Polygon", "coords": rings,
                        "props": {"height": h, "building_levels": fl, "roof_shape": p.get("roof_shape"),
                                  "roof_height": _num(p.get("roof_height")), "material": p.get("facade_material"), "name": nm,
                                  "building": "yes", "is_part": 0, "shape_src": "ML_FOOTPRINT",
                                  "height_src": "ML_HEIGHT" if (h or fl) else None, "_id": p.get("id")}})
    return out


def overture_roads(feat, z, tx, ty, extent):
    """MVT transportation segment -> list of parse_overpass-style LineString items (road class mapped to OSM highway)."""
    p = feat["props"]
    if feat["type"] != 2 or p.get("subtype") != "road" or p.get("class") not in OVERTURE_ROADS \
            or p.get("subclass") in ("sidewalk", "crosswalk"):
        return []
    nm = (_json_prop(p.get("names")) or {}).get("primary") if p.get("names") else None
    return [{"gtype": "LineString", "coords": [mvt_to_lonlat(z, tx, ty, extent, x, y) for x, y in line],
             "props": {"highway": p["class"], "lanes": None, "width": None, "oneway": None, "name": nm, "surface": None,
                       "tunnel": None, "shape_src": "OVERTURE_ROAD"}} for line in feat["geom"] if len(line) >= 2]


def fetch_overture(bbox, themes=("buildings", "roads"), max_tiles=6, log=None, progress=None, release=None):
    """Real Overture buildings (ML-only footprints) / road segments for bbox (w, s, e, n) via HTTP-Range PMTiles reads.
    -> {"buildings": [...], "roads": [...], "release": id}. Raises FetchError (the caller then continues with OSM only)."""
    w, s_, e, n = bbox
    x0, y1 = lonlat_to_tile(w, s_, OVERTURE_ZOOM)
    x1, y0 = lonlat_to_tile(e, n, OVERTURE_ZOOM)
    if (x1 - x0 + 1) > max_tiles or (y1 - y0 + 1) > max_tiles:
        raise FetchError("area too large for Overture tiles (max %d x %d z%d tiles)" % (max_tiles, max_tiles, OVERTURE_ZOOM))
    errs, out = [], None
    for rel in ([release] if release else overture_latest_release()):
        out = {"buildings": [], "roads": [], "release": rel}
        try:
            for theme, key, layer in (("buildings", "buildings", "building"), ("transportation", "roads", "segment")):
                if key not in themes:
                    continue
                url = OVERTURE_TILES.format(release=rel, theme=theme)
                rd = PMTilesReader(lambda o, ln, u=url: _http_fetch(
                    u, timeout=40, log=log, progress=progress, headers={"Range": "bytes=%d-%d" % (o, o + ln - 1)}))
                seen = set()
                for tx in range(x0, x1 + 1):
                    for ty in range(y0, y1 + 1):
                        raw = rd.tile(OVERTURE_ZOOM, tx, ty)
                        lay = decode_mvt(raw).get(layer) if raw else None
                        for feat in (lay or {"features": []})["features"]:
                            if key == "buildings":
                                for it in overture_building(feat, OVERTURE_ZOOM, tx, ty, lay["extent"]):
                                    bkey = (it["props"]["_id"], round(it["coords"][0][0][0], 7), round(it["coords"][0][0][1], 7))
                                    if bkey not in seen:  # buffered neighbour tiles repeat the same feature
                                        seen.add(bkey)
                                        out["buildings"].append(it)
                            else:
                                out["roads"] += overture_roads(feat, OVERTURE_ZOOM, tx, ty, lay["extent"])
            return out
        except (FetchError, struct.error, ValueError, IndexError, OSError, KeyError, EOFError) as exc:
            errs.append("%s: %s" % (rel, exc))
    raise FetchError("Overture unavailable (%s)" % "; ".join(errs[-2:]))


# ---------------------------------------------------- duplicate elimination (pure geometry, lon/lat or metres)
def _cross(ax, ay, bx, by, cx, cy):
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _seg_cross(p1, p2, p3, p4, eps=1e-12):
    d1, d2 = _cross(*p3, *p4, *p1), _cross(*p3, *p4, *p2)
    d3, d4 = _cross(*p1, *p2, *p3), _cross(*p1, *p2, *p4)
    return d1 * d2 < -eps and d3 * d4 < -eps  # proper crossing only: touching / shared edges do not count


def polys_intersect(a, b):
    """True when two simple rings overlap (proper edge crossing or one lies inside the other); sharing a border is not overlap."""
    ax, ay = [p[0] for p in a], [p[1] for p in a]
    bx, by = [p[0] for p in b], [p[1] for p in b]
    if max(ax) < min(bx) or max(bx) < min(ax) or max(ay) < min(by) or max(by) < min(ay):
        return False
    na, nb = len(a), len(b)
    for i in range(na):
        for j in range(nb):
            if _seg_cross(a[i], a[(i + 1) % na], b[j], b[(j + 1) % nb]):
                return True
    ca = (sum(ax) / na, sum(ay) / na)
    cb = (sum(bx) / nb, sum(by) / nb)
    if _pip(ca[0], ca[1], b) or _pip(cb[0], cb[1], a):
        return True
    return any(_pip(x, y, b) and min(_seg_dist(x, y, b[j], b[(j + 1) % nb]) for j in range(nb)) > 1e-9 for x, y in a) or \
        any(_pip(x, y, a) and min(_seg_dist(x, y, a[j], a[(j + 1) % na]) for j in range(na)) > 1e-9 for x, y in b)


def drop_intersecting(items, others):
    """Items (parse_overpass polygons) that do NOT overlap any ring in `others` (outer rings, same CRS). Priority rule:
    others (official / OSM) always win over the items (ML)."""
    if not others:
        return list(items)
    cell = 0.002
    grid = {}
    for k, ring in enumerate(others):
        for cx in range(int(min(p[0] for p in ring) // cell), int(max(p[0] for p in ring) // cell) + 1):
            for cy in range(int(min(p[1] for p in ring) // cell), int(max(p[1] for p in ring) // cell) + 1):
                grid.setdefault((cx, cy), []).append(k)
    kept = []
    for it in items:
        ring = it["coords"][0]
        cand = set()
        for cx in range(int(min(p[0] for p in ring) // cell), int(max(p[0] for p in ring) // cell) + 1):
            for cy in range(int(min(p[1] for p in ring) // cell), int(max(p[1] for p in ring) // cell) + 1):
                cand.update(grid.get((cx, cy), ()))
        if not any(polys_intersect(ring, others[k]) for k in cand):
            kept.append(it)
    return kept


OVERTURE_DEDUPE_BUFFER = 2.0  # m: an Overture road within 2 m of an OSM line is the same road; a parallel side street (>2 m) is kept
MIN_BUILDING_PIECE = 15.0     # m2: ML building remnants smaller than this after the road cut are dropped


def keep_pieces(areas, min_area=MIN_BUILDING_PIECE):
    """Indexes of building pieces (m2) worth keeping after the road difference."""
    return [i for i, a in enumerate(areas) if a >= min_area]


def new_road_runs(coords, osm_lines, buffer=OVERTURE_DEDUPE_BUFFER, step=2.0, min_run=10.0):
    """Parts of a (lon, lat) polyline NOT within `buffer` metres of any OSM line: list of polylines (>= min_run m long),
    each a sub-path of the real segment (sampled every `step` m, original vertices kept) - nothing is invented."""
    lat0 = sum(p[1] for p in coords) / len(coords)
    kx, ky = 111320.0 * math.cos(math.radians(lat0)), 110574.0
    prj = lambda p: (p[0] * kx, p[1] * ky)
    grid, cell = {}, 25.0
    for line in osm_lines:
        pl = [prj(p) for p in line]
        for a, b in zip(pl, pl[1:]):
            for cx in range(int((min(a[0], b[0]) - buffer) // cell), int((max(a[0], b[0]) + buffer) // cell) + 1):
                for cy in range(int((min(a[1], b[1]) - buffer) // cell), int((max(a[1], b[1]) + buffer) // cell) + 1):
                    grid.setdefault((cx, cy), []).append((a, b))

    def covered(pt):
        return any(_seg_dist(pt[0], pt[1], a, b) <= buffer for a, b in grid.get((int(pt[0] // cell), int(pt[1] // cell)), ()))
    pts = [prj(p) for p in coords]
    cum = [0.0]
    for a, b in zip(pts, pts[1:]):
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    total = cum[-1]
    if total <= 0:
        return []

    def at(d):
        for k in range(1, len(cum)):
            if d <= cum[k] or k == len(cum) - 1:
                t = (d - cum[k - 1]) / ((cum[k] - cum[k - 1]) or 1.0)
                t = max(0.0, min(1.0, t))
                return (coords[k - 1][0] + (coords[k][0] - coords[k - 1][0]) * t, coords[k - 1][1] + (coords[k][1] - coords[k - 1][1]) * t)
    ds = [i * step for i in range(int(total // step) + 1)] + ([total] if total % step else [])
    free = [not covered(prj(at(d))) for d in ds]
    runs, k = [], 0
    while k < len(ds):
        if free[k]:
            j = k
            while j + 1 < len(ds) and free[j + 1]:
                j += 1
            d0, d1 = ds[k], ds[j]
            if d1 - d0 >= min_run:
                runs.append([at(d0)] + [coords[v] for v in range(1, len(coords) - 1) if d0 < cum[v] < d1] + [at(d1)])
            k = j + 1
        else:
            k += 1
    return runs
