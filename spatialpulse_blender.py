# SPDX-License-Identifier: GPL-2.0-only
bl_info = {
    "name": "SpatialPulse - QGIS Live Bridge",
    "author": "SpatialPulse Contributors",
    "version": (5, 1, 0),
    "blender": (5, 3, 0),
    "location": "3D Viewport > N-Panel > SpatialPulse",
    "description": "QGIS to Blender bridge: buildings, roofs, facades, roads, trees, water, DEM terrain, D5 PBR materials, "
                   "sun study, GLB export",
    "category": "3D View",
}

import datetime
import glob
import json
import math
import os
import tempfile

import bmesh
import bpy
from bpy.app.handlers import persistent
from mathutils import Matrix, Vector

BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "spatialpulse_bridge.json")
BRIDGE_PNG = os.path.join(tempfile.gettempdir(), "spatialpulse_basemap.png")
SEA_LEVEL, PARAPET_H, PARAPET_T, FOLLOW_STEP = 0.10, 0.35, 0.25, 4.0  # SEA_LEVEL mirrors fetchers.SEA_LEVEL
# mirrors fetchers.Z_OFF (tested for equality); the JSON z_off wins, this is the fallback by feature kind
Z_OFF = {"asphalt": 0.15, "marking": 0.20, "park": 0.25, "sidewalk": 0.30, "bike": 0.30, "median": 0.30, "curb": 0.35,
         "crosswalk": 0.20}
COLL = "SpatialPulse_Import"
SUN = "SpatialPulse_Sun"
TREE_TPL = "_SP_Tree_Broadleaf"
CYPRESS_TPL = "_SP_Tree_Cypress"
LAMP_TPL = "_SP_Street_Lamp"
TPLS = (TREE_TPL, CYPRESS_TPL, LAMP_TPL)
DEFAULT_LAT, DEFAULT_LON = 38.4317, 27.1362  # Izmir / Alsancak, DEU Rectorate
MAX_FACADE_BUILDINGS, MAX_LABELS = 300, 250
# Verify Source Colors: building height provenance (linear RGBA) - non destructive overlay on the PBR materials
VERIFY_MATS = ("D5_Wall_Plaster", "D5_Wall_Brick", "D5_Roof_Tiles", "D5_Roof_Concrete")
SRC_COLORS = {"USER_VERIFIED": (0.02, 0.30, 0.08, 1.0), "OSM_REAL": (0.45, 0.85, 0.30, 1.0),
              "SAT_GHSL_DSM": (0.10, 0.35, 0.95, 1.0), "URBAN_EST": (1.0, 0.50, 0.05, 1.0),
              "DEFAULT_6M": (0.5, 0.5, 0.5, 1.0), "MANUAL": (0.5, 0.5, 0.5, 1.0),
              "ML_HEIGHT": (0.10, 0.80, 0.90, 1.0), "VLM_VERIFIED": (0.15, 0.75, 0.45, 1.0)}
LEGEND = ("USER_VERIFIED", "OSM_REAL", "SAT_GHSL_DSM", "URBAN_EST", "DEFAULT_6M", "ML_HEIGHT", "VLM_VERIFIED")

# building / road material slots (material_index)
BLD_MATS = ("D5_Wall_Plaster", "D5_Wall_Brick", "D5_Roof_Tiles", "D5_Roof_Concrete", "D5_Window_Glass",
            "D5_Window_Frame", "D5_Balcony", "D5_Shopfront_Glass", "D5_Balcony_Rail", "D5_Roof_Metal")
M_PLASTER, M_BRICK, M_TILES, M_CONC, M_GLASS, M_FRAME, M_BALC, M_SHOP, M_RAIL, M_METAL = range(10)
TWIN_SRC = ("STREET_VLM", "USER_VLM")
MAX_TWIN_DETAIL, MAX_FACADE_MATS = 300, 48
FACADE_ROUGH = {"stucco": 0.90, "brick": 0.85, "stone": 0.80, "concrete": 0.92, "glass": 0.06}
ROAD_MATS = ("D5_Asphalt", "D5_Road_Markings", "D5_Sidewalk", "D5_BikeLane", "D5_Median_Grass")
ROAD_IDX = {"asphalt": 0, "marking": 1, "crosswalk": 1, "sidewalk": 2, "bike": 3, "median": 4, "park": 0, "curb": 1}
ROOF_MAP = {"gabled": "gabled", "gambrel": "gabled", "mansard": "hipped", "saltbox": "gabled", "skillion": "skillion", "hipped": "hipped",
            "half-hipped": "hipped", "pyramidal": "pyramidal", "dome": "pyramidal", "flat": "flat"}

_state = {"auto": False, "last_ts": 0.0, "last_mtime": 0.0, "importing": False,
          "lat": DEFAULT_LAT, "lon": DEFAULT_LON, "warn": "", "labels": 0, "zfn": None, "terrain": False, "bvh": None}

# ----------------------------------------------------------------- TR | EN
_T = {
    "live": ("Canlı Köprü", "Live Bridge"), "import": ("QGIS'ten Al", "Import from QGIS"),
    "auto": ("Otomatik Senkron", "Auto-Sync (Live Watch)"), "clear": ("Tüm QGIS Katmanlarını Sil", "Clear All QGIS Layers"),
    "sun": ("Güneş ve Gölge Analizi", "Sun & Shadow Study"), "hour": ("Saat", "Hour"), "minute": ("Dakika", "Minute"),
    "alt": ("Yükseklik", "Elevation"), "az": ("Yön", "Azimuth"), "summer": ("21 Haz (Yaz)", "21 Jun (Summer)"),
    "equinox": ("21 Eyl (Ekinoks)", "21 Sep (Equinox)"), "winter": ("21 Ara (Kış)", "21 Dec (Winter)"),
    "golden": ("Altın Saat", "Golden Hour"), "maket": ("Mimari Maket ve Render", "Architectural Maket & Render"),
    "floors": ("Kat Çizgileri (3m)", "Toggle Floor Lines (3m)"), "clay": ("Stüdyo Kil Render Kur", "Setup Studio Clay Render"),
    "d5": ("D5 Studio", "D5 Studio"), "facades": ("Cephe: Pencere + Balkon", "Facades: Windows + Balconies"),
    "labels": ("Etiketleri Göster", "Show Labels"), "glb": ("D5 Hazır .glb Dışa Aktar", "Export D5 Ready .glb"),
    "lang": ("Dil", "Language"), "reimport": ("Cephe ayarı için tekrar içe aktarın.", "Re-import to apply facade changes."),
    "skip": ("Cephe atlandı (>300 bina)", "Facades skipped (>300 buildings)"),
    "nofile": ("Henüz köprü dosyası yok. Önce QGIS'ten gönderin.", "No bridge file yet. Send a layer from QGIS first."),
    "impfail": ("İçe aktarma başarısız: %s", "Import failed: %s"),
    "nothing": ("Dışa aktarılacak bir şey yok. Önce QGIS'ten alın.", "Nothing to export. Import from QGIS first."),
    "glbfail": ("GLB dışa aktarma başarısız: %s", "GLB export failed: %s"),
    "verify": ("Kaynak Renklerini Doğrula", "Verify Source Colors"),
    "leg0": ("Koyu yeşil: USER_VERIFIED (elle doğrulandı)", "Dark green: USER_VERIFIED (edited by you)"),
    "leg1": ("Açık yeşil: OSM_REAL (OSM yükseklik/kat)", "Light green: OSM_REAL (OSM height/levels)"),
    "leg2": ("Mavi: SAT_GHSL_DSM (DSM/GHSL rasteri)", "Blue: SAT_GHSL_DSM (DSM/GHSL raster)"),
    "leg3": ("Turuncu: URBAN_EST (kentsel tahmin)", "Orange: URBAN_EST (urban estimate)"),
    "leg5": ("Camgöbeği: ML_HEIGHT (Overture/Microsoft ML yüksekliği)", "Cyan: ML_HEIGHT (Overture/Microsoft ML height)"),
    "leg6": ("Yeşil-turkuaz: VLM_VERIFIED (sokak fotoğrafı + AI, çapraz doğrulandı)", "Teal: VLM_VERIFIED (street photo + AI, cross-checked)"),
    "leg4": ("Gri: DEFAULT_6M / MANUAL", "Grey: DEFAULT_6M / MANUAL"),
    "glbok": ("GLB kaydedildi (%d nesne): %s", "GLB saved (%d objects): %s"),
}


def tr(key):
    sc = getattr(bpy.context, "scene", None)
    en = getattr(sc, "sp_lang", "TR") == "EN"
    return _T[key][1 if en else 0]


# ----------------------------------------------------------------- helpers
def _read_json():
    with open(BRIDGE_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


def _collection():
    coll = bpy.data.collections.get(COLL)
    if coll is None:
        coll = bpy.data.collections.new(COLL)
        bpy.context.scene.collection.children.link(coll)
    return coll


def _remove_objects(tag):
    for ob in [o for o in bpy.data.objects if o.get("sp_layer") == tag]:
        data = ob.data
        bpy.data.objects.remove(ob, do_unlink=True)
        if data is not None and data.users == 0 and data.name not in TPLS:
            (bpy.data.meshes if isinstance(data, bpy.types.Mesh) else bpy.data.curves).remove(data)


def _node(nt, node_type, idname):
    """Find a node by .type (locale independent); create it if missing."""
    return next((n for n in nt.nodes if n.type == node_type), None) or nt.nodes.new(idname)


def _bsdf(nt):
    return _node(nt, 'BSDF_PRINCIPLED', 'ShaderNodeBsdfPrincipled')


def _material(name, color, rough=0.8):
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name)
        mat.use_nodes = True
        bsdf = _bsdf(mat.node_tree)
        bsdf.inputs["Base Color"].default_value = color
        bsdf.inputs["Roughness"].default_value = rough
        mat.diffuse_color = color
    return mat


# ------------------------------------------------------- D5 procedural PBR
# name: (colour A, colour B, noise scale, roughness, metallic, bump strength)
_SIMPLE = {
    "D5_Wall_Plaster": ((0.66, 0.62, 0.54), (0.50, 0.46, 0.39), 25.0, 0.90, 0.0, 0.15),
    "D5_Balcony": ((0.62, 0.62, 0.60), (0.50, 0.50, 0.48), 40.0, 0.85, 0.0, 0.20),
    "D5_Roof_Concrete": ((0.36, 0.36, 0.38), (0.27, 0.27, 0.29), 30.0, 0.90, 0.0, 0.25),  # darker than the plaster: roofs read from above
    "D5_Asphalt": ((0.05, 0.05, 0.055), (0.11, 0.11, 0.12), 60.0, 0.85, 0.0, 0.30),
    "D5_BikeLane": ((0.55, 0.14, 0.10), (0.45, 0.10, 0.08), 50.0, 0.80, 0.0, 0.10),
    "D5_Median_Grass": ((0.12, 0.32, 0.08), (0.20, 0.42, 0.12), 80.0, 1.00, 0.0, 0.40),
    "D5_Window_Frame": ((0.08, 0.08, 0.09), (0.14, 0.14, 0.15), 20.0, 0.40, 0.6, 0.0),
    "D5_Street_Metal": ((0.12, 0.13, 0.14), (0.20, 0.20, 0.22), 30.0, 0.35, 0.9, 0.05),
}
# name: (brick, brick2, mortar, brick width, row height, vertical-wall mapping)
_BRICK = {
    "D5_Wall_Brick": ((0.55, 0.25, 0.18), (0.45, 0.20, 0.14), (0.75, 0.72, 0.68), 0.25, 0.09, True),
    "D5_Roof_Tiles": ((0.58, 0.22, 0.12), (0.46, 0.16, 0.09), (0.20, 0.10, 0.07), 0.30, 0.35, False),
    "D5_Sidewalk": ((0.58, 0.58, 0.56), (0.50, 0.50, 0.48), (0.30, 0.30, 0.30), 0.60, 0.30, False),
}


def _link(nt, v, sock):
    if isinstance(v, bpy.types.NodeSocket):
        nt.links.new(v, sock)
    else:
        sock.default_value = v


def _mix(nt, fac, a, b):
    m = nt.nodes.new("ShaderNodeMix")
    m.data_type = 'RGBA'
    _link(nt, fac, m.inputs[0])
    _link(nt, a, m.inputs[6])
    _link(nt, b, m.inputs[7])
    return m  # outputs[2] = colour result


def _bump(nt, bsdf, height, strength):
    bn = nt.nodes.new("ShaderNodeBump")
    bn.inputs["Strength"].default_value = strength
    nt.links.new(height, bn.inputs["Height"])
    nt.links.new(bn.outputs["Normal"], bsdf.inputs["Normal"])


def _add_verify(nt, bsdf):
    """SP_BASE -> Mix(fac = SP_VERIFY 0/1, B = SP_SourceColor attribute) -> Base Color. Off = pure PBR."""
    base = nt.nodes.get("SP_BASE")
    at = nt.nodes.new("ShaderNodeAttribute")
    at.attribute_type, at.attribute_name, at.name = 'GEOMETRY', "SP_SourceColor", "SP_VER_ATTR"
    val = nt.nodes.new("ShaderNodeValue")
    val.name = "SP_VERIFY"
    val.outputs[0].default_value = 0.0
    mix = _mix(nt, val.outputs[0], base.outputs[2], at.outputs["Color"])
    mix.name = "SP_VER_MIX"
    nt.links.new(mix.outputs[2], bsdf.inputs["Base Color"])


def _apply_verify(on):
    for mat in bpy.data.materials:
        if mat.use_nodes and mat.node_tree is not None:
            n = mat.node_tree.nodes.get("SP_VERIFY")
            if n is not None and n.type == 'VALUE':
                n.outputs[0].default_value = 1.0 if on else 0.0


def _pbr(name):
    """Procedural D5_* material (created once, found by node type, no image textures)."""
    mat = bpy.data.materials.get(name)
    if mat is not None:
        return mat
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    b = _bsdf(nt)
    obj = nt.nodes.new("ShaderNodeTexCoord").outputs["Object"]
    col = (0.5, 0.5, 0.5)
    if name in _SIMPLE:
        ca, cb, sc, rough, met, bump = _SIMPLE[name]
        col = ca
        noise = nt.nodes.new("ShaderNodeTexNoise")
        noise.inputs["Scale"].default_value, noise.inputs["Detail"].default_value = sc, 6.0
        nt.links.new(obj, noise.inputs["Vector"])
        base = _mix(nt, noise.outputs["Fac"], ca + (1.0,), cb + (1.0,))
        base.name = "SP_BASE"
        nt.links.new(base.outputs[2], b.inputs["Base Color"])
        b.inputs["Roughness"].default_value, b.inputs["Metallic"].default_value = rough, met
        if bump:
            _bump(nt, b, noise.outputs["Fac"], bump)
    elif name in _BRICK:
        c1, c2, cm, bw, rh, vertical = _BRICK[name]
        col = c1
        vec = obj
        if vertical:  # horizontal run along the wall (x+y), height = z: bricks lie flat on any wall direction
            sep = nt.nodes.new("ShaderNodeSeparateXYZ")
            nt.links.new(obj, sep.inputs["Vector"])
            add = nt.nodes.new("ShaderNodeMath")
            add.operation = 'ADD'
            nt.links.new(sep.outputs["X"], add.inputs[0])
            nt.links.new(sep.outputs["Y"], add.inputs[1])
            comb = nt.nodes.new("ShaderNodeCombineXYZ")
            nt.links.new(add.outputs[0], comb.inputs["X"])
            nt.links.new(sep.outputs["Z"], comb.inputs["Y"])
            vec = comb.outputs["Vector"]
        br = nt.nodes.new("ShaderNodeTexBrick")
        for k, v in (("Color1", c1 + (1.0,)), ("Color2", c2 + (1.0,)), ("Mortar", cm + (1.0,)), ("Scale", 1.0),
                     ("Mortar Size", 0.012), ("Brick Width", bw), ("Row Height", rh)):
            br.inputs[k].default_value = v
        nt.links.new(vec, br.inputs["Vector"])
        base = _mix(nt, 0.0, br.outputs["Color"], br.outputs["Color"])
        base.name = "SP_BASE"
        nt.links.new(base.outputs[2], b.inputs["Base Color"])
        b.inputs["Roughness"].default_value = 0.85
        _bump(nt, b, br.outputs["Fac"], 0.3)
    elif name == "D5_Window_Glass":
        col = (0.04, 0.07, 0.09)
        b.inputs["Base Color"].default_value = col + (1.0,)
        b.inputs["Metallic"].default_value, b.inputs["Roughness"].default_value = 0.2, 0.04
        b.inputs["IOR"].default_value = 1.52
        for tn in ("Transmission Weight", "Transmission"):  # 4.x+ name / legacy name
            if tn in b.inputs:
                b.inputs[tn].default_value = 0.25
                break
    elif name == "D5_Shopfront_Glass":
        col = (0.05, 0.09, 0.11)
        b.inputs["Base Color"].default_value = col + (1.0,)
        b.inputs["Metallic"].default_value, b.inputs["Roughness"].default_value = 0.1, 0.03
        for tn in ("Transmission Weight", "Transmission"):
            if tn in b.inputs:
                b.inputs[tn].default_value = 0.4
                break
    elif name in ("D5_Balcony_Rail", "D5_Roof_Metal"):
        col = (0.10, 0.11, 0.12) if name == "D5_Balcony_Rail" else (0.42, 0.44, 0.46)
        b.inputs["Base Color"].default_value = col + (1.0,)
        b.inputs["Metallic"].default_value, b.inputs["Roughness"].default_value = 0.85, 0.35
    elif name == "D5_Road_Markings":
        col = (0.90, 0.90, 0.88)
        b.inputs["Base Color"].default_value = col + (1.0,)
        b.inputs["Roughness"].default_value = 0.6
    elif name == "D5_Water":
        col = (0.02, 0.14, 0.22)
        b.inputs["Base Color"].default_value = col + (1.0,)
        b.inputs["Roughness"].default_value, b.inputs["IOR"].default_value = 0.04, 1.33
        noise = nt.nodes.new("ShaderNodeTexNoise")
        noise.inputs["Scale"].default_value = 0.6
        nt.links.new(obj, noise.inputs["Vector"])
        _bump(nt, b, noise.outputs["Fac"], 0.08)
    if name in VERIFY_MATS:
        _add_verify(nt, b)
    mat.diffuse_color = col + (1.0,)
    return mat


def _pip(x, y, ring):
    """Pure-Python ray-casting point-in-polygon."""
    inside, n, j = False, len(ring), len(ring) - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _clean_ring(ring):
    out = []
    for x, y in ring:
        if not out or abs(x - out[-1][0]) > 1e-6 or abs(y - out[-1][1]) > 1e-6:
            out.append((x, y))
    if len(out) > 1 and abs(out[0][0] - out[-1][0]) < 1e-6 and abs(out[0][1] - out[-1][1]) < 1e-6:
        out.pop()
    return out


def _area(ring):
    return 0.5 * sum(ring[i][0] * ring[(i + 1) % len(ring)][1] - ring[(i + 1) % len(ring)][0] * ring[i][1]
                     for i in range(len(ring)))


def _simplify_ring(ring, tol=0.12):
    """Maquette clean-up: Douglas-Peucker on a closed ring (drops collinear/jitter vertices <= tol m); keeps >= 3 points
    and falls back to the original if the area would change by more than 3 %."""
    n = len(ring)
    if n <= 3:
        return ring
    cx, cy = sum(p[0] for p in ring) / n, sum(p[1] for p in ring) / n
    i0 = max(range(n), key=lambda i: math.hypot(ring[i][0] - cx, ring[i][1] - cy))  # farthest vertex = a real corner
    pts = ring[i0:] + ring[:i0] + [ring[i0]]

    def dp(a, b):
        best, bi = 0.0, -1
        for i in range(a + 1, b):
            d = _seg_dist(pts[i][0], pts[i][1], pts[a], pts[b])
            if d > best:
                best, bi = d, i
        return dp(a, bi)[:-1] + dp(bi, b) if best > tol else [pts[a], pts[b]]
    out = dp(0, len(pts) - 1)[:-1]
    if len(out) < 3:
        return ring
    a0 = abs(_area(ring))
    return out if a0 == 0 or abs(abs(_area(out)) - a0) <= 0.03 * a0 else ring


def _terrain_bvh():
    """BVHTree of SP_Terrain (independent ray-cast cross-check of the analytic sampler) -> z(x, y) or None."""
    ob = bpy.data.objects.get("SP_Terrain")
    if ob is None or not ob.data.polygons:
        return None
    from mathutils.bvhtree import BVHTree
    bpy.context.view_layer.update()
    tree = BVHTree.FromObject(ob, bpy.context.evaluated_depsgraph_get())
    mw, inv = ob.matrix_world, ob.matrix_world.inverted()
    o_dir = inv.to_3x3() @ Vector((0.0, 0.0, -1.0))

    def z(x, y):
        hit = tree.ray_cast(inv @ Vector((x, y, 20000.0)), o_dir)
        return (mw @ hit[0]).z if hit[0] is not None else None
    return z


def _footprint_range(ring):
    """(min, max) terrain height under a footprint: analytic exact extremes + BVH ray-cast lattice/corners (max of both)."""
    zs = _footprint_zs(_state["zfn"], ring)
    zb = _state.get("bvh")
    if zb is not None:
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        st = max(2.0, math.sqrt((max(xs) - min(xs)) * (max(ys) - min(ys)) / 150.0))
        pts = list(ring)
        y = min(ys) + st / 2
        while y < max(ys):
            x = min(xs) + st / 2
            while x < max(xs):
                if _pip(x, y, ring):
                    pts.append((x, y))
                x += st
            y += st
        zs += [z for z in (zb(x, y) for x, y in pts) if z is not None]
    return min(zs), max(zs)


def _footprint_zs(zfn, ring):
    """EXACT terrain extremes under a footprint. The terrain is piecewise linear, so max/min over the polygon sit at
    ring vertices, ring x terrain-triangle edges (grid lines + diagonals) or interior grid nodes: probe exactly those."""
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    pts = list(ring) + [(sum(xs) / len(xs), sum(ys) / len(ys))]
    g = getattr(zfn, "grid", None)
    if g is None:
        return [zfn(x, y) for x, y in pts]
    x0, y0, dx, dy = g
    fams = (lambda p: (p[0] - x0) / dx, lambda p: (p[1] - y0) / dy, lambda p: (p[0] - x0) / dx - (p[1] - y0) / dy)
    n = len(ring)
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        for fam in fams:
            c0, c1 = fam(a), fam(b)
            if c0 == c1:
                continue
            for k in range(math.ceil(min(c0, c1)), math.floor(max(c0, c1)) + 1):
                t = (k - c0) / (c1 - c0)
                pts.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    i0, i1 = math.ceil((min(xs) - x0) / dx), math.floor((max(xs) - x0) / dx)
    j0, j1 = math.ceil((min(ys) - y0) / dy), math.floor((max(ys) - y0) / dy)
    if (i1 - i0 + 1) * (j1 - j0 + 1) <= 40000:
        pts += [(x0 + i * dx, y0 + j * dy) for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)
                if _pip(x0 + i * dx, y0 + j * dy, ring)]
    return [zfn(x, y) for x, y in pts]


def _norm_rings(rings):
    """Cleaned rings, outer CCW, holes CW (so (dy,-dx) of every edge points away from the solid)."""
    out = []
    for i, r in enumerate((_clean_ring(r) for r in rings)):
        if len(r) < 3:
            continue
        r = _simplify_ring(r)
        if (_area(r) > 0) != (i == 0):
            r = r[::-1]
        out.append(r)
    return out


# -------------------------------------------------------------------- roofs
def _roof_faces(bm, loop, ztop, shape, rh, mat):
    """Roof from the top boundary loop (vertex list, any orientation). Ridge placed on the OBB long axis."""
    pts = [(v.co.x, v.co.y) for v in loop]
    if _area(pts) < 0:
        loop, pts = loop[::-1], pts[::-1]
    n = len(pts)
    i0 = max(range(n), key=lambda i: math.hypot(pts[(i + 1) % n][0] - pts[i][0], pts[(i + 1) % n][1] - pts[i][1]))
    ex, ey = pts[(i0 + 1) % n][0] - pts[i0][0], pts[(i0 + 1) % n][1] - pts[i0][1]
    ln = math.hypot(ex, ey) or 1.0
    ux, uy = ex / ln, ey / ln
    us = [x * ux + y * uy for x, y in pts]
    vs = [-x * uy + y * ux for x, y in pts]
    umin, umax, vmid = min(us), max(us), (min(vs) + max(vs)) / 2.0
    hw = (max(vs) - min(vs)) / 2.0
    cx, cy = sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n
    lo, hi = (umin + hw, umax - hw) if shape == "hipped" else (umin, umax)
    if lo > hi:
        lo = hi = (umin + umax) / 2.0
    if shape == "skillion":  # one sloped plane, high side = +v edge; wall wedges close the sides
        vmin, vmax = min(vs), max(vs)
        top = [bm.verts.new((pts[i][0], pts[i][1], ztop + rh * (vs[i] - vmin) / ((vmax - vmin) or 1.0))) for i in range(n)]
        for i in range(n):
            j = (i + 1) % n
            for quad in ((loop[i], loop[j], top[j], top[i]),):
                try:
                    bm.faces.new(quad).material_index = mat
                except ValueError:
                    pass
        try:
            bm.faces.new(top).material_index = mat
        except ValueError:
            pass
        return
    cache = {}

    def ridge(i):
        if shape == "pyramidal":
            x, y = cx, cy
        else:
            u = min(max(us[i], lo), hi)
            x, y = u * ux - vmid * uy, u * uy + vmid * ux
        key = (round(x, 3), round(y, 3))
        if key not in cache:
            cache[key] = bm.verts.new((x, y, ztop + rh))
        return cache[key]

    for i in range(n):
        a, b, ra, rb = loop[i], loop[(i + 1) % n], ridge(i), ridge((i + 1) % n)
        for tri in ((a, b, rb), (a, rb, ra)) if ra is not rb else ((a, b, ra),):
            try:
                bm.faces.new(tri).material_index = mat
            except ValueError:
                pass


def _split_on_terrain(bm, zfn):
    """Bisect the flat mesh along the terrain grid lines and diagonals (the exact edges of SP_Terrain's triangles), so every
    resulting face sits inside a single terrain triangle and a per-vertex terrain(x, y) + offset matches the surface
    EXACTLY (no chord can cut through a ridge). Falls back to edge subdivision without a grid or for huge polygons."""
    g = getattr(zfn, "grid", None)
    xs, ys = [v.co.x for v in bm.verts], [v.co.y for v in bm.verts]
    planes = []
    if g is not None:
        x0, y0, dx, dy = g
        us, vs = [(x - x0) / dx for x in xs], [(y - y0) / dy for y in ys]
        ws = [(x - x0) / dx - (y - y0) / dy for x, y in zip(xs, ys)]
        for k in range(math.floor(min(us)) + 1, math.ceil(max(us))):
            planes.append(((x0 + k * dx, 0.0, 0.0), (1.0, 0.0, 0.0)))
        for k in range(math.floor(min(vs)) + 1, math.ceil(max(vs))):
            planes.append(((0.0, y0 + k * dy, 0.0), (0.0, 1.0, 0.0)))
        n = Vector((1.0 / dx, -1.0 / dy, 0.0)).normalized()
        for k in range(math.floor(min(ws)) + 1, math.ceil(max(ws))):
            planes.append(((x0 + k * dx, y0, 0.0), (n.x, n.y, 0.0)))
    if g is None or len(planes) > 1200:
        for _ in range(12):
            long_e = [e for e in bm.edges if e.calc_length() > FOLLOW_STEP]
            if not long_e:
                break
            bmesh.ops.subdivide_edges(bm, edges=long_e, cuts=1, use_grid_fill=True)
            bmesh.ops.triangulate(bm, faces=list(bm.faces))
        return
    for co, no in planes:
        bmesh.ops.bisect_plane(bm, geom=list(bm.verts) + list(bm.edges) + list(bm.faces), dist=1e-5,
                               plane_co=Vector(co), plane_no=Vector(no))
    bmesh.ops.triangulate(bm, faces=list(bm.faces))


def _is_convex(ring):
    n, sign = len(ring), 0
    for i in range(n):
        a, b, c = ring[i], ring[(i + 1) % n], ring[(i + 2) % n]
        cr = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
        if abs(cr) < 1e-9:
            continue
        if sign and (cr > 0) != (sign > 0):
            return False
        sign = 1 if cr > 0 else -1
    return True


def _seg_gap(a, b, c, d):
    """Distance between two segments (0 when they cross)."""
    def cr(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    if cr(a, b, c) * cr(a, b, d) < 0 and cr(c, d, a) * cr(c, d, b) < 0:
        return 0.0
    return min(_seg_dist(a[0], a[1], c, d), _seg_dist(b[0], b[1], c, d), _seg_dist(c[0], c[1], a, b), _seg_dist(d[0], d[1], a, b))


def _terrace_ok(ring, t):
    """Parapet inset is only safe when no two non-adjacent edges are closer than 2t (thin arms of L/U footprints would
    make the inset ring self-intersect). Convex rings are decided by the bbox rule at the call site."""
    n = len(ring)
    for i in range(n):
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            if _seg_gap(ring[i], ring[(i + 1) % n], ring[j], ring[(j + 1) % n]) < 2.0 * t + 0.05:
                return False
    return True


def _build_poly(bm_main, rings, z0, total_h, ground_z=None, mat=0, roof=None, zfn=None, z_off=0.0, drape=None):
    """Isolated bmesh: triangle_fill -> drop courtyard triangles -> dissolve -> extrude (+roof) -> into bm_main.
    roof = (shape, roof_height, roof_material) or None (flat top gets the roof material too)."""
    rings = [r for r in (_clean_ring(r) for r in rings) if len(r) >= 3]
    if not rings:
        return
    concave = len(rings[0]) > 3 and not _is_convex(rings[0])
    if roof is not None and concave and roof[0] in ("gabled", "hipped"):
        # the ridge/hip fan assumes a convex footprint: across an L/U re-entrant corner it tears and spills. Clean flat
        # roof at the ridge level instead (same overall height), never a distorted pitched one.
        total_h += roof[1]
        roof = ("flat", 0.0, M_CONC)
    bm = bmesh.new()
    try:
        edges = []
        for ring in rings:
            vs = [bm.verts.new((x, y, 0.0)) for x, y in ring]
            for i in range(len(vs)):
                try:
                    edges.append(bm.edges.new((vs[i], vs[(i + 1) % len(vs)])))
                except ValueError:
                    pass
        faces = []
        try:
            res = bmesh.ops.triangle_fill(bm, use_beauty=True, use_dissolve=False, edges=edges)
            faces = [g for g in res["geom"] if isinstance(g, bmesh.types.BMFace)]
        except Exception:
            faces = []
        if not faces and len(rings) == 1:
            try:
                faces = [bm.faces.new(bm.verts)]
            except ValueError:
                return
        if not faces:
            return
        holes = rings[1:]
        bad = []
        for f in faces:
            c = f.calc_center_median()
            if not _pip(c.x, c.y, rings[0]) or any(_pip(c.x, c.y, h) for h in holes):
                bad.append(f)
        if bad:
            bmesh.ops.delete(bm, geom=bad, context='FACES')
        if not bm.faces:
            return
        bmesh.ops.dissolve_limit(bm, angle_limit=0.01745, verts=bm.verts, edges=bm.edges)
        if zfn is not None:  # drape: cut along EVERY terrain triangle edge, then each piece lies in ONE terrain plane
            bmesh.ops.triangulate(bm, faces=list(bm.faces))
            _split_on_terrain(bm, zfn)
            for v in bm.verts:
                v.co.z = zfn(v.co.x, v.co.y) + z_off
            ext = bmesh.ops.extrude_face_region(bm, geom=list(bm.faces))
            bmesh.ops.translate(bm, vec=Vector((0.0, 0.0, -total_h)),
                                verts=[g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)])
            for f in bm.faces:
                f.material_index = mat
            bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
            rel = bm_main.verts.layers.float.get("sp_rel_z") or bm_main.verts.layers.float.new("sp_rel_z")
            vmap = {}
            for v in bm.verts:
                nv = bm_main.verts.new(v.co)
                nv[rel] = 0.0
                vmap[v] = nv
            for f in bm.faces:
                try:
                    bm_main.faces.new([vmap[v] for v in f.verts]).material_index = f.material_index
                except ValueError:
                    pass
            return
        if drape is not None:  # building: ONE mass, walls start exactly on the terrain (no plinth, nothing underground)
            bmesh.ops.triangulate(bm, faces=list(bm.faces))
            _split_on_terrain(bm, drape)
            for v in bm.verts:
                v.co.z = drape(v.co.x, v.co.y)
            ext = bmesh.ops.extrude_face_region(bm, geom=list(bm.faces))
            new_v = {g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)}
            for v in new_v:
                v.co.z = z0 + total_h  # roof level = highest terrain + real height
            floor = [f for f in bm.faces if not any(v in new_v for v in f.verts)]
            if floor:  # open bottom: a floor coplanar with the terrain would z-fight with it
                bmesh.ops.delete(bm, geom=floor, context='FACES_ONLY')
            roofs = [f for f in bm.faces if all(v in new_v for v in f.verts)]
            if len(roofs) > 1:
                bmesh.ops.dissolve_faces(bm, faces=roofs, use_verts=True)
        else:
            for v in bm.verts:
                v.co.z = z0
            ext = bmesh.ops.extrude_face_region(bm, geom=list(bm.faces))
            up = Vector((0.0, 0.0, total_h))
            bmesh.ops.translate(bm, vec=up, verts=[g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)])
        shape, rh, rmat = roof if roof else ("flat", 0.0, mat)
        ztop = z0 + total_h
        top = [f for f in bm.faces if all(abs(v.co.z - ztop) < 1e-3 for v in f.verts)] if total_h > 0 else []
        for f in bm.faces:
            f.material_index = mat
        for f in top:
            f.material_index = rmat
        if shape != "flat" and rh > 0.2 and len(rings) == 1 and len(top) == 1:
            _roof_faces(bm, list(top[0].verts), ztop, shape, rh, rmat)
            bmesh.ops.delete(bm, geom=top, context='FACES_ONLY')
        elif roof is not None and shape == "flat" and total_h > 0 and len(rings) == 1 and len(top) == 1:  # buildings only
            xs, ys = [p[0] for p in rings[0]], [p[1] for p in rings[0]]
            if (min(max(xs) - min(xs), max(ys) - min(ys)) > 3 * PARAPET_T + 1.0
                    and (not concave or _terrace_ok(rings[0], PARAPET_T))):  # real terrace: rim wall + sunken floor
                top[0].normal_update()  # sink the floor against the face's own normal (orientation not guaranteed)
                bmesh.ops.inset_region(bm, faces=top, thickness=PARAPET_T, depth=-PARAPET_H if top[0].normal.z > 0 else PARAPET_H, use_even_offset=True,
                                       use_boundary=True)
        bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
        rel = bm_main.verts.layers.float.get("sp_rel_z") or bm_main.verts.layers.float.new("sp_rel_z")
        gz = z0 if ground_z is None else ground_z
        vmap = {}
        for v in bm.verts:
            nv = bm_main.verts.new(v.co)
            nv[rel] = v.co.z - gz
            vmap[v] = nv
        for f in bm.faces:
            try:
                bm_main.faces.new([vmap[v] for v in f.verts]).material_index = f.material_index
            except ValueError:
                pass
    finally:
        bm.free()


# ------------------------------------------------------------------ facades
def _seg_dist(px, py, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    d2 = dx * dx + dy * dy
    t = 0.0 if d2 == 0 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / d2))
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _party_edges(all_rings):
    """Per building: set of (ring, edge) shared with another building (party walls: no windows/balconies)."""
    cell, grid = 20.0, {}
    for fi, rings in enumerate(all_rings):
        for ring in rings:
            for ei, a in enumerate(ring):
                b = ring[(ei + 1) % len(ring)]
                for cx in range(int((min(a[0], b[0]) - 0.5) // cell), int((max(a[0], b[0]) + 0.5) // cell) + 1):
                    for cy in range(int((min(a[1], b[1]) - 0.5) // cell), int((max(a[1], b[1]) + 0.5) // cell) + 1):
                        grid.setdefault((cx, cy), []).append((fi, a, b))
    out = []
    for fi, rings in enumerate(all_rings):
        shared = set()
        for ri, ring in enumerate(rings):
            for ei, a in enumerate(ring):
                b = ring[(ei + 1) % len(ring)]
                hits = 0
                for t in (0.2, 0.5, 0.8):
                    px, py = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
                    if any(fj != fi and _seg_dist(px, py, c, d) < 0.35
                           for fj, c, d in grid.get((int(px // cell), int(py // cell)), ())):
                        hits += 1
                if hits >= 2:
                    shared.add((ri, ei))
        out.append(shared)
    return out


def _wquad(bm, cx, cy, ux, uy, nx, ny, w, z, h, off, mat):
    px, py, hw = cx + nx * off, cy + ny * off, w / 2.0
    vs = [bm.verts.new((px - ux * hw, py - uy * hw, z)), bm.verts.new((px + ux * hw, py + uy * hw, z)),
          bm.verts.new((px + ux * hw, py + uy * hw, z + h)), bm.verts.new((px - ux * hw, py - uy * hw, z + h))]
    try:
        bm.faces.new(vs).material_index = mat
    except ValueError:
        pass


def _facade(bm, rings, gz, wall_h, shared):
    """Windows (0.45 m corner inset, glass over frame) per floor on free edges; 1.2 m balconies on free edges >= 5 m."""
    nf = max(1, min(12, int(wall_h // 3.0)))
    for ri, ring in enumerate(rings):
        for ei, (x0, y0) in enumerate(ring):
            x1, y1 = ring[(ei + 1) % len(ring)]
            dx, dy = x1 - x0, y1 - y0
            L = math.hypot(dx, dy)
            if L < 1.9 or (ri, ei) in shared:
                continue
            ux, uy = dx / L, dy / L
            nx, ny = uy, -ux  # outward
            usable = L - 0.9
            nm = max(1, int(usable // 3.0))
            ml = usable / nm
            ww = min(1.5, ml * 0.55)
            for k in range(nf):
                zb = gz + k * 3.0 + 0.9
                if zb + 1.5 > gz + wall_h - 0.1:
                    break
                for m in range(nm):
                    t = 0.45 + (m + 0.5) * ml
                    cx, cy = x0 + ux * t, y0 + uy * t
                    _wquad(bm, cx, cy, ux, uy, nx, ny, ww + 0.14, zb - 0.05, 1.5, 0.02, M_FRAME)
                    _wquad(bm, cx, cy, ux, uy, nx, ny, ww, zb, 1.4, 0.045, M_GLASS)
            if L >= 5.0:  # discrete ~3 m balconies, ~3 m spacing, never on the ground floor
                nb, bl = max(1, int((L - 1.0) // 3.0)), min(3.0, L - 2.0)
                for k in range(1, nf):
                    for j in range(nb):
                        t = L * (j + 0.5) / nb
                        mid = (x0 + ux * t + nx * 0.6, y0 + uy * t + ny * 0.6, gz + k * 3.0 - 0.06)
                        mtx = (Matrix.Translation(mid) @ Matrix.Rotation(math.atan2(uy, ux), 4, 'Z')
                               @ Matrix.Diagonal((bl, 1.2, 0.12, 1.0)))
                        res = bmesh.ops.create_cube(bm, size=1.0, matrix=mtx)
                        for f in {f for v in res["verts"] for f in v.link_faces}:
                            f.material_index = M_BALC


def _lin(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _facade_mat(kind, hexcol):
    """D5-compatible PBR bucket D5_Facade_<Kind>_<RRGGBB>: colours quantised (8 levels/channel); at most 48 distinct
    facade materials per import - beyond that the nearest existing bucket is reused."""
    try:
        rgb = [int(hexcol[i:i + 2], 16) for i in (1, 3, 5)]
    except (TypeError, ValueError):
        rgb = [200, 190, 170]
    q = [min(255, int(round(c / 36.0)) * 36) for c in rgb]
    reg = _state.setdefault("fmats", {})
    key = (kind, tuple(q))
    if key not in reg and len(reg) >= MAX_FACADE_MATS:
        key = min(reg, key=lambda k: (k[0] != kind, sum((a - b) ** 2 for a, b in zip(k[1], q))))
    name = "D5_Facade_%s_%02X%02X%02X" % ((key[0].capitalize(),) + tuple(key[1]))
    if key not in reg:
        reg[key] = name
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = _material(name, tuple(_lin(c) for c in key[1]) + (1.0,), FACADE_ROUGH.get(key[0], 0.9))
        if key[0] == "glass":
            _bsdf(mat.node_tree).inputs["Metallic"].default_value = 0.3
    return mat


def _slot(slots, mat):
    for i, m in enumerate(slots):
        if m is mat:
            return i
    slots.append(mat)
    return len(slots) - 1


def _edge_free(segs, a, b):
    """QGIS-verified balcony-free edge (outside neighbours and road asphalt); None = fixture without that info."""
    if segs is None:
        return True
    mx, my = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0
    return any(_seg_dist(mx, my, (g[0], g[1]), (g[2], g[3])) < 0.2 for g in segs)


def _cube(bm, c, scale, rot, mat):
    mtx = Matrix.Translation(c) @ Matrix.Rotation(rot, 4, 'Z') @ Matrix.Diagonal((scale[0], scale[1], scale[2], 1.0))
    for fc in {fc for v in bmesh.ops.create_cube(bm, size=1.0, matrix=mtx)["verts"] for fc in v.link_faces}:
        fc.material_index = mat


def _twin_facade(bm, rings, bz, wall_h, f, shared):
    """Real-photo parameters (v5.0): floors, window columns/style, shopfront ground floor, balcony type. Windows only on
    free outer edges >= 1.9 m (party walls skipped); protruding balconies additionally need the QGIS free_segs flag."""
    nf = max(1, min(40, int(f.get("floors_vlm") or 1)))
    fh = max(2.4, min(4.5, wall_h / nf))
    cols, style, bal = max(1, int(f.get("window_cols") or 3)), f.get("window_style"), f.get("balcony_type")
    segs = f.get("free_segs")
    top = bz + wall_h - 0.1
    for ri, ring in enumerate(rings):
        for ei, (x0, y0) in enumerate(ring):
            x1, y1 = ring[(ei + 1) % len(ring)]
            L = math.hypot(x1 - x0, y1 - y0)
            if L < 1.9 or (ri, ei) in shared:
                continue
            ux, uy = (x1 - x0) / L, (y1 - y0) / L
            nx, ny = uy, -ux  # outward (rings are CCW after _norm_rings)
            usable = L - 0.9
            nc = max(1, min(cols, int(usable // 1.4)))
            ml = usable / nc
            ww, wh = (min(1.6, ml * 0.7), 1.1) if style == "horizontal" else (min(1.0, ml * 0.55), 1.5)
            free = _edge_free(segs, (x0, y0), (x1, y1))
            for k in range(nf):
                z0 = bz + k * fh
                if k == 0 and style == "shopfront_ground":
                    sw, sh = L - 1.2, min(2.3, fh - 0.5)
                    _wquad(bm, (x0 + x1) / 2, (y0 + y1) / 2, ux, uy, nx, ny, sw + 0.12, z0 + 0.2, sh + 0.1, 0.02, M_FRAME)
                    _wquad(bm, (x0 + x1) / 2, (y0 + y1) / 2, ux, uy, nx, ny, sw, z0 + 0.3, sh - 0.1, 0.045, M_SHOP)
                    continue
                zb = z0 + max(0.6, (fh - wh) / 2.0)
                if zb + wh > top:
                    continue
                for m in range(nc):
                    t = 0.45 + (m + 0.5) * ml
                    cx, cy = x0 + ux * t, y0 + uy * t
                    _wquad(bm, cx, cy, ux, uy, nx, ny, ww + 0.14, zb - 0.05, wh + 0.1, 0.02, M_FRAME)
                    _wquad(bm, cx, cy, ux, uy, nx, ny, ww, zb, wh, 0.045, M_GLASS)
                if k == 0 or bal in (None, "none") or L < 3.0 or z0 + 1.1 > top:
                    continue
                nb = max(1, int((L - 1.0) // 3.0))
                bl = min(3.0, L / nb - 0.6)
                for j in range(nb):
                    t = L * (j + 0.5) / nb
                    cx, cy = x0 + ux * t, y0 + uy * t
                    if bal == "protruding" and free:  # 1.0 m slab + rail, only where QGIS proved the strip is free
                        rot = math.atan2(uy, ux)
                        _cube(bm, (cx + nx * 0.5, cy + ny * 0.5, z0 - 0.06), (bl, 1.0, 0.12), rot, M_BALC)
                        _cube(bm, (cx + nx * 0.97, cy + ny * 0.97, z0 + 1.0), (bl, 0.05, 0.05), rot, M_RAIL)
                        _cube(bm, (cx + nx * 0.97, cy + ny * 0.97, z0 + 0.55), (bl, 0.02, 0.9), rot, M_RAIL)
                    elif bal == "recessed":  # dark niche in the wall plane + rail line
                        _wquad(bm, cx, cy, ux, uy, nx, ny, bl, z0 + 0.1, min(2.0, fh * 0.75), 0.01, M_FRAME)
                        _wquad(bm, cx, cy, ux, uy, nx, ny, bl, z0 + 1.0, 0.05, 0.05, M_RAIL)


# --------------------------------------------------------- urban furniture
def _template(name, build, mats):
    ob = bpy.data.objects.get(name)
    if ob is not None:
        return ob
    bm = bmesh.new()
    build(bm)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in mats:
        me.materials.append(m)
    return bpy.data.objects.new(name, me)


def _cone(bm, seg, r1, r2, depth, z, idx):
    n0 = len(bm.faces)
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=True, segments=seg, radius1=r1, radius2=r2, depth=depth,
                          matrix=Matrix.Translation((0, 0, z)))
    for f in list(bm.faces)[n0:]:
        f.material_index = idx


def _broadleaf(bm):
    _cone(bm, 6, 0.22, 0.18, 2.4, 1.2, 0)
    n0 = len(bm.faces)
    bmesh.ops.create_icosphere(bm, subdivisions=2, radius=2.2, matrix=Matrix.Translation((0, 0, 4.4)) @ Matrix.Diagonal((1, 1, 0.85, 1)))
    for f in list(bm.faces)[n0:]:
        f.material_index = 1


def _cypress(bm):
    _cone(bm, 6, 0.16, 0.14, 1.2, 0.6, 0)
    _cone(bm, 8, 1.0, 0.0, 7.5, 4.9, 1)


def _lamp(bm):
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=True, segments=8, radius1=0.08, radius2=0.05, depth=6.5,
                          matrix=Matrix.Translation((0, 0, 3.25)))
    for sx, sz, cx in ((1.4, 0.08, 0.65), (0.6, 0.14, 1.35)):
        bmesh.ops.create_cube(bm, size=1.0, matrix=Matrix.Translation((cx, 0, 6.45)) @ Matrix.Diagonal((sx, 0.1 if sz < 0.1 else 0.3, sz, 1.0)))


def _tree_mats():
    return (_material("SP_TreeTrunk", (0.25, 0.15, 0.08, 1)), _material("SP_TreeLeaf", (0.12, 0.38, 0.12, 1)))


# ------------------------------------------------------------------ ground
def _planar_uv(me, min_x, min_y, w, h):
    uv = me.uv_layers.get("UVMap") or me.uv_layers.new(name="UVMap")
    for poly in me.polygons:
        for li in poly.loop_indices:
            co = me.vertices[me.loops[li].vertex_index].co
            uv.data[li].uv = ((co.x - min_x) / w if w else 0.0, (co.y - min_y) / h if h else 0.0)


def _ground_material(has_basemap):
    mat = bpy.data.materials.get("SP_Ground")
    if mat is None:
        mat = bpy.data.materials.new("SP_Ground")
        mat.use_nodes = True
        g = _bsdf(mat.node_tree)
        g.inputs["Base Color"].default_value = (0.62, 0.62, 0.6, 1)
        g.inputs["Roughness"].default_value = 1.0
    nt = mat.node_tree
    tex = nt.nodes.get("SP_Basemap_Tex")
    if has_basemap and os.path.exists(BRIDGE_PNG):
        img = bpy.data.images.load(BRIDGE_PNG, check_existing=True)
        img.reload()
        if tex is None:
            tex = nt.nodes.new("ShaderNodeTexImage")
            tex.name = "SP_Basemap_Tex"
            nt.links.new(tex.outputs["Color"], _bsdf(nt).inputs["Base Color"])
        tex.image = img
    elif tex is not None:
        nt.nodes.remove(tex)
    return mat


def _new_object(name, me, coll, tag, mat=None):
    ob = bpy.data.objects.new(name, me)
    ob["sp_layer"] = tag
    coll.objects.link(ob)
    if mat is not None:
        me.materials.append(mat)
    return ob


# ----------------------------------------------------------------- import
def _upsample_k(cols, rows, cell, target=5.0, max_verts=120000):  # mirrors fetchers.upsample_factor (tested equal)
    k = max(1, round(cell / target))
    while k > 1 and ((cols - 1) * k + 1) * ((rows - 1) * k + 1) > max_verts:
        k -= 1
    return k


def _cr(p0, p1, p2, p3, t):
    v = 0.5 * (2 * p1 + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t * t + (-p0 + 3 * p1 - 3 * p2 + p3) * t ** 3)
    return min(max(v, min(p0, p1, p2, p3)), max(p0, p1, p2, p3))


def _upsample(z, cols, rows, k):  # mirrors fetchers.bicubic_upsample (tested equal)
    if k <= 1:
        return list(z), cols, rows
    C, R = (cols - 1) * k + 1, (rows - 1) * k + 1

    def g0(i, j):  # in-range row j; linear extrapolation beyond the left/right edge (planes stay planes at the border)
        r = j * cols
        if i < 0:
            return 2 * z[r] - z[r + 1]
        if i >= cols:
            return 2 * z[r + cols - 1] - z[r + cols - 2]
        return z[r + i]

    def g(i, j):
        if j < 0:
            return 2 * g0(i, 0) - g0(i, 1)
        if j >= rows:
            return 2 * g0(i, rows - 1) - g0(i, rows - 2)
        return g0(i, j)
    out = [0.0] * (C * R)
    for J in range(R):
        j, fy = divmod(J, k)
        fy /= k
        for I in range(C):
            i, fx = divmod(I, k)
            fx /= k
            if fx == 0.0 and fy == 0.0:
                out[J * C + I] = g(i, j)
            else:
                out[J * C + I] = _cr(*[_cr(g(i - 1, jj), g(i, jj), g(i + 1, jj), g(i + 2, jj), fx)
                                       for jj in (j - 1, j, j + 1, j + 2)], fy)
    return out, C, R


def _build_ground(meta, data, coll):
    ext = (meta.get("extent_min_x", 0.0), meta.get("extent_min_y", 0.0),
           max(meta.get("extent_width", 0.0), 1e-6), max(meta.get("extent_height", 0.0), 1e-6))
    mat = _ground_material(meta.get("has_basemap", False))
    terr = data.get("terrain") if meta.get("has_terrain") else None
    if terr:
        _remove_objects("SP_Terrain")
        _remove_objects("SP_Basemap")
        _remove_objects("SP_Sea_Plane")  # v3.5: water is a material slot of the terrain mesh itself
        cols, rows, z = terr["cols"], terr["rows"], terr["z_grid"]
        dx = (terr["max_x"] - terr["min_x"]) / max(cols - 1, 1)
        dy = (terr["max_y"] - terr["min_y"]) / max(rows - 1, 1)
        k = _upsample_k(cols, rows, min(dx, dy))
        z, cols, rows = _upsample(z, cols, rows, k)  # bicubic: a 30 m DEM becomes a smooth ~5 m surface
        dx, dy = dx / k, dy / k
        z = [0.0 if v <= SEA_LEVEL else v for v in z]  # sea cells flattened to exactly 0.0 m
        verts = [(terr["min_x"] + i * dx, terr["min_y"] + j * dy, z[j * cols + i])
                 for j in range(rows) for i in range(cols)]
        faces, water = [], []
        for j in range(rows - 1):  # explicit triangles a-b-c / a-c-d: _make_zfn samples the very same planes
            for i in range(cols - 1):
                a, b, c, d = j * cols + i, j * cols + i + 1, (j + 1) * cols + i + 1, (j + 1) * cols + i
                for tri in ((a, b, c), (a, c, d)):
                    faces.append(tri)
                    water.append(1 if all(z[k] == 0.0 for k in tri) else 0)
        me = bpy.data.meshes.new("SP_Terrain")
        me.from_pydata(verts, [], faces)
        me.update()
        me.materials.append(mat)
        me.materials.append(_pbr("D5_Water"))
        me.polygons.foreach_set("material_index", water)
        me.polygons.foreach_set("use_smooth", [True] * len(me.polygons))  # shade_smooth (backface culling left untouched)
        _planar_uv(me, *ext)
        ob = _new_object("SP_Terrain", me, coll, "SP_Terrain")
        ob["sp_cols"], ob["sp_rows"] = cols, rows
        ob["sp_bounds"] = (terr["min_x"], terr["min_y"], terr["max_x"], terr["max_y"])
        return
    terrain = bpy.data.objects.get("SP_Terrain")
    if terrain is not None:
        vs = [v.co for v in terrain.data.vertices]
        x0, y0, w, h = ext
        covers = (min(v.x for v in vs) <= x0 + 1.0 and max(v.x for v in vs) >= x0 + w - 1.0 and
                  min(v.y for v in vs) <= y0 + 1.0 and max(v.y for v in vs) >= y0 + h - 1.0)
        if covers and terrain.get("sp_cols"):  # keep existing DEM; UVs follow the (possibly larger) extent
            _planar_uv(terrain.data, *ext)
            if terrain.data.materials:
                terrain.data.materials[0] = mat
            return
        _remove_objects("SP_Terrain")  # extent outgrew the old DEM: fall back to a flat ground plane
        _remove_objects("SP_Sea_Plane")
        _state["zfn"] = None
    _remove_objects("SP_Basemap")
    x0, y0, w, h = ext
    me = bpy.data.meshes.new("SP_Basemap")
    me.from_pydata([(x0, y0, -0.25), (x0 + w, y0, -0.25), (x0 + w, y0 + h, -0.25), (x0, y0 + h, -0.25)],
                   [], [(0, 1, 2, 3)])
    me.update()
    _planar_uv(me, *ext)
    _new_object("SP_Basemap", me, coll, "SP_Basemap", mat)


def _make_zfn():
    """terrain(x, y) sampler over SP_Terrain's own triangles (a-b-c / a-c-d); 0.0 when there is no terrain."""
    ob = bpy.data.objects.get("SP_Terrain")
    if ob is None or not ob.get("sp_cols"):
        return None  # no terrain: draped features fall back to their flat base_z (local DEM mean + offset)
    cols, rows = int(ob["sp_cols"]), int(ob["sp_rows"])
    x0, y0, x1, y1 = ob["sp_bounds"]
    mw = ob.matrix_world  # world Z (a moved/scaled terrain object must not drop the roads to Z=0)
    sz, wz = mw.to_scale().z, mw.translation.z
    zs = [v.co.z * sz + wz for v in ob.data.vertices]
    dx, dy = (x1 - x0) / max(cols - 1, 1) or 1.0, (y1 - y0) / max(rows - 1, 1) or 1.0

    def zfn(x, y):
        u = min(max((x - x0) / dx, 0.0), cols - 1.000001)
        v = min(max((y - y0) / dy, 0.0), rows - 1.000001)
        i, j = int(u), int(v)
        fx, fy = u - i, v - j
        za, zb, zc, zd = zs[j * cols + i], zs[j * cols + i + 1], zs[(j + 1) * cols + i + 1], zs[(j + 1) * cols + i]
        return za + fx * (zb - za) + fy * (zc - zb) if fx >= fy else za + fx * (zc - zd) + fy * (zd - za)
    zfn.grid = (x0, y0, dx, dy)
    return zfn


def _drape(bm_main, f, mat):
    """Road/park slab: draped on the terrain when possible, else flat at base_z (never silently dropped to Z=0)."""
    bz, skirt = f.get("base_z", 0.0), f.get("skirt_depth", 0.0)
    zfn = _state["zfn"] if f.get("follow") else None
    if zfn is not None:
        try:
            _build_poly(bm_main, f["rings"], bz - skirt, f["height"] + skirt, bz, mat, None, zfn=zfn, z_off=f.get("z_off", Z_OFF.get(f.get("kind"), bz)))
            return
        except Exception as exc:
            print("SpatialPulse drape failed, flat fallback:", exc)
    _build_poly(bm_main, f["rings"], bz - skirt, f["height"] + skirt, bz, mat, None)


def _link_instance(coll, tag, name, tpl, loc, scale=1.0, rot=0.0):
    ob = bpy.data.objects.new(name, tpl.data)  # linked mesh instance: 8 GB RAM friendly
    ob.location, ob.scale, ob.rotation_euler.z = loc, (scale, scale, scale), rot
    ob["sp_layer"] = tag
    coll.objects.link(ob)


def _label(coll, tag, text, x, y, z, visible, i):
    cu = bpy.data.curves.new("%s_lbl%d" % (tag, i), 'FONT')
    cu.body, cu.size, cu.align_x, cu.align_y = text, 4.0, 'CENTER', 'CENTER'
    ob = bpy.data.objects.new(cu.name, cu)
    ob.location, ob.rotation_euler = (x, y, z), (math.pi / 2, 0.0, 0.0)
    ob.hide_viewport = ob.hide_render = not visible
    ob["sp_layer"], ob["sp_label"] = tag, 1
    ob.data.materials.append(_material("SP_Label", (0.05, 0.05, 0.06, 1), 0.6))
    coll.objects.link(ob)


def _roof_params(f, rings):
    """-> (shape, roof_height, wall_height) following the OSM semantics sent by QGIS."""
    h = f["height"]
    shape = ROOF_MAP.get(str(f.get("roof_shape") or "flat").lower(), "flat")
    if shape == "flat":
        return "flat", 0.0, h
    xs, ys = [p[0] for p in rings[0]], [p[1] for p in rings[0]]
    rh = f.get("roof_height") or min(4.0, max(1.5, min(max(xs) - min(xs), max(ys) - min(ys)) * 0.18))
    if f.get("roof_on_top"):
        return shape, rh, h
    if h - rh < 2.5:
        return "flat", 0.0, h
    return shape, rh, h - rh


def _build_layer(meta, feats, coll, sc):
    tag = "SP_%s_%s" % (meta["sanitized_name"], str(meta["layer_uid"])[:6])
    _remove_objects(tag)
    cat = meta["geom_category"]
    if cat == "tree":
        tpls = {"broadleaf": _template(TREE_TPL, _broadleaf, _tree_mats()),
                "cypress": _template(CYPRESS_TPL, _cypress, _tree_mats())}
        i = 0
        for f in feats:
            for p in f.get("points", []):
                kind = f.get("species") or ("cypress" if i % 6 == 5 else "broadleaf")
                _link_instance(coll, tag, "%s_%d" % (tag, i), tpls.get(kind, tpls["broadleaf"]), (p[0], p[1], p[2]),
                               0.8 + ((i * 37) % 5) * 0.1, (i * 53 % 360) * math.pi / 180.0)
                i += 1
        return [o for o in coll.objects if o.get("sp_layer") == tag]
    bm_main = bmesh.new()
    extra = []
    if cat == "building":
        slots = [_pbr(n) for n in BLD_MATS]
        rl = [_norm_rings(f["rings"]) for f in feats]
        want = bool(getattr(sc, "sp_facades", False))
        if want and len(feats) > MAX_FACADE_BUILDINGS:
            _state["warn"], want = tr("skip"), False
        order = sorted((i for i, f in enumerate(feats) if f.get("facade_src") in TWIN_SRC and rl[i]),
                       key=lambda i: -_area(rl[i][0]))
        if len(order) > MAX_TWIN_DETAIL:
            _state["warn"] = tr("skip")
        twin_ok = set(order[:MAX_TWIN_DETAIL])
        party = _party_edges(rl) if (want or twin_ok) else None
        col_layer = bm_main.loops.layers.float_color.new("SP_SourceColor")
        for i, f in enumerate(feats):
            try:
                rings = rl[i]
                if not rings:
                    continue
                n0 = len(bm_main.faces)
                tw = i in twin_ok
                if tw and not f.get("roof_shape"):  # a real OSM roof_shape always wins; else the photo's roof type
                    f = dict(f, roof_shape={"gabled": "gabled", "hipped": "hipped", "metal": "gabled"}.get(f.get("roof_type"), "flat"))
                shape, rh, wall = _roof_params(f, rings)
                bz, skirt = f.get("base_z", 0.0), f.get("skirt_depth", 0.0)
                zfn = _state["zfn"]
                if zfn is not None:  # real SP_Terrain: roof = highest terrain + height, walls hug the terrain below
                    bz = _footprint_range(rings[0])[1]
                mat = M_BRICK if "brick" in str(f.get("material") or "").lower() else M_PLASTER
                roof_m = M_TILES if shape != "flat" else M_CONC
                if tw:
                    mat = _slot(slots, _facade_mat(f.get("facade_mat") or "stucco", f.get("facade_hex")))
                    if f.get("roof_type") == "metal" and shape != "flat":
                        roof_m = M_METAL
                _build_poly(bm_main, rings, bz, wall, bz, mat, (shape, rh, roof_m), drape=zfn)
                if tw:
                    _twin_facade(bm_main, rings, bz, wall, f, party[i])
                elif want:
                    _facade(bm_main, rings, bz, wall, party[i])
                bm_main.faces.ensure_lookup_table()
                col = SRC_COLORS.get(f.get("height_src") or "OSM_REAL", SRC_COLORS["DEFAULT_6M"])
                for fc in bm_main.faces[n0:]:
                    for lp in fc.loops:
                        lp[col_layer] = col
                if f.get("name") and _state["labels"] < MAX_LABELS:
                    cx = sum(p[0] for p in rings[0]) / len(rings[0])
                    cy = sum(p[1] for p in rings[0]) / len(rings[0])
                    _label(coll, tag, f["name"], cx, cy, bz + wall + rh + 2.5, bool(getattr(sc, "sp_labels", False)), _state["labels"])
                    _state["labels"] += 1
            except Exception as exc:
                print("SpatialPulse building skipped:", exc)
    elif cat == "road":
        slots = [_pbr(n) for n in ROAD_MATS]
        lamps = _template(LAMP_TPL, _lamp, [_pbr("D5_Street_Metal")])
        i = 0
        for f in feats:
            if f.get("kind") == "lamp":
                for p in f.get("points", []):
                    _link_instance(coll, tag, "%s_lamp%d" % (tag, i), lamps, (p[0], p[1], p[2]), 1.0,
                                   p[3] if len(p) > 3 else 0.0)
                    i += 1
                continue
            try:
                _drape(bm_main, f, ROAD_IDX.get(f.get("kind", "asphalt"), 0))
            except Exception:
                continue
    else:
        name, col, rg = ({"green": ("SP_Green", (0.18, 0.45, 0.16, 1), 1.0)}).get(cat, (None,) * 3)
        slots = [_pbr("D5_Water")] if cat == "water" else [_material(name or "SP_Green", col or (0.18, 0.45, 0.16, 1), rg or 1.0),
                                                           _pbr("D5_Sidewalk")]  # slot 1: stone park curb
        for f in feats:
            try:
                _drape(bm_main, f, ROAD_IDX.get(f.get("kind"), 0) if cat == "green" else 0)
            except Exception:
                continue
    me = bpy.data.meshes.new(tag)
    bm_main.to_mesh(me)
    bm_main.free()
    for m in slots:
        me.materials.append(m)
    me.update()
    if cat == "building" and sc.get("sp_floor_lines"):
        for n in ("D5_Wall_Plaster", "D5_Wall_Brick"):
            _set_floor_lines(bpy.data.materials[n], True)
    ob = bpy.data.objects.new(tag, me)
    ob["sp_layer"] = tag
    coll.objects.link(ob)
    return [o for o in coll.objects if o.get("sp_layer") == tag]


def _set_clip_end(meta):
    clip = max(10000.0, max(meta.get("extent_width", 0.0), meta.get("extent_height", 0.0)) * 5)
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                for sp in area.spaces:
                    if sp.type == 'VIEW_3D':
                        sp.clip_end = clip
                        sp.clip_start = max(0.3, clip / 20000.0)  # depth precision ~ far/near: keep the ratio <= 20000


def _focus(objs):
    if not objs:
        return
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    for o in objs:
        o.select_set(True)
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                region = next((r for r in area.regions if r.type == 'WINDOW'), None)
                if region is None:
                    continue
                try:
                    with bpy.context.temp_override(window=win, area=area, region=region):
                        bpy.ops.view3d.view_selected()
                except Exception:
                    pass
                return


def _wipe(coll):
    for ob in list(coll.objects):
        data = ob.data
        bpy.data.objects.remove(ob, do_unlink=True)
        if data is not None and data.users == 0 and data.name not in TPLS and not isinstance(data, bpy.types.Light):
            (bpy.data.meshes if isinstance(data, bpy.types.Mesh) else bpy.data.curves).remove(data)
    bpy.data.collections.remove(coll)
    for n in TPLS:
        tpl = bpy.data.objects.get(n)
        if tpl is not None:
            bpy.data.objects.remove(tpl, do_unlink=True)


def do_import(focus=False):
    if _state["importing"]:
        return False
    _state["importing"] = True
    try:
        _state["warn"], _state["labels"], _state["fmats"] = "", 0, {}
        data = _read_json()
        meta = data["meta"]
        layers = data.get("layers") or [{"meta": meta, "features": data["features"]}]
        _state["lat"], _state["lon"] = meta.get("center_lat", DEFAULT_LAT), meta.get("center_lon", DEFAULT_LON)
        _state["last_ts"] = meta.get("timestamp", 0.0)
        coll = _collection()
        anchor = [float(meta.get("anchor_x", 0.0)), float(meta.get("anchor_y", 0.0))]
        old = coll.get("sp_anchor")
        if old is not None and (abs(old[0] - anchor[0]) > 1e-3 or abs(old[1] - anchor[1]) > 1e-3):
            _wipe(coll)  # QGIS reset the origin: old layers would sit kilometres away
            coll = _collection()
        coll["sp_anchor"] = anchor
        _build_ground(meta, data, coll)
        _state["zfn"] = _make_zfn()
        _state["terrain"] = _state["zfn"] is not None
        _state["bvh"] = _terrain_bvh() if _state["terrain"] else None
        print("SpatialPulse v%d.%d.%d import: terrain=%s" % (bl_info["version"] + (_state["terrain"],)))
        objs = []
        for layer in layers:
            objs += _build_layer(layer["meta"], layer["features"], coll, bpy.context.scene)
        _set_clip_end(meta)
        _apply_verify(bool(getattr(bpy.context.scene, "sp_verify", False)))
        update_sun(bpy.context.scene)
        if focus:
            _focus(objs)
        return True
    finally:
        _state["importing"] = False


# --------------------------------------------------------------------- sun
def tz_for(lat, lon):
    """UTC offset (h): Turkey (UTC+3 all year) else the nominal 15-degree zone."""
    return 3.0 if (35.5 <= lat <= 42.5 and 26.0 <= lon <= 45.0) else float(round(lon / 15.0))


assert (tz_for(38.4317, 27.1362), tz_for(52.5, 13.4), tz_for(51.5, -0.1)) == (3.0, 1.0, 0.0)  # Izmir, Berlin, London


def sun_angles(lat, lon, doy, hour, tz=3.0):
    """Return (azimuth from north clockwise, elevation) in radians. Pure math."""
    decl = math.radians(23.45) * math.sin(2 * math.pi * (284 + doy) / 365.0)
    b = 2 * math.pi * (doy - 81) / 364.0
    eot = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)  # minutes
    solar = hour + (4.0 * (lon - 15.0 * tz) + eot) / 60.0
    ha = math.radians(15.0 * (solar - 12.0))
    phi = math.radians(lat)
    el = math.asin(max(-1.0, min(1.0, math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha))))
    az = math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi)) + math.pi
    return az % (2 * math.pi), el


def sun_time(scene):
    return scene.sp_hour + scene.sp_minute / 60.0


def golden_hour(lat, lon, doy):
    """First evening minute (hour, minute) when the sun drops to 6 degrees elevation."""
    for m in range(12 * 60, 24 * 60):
        if sun_angles(lat, lon, doy, m / 60.0, tz_for(lat, lon))[1] <= math.radians(6.0):
            return m // 60, m % 60
    return 23, 59


def update_sun(scene):
    az, el = sun_angles(_state["lat"], _state["lon"], scene.sp_doy, sun_time(scene), tz_for(_state["lat"], _state["lon"]))
    ob = bpy.data.objects.get(SUN)
    if ob is None:
        ld = bpy.data.lights.new(SUN, 'SUN')
        ob = bpy.data.objects.new(SUN, ld)
        scene.collection.objects.link(ob)
    ld = ob.data
    ld.angle = math.radians(1.5)
    ld.energy = 2.2 if el > 0 else 0.0
    warm = max(0.0, min(1.0, 1.0 - math.degrees(el) / 14.0))  # golden hour: warm light below ~14 degrees
    ld.color = (1.0, 1.0 - 0.45 * warm, 0.95 - 0.65 * warm)
    if hasattr(ld, "use_shadow"):
        ld.use_shadow = True
    ev = getattr(scene, "eevee", None)
    if ev is not None:  # sharp EEVEE shadows; every attribute guarded for API drift
        for attr, val in (("use_shadows", True), ("use_shadow_jitter_viewport", True),
                          ("shadow_ray_count", 3), ("shadow_step_count", 12), ("light_threshold", 0.001)):
            if hasattr(ev, attr):
                try:
                    setattr(ev, attr, val)
                except (TypeError, ValueError):
                    pass
    if hasattr(ld, "shadow_cascade_max_distance"):
        ld.shadow_cascade_max_distance = 5000.0
    v = Vector((math.sin(az) * math.cos(el), math.cos(az) * math.cos(el), math.sin(el)))
    ob.location = v * 500.0
    ob.rotation_euler = v.to_track_quat('Z', 'Y').to_euler()


def _sun_update_cb(self, context):
    update_sun(context.scene)


def _labels_cb(self, context):
    for ob in bpy.data.objects:
        if ob.get("sp_label"):
            ob.hide_viewport = ob.hide_render = not self.sp_labels


# ------------------------------------------------------------- floor lines
def _set_floor_lines(mat, on):
    nt = mat.node_tree
    for n in [n for n in nt.nodes if n.name.startswith("SP_FL_")]:
        nt.nodes.remove(n)
    bsdf, base = _bsdf(nt), nt.nodes.get("SP_BASE")
    if base is None:
        return
    ver = nt.nodes.get("SP_VER_MIX")  # keep the verify switch as the last node before the shader
    dst = ver.inputs[6] if ver is not None else bsdf.inputs["Base Color"]
    if not on:
        nt.links.new(base.outputs[2], dst)
        return
    tc = nt.nodes.new("ShaderNodeAttribute")  # per-vertex height above each building's ground level
    tc.attribute_type, tc.attribute_name = 'GEOMETRY', "sp_rel_z"
    add = nt.nodes.new("ShaderNodeMath")  # shift bands 10 cm above each floor: roof (k*3 m) never sits on a band edge
    add.operation = 'ADD'
    add.inputs[1].default_value = 2.9
    mod = nt.nodes.new("ShaderNodeMath")
    mod.operation = 'MODULO'
    mod.inputs[1].default_value = 3.0
    lt = nt.nodes.new("ShaderNodeMath")
    lt.operation = 'LESS_THAN'
    lt.inputs[1].default_value = 0.08
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type = 'RGBA'
    mix.inputs[7].default_value = (0.25, 0.25, 0.27, 1)
    for n, nm in ((tc, "TC"), (add, "ADD"), (mod, "MOD"), (lt, "LT"), (mix, "MIX")):
        n.name = "SP_FL_" + nm
    nt.links.new(tc.outputs["Fac"], add.inputs[0])
    nt.links.new(add.outputs[0], mod.inputs[0])
    nt.links.new(mod.outputs[0], lt.inputs[0])
    nt.links.new(lt.outputs[0], mix.inputs[0])
    nt.links.new(base.outputs[2], mix.inputs[6])
    nt.links.new(mix.outputs[2], dst)


# ---------------------------------------------------------------- operators
def default_glb_path():
    home = os.path.expanduser("~")
    cands = [os.path.join(home, "Desktop"), os.path.join(home, "OneDrive", "Desktop")]
    cands += sorted(glob.glob(os.path.join(glob.escape(home), "OneDrive - *", "Desktop")))
    desk = next((d for d in cands if os.path.isdir(d)), home)
    return os.path.join(desk, "SpatialPulse_D5_Ready.glb")


class SP_OT_import(bpy.types.Operator):
    bl_idname = "spatialpulse.import_qgis"
    bl_label = "Import from QGIS"

    def execute(self, context):
        if not os.path.exists(BRIDGE_JSON):
            self.report({'WARNING'}, tr("nofile"))
            return {'CANCELLED'}
        try:
            do_import(focus=True)
        except Exception as exc:
            self.report({'ERROR'}, tr("impfail") % exc)
            return {'CANCELLED'}
        if _state["warn"]:
            self.report({'WARNING'}, _state["warn"])
        return {'FINISHED'}


class SP_OT_clear(bpy.types.Operator):
    bl_idname = "spatialpulse.clear"
    bl_label = "Clear All QGIS Layers"

    def execute(self, context):
        coll = bpy.data.collections.get(COLL)
        if coll is not None:
            _wipe(coll)
        bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True, do_recursive=True)
        return {'FINISHED'}


class SP_OT_season(bpy.types.Operator):
    bl_idname = "spatialpulse.season"
    bl_label = "Season"
    doy: bpy.props.IntProperty()

    def execute(self, context):
        context.scene.sp_doy = self.doy
        return {'FINISHED'}


class SP_OT_golden(bpy.types.Operator):
    bl_idname = "spatialpulse.golden_hour"
    bl_label = "Golden Hour"

    def execute(self, context):
        sc = context.scene
        h, m = golden_hour(_state["lat"], _state["lon"], sc.sp_doy)
        sc.sp_hour, sc.sp_minute = h, m
        update_sun(sc)
        return {'FINISHED'}


class SP_OT_floor_lines(bpy.types.Operator):
    bl_idname = "spatialpulse.floor_lines"
    bl_label = "Toggle Floor Lines (3m)"

    def execute(self, context):
        on = not context.scene.get("sp_floor_lines", False)
        context.scene["sp_floor_lines"] = on
        for n in ("D5_Wall_Plaster", "D5_Wall_Brick"):
            mat = bpy.data.materials.get(n)
            if mat is not None:
                _set_floor_lines(mat, on)
        return {'FINISHED'}


class SP_OT_verify(bpy.types.Operator):
    bl_idname = "spatialpulse.verify_colors"
    bl_label = "Verify Source Colors"

    def execute(self, context):
        context.scene.sp_verify = not context.scene.sp_verify
        return {'FINISHED'}


class SP_OT_export_glb(bpy.types.Operator):
    bl_idname = "spatialpulse.export_glb"
    bl_label = "Export D5 Ready .glb"
    filepath: bpy.props.StringProperty(default="", options={'SKIP_SAVE'})  # empty = Desktop (tests may override)

    def execute(self, context):
        coll = bpy.data.collections.get(COLL)
        if coll is None or not coll.objects:
            self.report({'WARNING'}, tr("nothing"))
            return {'CANCELLED'}
        was_verified = context.scene.sp_verify
        try:
            context.scene.sp_verify = False  # safety lock: D5 file must carry the pure 14 PBR materials
            _apply_verify(False)
            path = self.filepath or default_glb_path()
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            for o in context.view_layer.objects:
                o.select_set(False)
            n = 0
            for o in coll.all_objects:
                if not o.hide_viewport and o.name in context.view_layer.objects:
                    o.select_set(True)
                    n += 1
            bpy.ops.export_scene.gltf(filepath=path, export_format='GLB', use_selection=True, export_apply=True,
                                      export_vertex_color='NONE')
            self.report({'INFO'}, tr("glbok") % (n, path))
            return {'FINISHED'}
        except Exception as exc:
            self.report({'ERROR'}, tr("glbfail") % exc)
            return {'CANCELLED'}
        finally:
            context.scene.sp_verify = was_verified
            _apply_verify(was_verified)


class SP_OT_clay(bpy.types.Operator):
    bl_idname = "spatialpulse.clay"
    bl_label = "Setup Studio Clay Render"

    def execute(self, context):
        sc = context.scene
        world = sc.world or bpy.data.worlds.new("SP_Studio")
        sc.world = world
        world.use_nodes = True
        bg = _node(world.node_tree, 'BACKGROUND', 'ShaderNodeBackground')
        bg.inputs["Color"].default_value = (0.92, 0.92, 0.93, 1)
        bg.inputs["Strength"].default_value = 1.0
        out = _node(world.node_tree, 'OUTPUT_WORLD', 'ShaderNodeOutputWorld')
        if not out.inputs["Surface"].is_linked:
            world.node_tree.links.new(bg.outputs["Background"], out.inputs["Surface"])
        items = [i.identifier for i in sc.render.bl_rna.properties["engine"].enum_items]
        for eng in ("BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"):
            if eng in items:
                sc.render.engine = eng
                break
        ev = getattr(sc, "eevee", None)
        if ev is not None:
            for attr, val in (("use_shadows", True), ("use_raytracing", True), ("taa_render_samples", 64)):
                if hasattr(ev, attr):
                    setattr(ev, attr, val)
        if hasattr(sc.view_settings, "view_transform"):
            try:
                sc.view_settings.view_transform = 'AgX'
            except TypeError:
                pass
        update_sun(sc)
        return {'FINISHED'}


# ------------------------------------------------------------------- panel
class SP_PT_panel(bpy.types.Panel):
    bl_label = "SpatialPulse"
    bl_idname = "SP_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "SpatialPulse"

    def draw(self, context):
        sc, lo = context.scene, self.layout
        lo.prop(sc, "sp_lang", expand=True)
        lo.label(text="v%d.%d.%d | DEM: %s" % (bl_info["version"] + ("OK" if _state["terrain"] else "-- (flat!)",)))
        box = lo.box()
        box.label(text=tr("live"), icon='LINKED')
        box.operator("spatialpulse.import_qgis", text=tr("import"), icon='IMPORT')
        box.prop(sc, "sp_auto_sync", text=tr("auto"), toggle=True)
        box.operator("spatialpulse.clear", text=tr("clear"), icon='TRASH')
        box = lo.box()
        box.label(text=tr("sun"), icon='LIGHT_SUN')
        box.prop(sc, "sp_hour", text=tr("hour"))
        box.prop(sc, "sp_minute", text=tr("minute"))
        az, el = sun_angles(_state["lat"], _state["lon"], sc.sp_doy, sun_time(sc), tz_for(_state["lat"], _state["lon"]))
        box.label(text="%s: %d° | %s: %d°" % (tr("alt"), round(math.degrees(el)), tr("az"), round(math.degrees(az))),
                  icon='LIGHT_SUN')
        row = box.row(align=True)
        for key, doy in (("summer", 172), ("equinox", 264), ("winter", 355)):
            row.operator("spatialpulse.season", text=tr(key)).doy = doy
        box.operator("spatialpulse.golden_hour", text=tr("golden"), icon='LIGHT_SUN')
        box = lo.box()
        box.label(text=tr("maket"), icon='SHADING_RENDERED')
        box.operator("spatialpulse.floor_lines", text=tr("floors"), icon='MESH_GRID')
        box.operator("spatialpulse.clay", text=tr("clay"), icon='WORLD')
        box = lo.box()
        box.label(text=tr("d5"), icon='EXPORT')
        box.prop(sc, "sp_facades", text=tr("facades"))
        box.label(text=tr("reimport"))
        box.prop(sc, "sp_labels", text=tr("labels"), toggle=True)
        box.operator("spatialpulse.export_glb", text=tr("glb"), icon='EXPORT')
        box = lo.box()
        box.operator("spatialpulse.verify_colors", text=tr("verify"), icon='COLOR', depress=sc.sp_verify)
        for i in range(len(LEGEND)):
            box.prop(sc, "sp_leg%d" % i, text=tr("leg%d" % i))


# ------------------------------------------------------------- live watcher
@persistent
def _timer():
    if not _state["auto"]:
        return None
    try:
        if os.path.exists(BRIDGE_JSON) and not _state["importing"]:
            mt = os.path.getmtime(BRIDGE_JSON)
            if mt != _state["last_mtime"]:
                _state["last_mtime"] = mt
                if _read_json()["meta"].get("timestamp", 0.0) != _state["last_ts"]:
                    do_import(focus=True)
    except (OSError, ValueError, KeyError):
        pass  # file mid-write; retry next tick
    except Exception as exc:
        print("SpatialPulse auto-sync error:", exc)
    return 1.0


def _start_timer():
    if not bpy.app.timers.is_registered(_timer):
        bpy.app.timers.register(_timer, first_interval=1.0, persistent=True)


def _auto_cb(self, context):
    _state["auto"] = self.sp_auto_sync
    if self.sp_auto_sync:
        try:  # baseline: only react to exports made from now on
            _state["last_mtime"] = os.path.getmtime(BRIDGE_JSON)
            _state["last_ts"] = _read_json()["meta"].get("timestamp", 0.0)
        except (OSError, ValueError, KeyError):
            pass
        _start_timer()


@persistent
def _on_load(_dummy=None):
    sc = bpy.context.scene
    if sc is not None and hasattr(sc, "sp_auto_sync") and sc.sp_auto_sync != _state["auto"]:
        sc["sp_auto_sync"] = _state["auto"]  # bypass update callback
    if _state["auto"]:
        _start_timer()


classes = (SP_OT_import, SP_OT_clear, SP_OT_season, SP_OT_golden, SP_OT_floor_lines, SP_OT_export_glb, SP_OT_verify, SP_OT_clay,
           SP_PT_panel)
_PROPS = ("sp_auto_sync", "sp_hour", "sp_minute", "sp_doy", "sp_lang", "sp_facades", "sp_labels", "sp_verify") + tuple("sp_leg%d" % i for i in range(len(LEGEND)))


def register():
    for c in classes:
        bpy.utils.register_class(c)
    P = bpy.props
    bpy.types.Scene.sp_auto_sync = P.BoolProperty(name="Auto-Sync (Live Watch)", default=False, update=_auto_cb)
    bpy.types.Scene.sp_hour = P.IntProperty(name="Hour", default=14, min=0, max=23, update=_sun_update_cb)
    bpy.types.Scene.sp_minute = P.IntProperty(name="Minute", default=0, min=0, max=59, update=_sun_update_cb)
    bpy.types.Scene.sp_doy = P.IntProperty(
        name="Day of year", default=datetime.date.today().timetuple().tm_yday, min=1, max=366, update=_sun_update_cb)
    bpy.types.Scene.sp_lang = P.EnumProperty(name="Language", items=(("TR", "TR", "Türkçe"), ("EN", "EN", "English")),
                                             default="TR")
    bpy.types.Scene.sp_facades = P.BoolProperty(name="Facades", default=False)
    bpy.types.Scene.sp_labels = P.BoolProperty(name="Labels", default=False, update=_labels_cb)
    bpy.types.Scene.sp_verify = P.BoolProperty(name="Verify Source Colors", default=False,
                                               update=lambda self, ctx: _apply_verify(self.sp_verify))
    for i, k in enumerate(LEGEND):  # colour swatches for the live legend
        setattr(bpy.types.Scene, "sp_leg%d" % i, P.FloatVectorProperty(name=k, subtype='COLOR', size=3, min=0.0, max=1.0,
                                                                       default=SRC_COLORS[k][:3]))
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)


def unregister():
    _state["auto"] = False
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    for p in _PROPS:
        if hasattr(bpy.types.Scene, p):
            delattr(bpy.types.Scene, p)
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
