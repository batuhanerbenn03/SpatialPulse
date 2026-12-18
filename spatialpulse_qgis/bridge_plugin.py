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
    NULL, Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry,
    QgsApplication, QgsMapRendererCustomPainterJob, QgsMapSettings, QgsPointXY, QgsProject,
    QgsRasterLayer, QgsRectangle, QgsSettings, QgsTask, QgsVectorLayer,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QRect, QSize, Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon, QImage, QPainter
from qgis.PyQt.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGroupBox, QLabel, QLineEdit, QMessageBox,
    QPushButton, QSpinBox, QVBoxLayout,
)

from . import fetchers, twin

try:  # Qt6 moved QAction to QtGui
    from qgis.PyQt.QtGui import QAction
except ImportError:  # pragma: no cover
    from qgis.PyQt.QtWidgets import QAction

BRIDGE_JSON = os.path.join(tempfile.gettempdir(), "spatialpulse_bridge.json")
BRIDGE_PNG = os.path.join(tempfile.gettempdir(), "spatialpulse_basemap.png")
MAX_FEATURES_NO_PROMPT = 2000
MAX_BASEMAP_PX = 1536
AUTO_RESET_M = 5000.0
_DEM_TYPES = tuple(getattr(Qgis.DataType, n) for n in ("Int16", "UInt16", "Int32", "UInt32", "Float32", "Float64")
                   if hasattr(Qgis.DataType, n))

HEIGHT_KEYS = ("yukseklik", "height", "h")
FLOOR_KEYS = ("kat", "kat_adedi", "floors", "building_levels", "levels")  # OSM building:levels -> building_levels
GREEN_WORDS = ("park", "yesil", "green")
WATER_WORDS = ("water", "deniz", "waterway")
KIND_CATEGORY = {"buildings": "building", "roads": "road", "trees": "tree", "parks": "green", "water": "water"}
WARN_EXTENT_DEG = 0.03   # fetch window larger than this asks for confirmation (RAM guard)
BIKE_W = {"cycleway": 2.0}
MAJOR = ("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential", "living_street")
SKIP_HW = ("proposed", "construction", "razed", "abandoned", "corridor", "elevator")
LAMP_STEP, MAX_DASH, MAX_LAMP, MAX_ZEBRA, TILE_M = 35.0, 6000, 800, 400, 60.0
FIELDS = {
    "buildings": "height:double&field=building_levels:double&field=roof_shape:string&field=roof_height:double"
                 "&field=material:string&field=name:string&field=building:string&field=is_part:integer"
                 "&field=height_src:string&field=shape_src:string&field=facade_src:string&field=facade_mat:string"
                 "&field=facade_hex:string&field=balcony_type:string&field=window_cols:integer"
                 "&field=window_style:string&field=roof_type:string&field=floors_vlm:integer",
    "roads": "highway:string&field=lanes:double&field=width:double&field=oneway:string&field=name:string"
             "&field=surface:string&field=tunnel:string&field=shape_src:string",
    "trees": "leaf_type:string&field=genus:string&field=species:string&field=height:double",
    "parks": "natural:string&field=leisure:string&field=landuse:string&field=name:string",
    "water": "natural:string&field=waterway:string&field=water:string&field=name:string",
}
FIELD_NAMES = {k: [p.split(":")[0].replace("field=", "") for p in v.split("&")] for k, v in FIELDS.items()}
LAYER_STYLE = {"buildings": "#c9c3b8", "parks": "#9ccf8f", "water": "#8cb8e6"}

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
    return QgsCoordinateReferenceSystem("EPSG:%d" % fetchers.utm_epsg(lat, lon))  # local metric zone (Izmir: 32635)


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
        self.px, self.py = raster.rasterUnitsPerPixelX() or 0.0, raster.rasterUnitsPerPixelY() or 0.0
        self.nodata = self.provider.sourceNoDataValue(1) if self.provider.sourceHasNoDataValue(1) else None

    def z(self, x, y):
        """Bilinear between the four nearest pixel centres (a 30 m DEM is a smooth surface, not a staircase)."""
        try:
            pt = self.xf.transform(QgsPointXY(x, y))
            if not self.extent.contains(pt):
                return None
        except Exception:
            return None
        if self.px > 0 and self.py > 0:
            u = (pt.x() - self.extent.xMinimum()) / self.px - 0.5
            v = (self.extent.yMaximum() - pt.y()) / self.py - 0.5
            i0, j0 = math.floor(u), math.floor(v)
            fx, fy = u - i0, v - j0
            vals = [self._raw(QgsPointXY(self.extent.xMinimum() + (i0 + di + 0.5) * self.px,
                                         self.extent.yMaximum() - (j0 + dj + 0.5) * self.py))
                    for dj in (0, 1) for di in (0, 1)]
            if all(q is not None for q in vals):
                return (vals[0] * (1 - fx) + vals[1] * fx) * (1 - fy) + (vals[2] * (1 - fx) + vals[3] * fx) * fy
        return self._raw(pt)

    def _raw(self, pt):
        try:
            v, ok = self.provider.sample(pt, 1)
        except Exception:
            return None
        if not ok or v is None:
            return None
        v = float(v)
        if math.isnan(v) or math.isinf(v) or v < -500.0 or (self.nodata is not None and v == self.nodata):
            return None
        return v


def _str(f, fmap, key):
    real = fmap.get(key)
    if real is None:
        return None
    v = f[real]
    if v is None or v == NULL or str(v).strip() == "":
        return None
    return str(v).strip()


def _buf(g, d, flat=True):
    try:
        return g.buffer(d, 4, Qgis.EndCapStyle.Flat if flat else Qgis.EndCapStyle.Round, Qgis.JoinStyle.Round, 2.0)
    except Exception:
        return g.buffer(d, 4)


def _rect_poly(cx, cy, ux, uy, half_len, half_w):
    """Rectangle polygon (list with one ring of QgsPointXY) centred (cx,cy), long axis unit vector (ux,uy)."""
    vx, vy = -uy, ux
    pts = [QgsPointXY(cx + ux * a + vx * b, cy + uy * a + vy * b)
           for a, b in ((-half_len, -half_w), (half_len, -half_w), (half_len, half_w), (-half_len, half_w))]
    return [pts]


def _unary(geoms):
    geoms = [g for g in geoms if g is not None and not g.isNull() and not g.isEmpty()]
    return QgsGeometry.unaryUnion(geoms) if geoms else None


class FetchDialog(QDialog):
    ITEMS = (("buildings", "Binalar / Buildings (OSM)"), ("roads", "Yollar / Roads (OSM)"),
             ("trees", "Ağaçlar / Trees (OSM)"), ("parks", "Yeşil alanlar / Parks (OSM)"),
             ("water", "Su / Water (OSM)"), ("dem", "Arazi / DEM (AWS Terrarium)"),
             ("basemap", "Harita zemini / Basemap texture"))

    PROVIDERS = ("google", "openrouter", "groq", "ollama")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("SpatialPulse - Fetch Real World Data")
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Map canvas extent will be downloaded / Harita görünümü indirilecek:"))
        self.boxes = {}
        for key, text in self.ITEMS:
            cb = QCheckBox(text)
            cb.setChecked(True)
            lay.addWidget(cb)
            self.boxes[key] = cb
        lay.addWidget(QLabel("Zemin dokusu / Basemap source"))
        self.tiles_combo = QComboBox()
        self.tiles_combo.addItems(["OSM Harita / OSM Map (varsayılan)", "Esri World Imagery (Uydu / Satellite)"])
        lay.addWidget(self.tiles_combo)
        self.ml_cb = QCheckBox("Eksik bina/yolları Overture/Microsoft ML'den tamamla (gerçek açık veri, ODbL) / Complete from Overture")
        self.ml_cb.setChecked(True)
        lay.addWidget(self.ml_cb)
        self.off_cb = QCheckBox("Projedeki Mevcut Vektör Katmanı Kullan (Öncelikli Resmi Veri) / Use project layer (official, wins over OSM/ML)")
        self.off_combo = QComboBox()
        self._off_layers = [l for l in QgsProject.instance().mapLayers().values()
                            if isinstance(l, QgsVectorLayer) and l.geometryType() == Qgis.GeometryType.Polygon
                            and not l.name().startswith("SP_")]
        self.off_combo.addItems([l.name() for l in self._off_layers])
        self.off_combo.setEnabled(False)
        self.off_cb.setEnabled(bool(self._off_layers))
        self.off_cb.toggled.connect(self.off_combo.setEnabled)
        lay.addWidget(self.off_cb)
        lay.addWidget(self.off_combo)
        self.twin_box = QGroupBox("Dijital İkiz Cephe Analizi (Sokak Görünümü + AI) / Digital twin facades (street photo + free AI)")
        self.twin_box.setCheckable(True)
        self.twin_box.setChecked(False)  # off by default: v4.3 behaviour unchanged
        tl = QVBoxLayout(self.twin_box)
        st = QgsSettings()
        self.twin_primary = QComboBox()
        self.twin_primary.addItems(["Google AI Studio - Gemini Flash (Önerilen: Yüksek Doğruluk & Sıfır RAM Yükü)",
                                    "OpenRouter - 72B VLM :free (Önerilen: Yüksek Doğruluk & Sıfır RAM Yükü)",
                                    "Groq Vision (ücretsiz)", "Yerel Ollama (yalnızca opsiyonel / çevrimdışı yedek, gizli)"])
        cur = str(st.value("SpatialPulse/twin/provider", "google") or "google")
        self.twin_primary.setCurrentIndex(self.PROVIDERS.index(cur) if cur in self.PROVIDERS else 0)
        tl.addWidget(self.twin_primary)
        self.twin_keys = {}
        for name, label in (("google", "Google AI Studio (Önerilen)"), ("openrouter", "OpenRouter (Önerilen)"), ("groq", "Groq")):
            le = QLineEdit(str(st.value("SpatialPulse/twin/key_" + name, "") or ""))
            le.setEchoMode(QLineEdit.EchoMode.Password)
            le.setPlaceholderText("%s API key (ücretsiz / free)" % label)
            btn = QPushButton("[Ücretsiz Anahtar Al]")
            btn.setStyleSheet("font-weight: bold;" if name in ("google", "openrouter") else "")
            btn.clicked.connect(lambda *_, u=twin.CLOUD[name]["keys_url"]: QDesktopServices.openUrl(QUrl(u)))
            row = QVBoxLayout()
            row.addWidget(le)
            row.addWidget(btn)
            tl.addLayout(row)
            self.twin_keys[name] = le
        self.twin_google = QLineEdit(str(st.value("SpatialPulse/twin/streetview_key", "") or ""))
        self.twin_google.setEchoMode(QLineEdit.EchoMode.Password)
        self.twin_google.setPlaceholderText("Google Maps Street View API anahtarı (Static+Metadata, faturalı hesap) - ayrı bir anahtar")
        gbtn = QPushButton("[Street View Anahtarı Al]")
        gbtn.clicked.connect(lambda *_: QDesktopServices.openUrl(QUrl("https://console.cloud.google.com/google/maps-apis/credentials")))
        tl.addWidget(self.twin_google)
        tl.addWidget(gbtn)
        self.twin_max = QSpinBox()
        self.twin_max.setRange(5, 250)
        self.twin_max.setValue(40)
        self.twin_max.setPrefix("Maks. Cephe Fotoğrafı Limiti: ")
        tl.addWidget(self.twin_max)
        warn = QLabel("Not: Google Street View API aylık $200 ücretsiz kredi sunar; kota aşımını önlemek için limit koyulmuştur. "
                      "Anahtar girilmezse %100 ücretsiz KartaView/Mapillary kullanılır.")
        warn.setWordWrap(True)
        tl.addWidget(warn)
        self.twin_mapillary = QLineEdit(str(st.value("SpatialPulse/twin/mapillary", "") or ""))
        self.twin_mapillary.setPlaceholderText("Mapillary token (ücretsiz, isteğe bağlı) - KartaView anahtarsız")
        tl.addWidget(self.twin_mapillary)
        tl.addWidget(QLabel("Tam otonom: Street View (varsa) -> KartaView -> Mapillary -> Gemini zinciri, arka planda. Street View Static "
                            "indirmeleri Google'da ücretlendirilebilir (çalıştırma başına en çok %d; kapsama yoksa indirilmez). "
                            "Google görüntüsü diske yazılmaz. Bulut seçilirse foto o servise gider; Ollama yereldir. "
                            "KartaView/Mapillary: CC-BY-SA." % twin.MAX_TWIN))
        lay.addWidget(self.twin_box)
        lay.addWidget(QLabel("Yükseklik Modu / Height Source"))
        self.combo = QComboBox()
        self.combo.addItems(["Otomatik Uydu (GHSL/DSM) + Kentsel Analiz (Önerilen)",
                             "Sadece Ham OSM Verisi (Eksikler Sabit 6m)", "Manuel Kat Sayısı Gir"])
        self.spin = QSpinBox()
        self.spin.setRange(1, 30)
        self.spin.setValue(5)
        self.spin.setSuffix(" kat / floors")
        self.spin.setEnabled(False)
        self.combo.currentIndexChanged.connect(lambda i: self.spin.setEnabled(i == 2))
        lay.addWidget(self.combo)
        lay.addWidget(self.spin)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def selected(self):
        return [k for k, cb in self.boxes.items() if cb.isChecked()]

    def twin_cfg(self):
        """None when off; else {chain, mapillary} (keys are stored in QgsSettings, never in the project)."""
        if not self.twin_box.isChecked():
            return None
        st = QgsSettings()
        keys = {k: le.text().strip() for k, le in self.twin_keys.items()}
        for k, v in keys.items():
            st.setValue("SpatialPulse/twin/key_" + k, v)
        st.setValue("SpatialPulse/twin/provider", self.PROVIDERS[self.twin_primary.currentIndex()])
        st.setValue("SpatialPulse/twin/mapillary", self.twin_mapillary.text().strip())
        st.setValue("SpatialPulse/twin/streetview_key", self.twin_google.text().strip())
        primary = self.PROVIDERS[self.twin_primary.currentIndex()]
        return {"chain": twin.build_chain(primary, keys), "mapillary": self.twin_mapillary.text().strip(),
                "google": self.twin_google.text().strip(), "max_photos": self.twin_max.value()}

    def ml_enabled(self):
        return self.ml_cb.isChecked()

    def official_layer(self):
        if self.off_cb.isChecked() and self.off_cb.isEnabled() and self._off_layers:
            return self._off_layers[self.off_combo.currentIndex()]
        return None

    def tile_source(self):
        return "esri" if self.tiles_combo.currentIndex() == 1 else "osm"

    def mode(self):  # 1 auto (DSM/GHSL + urban estimate), 2 raw OSM (6 m), 3 manual floors
        return self.combo.currentIndex() + 1

    def floors(self):
        return self.spin.value()


class _Cancelled(Exception):
    pass


def _clip_items(items, bbox, kind):
    """Clip fetched WGS84 items to the fetch bbox so every layer (and the DEM grid built from them) shares one extent.
    Buildings are kept whole when their centroid is inside (no sliced footprints)."""
    w, s, e, n = bbox
    rect = QgsGeometry.fromRect(QgsRectangle(w, s, e, n))
    out = []
    for it in items:
        gt, c = it["gtype"], it["coords"]
        if gt == "Point":
            if w <= c[0] <= e and s <= c[1] <= n:
                out.append(it)
            continue
        try:
            if gt == "Polygon":
                g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in r + [r[0]]] for r in c])
                if kind == "buildings":
                    cen = g.centroid()
                    p = cen.asPoint() if not cen.isNull() else None
                    if p is None or (w <= p.x() <= e and s <= p.y() <= n):
                        out.append(it)
                    continue
            else:
                g = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in c])
            cg = g.makeValid().intersection(rect) if gt == "Polygon" else g.intersection(rect)
            if cg is None or cg.isNull() or cg.isEmpty():
                continue
            for part in _singles(cg):
                if gt == "Polygon" and part.type() == Qgis.GeometryType.Polygon:
                    rings = [[(p.x(), p.y()) for p in r[:-1]] for r in part.asPolygon()]
                    out.append(dict(it, coords=[r for r in rings if len(r) >= 3]))
                elif gt == "LineString" and part.type() == Qgis.GeometryType.Line:
                    out.append(dict(it, coords=[(p.x(), p.y()) for p in part.asPolyline()]))
        except Exception:
            out.append(it)  # never lose data because of a clip failure
    return out


def _singles(g):
    """Flatten nested collections/multiparts into single-part geometries."""
    out = []
    for part in g.asGeometryCollection():
        if part.isMultipart() and part.constGet().partCount() > 1:
            out += [QgsGeometry(sub.clone()) for sub in part.constGet().parts()]
        else:
            out.append(part)
    return out


def _stitch(tiles):
    """(z, x0, y0, x1, y1, {(x, y): bytes}) -> (QImage mosaic, (left, bottom, right, top) in EPSG:3857 metres)."""
    z, x0, y0, x1, y1, data = tiles
    left, top = fetchers.tile_bounds_merc(x0, y0, z)[0], fetchers.tile_bounds_merc(x0, y0, z)[3]
    right, bottom = fetchers.tile_bounds_merc(x1, y1, z)[2], fetchers.tile_bounds_merc(x1, y1, z)[1]
    mosaic = QImage((x1 - x0 + 1) * 256, (y1 - y0 + 1) * 256, QImage.Format.Format_ARGB32)
    mosaic.fill(QColor(235, 235, 232))
    pnt = QPainter(mosaic)
    try:
        for (x, y), raw in data.items():
            tile = QImage.fromData(raw)
            if not tile.isNull():
                pnt.drawImage((x - x0) * 256, (y - y0) * 256, tile)
    finally:
        pnt.end()
    return mosaic, (left, bottom, right, top)


class _FetchTask(QgsTask):
    """Background download (stdlib only, no QGIS objects touched): Overpass + parse + Terrarium DEM GeoTIFF."""

    def __init__(self, bbox, kinds, want_dem, need_roads, on_done, want_tiles=False, tile_source="osm", want_ml=False, twin_cfg=None, skip_rings=None, cache_dir=None):
        super().__init__("SpatialPulse: OSM + DEM", getattr(QgsTask, "Flag", QgsTask).CanCancel)
        self.bbox, self.kinds, self.want_dem, self.need_roads, self.on_done = bbox, kinds, want_dem, need_roads, on_done
        self.want_tiles, self.tiles, self.tile_source = want_tiles, None, tile_source
        self.want_ml, self.ml = want_ml, None
        self.twin_cfg, self.skip_rings, self.cache_dir, self.twin_stats = twin_cfg, skip_rings or [], cache_dir, None
        self.osm, self.roads_est, self.dem_pack, self.errors, self.cancelled = None, [], None, [], False
        self._n = 0

    def _tick(self):
        if self.isCanceled():
            raise _Cancelled()
        self._n = min(99, self._n + 1)
        self.setProgress(self._n)

    def run(self):
        try:
            if self.kinds:
                try:
                    js = fetchers.fetch_overpass(fetchers.build_query(self.bbox, self.kinds), progress=self._tick)
                    self.osm = fetchers.parse_overpass(js, self.kinds)
                    if self.need_roads:
                        rj = fetchers.fetch_overpass(fetchers.build_query(self.bbox, ["roads"]), progress=self._tick)
                        self.roads_est = fetchers.parse_overpass(rj, ["roads"])["roads"]
                except fetchers.FetchError as exc:
                    self.errors.append("OSM download failed: %s" % exc)
            if self.want_dem:
                try:
                    ww, hh, rows, mb = fetchers.fetch_terrarium(self.bbox, progress=self._tick)
                    path = os.path.join(tempfile.gettempdir(), "spatialpulse_dem_%d.tif" % int(time.time()))
                    self.dem_pack = fetchers.write_geotiff(path, ww, hh, rows, mb)
                except fetchers.FetchError as exc:
                    self.errors.append("DEM download failed: %s" % exc)
            if self.want_tiles:
                try:
                    self.tiles = fetchers.fetch_osm_tiles(self.bbox, progress=self._tick, source=self.tile_source)
                except fetchers.FetchError as exc:
                    self.errors.append("Basemap download failed: %s" % exc)
            if self.want_ml:  # real Overture data only; any failure -> OSM-only, nothing is invented
                try:
                    themes = [t for t in ("buildings", "roads") if t in self.kinds]
                    self.ml = fetchers.fetch_overture(self.bbox, themes, progress=self._tick) if themes else None
                except Exception as exc:
                    self.ml = None
                    self.errors.append("Overture unavailable, continuing with OSM only: %s" % exc)
            if self.twin_cfg and self.osm and "buildings" in self.kinds:  # street photo + free VLM; failures keep v4.3 data
                try:
                    roads = self.osm.get("roads") if "roads" in self.kinds else self.roads_est
                    cfg = self.twin_cfg
                    fns = twin.build_sources(cfg.get("google", ""), cfg.get("mapillary", ""))
                    todo = fetchers.drop_intersecting(self.osm["buildings"], self.skip_rings)  # official footprints win
                    self.twin_stats = twin.enrich_buildings(todo, roads or [], fns, cfg["chain"], self.cache_dir,
                                                            cancel=self.isCanceled, max_photos=cfg.get("max_photos"), log=lambda m: len(self.errors) < 8 and self.errors.append("Twin: " + m[:160]))
                except Exception as exc:
                    self.errors.append("Digital twin skipped, v4.3 data kept: %s" % exc)
            return True
        except _Cancelled:
            self.cancelled = True
            return False
        except Exception as exc:
            self.errors.append("Fetch failed: %s" % exc)
            return False

    def finished(self, ok):  # main thread
        self.on_done(ok)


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
        self._is_updating_src = False  # lock: our own height_src write must not re-trigger the loop
        self._attr_sig = None
        self._task = None           # running _FetchTask (QgsTask)
        self.fetch_bbox = None      # (w, s, e, n) of the last successful fetch: exports are clipped to it
        self.tiles = None           # OSM basemap tiles of the last fetch (z, x0, y0, x1, y1, {(x, y): png})
        self._clip = None           # QgsGeometry rect (UTM) active during one export
        self._geo = {}              # cross-layer zones of one export (asph/walk/med/park/bld_buf)
        self.reset_anchor()

    # ------------------------------------------------------------------ UI
    def initGui(self):
        icon = QIcon(os.path.join(self.plugin_dir, "icon.png"))
        fetch = QAction(icon, "1. Fetch Real World Data", self.iface.mainWindow())
        fetch.triggered.connect(lambda *_: self.fetch_real_world())
        send = QAction(icon, "2. Send to Blender", self.iface.mainWindow())
        send.triggered.connect(lambda *_: self.send_to_blender())
        live = QAction(icon, "3. Live Edit Sync", self.iface.mainWindow())
        live.setCheckable(True)
        live.toggled.connect(self._toggle_live)
        reset = QAction(icon, "Reset Origin Anchor", self.iface.mainWindow())
        reset.triggered.connect(lambda *_: self.reset_anchor(notify=True))
        pip = QAction(icon, "4. Sokak Denetçisi (PiP) / Street PiP", self.iface.mainWindow())
        pip.setCheckable(True)
        pip.toggled.connect(self._toggle_pip)
        self.pip_action, self._pip, self._pip_tool = pip, None, None
        self.live_action = live
        self.actions = [fetch, send, live, reset, pip]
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
        if self._task is not None and not sip.isdeleted(self._task):
            self._task.cancel()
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
        self.iface.messageBar().pushMessage("SpatialPulse", text, level=level or Qgis.MessageLevel.Info, duration=6)

    # --------------------------------------------------------- anchor state
    def reset_anchor(self, notify=False):
        self.anchor = None          # (x, y) in UTM metres
        self.utm = None
        self.global_extent = None   # QgsRectangle in UTM metres
        self.sent_ids = set()
        if notify:
            self._msg("Origin anchor and cumulative extent reset.")

    # ---------------------------------------------------------- live editing
    def _toggle_pip(self, checked):
        """Built-in PiP street inspector (street_pip.py); lazy import so QtWebEngine problems never break the plugin."""
        canvas = self.iface.mapCanvas()
        if not checked:
            if self._pip is not None:
                self._pip.clear_cone()
                self._pip.hide()
            if self._pip_tool is not None:
                canvas.unsetMapTool(self._pip_tool)
            return
        try:
            from . import street_pip
            st = QgsSettings()
            keys = {k: str(st.value("SpatialPulse/twin/key_" + k, "") or "") for k in twin.CLOUD}
            primary = str(st.value("SpatialPulse/twin/provider", "google") or "google")
            fns = twin.build_sources(str(st.value("SpatialPulse/twin/streetview_key", "") or ""),
                                     str(st.value("SpatialPulse/twin/mapillary", "") or ""))
            ctl = street_pip.PipController(lambda: twin.build_chain(primary, keys), fns,
                                           cache_dir=os.path.join(self.plugin_dir, "cache", "facades"))
            self._pip = street_pip.PipWindow(self.iface, ctl)
            self._pip_tool = street_pip.PipTool(canvas, self._pip.on_view)
            canvas.setMapTool(self._pip_tool)
        except Exception as exc:  # never crash QGIS
            self._msg("Street PiP unavailable: %s" % exc, Qgis.MessageLevel.Critical)
            self.pip_action.setChecked(False)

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
            self._attr_sig = getattr(layer, "committedAttributeValuesChanges", None)
            if self._attr_sig is not None:
                self._attr_sig.connect(self._on_attr_changes)

    def _unbind_live(self):
        self._debounce.stop()
        layer = self._live_layer
        if self._attr_sig is not None and layer is not None and not sip.isdeleted(layer):
            try:
                self._attr_sig.disconnect(self._on_attr_changes)
            except (TypeError, RuntimeError):
                pass
        self._attr_sig = None
        if layer is not None and not sip.isdeleted(layer):
            for sig in self._live_signals:
                try:
                    sig.disconnect(self._on_commit)
                except (TypeError, RuntimeError):
                    pass
        self._live_layer, self._live_signals = None, []

    def _on_commit(self, *args):
        if not self._is_updating_src:
            self._debounce.start()

    def _on_attr_changes(self, layer_id, changes):
        """A committed height/floors edit marks that building height_src=USER_VERIFIED (lock-guarded)."""
        layer = self._live_layer
        if self._is_updating_src or layer is None or sip.isdeleted(layer) or layer.id() != layer_id:
            return
        fmap = self._field_map(layer)
        fields = layer.fields()
        si, hi = fields.indexOf(fmap.get("height_src", "")), fields.indexOf(fmap.get("height", ""))
        if si < 0:
            return
        upd = {}
        for fid, vals in changes.items():
            names = [fields.at(i).name() for i in vals]
            cur = _str(layer.getFeature(fid), fmap, "height_src")
            if fetchers.should_mark_verified(names, cur, False):
                u = {si: "USER_VERIFIED"}
                low = {n.lower() for n in names}
                if hi >= 0 and low & set(fetchers.FLOOR_EDIT_FIELDS) and not low & set(fetchers.HEIGHT_EDIT_FIELDS):
                    for i, value in vals.items():
                        if fields.at(i).name().lower() in fetchers.FLOOR_EDIT_FIELDS:
                            floor_count = fetchers._num(value)
                            if floor_count is not None:
                                u[hi] = floor_count * 3.0
                            break
                upd[fid] = u
        if upd:
            self._is_updating_src = True
            try:
                layer.dataProvider().changeAttributeValues(upd)
                layer.triggerRepaint()
            except Exception as exc:
                self._msg("Could not mark USER_VERIFIED: %s" % exc, Qgis.MessageLevel.Warning)
            finally:
                self._is_updating_src = False
            self._debounce.start()

    def _live_export(self):
        layer = self._live_layer
        if layer is not None and not sip.isdeleted(layer):
            self._export(layer, interactive=False, use_selection=False)  # live sync always sends the whole layer

    # ------------------------------------------------------- real-world fetch
    def _canvas_bbox(self):
        canvas = self.iface.mapCanvas()
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        r = QgsCoordinateTransform(canvas.mapSettings().destinationCrs(), wgs, QgsProject.instance()
                                   ).transformBoundingBox(canvas.extent())
        return (r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum())

    def _add_layer(self, layer, kind):
        proj = QgsProject.instance()
        for old in proj.mapLayersByName(layer.name()):
            proj.removeMapLayer(old.id())
        layer.setCustomProperty("sp_kind", kind)
        col = LAYER_STYLE.get(kind)
        if col:
            try:
                layer.renderer().symbol().setColor(QColor(col))
            except Exception:
                pass
        proj.addMapLayer(layer)

    @staticmethod
    def _make_layer(kind, gtype, name, items):
        lyr = QgsVectorLayer("%s?crs=epsg:4326&field=%s" % (gtype, FIELDS[kind]), name, "memory")
        feats = []
        for it in items:
            f = QgsFeature(lyr.fields())
            if it["gtype"] == "Polygon":
                g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in r + [r[0]]] for r in it["coords"]])
            elif it["gtype"] == "LineString":
                g = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in it["coords"]])
            else:
                g = QgsGeometry.fromPointXY(QgsPointXY(*it["coords"]))
            f.setGeometry(g)
            f.setAttributes([it["props"].get(n) for n in FIELD_NAMES[kind]])
            feats.append(f)
        lyr.dataProvider().addFeatures(feats)
        lyr.updateExtents()
        return lyr

    def _find_dsm(self):
        """Visible single-band raster named *dsm* / *ghsl* / *built_h*: (layer, wgs->layer xf, is_dsm, (dem, xf)|None)."""
        proj, root = QgsProject.instance(), QgsProject.instance().layerTreeRoot()
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        for lyr in proj.mapLayers().values():
            nm = lyr.name().lower()
            if (isinstance(lyr, QgsRasterLayer) and lyr.isValid() and lyr.bandCount() == 1 and lyr.name() != "SP_Auto_DEM"
                    and any(w in nm for w in ("dsm", "ghsl", "built_h", "building_height"))):
                node = root.findLayer(lyr.id())
                if node is not None and node.isVisible():
                    dem = proj.mapLayersByName("SP_Auto_DEM")
                    dem = (dem[0], QgsCoordinateTransform(wgs, dem[0].crs(), proj)) if dem else None
                    return lyr, QgsCoordinateTransform(wgs, lyr.crs(), proj), "dsm" in nm, dem
        return None

    @staticmethod
    def _sample_dsm(dsm, pt):
        lyr, xf, is_dsm, dem = dsm

        def val(layer, tr):
            try:
                q = tr.transform(pt)
            except Exception:
                return None
            if not layer.extent().contains(q):
                return None
            v, ok = layer.dataProvider().sample(q, 1)
            if not ok or v is None or math.isnan(float(v)) or float(v) < -500:
                return None
            return float(v)

        v = val(lyr, xf)
        if v is not None and is_dsm and dem is not None:  # DSM is a surface level: height = DSM - terrain
            d = val(dem[0], dem[1])
            v = None if d is None else v - d
        return v

    def _estimate_heights(self, items, roads, mode, floors, bbox, step):
        """height + height_src + shape_src per OSM building (area in metric UTM, never degrees)."""
        wgs, proj = QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()
        utm = utm_crs_for((bbox[1] + bbox[3]) / 2, (bbox[0] + bbox[2]) / 2)
        to_utm = QgsCoordinateTransform(wgs, utm, proj)
        segs, dsm, counts = [], None, {}
        if mode == 1:
            for r in roads:
                pts = [to_utm.transform(QgsPointXY(x, y)) for x, y in r["coords"]]
                segs.append((r["props"].get("highway"), [(p.x(), p.y()) for p in pts]))
            dsm = self._find_dsm()
        for i, it in enumerate(items):
            if i % 25 == 0:
                step(None, 0)
            p = it["props"]
            if p.get("facade_src") in twin.TWIN_SRC:  # twin already fixed height + provenance (real or VLM_VERIFIED)
                counts[p["height_src"]] = counts.get(p["height_src"], 0) + 1
                p["shape_src"] = fetchers.decide_shape_src(p.get("roof_shape"), p["height_src"])
                continue
            area, dsm_h, rc = 0.0, None, None
            if mode == 1 and not p.get("height") and not p.get("building_levels"):
                g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in rg + [rg[0]]] for rg in it["coords"]]).makeValid()
                pt = g.pointOnSurface()
                if pt is None or pt.isNull() or pt.isEmpty():
                    pt = g.centroid()
                pxy = pt.asPoint()
                if dsm is not None:
                    dsm_h = self._sample_dsm(dsm, pxy)
                gu = QgsGeometry(g)
                gu.transform(to_utm)
                area = gu.area()
                pu = to_utm.transform(pxy)
                rc = fetchers.nearest_road_class(pu.x(), pu.y(), segs)
            h, src = fetchers.decide_height(p.get("height"), p.get("building_levels"), mode, floors, dsm_h, area, rc)
            if h is not None:
                p["height"] = h
            p["height_src"] = src
            p["shape_src"] = fetchers.decide_shape_src(p.get("roof_shape"), src)
            counts[src] = counts.get(src, 0) + 1
        return counts

    def fetch_real_world(self):
        """Toolbar 1: download OSM (Overpass) + AWS Terrarium DEM for the canvas extent into SP_* layers."""
        dlg = FetchDialog(self.iface.mainWindow())
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False
        want = dlg.selected()
        if not want:
            return False
        mode, floors, official, twin_cfg = dlg.mode(), dlg.floors(), dlg.official_layer(), dlg.twin_cfg()
        w, s, e, n = bbox = self._canvas_bbox()
        kw, kh = (e - w) * 111.32 * math.cos(math.radians((s + n) / 2)), (n - s) * 110.57
        if e - w > WARN_EXTENT_DEG or n - s > WARN_EXTENT_DEG:
            ans = QMessageBox.question(
                self.iface.mainWindow(), "SpatialPulse",
                "The visible area is about %.1f x %.1f km (limit ~%.0f m).\nDownload and 3D data may use a lot of RAM. "
                "Continue?\nGörünen alan %.1f x %.1f km, RAM yetmeyebilir. Devam?"
                % (kw, kh, WARN_EXTENT_DEG * 111320 * math.cos(math.radians((s + n) / 2)), kw, kh),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if ans != QMessageBox.StandardButton.Yes:
                return False
        kinds = [k for k in want if k in fetchers.KINDS]
        if self._task is not None:
            self._msg("A download is already running / Zaten bir indirme sürüyor.", Qgis.MessageLevel.Warning)
            return False
        fetchers.NOTES.clear()
        need_roads = "buildings" in kinds and "roads" not in kinds and (mode == 1 or bool(twin_cfg) or dlg.ml_enabled())  # road classes for the urban estimate
        task = _FetchTask(bbox, kinds, "dem" in want, need_roads, want_tiles="basemap" in want, tile_source=dlg.tile_source(), want_ml=dlg.ml_enabled(), twin_cfg=twin_cfg, skip_rings=self._official_rings(official),
                          cache_dir=os.path.join(self.plugin_dir, "cache", "facades"), on_done=
                          lambda ok, t=None: self._fetch_done(self._task, ok, bbox, kinds, mode, floors, official))
        self._task = task
        self._msg("Downloading in background (see QGIS task manager) / Arka planda indiriliyor...")
        QgsApplication.taskManager().addTask(task)
        return True

    def _fetch_done(self, task, ok, bbox, kinds, mode, floors, official=None):
        """Main thread, after the QgsTask finished: build SP_* layers only if everything succeeded (no partials)."""
        self._task = None
        errors = list(task.errors)
        if task.cancelled or (not ok and not errors):
            self._msg("Download cancelled - nothing was added. / İptal edildi.", Qgis.MessageLevel.Warning)
            return
        counts = {}
        if task.tiles:
            self.tiles = task.tiles  # stitched at export time
            self._msg("Basemap: %s" % ("Imagery (c) Esri, Maxar, Earthstar Geographics" if task.tile_source == "esri"
                                      else "Map data (c) OpenStreetMap contributors"))
        try:
            osm = task.osm
            off_rings = self._official_rings(official)
            if official is not None:
                self._mark_official(official)
                self._msg("Resmi katman önceliği / Official layer wins: %s (%d footprints)" % (official.name(), len(off_rings)))
            if osm is not None:
                if off_rings and "buildings" in kinds:
                    osm["buildings"] = fetchers.drop_intersecting(osm["buildings"], off_rings)
                if "buildings" in kinds:
                    counts = self._estimate_heights(osm["buildings"], osm["roads"] if "roads" in kinds else task.roads_est,
                                                    mode, floors, bbox, lambda *a, **k: None)
                names = {"buildings": "SP_Buildings", "roads": "SP_Roads", "trees": "SP_Trees",
                         "parks": "SP_Parks", "water": "SP_Water"}
                gt = {"buildings": "Polygon", "roads": "LineString", "trees": "Point", "parks": "Polygon",
                      "water": "Polygon"}
                made = []
                for k in kinds:
                    items = _clip_items(osm[k], bbox, k)  # every layer shares exactly the selected bbox
                    if k == "water":  # rivers/streams are lines: separate layer, buffered at export time
                        lines = [i for i in items if i["gtype"] == "LineString"]
                        items = [i for i in items if i["gtype"] == "Polygon"]
                        if lines:
                            made.append((self._make_layer(k, "LineString", "SP_Waterways", lines), k))
                    if items:
                        made.append((self._make_layer(k, gt[k], names[k], items), k))
                made += self._ml_layers(task, osm, kinds, bbox, mode, floors, off_rings)
                for lyr, k in made:
                    self._add_layer(lyr, k)
                self.fetch_bbox = bbox
                if "roads" in kinds:
                    self._msg("Roads by class: %s" % ", ".join("%s=%d" % kv for kv in sorted(fetchers.class_counts(osm["roads"]).items())))
                self._msg("OSM downloaded (%s)%s." % (", ".join("%s:%d" % (k, len(osm[k])) for k in kinds),
                          (" heights: " + ", ".join("%s=%d" % kv for kv in sorted(counts.items()))) if counts else ""),
                          Qgis.MessageLevel.Success)
            if task.twin_stats:
                st = task.twin_stats
                self._msg("Dijital ikiz: %d bina doğrulandı (STREET_VLM), %d denendi, %d atlandı. Foto: KartaView/Mapillary CC-BY-SA; "
                          "hiçbir değer uydurulmadı." % (st["verified"], st["tried"], st["skipped"]), Qgis.MessageLevel.Info)
            if task.dem_pack:
                dem = QgsRasterLayer(task.dem_pack, "SP_Auto_DEM")
                if dem.isValid():
                    proj = QgsProject.instance()
                    for old in proj.mapLayersByName("SP_Auto_DEM"):
                        proj.removeMapLayer(old.id())
                    proj.addMapLayer(dem)
                    self._msg("AWS Terrarium DEM added (SP_Auto_DEM).", Qgis.MessageLevel.Success)
                else:
                    errors.append("DEM GeoTIFF could not be loaded")
        except Exception as exc:  # never crash QGIS
            self._msg("Fetch failed: %s" % exc, Qgis.MessageLevel.Critical)
            return
        for text in errors + list(fetchers.NOTES):
            self._msg(text, Qgis.MessageLevel.Warning)

    @staticmethod
    def _official_rings(layer):
        """Outer rings (lon, lat) of the user's official polygon layer (priority over OSM and ML)."""
        if layer is None:
            return []
        xf = QgsCoordinateTransform(layer.crs() if layer.crs().isValid() else QgsProject.instance().crs(),
                                    QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance())
        rings = []
        for f in layer.getFeatures():
            try:
                g = QgsGeometry(f.geometry())
                g.transform(xf)
                polys = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
                rings += [[(p.x(), p.y()) for p in pg[0][:-1]] for pg in polys if pg and len(pg[0]) > 3]
            except Exception:
                continue
        return rings

    @staticmethod
    def _mark_official(layer):
        layer.setCustomProperty("sp_kind", "buildings")
        layer.setCustomProperty("sp_official", True)

    @staticmethod
    def _trim_ml_buildings(items, road_items, bbox):
        """ML footprints must not sit on the carriageway: difference against the buffered road centrelines (metric UTM,
        half road_width, flat caps); remnants < 15 m2 are dropped; multi-part results become separate footprints.
        Official / OSM buildings are never trimmed (they have priority). No roads -> unchanged."""
        if not items or not road_items:
            return items
        wgs, proj = QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()
        utm = utm_crs_for((bbox[1] + bbox[3]) / 2, (bbox[0] + bbox[2]) / 2)
        to_u, to_w = QgsCoordinateTransform(wgs, utm, proj), QgsCoordinateTransform(utm, wgs, proj)
        bufs = []
        for r in road_items:
            hw = (r["props"].get("highway") or "").lower()
            if r["gtype"] != "LineString" or hw in SKIP_HW:
                continue
            width = fetchers.road_width(hw or "residential", r["props"].get("width"), r["props"].get("lanes"))
            if width < fetchers.MIN_ROAD_WIDTH or str(r["props"].get("tunnel") or "").lower() in ("yes", "true", "1"):
                continue
            g = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in r["coords"]])
            g.transform(to_u)
            bufs.append(_buf(g, width / 2.0, True))
        roads_u = _unary(bufs)
        if roads_u is None:
            return items
        out = []
        for it in items:
            g = QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in rg + [rg[0]]] for rg in it["coords"]]).makeValid()
            g.transform(to_u)
            if not g.intersects(roads_u):
                out.append(it)
                continue
            cut = g.difference(roads_u)
            if cut is None or cut.isNull() or cut.isEmpty():
                continue
            parts = cut.asMultiPolygon() if cut.isMultipart() else [cut.asPolygon()]
            parts = [pg for pg in parts if pg and len(pg[0]) > 3]
            keep = fetchers.keep_pieces([QgsGeometry.fromPolygonXY(pg).area() for pg in parts])
            for k in keep:
                rings = []
                for ring in parts[k]:
                    ll = [to_w.transform(p) for p in ring[:-1]]
                    rings.append([(p.x(), p.y()) for p in ll])
                out.append({"gtype": "Polygon", "coords": rings, "props": dict(it["props"])})
        return out

    def _ml_layers(self, task, osm, kinds, bbox, mode, floors, off_rings):
        """SP_Buildings_ML / SP_Roads_ML from real Overture records: priority official > OSM > ML; nothing is invented."""
        ml, made, nb = task.ml, [], 0
        if not ml:
            return made
        if "buildings" in kinds and ml["buildings"]:
            ob = (osm["buildings"] if osm else [])
            others = off_rings + [it["coords"][0] for it in ob if it["gtype"] == "Polygon"]
            b = _clip_items(fetchers.drop_intersecting(ml["buildings"], others), bbox, "buildings")
            road_src = [it for it in (osm["roads"] if (osm and "roads" in kinds) else task.roads_est)]
            ml_roads = [it for it in (ml["roads"] if "roads" in kinds else [])]
            b = self._trim_ml_buildings(b, road_src + ml_roads, bbox)
            need = [it for it in b if it["props"].get("height_src") != "ML_HEIGHT"]
            if need:
                self._estimate_heights(need, osm["roads"] if (osm and "roads" in kinds) else task.roads_est,
                                       mode, floors, bbox, lambda *a, **k: None)
            for it in b:
                it["props"]["shape_src"] = "ML_FOOTPRINT"
            nb = len(b)
            if b:
                made.append((self._make_layer("buildings", "Polygon", "SP_Buildings_ML", b), "buildings"))
        roads = []
        if "roads" in kinds and ml["roads"]:
            lines = [it["coords"] for it in (osm["roads"] if osm else []) if it["gtype"] == "LineString"]
            for it in _clip_items(ml["roads"], bbox, "roads"):
                parts = fetchers.new_road_runs(it["coords"], lines, fetchers.OVERTURE_DEDUPE_BUFFER) if lines else [it["coords"]]
                for run in parts:
                    roads.append({"gtype": "LineString", "coords": run, "props": dict(it["props"])})
            if roads:
                made.append((self._make_layer("roads", "LineString", "SP_Roads_ML", roads), "roads"))
        self._msg("Overture %s (ODbL, (c) OpenStreetMap/Overture Maps Foundation, Microsoft ML Buildings): %d bina (ML_FOOTPRINT), %d yol (OVERTURE_ROAD)"
                  % (ml.get("release", ""), nb, len(roads)), Qgis.MessageLevel.Info)
        return made

    # ------------------------------------------------------------ public API
    def send_to_blender(self):
        """Toolbar 2: all visible SP_* vector layers (whole layers); otherwise the active layer."""
        proj = QgsProject.instance()
        root = proj.layerTreeRoot()
        layers = []
        for lyr in proj.mapLayers().values():
            if isinstance(lyr, QgsVectorLayer) and (lyr.name().startswith("SP_") or lyr.customProperty("sp_official")):
                node = root.findLayer(lyr.id())
                if (node is not None and node.isVisible() and lyr.featureCount() > 0
                        and not lyr.extent().isNull()):
                    layers.append(lyr)
        if layers:
            return self._export_layers([(l, 0) for l in layers], interactive=True)
        return self.export_active_layer()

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
        return self._export_layers([(layer, sel)], interactive)

    def _export_layers(self, pairs, interactive=True):
        for layer, sel in pairs:
            count = sel if sel else layer.featureCount()
            if sel == 0 and count > MAX_FEATURES_NO_PROMPT:
                if not interactive:
                    self._msg("Live sync skipped: %d features (select some or use Send)." % count,
                              Qgis.MessageLevel.Warning)
                    return False
                ans = QMessageBox.question(
                    self.iface.mainWindow(), "SpatialPulse",
                    "Layer '%s' has %d features and nothing is selected.\nSending may use a lot of RAM. Continue?"
                    % (layer.name(), count),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if ans != QMessageBox.StandardButton.Yes:
                    return False
        try:
            self._do_export(pairs)
        except Exception as exc:  # never crash QGIS
            self._msg("Export failed: %s" % exc, Qgis.MessageLevel.Critical)
            return False
        return True

    def _category(self, layer):
        kind = layer.customProperty("sp_kind")
        if kind in KIND_CATEGORY:
            return KIND_CATEGORY[kind]
        lname = sanitize_name(layer.name()).lower()
        gtype = layer.geometryType()
        if gtype == Qgis.GeometryType.Point:
            return "tree"
        if gtype == Qgis.GeometryType.Line:
            return "road"
        if any(w in lname for w in WATER_WORDS):
            return "water"
        return "green" if any(w in lname for w in GREEN_WORDS) else "building"

    def _prepare(self, layer, sel):
        """Pass 1 for one layer: transform, validate, collect (no anchor needed yet)."""
        proj = QgsProject.instance()
        feats = layer.selectedFeatures() if sel else list(layer.getFeatures())
        src = layer.crs() if layer.crs().isValid() else proj.crs()
        xf = QgsCoordinateTransform(src, self.utm, proj)
        category = self._category(layer)
        gtype = layer.geometryType()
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
                    items.append({"f": f, "pts": pts})
                    for p in pts:
                        r = QgsRectangle(p, p)
                        bbox = QgsRectangle(r) if bbox is None else bbox.combineExtentWith(r) or bbox
                    continue
                if gtype == Qgis.GeometryType.Line:
                    if category == "road":
                        if (_str(f, fmap, "tunnel") or "no") not in ("no", "NULL"):
                            continue
                        lines = [part.asPolyline() for part in g.asGeometryCollection()]
                        lines = [l for l in lines if len(l) >= 2]
                        if not lines:
                            continue
                        items.append({"f": f, "lines": lines})
                        r = g.boundingBox()
                        r.grow(0.0 if self._clip is not None else 15.0)
                        bbox = QgsRectangle(r) if bbox is None else bbox.combineExtentWith(r) or bbox
                        continue
                    g = _buf(g, 3.0, flat=False)  # waterway centre line -> ribbon
                g = g.makeValid()
                polys = _polygons(g)
                if not polys:
                    continue
                items.append({"f": f, "polys": polys, "g": g})
                r = g.boundingBox()
                bbox = QgsRectangle(r) if bbox is None else bbox.combineExtentWith(r) or bbox
            except Exception:
                continue  # isolate bad features
        if category == "building":
            items = self._drop_covered_outlines(items, fmap)
        return {"layer": layer, "name": sanitize_name(layer.name()), "category": category, "items": items,
                "bbox": bbox, "fmap": fmap, "official": bool(layer.customProperty("sp_official"))}

    @staticmethod
    def _is_part(f, fmap):
        return "is_part" in fmap and str(f[fmap["is_part"]]) in ("1", "True", "true")

    def _drop_covered_outlines(self, items, fmap):
        """OSM building:part replaces its parent outline (avoid duplicate volumes / z-fighting)."""
        parts = [(it["g"].boundingBox(), it["g"].centroid(), it["g"].area()) for it in items
                 if self._is_part(it["f"], fmap)]
        if not parts:
            return items
        keep = []
        for it in items:
            if not self._is_part(it["f"], fmap):
                area, bb = it["g"].area(), it["g"].boundingBox()
                cov = sum(a for r, c, a in parts if bb.intersects(r) and it["g"].contains(c))
                if area > 0 and cov >= 0.6 * area:
                    continue
            keep.append(it)
        return keep

    def _emit(self, out, fid, poly, base_off, height, dem, ax, ay, skirt=None, **extra):
        """One polygon -> feature dict. skirt: None (0), 'auto', 'ground' (flat at the lowest corner DEM, no skirt) or metres.
        extra follow=True: Blender drapes it on the terrain (per-vertex DEM + base_off); base_z is then only the offset."""
        rings = [r for r in (_ring(rp, ax, ay) for rp in poly) if len(r) >= 3]
        if not rings:
            return
        base_z, sk = 0.0, 0.0
        if dem:
            outer = poly[0]
            if skirt == "ground":  # every corner of the footprint is sampled
                zs = [z for z in (dem.z(p.x(), p.y()) for p in outer) if z is not None]
            else:
                step = max(1, len(outer) // 16)
                zs = [z for z in (dem.z(p.x(), p.y()) for p in outer[::step]) if z is not None]
            if zs:
                if skirt == "ground":  # fallback only: Blender drapes the walls on its own terrain
                    base_z = round(fetchers.building_base(zs), 2)
                else:
                    base_z = round(sum(zs) / len(zs), 2)
                    if skirt == "auto":
                        sk = fetchers.skirt_for(zs, round(max(base_z - min(zs), 0.0) + 0.5, 2))  # coast: >= 1.5 m
        if isinstance(skirt, float):
            sk = skirt
        d = {"id": fid, "height": height, "base_z": round(base_z + base_off, 2), "skirt_depth": sk, "rings": rings}
        if extra.get("follow"):  # Blender: top = terrain(x, y) + z_off per vertex; base_z (local DEM mean + offset) = flat fallback
            d["z_off"] = base_off
        d.update(extra)
        out.append(d)

    def _emit_geom(self, out, fid, geom, base_off, height, dem, ax, ay, tile, skirt=None, **extra):
        if geom is None or geom.isNull() or geom.isEmpty():
            return
        if self._clip is not None:  # shared fetch bbox
            geom = geom.intersection(self._clip)
            if geom is None or geom.isNull() or geom.isEmpty():
                return
        parts = [geom]
        if tile and dem is not None and not extra.get("follow"):  # per-tile DEM level so long roads follow the terrain
            bb = geom.boundingBox()
            nx, ny = int(bb.width() // TILE_M) + 1, int(bb.height() // TILE_M) + 1
            if 1 < nx * ny <= 600:
                parts = []
                for i in range(nx):
                    for j in range(ny):
                        x0, y0 = bb.xMinimum() + i * TILE_M, bb.yMinimum() + j * TILE_M
                        p = geom.intersection(QgsGeometry.fromRect(QgsRectangle(x0, y0, x0 + TILE_M, y0 + TILE_M)))
                        if p is not None and not p.isEmpty():
                            parts.append(p)
        n = 0
        for part in parts:
            for poly in _polygons(part.makeValid()):
                self._emit(out, "%s_%d" % (fid, n), poly, base_off, height, dem, ax, ay, skirt=skirt, **extra)
                n += 1

    def _road_features(self, prep, dem, ax, ay, out):
        """Asphalt (merged at junctions), sidewalk ring, median, dashed centre line, zebra, lamps."""
        fmap = prep["fmap"]
        asphalt, side, bike, infos, vkeys = [], [], [], [], {}
        for it in prep["items"]:
            f = it["f"]
            hw = (_str(f, fmap, "highway") or "residential").lower()
            if hw in SKIP_HW:
                continue
            for pts in it["lines"]:
                qg = QgsGeometry.fromPolylineXY(pts)
                if hw in fetchers.WALK_CLASSES:  # alleys, steps, paths, pedestrian streets: walkway surface, no markings
                    side.append(_buf(qg, fetchers.road_width(hw, self._num(f, fmap, ("width",))) / 2.0))
                    continue
                if hw in BIKE_W:
                    bike.append(_buf(qg, BIKE_W[hw] / 2.0))
                    continue
                lanes, wv = self._num(f, fmap, ("lanes",)), self._num(f, fmap, ("width",))
                width = fetchers.road_width(hw, wv, lanes)
                ow = (_str(f, fmap, "oneway") or "no").lower() in ("yes", "1", "true", "-1")
                bufq = _buf(qg, width / 2.0)
                asphalt.append(bufq)
                if hw in MAJOR and width >= 5.5:
                    side.append(_buf(qg, width / 2.0 + 2.0))
                n = len(infos)
                infos.append((qg, pts, width, hw in MAJOR, ow, hw, bufq))
                for p in pts:
                    vkeys.setdefault((round(p.x() * 2), round(p.y() * 2)), set()).add(n)
        bld = self._geo.get("bld")  # building footprints (UTM): roads/sidewalks never enter them
        asph = self._clear_buildings(_unary(asphalt), bld)
        self._emit_geom(out, "asph", asph, fetchers.Z_OFF["asphalt"], 0.0, dem, ax, ay, True, skirt=0.4, kind="asphalt", follow=True)
        sw = _unary(side)
        if sw is not None and asph is not None:
            sw = sw.difference(asph)
        sw = self._clear_buildings(sw, bld)
        self._emit_geom(out, "walk", sw, fetchers.Z_OFF["sidewalk"], 0.0, dem, ax, ay, True, skirt=0.4, kind="sidewalk", follow=True)
        bk = _unary(bike)
        if bk is not None and asph is not None:
            bk = bk.difference(asph)
        bk = self._clear_buildings(bk, bld)
        self._emit_geom(out, "bike", bk, fetchers.Z_OFF["bike"], 0.0, dem, ax, ay, True, skirt=0.4, kind="bike", follow=True)
        self._geo.update(asph=asph, walk=_unary([g for g in (sw, bk) if g is not None]))
        medians = []

        dashes = zebra = 0
        lamps, zblocks = [], {}
        for n, (qg, pts, width, major, ow, hw_n, _bq) in enumerate(infos):
            L = qg.length()
            # vertices shared with another road = junction nodes
            jn = [p for p in pts if len(vkeys.get((round(p.x() * 2), round(p.y() * 2)), ())) > 1]

            def near_j(pt, r):
                return any(math.hypot(pt.x() - j.x(), pt.y() - j.y()) < r for j in jn)

            if major and fetchers.markings_allowed(hw_n, width) and L > 12.0:  # crosswalk: 3.5 m behind the junction mouth, straight section only
                for at_end, end in ((False, pts[0]), (True, pts[-1])):
                    others = vkeys.get((round(end.x() * 2), round(end.y() * 2)), set()) - {n}
                    if not others or zebra >= MAX_ZEBRA:
                        continue
                    ek = (round(end.x() * 2), round(end.y() * 2))
                    dn = (pts[1].x() - pts[0].x(), pts[1].y() - pts[0].y()) if not at_end else (pts[-2].x() - pts[-1].x(), pts[-2].y() - pts[-1].y())
                    if not all(fetchers.junction_angle_ok(dn, self._leaving(infos[m][1], ek)) for m in others):
                        continue  # acute / overlapping junction: no crosswalk
                    span = fetchers.zebra_span(L, max(infos[m][2] for m in others) / 2.0, at_end)
                    if span is None:
                        continue
                    pa, pb, pc = (qg.interpolate(d).asPoint() for d in (span[0], (span[0] + span[1]) / 2.0, span[1]))
                    v1, v2 = (pb.x() - pa.x(), pb.y() - pa.y()), (pc.x() - pb.x(), pc.y() - pb.y())
                    l1, l2 = math.hypot(*v1), math.hypot(*v2)
                    if l1 < 0.5 or l2 < 0.5 or (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2) < 0.99:
                        continue  # bend inside the block: no crosswalk
                    ux, uy = (pc.x() - pa.x()) / (l1 + l2), (pc.y() - pa.y()) / (l1 + l2)
                    lane = _buf(qg, width / 2.0 - 0.3)
                    if bld is not None:
                        lane = lane.difference(bld)  # a building in the way: stripes get too small -> no crossing
                    stripes = []
                    for k, off in enumerate(fetchers.zebra_offsets(width)):
                        rp = _rect_poly(pb.x() - uy * off, pb.y() + ux * off, ux, uy, fetchers.ZEBRA_LEN / 2.0,
                                        fetchers.STRIPE_W / 2.0)
                        cut = QgsGeometry.fromPolygonXY([rp[0] + [rp[0][0]]]).intersection(lane)
                        if cut is None or cut.isEmpty() or cut.area() < 0.8 * fetchers.ZEBRA_LEN * fetchers.STRIPE_W:
                            stripes = []
                            break  # narrow/odd intersection: no crossing at all
                        stripes.append((k, cut))
                    if len(stripes) < 3:
                        continue
                    bb = QgsRectangle(stripes[0][1].boundingBox())
                    for _k, cut in stripes[1:]:
                        bb.combineExtentWith(cut.boundingBox())
                    oth = _unary([infos[m][6] for m in range(len(infos)) if m != n and infos[m][6].boundingBox().intersects(bb)])
                    if oth is not None and any(cut.intersection(oth).area() > 0.05 * cut.area() for _k, cut in stripes):
                        continue  # stripes would overlap another road: skip the whole crossing
                    for k, cut in stripes:
                        self._emit_geom(out, "zeb%d_%d_%d" % (n, zebra, k), cut, fetchers.Z_OFF["marking"], 0.0, dem, ax, ay,
                                        False, skirt=fetchers.MARK_SKIRT, kind="crosswalk", follow=True)
                    zblocks.setdefault(n, []).append(span)
                    zebra += 1
            if major and width >= 11.0 and not ow and L > 30.0:  # median, cut open at junctions
                try:
                    sub = QgsGeometry(qg.constGet().curveSubstring(5.0, L - 5.0))
                    med = _buf(sub, 1.0)
                    cuts = _unary([QgsGeometry.fromPointXY(j).buffer(width / 2.0 + 6.0, 8) for j in jn])
                    if cuts is not None:
                        med = med.difference(cuts)
                    med = self._clear_buildings(med, bld, sliver=1.0)
                    medians.append(med)
                    self._emit_geom(out, "med%d" % n, med, fetchers.Z_OFF["median"], 0.0, dem, ax, ay, False, skirt=0.4, kind="median", follow=True)
                except Exception:
                    pass
            elif major and fetchers.markings_allowed(hw_n, width) and not ow and L > 10.0:  # dashed centre line
                d = 3.0
                while d + 3.0 < L - 3.0 and dashes < MAX_DASH:
                    ga, gb = qg.interpolate(d), qg.interpolate(d + 3.0)
                    if ga.isNull() or gb.isNull():
                        d += 9.0
                        continue
                    a, b = ga.asPoint(), gb.asPoint()
                    if not near_j(a, width / 2.0 + 4.0) and not (bld is not None and bld.contains(ga)) and not any(z0 - 2.0 <= d <= z1 + 2.0 for z0, z1 in zblocks.get(n, ())):
                        dx, dy = b.x() - a.x(), b.y() - a.y()
                        ln = math.hypot(dx, dy) or 1.0
                        self._emit(out, "dash%d_%d" % (n, dashes),
                                   _rect_poly((a.x() + b.x()) / 2, (a.y() + b.y()) / 2, dx / ln, dy / ln, 1.5, 0.075),
                                   fetchers.Z_OFF["marking"], 0.0, dem, ax, ay, skirt=fetchers.MARK_SKIRT, kind="marking", follow=True)
                        dashes += 1
                    d += 9.0
            if major and width >= 5.5 and L > 16.0:
                d, side_sign = LAMP_STEP * 0.5, 1.0
                while d < L - 5.0 and len(lamps) < MAX_LAMP:
                    c, c2 = qg.interpolate(d).asPoint(), qg.interpolate(d + 0.5).asPoint()
                    dx, dy = c2.x() - c.x(), c2.y() - c.y()
                    ln = math.hypot(dx, dy) or 1.0
                    off = (width / 2.0 + 1.2) * side_sign
                    p = QgsPointXY(c.x() - dy / ln * off, c.y() + dx / ln * off)
                    if not near_j(p, width / 2.0 + 5.0) and self._zone_ok(QgsGeometry.fromPointXY(p), sw, asph):
                        z = dem.z(p.x(), p.y()) if dem else None
                        lamps.append([round(p.x() - ax, 3), round(p.y() - ay, 3), round((z if z is not None else 0.0) + fetchers.Z_OFF["sidewalk"], 2),
                                      round(math.atan2(c.y() - p.y(), c.x() - p.x()), 3)])  # arm faces the road
                    d += LAMP_STEP
                    side_sign = -side_sign
        self._geo["med"] = _unary(medians)
        if lamps:
            out.append({"id": "lamps", "kind": "lamp", "height": 0.0, "base_z": 0.0, "skirt_depth": 0.0,
                        "rings": [], "points": lamps})

    @staticmethod
    def _clear_buildings(g, bld, sliver=fetchers.MIN_ROAD_WIDTH * 2.0):
        """g minus building footprints; leftover slivers (< 2 x min_road_width m2) hugging a building are dropped."""
        if g is None or g.isNull() or g.isEmpty() or bld is None:
            return g
        c = g.difference(bld)
        if c is None or c.isNull() or c.isEmpty():
            return c
        keep = []
        for poly in _polygons(c):
            pg = QgsGeometry.fromPolygonXY(poly)
            if pg.area() < sliver and pg.distance(bld) < 0.5:
                continue
            keep.append(pg)
        return _unary(keep)

    def _project_buildings(self, utm, rect):
        """Building footprints already in the project (SP_Buildings* / sp_kind=buildings) in UTM, for road-only sends."""
        geoms, proj = [], QgsProject.instance()
        for lyr in proj.mapLayers().values():
            if not isinstance(lyr, QgsVectorLayer) or lyr.geometryType() != Qgis.GeometryType.Polygon:
                continue
            if lyr.customProperty("sp_kind") != "buildings" and not lyr.name().startswith("SP_Buildings"):
                continue
            xf = QgsCoordinateTransform(lyr.crs() if lyr.crs().isValid() else proj.crs(), utm, proj)
            for f in lyr.getFeatures():
                try:
                    g = QgsGeometry(f.geometry())
                    g.transform(xf)
                    if g.boundingBox().intersects(rect):
                        geoms.append(g.makeValid())
                except Exception:
                    continue
        return _unary(geoms)

    @staticmethod
    def _leaving(pts, key):
        """Direction vector of polyline pts leaving the junction node `key` (first/last vertex or an interior one)."""
        for i, p in enumerate(pts):
            if (round(p.x() * 2), round(p.y() * 2)) == key:
                q = pts[i + 1] if i + 1 < len(pts) else pts[i - 1]
                return (q.x() - p.x(), q.y() - p.y())
        return (0.0, 0.0)

    def _zone_ok(self, pt, walk, asph):
        """Lamp/tree rule (fetchers.furniture_ok): walkable zone only, not on asphalt, >= 1.5 m from buildings."""
        geo, med = self._geo, self._geo.get("med")
        if walk is None and geo.get("walk") is None and geo.get("park") is None and med is None:
            in_walk = None
        else:
            in_walk = any(g is not None and g.contains(pt) for g in (walk if walk is not None else geo.get("walk"), med, geo.get("park")))
        in_asph = asph is not None and asph.contains(pt) and not (med is not None and med.contains(pt))
        bld = geo.get("bld_buf")
        return fetchers.furniture_ok(in_walk, in_asph, 0.0 if (bld is not None and bld.contains(pt)) else 1e9)

    def _green_features(self, prep, dem, ax, ay, out):
        """Parks: net polygons (roads/sidewalks/buildings cut out) at DEM+0.14 with a 0.35 m, +0.18 stone curb."""
        park = _unary([it["g"] for it in prep["items"]])
        if park is None:
            return
        cut = _unary([g for g in (self._geo.get("asph"), self._geo.get("walk"), self._geo.get("bld")) if g is not None])
        if cut is not None:
            park = park.difference(cut)
        if park is None or park.isEmpty():
            return
        self._geo["park"] = park
        inner = park.buffer(-0.35, 4)
        curb = park.difference(inner) if inner is not None and not inner.isEmpty() else None
        self._emit_geom(out, "park", park, fetchers.Z_OFF["park"], 0.0, dem, ax, ay, True, skirt=0.4, kind="park", follow=True)
        self._emit_geom(out, "curb", curb, fetchers.Z_OFF["curb"], 0.0, dem, ax, ay, True, skirt=0.4, kind="curb", follow=True)

    def _layer_features(self, prep, dem, ax, ay):
        cat, fmap, out = prep["category"], prep["fmap"], []
        if cat == "green":
            self._green_features(prep, dem, ax, ay, out)
            return out
        if cat == "road":
            self._road_features(prep, dem, ax, ay, out)
            return out
        for it in prep["items"]:
            f = it["f"]
            try:
                if cat == "tree":
                    sp = " ".join(filter(None, (_str(f, fmap, "leaf_type"), _str(f, fmap, "genus"),
                                                _str(f, fmap, "species")))).lower()
                    cyp = "needle" in sp or "cupress" in sp or "cypress" in sp or "pinus" in sp
                    plist = []
                    for p in it["pts"]:
                        if not self._zone_ok(QgsGeometry.fromPointXY(p), None, self._geo.get("asph")):
                            continue
                        z = dem.z(p.x(), p.y()) if dem else None
                        plist.append([round(p.x() - ax, 3), round(p.y() - ay, 3),
                                      round((z if z is not None else 0.0) + fetchers.Z_OFF["sidewalk"], 2)])
                    if plist:
                        out.append({"id": str(f.id()), "height": 0.0, "base_z": 0.0, "skirt_depth": 0.0,
                                    "rings": [], "points": plist, "species": "cypress" if cyp else "broadleaf"})
                    continue
                if cat == "building":
                    h, on_top = self._num(f, fmap, HEIGHT_KEYS), False
                    if h is None:
                        k = self._num(f, fmap, FLOOR_KEYS)
                        h, on_top = (k * 3.0, True) if k else (6.0, False)
                    hs = _str(f, fmap, "height_src")
                    if hs not in fetchers.HEIGHT_SRC:  # layers without provenance: real attribute -> OSM_REAL
                        hs = "USER_VERIFIED" if (prep.get("official") and (h != 6.0 or on_top)) else "OSM_REAL" if (h != 6.0 or on_top or self._num(f, fmap, HEIGHT_KEYS)) else "DEFAULT_6M"
                    extra = {"height_src": hs,
                             "shape_src": _str(f, fmap, "shape_src") or fetchers.decide_shape_src(_str(f, fmap, "roof_shape"), hs),
                             "roof_shape": _str(f, fmap, "roof_shape"),
                             "roof_height": self._num(f, fmap, ("roof_height",)),
                             "material": _str(f, fmap, "material"), "name": _str(f, fmap, "name"),
                             "is_part": self._is_part(f, fmap), "roof_on_top": on_top}
                    if _str(f, fmap, "facade_src") in twin.TWIN_SRC:  # digital twin: only values read from a real photo
                        extra.update({"facade_src": _str(f, fmap, "facade_src"), "facade_mat": _str(f, fmap, "facade_mat"),
                                      "facade_hex": _str(f, fmap, "facade_hex"), "balcony_type": _str(f, fmap, "balcony_type"),
                                      "window_style": _str(f, fmap, "window_style"), "roof_type": _str(f, fmap, "roof_type"),
                                      "window_cols": int(self._num(f, fmap, ("window_cols",)) or 0),
                                      "floors_vlm": int(self._num(f, fmap, ("floors_vlm",)) or 0)})
                    h = fetchers.clamp_height(h, hs)
                    base_off, height, skirt = 0.0, h, "ground"  # anti z-fighting offset (on true DEM level)
                elif cat == "water":
                    extra, base_off, height, skirt = {}, 0.05, 0.05, None
                else:
                    extra, base_off, height, skirt = {}, 0.08, 0.08, None
                for i, poly in enumerate(it["polys"]):
                    self._emit(out, "%s_%d" % (f.id(), i), poly, base_off, height, dem, ax, ay, skirt=skirt, **extra)
            except Exception:
                continue
        return out

    def _do_export(self, pairs):
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        proj = QgsProject.instance()
        # WGS84 centres first: one 5 km anchor check for the whole batch, UTM zone fixed by the first layer.
        centres = []
        for layer, sel in pairs:
            src = layer.crs() if layer.crs().isValid() else proj.crs()
            ext = layer.boundingBoxOfSelected() if sel else layer.extent()
            if layer.name().startswith("SP_") and (layer.featureCount() == 0 or ext.isNull()):
                continue
            centres.append(QgsCoordinateTransform(src, wgs, proj).transformBoundingBox(ext).center())
        if not centres:
            self._msg("No exportable geometry in the selected layer(s).", Qgis.MessageLevel.Warning)
            return
        if self.anchor is not None and self.utm is not None:
            to_utm = QgsCoordinateTransform(wgs, self.utm, proj)
            for c in centres:
                cu = to_utm.transform(c)
                if math.hypot(cu.x() - self.anchor[0], cu.y() - self.anchor[1]) > AUTO_RESET_M:
                    self.reset_anchor()
                    self._msg("New area is >5 km from the anchor: anchor reset automatically.")
                    break
        if self.utm is None:
            self.utm = utm_crs_for(centres[0].y(), centres[0].x())
        utm = self.utm
        if utm.isGeographic() or utm.mapUnits() != Qgis.DistanceUnit.Meters:
            raise RuntimeError("SpatialPulse works in metric UTM only (got %s)" % utm.authid())  # never degrees / Web Mercator

        self._geo = {}
        self._clip = None
        if self.fetch_bbox and all(l.customProperty("sp_kind") for l, _ in pairs):
            w, s_, e, n = self.fetch_bbox
            self._clip = QgsGeometry.fromRect(QgsCoordinateTransform(wgs, utm, proj).transformBoundingBox(QgsRectangle(w, s_, e, n)))
        preps = [p for p in (self._prepare(l, s) for l, s in pairs) if p["items"] and p["bbox"] is not None]
        rank = {"building": 0, "road": 1, "green": 2, "water": 3, "tree": 4}  # zones first: parks/lamps/trees need them
        preps.sort(key=lambda p: rank.get(p["category"], 3))
        bg = _unary([it["g"] for p in preps if p["category"] == "building" for it in p["items"]])
        if bg is None:
            rb = [p["bbox"] for p in preps if p["category"] == "road"]
            if rb:  # roads sent without their buildings: still keep them out of the project's footprints
                rr = QgsRectangle(rb[0])
                for r_ in rb[1:]:
                    rr.combineExtentWith(r_)
                bg = self._project_buildings(utm, rr)
        if bg is not None:
            self._geo["bld"], self._geo["bld_buf"] = bg, bg.buffer(fetchers.FURNITURE_BUILDING_GAP, 4)
        if not preps:
            self._msg("No exportable geometry in the selected layer(s).", Qgis.MessageLevel.Warning)
            return
        bbox = QgsRectangle(preps[0]["bbox"])
        for p in preps[1:]:
            bbox.combineExtentWith(p["bbox"])
        if self.anchor is None:
            self.anchor = (bbox.center().x(), bbox.center().y())
        ax, ay = self.anchor
        if self.global_extent is None:
            self.global_extent = QgsRectangle(bbox)
        else:
            self.global_extent.combineExtentWith(bbox)
        for p in preps:
            self.sent_ids.add(p["layer"].id())
        gext = self.global_extent

        dem_layer, dem = self._find_dem(utm)
        if dem_layer is not None:
            self.sent_ids.add(dem_layer.id())

        # terrain over the cumulative extent
        terrain = None
        if dem and gext.width() > 0 and gext.height() > 0:
            cols, rows = fetchers.grid_size(gext.width(), gext.height())  # ~10 m cells, >= 64x64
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
        common = {"crs": utm.authid(), "center_lat": round(center.y(), 7), "center_lon": round(center.x(), 7),
                  "anchor_x": ax, "anchor_y": ay, "extent_width": gext.width(), "extent_height": gext.height(),
                  "extent_min_x": round(gext.xMinimum() - ax, 3), "extent_min_y": round(gext.yMinimum() - ay, 3),
                  "has_basemap": has_basemap, "has_terrain": terrain is not None, "timestamp": time.time()}
        layers_json, total = [], 0
        for p in preps:
            feats = self._layer_features(p, dem, ax, ay)
            total += len(feats)
            lyr = p["layer"]
            meta = dict(common, layer_uid=sanitize_name(lyr.id()), layer_name=lyr.name(), sanitized_name=p["name"],
                        geom_category=p["category"])
            layers_json.append({"meta": meta, "features": feats})
        for lj in layers_json:
            if lj["meta"]["geom_category"] == "building":
                self._free_segments(lj["features"], ax, ay)
        # protocol: top-level meta/features = first layer (v1 compatible); "layers" = every layer of this send
        data = {"meta": layers_json[0]["meta"],
                "features": layers_json[0]["features"] if len(layers_json) == 1 else [], "layers": layers_json}
        if terrain:
            data["terrain"] = terrain
        atomic_write_json(BRIDGE_JSON, data)
        dem_txt = ("DEM: %s (%dx%d grid)" % (dem_layer.name(), terrain["cols"], terrain["rows"])
                   if terrain else ("DEM: %s has no valid cells here" % dem_layer.name() if dem_layer else "No DEM -> flat ground"))
        self._msg("Sent %d objects from %s to Blender. %s"
                  % (total, ", ".join("'%s'" % p["layer"].name() for p in preps), dem_txt), Qgis.MessageLevel.Success)

    def _free_segments(self, feats, ax, ay):
        """Twin buildings: outer edges whose 1.2 m outward strip touches neither a neighbour building nor the road
        asphalt (v4.2 geometry) -> free_segs for Blender (protruding balconies never spill onto roads/neighbours)."""
        asph, bld = self._geo.get("asph"), self._geo.get("bld")
        for ft in feats:
            if ft.get("facade_src") not in twin.TWIN_SRC or not ft.get("rings"):
                continue
            segs = []
            for ring in ft["rings"][:1]:
                pts = [(x + ax, y + ay) for x, y in ring]
                for i in range(len(pts)):
                    a, b = pts[i], pts[(i + 1) % len(pts)]
                    if math.hypot(b[0] - a[0], b[1] - a[1]) < 1.9:
                        continue
                    strip = QgsGeometry.fromPolygonXY([[QgsPointXY(*q) for q in
                                                        twin.edge_strip(a, b, twin.outward_normal(pts, i))]])
                    if (asph is not None and strip.intersects(asph)) or (
                            bld is not None and strip.intersection(bld).area() > 0.02):
                        continue
                    segs.append([round(ring[i][0], 3), round(ring[i][1], 3),
                                 round(ring[(i + 1) % len(ring)][0], 3), round(ring[(i + 1) % len(ring)][1], 3)])
            ft["free_segs"] = segs

    def _render_basemap(self, extent, utm):
        layers = [l for l in self.iface.mapCanvas().layers() if l.id() not in self.sent_ids]
        w, h = extent.width(), extent.height()
        if (not layers) and self.tiles and w > 0 and h > 0:
            return self._render_tiles(extent, utm)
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

    def _render_tiles(self, extent, utm):
        """Stitch the downloaded OSM tiles and crop them to the exported extent (UV-mapped on the terrain)."""
        mosaic, (left, bottom, right, top) = _stitch(self.tiles)
        W, H = mosaic.width(), mosaic.height()
        mb = QgsCoordinateTransform(utm, QgsCoordinateReferenceSystem("EPSG:3857"),
                                    QgsProject.instance()).transformBoundingBox(extent)
        px = lambda mx: (mx - left) / (right - left) * W
        py = lambda my: (top - my) / (top - bottom) * H
        rect = QRect(int(max(0, px(mb.xMinimum()))), int(max(0, py(mb.yMaximum()))),
                     int(min(W, px(mb.xMaximum())) - max(0, px(mb.xMinimum()))),
                     int(min(H, py(mb.yMinimum())) - max(0, py(mb.yMaximum()))))
        if rect.width() < 8 or rect.height() < 8:
            return False
        img = mosaic.copy(rect)
        if max(img.width(), img.height()) > MAX_BASEMAP_PX:
            img = img.scaled(MAX_BASEMAP_PX, MAX_BASEMAP_PX, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        tmp = BRIDGE_PNG + ".tmp"
        if not img.save(tmp, "PNG"):
            return False
        _replace_retry(tmp, BRIDGE_PNG)
        return True
