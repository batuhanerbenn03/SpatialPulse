"""Manual live smoke test (real network, NOT part of CI): SP_NET=1 python tests/live_overture_check.py
Downloads the real Overture tiles for the Alsancak bbox and reports what OSM would still be missing."""
import importlib.util
import os
import pathlib
import sys

if os.environ.get("SP_NET") != "1":
    sys.exit("set SP_NET=1 to run the live network check")
ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fetchers_live", ROOT / "spatialpulse_qgis" / "fetchers.py")
f = importlib.util.module_from_spec(spec)
sys.modules["fetchers_live"] = f
spec.loader.exec_module(f)
bbox = (27.132, 38.429, 27.140, 38.435)
inside = lambda lon, lat: bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]
ov = f.fetch_overture(bbox)
js = f.fetch_overpass(f.build_query(bbox, ["buildings", "roads"]))
osm = f.parse_overpass(js, ["buildings", "roads"])
print("Overture release", ov["release"], "| ML-only buildings:", len(ov["buildings"]), "| road segments:", len(ov["roads"]))
ov["buildings"] = [b for b in ov["buildings"] if inside(*b["coords"][0][0])]
new_b = f.drop_intersecting(ov["buildings"], [it["coords"][0] for it in osm["buildings"]])
print("OSM buildings:", len(osm["buildings"]), "| ML buildings not covered by OSM:", len(new_b))
inside = lambda lon, lat: bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]
segs = [sg for sg in ov["roads"] if any(inside(*p) for p in sg["coords"])]  # only what lies in the fetched window
runs = [r for seg in segs for r in f.new_road_runs(seg["coords"], [it["coords"] for it in osm["roads"]])]
print("Overture segments in the window:", len(segs))
print("OSM roads:", len(osm["roads"]), "| Overture road runs missing in OSM (>= 10 m):", len(runs))
for it in new_b[:3]:
    print("  ML building", it["props"]["height"], it["props"]["height_src"], it["coords"][0][0])
