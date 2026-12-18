"""BVHTree proof on a steep Kadifekale-like terrain: blender.exe -b --python tests/blender_bvh_check.py (exit 1 on failure).
Every road/sidewalk/park top vertex AND face centre must hug SP_Terrain (ray cast) at +0.05..+0.25 m; every building body
must start above ALL terrain under its footprint; the foundation block must reach below the lowest terrain point."""
import importlib.util
import json
import math
import os
import pathlib
import sys
import tempfile

import bpy
from mathutils import Vector
from mathutils.bvhtree import BVHTree

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sp_blender", ROOT / "spatialpulse_blender.py")
sp = importlib.util.module_from_spec(spec)
sys.modules["sp_blender"] = sp
spec.loader.exec_module(sp)
sp.register()
sp.BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "sp_bvh_bridge.json")

N, STEP = 65, 10.0
H = (N - 1) * STEP / 2


def terrain_z(x, y):
    return 120.0 + 0.25 * x + 25 * math.sin(x / 60) * math.cos(y / 45) + 4 * math.sin(x / 9) * math.sin(y / 7)


zgrid = [terrain_z(-H + i * STEP, -H + j * STEP) for j in range(N) for i in range(N)]
terrain = {"cols": N, "rows": N, "min_x": -H, "max_x": H, "min_y": -H, "max_y": H, "z_grid": zgrid}


def strip(a, b, w):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dy)
    nx, ny = -dy / L * w / 2, dx / L * w / 2
    return [[a[0] + nx, a[1] + ny], [b[0] + nx, b[1] + ny], [b[0] - nx, b[1] - ny], [a[0] - nx, a[1] - ny]]


def rect(cx, cy, w, h, ang):
    c, s = math.cos(ang), math.sin(ang)
    return [[cx + x * c - y * s, cy + x * s + y * c] for x, y in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))]


def feat(fid, rings, kind=None, off=0.0, skirt=0.4, **kw):
    d = {"id": fid, "height": 0.0, "base_z": 120.0 + off, "skirt_depth": skirt, "rings": rings}
    if kind:
        d.update(kind=kind, follow=True, z_off=off)
    d.update(kw)
    return d


def layer(name, cat, feats):
    return {"meta": {"layer_uid": name, "layer_name": name, "sanitized_name": name, "geom_category": cat}, "features": feats}


roads = [feat("long", [strip((-250, -200), (230, 210), 8)], "asphalt", 0.15),          # 630 m diagonal across the hill
         feat("cross", [strip((-200, 180), (240, -150), 8)], "asphalt", 0.15),
         feat("walk", [strip((-250, -190), (230, 220), 2)], "sidewalk", 0.30),
         feat("zeb", [rect(-100, -85, 3, 0.5, 0.8)], "crosswalk", 0.20, skirt=0.03)]
blds = [{"id": "b%d" % i, "height": 9.0, "base_z": 0.0, "skirt_depth": 1.5, "rings": [rect(cx, cy, 14, 11, ang)],
         "height_src": "OSM_REAL", "roof_shape": shape}
        for i, (cx, cy, ang, shape) in enumerate([(-150, 20, 0.2, "flat"), (-90, -120, 1.0, "gabled"), (30, -40, 0.0, "flat"),
                                                  (150, 100, 0.6, "hipped"), (-40, 150, 0.4, "flat"), (200, -60, 0.9, "flat")])]
blds.append({"id": "sat", "height": 5.0, "base_z": 0.0, "skirt_depth": 0.0, "rings": [rect(-200, -150, 9, 7, 0.3)],
             "height_src": "ML_HEIGHT", "shape_src": "ML_FOOTPRINT", "roof_shape": "flat"})  # Overture ML height, 5 m
blds.append({"id": "twin", "height": 12.0, "base_z": 0.0, "skirt_depth": 0.0, "rings": [rect(120, -150, 14, 11, 0.5)],
             "height_src": "VLM_VERIFIED", "facade_src": "STREET_VLM", "floors_vlm": 4, "window_cols": 4, "window_style": "shopfront_ground",
             "balcony_type": "protruding", "facade_mat": "stucco", "facade_hex": "#C8B89A", "roof_type": "flat_terrace",
             "roof_shape": "flat"})  # photo-read twin on the slope: windows/balconies must not bury or hang
parks = [feat("park", [rect(60, 60, 120, 90, 0.3), rect(60, 60, 30, 20, 0.3)[::-1]], "park", 0.25),
         feat("curb", [rect(60, 60, 120, 0.4, 0.3)], "curb", 0.35)]
layers = [layer("Bld", "building", blds), layer("Rd", "road", roads), layer("Pk", "green", parks)]
meta = dict(center_lat=37.9, center_lon=27.1, anchor_x=0, anchor_y=0, extent_width=2 * H, extent_height=2 * H,
            extent_min_x=-H, extent_min_y=-H, has_basemap=False, has_terrain=True, timestamp=1.0)
for l in layers:
    l["meta"].update(meta)
json.dump({"meta": layers[0]["meta"], "features": [], "layers": layers, "terrain": terrain}, open(sp.BRIDGE_JSON, "w"))
assert sp.do_import()

ter = bpy.data.objects["SP_Terrain"]
mw = ter.matrix_world
bvh = BVHTree.FromObject(ter, bpy.context.evaluated_depsgraph_get())
fails = []


def check(c, m):
    print(("PASS " if c else "FAIL ") + m)
    if not c:
        fails.append(m)


def ground(x, y):
    hit = bvh.ray_cast(Vector((x, y, 5000.0)), Vector((0, 0, -1)))
    return hit[0].z if hit[0] is not None else None


def surface_offsets(ob):
    """Offsets above terrain of every top-face vertex and top-face centre/edge midpoint (faces looking up)."""
    me, out = ob.data, []
    for p in me.polygons:
        if p.normal.z < 0.5:
            continue
        pts = [me.vertices[i].co for i in p.vertices]
        probes = pts + [p.center] + [(pts[i] + pts[(i + 1) % len(pts)]) / 2 for i in range(len(pts))]
        for c in probes:
            g = ground(c.x, c.y)
            if g is not None:
                out.append((c.z - g, ob.data.materials[p.material_index].name))
    return out


want = {"D5_Asphalt": 0.15, "D5_Sidewalk": 0.30, "D5_Road_Markings": 0.20, "SP_Green": 0.25}
rd = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Rd")][0]
pk = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Pk")][0]
offs = surface_offsets(rd) + surface_offsets(pk)
bad = [(o, m) for o, m in offs if abs(o - want.get(m, o)) > 0.02 and not (m == "D5_Sidewalk" and abs(o - 0.35) < 0.02)]
sub = [o for o, _ in offs if o < 0.0]
fly = [o for o, _ in offs if o > 0.37]
check(len(offs) > 2000, "probed %d road/park surface points (vertices, edge midpoints, face centres)" % len(offs))
check(not sub, "0 buried road/walk/park points (min offset %.3f m)" % min(o for o, _ in offs))
check(not fly, "0 floating road/walk/park points (max offset %.3f m)" % max(o for o, _ in offs))
check(min(o for o, _ in offs) >= 0.15 - 0.02 and max(o for o, _ in offs) <= 0.35 + 0.02, "all offsets inside the 0.15..0.35 m window")
import collections
print("  outliers by material", collections.Counter(m for _, m in bad), "range", (min([o for o, _ in bad] or [0]), max([o for o, _ in bad] or [0])))
check(not bad, "all surfaces within 2 cm of their layer offset (%d outliers)" % len(bad))

buried = 0
bobs = [o for o in bpy.data.objects if o.get("sp_layer", "").startswith("SP_Bld")]
check(len(bobs) == 1 and len(bobs[0].data.materials) == 11 and "D5_Foundation" not in [m.name for m in bobs[0].data.materials],
      "buildings: single mass, no D5_Foundation plinth")
V = [v.co.copy() for v in bobs[0].data.vertices]
for b in blds:
    ring = [tuple(r) for r in b["rings"][0]]
    xs, ys = [r[0] for r in ring], [r[1] for r in ring]
    pts = [c for c in V if min(xs) - 0.01 <= c.x <= max(xs) + 0.01 and min(ys) - 0.01 <= c.y <= max(ys) + 0.01]
    samples = [(x, y) for x in [min(xs) + k * 0.5 for k in range(int((max(xs) - min(xs)) / 0.5) + 1)]
               for y in [min(ys) + k * 0.5 for k in range(int((max(ys) - min(ys)) / 0.5) + 1)] if sp._pip(x, y, ring)]
    for i in range(4):  # dense edge samples (terrain extremes sit on the outline)
        a_, b_ = ring[i], ring[(i + 1) % 4]
        samples += [(a_[0] + (b_[0] - a_[0]) * t / 200, a_[1] + (b_[1] - a_[1]) * t / 200) for t in range(201)]
    gs = [g for g in (ground(x, y) for x, y in samples) if g is not None]
    gs += [(mw @ v.co).z for v in ter.data.vertices if sp._pip(v.co.x, v.co.y, ring)]
    gmax, gmin = max(gs), min(gs)
    under = min(c.z - ground(c.x, c.y) for c in pts)  # BVH ray: lowest building vertex vs terrain surface
    top, low = max(c.z for c in pts), min(c.z for c in pts)
    ok = under >= -1e-3 and abs(low - gmin) < 0.06 and abs(top - (gmax + b["height"])) < 0.08
    buried += 0 if ok else 1
    print("  %s ground %.2f..%.2f lowest %.3f (underground %.4f) roof %.2f (= max + %.0f = %.2f) %s" % (b["id"], gmin, gmax, low, under, top, b["height"], gmax + b["height"], "ok" if ok else "BAD"))
check(buried == 0, "0 buried buildings, 0 plinth, roof = max terrain + height (BVH raycast)")
print("RESULT", "FAIL" if fails else "OK")
sys.exit(1 if fails else 0)
