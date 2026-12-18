import importlib.util
import io
import math
import pathlib
import ssl
import struct
import sys
import unittest
import urllib.error
from unittest import mock


FETCHERS_PATH = pathlib.Path(__file__).resolve().parents[1] / "spatialpulse_qgis" / "fetchers.py"
SPEC = importlib.util.spec_from_file_location("spatialpulse_fetchers_tested", FETCHERS_PATH)
fetchers = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fetchers
SPEC.loader.exec_module(fetchers)


class HttpFetchTests(unittest.TestCase):
    def setUp(self):
        fetchers.NOTES.clear()

    def test_http_busy_statuses_fail_over_to_next_mirror(self):
        for status in (429, 503):
            with self.subTest(status=status):
                with mock.patch.object(
                    fetchers.urllib.request,
                    "urlopen",
                    side_effect=[
                        urllib.error.HTTPError("https://first.example/data", status, "busy", {}, None),
                        io.BytesIO(b"ok"),
                    ],
                ) as urlopen:
                    body = fetchers._http_fetch(
                        "https://first.example/data",
                        mirrors=["https://first.example/data", "https://second.example/data"],
                    )

                self.assertEqual(body, b"ok")
                self.assertEqual(
                    [call.args[0].full_url for call in urlopen.call_args_list],
                    ["https://first.example/data", "https://second.example/data"],
                )

    def test_network_error_fails_over_to_next_mirror(self):
        with mock.patch.object(
            fetchers.urllib.request,
            "urlopen",
            side_effect=[urllib.error.URLError("offline"), io.BytesIO(b"ok")],
        ) as urlopen:
            body = fetchers._http_fetch(
                "https://first.example/data",
                mirrors=["https://first.example/data", "https://second.example/data"],
            )

        self.assertEqual(body, b"ok")
        self.assertEqual(urlopen.call_count, 2)

    def test_certificate_error_retries_once_without_verification(self):
        cert_error = ssl.SSLCertVerificationError("certificate verify failed")
        with mock.patch.object(
            fetchers.urllib.request,
            "urlopen",
            side_effect=[cert_error, io.BytesIO(b"ok")],
        ) as urlopen:
            body = fetchers._http_fetch("https://first.example/data")

        self.assertEqual(body, b"ok")
        self.assertEqual(urlopen.call_count, 2)
        self.assertIsNone(urlopen.call_args_list[0].kwargs.get("context"))
        self.assertIsInstance(urlopen.call_args_list[1].kwargs["context"], ssl.SSLContext)
        self.assertTrue(fetchers.NOTES)
        self.assertIn("WITHOUT verification", fetchers.NOTES[-1])


class HeightSourceTests(unittest.TestCase):
    def test_osm_height_and_levels_are_real_sources(self):
        self.assertEqual(fetchers.decide_height(12.5, None, 1), (12.5, "OSM_REAL"))
        self.assertEqual(fetchers.decide_height(None, 4, 1), (None, "OSM_REAL"))

    def test_invalid_osm_heights_fall_back_to_an_estimate(self):
        for height in (0, float("nan"), -2):
            with self.subTest(height=height):
                self.assertEqual(
                    fetchers.decide_height(height, None, 1, area_m2=200),
                    (12.0, "URBAN_EST"),
                )

    def test_urban_estimate_and_default_height_sources(self):
        self.assertEqual(
            fetchers.decide_height(None, None, 1, area_m2=200, road_class="primary"),
            (18.0, "URBAN_EST"),
        )
        self.assertEqual(
            fetchers.decide_height(None, None, 2, dsm_height=30, area_m2=200),
            (6.0, "DEFAULT_6M"),
        )

    def test_user_verified_rule_respects_lock_and_existing_verified_source(self):
        self.assertTrue(fetchers.should_mark_verified(["HEIGHT"], "URBAN_EST", False))
        self.assertFalse(fetchers.should_mark_verified(["height"], "URBAN_EST", True))
        self.assertFalse(fetchers.should_mark_verified(["floors"], "USER_VERIFIED", False))
        self.assertFalse(fetchers.should_mark_verified(["name"], "URBAN_EST", False))


class ShapeSourceTests(unittest.TestCase):
    def test_roof_shape_and_height_source_choose_shape_source(self):
        self.assertEqual(fetchers.decide_shape_src("gabled", "URBAN_EST"), "OSM_ROOF")
        self.assertEqual(fetchers.decide_shape_src(None, "URBAN_EST"), "FOOTPRINT_EST")
        self.assertEqual(fetchers.decide_shape_src(None, "SAT_GHSL_DSM"), "FOOTPRINT_EST")
        self.assertEqual(fetchers.decide_shape_src(None, "OSM_REAL"), "FLAT_DEFAULT")
        self.assertEqual(fetchers.decide_shape_src(None, "DEFAULT_6M"), "FLAT_DEFAULT")


class GeometryTests(unittest.TestCase):
    def test_lonlat_to_utm_sanity(self):
        easting, northing, zone = fetchers.lonlat_to_utm(27.1, 38.4)
        self.assertEqual(zone, 35)
        self.assertGreater(easting, 500000)
        self.assertLess(easting, 520000)
        self.assertGreater(northing, 4200000)
        self.assertLess(northing, 4300000)

    def test_ring_area_near_izmir_is_approximately_10000_square_metres(self):
        lon, lat = 27.1, 38.4
        dlon = 100.0 / (111320.0 * math.cos(math.radians(lat)))
        dlat = 100.0 / 110574.0
        ring = [(lon, lat), (lon + dlon, lat), (lon + dlon, lat + dlat), (lon, lat + dlat)]
        self.assertAlmostEqual(fetchers.ring_area_m2(ring), 10000.0, delta=200.0)


class V35LayerRuleTests(unittest.TestCase):
    def test_z_stack_is_strictly_ordered(self):
        z = fetchers.Z_OFF
        self.assertEqual((z["asphalt"], z["marking"], z["sidewalk"], z["park"], z["curb"]), (0.15, 0.20, 0.30, 0.25, 0.35))
        order = ["asphalt", "marking", "park", "sidewalk", "curb"]
        self.assertEqual(order, sorted(order, key=lambda k: z[k]))
        self.assertEqual(z["bike"], z["sidewalk"])

    def test_sea_cells_are_flattened_to_zero(self):
        out = fetchers.sea_flatten([0.0, 0.10, 0.11, 3.0, -1.0])
        self.assertEqual(out, [0.0, 0.0, 0.11, 3.0, 0.0])

    def test_dem_grid_is_at_least_64_and_about_10_m(self):
        self.assertEqual(fetchers.grid_size(300, 200), (64, 64))
        self.assertEqual(fetchers.grid_size(1000, 1000), (101, 101))
        self.assertEqual(fetchers.grid_size(50000, 640), (192, 65))

    def test_building_is_one_mass_no_plinth_no_underground(self):
        zs = [118.0, 121.0, 119.5, 120.0]
        self.assertEqual(fetchers.roof_level(zs, 9.0), 130.0)  # highest terrain + real height, nothing added
        self.assertEqual(fetchers.building_base(zs), 118.0)  # QGIS-only fallback: lowest terrain, no skirt
        for gone in ("FOUNDATION_SKIRT", "BUILDING_CLEARANCE", "building_entry", "foundation_depth"):
            self.assertFalse(hasattr(fetchers, gone), gone)

    def test_bicubic_upsample_is_smooth_exact_on_planes_and_keeps_nodes(self):
        cols = rows = 5
        plane = [2.0 * i + 0.5 * j + 10 for j in range(rows) for i in range(cols)]
        z2, c2, r2 = fetchers.bicubic_upsample(plane, cols, rows, 2)
        self.assertEqual((c2, r2), (9, 9))
        for J in range(r2):
            for I in range(c2):
                self.assertAlmostEqual(z2[J * c2 + I], 2.0 * I / 2 + 0.5 * J / 2 + 10, places=9)
        bump = [0.0] * 25
        bump[12] = 4.0
        zb, cb, rb = fetchers.bicubic_upsample(bump, 5, 5, 3)
        self.assertEqual(zb[6 * cb + 6], 4.0)  # node preserved
        self.assertTrue(all(0.0 <= v <= 4.0 for v in zb))  # no overshoot / negative ringing
        self.assertLess(max(abs(zb[6 * cb + 6 + d] - zb[6 * cb + 6 + d + 1]) for d in range(-3, 3)), 4.0)  # no cliff steps

    def test_upsample_factor_targets_5m_cells_and_caps_vertices(self):
        self.assertEqual(fetchers.upsample_factor(100, 100, 10.0), 2)
        self.assertEqual(fetchers.upsample_factor(50, 50, 30.0), 6)
        self.assertEqual(fetchers.upsample_factor(100, 100, 4.0), 1)
        k = fetchers.upsample_factor(192, 192, 30.0)
        self.assertLessEqual(((192 - 1) * k + 1) ** 2, 120000)

    def test_road_widths_per_class_and_narrow_roads_get_no_markings(self):
        w = fetchers.road_width
        self.assertEqual((w("service"), w("unclassified"), w("living_street"), w("pedestrian")), (4.0, 5.0, 3.5, 3.5))
        self.assertEqual((w("path"), w("steps"), w("track")), (2.0, 2.0, 2.0))
        self.assertEqual(w("residential", 7.5), 7.5)
        self.assertEqual(w("path", 1.0), 2.0)  # tiny width tags fall back to the class table
        for hw in ("service", "unclassified", "living_street", "pedestrian", "path", "steps", "track", "footway"):
            self.assertFalse(fetchers.markings_allowed(hw, fetchers.road_width(hw)), hw)
        self.assertTrue(fetchers.markings_allowed("residential", 6.0))
        self.assertFalse(fetchers.markings_allowed("residential", 5.0))
        self.assertFalse(fetchers.markings_allowed("service", 8.0))  # service lanes never get a centre line

    def test_every_street_class_survives_overpass_parsing(self):
        classes = ["residential", "service", "unclassified", "living_street", "pedestrian", "track", "steps", "path", "footway"]
        js = {"elements": [{"type": "way", "id": i, "tags": {"highway": c},
                            "geometry": [{"lat": 38.43, "lon": 27.13 + i * 1e-4}, {"lat": 38.4305, "lon": 27.1302 + i * 1e-4}]}
                           for i, c in enumerate(classes)]}
        roads = fetchers.parse_overpass(js, ["roads"])["roads"]
        self.assertEqual(sorted(fetchers.class_counts(roads)), sorted(classes))
        self.assertIn('way["highway"]', fetchers.build_query((27.13, 38.43, 27.14, 38.44), ["roads"]))

    def test_crosswalk_never_closer_than_4_5_m_to_junction_and_not_in_acute_junctions(self):
        self.assertEqual(fetchers.zebra_span(40.0, 0.5, False), (4.5, 7.5))
        self.assertEqual(fetchers.zebra_span(40.0, 0.5, True), (32.5, 35.5))
        self.assertTrue(fetchers.junction_angle_ok((1, 0), (0, 1)))
        self.assertTrue(fetchers.junction_angle_ok((1, 0), (-1, 1)))   # 135 deg between rays = 45 deg between lines
        self.assertFalse(fetchers.junction_angle_ok((1, 0), (1, 0.3)))  # ~17 deg: acute
        self.assertFalse(fetchers.junction_angle_ok((1, 0), (0, 0)))

    def test_basemap_sources_osm_and_esri(self):
        self.assertIn("{z}/{x}/{y}", fetchers.TILE_SOURCES["osm"])
        esri = fetchers.TILE_SOURCES["esri"]
        self.assertIn("World_Imagery", esri)
        self.assertLess(esri.index("{y}"), esri.index("{x}"))  # Esri order is z/y/x

    def test_heights_are_clamped_unless_user_verified(self):
        self.assertEqual(fetchers.clamp_height(400, "OSM_REAL"), 120.0)
        self.assertEqual(fetchers.clamp_height(1.0, "URBAN_EST"), 3.0)
        self.assertEqual(fetchers.clamp_height(400, "USER_VERIFIED"), 400)
        self.assertIsNone(fetchers.clamp_height(None, "OSM_REAL"))
        self.assertEqual(fetchers.decide_height(999, None, 1)[0], 120.0)
        self.assertEqual(fetchers.decide_height(None, None, 3, manual_floors=1)[0], 3.0)
        self.assertEqual(fetchers.decide_height(None, None, 1, dsm_height=250.0)[0], 120.0)

    def test_tile_plan_covers_bbox_with_at_most_4x4_tiles(self):
        z, x0, y0, x1, y1 = fetchers.tile_plan((27.132, 38.429, 27.140, 38.435))
        self.assertLessEqual(x1 - x0 + 1, 4)
        self.assertLessEqual(y1 - y0 + 1, 4)
        self.assertGreaterEqual(z, 15)
        l, b, r, t = fetchers.tile_bounds_merc(x0, y1, z)[0], fetchers.tile_bounds_merc(x0, y1, z)[1], 0, 0
        r, t = fetchers.tile_bounds_merc(x1, y0, z)[2], fetchers.tile_bounds_merc(x1, y0, z)[3]
        wm = fetchers.lonlat_to_utm  # noqa: F841 (sanity: module intact)
        self.assertLess(l, r)
        self.assertLess(b, t)

    def test_zebra_stripes_are_half_metre_pitch_one_and_symmetric(self):
        offs = fetchers.zebra_offsets(8.0)
        self.assertTrue(all(abs(b - a - 1.0) < 1e-9 for a, b in zip(offs, offs[1:])))
        self.assertEqual(offs, [-o for o in reversed(offs)])
        self.assertLess(max(offs) + 0.25, 4.0)  # inside the carriageway
        self.assertEqual(fetchers.zebra_offsets(4.0), [])  # narrow road: no crossing

    def test_zebra_block_sits_3_5_m_behind_the_junction_mouth(self):
        self.assertEqual(fetchers.zebra_span(40.0, 4.0, True), (29.5, 32.5))
        self.assertEqual(fetchers.zebra_span(40.0, 4.0, False), (7.5, 10.5))
        self.assertIsNone(fetchers.zebra_span(10.0, 4.0, True))  # too short: never produced

    def test_furniture_only_on_walkable_zone_away_from_buildings(self):
        ok = fetchers.furniture_ok
        self.assertTrue(ok(True, False, 2.0))
        self.assertFalse(ok(True, True, 5.0))    # on asphalt / crossing
        self.assertFalse(ok(False, False, 5.0))  # not on sidewalk/median/park
        self.assertFalse(ok(True, False, 1.4))   # < 1.5 m from a building
        self.assertTrue(ok(None, False, 3.0))    # no zones in this batch: only exclusions apply


class V42MetricAndSatelliteTests(unittest.TestCase):
    def test_izmir_is_projected_in_metric_utm_zone_35(self):
        self.assertEqual(fetchers.utm_epsg(38.4317, 27.1362), 32635)
        self.assertEqual(fetchers.utm_epsg(-33.9, 18.4), 32734)
        self.assertAlmostEqual(fetchers.mercator_scale(38.4317), 1.2766, places=3)  # Web Mercator overstates lengths 27.7 % (real is 21.7 % shorter)
        e, n, zone = fetchers.lonlat_to_utm(27.1362, 38.4317)
        self.assertEqual(zone, 35)
        e2, n2, _z = fetchers.lonlat_to_utm(27.1362 + 100 / (111320 * math.cos(math.radians(38.4317))), 38.4317)
        self.assertAlmostEqual(math.hypot(e2 - e, n2 - n), 100.0, delta=0.5)  # 100 real metres stay 100 m in UTM
        mx1, _ = fetchers.lonlat_to_merc(27.1362, 38.4317)
        mx2, _ = fetchers.lonlat_to_merc(27.1362 + 100 / (111320 * math.cos(math.radians(38.4317))), 38.4317)
        self.assertAlmostEqual(mx2 - mx1, 100.0 * fetchers.mercator_scale(38.4317), delta=0.5)  # ...but 127.6 in 3857

    def test_vehicle_roads_never_narrower_than_2_5_m(self):
        self.assertEqual(fetchers.MIN_ROAD_WIDTH, 2.5)
        self.assertEqual(fetchers.road_width("service", 2.0), 2.5)
        self.assertEqual(fetchers.road_width("residential", 1.0), 6.0)
        self.assertEqual(fetchers.road_width("path"), 2.0)  # walkway classes keep 2.0


# ---- v4.3: Overture PMTiles / MVT with an in-memory archive (no network) -------------------------------------------
def _pbv(n):
    out = bytearray()
    while True:
        b = n & 127
        n >>= 7
        out.append(b | (128 if n else 0))
        if not n:
            return bytes(out)


def _pbf(f, w, payload):
    return _pbv((f << 3) | w) + (_pbv(len(payload)) + payload if w == 2 else payload)


def _zzv(n):
    return (n << 1) ^ (n >> 63)


def _mvt_geometry(parts, closed):
    out, cx, cy = bytearray(), 0, 0
    for part in parts:
        out += _pbv((1 << 3) | 1) + _pbv(_zzv(part[0][0] - cx)) + _pbv(_zzv(part[0][1] - cy))
        cx, cy = part[0]
        out += _pbv(((len(part) - 1) << 3) | 2)
        for x, y in part[1:]:
            out += _pbv(_zzv(x - cx)) + _pbv(_zzv(y - cy))
            cx, cy = x, y
        if closed:
            out += _pbv((1 << 3) | 7)
    return bytes(out)


def _mvt_tile(layer, feats, extent=4096):
    """feats: [(type, {props}, geometry-bytes)] -> gzip-less MVT bytes."""
    keys, vals, body = [], [], b""
    for gt, props, geo in feats:
        tags = b""
        for k, v in props.items():
            if k not in keys:
                keys.append(k)
            vv = _pbf(1, 2, v.encode()) if isinstance(v, str) else _pbf(6, 0, _pbv(_zzv(int(v))))
            vals.append(vv)
            tags += _pbv(keys.index(k)) + _pbv(len(vals) - 1)
        body += _pbf(2, 2, _pbf(2, 2, tags) + _pbf(3, 0, _pbv(gt)) + _pbf(4, 2, geo))
    layer_b = _pbf(1, 2, layer.encode()) + body + b"".join(_pbf(3, 2, k.encode()) for k in keys) + \
        b"".join(_pbf(4, 2, v) for v in vals) + _pbf(5, 0, _pbv(extent))
    return _pbf(3, 2, layer_b)


def _pm_archive(tiles):
    """tiles: {(z, x, y): bytes} -> one in-memory PMTiles v3 archive with a root directory (gzip, gzip tiles)."""
    import gzip as gz
    order = sorted((fetchers.tile_id(*k), gz.compress(v)) for k, v in tiles.items())
    data, ents, off = b"", [], 0
    for tid, blob in order:
        ents.append((tid, len(blob), off))
        data += blob
        off += len(blob)
    d = _pbv(len(ents))
    prev = 0
    for tid, _l, _o in ents:
        d += _pbv(tid - prev)
        prev = tid
    d += b"".join(_pbv(1) for _ in ents) + b"".join(_pbv(l) for _t, l, _o in ents)
    d += b"".join(_pbv(0 if k > 0 and ents[k][2] == ents[k - 1][2] + ents[k - 1][1] else o + 1) for k, (_t, _l, o) in enumerate(ents))
    root = gz.compress(d)
    hdr = bytearray(127)
    hdr[:7], hdr[7] = b"PMTiles", 3
    hdr[8:72] = struct.pack("<8Q", 127, len(root), 127 + len(root), 0, 127 + len(root), 0, 127 + len(root), len(data))
    hdr[97], hdr[98], hdr[99], hdr[100], hdr[101] = 2, 2, 1, 0, 14
    return bytes(hdr) + root + data


class V43OvertureTests(unittest.TestCase):
    Z, TX, TY = 14, 9426, 6294  # the Izmir / Alsancak tile

    def test_tile_ids_follow_the_pmtiles_hilbert_order(self):
        self.assertEqual(fetchers.tile_id(0, 0, 0), 0)
        self.assertEqual([fetchers.tile_id(1, x, y) for x, y in ((0, 0), (0, 1), (1, 1), (1, 0))], [1, 2, 3, 4])
        self.assertEqual(fetchers.tile_id(14, 9426, 6294), 314969613)  # verified against the live Overture archive

    def test_mvt_round_trip_polygon_with_hole_line_and_properties(self):
        outer = [(100, 100), (900, 100), (900, 700), (100, 700)]  # positive surveyor area = exterior
        hole = [(300, 300), (300, 500), (500, 500), (500, 300)]
        raw = _mvt_tile("building", [(3, {"id": "b1", "height": 12}, _mvt_geometry([outer, hole], True))]) + \
            _mvt_tile("segment", [(2, {"class": "service"}, _mvt_geometry([[(0, 0), (500, 0), (500, 500)]], False))])
        t = fetchers.decode_mvt(raw)
        f = t["building"]["features"][0]
        self.assertEqual((f["type"], f["props"]["id"], f["props"]["height"]), (3, "b1", 12))
        self.assertEqual(len(f["geom"]), 1)
        self.assertEqual((len(f["geom"][0]), f["geom"][0][0], f["geom"][0][1]), (2, outer, hole))  # one polygon, one hole
        self.assertEqual(t["segment"]["features"][0]["geom"], [[(0, 0), (500, 0), (500, 500)]])

    def test_pmtiles_reader_reads_the_right_tile_and_misses_cleanly(self):
        a, b = b"tile-A", b"tile-B"
        arch = _pm_archive({(self.Z, self.TX, self.TY): a, (self.Z, self.TX + 1, self.TY): b})
        calls = []

        def fr(o, ln):
            calls.append((o, ln))
            return arch[o:o + ln]
        rd = fetchers.PMTilesReader(fr)
        self.assertEqual(rd.tile(self.Z, self.TX, self.TY), a)
        self.assertEqual(rd.tile(self.Z, self.TX + 1, self.TY), b)
        self.assertIsNone(rd.tile(self.Z, self.TX + 5, self.TY))
        with self.assertRaises(fetchers.FetchError):
            fetchers.PMTilesReader(lambda o, ln: b"nope" * 40)

    @staticmethod
    def _ml_source(provider="microsoft", dataset=None):
        import json as js
        return js.dumps([{"resource": "ml_buildings" if provider != "osm" else "planet", "provider": provider,
                          "dataset": dataset or ("Microsoft ML Buildings" if provider != "osm" else "OpenStreetMap")}])

    def test_overture_buildings_keep_only_real_non_osm_footprints(self):
        sq = [(1000, 1000), (1400, 1000), (1400, 1300), (1000, 1300)]
        clipped = [(0, 100), (300, 100), (300, 400), (0, 400)]  # touches the tile edge
        mk = lambda props, ring: {"type": 3, "props": props, "geom": [[ring]]}
        ml = mk({"id": "ml1", "sources": self._ml_source(), "height": 7.5}, sq)
        osm = mk({"id": "o1", "sources": self._ml_source("osm")}, sq)
        under = mk({"id": "u1", "sources": self._ml_source(), "is_underground": 1}, sq)
        cut = mk({"id": "c1", "sources": self._ml_source()}, clipped)
        nosrc = mk({"id": "n1"}, sq)
        got = [fetchers.overture_building(f, self.Z, self.TX, self.TY, 4096) for f in (ml, osm, under, cut, nosrc)]
        self.assertEqual([len(g) for g in got], [1, 0, 0, 0, 0])
        it = got[0][0]
        self.assertEqual((it["props"]["shape_src"], it["props"]["height_src"], it["props"]["height"]), ("ML_FOOTPRINT", "ML_HEIGHT", 7.5))
        lon, lat = it["coords"][0][0]
        self.assertTrue(27.11 < lon < 27.14 and 38.42 < lat < 38.45)  # real Alsancak coordinates, not tile units

    def test_overture_roads_map_classes_and_skip_sidewalks_and_unknown(self):
        line = [[(0, 0), (800, 0), (800, 800)]]
        mk = lambda props: {"type": 2, "props": props, "geom": line}
        r = fetchers.overture_roads(mk({"subtype": "road", "class": "service"}), self.Z, self.TX, self.TY, 4096)
        self.assertEqual((len(r), r[0]["props"]["highway"], r[0]["props"]["shape_src"]), (1, "service", "OVERTURE_ROAD"))
        for bad in ({"subtype": "rail", "class": "standard_gauge"}, {"subtype": "road", "class": "unknown"},
                    {"subtype": "road", "class": "footway", "subclass": "sidewalk"}, {"subtype": "road", "class": "footway", "subclass": "crosswalk"}):
            self.assertEqual(fetchers.overture_roads(mk(bad), self.Z, self.TX, self.TY, 4096), [])

    def test_ml_buildings_never_overwrite_official_or_osm_footprints(self):
        sq = lambda x, y, s=0.0004: [(x, y), (x + s, y), (x + s, y + s), (x, y + s)]
        official = [sq(27.1000, 38.4000)]
        ml = [{"gtype": "Polygon", "coords": [sq(27.1001, 38.4001, 0.0002)], "props": {}},   # inside the official footprint
              {"gtype": "Polygon", "coords": [sq(27.1003, 38.4003)], "props": {}},          # crosses its corner
              {"gtype": "Polygon", "coords": [sq(27.1004, 38.4000)], "props": {}},          # shares only the border
              {"gtype": "Polygon", "coords": [sq(27.1100, 38.4100)], "props": {}}]          # far away: genuinely missing
        kept = fetchers.drop_intersecting(ml, official)
        self.assertEqual([k["coords"][0][0] for k in kept], [(27.1004, 38.4000), (27.1100, 38.4100)])
        self.assertEqual(fetchers.drop_intersecting(ml, []), ml)

    def test_only_the_part_of_a_road_missing_from_osm_survives(self):
        k = 111320.0 * math.cos(math.radians(38.4))
        seg = [(27.1 + i * 10 / k, 38.4) for i in range(0, 11)]  # 100 m east-west segment
        osm_west = [[(27.1 - 5 / k, 38.4 + 2 / 110574.0), (27.1 + 40 / k, 38.4 + 2 / 110574.0)]]  # 2 m north of its first 40 m
        runs = fetchers.new_road_runs(seg, osm_west)
        self.assertEqual(len(runs), 1)
        length = (runs[0][-1][0] - runs[0][0][0]) * k
        self.assertTrue(55 < length < 62, length)  # ~100 - 40 - 2 m buffer reach
        self.assertTrue(all(abs(p[1] - 38.4) < 1e-9 for p in runs[0]))  # points stay on the real segment
        self.assertEqual(fetchers.new_road_runs(seg, [[(27.1 - 5 / k, 38.4), (27.1 + 110 / k, 38.4)]]), [])  # duplicate: nothing new
        self.assertEqual(len(fetchers.new_road_runs(seg, [[(27.1, 38.401), (27.1 + 100 / k, 38.401)]])), 1)  # 110 m away: all new

    def test_parallel_side_street_kept_with_2m_buffer(self):
        k = 111320.0 * math.cos(math.radians(38.4))
        seg = [(27.1 + i * 10 / k, 38.4) for i in range(0, 11)]
        self.assertEqual(fetchers.OVERTURE_DEDUPE_BUFFER, 2.0)
        near = lambda dy: [[(27.1 - 5 / k, 38.4 + dy / 110574.0), (27.1 + 105 / k, 38.4 + dy / 110574.0)]]
        self.assertEqual(fetchers.new_road_runs(seg, near(1.0)), [])              # 1 m: same road, dropped
        self.assertEqual(len(fetchers.new_road_runs(seg, near(3.0))), 1)          # 3 m parallel side street: kept (was dropped at 4 m)
        self.assertEqual(len(fetchers.new_road_runs(seg, near(3.0), buffer=4.0)), 0)

    def test_keep_pieces_after_road_cut(self):
        self.assertEqual(fetchers.keep_pieces([120.0, 14.9, 15.0, 3.0]), [0, 2])
        self.assertEqual(fetchers.MIN_BUILDING_PIECE, 15.0)

    def test_overture_failure_falls_back_cleanly(self):
        import unittest.mock as mk
        with mk.patch.object(fetchers, "_http_fetch", side_effect=fetchers.FetchError("offline")):
            self.assertEqual(fetchers.overture_latest_release(), list(fetchers.OVERTURE_FALLBACK))
            with self.assertRaises(fetchers.FetchError):
                fetchers.fetch_overture((27.132, 38.429, 27.140, 38.435))
            with self.assertRaises(fetchers.FetchError):
                fetchers.fetch_overture((26.0, 38.0, 28.0, 39.0))  # far too many tiles
        for gone in ("detect_satellite", "sat_pixel_class", "rasterize_mask"):
            self.assertFalse(hasattr(fetchers, gone), gone)
        self.assertNotIn("SAT_DETECTED", fetchers.HEIGHT_SRC)
        self.assertIn("ML_HEIGHT", fetchers.HEIGHT_SRC)


if __name__ == "__main__":
    unittest.main()
