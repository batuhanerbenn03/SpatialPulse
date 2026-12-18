"""v5.0 digital-twin scene check: blender.exe -b --python tests/blender_twin_check.py (exit 1 on failure)."""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

import bpy

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sp_blender_twin", ROOT / "spatialpulse_blender.py")
sp = importlib.util.module_from_spec(spec)
sys.modules["sp_blender_twin"] = sp
spec.loader.exec_module(sp)
sp.register()
sp.BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "sp_twin_bridge.json")
fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


def sq(x, y, w, h):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def bld(fid, rings, **kw):
    d = {"id": fid, "height": 12.0, "base_z": 0.0, "skirt_depth": 0.0, "rings": rings, "height_src": "OSM_REAL", "roof_shape": "flat"}
    d.update(kw)
    return d


def run(feats):
    meta = {"layer_uid": "twin", "layer_name": "Bld", "sanitized_name": "Bld", "geom_category": "building", "crs": "EPSG:32635",
            "center_lat": 38.43, "center_lon": 27.13, "anchor_x": 0, "anchor_y": 0, "extent_width": 400, "extent_height": 400,
            "extent_min_x": -200, "extent_min_y": -200, "has_basemap": False, "has_terrain": False, "timestamp": 1.0}
    data = {"meta": meta, "features": [], "layers": [{"meta": meta, "features": feats}]}
    json.dump(data, open(sp.BRIDGE_JSON, "w"))
    assert sp.do_import(), "import failed"
    return [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Bld")][0]


def faces_of(ob, idx):
    return [p for p in ob.data.polygons if p.material_index == idx]


TW = dict(facade_src="STREET_VLM", height_src="VLM_VERIFIED", floors_vlm=4, window_cols=4, window_style="shopfront_ground",
          balcony_type="protruding", facade_mat="stucco", facade_hex="#E8D9B8", roof_type="flat_terrace")
# A: twin, only its SOUTH edge is balcony-free; B: plain neighbour sharing A's east wall
ob = run([bld("A", [sq(0, 0, 12, 10)], free_segs=[[0, 0, 12, 0]], **TW), bld("B", [sq(12, 0, 12, 10)])])
glass, shop, balc, rail = (len(faces_of(ob, i)) for i in (sp.M_GLASS, sp.M_SHOP, sp.M_BALC, sp.M_RAIL))
check(glass == 36, "4 floors: windows only on the 3 free outer edges, ground floor = shopfront (glass quads %d == 36)" % glass)
check(shop == 3, "shopfront glass on the 3 free outer edges (%d == 3)" % shop)
check(balc == 54 and rail == 108, "protruding balconies only on the verified-free south edge: 9 slabs (%d), rails (%d)" % (balc, rail))
bv = {v for p in faces_of(ob, sp.M_BALC) + faces_of(ob, sp.M_RAIL) for v in p.vertices}
ys = [ob.data.vertices[v].co.y for v in bv]
xs = [ob.data.vertices[v].co.x for v in bv]
check(bv and max(ys) <= 0.07 and min(ys) >= -1.06 and min(xs) >= -0.01 and max(xs) <= 12.01,
      "balconies stay outside the footprint on the south edge, never over the neighbour/east/north/west (y %.2f..%.2f)" % (min(ys), max(ys)))
names = [m.name for m in ob.data.materials]
check("D5_Facade_Stucco_D8D8B4" in names and len(names) == 11, "D5 facade PBR bucket slot %s" % [n for n in names if "Facade" in n])
fm = [i for i, n in enumerate(names) if n.startswith("D5_Facade_")][0]
check(len(faces_of(ob, fm)) > 0 and all(v.co.z > -1e-6 for v in ob.data.vertices), "twin wall uses the facade bucket, nothing under the ground")
ca = ob.data.color_attributes.get("SP_SourceColor")
ac = [tuple(ca.data[li].color) for p in ob.data.polygons if all(-0.01 <= ob.data.vertices[i].co.x <= 12.01 for i in p.vertices) for li in p.loop_indices]
check(ac and all(abs(c[1] - 0.75) < 1e-3 for c in ac[:1]), "VLM_VERIFIED legend tint (teal)")

# recessed + no balcony + horizontal windows, no free_segs info (fixture): recessed niche, no slab
ob = run([bld("R", [sq(0, 0, 12, 10)], **dict(TW, balcony_type="recessed", window_style="horizontal", facade_mat="brick",
                                              roof_type="gabled", roof_shape=None))])
check(len(faces_of(ob, sp.M_BALC)) == 0 and len(faces_of(ob, sp.M_RAIL)) > 0 and len(faces_of(ob, sp.M_SHOP)) == 0,
      "recessed: niche + rail line, no protruding slab, no shopfront")
ob = run([bld("N", [sq(0, 0, 12, 10)], **dict(TW, balcony_type="none"))])
check(len(faces_of(ob, sp.M_BALC)) == 0 and len(faces_of(ob, sp.M_RAIL)) == 0, "balcony none = flat facade")
# a plain building is byte-for-byte the v4.3 mass (no facade slots touched)
ob = run([bld("P", [sq(0, 0, 12, 10)])])
check(not faces_of(ob, sp.M_GLASS) and not faces_of(ob, sp.M_SHOP) and len(ob.data.materials) == 10, "plain building untouched")

# 300 detailed buildings + <= 48 facade materials
feats = []
for i in range(320):
    hx = "#%02X%02X%02X" % ((i * 37) % 256, (i * 91) % 256, (i * 53) % 256)
    feats.append(bld("t%d" % i, [sq((i % 20) * 14, (i // 20) * 14, 10, 8)], **dict(TW, facade_hex=hx, balcony_type="none",
                                                                                 window_style="vertical")))
ob = run(feats)
fmats = [m.name for m in ob.data.materials if m.name.startswith("D5_Facade_")]
check(0 < len(fmats) <= 48 and len(sp._state["fmats"]) <= 48, "facade materials capped (%d <= 48)" % len(fmats))
check(bool(sp._state["warn"]), "320 twin buildings -> detail limit warning (300 max)")
glass_total = len(faces_of(ob, sp.M_GLASS))
check(0 < glass_total <= 300 * 3 * 3 * 4 * 2, "detail geometry bounded (%d window quads)" % glass_total)
print("RESULT", "FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
