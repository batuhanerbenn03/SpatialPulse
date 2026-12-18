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
fspec = importlib.util.spec_from_file_location("fetchers_t", ROOT / "spatialpulse_qgis" / "fetchers.py")
fm = importlib.util.module_from_spec(fspec)
sys.modules["fetchers_t"] = fm
fspec.loader.exec_module(fm)


def fm_up(z):
    return fm.bicubic_upsample(z, 7, 6, 3)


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
        poly("sat", [sq(-6, -40, 8, 6)], height=5.0, base_z=0.0, skirt=0.0, height_src="ML_HEIGHT", shape_src="ML_FOOTPRINT"),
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
check(len(bld.data.materials) == 10 and "D5_Foundation" not in [m.name for m in bld.data.materials], "no D5_Foundation slot / plinth")
allv = [v.co.copy() for v in V]


def probe(x0, x1, y0, y1, ring=None):
    """terrain heights under a footprint: dense lattice (0.25 m) + every edge sample (0.05 m)."""
    zs = [zfn(x0 + 0.25 * a, y0 + 0.25 * b) for a in range(int((x1 - x0) / 0.25) + 1) for b in range(int((y1 - y0) / 0.25) + 1)]
    for t in range(int((x1 - x0) / 0.05) + 1):
        zs += [zfn(x0 + 0.05 * t, y0), zfn(x0 + 0.05 * t, y1)]
    for t in range(int((y1 - y0) / 0.05) + 1):
        zs += [zfn(x0, y0 + 0.05 * t), zfn(x1, y0 + 0.05 * t)]
    return min(zs), max(zs)


def mass(x0, x1, y0, y1):
    return [c for c in allv if x0 - 1e-3 <= c.x <= x1 + 1e-3 and y0 - 1e-3 <= c.y <= y1 + 1e-3]


for name, box, shape in (("flat", (10, 22, 10, 20), "flat"), ("gabled", (30, 42, 10, 20), "gab"), ("skillion", (10, 22, 30, 40), "ski")):
    pts = mass(*box)
    tmin_, tmax_ = probe(*box)
    under = min(c.z - zfn(c.x, c.y) for c in pts)
    check(under >= -1e-3, "%s: 0.000 m underground (lowest vertex %.4f m vs terrain)" % (name, under))
    check(abs(min(c.z for c in pts) - tmin_) < 0.05, "%s: wall base sits ON the terrain, no plinth (lowest vertex %.3f = min terrain %.3f)" % (name, min(c.z for c in pts), tmin_))
    check(abs(max(c.z for c in pts) - (tmax_ + 9.0)) < 0.06, "%s: roof level = max terrain %.2f + height 9 (top %.2f)" % (name, tmax_, max(c.z for c in pts)))
bf = mass(10, 22, 10, 20)
tmax = probe(10, 22, 10, 20)[1]
check(tmax > 124.5, "terrain bump inside footprint probed (%.2f)" % tmax)
E1 = max(c.z for c in bf) - 9.0
vz = sorted({round(c.z, 3) for c in bf})
check(any(abs(v - (E1 + 9.0 - 0.35)) < 0.02 for v in vz), "terrace floor 0.35 m below parapet %s" % vz[-4:])
sk = [c.z for c in mass(10, 22, 30, 40)]
check(max(sk) - min(sk) > 1.4, "skillion slope present")
check(not [p for p in bld.data.polygons if p.use_smooth], "building flat-shaded (sharp edges)")
ca = bld.data.color_attributes.get("SP_SourceColor")
satc = [tuple(ca.data[li].color) for p in bld.data.polygons if all(-6.01 <= bld.data.vertices[i].co.x <= 2.01 and -40.01 <= bld.data.vertices[i].co.y <= -33.99 for i in p.vertices) for li in p.loop_indices]
osmc = [tuple(ca.data[li].color) for p in bld.data.polygons if all(10 <= bld.data.vertices[i].co.x <= 22 for i in p.vertices) for li in p.loop_indices]
check(satc and all(abs(c[0] - 0.10) < 1e-3 and abs(c[1] - 0.80) < 1e-3 and abs(c[2] - 0.90) < 1e-3 for c in satc), "ML_HEIGHT building gets the cyan Verify Source Colors tint (%d corners)" % len(satc))
check(osmc and all(abs(c[0] - 0.45) < 1e-3 for c in osmc), "OSM_REAL buildings keep their own colour")
check(len(sp.LEGEND) == 7 and "ML_HEIGHT" in sp.LEGEND and "VLM_VERIFIED" in sp.LEGEND and "leg6" in sp._T, "legend lists ML_HEIGHT + VLM_VERIFIED")
sz = [v.co.z - zfn(v.co.x, v.co.y) for v in bld.data.vertices if -6.01 <= v.co.x <= 2.01 and -40.01 <= v.co.y <= -33.99]
check(min(sz) >= -1e-3 and max(sz) < 5.01 + 6 * 0.6, "SAT building: nothing underground, height 5 m from terrain")
check(len(ter.data.vertices) == (2 * 8 + 1) ** 2 and int(ter["sp_cols"]) == 17, "terrain upsampled 9x9 -> 17x17 (5 m-ish cells)")
check(all(p.use_smooth for p in ter.data.polygons), "SP_Terrain shade_smooth")
check(ter.data.materials[0].use_backface_culling is False, "SP_Terrain backface culling untouched (False)")
rnd = [((i * 7919) % 97) / 3.0 for i in range(7 * 6)]
check(sp._upsample(rnd, 7, 6, 3) == fm_up(rnd) and sp._upsample_k(100, 100, 30.0) == fm.upsample_factor(100, 100, 30.0) == 3,
      "Blender bicubic == fetchers.bicubic_upsample")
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
fz = [v.co.z for v in fb.data.vertices if 10 <= v.co.x <= 22 and 10 <= v.co.y <= 20]
check(abs(min(fz) - 50.0) < 1e-3 and abs(max(fz) - 59.0) < 1e-3, "flat terrain: wall base %.3f = ground 50.0 (no plinth, nothing below), roof %.3f = 50 + 9" % (min(fz), max(fz)))
check(min(v.co.z for v in fb.data.vertices) >= 50.0 - 1e-3, "flat terrain: nothing hangs under the ground")
jit = [(0, 0), (5, 0.04), (10, 0), (10, 4), (10.03, 6), (10, 8), (5, 8.05), (0, 8), (0.02, 4)]
sr = sp._simplify_ring(jit)
check(len(sr) == 4, "maquette clean-up: %d jittery/collinear points -> %d corners" % (len(jit), len(sr)))
check(len(sp._simplify_ring([(0, 0), (4, 0), (4, 3), (0, 3)])) == 4 and len(sp._simplify_ring([(0, 0), (1, 0.5), (2, 0)])) == 3, "real corners / tiny triangles untouched")
# v4.0 contracts: Z_OFF mirrors fetchers, roofs darker than plaster, terrain is an open shell (no side walls)
check(dict(fm.Z_OFF, crosswalk=fm.Z_OFF["marking"]) == sp.Z_OFF, "Blender Z_OFF == fetchers.Z_OFF")
lum = lambda c: 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
check(lum(sp._SIMPLE["D5_Wall_Plaster"][0]) - lum(sp._SIMPLE["D5_Roof_Concrete"][0]) >= 0.2, "roof concrete >= 0.2 darker than plaster")
import bmesh as _bm
tb = _bm.new()
tb.from_mesh(bpy.data.objects["SP_Terrain"].data)
bnd = sum(1 for e in tb.edges if len(e.link_faces) == 1)
ter = bpy.data.objects["SP_Terrain"]
tc_ = int(ter["sp_cols"])
check(len(tb.faces) == 2 * (tc_ - 1) ** 2 and bnd == 4 * (tc_ - 1), "terrain open shell: %d faces, %d boundary edges, no side walls" % (len(tb.faces), bnd))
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
    check(ok and any(str(t).startswith("v5.1.1 | DEM: " + ("OK" if terrain_on else "--")) for t in labels) and len(log) > 25,
          "panel draw() complete, terrain=%s (%d widget calls)" % (terrain_on, len(log)))

# ---- concave (L / U shaped) buildings x every roof type x {no terrain, flat terrain, hill}: the roof must stay a clean
# +Z surface (no tear, fold-over, self-intersection, hole or spill past the footprint)
L_SHAPE = [(0, 0), (14, 0), (14, 5), (5, 5), (5, 14), (0, 14)]
U_SHAPE = [(0, 0), (16, 0), (16, 14), (11, 14), (11, 5), (5, 5), (5, 14), (0, 14)]
L_THIN = [(0, 0), (14, 0), (14, 1.6), (1.6, 1.6), (1.6, 14), (0, 14)]  # arms too thin for a terrace


def _poly_area(pts):
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(pts, pts[1:] + pts[:1])) / 2.0


def _cross_proper(p1, p2, p3, p4):
    d = lambda a, b, c: (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    return d(p3, p4, p1) * d(p3, p4, p2) < -1e-9 and d(p1, p2, p3) * d(p1, p2, p4) < -1e-9


def concave_roof_report(ob, shape, ox, oy):
    """Roof = every face looking up (the mass is open at the bottom, walls are vertical)."""
    me = ob.data
    mx, my = max(x for x, _ in shape), max(y for _, y in shape)
    inside = lambda v: ox - 0.01 <= v.x <= ox + mx + 0.01 and oy - 0.01 <= v.y <= oy + my + 0.01
    rep = {"down": 0, "spill": 0, "selfx": 0, "area": 0.0, "up": 0}
    for p in me.polygons:
        vs = [me.vertices[i].co for i in p.vertices]
        if not all(inside(v) for v in vs):
            continue
        if p.normal.z < -0.05:
            rep["down"] += 1
        if p.normal.z > 0.05:
            rep["up"] += 1
            pts = [(v.x - ox, v.y - oy) for v in vs]
            rep["area"] += abs(_poly_area(pts))
            n = len(pts)
            rep["selfx"] += sum(1 for a in range(n) for b in range(a + 2, n) if not (a == 0 and b == n - 1)
                                and _cross_proper(pts[a], pts[(a + 1) % n], pts[b], pts[(b + 1) % n]))
    ring = [tuple(q) for q in shape]
    for v in me.vertices:
        if inside(v.co) and p_is_roof(v, me):
            q = (v.co.x - ox, v.co.y - oy)
            if not sp._pip(q[0], q[1], ring) and min(sp._seg_dist(q[0], q[1], a, b) for a, b in zip(ring, ring[1:] + ring[:1])) > 1e-3:
                rep["spill"] += 1
    return rep


def p_is_roof(v, me):
    return True  # every vertex of the building mesh in the footprint box must lie inside the footprint outline


ROOFS = ("flat", "gabled", "hipped", "skillion")
for mode, terr in (("no terrain", None), ("flat terrain", [50.0] * (cols * rows)), ("hill", z)):
    feats, meta_pos = [], []
    for si, (n, sh) in enumerate((("L", L_SHAPE), ("U", U_SHAPE), ("Lthin", L_THIN))):
        for ri, roof in enumerate(ROOFS):
            ox, oy = -8 + si * 20, -50 + ri * 24
            feats.append(poly("c%s%s" % (n, roof), [[[x + ox, y + oy] for x, y in sh]], height=9.0, base_z=0.0, skirt=0.0,
                              height_src="OSM_REAL", roof_shape=roof))
            meta_pos.append((n, sh, roof, ox, oy))
    cdata = {"meta": dict(layers[0]["meta"], has_terrain=terr is not None), "features": [],
             "layers": [layer("Cc", "building", feats)]}
    cdata["layers"][0]["meta"].update(cdata["meta"], layer_uid="Cc", sanitized_name="Cc", geom_category="building")
    if terr is not None:
        cdata["terrain"] = dict(data["terrain"], z_grid=terr)
    json.dump(cdata, open(sp.BRIDGE_JSON, "w"))
    assert sp.do_import()
    cob = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Cc")][0]
    bad = []
    for n, sh, roof, ox, oy in meta_pos:
        r = concave_roof_report(cob, sh, ox, oy)
        area = abs(_poly_area(sh))
        # roof-plane area seen from above must equal the footprint: any tear = gap, any fold-over = overlap
        if not (r["down"] == 0 and r["spill"] == 0 and r["selfx"] == 0 and r["up"] >= 1 and abs(r["area"] - area) < 0.02 * area):
            bad.append("%s-%s down%d spill%d selfx%d area %.1f/%.1f" % (n, roof, r["down"], r["spill"], r["selfx"], r["area"], area))
    if mode == "flat terrain":  # fallback keeps the real overall height: flat roof at the former ridge level
        tops = {(n, roof): max(v.co.z for v in cob.data.vertices if ox - 0.01 <= v.co.x <= ox + max(x for x, _ in sh) + 0.01
                               and oy - 0.01 <= v.co.y <= oy + max(y for _, y in sh) + 0.01) for n, sh, roof, ox, oy in meta_pos}
        check(all(abs(tops[(n, r)] - 59.0) < 1e-3 for n in ("L", "U") for r in ("gabled", "hipped")),
              "concave pitched roofs fall back to a flat roof at ridge level (top %s)" % {k: round(v, 3) for k, v in tops.items() if k[1] in ("gabled", "hipped")})
    check(not bad, "%s: 12 concave L/U/thin-L roofs (flat/gabled/hipped/skillion) clean +Z surfaces %s" % (mode, bad))
print("RESULT", "FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
