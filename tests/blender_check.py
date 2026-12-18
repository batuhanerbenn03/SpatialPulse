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


cols = rows = 9  # coastal DEM: west is sea (0 m), then a 1 m / cell slope east
z = [0.0 if i < 3 else 120.0 + (i - 3) * 1.0 + (3.0 if (i, j) == (5, 5) else 0.0) for j in range(rows) for i in range(cols)]  # Kadifekale-like hill, 1 m / 12.5 m cell


def lin(x):  # terrain height at x (land)
    return 120.0 + ((x + 50.0) / 12.5 - 3.0)


def entry(x0, x1):  # fetchers.building_entry on the footprint corners
    zs = [lin(x0), lin(x1), lin(x1), lin(x0)]
    return max(max(zs), sum(zs) / 4 + 0.25), min(zs)


E1, M1 = entry(10, 22)
E2, M2 = entry(30, 42)
terrain = {"cols": cols, "rows": rows, "min_x": -50, "max_x": 50, "min_y": -50, "max_y": 50, "z_grid": z}
layers = [
    layer("Bld", "building", [
        poly("flat", [sq(10, 10, 12, 10)], height=9.0, base_z=E1 + 0.03, skirt=E1 - (M1 - 1.5), height_src="OSM_REAL", roof_shape="flat"),
        poly("gab", [sq(30, 10, 12, 10)], height=9.0, base_z=E2 + 0.03, skirt=E2 - (M2 - 1.5), height_src="OSM_REAL", roof_shape="gabled"),
        poly("ski", [sq(10, 30, 12, 10)], height=9.0, base_z=0.0, skirt=1.5, height_src="OSM_REAL", roof_shape="skillion"),
    ]),
    layer("Rd", "road", [
        poly("a", [sq(-10, -5, 40, 8)], "asphalt", base_z=120.2, z_off=0.15, follow=True),
        poly("w", [sq(-10, 3, 40, 2)], "sidewalk", base_z=120.2, z_off=0.30, follow=True),
        poly("z", [sq(5, -4, 0.5, 3)], "crosswalk", base_z=120.2, z_off=0.20, skirt=0.03, follow=True),
    ]),
    layer("Pk", "green", [poly("p", [sq(-8, 20, 16, 10)], "park", base_z=120.2, z_off=0.25, follow=True),
                          poly("c", [sq(-8, 20, 16, 0.35)], "curb", base_z=120.2, z_off=0.35, follow=True)]),
    layer("Tr", "tree", [{"id": "t", "height": 0.0, "base_z": 0.0, "skirt_depth": 0.0, "rings": [],
                          "points": [[20.0, 15.0, 5.0]], "species": "broadleaf"}]),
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
ter = obs["SP_Terrain"]
check("SP_Sea_Plane" not in obs and not bpy.data.objects.get("SP_Sea_Plane"), "no separate SP_Sea_Plane object")
mats = [m.name for m in ter.data.materials]
check(len(mats) == 2 and mats[1] == "D5_Water", "terrain: land + D5_Water slots in ONE mesh %s" % mats)
sea_v = [v for v in ter.data.vertices if v.co.x < -25]
check(all(abs(v.co.z) < 1e-9 for v in sea_v), "sea vertices flattened to 0.0 m")
wf = [p for p in ter.data.polygons if p.material_index == 1]
lf = [p for p in ter.data.polygons if p.material_index == 0]
check(wf and all(all(ter.data.vertices[i].co.z == 0.0 for i in p.vertices) for p in wf), "water faces all at z=0 (%d)" % len(wf))
check(lf and all(max(ter.data.vertices[i].co.z for i in p.vertices) > 0.10 for p in lf), "land faces have a vertex > 0.10 m")
zfn = sp._state["zfn"]
check(abs(zfn(-50, 0)) < 1e-9 and abs(zfn(50, 0) - 125.0) < 1e-4 and abs(zfn(0.0, 3.3) - zfn(0.0, 0.0)) < 1e-6, "terrain sampler matches grid")
bld = [o for k, o in obs.items() if k.startswith("SP_Bld")][0]
V = bld.data.vertices
fo = {p.material_index for p in bld.data.polygons}
check(7 in fo and bld.data.materials[7].name == "D5_Foundation", "dark D5_Foundation slot used")
body = [V[i].co for p in bld.data.polygons if p.material_index != 7 for i in p.vertices]
fnd = [V[i].co for p in bld.data.polygons if p.material_index == 7 for i in p.vertices]
bf = [c for c in body if 10 <= c.x <= 22 and 10 <= c.y <= 20]
ff = [c for c in fnd if 10 <= c.x <= 22 and 10 <= c.y <= 20]
tmax = max(zfn(x, y) for x in (10, 16, 22) for y in (10, 15, 20))
tmax = max(zfn(10 + 0.5 * a, 10 + 0.5 * b) for a in range(25) for b in range(21))  # dense probe incl. the bump
check(tmax > 124.5, "terrain bump inside footprint probed (%.2f)" % tmax)
check(min(c.z for c in bf) >= tmax + 0.30 - 1e-3 and min(c.z for c in bf) - tmax < 0.36, "body bottom %.2f >= highest terrain under footprint %.2f" % (min(c.z for c in bf), tmax))
tmin = min(zfn(10 + 0.5 * a, 10 + 0.5 * b) for a in range(25) for b in range(21))
check(abs(min(c.z for c in ff) - (tmin - 2.0)) < 0.05, "foundation reaches lowest terrain %.2f - 2.0 m (%.2f)" % (tmin, min(c.z for c in ff)))
check(min(c.z for c in ff) < min(zfn(10, 10), zfn(10, 20)), "foundation goes below the low-side terrain")
top_flat = max(c.z for c in bf)
E1 = min(c.z for c in bf)  # entry level chosen from the real terrain (incl. the bump)
check(abs(top_flat - (E1 + 9.0)) < 1e-3, "flat roof parapet rim at wall top (%.3f)" % top_flat)
vz = sorted({round(c.z, 3) for c in bf})
check(any(abs(v - (E1 + 9.0 - 0.35)) < 1e-3 for v in vz), "terrace floor 0.35 m below parapet %s" % vz[-5:])
gz = [c.z for c in body if 30 <= c.x <= 42]
check(abs(max(gz) - min(gz) - 9.0) < 0.02, "gabled roof present (height %.2f)" % (max(gz) - min(gz)))
sk = [c.z for c in body if 10 <= c.x <= 22 and 30 <= c.y <= 40]
sb = [c for c in body if 10 <= c.x <= 22 and 30 <= c.y <= 40]
tm2 = max(zfn(10 + a, 30 + b) for a in range(0, 13, 2) for b in range(0, 11, 2))
check(min(c.z for c in sb) >= tm2 - 1e-3, "QGIS base_z=0 sabotage: body still above terrain (%.2f >= %.2f)" % (min(c.z for c in sb), tm2))
check(max(sk) - min(sk) > 1.4, "skillion slope present")
check(len(bld.data.materials) == 8 and not [p for p in bld.data.polygons if p.use_smooth], "building flat-shaded (sharp edges)")
rd = [o for k, o in obs.items() if k.startswith("SP_Rd")][0]
by_mat = {}
for p in rd.data.polygons:
    for i in p.vertices:
        co = rd.data.vertices[i].co
        by_mat.setdefault(rd.data.materials[p.material_index].name, []).append((co.z, zfn(co.x, co.y)))
off = {"D5_Asphalt": 0.15, "D5_Sidewalk": 0.30, "D5_Road_Markings": 0.20}
for m, lst in by_mat.items():
    tops = [z - t for z, t in lst if z - t > -0.01]
    check(tops and abs(max(tops) - off[m]) < 2e-3, "%s drapes terrain+%.3f (max offset %.4f)" % (m, off[m], max(tops or [0])))
asph = [z for z, t in by_mat["D5_Asphalt"]]
check(min(v.co.z for v in rd.data.vertices) >= 119.5, "road min Z %.2f >= 119.5 (never Z=0)" % min(v.co.z for v in rd.data.vertices))
check(max(asph) - min(asph) > 3.0, "asphalt follows the slope (dz=%.1f)" % (max(asph) - min(asph)))
check(max(z - t for z, t in by_mat["D5_Asphalt"]) < max(z - t for z, t in by_mat["D5_Road_Markings"]) < max(z - t for z, t in by_mat["D5_Sidewalk"]), "strict Z ordering above terrain")
pk = [o for k, o in obs.items() if k.startswith("SP_Pk")][0]
pz = {}
for p in pk.data.polygons:
    for i in p.vertices:
        co = pk.data.vertices[i].co
        m = pk.data.materials[p.material_index].name
        pz[m] = max(pz.get(m, -9), co.z - zfn(co.x, co.y))
check(abs(pz["SP_Green"] - 0.25) < 2e-3 and abs(pz["D5_Sidewalk"] - 0.35) < 2e-3, "park 0.25 / curb 0.35 above terrain: %s" % pz)
tr = bpy.data.objects.get("_SP_Tree_Broadleaf")
lp = bpy.data.objects.get("_SP_Street_Lamp")
check(tr is not None and abs(min(v.co.z for v in tr.data.vertices)) < 1e-6, "tree origin at base (min z=0)")
inst = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Tr")]
check(inst and abs(inst[0].location.z - 5.0) < 1e-6, "tree instance sits at supplied z")
check(len(bpy.data.materials) >= 8, "materials: %d" % len(bpy.data.materials))
# flat ground (the user's "buried even on flat terrain" case): QGIS base_z=0 on a 50 m plateau
data["terrain"]["z_grid"] = [50.0] * (cols * rows)
for l in layers:
    for f in l["features"]:
        if l["meta"]["geom_category"] == "building":
            f["base_z"], f["skirt_depth"] = 0.0, 1.5
json.dump(data, open(sp.BRIDGE_JSON, "w"))
assert sp.do_import()
fb = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Bld")][0]
bz_ = [v.co.z for p in fb.data.polygons if p.material_index != 7 for v in [fb.data.vertices[i] for i in p.vertices]]
check(abs(min(bz_) - 50.30) < 0.02, "flat terrain: body bottom %.2f = ground + 0.30 (not buried)" % min(bz_))
check(min(v.co.z for v in fb.data.vertices) < 50.0 - 1.9, "flat terrain: foundation block hides the seam")
jit = [(0, 0), (5, 0.04), (10, 0), (10, 4), (10.03, 6), (10, 8), (5, 8.05), (0, 8), (0.02, 4)]
sr = sp._simplify_ring(jit)
check(len(sr) == 4, "maquette clean-up: %d jittery/collinear points -> %d corners" % (len(jit), len(sr)))
check(len(sp._simplify_ring([(0, 0), (4, 0), (4, 3), (0, 3)])) == 4 and len(sp._simplify_ring([(0, 0), (1, 0.5), (2, 0)])) == 3, "real corners / tiny triangles untouched")
# v4.0 contracts: Z_OFF mirrors fetchers, roofs darker than plaster, terrain is an open shell (no side walls)
fspec = importlib.util.spec_from_file_location("fetchers_t", ROOT / "spatialpulse_qgis" / "fetchers.py")
fm = importlib.util.module_from_spec(fspec)
sys.modules["fetchers_t"] = fm
fspec.loader.exec_module(fm)
check(dict(fm.Z_OFF, crosswalk=fm.Z_OFF["marking"]) == sp.Z_OFF, "Blender Z_OFF == fetchers.Z_OFF")
lum = lambda c: 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
check(lum(sp._SIMPLE["D5_Wall_Plaster"][0]) - lum(sp._SIMPLE["D5_Roof_Concrete"][0]) >= 0.2, "roof concrete >= 0.2 darker than plaster")
import bmesh as _bm
tb = _bm.new()
tb.from_mesh(bpy.data.objects["SP_Terrain"].data)
bnd = sum(1 for e in tb.edges if len(e.link_faces) == 1)
check(len(tb.faces) == 2 * (cols - 1) * (rows - 1) and bnd == 4 * (cols - 1), "terrain open shell: %d faces, %d boundary edges, no side walls" % (len(tb.faces), bnd))
tb.free()
# N-panel draw() must run to the end in both states (a raise here hides every widget below the language buttons)
class _Rec:
    def __init__(self, log):
        self.log = log

    def __getattr__(self, name):
        def call(*a, **k):
            self.log.append((name, k.get("text")))
            return _Rec(self.log)
        return call


for terrain_on in (True, False):
    sp._state["terrain"] = terrain_on
    log = []
    try:
        sp.SP_PT_panel.draw(type("P", (), {"layout": None})(), type("C", (), {"scene": bpy.context.scene})()) if False else None
        panel = type("P", (), {})()
        panel.layout = _Rec(log)
        sp.SP_PT_panel.draw(panel, type("C", (), {"scene": bpy.context.scene})())
        ok = True
    except Exception as exc:
        ok, log = False, [("EXC", repr(exc))]
    labels = [t for n_, t in log if n_ == "label" and t]
    check(ok and any(str(t).startswith("v4.0.0 | DEM: " + ("OK" if terrain_on else "--")) for t in labels) and len(log) > 25,
          "panel draw() complete, terrain=%s (%d widget calls)" % (terrain_on, len(log)))
print("RESULT", "FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
