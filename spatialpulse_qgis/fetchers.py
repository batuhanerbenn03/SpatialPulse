# -*- coding: utf-8 -*-
"""SpatialPulse network + raster helpers (GPL-2.0). Standard library only, NO qgis imports (unit-testable)."""
import array
import concurrent.futures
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


def _http_fetch(url, data=None, timeout=OVERPASS_TIMEOUT, mirrors=None, log=None, validate=None, progress=None):
    """The single entry point for every cloud call. Tries `mirrors` (or [url]) in order and returns the body bytes.
    Generic User-Agent only. Verified TLS first; ONLY after an ssl.SSLCertVerificationError one retry with an
    unverified context (read-only public data, never credentials) plus a visible warning. HTTP 429/502/503/504 and
    every other network error -> next mirror at once. Raises FetchError only (never a raw network exception)."""
    errs = []
    for u in (list(mirrors) if mirrors else [url]):
        if progress:
            progress()
        try:
            req = urllib.request.Request(u, data=data, headers={"User-Agent": UA, "Accept": "*/*"})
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
HEIGHT_SRC = ("USER_VERIFIED", "OSM_REAL", "SAT_GHSL_DSM", "SAT_DETECTED", "URBAN_EST", "DEFAULT_6M", "MANUAL")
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


# ------------------------------------------------------------- v4.2 metric UTM / satellite completion (pure, tested)
MIN_ROAD_WIDTH = 2.5  # carriageways are never narrower than this (walkway classes keep their own 2.0 m)
SAT_MAX_BUILDINGS, SAT_MAX_TRACKS = 150, 40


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


def sat_pixel_class(r, g, b):
    """'roof' (terracotta / bright concrete), 'soil' (tan earth track) or None (vegetation, shadow, asphalt, water)."""
    mx, mn = max(r, g, b), min(r, g, b)
    if mx < 70:
        return None
    sat = (mx - mn) / mx
    if g >= r and g >= b and g - mn > 12:
        return None
    if r >= g >= b and r - b >= 38 and r >= 110 and sat >= 0.25:
        return "roof"
    if mx >= 175 and sat <= 0.18:
        return "roof"
    if r >= g >= b and 18 <= r - b < 38 and 130 <= mx <= 215 and 0.12 <= sat <= 0.30:
        return "soil"
    return None


def rasterize_mask(w, h, polys=(), lines=(), grow=0):
    """bytearray w*h: 1 inside pixel polygons (even-odd, holes allowed) or within half-width of pixel polylines.
    polys: [[ring, ring..]] with rings of (x, y) pixels; lines: [(pts, half_width_px)]; grow: dilation in pixels."""
    m = bytearray(w * h)
    for rings in polys:
        edges = [(ring[i], ring[(i + 1) % len(ring)]) for ring in rings for i in range(len(ring))]
        ys = [p[1] for ring in rings for p in ring]
        for y in range(max(0, int(min(ys))), min(h, int(max(ys)) + 1)):
            yc, xs = y + 0.5, []
            for (x0, y0), (x1, y1) in edges:
                if (y0 > yc) != (y1 > yc):
                    xs.append(x0 + (yc - y0) * (x1 - x0) / (y1 - y0))
            xs.sort()
            for a, b in zip(xs[0::2], xs[1::2]):
                for x in range(max(0, int(math.ceil(a - 0.5))), min(w, int(math.floor(b - 0.5)) + 1)):
                    m[y * w + x] = 1
    for pts, hw in lines:
        rr = max(1, int(math.ceil(hw)))
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            n = max(1, int(math.hypot(x1 - x0, y1 - y0) / 0.5))
            for k in range(n + 1):
                cx, cy = x0 + (x1 - x0) * k / n, y0 + (y1 - y0) * k / n
                for dy in range(-rr, rr + 1):
                    for dx in range(-rr, rr + 1):
                        x, y = int(cx) + dx, int(cy) + dy
                        if 0 <= x < w and 0 <= y < h and dx * dx + dy * dy <= hw * hw + 1:
                            m[y * w + x] = 1
    if grow > 0:  # separable dilation: rows, then columns
        t = bytearray(w * h)
        for y in range(h):
            for x in range(w):
                if m[y * w + x]:
                    for xx in range(max(0, x - grow), min(w, x + grow + 1)):
                        t[y * w + xx] = 1
        m = bytearray(w * h)
        for x in range(w):
            for y in range(h):
                if t[y * w + x]:
                    for yy in range(max(0, y - grow), min(h, y + grow + 1)):
                        m[yy * w + x] = 1
    return m


def _components(cls, w, h, wanted):
    seen, out = bytearray(w * h), []
    for s in range(w * h):
        if seen[s] or cls[s] != wanted:
            continue
        stack, pts = [s], []
        seen[s] = 1
        while stack:
            p = stack.pop()
            pts.append((p % w, p // w))
            x, y = p % w, p // w
            for q in ((p - 1) if x > 0 else -1, (p + 1) if x < w - 1 else -1, p - w if y > 0 else -1, p + w if y < h - 1 else -1):
                if q >= 0 and not seen[q] and cls[q] == wanted:
                    seen[q] = 1
                    stack.append(q)
        out.append(pts)
    return out


def _min_rect(pts):
    """Minimum-area rotated rectangle by angle scan -> (corners[(x,y)x4], long, short, centre, long-axis unit vector)."""
    best = None
    for deg in range(0, 90, 3):
        a = math.radians(deg)
        ca, sa = math.cos(a), math.sin(a)
        us = [x * ca + y * sa for x, y in pts]
        vs = [-x * sa + y * ca for x, y in pts]
        u0, u1, v0, v1 = min(us), max(us) + 1, min(vs), max(vs) + 1
        area = (u1 - u0) * (v1 - v0)
        if best is None or area < best[0]:
            best = (area, ca, sa, u0, u1, v0, v1)
    _, ca, sa, u0, u1, v0, v1 = best
    corners = [(u * ca - v * sa, u * sa + v * ca) for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1))]
    lu, lv = u1 - u0, v1 - v0
    cu, cv = (u0 + u1) / 2, (v0 + v1) / 2
    centre = (cu * ca - cv * sa, cu * sa + cv * ca)
    axis = (ca, sa) if lu >= lv else (-sa, ca)
    return corners, max(lu, lv), min(lu, lv), centre, axis


def detect_satellite(rgb, w, h, stride, mask, m_per_px):
    """Pixel analysis of an RGB image (bytes, `stride` bytes per row) outside `mask` (known OSM features).
    -> {"buildings": [{"corners": [(x,y)x4], "area_m2", "height"}], "tracks": [{"pts": [(x,y),(x,y)], "length_m"}]}
    Conservative: only compact roof rectangles (25-600 m2, >= 3 m sides, fill >= 0.72) and long thin earth strips."""
    cls = bytearray(w * h)
    codes = {"roof": 1, "soil": 2}
    for y in range(h):
        base = y * stride
        for x in range(w):
            if mask[y * w + x]:
                continue
            c = sat_pixel_class(rgb[base + 3 * x], rgb[base + 3 * x + 1], rgb[base + 3 * x + 2])
            if c:
                cls[y * w + x] = codes[c]
    px_m2 = m_per_px * m_per_px
    out = {"buildings": [], "tracks": []}
    for pts in _components(cls, w, h, 1):
        area = len(pts) * px_m2
        if not 25.0 <= area <= 600.0 or len(out["buildings"]) >= SAT_MAX_BUILDINGS:
            continue
        corners, lg, sh, _c, _a = _min_rect(pts)
        lg, sh = lg * m_per_px, sh * m_per_px
        if sh >= 3.0 and lg / sh <= 4.5 and len(pts) * px_m2 / (lg * sh) >= 0.72:
            out["buildings"].append({"corners": corners, "area_m2": round(area, 1),
                                     "height": round(4.0 + 2.0 * min(1.0, area / 200.0), 1)})  # low estimate 4..6 m
    for pts in _components(cls, w, h, 2):
        if len(pts) * px_m2 < 15.0 or len(out["tracks"]) >= SAT_MAX_TRACKS:
            continue
        _k, lg, sh, c, ax = _min_rect(pts)
        lg, sh = lg * m_per_px, sh * m_per_px
        if lg >= 12.0 and sh <= 6.0 and lg / max(sh, 0.5) >= 4.0:
            half = lg / m_per_px / 2.0
            out["tracks"].append({"pts": [(c[0] - ax[0] * half, c[1] - ax[1] * half), (c[0] + ax[0] * half, c[1] + ax[1] * half)],
                                  "length_m": round(lg, 1)})
    return out


def lonlat_to_merc(lon, lat):
    r = 6378137.0
    return r * math.radians(lon), r * math.log(math.tan(math.pi / 4.0 + math.radians(lat) / 2.0))
