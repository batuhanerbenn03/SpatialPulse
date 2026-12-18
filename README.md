# SpatialPulse — QGIS ⇄ Blender Live Bridge

![QGIS 3.34+](https://img.shields.io/badge/QGIS-3.34%2B-589632?logo=qgis&logoColor=white)
![Blender 5.3](https://img.shields.io/badge/Blender-5.3-F5792A?logo=blender&logoColor=white)
![License GPL-2.0](https://img.shields.io/badge/License-GPL--2.0-blue)
![Dependencies 0](https://img.shields.io/badge/dependencies-0-brightgreen)
![Version 3.4.0](https://img.shields.io/badge/version-3.4.0-informational)

Download real-world data (OpenStreetMap + AWS Terrarium DEM) or use your own QGIS layers and send them to Blender in **true metric scale**, live: roofs, windows, balconies, roads with sidewalks / medians / markings / zebra crossings, street lamps, trees, water, D5-ready PBR materials and `.glb` export.
Pure Python standard library + PyQGIS + `bpy`/`bmesh`. No `pip`, no numpy, no shapely.

Gerçek dünya verisini (OSM + AWS Terrarium DEM) indirir ya da kendi QGIS katmanlarınızı **gerçek metrik ölçekte** Blender'a canlı aktarır. Harici bağımlılık yok.

## Blosm ve BlenderGIS'ten Farkı Nedir? / How is it different?

| | **SpatialPulse** | Blosm | BlenderGIS |
|---|---|---|---|
| Direction | QGIS → Blender, **live** | OSM → Blender | Files / web → Blender |
| Uses your own QGIS data & edits | ✅ live edit sync | ❌ OSM only | ⚠️ manual export/import |
| Metric scale | ✅ auto UTM zone | ✅ | ✅ |
| Courtyards (inner rings) | ✅ | ✅ | ⚠️ |
| DEM terrain + satellite basemap | ✅ from the QGIS canvas | ⚠️ | ✅ |
| Sun & shadow study (real lat/lon) | ✅ built-in | ❌ | ❌ |
| Instanced trees + lamps (8 GB RAM friendly) | ✅ | ⚠️ | ❌ |
| Dependencies | **none** | none | none |
| License | GPL-2.0 | GPL | GPL |

## Installation / Kurulum

**QGIS (3.34+, tested for 3.44.9, Qt5 + Qt6)**
1. Run `install.bat` (Windows) — or unzip `spatialpulse_qgis.zip` into `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\`.
2. QGIS → *Eklentiler / Plugins → Manage and Install Plugins* → enable **SpatialPulse**.
3. Four toolbar buttons appear: **1. Fetch Real World Data**, **2. Send to Blender**, **3. Live Edit Sync**, **Reset Origin Anchor**.

**Blender 5.3**
1. *Edit → Preferences → Add-ons → Install from Disk…* → pick `spatialpulse_blender.py` → enable.
2. Press `N` in the 3D Viewport → **SpatialPulse** tab.

Build the QGIS repository package: `python build_release.py` → `spatialpulse_qgis.zip`.

## Usage

### Real-world data / Gerçek dünya verisi
1. Zoom the QGIS canvas to your area (max ~0.03° ≈ 3 km, larger areas ask for confirmation).
2. **1. Fetch Real World Data** → tick buildings / roads / trees / parks / water / DEM → OK. Layers `SP_Buildings`, `SP_Roads`, `SP_Trees`, `SP_Parks`, `SP_Water` and the raster `SP_Auto_DEM` are added.
3. **2. Send to Blender** (all visible `SP_*` layers at once) → in Blender **Import from QGIS** (or **Auto-Sync**).

**Height sources (v3.4).** The fetch dialog has a *Height Source* selector. Every building gets `height_src`
(`OSM_REAL` = OSM `height` or `building:levels` x 3 m, `SAT_GHSL_DSM`, `URBAN_EST`, `DEFAULT_6M`, `MANUAL`,
`USER_VERIFIED`) and `shape_src` (`OSM_ROOF`, `FOOTPRINT_EST`, `FLAT_DEFAULT`).
1. *Auto (recommended):* missing heights are read from a **local** raster layer in your project whose name contains `dsm`,
   `ghsl` or `built_h` (read at `pointOnSurface()`; a DSM is reduced by the terrain), else estimated (`URBAN_EST`, 6-24 m)
   from the true footprint area (computed in metric UTM, never degrees) and the class of the nearest road within 30 m.
2. *Raw OSM:* missing heights are a fixed 6 m. 3. *Manual:* 1-30 floors x 3 m.
**No cloud GHSL/JRC point lookup is implemented**: GHSL built-height is only published as large 100 m Mollweide GeoTIFF
tiles (no point-query REST that the standard library can use), so the local raster path plus the `URBAN_EST` fallback is
what exists. Editing a building's height/floors with **Live Edit Sync** on sets its `height_src` to `USER_VERIFIED`.
Buildings on coastal levels (DEM z <= 0.3 m) keep a skirt of at least 1.5 m.

**Verify Source Colors (Blender):** a panel toggle tints buildings by `height_src` (dark green `USER_VERIFIED`, light green
`OSM_REAL`, blue `SAT_GHSL_DSM`, orange `URBAN_EST`, grey `DEFAULT_6M`/`MANUAL`) without touching the 14 PBR materials;
the legend is shown in the panel. `Export D5 Ready .glb` switches it off before export and restores Verify Source Colors
to its previous state afterwards.

**Network layer:** one `_http_fetch` serves Overpass (20 s), Terrarium tiles (10 s) with a generic User-Agent; HTTP
429/502/503/504 and any network error move straight to the next mirror; a TLS certificate failure is retried once without
verification with a visible warning (public read-only data only). Errors are reported in the message bar, never raised.

**Data sources (honest note):** buildings (`building` + `building:part`), roads, trees, parks and water all come from **OpenStreetMap via Overpass** (mirrors tried in order: overpass-api.de, overpass.openstreetmap.fr, overpass.private.coffee, overpass.kumi.systems; exponential backoff). Esri/Microsoft and Overture footprints are **not** used: Esri's building service is US-only and Overture is GeoParquet-only (not readable with the standard library). Elevation: AWS Terrarium tiles (`https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png`), decoded and written as a GeoTIFF with the standard library only. OSM data © OpenStreetMap contributors (ODbL).

### Your own data / Kendi verileriniz
1. Load `sample_deu_alsancak.geojson` (Dokuz Eylül University Rectorate, Alsancak/İzmir; `kat` and `yukseklik` attributes, one courtyard block).
2. Select the layer → **Send to Blender** → in Blender **Import from QGIS** (or enable **Auto-Sync**).
3. Add more layers: they share the first layer's anchor, so everything stays aligned. **Reset Origin Anchor** starts over.

Layer types: polygons → buildings (`park`/`yesil`/`green` in the name → green areas, `water` → water), lines → roads (asphalt merged at junctions, sidewalk ring, median on wide two-way roads, dashed centre line, zebra crossings, street lamp every 35 m), points → instanced trees (broadleaf / cypress).
OSM attributes used: `height`, `building:levels` (×3 m), `roof:shape` (gabled / hipped / pyramidal / flat), `roof:height`, `building:material` (brick), `name`, `highway`, `lanes`, `width`, `oneway`.
Height: `yukseklik` / `yükseklik` / `height` / `h`, else `kat`·3 m (`kat_adedi`, `floors`), else 6 m.
A visible single-band raster of type Int16/UInt16/Int32/UInt32/Float32/Float64 is used as DEM (Byte/ARGB imagery is never treated as DEM; NoData, NaN and values < -500 are ignored). The DEM status is shown in the QGIS message bar.

**Auto anchor reset:** opening a new QGIS project, or exporting a layer whose centre is more than 5 km from the current anchor, resets the anchor and cumulative extent. Blender detects the new anchor and clears the old SpatialPulse layers, so nothing is left kilometres away. Ground levels: DEM terrain stays at true elevation; buildings/green/water/roads sit +0.03/+0.08/+0.05/+0.12 m above it (anti z-fighting); without a DEM the flat ground plane is at -0.25 m.
Layers with more than 2000 features and no selection ask for confirmation first (8 GB RAM guard).

MCP / external agents: `qgis.utils.plugins['spatialpulse_qgis'].export_active_layer()`

## Sun & Shadow Study / Güneş & Gölge Analizi

Uses the real `center_lat` / `center_lon` from the exported area (fallback Alsancak 38.4317, 27.1362), UTC+3.
1. Drag **Hour** / **Minute** (00:00–23:59).
2. **21 Haz (Yaz)**, **21 Eyl (Ekinoks)** and **21 Ara (Kış)** jump to the solstices/equinox; the panel shows the live `Yükseklik / Yön`.
3. **Golden Hour** jumps to the evening minute when the sun reaches 6° and warms the light colour.
4. `SpatialPulse_Sun` is created/updated automatically; **Setup Studio Clay Render** gives soft shadows and a clean grey-white studio world.
5. **Toggle Floor Lines (3m)** adds horizontal storey lines with a shader only — zero extra polygons.

## D5 Studio

- 14 procedural PBR materials (`D5_Wall_Plaster`, `D5_Wall_Brick`, `D5_Window_Glass`, `D5_Window_Frame`, `D5_Balcony`, `D5_Roof_Tiles`, `D5_Roof_Concrete`, `D5_Asphalt`, `D5_Road_Markings`, `D5_Sidewalk`, `D5_BikeLane`, `D5_Median_Grass`, `D5_Water`, `D5_Street_Metal`), no image textures.
- **Facades:** windows with a 0.45 m corner inset on every free floor edge, 1.2 m balconies on free edges ≥ 5 m (skipped automatically above 300 buildings; re-import after toggling). **Show Labels** shows OSM names (max 250).
- **Export D5 Ready .glb** writes `~/Desktop/SpatialPulse_D5_Ready.glb` (the `SpatialPulse_Import` collection only) and reports the full path.
- **TR | EN** language switch at the top of the Blender panel.

## License

GNU GPL v2.0 — see [LICENSE](LICENSE).
