"""v5.0 digital twin: twin.py + street_pip.py core. Real sockets (http.server) for the VLM / photo clients, no QGIS needed."""
import importlib.util
import json
import pathlib
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "spatialpulse_qgis"
sys.path.insert(0, str(PKG))
import fetchers  # noqa: E402
import twin  # noqa: E402

GOOD = {"visible_facade": True, "confidence": 0.9, "floors": 4, "facade_mat": "stucco", "facade_hex": "#e8d9b8",
        "balcony_type": "protruding", "window_cols": 4, "window_style": "shopfront_ground", "roof_type": "flat_terrace"}
JPEG = b"\xff\xd8" + b"x" * 800


def square(lon, lat, d=0.0001):  # ~8 x 11 m
    return [(lon, lat), (lon + d, lat), (lon + d, lat + d), (lon, lat + d)]


class _H(BaseHTTPRequestHandler):
    log = []
    behaviour = {}

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        _H.log.append(("GET", self.path))
        if self.path.startswith("/api/tags"):
            return self._send(200, {"models": [{"name": "nomic-embed"}, {"name": "qwen2.5vl:7b"}]})
        if self.path.startswith("/img.jpg"):
            return self._send(200, JPEG, "image/jpeg")
        if self.path.startswith("/maps/api/streetview/metadata"):
            if "key=BAD" in self.path:
                return self._send(403, {"error": "denied"})
            if "key=NONE" in self.path:
                return self._send(200, {"status": "ZERO_RESULTS"})
            return self._send(200, {"status": "OK", "pano_id": "PANO1", "location": {"lat": 38.42972, "lng": 27.1300}})
        if self.path.startswith("/maps/api/streetview"):
            return self._send(200, JPEG * 6 if "pano=PANO1" in self.path else b"gray", "image/jpeg")
        if self.path.startswith("/2.0/photo/"):
            return self._send(200, {"result": {"data": [{"id": 7, "lat": "38.4300", "lng": "27.1300", "heading": "10",
                                                         "fileurlProc": "http://127.0.0.1:%d/img.jpg" % self.server.server_port}]}})
        self._send(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        _H.log.append(("POST", self.path, self.headers.get("Authorization"), body))
        b = _H.behaviour.get(self.server.server_port, {})
        if b.get("code", 200) != 200:
            return self._send(b["code"], {"error": "limit"})
        reply = b.get("reply", GOOD)
        if self.path.startswith("/api/chat"):
            return self._send(200, {"message": {"content": json.dumps(reply)}})
        if self.path.endswith("/chat/completions"):
            return self._send(200, {"choices": [{"message": {"content": "```json\n%s\n```" % json.dumps(reply)}}]})
        self._send(404, {})


def serve():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class GeometryTests(unittest.TestCase):
    def test_facade_heading(self):
        ring = square(27.13, 38.43)
        south = twin.facade_view(ring, [[(27.1295, 38.4295), (27.1306, 38.4295)]])
        self.assertAlmostEqual(south["heading"], 0.0, places=0)           # road south: camera looks north
        east = twin.facade_view(ring, [[(27.1306, 38.4295), (27.1306, 38.4306)]])
        self.assertAlmostEqual(east["heading"], 270.0, places=0)          # road east: camera looks west
        self.assertIsNone(twin.facade_view(ring, []))
        cw = twin.facade_view(ring[::-1], [[(27.1295, 38.4295), (27.1306, 38.4295)]])
        self.assertAlmostEqual(cw["heading"], 0.0, places=0)              # orientation independent

    def test_angle_pick_fov(self):
        self.assertAlmostEqual(twin.angle_diff(350, 10), 20)
        v = {"lat": 38.43, "lon": 27.13, "heading": 0.0}
        near = {"id": "a", "lat": 38.4299, "lon": 27.13, "heading": 20.0, "url": "u", "src": "x"}
        wrong = {"id": "b", "lat": 38.4299, "lon": 27.13, "heading": 90.0, "url": "u", "src": "x"}
        far = {"id": "c", "lat": 38.44, "lon": 27.13, "heading": 0.0, "url": "u", "src": "x"}
        self.assertIs(twin.pick_photo([wrong, far, near], v), near)
        self.assertIsNone(twin.pick_photo([wrong, far], v))
        poly = twin.fov_polygon(27.13, 38.43, 0.0, 90, 45, 8)
        self.assertEqual(len(poly), 10)
        self.assertEqual(poly[0], (27.13, 38.43))
        self.assertGreater(poly[5][1], 38.43)                              # centre ray points north
        self.assertAlmostEqual(poly[5][0], 27.13, places=6)

    def test_edge_strip_outward(self):
        pts = [(0, 0), (12, 0), (12, 10), (0, 10)]
        n = twin.outward_normal(pts, 0)
        self.assertAlmostEqual(n[1], -1.0)
        st = twin.edge_strip(pts[0], pts[1], n)
        self.assertTrue(all(q[1] <= 0 for q in st))
        self.assertAlmostEqual(twin.outward_normal(pts[::-1], 2)[1], -1.0)


class ParseTests(unittest.TestCase):
    def test_accepts_and_rejects(self):
        ok, why = twin.parse_vlm("blah ```json\n%s\n``` bye" % json.dumps(GOOD))
        self.assertIsNone(why)
        self.assertEqual(ok["facade_hex"], "#E8D9B8")
        for bad, frag in ((dict(GOOD, visible_facade=False), "occluded"), (dict(GOOD, confidence=0.69), "confidence"),
                          (dict(GOOD, confidence=1.5), "invalid"), (dict(GOOD, floors=99), "floors"),
                          (dict(GOOD, facade_mat="wood"), "facade_mat"), (dict(GOOD, facade_hex="red"), "hex"),
                          (dict(GOOD, window_cols=0), "window_cols"), ({k: v for k, v in GOOD.items() if k != "visible_facade"}, "visible"),
                          (dict(GOOD, floors="4"), "floors"), ("not json at all", "json")):
            res, why = twin.parse_vlm(bad if isinstance(bad, str) else json.dumps(bad))
            self.assertIsNone(res)
            self.assertIn(frag, why)

    def test_cross_check(self):
        v, _ = twin.parse_vlm(json.dumps(GOOD))
        self.assertTrue(twin.cross_check(v, 120.0)[0])
        self.assertFalse(twin.cross_check(v, 30.0)[0])                      # 4 floors on 30 m2
        self.assertFalse(twin.cross_check(dict(v, floors=3), 10.0)[0])
        self.assertFalse(twin.cross_check(v, 200.0, known_height=30.0)[0])  # real data says 10 floors
        self.assertTrue(twin.cross_check(v, 200.0, known_height=15.0)[0])   # 5 floors vs 4: within +-1
        ok, _, fx = twin.cross_check(v, 200.0, slope_m=2.0)
        self.assertEqual(fx["window_style"], "vertical")                    # no flush shopfront on a steep plot

    def test_chain_order(self):
        c = twin.build_chain("ollama", {"groq": "k"})
        self.assertEqual([p["name"] for p in c], ["ollama"])                # explicit local choice stays local
        keys = {"groq": "g", "openrouter": "o", "google": "x"}
        names = lambda ch: [p["name"] for p in ch]
        self.assertEqual(names(twin.build_chain("google", keys)),           # locked default: Google -> OpenRouter -> Groq -> Ollama
                         ["google", "openrouter", "openrouter", "groq", "ollama"])
        self.assertEqual(twin.build_chain("google", keys)[0]["model"], "gemini-2.0-flash")
        self.assertEqual(twin.build_chain("openrouter", keys)[0]["model"], "qwen/qwen2.5-vl-72b-instruct:free")
        self.assertEqual(names(twin.build_chain("groq", keys))[0], "groq")  # chosen cloud primary goes first
        self.assertEqual(names(twin.build_chain("google", {"openrouter": "o"})), ["openrouter", "openrouter", "ollama"])
        self.assertEqual(names(twin.build_chain("google", {})), ["ollama"])  # no key at all -> offline fallback
        self.assertEqual(twin.build_chain()[-1]["name"], "ollama")
        self.assertEqual(twin.pick_ollama_model(["a", "LLaVA:13b", "qwen2.5vl:7b"]), "qwen2.5vl:7b")


class NetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ok, cls.limited = serve(), serve()
        _H.behaviour = {cls.limited.server_port: {"code": 429}}

    def setUp(self):
        _H.log.clear()
        _H.behaviour = {self.limited.server_port: {"code": 429}}

    def chain(self):
        return [{"kind": "openai", "name": "openrouter", "base": "http://127.0.0.1:%d/v1" % self.limited.server_port,
                 "model": "m:free", "key": "KEY"},
                {"kind": "ollama", "name": "ollama", "base": "http://127.0.0.1:%d" % self.ok.server_port, "model": None, "key": None}]

    def test_429_falls_back_to_ollama(self):
        vlm, name = twin.vlm_read(JPEG, self.chain())
        self.assertEqual(name, "ollama")
        self.assertEqual(vlm["floors"], 4)
        posts = [e for e in _H.log if e[0] == "POST"]
        self.assertEqual(posts[0][2], "Bearer KEY")                         # cloud tried first with the user's key
        chat = [e for e in posts if e[1] == "/api/chat"][0][3]
        self.assertEqual(chat["model"], "qwen2.5vl:7b")                     # auto-detected local vision model
        self.assertTrue(chat["messages"][0]["images"])

    def test_cloud_ok_and_all_fail(self):
        _H.behaviour[self.limited.server_port] = {"code": 200}
        self.assertEqual(twin.vlm_read(JPEG, self.chain())[1], "openrouter")
        _H.behaviour = {self.limited.server_port: {"code": 429}, self.ok.server_port: {"code": 500}}
        with self.assertRaises(twin.FetchError):
            twin.vlm_read(JPEG, self.chain())
        _H.behaviour = {self.limited.server_port: {"code": 200, "reply": dict(GOOD, visible_facade=False)}}
        with self.assertRaises(twin.FetchError):                            # occluded: nothing guessed
            twin.vlm_read(JPEG, self.chain())

    def test_kartaview_second_host_and_cache(self):
        hosts = ("http://127.0.0.1:1", "http://127.0.0.1:%d" % self.ok.server_port)  # first host dead
        ph = twin.kartaview_nearby(38.43, 27.13, hosts)
        self.assertEqual((ph[0]["id"], ph[0]["heading"]), ("kv7", 10.0))
        import tempfile
        d = tempfile.mkdtemp()
        self.assertEqual(twin.fetch_photo(ph[0], d), JPEG)
        n = len([e for e in _H.log if e[1].startswith("/img.jpg")])
        self.assertEqual(twin.fetch_photo(ph[0], d), JPEG)                  # cache/facades hit: no second download
        self.assertEqual(len([e for e in _H.log if e[1].startswith("/img.jpg")]), n)

    def test_mapillary_parse(self):
        js = {"data": [{"id": "9", "computed_compass_angle": 181.0, "thumb_1024_url": "http://x/t.jpg",
                        "computed_geometry": {"coordinates": [27.13, 38.43]}}, {"id": "bad"}]}
        with mock.patch.object(twin, "_http_json", return_value=js) as m:
            out = twin.mapillary_nearby(38.43, 27.13, "TOK")
        self.assertIn("access_token=TOK", m.call_args[0][0])
        self.assertEqual([p["id"] for p in out], ["mp9"])
        self.assertEqual(twin.mapillary_nearby(38.43, 27.13, ""), [])

    def test_streetview_metadata_then_static(self):
        base = "http://127.0.0.1:%d" % self.ok.server_port
        view = {"lat": 38.43, "lon": 27.13005, "heading": 0.0}
        ph = twin.streetview_photo(view, "KEY", base)
        self.assertEqual(len(ph), 1)
        self.assertTrue(ph[0]["aimed"] and ph[0]["src"] == twin.GOOGLE_SRC)
        self.assertAlmostEqual(ph[0]["heading"], twin.bearing(27.1300, 38.42972, 27.13005, 38.43), places=3)  # pano -> facade
        self.assertIn("pano=PANO1", ph[0]["url"])
        self.assertIn("fov=80", ph[0]["url"])
        self.assertIn("pitch=10", ph[0]["url"])
        paths = [e[1] for e in _H.log if e[0] == "GET"]
        self.assertTrue(paths[0].startswith("/maps/api/streetview/metadata"))   # free metadata first
        self.assertFalse(any(p.startswith("/maps/api/streetview?") for p in paths))  # static (billed) not requested yet
        self.assertEqual(twin.streetview_photo(view, "NONE", base), [])         # ZERO_RESULTS: no static download at all
        self.assertFalse(any(e[1].startswith("/maps/api/streetview?") for e in _H.log if e[0] == "GET"))
        with self.assertRaises(twin.FetchError) as cm:
            twin.streetview_photo(view, "BAD", base)
        self.assertNotIn("BAD", str(cm.exception))                               # the key never leaks into an error
        import tempfile, os
        d = tempfile.mkdtemp()
        self.assertEqual(len(twin.fetch_photo(ph[0], d)), len(JPEG * 6))
        self.assertEqual(os.listdir(d), [])                                     # Google imagery is never written to disk
        with self.assertRaises(twin.FetchError):
            twin.fetch_photo(dict(ph[0], url=ph[0]["url"].replace("PANO1", "X")), d)  # grey placeholder rejected

    def test_max_photos_quota_brake(self):
        photo = {"id": "q", "lat": 38.42972, "lon": 27.1300, "heading": 5.0, "src": "KartaView",
                 "url": "http://127.0.0.1:%d/img.jpg" % self.ok.server_port}
        road = {"gtype": "LineString", "coords": [(27.1295, 38.4295), (27.1356, 38.4295)], "props": {}}
        its = [{"gtype": "Polygon", "coords": [square(27.13 + i * 0.0001 * 1.0, 38.43)], "props": {}} for i in range(1)]
        its = [{"gtype": "Polygon", "coords": [[(x + i * 0.0003, y) for x, y in square(27.13, 38.43)]], "props": {}} for i in range(6)]
        src = lambda view: [dict(photo, lon=view["lon"], lat=view["lat"] - 0.0002, id="p%.5f" % view["lon"])]
        chain = self.chain()[1:]
        st = twin.enrich_buildings(its, [road], [src], chain, max_photos=2)
        self.assertEqual(st["photos"], 2)
        self.assertLessEqual(st["verified"], 2)
        self.assertEqual(len([e for e in _H.log if e[0] == "GET" and e[1].startswith("/img.jpg")]), 2)  # only 2 downloads happened
        self.assertEqual(twin.enrich_buildings(its, [road], [src], chain, max_photos=0)["photos"], 0)

    def test_empty_google_key_uses_free_sources_silently(self):
        with mock.patch.object(twin, "_http_json", side_effect=AssertionError("google must not be called")):
            with mock.patch.object(twin, "kartaview_nearby", return_value=[]):
                srcs = twin.build_sources("", "")  # blank key: KartaView only (+Mapillary with a token), no Google call
                self.assertEqual(len(srcs), 1)
                self.assertEqual(srcs[0]({"lat": 38.43, "lon": 27.13, "heading": 0.0}), [])

    def test_source_order_google_first_then_kartaview(self):
        srcs = twin.build_sources("K", "")
        self.assertEqual(len(srcs), 2)
        self.assertEqual(len(twin.build_sources("", "")), 1)
        self.assertEqual(len(twin.build_sources("K", "T")), 3)

    def test_enrich_end_to_end(self):
        ring = square(27.13, 38.43)
        road = {"gtype": "LineString", "coords": [(27.1295, 38.4295), (27.1306, 38.4295)], "props": {}}
        photo = {"id": "p", "lat": 38.42972, "lon": 27.1300, "heading": 5.0, "src": "KartaView",
                 "url": "http://127.0.0.1:%d/img.jpg" % self.ok.server_port}
        src = twin.nearby_source(lambda la, lo: [photo])
        none = twin.nearby_source(lambda la, lo: [])
        b = lambda **p: {"gtype": "Polygon", "coords": [ring], "props": dict(p)}
        chain = self.chain()[1:]
        a, c, d = b(), b(height=60.0), b()
        st = twin.enrich_buildings([a], [road], [src], chain)
        self.assertEqual(st["verified"], 1)
        self.assertEqual((a["props"]["height_src"], a["props"]["facade_src"], a["props"]["height"]),
                         ("VLM_VERIFIED", "STREET_VLM", 12.0))
        self.assertEqual(twin.enrich_buildings([c], [road], [src], chain)["verified"], 0)  # 60 m vs 4 floors
        self.assertNotIn("facade_src", c["props"])                           # rejected -> v4.3 data untouched
        self.assertEqual(twin.enrich_buildings([d], [road], [none], chain)["skipped"], 1)
        real = b(height=12.0)
        twin.enrich_buildings([real], [road], [src], chain)
        self.assertEqual((real["props"]["height_src"], real["props"]["height"]), ("OSM_REAL", 12.0))  # real data keeps authority
        self.assertEqual(twin.enrich_buildings([b()], [road], [src], chain, cancel=lambda: True)["tried"], 0)
        self.assertEqual(twin.enrich_buildings([b() for _ in range(5)], [road], [src], chain, max_n=2)["tried"], 2)

    def test_fully_autonomous_google_to_gemini(self):
        """Fetch-time flow: Street View (metadata+static) -> OpenAI-compatible Gemini mock -> STREET_VLM, no UI anywhere."""
        base = "http://127.0.0.1:%d" % self.ok.server_port
        ring = square(27.13, 38.43)
        road = {"gtype": "LineString", "coords": [(27.1295, 38.4295), (27.1306, 38.4295)], "props": {}}
        gem = [{"kind": "openai", "name": "google", "base": base + "/v1", "model": "gemini-2.0-flash", "key": "AIza"}]
        _H.behaviour = {self.ok.server_port: {"reply": dict(GOOD, floors=4)}}
        it = {"gtype": "Polygon", "coords": [ring], "props": {}}
        google = lambda view: twin.streetview_photo(view, "KEY", base)
        st = twin.enrich_buildings([it], [road], [google, twin.nearby_source(lambda la, lo: [])], gem)
        self.assertEqual(st["verified"], 1)
        self.assertEqual((it["props"]["facade_src"], it["props"]["height_src"], it["props"]["balcony_type"]),
                         ("STREET_VLM", "VLM_VERIFIED", "protruding"))
        post = [e for e in _H.log if e[0] == "POST"][-1]
        self.assertEqual(post[2], "Bearer AIza")
        self.assertTrue(post[3]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        # Google sees no imagery -> falls through to the next source (KartaView / Mapillary)
        it2 = {"gtype": "Polygon", "coords": [ring], "props": {}}
        kv = {"id": "p", "lat": 38.42972, "lon": 27.1300, "heading": 5.0, "src": "KartaView", "url": base + "/img.jpg"}
        nogoogle = lambda view: twin.streetview_photo(view, "NONE", base)
        self.assertEqual(twin.enrich_buildings([it2], [road], [nogoogle, twin.nearby_source(lambda la, lo: [kv])], gem)["verified"], 1)
        # a source that keeps failing (bad key) is switched off after 3 tries, the others still work
        bad = lambda view: twin.streetview_photo(view, "BAD", base)
        its = [{"gtype": "Polygon", "coords": [square(27.13 + i * 0.001, 38.43)], "props": {}} for i in range(5)]
        calls = []
        wrapped = lambda view: (calls.append(1), bad(view))[1]
        twin.enrich_buildings(its, [{"gtype": "LineString", "coords": [(27.1295, 38.4295), (27.1356, 38.4295)], "props": {}}],
                              [wrapped, twin.nearby_source(lambda la, lo: [])], gem)
        self.assertEqual(len(calls), 3)


def _pip():
    with mock.patch.dict(sys.modules, _fake_qgis()):
        spec = importlib.util.spec_from_file_location("street_pip_t", PKG / "street_pip.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    return m


class PipTests(unittest.TestCase):
    def ctl(self, **kw):
        sp = _pip()
        return sp.PipController(lambda: [], [lambda view: [
            {"id": "n", "lat": 38.4299, "lon": 27.13, "heading": 5.0, "url": "u", "src": "KartaView"},
            {"id": "w", "lat": 38.42995, "lon": 27.13, "heading": 180.0, "url": "u", "src": "KartaView"},
            {"id": "g", "lat": 38.4298, "lon": 27.13, "heading": 300.0, "url": "u", "src": twin.GOOGLE_SRC, "aimed": True}]], **kw)

    def test_flow_frame_read_confirm(self):
        c = self.ctl()
        poly = c.set_view(27.13, 38.43, 0.0)
        self.assertEqual(len(poly), 10)
        self.assertEqual({p["id"] for p in c.refresh_photos()}, {"n", "w", "g"})
        self.assertEqual(c.photos[-1]["id"], "w")                              # wrong heading last; aimed Street View stays first-class
        c.frame = JPEG
        self.assertEqual(c.frame_bytes(), JPEG)                                # no browser, no grab: the shown bytes
        with mock.patch.object(twin, "vlm_read", return_value=(twin.parse_vlm(json.dumps(GOOD))[0], "google")) as m:
            vlm = c.read(c.frame_bytes(), 150.0)
        self.assertEqual(m.call_args[0][0], JPEG)
        props, why = c.confirm(150.0)
        self.assertIsNone(why)
        self.assertEqual((props["height_src"], props["facade_src"], props["height"]), ("USER_VERIFIED", "USER_VLM", 12.0))
        self.assertEqual(vlm["floors"], 4)
        c.result = twin.parse_vlm(json.dumps(dict(GOOD, floors=6)))[0]
        self.assertIsNone(c.confirm(30.0)[0])                                 # implausible for the footprint
        self.assertIsNone(c.step(1) and c.frame)                               # stepping drops the old frame

    def test_downloads_current_photo_in_memory(self):
        srv = serve()
        ph = {"id": "z", "lat": 38.43, "lon": 27.13, "heading": 0.0, "src": "KartaView", "url": "http://127.0.0.1:%d/img.jpg" % srv.server_port}
        c = _pip().PipController(lambda: [], [lambda view: [ph]])
        c.set_view(27.13, 38.43, 0.0)
        c.refresh_photos()
        self.assertEqual(c.frame_bytes(), JPEG)

    def test_read_rejected_keeps_state(self):
        c = self.ctl()
        c.set_view(27.13, 38.43, 0.0)
        with mock.patch.object(twin, "vlm_read", side_effect=twin.FetchError("occluded")):
            with self.assertRaises(twin.FetchError):
                c.read(JPEG, 150.0)
        self.assertIsNone(c.result)
        self.assertEqual(c.confirm(150.0)[1], "nothing read yet")
        empty = _pip().PipController(lambda: [], [lambda view: []])
        with self.assertRaises(twin.FetchError):                              # no photo -> no invention
            empty.frame_bytes()


def _fake_qgis():
    class _Meta(type):
        def __getattr__(cls, n):
            return _Meta(n, (), {"__init__": lambda s, *a, **k: None})

        def __or__(cls, o):
            return cls
    stub = lambda n: _Meta(n, (), {"__init__": lambda s, *a, **k: None, "__getattr__": lambda s, n: mock.MagicMock()})

    class Mod(types.ModuleType):
        def __getattr__(self, n):
            if n.startswith("__"):
                raise AttributeError(n)
            v = stub(n)
            setattr(self, n, v)
            return v
    mods = {}
    for n in ("qgis", "qgis.core", "qgis.gui", "qgis.PyQt", "qgis.PyQt.QtCore", "qgis.PyQt.QtGui", "qgis.PyQt.QtWidgets"):
        mods[n] = Mod(n)
    mods["qgis.PyQt"].sip = mock.MagicMock()
    return mods


class GlueImportTests(unittest.TestCase):
    """bridge_plugin / street_pip import with a fake qgis (no QGIS here): schema + wiring, not the Qt behaviour."""

    def test_import_and_schema(self):
        with mock.patch.dict(sys.modules, _fake_qgis()):
            spec = importlib.util.spec_from_file_location("spatialpulse_qgis", PKG / "__init__.py",
                                                          submodule_search_locations=[str(PKG)])
            pkg = importlib.util.module_from_spec(spec)
            sys.modules["spatialpulse_qgis"] = pkg
            try:
                spec.loader.exec_module(pkg)
                bp = importlib.import_module("spatialpulse_qgis.bridge_plugin")
                sp = importlib.import_module("spatialpulse_qgis.street_pip")
                for k in twin.TWIN_FIELDS:
                    self.assertIn(k, bp.FIELD_NAMES["buildings"])
                self.assertIn("shape_src", bp.FIELD_NAMES["roads"])
                self.assertTrue(hasattr(sp, "PipController") and hasattr(sp, "PipWindow"))
                self.assertIn("VLM_VERIFIED", fetchers.HEIGHT_SRC)
                self.assertEqual(bp.FetchDialog.PROVIDERS, ("google", "openrouter", "groq", "ollama"))
                self.assertFalse(hasattr(sp, "QWebEngineView"))                 # no QtWebEngine dependency any more
            finally:
                for n in [m for m in sys.modules if m.startswith("spatialpulse_qgis")]:
                    del sys.modules[n]


if __name__ == "__main__":
    unittest.main()
