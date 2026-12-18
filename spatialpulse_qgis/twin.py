# -*- coding: utf-8 -*-
"""SpatialPulse v5.0 digital twin core (GPL-2.0). Pure standard library, no QGIS objects: unit-testable.

Pipeline: facade_view (front facade + camera heading) -> free street photo (KartaView / Mapillary token) ->
free VLM chain (local Ollama first for privacy, optional free cloud tiers) -> parse_vlm (stage 1: strict schema,
visible_facade, confidence) -> cross_check (stage 2: floors vs footprint area / real heights). Nothing is invented:
any failure leaves the building exactly as v4.3 delivered it.
"""
import base64
import hashlib
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import fetchers
except ImportError:  # tests import the module by file path
    import fetchers

FetchError = fetchers.FetchError
MAX_TWIN = 300           # detailed buildings per fetch (8 GB RAM guard, mirrored by the Blender add-on)
CONF_MIN = 0.70          # VLM confidence below this is rejected
PHOTO_TOL = 35.0         # +-deg between facade view heading and the photo compass
PHOTO_MAX_M = 45.0       # photo must be this close to the facade midpoint
FLOOR_H = 3.0
TIMEOUT = 40

FACADE_MATS = ("stucco", "brick", "stone", "glass", "concrete")
BALCONY = ("recessed", "protruding", "none")
WIN_STYLES = ("vertical", "horizontal", "shopfront_ground")
ROOFS = ("flat_terrace", "gabled", "hipped", "metal")
TWIN_SRC = ("STREET_VLM", "USER_VLM")
TWIN_FIELDS = ("facade_src", "facade_mat", "facade_hex", "balcony_type", "window_cols", "window_style", "roof_type",
               "floors_vlm")

PROMPT = (
    "You are an architectural surveyor. Look ONLY at the single building facade facing the camera in this street photo. "
    "Answer with ONE JSON object and nothing else, exactly these keys: "
    '{"visible_facade": bool, "confidence": float 0..1, "floors": int, "facade_mat": "stucco|brick|stone|glass|concrete", '
    '"facade_hex": "#RRGGBB", "balcony_type": "recessed|protruding|none", "window_cols": int, '
    '"window_style": "vertical|horizontal|shopfront_ground", "roof_type": "flat_terrace|gabled|hipped|metal"}. '
    "If a tree, vehicle, wall or anything else hides the facade, or you are unsure, set visible_facade=false and a low "
    "confidence. Never guess: count only what is visible. floors includes the ground floor; window_cols is the number "
    "of window columns on one floor of the visible facade.")

# free OpenAI-compatible tiers (no paid API anywhere); the user supplies a free key
CLOUD = {
    "openrouter": {"base": "https://openrouter.ai/api/v1", "models": ("qwen/qwen2.5-vl-72b-instruct:free",
                                                                       "meta-llama/llama-3.2-11b-vision-instruct:free"),
                   "keys_url": "https://openrouter.ai/keys"},
    "groq": {"base": "https://api.groq.com/openai/v1", "models": ("llama-3.2-11b-vision-preview",),
             "keys_url": "https://console.groq.com/keys"},
    "google": {"base": "https://generativelanguage.googleapis.com/v1beta/openai", "models": ("gemini-2.0-flash",),
               "keys_url": "https://aistudio.google.com/apikey"},
}
OLLAMA_BASE = "http://localhost:11434"
OLLAMA_PREFER = ("qwen2.5vl", "qwen2.5-vl", "minicpm-v", "llava", "llama3.2-vision", "vision")
KARTAVIEW_HOSTS = ("https://api.kartaview.org", "https://api.openstreetcam.org")
GOOGLE_BASE, GOOGLE_SRC = "https://maps.googleapis.com", "Google Street View"
GOOGLE_MIN_BYTES = 3000   # Street View "no imagery" placeholders are tiny grey frames


# ------------------------------------------------------------------ geometry (local metric tangent plane)
def _kxy(lat):
    return 111320.0 * math.cos(math.radians(lat)), 110574.0


def angle_diff(a, b):
    """Smallest absolute angle between two compass headings (deg)."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def ring_area_m2(ring):
    kx, ky = _kxy(sum(p[1] for p in ring) / len(ring))
    pts = [(p[0] * kx, p[1] * ky) for p in ring]
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, pts[1:] + pts[:1]))) / 2.0


def _seg_d(px, py, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (a[0] + t * dx), py - (a[1] + t * dy))


def outward_normal(pts, i):
    """Unit outward normal of edge i of a metric ring (any orientation)."""
    a, b = pts[i], pts[(i + 1) % len(pts)]
    L = math.hypot(b[0] - a[0], b[1] - a[1]) or 1.0
    nx, ny = (b[1] - a[1]) / L, -(b[0] - a[0]) / L  # outward for a CCW ring
    area2 = sum(p[0] * q[1] - q[0] * p[1] for p, q in zip(pts, pts[1:] + pts[:1]))
    return (nx, ny) if area2 > 0 else (-nx, -ny)


def facade_view(ring, road_lines, min_edge=1.9):
    """Front facade of a (lon, lat) ring = longest-enough edge closest to a road.
    -> {lat, lon, heading (camera looks at the facade, 0-360 deg from north), edge, dist_m, length} or None."""
    if not ring or len(ring) < 3 or not road_lines:
        return None
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx, ky = _kxy(lat0)
    pts = [(p[0] * kx, p[1] * ky) for p in ring]
    segs = [(a, b) for ln in road_lines for a, b in zip([(p[0] * kx, p[1] * ky) for p in ln][:-1],
                                                       [(p[0] * kx, p[1] * ky) for p in ln][1:])]
    if not segs:
        return None
    best = None
    for i in range(len(pts)):
        a, b = pts[i], pts[(i + 1) % len(pts)]
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L < min_edge:
            continue
        mx, my = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0
        d = min(_seg_d(mx, my, s0, s1) for s0, s1 in segs)
        if best is None or d < best[0] - 1e-6 or (abs(d - best[0]) <= 1e-6 and L > best[1]):
            best = (d, L, i, mx, my)
    if best is None:
        return None
    d, L, i, mx, my = best
    nx, ny = outward_normal(pts, i)
    heading = math.degrees(math.atan2(-nx, -ny)) % 360.0  # camera looks against the outward normal
    return {"lon": mx / kx, "lat": my / ky, "heading": heading, "edge": i, "dist_m": d, "length": L}


def bearing(lon0, lat0, lon1, lat1):
    """Compass bearing (deg from north, clockwise) from point 0 to point 1."""
    kx, ky = _kxy(lat0)
    return math.degrees(math.atan2((lon1 - lon0) * kx, (lat1 - lat0) * ky)) % 360.0


def fov_polygon(lon, lat, heading, fov=90.0, rng=45.0, steps=8):
    """Camera view cone as a (lon, lat) polygon: apex + arc of radius rng metres spanning fov deg around heading."""
    kx, ky = _kxy(lat)
    out = [(lon, lat)]
    for k in range(steps + 1):
        a = math.radians(heading - fov / 2.0 + fov * k / steps)
        out.append((lon + rng * math.sin(a) / kx, lat + rng * math.cos(a) / ky))
    return out


def edge_strip(a, b, outward, depth=1.2, inset=0.2):
    """Metric rectangle just outside edge a-b (balcony footprint test); outward = unit normal."""
    L = math.hypot(b[0] - a[0], b[1] - a[1]) or 1.0
    ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
    a2, b2 = (a[0] + ux * inset, a[1] + uy * inset), (b[0] - ux * inset, b[1] - uy * inset)
    return [a2, b2, (b2[0] + outward[0] * depth, b2[1] + outward[1] * depth),
            (a2[0] + outward[0] * depth, a2[1] + outward[1] * depth)]


# ------------------------------------------------------------------ http
def _http(url, data=None, headers=None, timeout=TIMEOUT, method=None):
    req = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    req.add_header("User-Agent", "SpatialPulse/5.0 (+https://github.com/)")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as exc:
        raise FetchError("HTTP %d %s" % (exc.code, url.split("?")[0])) from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchError("%s: %s" % (url.split("?")[0], exc)) from exc


def _http_json(url, payload=None, headers=None, timeout=TIMEOUT):
    h = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        h["Content-Type"] = "application/json"
    raw = _http(url, data, h, timeout)
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise FetchError("bad JSON from %s" % url.split("?")[0]) from exc


# ------------------------------------------------------------------ free street imagery
def kartaview_nearby(lat, lon, hosts=KARTAVIEW_HOSTS):
    """KartaView 2.0 photo list near a point (no radius/heading query exists: filtered client side). Tries both hosts."""
    last = None
    for host in hosts:
        try:
            q = urllib.parse.urlencode({"lat": "%.6f" % lat, "lng": "%.6f" % lon, "zoomLevel": 18,
                                        "join": "sequence", "orderBy": "id", "orderDirection": "desc"})
            js = _http_json("%s/2.0/photo/?%s" % (host, q))
            rows = js.get("result", {}).get("data", []) if isinstance(js, dict) else []
            out = []
            for r in rows:
                try:
                    url = r.get("fileurlProc") or r.get("fileurlLTh") or r.get("fileurl") or r.get("fileurlTh")
                    out.append({"id": "kv%s" % r["id"], "lat": float(r["lat"]), "lon": float(r["lng"]),
                                "heading": float(r["heading"]), "url": url, "src": "KartaView"})
                except (KeyError, TypeError, ValueError):
                    continue
            if out:
                return out
        except FetchError as exc:
            last = exc
    if last:
        raise last
    return []


def mapillary_nearby(lat, lon, token, radius=45.0):
    """Mapillary Graph API images in a small bbox (free token, user supplied)."""
    if not token:
        return []
    kx, ky = _kxy(lat)
    d_lon, d_lat = radius / kx, radius / ky
    q = urllib.parse.urlencode({"access_token": token, "limit": 40, "fields": "id,computed_compass_angle,thumb_1024_url,"
                                "computed_geometry", "bbox": "%.6f,%.6f,%.6f,%.6f" % (lon - d_lon, lat - d_lat, lon + d_lon, lat + d_lat)})
    js = _http_json("https://graph.mapillary.com/images?" + q)
    out = []
    for r in (js.get("data") or []) if isinstance(js, dict) else []:
        try:
            lo, la = r["computed_geometry"]["coordinates"]
            out.append({"id": "mp%s" % r["id"], "lat": float(la), "lon": float(lo),
                        "heading": float(r["computed_compass_angle"]), "url": r["thumb_1024_url"], "src": "Mapillary"})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def streetview_metadata(lat, lon, key, base=GOOGLE_BASE, radius=40):
    """Google Street View metadata (free, not billed): nearest outdoor panorama -> {pano_id, lat, lon} | None."""
    q = urllib.parse.urlencode({"location": "%.6f,%.6f" % (lat, lon), "radius": radius, "source": "outdoor", "key": key})
    js = _http_json(base + "/maps/api/streetview/metadata?" + q)
    if not isinstance(js, dict) or js.get("status") != "OK" or not js.get("pano_id"):
        return None
    loc = js.get("location") or {}
    try:
        return {"pano_id": js["pano_id"], "lat": float(loc.get("lat", lat)), "lon": float(loc.get("lng", lon))}
    except (TypeError, ValueError):
        return None


def streetview_photo(view, key, base=GOOGLE_BASE):
    """Static Street View frame aimed from the nearest panorama at the facade midpoint. The billed Static request is built
    only after the free metadata call says imagery exists. -> [photo] | []."""
    m = streetview_metadata(view["lat"], view["lon"], key, base)
    if not m:
        return []
    heading = bearing(m["lon"], m["lat"], view["lon"], view["lat"])
    q = urllib.parse.urlencode({"size": "640x640", "pano": m["pano_id"], "heading": "%.1f" % heading, "pitch": 10, "fov": 80,
                                "source": "outdoor", "key": key})
    return [{"src": GOOGLE_SRC, "id": "%s@%d" % (m["pano_id"], round(heading)), "lat": m["lat"], "lon": m["lon"],
             "heading": heading, "url": base + "/maps/api/streetview?" + q, "aimed": True}]


def nearby_source(fn):
    """Adapt a (lat, lon) -> photo-list function (KartaView / Mapillary) to a source(view) with a ~50 m cell cache."""
    cache = {}

    def src(view):
        k = (round(view["lat"] * 2000), round(view["lon"] * 2000))
        if k not in cache:
            try:
                cache[k] = fn(view["lat"], view["lon"])
            except FetchError:
                cache[k] = []
        return cache[k]
    return src


def build_sources(google_key="", mapillary_token=""):
    """source(view) -> [photo] in priority order: Google Street View (own key) -> KartaView -> Mapillary (own token)."""
    out = []
    if google_key:
        out.append(lambda view, k=google_key: streetview_photo(view, k))
    out.append(nearby_source(kartaview_nearby))
    if mapillary_token:
        out.append(nearby_source(lambda la, lo, t=mapillary_token: mapillary_nearby(la, lo, t)))
    return out


def pick_photo(photos, view, max_m=PHOTO_MAX_M, tol=PHOTO_TOL):
    """Nearest photo within max_m of the facade whose camera compass is within +-tol of the facade view heading."""
    kx, ky = _kxy(view["lat"])
    best = None
    for p in photos or []:
        if not p.get("url"):
            continue
        d = math.hypot((p["lon"] - view["lon"]) * kx, (p["lat"] - view["lat"]) * ky)
        if d > max_m or (not p.get("aimed") and angle_diff(p["heading"], view["heading"]) > tol):
            continue  # "aimed" photos (Street View) are rendered looking AT the facade: no compass tolerance applies
        if best is None or d < best[0]:
            best = (d, p)
    return best[1] if best else None


def fetch_photo(photo, cache_dir):
    """Download (or reuse the cached) JPEG bytes -> cache/facades/<hash>.jpg."""
    google = photo["src"] == GOOGLE_SRC  # Google imagery is never written to disk (Maps Platform terms): memory only
    name = hashlib.sha1(("%s|%s" % (photo["src"], photo["id"])).encode()).hexdigest()[:20] + ".jpg"
    path = os.path.join(cache_dir, name) if (cache_dir and not google) else None
    if path and os.path.isfile(path):
        with open(path, "rb") as fh:
            return fh.read()
    data = _http(photo["url"])
    if len(data) < (GOOGLE_MIN_BYTES if google else 500):
        raise FetchError("photo too small")
    if path:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(data)
        except OSError:
            pass
    return data


# ------------------------------------------------------------------ VLM (free providers only)
def pick_ollama_model(names):
    low = [(n, n.lower()) for n in names]
    for key in OLLAMA_PREFER:
        for n, l in low:
            if key in l:
                return n
    return None


def ollama_model(base=OLLAMA_BASE):
    js = _http_json(base.rstrip("/") + "/api/tags", timeout=5)
    m = pick_ollama_model([x.get("name", "") for x in js.get("models", [])]) if isinstance(js, dict) else None
    if not m:
        raise FetchError("no vision model in Ollama (ollama pull qwen2.5vl)")
    return m


CLOUD_ORDER = ("google", "openrouter", "groq")  # default priority: accuracy first, zero local RAM/VRAM


def build_chain(primary="google", keys=None, ollama_base=OLLAMA_BASE):
    """Provider order: Google AI Studio (Gemini Flash) -> OpenRouter 72B :free -> Groq Vision -> local Ollama (optional /
    offline fallback). Only providers with a key are used; a chosen cloud primary goes first. primary="ollama" = local only
    (privacy mode). Ollama is always the last entry otherwise."""
    keys = keys or {}
    chain = []
    if primary != "ollama":
        order = ([primary] if primary in CLOUD else []) + [k for k in CLOUD_ORDER if k != primary]
        for name in order:
            if keys.get(name):
                for model in CLOUD[name]["models"]:
                    chain.append({"kind": "openai", "name": name, "base": CLOUD[name]["base"], "model": model,
                                  "key": keys[name]})
    chain.append({"kind": "ollama", "name": "ollama", "base": ollama_base, "model": None, "key": None})
    return chain


def _extract_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    i, j = text.find("{"), text.rfind("}")
    if 0 <= i < j:
        try:
            return json.loads(text[i:j + 1])
        except ValueError:
            return None
    return None


def parse_vlm(text):
    """Stage 1: strict schema. -> (dict, None) or (None, reason). A hidden facade / confidence < 0.70 / any missing or
    invalid field rejects the WHOLE answer (no partial acceptance, nothing is guessed)."""
    js = _extract_json(text) if not isinstance(text, dict) else text
    if not isinstance(js, dict):
        return None, "not json"
    vis, conf = js.get("visible_facade"), js.get("confidence")
    if not isinstance(vis, bool):
        return None, "visible_facade missing"
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0.0 <= conf <= 1.0:
        return None, "confidence invalid"
    if not vis:
        return None, "facade not visible (occluded)"
    if conf < CONF_MIN:
        return None, "confidence %.2f < %.2f" % (conf, CONF_MIN)

    def isint(v, lo, hi):
        return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi
    out = {"visible_facade": True, "confidence": float(conf)}
    if not isint(js.get("floors"), 1, 40):
        return None, "floors invalid"
    if not isint(js.get("window_cols"), 1, 12):
        return None, "window_cols invalid"
    for key, allowed in (("facade_mat", FACADE_MATS), ("balcony_type", BALCONY), ("window_style", WIN_STYLES),
                         ("roof_type", ROOFS)):
        v = str(js.get(key, "")).strip().lower()
        if v not in allowed:
            return None, "%s invalid" % key
        out[key] = v
    hx = str(js.get("facade_hex", "")).strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", hx):
        return None, "facade_hex invalid"
    out.update({"floors": js["floors"], "window_cols": js["window_cols"], "facade_hex": hx.upper()})
    return out, None


def cross_check(vlm, area_m2, known_height=None, known_levels=None, slope_m=0.0):
    """Stage 2: reject floors that contradict the footprint / real data. -> (ok, reason, vlm_fixed)."""
    fl = vlm["floors"]
    if area_m2 < 15.0 and fl > 2:
        return False, "floors %d on a %.0f m2 footprint" % (fl, area_m2), None
    if fl > max(2, int(math.ceil(area_m2 / 18.0))):
        return False, "floors %d implausible for %.0f m2" % (fl, area_m2), None
    ref = None
    if known_height:
        ref = known_height / FLOOR_H
    elif known_levels:
        ref = float(known_levels)
    if ref is not None and abs(fl - ref) > max(1.0, 0.25 * ref):
        return False, "floors %d vs real data %.1f" % (fl, ref), None
    fixed = dict(vlm)
    if fixed["window_style"] == "shopfront_ground" and slope_m >= 1.5:  # steep plot: no flush shopfront
        fixed["window_style"] = "vertical"
    return True, None, fixed


def _chat_openai(p, jpeg):
    body = {"model": p["model"], "temperature": 0.0, "max_tokens": 400,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}}]}]}
    js = _http_json(p["base"].rstrip("/") + "/chat/completions", body, {"Authorization": "Bearer " + p["key"]})
    try:
        return js["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise FetchError("%s: unexpected reply" % p["name"]) from exc


def _chat_ollama(p, jpeg):
    model = p.get("model") or ollama_model(p["base"])
    body = {"model": model, "stream": False, "format": "json", "options": {"temperature": 0},
            "messages": [{"role": "user", "content": PROMPT, "images": [base64.b64encode(jpeg).decode()]}]}
    js = _http_json(p["base"].rstrip("/") + "/api/chat", body, timeout=180)
    try:
        return js["message"]["content"]
    except (KeyError, TypeError) as exc:
        raise FetchError("ollama: unexpected reply") from exc


def vlm_read(jpeg, chain, log=None):
    """Try providers in order; a transport error / 429 / unparsable or rejected answer moves to the next provider.
    -> (parsed, provider_name). Raises FetchError when every provider failed or the facade is not readable."""
    reasons = []
    for p in chain:
        try:
            text = _chat_ollama(p, jpeg) if p["kind"] == "ollama" else _chat_openai(p, jpeg)
        except FetchError as exc:
            reasons.append("%s: %s" % (p["name"], exc))
            continue
        parsed, why = parse_vlm(text)
        if parsed:
            return parsed, p["name"]
        reasons.append("%s: %s" % (p["name"], why))
        if why and ("occluded" in why or "confidence" in why):  # a real answer: another model won't see more
            break
    if log:
        log("; ".join(reasons))
    raise FetchError("VLM: " + "; ".join(reasons))


# ------------------------------------------------------------------ results
def twin_props(vlm, src, height_src, height):
    """Building props written for a verified read (src STREET_VLM | USER_VLM)."""
    return {"height": height, "height_src": height_src, "facade_src": src, "facade_mat": vlm["facade_mat"],
            "facade_hex": vlm["facade_hex"], "balcony_type": vlm["balcony_type"], "window_cols": vlm["window_cols"],
            "window_style": vlm["window_style"], "roof_type": vlm["roof_type"], "floors_vlm": vlm["floors"]}


def apply_user_vlm(vlm, area_m2, known_height=None):
    """One-click PiP flow after [Onayla]: stage-2 check (no real data forced) -> USER_VERIFIED / USER_VLM props.
    -> (props, None) or (None, reason)."""
    ok, why, fixed = cross_check(vlm, area_m2, known_height=None)
    if not ok:
        return None, why
    return twin_props(fixed, "USER_VLM", "USER_VERIFIED", fixed["floors"] * FLOOR_H), None


def read_frame(jpeg, chain, area_m2, log=None):
    """PiP 'AI ile Kareyi Oku': grabbed frame -> VLM chain -> stage 1 + 2. -> (vlm, provider)."""
    vlm, name = vlm_read(jpeg, chain, log)
    ok, why, fixed = cross_check(vlm, area_m2)
    if not ok:
        raise FetchError(why)
    return fixed, name


def enrich_buildings(items, roads, sources, chain, cache_dir=None, cancel=None, log=None, max_n=MAX_TWIN, slope_fn=None, max_photos=None):
    """OSM building items (parse_overpass shape) -> twin props for buildings whose street photo + VLM pass both stages.
    sources: callables source(view) -> photo list (build_sources / nearby_source). Returns {verified, tried, skipped}. Order: biggest footprints first."""
    road_lines = [it["coords"] for it in roads if it["gtype"] == "LineString"]
    cand = [(ring_area_m2(it["coords"][0]), it) for it in items if it["gtype"] == "Polygon"]
    cand.sort(key=lambda t: -t[0])
    stats = {"verified": 0, "tried": 0, "skipped": 0, "photos": 0}
    fails = [0] * len(sources)  # a source that errors 3 times in a row (bad key, quota) is switched off for this run
    for area, it in cand[:max_n]:
        if cancel and cancel():
            break
        if max_photos is not None and stats["photos"] >= max_photos:  # quota brake: no further photo downloads
            break
        view = facade_view(it["coords"][0], road_lines)
        if view is None:
            stats["skipped"] += 1
            continue
        stats["tried"] += 1
        try:
            photo = None
            for si, fn in enumerate(sources):
                if fails[si] >= 3:
                    continue
                try:
                    cands = fn(view)
                    fails[si] = 0
                except FetchError as exc:
                    fails[si] += 1
                    if log:
                        log("photo source %d: %s" % (si, exc))
                    continue
                photo = pick_photo(cands, view)
                if photo:
                    break
            if not photo:
                stats["skipped"] += 1
                continue
            img = fetch_photo(photo, cache_dir)
            stats["photos"] += 1
            vlm, _ = vlm_read(img, chain, log)
            p = it["props"]
            kh = p.get("height")
            kl = p.get("building_levels")
            ok, why, fixed = cross_check(vlm, area, kh, kl, slope_fn(it) if slope_fn else 0.0)
            if not ok:
                if log:
                    log("rejected: " + why)
                stats["skipped"] += 1
                continue
            if kh:
                hs, h = "OSM_REAL", kh
            elif kl:
                hs, h = "OSM_REAL", float(kl) * FLOOR_H
            else:
                hs, h = "VLM_VERIFIED", fixed["floors"] * FLOOR_H
            p.update(twin_props(fixed, "STREET_VLM", hs, h))
            stats["verified"] += 1
        except FetchError as exc:
            stats["skipped"] += 1
            if log:
                log(str(exc))
    return stats
