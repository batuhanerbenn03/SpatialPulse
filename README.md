# SpatialPulse — QGIS ⇄ Blender Live Bridge

![QGIS 3.34+](https://img.shields.io/badge/QGIS-3.34%2B-589632?logo=qgis&logoColor=white)
![Blender 5.3](https://img.shields.io/badge/Blender-5.3-F5792A?logo=blender&logoColor=white)
![License GPL-2.0](https://img.shields.io/badge/License-GPL--2.0-blue)
![Dependencies 0](https://img.shields.io/badge/dependencies-0-brightgreen)

Send QGIS vector layers (buildings, roads, trees, parks) to Blender in **true metric scale**, live.
Pure Python standard library + PyQGIS + `bpy`/`bmesh`. No `pip`, no numpy, no shapely.

QGIS katmanlarını (bina, yol, ağaç, park) **gerçek metrik ölçekte** Blender'a canlı aktarır. Harici bağımlılık yok.

## Blosm ve BlenderGIS'ten Farkı Nedir? / How is it different?

| | **SpatialPulse** | Blosm | BlenderGIS |
|---|---|---|---|
| Direction | QGIS → Blender, **live** | OSM → Blender | Files / web → Blender |
| Uses your own QGIS data & edits | ✅ live edit sync | ❌ OSM only | ⚠️ manual export/import |
| Metric scale | ✅ auto UTM zone | ✅ | ✅ |
| Courtyards (inner rings) | ✅ | ✅ | ⚠️ |
| DEM terrain + satellite basemap | ✅ from the QGIS canvas | ⚠️ | ✅ |
| Sun & shadow study (real lat/lon) | ✅ built-in | ❌ | ❌ |
| Instanced trees (8 GB RAM friendly) | ✅ | ⚠️ | ❌ |
| Dependencies | **none** | none | none |
| License | GPL-2.0 | GPL | GPL |

## Installation / Kurulum

**QGIS (3.34+, tested for 3.44.9, Qt5 + Qt6)**
1. Run `install.bat` (Windows) — or unzip `spatialpulse_qgis.zip` into `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\`.
2. QGIS → *Eklentiler / Plugins → Manage and Install Plugins* → enable **SpatialPulse**.
3. Three toolbar buttons appear: **Send to Blender**, **Live Edit Sync**, **Reset Origin Anchor**.

**Blender 5.3**
1. *Edit → Preferences → Add-ons → Install from Disk…* → pick `spatialpulse_blender.py` → enable.
2. Press `N` in the 3D Viewport → **SpatialPulse** tab.

Build the QGIS repository package: `python build_release.py` → `spatialpulse_qgis.zip`.

## Usage

1. Load `sample_menemen_parcels.geojson` (Menemen/İzmir; `kat` and `yukseklik` attributes, one courtyard block).
2. Select the layer → **Send to Blender** → in Blender **Import from QGIS** (or enable **Auto-Sync**).
3. Add more layers: they share the first layer's anchor, so everything stays aligned. **Reset Origin Anchor** starts over.

Layer types: polygons → buildings (`park`/`yesil`/`green` in the name → green areas), lines → 5 m roads, points → instanced trees.
Height: `yukseklik` / `yükseklik` / `height` / `h`, else `kat`·3 m (`kat_adedi`, `floors`), else 6 m.
A visible single-band raster of type Int16/UInt16/Int32/UInt32/Float32/Float64 is used as DEM (Byte/ARGB imagery is never treated as DEM; NoData, NaN and values < -500 are ignored). The DEM status is shown in the QGIS message bar.

**Auto anchor reset:** opening a new QGIS project, or exporting a layer whose centre is more than 5 km from the current anchor, resets the anchor and cumulative extent. Blender detects the new anchor and clears the old SpatialPulse layers, so nothing is left kilometres away. Ground levels: DEM terrain stays at true elevation; buildings/green/roads sit +0.03/+0.08/+0.15 m above it (anti z-fighting); without a DEM the flat ground plane is at -0.25 m.
Layers with more than 2000 features and no selection ask for confirmation first (8 GB RAM guard).

MCP / external agents: `qgis.utils.plugins['spatialpulse_qgis'].export_active_layer()`

## Sun & Shadow Study / Güneş & Gölge Analizi

Uses the real `center_lat` / `center_lon` from the exported area (fallback Menemen 38.5929, 27.0825), UTC+3.
1. Drag **Hour** (06:00–20:00).
2. **21 Haz (Yaz)**, **21 Eyl (Ekinoks)** and **21 Ara (Kış)** jump to the solstices/equinox; the panel shows the live `Yükseklik / Yön`.
3. `SpatialPulse_Sun` is created/updated automatically; **Setup Studio Clay Render** gives soft shadows and a clean grey-white studio world.
4. **Toggle Floor Lines (3m)** adds horizontal storey lines with a shader only — zero extra polygons.

## License

GNU GPL v2.0 — see [LICENSE](LICENSE).
