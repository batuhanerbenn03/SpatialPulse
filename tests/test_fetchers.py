import importlib.util
import io
import math
import pathlib
import ssl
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
        self.assertEqual((z["asphalt"], z["marking"], z["sidewalk"], z["park"], z["curb"]), (0.04, 0.065, 0.16, 0.14, 0.18))
        order = ["asphalt", "marking", "park", "sidewalk", "curb"]
        self.assertEqual(order, sorted(order, key=lambda k: z[k]))
        self.assertEqual(z["bike"], z["sidewalk"])

    def test_sea_cells_sink_to_minus_2_5(self):
        out = fetchers.sea_depress([0.0, 0.15, 0.16, 3.0, -1.0])
        self.assertEqual(out, [-2.5, -2.5, 0.16, 3.0, -2.5])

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


if __name__ == "__main__":
    unittest.main()
