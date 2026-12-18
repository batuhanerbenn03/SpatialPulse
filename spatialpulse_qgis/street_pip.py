# -*- coding: utf-8 -*-
"""SpatialPulse built-in Street PiP inspector (GPL-2.0). No other QGIS plugin needed.

Click / drag on the map: a floating, resizable PiP window shows the nearest free street photo (KartaView / Mapillary token)
looking the dragged way and the map shows the live view cone (FOV). [AI ile Kareyi Oku] grabs the PiP frame and sends it
to the free VLM chain; [Onayla] writes the read values to the building (height_src USER_VERIFIED, facade_src USER_VLM).
All decisions live in PipController (pure Python, unit tested); the Qt classes below are thin glue (not run headless).
"""
import html
import math

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsField,
                       QgsGeometry, QgsPointXY, QgsProject, QgsTask, QgsVectorLayer)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand
from qgis.PyQt.QtCore import QBuffer, QByteArray, QIODevice, QVariant, Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

try:
    from qgis.PyQt.QtWebEngineWidgets import QWebEngineView
except ImportError:  # pragma: no cover - QtWebEngine missing: photo opens in the browser, AI still works
    QWebEngineView = None

try:
    from . import twin
except ImportError:  # tests import the module by file path
    import twin

INT_FIELDS = ("window_cols", "floors_vlm")
DBL_FIELDS = ("height",)


class PipController:
    """Pure state machine behind the PiP window (no Qt): view -> photos -> grab -> VLM -> confirm."""

    def __init__(self, chain_fn, photo_fns, grab_fn=None, cache_dir=None, fov=90.0, rng=45.0):
        self.chain_fn, self.photo_fns, self.grab_fn, self.cache_dir = chain_fn, photo_fns, grab_fn, cache_dir
        self.fov, self.rng = fov, rng
        self.lon = self.lat = None
        self.heading = 0.0
        self.photos, self.idx, self.result, self.provider = [], 0, None, None

    def set_view(self, lon, lat, heading):
        self.lon, self.lat, self.heading = lon, lat, heading % 360.0
        self.result = None
        return twin.fov_polygon(lon, lat, self.heading, self.fov, self.rng)

    def refresh_photos(self):
        """Nearest photos to the point, those looking within +-35 deg of the dragged heading first."""
        view = {"lat": self.lat, "lon": self.lon, "heading": self.heading}
        found = []
        for fn in self.photo_fns:
            try:
                found += fn(self.lat, self.lon)
            except twin.FetchError:
                continue
        kx, ky = twin._kxy(self.lat)

        def key(p):
            d = math.hypot((p["lon"] - self.lon) * kx, (p["lat"] - self.lat) * ky)
            return (twin.angle_diff(p["heading"], view["heading"]) > twin.PHOTO_TOL, d)
        self.photos = sorted([p for p in found if p.get("url")], key=key)[:12]
        self.idx = 0
        return self.photos

    def current(self):
        return self.photos[self.idx] if self.photos else None

    def step(self, delta):
        if self.photos:
            self.idx = (self.idx + delta) % len(self.photos)
        return self.current()

    def grab_jpeg(self):
        """Frame of the PiP widget; falls back to the downloaded photo when grabbing is unavailable (no WebEngine)."""
        data = self.grab_fn() if self.grab_fn else None
        if data:
            return data
        p = self.current()
        if p is None:
            raise twin.FetchError("no street photo here")
        return twin.fetch_photo(p, self.cache_dir)

    def read(self, jpeg, area_m2, log=None):
        """AI ile Kareyi Oku: jpeg -> free VLM chain -> stage 1 + 2. Stores and returns the vlm dict."""
        self.result, self.provider = twin.read_frame(jpeg, self.chain_fn(), area_m2, log)
        return self.result

    def confirm(self, area_m2):
        """Onayla: -> props with height_src USER_VERIFIED / facade_src USER_VLM (None + reason when stage 2 refuses)."""
        if not self.result:
            return None, "nothing read yet"
        return twin.apply_user_vlm(self.result, area_m2)


def find_building(lon, lat, max_m=40.0):
    """Building feature under / nearest to the point among project building layers -> (layer, feature, ring_lonlat)."""
    wgs, proj, best = QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance(), None
    for lyr in proj.mapLayers().values():
        if not isinstance(lyr, QgsVectorLayer) or lyr.geometryType() != Qgis.GeometryType.Polygon:
            continue
        if lyr.customProperty("sp_kind") != "buildings" and not lyr.name().startswith("SP_Buildings"):
            continue
        src = lyr.crs() if lyr.crs().isValid() else proj.crs()
        to_layer, to_wgs = QgsCoordinateTransform(wgs, src, proj), QgsCoordinateTransform(src, wgs, proj)
        pt = QgsGeometry.fromPointXY(to_layer.transform(QgsPointXY(lon, lat)))
        scale = 111320.0 if src.isGeographic() else 1.0
        for f in lyr.getFeatures():
            g = f.geometry()
            if g.isNull():
                continue
            d = 0.0 if g.contains(pt) else g.distance(pt) * scale
            if d <= max_m and (best is None or d < best[0]):
                best = (d, lyr, f, to_wgs)
    if best is None:
        return None
    _, lyr, f, to_wgs = best
    g = QgsGeometry(f.geometry())
    g.transform(to_wgs)
    poly = g.asMultiPolygon()[0] if g.isMultipart() else g.asPolygon()
    ring = [(p.x(), p.y()) for p in poly[0][:-1]] if poly else []
    return (lyr, f, ring) if len(ring) >= 3 else None


def write_props(layer, fid, props):
    """Write twin props to a building feature, adding the missing fields to the layer first."""
    for key in props:
        if layer.fields().indexOf(key) < 0:
            kind = QVariant.Int if key in INT_FIELDS else QVariant.Double if key in DBL_FIELDS else QVariant.String
            layer.dataProvider().addAttributes([QgsField(key, kind)])
            layer.updateFields()
    changes = {layer.fields().indexOf(k): v for k, v in props.items() if layer.fields().indexOf(k) >= 0}
    layer.dataProvider().changeAttributeValues({fid: changes})
    layer.setCustomProperty("sp_kind", "buildings")
    layer.triggerRepaint()


class _ReadTask(QgsTask):
    """VLM call off the UI thread (frame already grabbed on the main thread)."""

    def __init__(self, ctl, jpeg, area, on_done):
        super().__init__("SpatialPulse: AI facade read", getattr(QgsTask, "Flag", QgsTask).CanCancel)
        self.ctl, self.jpeg, self.area, self.on_done, self.error, self.log = ctl, jpeg, area, on_done, None, []

    def run(self):
        try:
            if self.jpeg is None:
                self.jpeg = self.ctl.grab_jpeg()
            self.ctl.read(self.jpeg, self.area, self.log.append)
            return True
        except Exception as exc:  # never crash QGIS
            self.error = str(exc)
            return False

    def finished(self, ok):
        self.on_done(ok, self.error)


class PipTool(QgsMapToolEmitPoint):
    """Press = camera position, drag = look direction (map north = 0 deg, clockwise)."""

    def __init__(self, canvas, on_view):
        super().__init__(canvas)
        self.canvas_, self.on_view, self.start = canvas, on_view, None

    def _ll(self, p):
        xf = QgsCoordinateTransform(self.canvas_.mapSettings().destinationCrs(), QgsCoordinateReferenceSystem("EPSG:4326"),
                                    QgsProject.instance())
        q = xf.transform(p)
        return q.x(), q.y()

    def _heading(self, p):
        dx, dy = p.x() - self.start.x(), p.y() - self.start.y()
        return math.degrees(math.atan2(dx, dy)) % 360.0 if abs(dx) + abs(dy) > 0 else None

    def canvasPressEvent(self, e):
        self.start = self.toMapCoordinates(e.pos())
        lon, lat = self._ll(self.start)
        self.on_view(lon, lat, None, False)

    def canvasMoveEvent(self, e):
        if self.start is not None:
            h = self._heading(self.toMapCoordinates(e.pos()))
            if h is not None:
                lon, lat = self._ll(self.start)
                self.on_view(lon, lat, h, False)

    def canvasReleaseEvent(self, e):
        if self.start is not None:
            h = self._heading(self.toMapCoordinates(e.pos()))
            lon, lat = self._ll(self.start)
            self.on_view(lon, lat, h, True)
        self.start = None


class PipWindow(QDialog):
    """Floating bottom-right, resizable, closable street photo window with the AI read / confirm buttons."""

    def __init__(self, iface, ctl):
        super().__init__(iface.mainWindow(), Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.iface, self.ctl, self.building, self.band = iface, ctl, None, None
        self.setWindowTitle("SpatialPulse - Sokak / Street PiP")
        self.resize(460, 380)
        lay = QVBoxLayout(self)
        if QWebEngineView is not None:
            self.view = QWebEngineView()
            lay.addWidget(self.view, 1)
        else:
            self.view = None
            lay.addWidget(QLabel("QtWebEngine yok: foto tarayıcıda açılır / photo opens in the browser"), 1)
        nav = QHBoxLayout()
        self.prev, self.next = QPushButton("◀"), QPushButton("▶")
        self.info = QLabel("Haritada tıkla / sürükle (bakış yönü) — click / drag on the map")
        nav.addWidget(self.prev)
        nav.addWidget(self.info, 1)
        nav.addWidget(self.next)
        lay.addLayout(nav)
        self.read_btn = QPushButton("AI ile Kareyi Oku / Read frame with AI")
        self.ok_btn = QPushButton("Onayla / Confirm (USER_VERIFIED)")
        self.ok_btn.setEnabled(False)
        self.out = QLabel("")
        self.out.setWordWrap(True)
        lay.addWidget(self.read_btn)
        lay.addWidget(self.out)
        lay.addWidget(self.ok_btn)
        self.prev.clicked.connect(lambda *_: self._show(self.ctl.step(-1)))
        self.next.clicked.connect(lambda *_: self._show(self.ctl.step(1)))
        self.read_btn.clicked.connect(lambda *_: self.read())
        self.ok_btn.clicked.connect(lambda *_: self.confirm())

    def place(self):
        g = self.iface.mainWindow().geometry()
        self.move(g.right() - self.width() - 24, g.bottom() - self.height() - 48)

    def draw_cone(self, poly):
        canvas = self.iface.mapCanvas()
        if self.band is None:
            self.band = QgsRubberBand(canvas, Qgis.GeometryType.Polygon)
            self.band.setColor(QColor(255, 140, 0, 90))
            self.band.setWidth(2)
        xf = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), canvas.mapSettings().destinationCrs(),
                                    QgsProject.instance())
        self.band.setToGeometry(QgsGeometry.fromPolygonXY([[xf.transform(QgsPointXY(x, y)) for x, y in poly]]), None)

    def clear_cone(self):
        if self.band is not None:
            self.band.reset(Qgis.GeometryType.Polygon)

    def on_view(self, lon, lat, heading, final):
        if heading is None:
            heading = self.ctl.heading
        self.draw_cone(self.ctl.set_view(lon, lat, heading))
        if final:
            self.place()
            self.show()
            self.ctl.refresh_photos()
            self.building = find_building(lon, lat)
            self._show(self.ctl.current())

    def _show(self, photo):
        if photo is None:
            self.info.setText("Bu noktada ücretsiz sokak fotoğrafı yok / no free street photo here")
            return
        self.info.setText("%s  %d/%d  bakış %d°  (%s)" % (photo["src"], self.ctl.idx + 1, len(self.ctl.photos),
                                                         photo["heading"], "CC-BY-SA"))
        if self.view is not None:
            self.view.setHtml('<html><body style="margin:0;background:#111"><img src="%s" style="width:100%%"></body></html>'
                              % html.escape(photo["url"], quote=True))

    def _area(self):
        return twin.ring_area_m2(self.building[2]) if self.building else 200.0

    def read(self):
        jpeg = None
        if self.view is not None:  # grab on the main thread; falls back to the photo bytes inside the task
            try:
                buf, arr = QBuffer(), QByteArray()
                buf.setBuffer(arr)
                buf.open(QIODevice.OpenModeFlag.WriteOnly)
                self.view.grab().save(buf, "JPG", 88)
                jpeg = bytes(arr) or None
            except Exception:
                jpeg = None
        self.read_btn.setEnabled(False)
        self.out.setText("AI okuyor… / reading…")
        self._task = _ReadTask(self.ctl, jpeg, self._area(), self._read_done)
        QgsApplication.taskManager().addTask(self._task)

    def _read_done(self, ok, err):
        self.read_btn.setEnabled(True)
        if not ok:
            self.out.setText("Okunamadı / not readable: %s (veri değişmedi)" % err)
            self.ok_btn.setEnabled(False)
            return
        v = self.ctl.result
        self.out.setText("%s: %d kat/floors, %s %s, balkon %s, pencere kolon %d (%s), çatı %s, güven %.2f"
                         % (self.ctl.provider, v["floors"], v["facade_mat"], v["facade_hex"], v["balcony_type"],
                            v["window_cols"], v["window_style"], v["roof_type"], v["confidence"]))
        self.ok_btn.setEnabled(self.building is not None)
        if self.building is None:
            self.out.setText(self.out.text() + "\nBina bulunamadı / no building near the point")

    def confirm(self):
        props, why = self.ctl.confirm(self._area())
        if props is None:
            self.out.setText("Reddedildi / rejected: %s" % why)
            return
        lyr, feat, _ = self.building
        write_props(lyr, feat.id(), props)
        self.out.setText("Yazıldı / saved: %s height_src=USER_VERIFIED facade_src=USER_VLM" % lyr.name())
        self.ok_btn.setEnabled(False)
