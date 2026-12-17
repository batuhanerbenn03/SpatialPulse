# -*- coding: utf-8 -*-
"""SpatialPulse - QGIS to Blender Live Bridge (GPL-2.0).

Zero external dependencies: only the standard library and PyQGIS.
"""
import json
import math
import os
import re
import tempfile
import time

from qgis.core import (
    Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
    QgsMapRendererCustomPainterJob, QgsMapSettings, QgsPointXY, QgsProject,
    QgsRasterLayer, QgsRectangle, QgsVectorLayer,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QSize, QTimer
from qgis.PyQt.QtGui import QColor, QIcon, QImage, QPainter
from qgis.PyQt.QtWidgets import QMessageBox

try:  # Qt6 moved QAction to QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:  # pragma: no cover
    from qgis.PyQt.QtWidgets import QAction

BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "spatialpulse_bridge.json")
BRIDGE_PNG = os.path.join(tempfile.gettempdir(), "spatialpulse_basemap.png")
MAX_FEATURES_NO_PROMPT = 2000
MAX_BASEMAP_PX = 1536
MAX_GRID = 80
AUTO_RESET_M = 5000.0
_DEM_TYPES = tuple(getattr(Qgis.DataType, n) for n in ("Int16", "UInt16", "Int32", "UInt32", "Float32", "Float64")
                   if hasattr(Qgis.DataType, n))

HEIGHT_KEYS = ("yukseklik", "height", "h")
FLOOR_KEYS = ("kat", "kat_adedi", "floors", "building_levels", "levels")  # OSM building:levels -> building_levels
GREEN_WORDS = ("park", "yesil", "green")

_TR = str.maketrans({"İ": "I", "ı": "i", "Ş": "S", "ş": "s", "Ğ": "G", "ğ": "g",
                     "Ü": "U", "ü": "u", "Ö": "O", "ö": "o", "Ç": "C", "ç": "c"})


def sanitize_name(name):
    """Turkish characters -> ASCII, anything unsafe -> '_'."""
    s = re.sub(r"[^A-Za-z0-9_]+", "_", str(name).translate(_TR)).strip("_")
    return s or "layer"


def _replace_retry(tmp, dst):
    """os.replace with 3 attempts / 50 ms (WinError 32 when Blender reads the file)."""
    for attempt in range(3):
        try:
            os.replace(tmp, dst)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.05)


def atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    _replace_retry(tmp, path)


def utm_crs_for(lat, lon):
    zone = int((lon + 180.0) // 6.0) + 1
    zone = max(1, min(60, zone))
    return QgsCoordinateReferenceSystem("EPSG:%d" % ((32600 if lat >= 0 else 32700) + zone))


def _ring(pts, ax, ay):
    r = [[round(p.x() - ax, 3), round(p.y() - ay, 3)] for p in pts]
    if len(r) > 1 and r[0] == r[-1]:
        r.pop()
    return r


def _polygons(geom):
    """List of polygons, each a list of rings of QgsPointXY (Z/M dropped by asPolygon)."""
    out = []
    if geom is None or geom.isNull() or geom.isEmpty():
        return out
    for part in geom.asGeometryCollection():
        if part.type() == Qgis.GeometryType.Polygon:
            poly = part.asPolygon()
            if poly:
                out.append(poly)
    return out


class _Dem:
    """Single-band DEM sampler with NoData / NaN / Inf / < -500 filtering."""

    def __init__(self, raster, utm):
        self.provider = raster.dataProvider()
        self.xf = QgsCoordinateTransform(utm, raster.crs(), QgsProject.instance())
        self.extent = raster.extent()
        self.nodata = self.provider.sourceNoDataValue(1) if self.provider.sourceHasNoDataValue(1) else None

    def z(self, x, y):
        try:
            pt = self.xf.transform(QgsPointXY(x, y))
            if not self.extent.contains(pt):
                return None
            v, ok = self.provider.sample(pt, 1)
        except Exception:
            return None
        if not ok or v is None:
            return None
        v = float(v)
        if math.isnan(v) or math.isinf(v) or v < -500.0 or (self.nodata is not None and v == self.nodata):
            return None
        return v


class SpatialPulsePlugin:
    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.live_action = None
        self._live_layer = None
        self._live_signals = []
        self._debounce = QTimer()
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(400)
        self._debounce.timeout.connect(self._live_export)
        self.reset_anchor()

    # ------------------------------------------------------------------ UI
    def initGui(self):
        icon = QIcon(os.path.join(self.plugin_dir, "icon.png"))
        send = QAction(icon, "Send to Blender", self.iface.mainWindow())
        send.triggered.connect(lambda *_: self.export_active_layer())
        live = QAction(icon, "Live Edit Sync", self.iface.mainWindow())
        live.setCheckable(True)
        live.toggled.connect(self._toggle_live)
        reset = QAction(icon, "Reset Origin Anchor", self.iface.mainWindow())
        reset.triggered.connect(lambda *_: self.reset_anchor(notify=True))
        self.live_action = live
        self.actions = [send, live, reset]
        for a in self.actions:
            self.iface.addToolBarIcon(a)
            self.iface.addPluginToMenu("&SpatialPulse", a)
        self.iface.currentLayerChanged.connect(self._on_current_layer_changed)
        QgsProject.instance().layerWillBeRemoved.connect(self._on_layer_removed)
        QgsProject.instance().cleared.connect(self._on_project_cleared)

    def _on_project_cleared(self):
        self._unbind_live()
        self.reset_anchor()

    def unload(self):
        self._debounce.stop()
        self._unbind_live()
        for sig, slot in ((self.iface.currentLayerChanged, self._on_current_layer_changed),
                          (QgsProject.instance().layerWillBeRemoved, self._on_layer_removed),
                          (QgsProject.instance().cleared, self._on_project_cleared)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        for a in self.actions:
            self.iface.removeToolBarIcon(a)
            self.iface.removePluginMenu("&SpatialPulse", a)
        self.actions = []

    def _msg(self, text, level=None):
        self.iface.messageBar().pushMessage("SpatialPulse", text, level=level or Qgis.MessageLevel.Info, duration=4)

    # --------------------------------------------------------- anchor state
    def reset_anchor(self, notify=False):
        self.anchor = None          # (x, y) in UTM metres
        self.utm = None
        self.global_extent = None   # QgsRectangle in UTM metres
        self.sent_ids = set()
        if notify:
            self._msg("Origin anchor and cumulative extent reset.")

    # ---------------------------------------------------------- live editing
    def _toggle_live(self, checked):
        if checked:
            self._bind_live(self.iface.activeLayer())
        else:
            self._unbind_live()

    def _on_current_layer_changed(self, layer):
        if self.live_action is not None and self.live_action.isChecked():
            self._bind_live(layer)

    def _on_layer_removed(self, layer_id):
        lyr = self._live_layer
        if lyr is not None and not sip.isdeleted(lyr) and lyr.id() == layer_id:
            self._unbind_live()
        elif lyr is not None and sip.isdeleted(lyr):
            self._live_layer, self._live_signals = None, []

    def _bind_live(self, layer):
        self._unbind_live()
        if layer is not None and not sip.isdeleted(layer) and isinstance(layer, QgsVectorLayer):
            sigs = []
            for name in ("committedAttributeValuesChanges", "committedFeaturesAdded",
                         "committedGeometriesChanges", "committedGeometriesChanged"):
                sig = getattr(layer, name, None)
                if sig is not None:
                    sig.connect(self._on_commit)
                    sigs.append(sig)
            self._live_layer, self._live_signals = layer, sigs

    def _unbind_live(self):
        self._debounce.stop()
        layer = self._live_layer
        if layer is not None and not sip.isdeleted(layer):
            for sig in self._live_signals:
                try:
                    sig.disconnect(self._on_commit)
                except (TypeError, RuntimeError):
                    pass
        self._live_layer, self._live_signals = None, []

    def _on_commit(self, *args):
        self._debounce.start()

    def _live_export(self):
        layer = self._live_layer
        if layer is not None and not sip.isdeleted(layer):
            self._export(layer, interactive=False, use_selection=False)

    # ------------------------------------------------------------ public API
    def export_active_layer(self):
        """Public entry point (also for MCP / external agents)."""
        layer = self.iface.activeLayer()
        if layer is None or sip.isdeleted(layer) or not isinstance(layer, QgsVectorLayer):
            vecs = [l for l in QgsProject.instance().mapLayers().values() if isinstance(l, QgsVectorLayer)]
            if len(vecs) == 1:
                layer = vecs[0]
            else:
                kind = "raster" if isinstance(layer, QgsRasterLayer) else "no"
                self._msg("Active layer is %s vector layer. Select a vector layer (buildings, roads or trees)." % kind,
                          Qgis.MessageLevel.Warning)
                return False
        return self._export(layer, interactive=True)

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _field_map(layer):
        return {sanitize_name(n).lower(): n for n in layer.fields().names()}

    @staticmethod
    def _num(feat, fmap, keys):
        for k in keys:
            real = fmap.get(k)
            if real is None:
                continue
            try:
                v = float(str(feat[real]).replace(",", "."))
            except (TypeError, ValueError):
                continue
            if v > 0 and not math.isnan(v):
                return v
        return None

    def _find_dem(self, utm):
        root = QgsProject.instance().layerTreeRoot()
        for lyr in QgsProject.instance().mapLayers().values():
            if (isinstance(lyr, QgsRasterLayer) and lyr.isValid() and lyr.bandCount() == 1
                    and lyr.dataProvider().dataType(1) in _DEM_TYPES):  # Byte / ARGB32 imagery excluded
                node = root.findLayer(lyr.id())
                if node is not None and node.isVisible():
                    return lyr, _Dem(lyr, utm)
        return None, None

    # ---------------------------------------------------------------- export
    def _export(self, layer, interactive=True, use_selection=True):
        if layer is None or sip.isdeleted(layer) or not isinstance(layer, QgsVectorLayer):
            if interactive:
                self._msg("Select a vector layer first.", Qgis.MessageLevel.Warning)
            return False
        # Selection filter only for the manual button; live sync always sends the whole layer.
        sel = layer.selectedFeatureCount() if use_selection else 0
        count = sel if sel else layer.featureCount()
        if sel == 0 and count > MAX_FEATURES_NO_PROMPT:
            if not interactive:
                self._msg("Live sync skipped: %d features (select some or use Send)." % count, Qgis.MessageLevel.Warning)
                return False
            ans = QMessageBox.question(
                self.iface.mainWindow(), "SpatialPulse",
                "Layer has %d features and nothing is selected.\nSending may use a lot of RAM. Continue?" % count,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return False
        try:
            self._do_export(layer, sel)
        except Exception as exc:  # never crash QGIS
            self._msg("Export failed: %s" % exc, Qgis.MessageLevel.Critical)
            return False
        return True

    def _do_export(self, layer, sel):
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        proj = QgsProject.instance()
        feats = layer.selectedFeatures() if sel else list(layer.getFeatures())
        lname = sanitize_name(layer.name())
        gtype = layer.geometryType()

        # Any source CRS (5254, 2320, 4326, 3857, ...) -> metric UTM via the WGS84 centre.
        src = layer.crs() if layer.crs().isValid() else proj.crs()
        ext = layer.boundingBoxOfSelected() if sel else layer.extent()
        c = QgsCoordinateTransform(src, wgs, proj).transformBoundingBox(ext).center()
        if self.anchor is not None and self.utm is not None:
            cu = QgsCoordinateTransform(wgs, self.utm, proj).transform(c)
            if math.hypot(cu.x() - self.anchor[0], cu.y() - self.anchor[1]) > AUTO_RESET_M:
                self.reset_anchor()
                self._msg("New area is >5 km from the anchor: anchor reset automatically.")
        if self.utm is None:  # zone fixed by the first layer after a reset
            self.utm = utm_crs_for(c.y(), c.x())
        utm = self.utm
        xf = QgsCoordinateTransform(src, utm, proj)

        if gtype == Qgis.GeometryType.Point:
            category = "tree"
        elif gtype == Qgis.GeometryType.Line:
            category = "road"
        else:
            category = "green" if any(w in lname.lower() for w in GREEN_WORDS) else "building"

        # pass 1: transform, validate, collect
        fmap = self._field_map(layer)
        items, bbox = [], None
        for f in feats:
            try:
                g = QgsGeometry(f.geometry())
                if g.isNull() or g.isEmpty():
                    continue
                g.transform(xf)
                if category == "tree":
                    pts = g.asMultiPoint() if g.isMultipart() else [g.asPoint()]
                    items.append((f, pts, None))
                    for p in pts:
                        r = QgsRectangle(p, p)
                        bbox = QgsRectangle(r) if bbox is None else bbox.combineExtentWith(r) or bbox
                    continue
                if category == "road":
                    g = g.buffer(2.5, 4)
                g = g.makeValid()
                polys = _polygons(g)
                if not polys:
                    continue
                items.append((f, None, polys))
                r = g.boundingBox()
                if bbox is None:
                    bbox = QgsRectangle(r)
                else:
                    bbox.combineExtentWith(r)
            except Exception:
                continue  # isolate bad features
        if not items or bbox is None:
            self._msg("No exportable geometry in '%s'." % layer.name(), Qgis.MessageLevel.Warning)
            return

        if self.anchor is None:
            self.anchor = (bbox.center().x(), bbox.center().y())
        ax, ay = self.anchor
        if self.global_extent is None:
            self.global_extent = QgsRectangle(bbox)
        else:
            self.global_extent.combineExtentWith(bbox)
        self.sent_ids.add(layer.id())
        gext = self.global_extent

        dem_layer, dem = self._find_dem(utm)
        if dem_layer is not None:
            self.sent_ids.add(dem_layer.id())

        # pass 2: build JSON features
        out = []
        for f, pts, polys in items:
            try:
                if category == "tree":
                    plist = []
                    for p in pts:
                        z = dem.z(p.x(), p.y()) if dem else None
                        plist.append([round(p.x() - ax, 3), round(p.y() - ay, 3), round(z if z is not None else 0.0, 2)])
                    out.append({"id": str(f.id()), "height": 0.0, "base_z": 0.0, "skirt_depth": 0.0,
                                "rings": [], "points": plist})
                    continue
                h = self._num(f, fmap, HEIGHT_KEYS)
                if h is None:
                    k = self._num(f, fmap, FLOOR_KEYS)
                    h = k * 3.0 if k else 6.0
                for i, poly in enumerate(polys):
                    rings = [r for r in (_ring(rp, ax, ay) for rp in poly) if len(r) >= 3]
                    if not rings:
                        continue
                    base_z, skirt = 0.0, 0.0
                    if dem:
                        outer = poly[0]
                        step = max(1, len(outer) // 16)
                        zs = [z for z in (dem.z(p.x(), p.y()) for p in outer[::step]) if z is not None]
                        if zs:
                            base_z = round(sum(zs) / len(zs), 2)
                            if category == "building":
                                skirt = round(max(base_z - min(zs), 0.0) + 0.5, 2)
                    if category == "building":
                        height, base_z = h, base_z + 0.03   # anti z-fighting offsets (on true DEM level)
                    elif category == "green":
                        height, base_z = 0.08, base_z + 0.08
                    else:
                        height, base_z = 0.15, base_z + 0.15
                    out.append({"id": "%s_%d" % (f.id(), i), "height": height, "base_z": base_z,
                                "skirt_depth": skirt if category == "building" else 0.0, "rings": rings})
            except Exception:
                continue

        # terrain over the cumulative extent
        terrain = None
        if dem and gext.width() > 0 and gext.height() > 0:
            cols = rows = MAX_GRID
            grid = [[dem.z(gext.xMinimum() + gext.width() * i / (cols - 1),
                           gext.yMinimum() + gext.height() * j / (rows - 1))
                     for i in range(cols)] for j in range(rows)]
            valid = [z for row in grid for z in row if z is not None]
            if valid:
                fill = sum(valid) / len(valid)
                terrain = {"cols": cols, "rows": rows,
                           "min_x": round(gext.xMinimum() - ax, 3), "max_x": round(gext.xMaximum() - ax, 3),
                           "min_y": round(gext.yMinimum() - ay, 3), "max_y": round(gext.yMaximum() - ay, 3),
                           "z_grid": [round(z if z is not None else fill, 2) for row in grid for z in row]}

        has_basemap = self._render_basemap(gext, utm)

        center = QgsCoordinateTransform(utm, wgs, proj).transform(gext.center())
        meta = {
            "layer_uid": sanitize_name(layer.id()), "layer_name": layer.name(), "sanitized_name": lname,
            "geom_category": category, "crs": utm.authid(),
            "center_lat": round(center.y(), 7), "center_lon": round(center.x(), 7),
            "anchor_x": ax, "anchor_y": ay,
            "extent_width": gext.width(), "extent_height": gext.height(),
            "extent_min_x": round(gext.xMinimum() - ax, 3), "extent_min_y": round(gext.yMinimum() - ay, 3),
            "has_basemap": has_basemap, "has_terrain": terrain is not None, "timestamp": time.time(),
        }
        data = {"meta": meta, "features": out}
        if terrain:
            data["terrain"] = terrain
        atomic_write_json(BRIDGE_JSON, data)
        dem_txt = ("DEM: %s (%dx%d grid)" % (dem_layer.name(), terrain["cols"], terrain["rows"])
                   if terrain else ("DEM: %s has no valid cells here" % dem_layer.name() if dem_layer else "No DEM -> flat ground"))
        self._msg("Sent %d objects from '%s' to Blender. %s" % (len(out), layer.name(), dem_txt),
                  Qgis.MessageLevel.Success)

    def _render_basemap(self, extent, utm):
        layers = [l for l in self.iface.mapCanvas().layers() if l.id() not in self.sent_ids]
        w, h = extent.width(), extent.height()
        if not layers or w <= 0 or h <= 0:
            return False
        scale = MAX_BASEMAP_PX / max(w, h)
        size = QSize(max(1, int(w * scale)), max(1, int(h * scale)))
        ms = QgsMapSettings()
        ms.setLayers(layers)
        ms.setDestinationCrs(utm)
        ms.setOutputSize(size)
        ms.setExtent(extent)
        ms.setBackgroundColor(QColor(255, 255, 255))
        img = QImage(size, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(255, 255, 255))
        painter = QPainter(img)
        try:
            job = QgsMapRendererCustomPainterJob(ms, painter)
            job.start()
            job.waitForFinished()
        finally:
            painter.end()
        tmp = BRIDGE_PNG + ".tmp"
        if not img.save(tmp, "PNG"):
            return False
        _replace_retry(tmp, BRIDGE_PNG)
        return True
