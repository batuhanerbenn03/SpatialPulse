# SPDX-License-Identifier: GPL-2.0-only
bl_info = {
    "name": "SpatialPulse - QGIS Live Bridge",
    "author": "SpatialPulse Contributors",
    "version": (1, 1, 0),
    "blender": (5, 3, 0),
    "location": "3D Viewport > N-Panel > SpatialPulse",
    "description": "Live QGIS to Blender bridge: buildings, roads, trees, DEM terrain, satellite basemap, sun study",
    "category": "3D View",
}

import datetime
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
COLL = "SpatialPulse_Import"
SUN = "SpatialPulse_Sun"
TREE_TPL = "_SP_Tree_Template"
DEFAULT_LAT, DEFAULT_LON = 38.5929, 27.0825  # Menemen / Izmir

_state = {"auto": False, "last_ts": 0.0, "last_mtime": 0.0, "importing": False,
          "lat": DEFAULT_LAT, "lon": DEFAULT_LON}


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
        me = ob.data if ob.type == 'MESH' else None
        bpy.data.objects.remove(ob, do_unlink=True)
        if me is not None and me.users == 0 and me.name != TREE_TPL:
            bpy.data.meshes.remove(me)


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


def _build_poly(bm_main, rings, z0, total_h, ground_z=None):
    """Isolated bmesh: triangle_fill -> drop courtyard triangles -> dissolve -> extrude -> into bm_main."""
    rings = [r for r in (_clean_ring(r) for r in rings) if len(r) >= 3]
    if not rings:
        return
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
        for v in bm.verts:
            v.co.z = z0
        ext = bmesh.ops.extrude_face_region(bm, geom=list(bm.faces))
        up = Vector((0.0, 0.0, total_h))
        bmesh.ops.translate(bm, vec=up, verts=[g for g in ext["geom"] if isinstance(g, bmesh.types.BMVert)])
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
                bm_main.faces.new([vmap[v] for v in f.verts])
            except ValueError:
                pass
    finally:
        bm.free()


def _tree_template():
    ob = bpy.data.objects.get(TREE_TPL)
    if ob is not None:
        return ob
    bm = bmesh.new()
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=True, segments=6, radius1=0.25, radius2=0.25,
                          depth=2.0, matrix=Matrix.Translation((0, 0, 1.0)))
    trunk = len(bm.faces)
    bmesh.ops.create_cone(bm, cap_ends=True, cap_tris=True, segments=8, radius1=1.6, radius2=0.0,
                          depth=5.0, matrix=Matrix.Translation((0, 0, 4.5)))
    for i, f in enumerate(bm.faces):
        f.material_index = 0 if i < trunk else 1
    me = bpy.data.meshes.new(TREE_TPL)
    bm.to_mesh(me)
    bm.free()
    me.materials.append(_material("SP_TreeTrunk", (0.25, 0.15, 0.08, 1)))
    me.materials.append(_material("SP_TreeLeaf", (0.12, 0.38, 0.12, 1)))
    return bpy.data.objects.new(TREE_TPL, me)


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
def _build_ground(meta, data, coll):
    ext = (meta.get("extent_min_x", 0.0), meta.get("extent_min_y", 0.0),
           max(meta.get("extent_width", 0.0), 1e-6), max(meta.get("extent_height", 0.0), 1e-6))
    mat = _ground_material(meta.get("has_basemap", False))
    terr = data.get("terrain") if meta.get("has_terrain") else None
    if terr:
        _remove_objects("SP_Terrain")
        _remove_objects("SP_Basemap")
        cols, rows, z = terr["cols"], terr["rows"], terr["z_grid"]
        dx = (terr["max_x"] - terr["min_x"]) / max(cols - 1, 1)
        dy = (terr["max_y"] - terr["min_y"]) / max(rows - 1, 1)
        verts = [(terr["min_x"] + i * dx, terr["min_y"] + j * dy, z[j * cols + i])
                 for j in range(rows) for i in range(cols)]
        faces = [(j * cols + i, j * cols + i + 1, (j + 1) * cols + i + 1, (j + 1) * cols + i)
                 for j in range(rows - 1) for i in range(cols - 1)]
        me = bpy.data.meshes.new("SP_Terrain")
        me.from_pydata(verts, [], faces)
        me.update()
        _planar_uv(me, *ext)
        _new_object("SP_Terrain", me, coll, "SP_Terrain", mat)
        return
    terrain = bpy.data.objects.get("SP_Terrain")
    if terrain is not None:
        vs = [v.co for v in terrain.data.vertices]
        x0, y0, w, h = ext
        covers = (min(v.x for v in vs) <= x0 + 1.0 and max(v.x for v in vs) >= x0 + w - 1.0 and
                  min(v.y for v in vs) <= y0 + 1.0 and max(v.y for v in vs) >= y0 + h - 1.0)
        if covers:  # keep existing DEM; UVs follow the (possibly larger) extent
            _planar_uv(terrain.data, *ext)
            if terrain.data.materials:
                terrain.data.materials[0] = mat
            return
        _remove_objects("SP_Terrain")  # extent outgrew the old DEM: fall back to a flat ground plane
    _remove_objects("SP_Basemap")
    x0, y0, w, h = ext
    me = bpy.data.meshes.new("SP_Basemap")
    me.from_pydata([(x0, y0, -0.25), (x0 + w, y0, -0.25), (x0 + w, y0 + h, -0.25), (x0, y0 + h, -0.25)],
                   [], [(0, 1, 2, 3)])
    me.update()
    _planar_uv(me, *ext)
    _new_object("SP_Basemap", me, coll, "SP_Basemap", mat)


def _build_layer(meta, feats, coll):
    tag = "SP_%s_%s" % (meta["sanitized_name"], str(meta["layer_uid"])[:6])
    _remove_objects(tag)
    cat = meta["geom_category"]
    if cat == "tree":
        tpl = _tree_template()
        i = 0
        for f in feats:
            for x, y, z in f.get("points", []):
                ob = bpy.data.objects.new("%s_%d" % (tag, i), tpl.data)
                s = 0.8 + ((i * 37) % 5) * 0.1
                ob.location, ob.scale = (x, y, z), (s, s, s)
                ob["sp_layer"] = tag
                coll.objects.link(ob)
                i += 1
        return [o for o in coll.objects if o.get("sp_layer") == tag]
    bm_main = bmesh.new()
    for f in feats:
        try:
            skirt = f.get("skirt_depth", 0.0)
            _build_poly(bm_main, f["rings"], f.get("base_z", 0.0) - skirt, f["height"] + skirt, f.get("base_z", 0.0))
        except Exception:
            continue
    mats = {"road": ("SP_Road", (0.06, 0.06, 0.07, 1), 0.9), "green": ("SP_Green", (0.18, 0.45, 0.16, 1), 1.0),
            "building": ("SP_Building", (0.92, 0.92, 0.9, 1), 0.7)}
    me = bpy.data.meshes.new(tag)
    bm_main.to_mesh(me)
    bm_main.free()
    me.update()
    n, c, r = mats.get(cat, mats["building"])
    mat = _material(n, c, r)
    if cat == "building" and bpy.context.scene.get("sp_floor_lines"):
        _set_floor_lines(mat, True)
    return [_new_object(tag, me, coll, tag, mat)]


def _set_clip_end(meta):
    clip = max(10000.0, max(meta.get("extent_width", 0.0), meta.get("extent_height", 0.0)) * 5)
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == 'VIEW_3D':
                for sp in area.spaces:
                    if sp.type == 'VIEW_3D':
                        sp.clip_end = clip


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
        bpy.data.objects.remove(ob, do_unlink=True)
    bpy.data.collections.remove(coll)
    tpl = bpy.data.objects.get(TREE_TPL)
    if tpl is not None:
        bpy.data.objects.remove(tpl, do_unlink=True)


def do_import(focus=False):
    if _state["importing"]:
        return False
    _state["importing"] = True
    try:
        data = _read_json()
        meta, feats = data["meta"], data["features"]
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
        objs = _build_layer(meta, feats, coll)
        _set_clip_end(meta)
        update_sun(bpy.context.scene)
        if focus:
            _focus(objs)
        return True
    finally:
        _state["importing"] = False


# --------------------------------------------------------------------- sun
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


def update_sun(scene):
    az, el = sun_angles(_state["lat"], _state["lon"], scene.sp_doy, scene.sp_hour)
    ob = bpy.data.objects.get(SUN)
    if ob is None:
        ld = bpy.data.lights.new(SUN, 'SUN')
        ob = bpy.data.objects.new(SUN, ld)
        scene.collection.objects.link(ob)
    ld = ob.data
    ld.angle = math.radians(1.5)
    ld.energy = 4.5 if el > 0 else 0.0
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


# ------------------------------------------------------------- floor lines
def _set_floor_lines(mat, on):
    nt = mat.node_tree
    for n in [n for n in nt.nodes if n.name.startswith("SP_FL_")]:
        nt.nodes.remove(n)
    bsdf = _bsdf(nt)
    if not on:
        bsdf.inputs["Base Color"].default_value = (0.92, 0.92, 0.9, 1)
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
    mix.inputs[6].default_value = (0.92, 0.92, 0.9, 1)
    mix.inputs[7].default_value = (0.25, 0.25, 0.27, 1)
    for n, nm in ((tc, "TC"), (add, "ADD"), (mod, "MOD"), (lt, "LT"), (mix, "MIX")):
        n.name = "SP_FL_" + nm
    nt.links.new(tc.outputs["Fac"], add.inputs[0])
    nt.links.new(add.outputs[0], mod.inputs[0])
    nt.links.new(mod.outputs[0], lt.inputs[0])
    nt.links.new(lt.outputs[0], mix.inputs[0])
    nt.links.new(mix.outputs[2], bsdf.inputs["Base Color"])


# ---------------------------------------------------------------- operators
class SP_OT_import(bpy.types.Operator):
    bl_idname = "spatialpulse.import_qgis"
    bl_label = "Import from QGIS"

    def execute(self, context):
        if not os.path.exists(BRIDGE_JSON):
            self.report({'WARNING'}, "No bridge file yet. Send a layer from QGIS first.")
            return {'CANCELLED'}
        try:
            do_import(focus=True)
        except Exception as exc:
            self.report({'ERROR'}, "Import failed: %s" % exc)
            return {'CANCELLED'}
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


class SP_OT_floor_lines(bpy.types.Operator):
    bl_idname = "spatialpulse.floor_lines"
    bl_label = "Toggle Floor Lines (3m)"

    def execute(self, context):
        on = not context.scene.get("sp_floor_lines", False)
        context.scene["sp_floor_lines"] = on
        mat = bpy.data.materials.get("SP_Building")
        if mat is not None:
            _set_floor_lines(mat, on)
        return {'FINISHED'}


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
                sc.view_settings.view_transform = 'Standard'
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
        box = lo.box()
        box.label(text="Live Bridge", icon='LINKED')
        box.operator("spatialpulse.import_qgis", icon='IMPORT')
        box.prop(sc, "sp_auto_sync", toggle=True)
        box.operator("spatialpulse.clear", icon='TRASH')
        box = lo.box()
        box.label(text="Sun & Shadow Study", icon='LIGHT_SUN')
        box.prop(sc, "sp_hour")
        az, el = sun_angles(_state["lat"], _state["lon"], sc.sp_doy, sc.sp_hour)
        box.label(text="Yükseklik: %d° | Yön: %d°" % (round(math.degrees(el)), round(math.degrees(az))), icon='LIGHT_SUN')
        row = box.row(align=True)
        for txt, doy in (("21 Haz (Yaz)", 172), ("21 Eyl (Ekinoks)", 264), ("21 Ara (Kış)", 355)):
            row.operator("spatialpulse.season", text=txt).doy = doy
        box = lo.box()
        box.label(text="Architectural Maket & Render", icon='SHADING_RENDERED')
        box.operator("spatialpulse.floor_lines", icon='MESH_GRID')
        box.operator("spatialpulse.clay", icon='WORLD')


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


classes = (SP_OT_import, SP_OT_clear, SP_OT_season, SP_OT_floor_lines, SP_OT_clay, SP_PT_panel)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.sp_auto_sync = bpy.props.BoolProperty(name="Auto-Sync (Live Watch)", default=False, update=_auto_cb)
    bpy.types.Scene.sp_hour = bpy.props.FloatProperty(name="Hour", default=14.0, min=6.0, max=20.0, update=_sun_update_cb)
    bpy.types.Scene.sp_doy = bpy.props.IntProperty(
        name="Day of year", default=datetime.date.today().timetuple().tm_yday, min=1, max=366, update=_sun_update_cb)
    if _on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load)


def unregister():
    _state["auto"] = False
    if bpy.app.timers.is_registered(_timer):
        bpy.app.timers.unregister(_timer)
    if _on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load)
    for p in ("sp_auto_sync", "sp_hour", "sp_doy"):
        if hasattr(bpy.types.Scene, p):
            delattr(bpy.types.Scene, p)
    for c in reversed(classes):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
