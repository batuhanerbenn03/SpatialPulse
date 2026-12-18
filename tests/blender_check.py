"""Headless geometry check: blender.exe -b --python tests/blender_check.py  (exit code 1 on failure)."""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

import bpy

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sp_blender", ROOT / "spatialpulse_blender.py")
sp = importlib.util.module_from_spec(spec)
sys.modules["sp_blender"] = sp
spec.loader.exec_module(sp)
sp.register()
sp.BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "sp_check_bridge.json")


def sq(x, y, w, h):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def poly(fid, rings, kind=None, base_z=0.0, height=0.0, skirt=0.4, **kw):
    d = {"id": fid, "height": height, "base_z": base_z, "skirt_depth": skirt, "rings": rings}
    d.update(kw)
    if kind:
        d["kind"] = kind
    return d


def layer(name, cat, feats):
    return {"meta": {"layer_uid": name, "layer_name": name, "sanitized_name": name, "geom_category": cat}, "features": feats}


cols = rows = 9  # coastal DEM: west third is sea (0 m), rest 2 m
z = [0.0 if i < 3 else 2.0 for j in range(rows) for i in range(cols)]
terrain = {"cols": cols, "rows": rows, "min_x": -50, "max_x": 50, "min_y": -50, "max_y": 50, "z_grid": z}
layers = [
    layer("Bld", "building", [
        poly("flat", [sq(10, 10, 12, 10)], height=9.0, base_z=2.03, skirt=0.0, height_src="OSM_REAL", roof_shape="flat"),
        poly("gab", [sq(30, 10, 12, 10)], height=9.0, base_z=2.03, skirt=0.0, height_src="OSM_REAL", roof_shape="gabled"),
        poly("ski", [sq(10, 30, 12, 10)], height=9.0, base_z=2.03, skirt=0.0, height_src="OSM_REAL", roof_shape="skillion"),
    ]),
    layer("Rd", "road", [
        poly("a", [sq(-10, -5, 40, 8)], "asphalt", base_z=2.04),
        poly("w", [sq(-10, 3, 40, 2)], "sidewalk", base_z=2.16),
        poly("z", [sq(5, -4, 0.5, 3)], "crosswalk", base_z=2.065, skirt=0.02),
    ]),
    layer("Pk", "green", [poly("p", [sq(-40, 20, 20, 20)], "park", base_z=2.14), poly("c", [sq(-40, 20, 20, 0.35)], "curb", base_z=2.18)]),
]
data = {"meta": dict(layers[0]["meta"], center_lat=38.43, center_lon=27.13, anchor_x=0, anchor_y=0, extent_width=100,
                     extent_height=100, extent_min_x=-50, extent_min_y=-50, has_basemap=False, has_terrain=True, timestamp=1.0),
        "features": [], "layers": layers, "terrain": terrain}
for l in layers:
    l["meta"].update(data["meta"], layer_uid=l["meta"]["layer_uid"], sanitized_name=l["meta"]["sanitized_name"],
                     geom_category=l["meta"]["geom_category"])
json.dump(data, open(sp.BRIDGE_JSON, "w"))

fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


assert sp.do_import(), "import failed"
obs = {o.get("sp_layer"): o for o in bpy.data.objects if o.get("sp_layer")}
names = " ".join(obs)
check(not bpy.context.scene.sp_facades, "facades default OFF")
ter, sea = obs["SP_Terrain"], obs["SP_Sea_Plane"]
tz = [v.co.z for v in ter.data.vertices]
check(abs(min(tz) - (-2.5)) < 1e-6, "sea cells at -2.5 m (min terrain z=%.2f)" % min(tz))
check(all(abs(v.co.z) < 1e-9 for v in sea.data.vertices), "SP_Sea_Plane fixed at 0.0 m")
check(max(v.co.z for v in ter.data.vertices if v.co.x < -25) < sea.data.vertices[0].co.z + 1e-6, "no terrain above sea plane in sea area")
bld = [o for k, o in obs.items() if k.startswith("SP_Bld")][0]
top_flat = max(v.co.z for v in bld.data.vertices if 10 <= v.co.x <= 22 and 10 <= v.co.y <= 20)
vz = sorted({round(v.co.z, 3) for v in bld.data.vertices if 10 <= v.co.x <= 22 and 10 <= v.co.y <= 20})
check(abs(top_flat - (2.03 + 9.0)) < 1e-3, "flat roof parapet rim at wall top (%.3f)" % top_flat)
check(any(abs(v - (2.03 + 9.0 - 0.35)) < 1e-3 for v in vz), "terrace floor 0.35 m below parapet")
check(max(v.co.z for v in bld.data.vertices if 30 <= v.co.x <= 42) > 2.03 + 9.0 - 1e-3, "gabled roof present")
sk = [v.co.z for v in bld.data.vertices if 10 <= v.co.x <= 22 and 30 <= v.co.y <= 40]
check(max(sk) - min(sk) > 1.4 and any(abs(a - b) > 0.5 for a in sk for b in sk[:4]), "skillion slope present")
check(len(bld.data.materials) == 7 and not [p for p in bld.data.polygons if p.use_smooth], "building flat-shaded (sharp edges)")


def topz(tag):
    ob = [o for k, o in obs.items() if tag in k][0]
    return max(v.co.z for v in ob.data.vertices)


rd = [o for k, o in obs.items() if k.startswith("SP_Rd")][0]
by_mat = {}
for p in rd.data.polygons:
    by_mat.setdefault(rd.data.materials[p.material_index].name, []).append(max(rd.data.vertices[i].co.z for i in p.vertices))
t = {k: max(v) for k, v in by_mat.items()}
check(abs(t["D5_Asphalt"] - 2.04) < 1e-3 and abs(t["D5_Road_Markings"] - 2.065) < 1e-3 and abs(t["D5_Sidewalk"] - 2.16) < 1e-3,
      "road stack asphalt<marking<sidewalk: %s" % t)
check(t["D5_Asphalt"] < t["D5_Road_Markings"] < t["D5_Sidewalk"], "strict Z ordering")
pk = [o for k, o in obs.items() if k.startswith("SP_Pk")][0]
pz = {pk.data.materials[p.material_index].name: max(pk.data.vertices[i].co.z for i in p.vertices) for p in pk.data.polygons}
check(abs(pz["SP_Green"] - 2.14) < 1e-3 and abs(pz["D5_Sidewalk"] - 2.18) < 1e-3, "park 0.14 / curb 0.18 above DEM: %s" % pz)
check(len(bpy.data.materials) >= 8, "materials: %d" % len(bpy.data.materials))
print("RESULT", "FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
