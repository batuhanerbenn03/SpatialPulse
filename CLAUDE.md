# SpatialPulse - kalıcı çalışma anayasası

Repo: QGIS -> Blender köprüsü (`spatialpulse_qgis/` PyQGIS eklentisi, `spatialpulse_blender.py`, `tests/`).

## 1. Verimlilik & token tasarrufu
- Gereksiz dosya okuma/uzun açıklama yok: yalnızca ilgili satırları oku, doğrudan patch uygula.
- Tam dosya dökümü basma; kısa, maddeli, kanıta dayalı rapor ver.

## 2. İkinci motor
- `agy -p "..."` veya `gh copilot` varsa geometri/matematik doğrulaması, bağımsız inceleme, yardımcı test için paralel işçi olarak kullan.
- Yoksa yerel Python + `blender.exe -b` (`"C:/Program Files/Blender Foundation/Blender 5.3/blender.exe" -b --python tests/blender_check.py`).

## 3. Acımasız Jüri & SWOT kapısı (her görev sonunda zorunlu)
- Rubrik /100, baraj >= 95: Mimari/Geometri Doğruluğu 30, Sıfır Z-Fighting & Katman Hiyerarşisi 25, Veri/DEM Bütünlüğü 20,
  Sıfır Bağımlılık & Depo Hijyeni 15, Otomatik Test Kanıtı 10.
- SWOT (güçlü, zayıf, fırsat, saha riskleri) + bot mantığı/verimlilik denetimi (gereksiz döngü, şişkin mesh, yanlış koordinat, CPU/token israfı).
- < 95 veya kritik açık varsa kullanıcıya dönmeden kapat ve yeniden puanla.
- Doğrulanmayanı doğrulanmış gibi sunma (özellikle QGIS arayüzü: bu makinede QGIS yoksa "çalıştırılmadı" de).

## 4. Depo kuralları
- `alsancak_*.gpkg` untracked kalır, asla ekleme. `git add -A` yasak; dosyaları tek tek ekle.
- Commit sonuna: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`
- Bağımlılık ekleme (stdlib + PyQGIS). Çalışan özelliği bozma.
- Testler: `python -m unittest tests.test_fetchers` + `blender.exe -b --python tests/blender_check.py` + `blender.exe -b --python tests/blender_bvh_check.py` (BVHTree ışın kanıtı: 0 gömülü, 0 havada).

## 5. Geometri sözleşmesi (v3.5)
- Z üst yüzeyleri (DEM üstü): asfalt 0.15 < çizgi/zebra 0.20 < park 0.25 < kaldırım/bisiklet/refüj 0.30 < bordür 0.35 (Blender `Z_OFF` aynası testle eşit tutulur) (`fetchers.Z_OFF`).
- Deniz: ayrı düzlem YOK. DEM <= 0.10 m hücreler 0.0'a düzleşir ve aynı arazi mesh'inde `D5_Water` slotunu alır. DEM ızgarası ~10 m, >= 64x64. Cephe detayı varsayılan KAPALI.
- Bina: TEK kütle (`D5_Wall_Plaster`), plint/temel bloğu/+0.30 yükseltme YOK. Çatı/saçak = max(arazi altı, analitik + BVH) + gerçek yükseklik; duvar tabanı poligonu arazi üçgenleriyle kesilip her köşe araziye oturtulur (altı açık, yeraltına sarkma 0.0 m). QGIS base_z yalnız arazi yoksa yedek (min kot, skirt yok). Ayak izi DP ile 0.12 m sadeleştirilir.
- Düz çatı: 0.35 m parapet + 0.25 m teras girintisi (yalnız binalar). Zebra: kavşak ağzından 3.5 m geride, 0.5/0.5 şerit, dar/bozuk kesişimde üretme.
- Lamba/ağaç: yalnız kaldırım/refüj/park, asfalt/zebra/bina(<1.5 m) dışı. Tüm katmanlar seçili bbox'a kırpılır (binalar centroid ile).
- İndirme `QgsTask` ile arka planda; QGIS nesnelerine yalnızca ana iş parçacığında dokun.
- Yükseklikte (Z~120 m) float32 hassasiyeti ~1e-5: Z eşitlik toleransı en az 1e-3 olsun (1e-6 çatıları sessizce yok eder). Testlerde 120 m'lik tepe senaryosu zorunlu.
- Yol/park/kaldırım giydirme: poligon arazi üçgenlerinin ızgara+köşegen düzlemleriyle `bisect_plane` ile kesilir (`_split_on_terrain`); kenar bölmek yetmez (kıvrımda kiriş araziye gömülür/asılır). Blender paneli `vX | DEM: OK/--` gösterir: eski betik/arazisiz durum görünür olsun.
- Viewport `clip_start = max(0.3, clip_end/20000)`: derinlik hassasiyeti far/near oranıdır (kamera hareketinde z-fighting'in asıl nedeni).
- Yol genişlikleri `fetchers.road_width` (service 4, unclassified 5, living_street/pedestrian 3.5, path/steps/track 2); şerit/zebra yalnız `markings_allowed` (araç yolu >= 5.5 m). Zebra kavşak merkezinden >= 4.5 m, dar açılı (<45°) kavşakta yok.
- Zemin dokusu OSM veya Esri World Imagery (atıf zorunlu: Esri, Maxar, Earthstar Geographics; kullanım koşulları kullanıcıya ait). Terrain kenarları AÇIK kabuk, yan duvar yok.
- Arazi: DEM QGIS'te çift doğrusal örneklenir, Blender'da bikübik (Catmull-Rom, ~5 m hücre, düğümler korunur, taşma yok) + shade_smooth; `use_backface_culling` DEĞİŞTİRİLMEZ (False kalır), kenar duvarı yok.
- Metrik hat: tüm buffer/alan/genişlik YEREL UTM'de (`fetchers.utm_epsg`, İzmir 32635); EPSG:3857 uzunluğu 1/cos(lat)=1.277x şişirir (gerçek %21.7 kısa). `_do_export` UTM'nin metrik olduğunu doğrular. Yol/kaldırım/refüj/zebra bina birleşiminden `difference` ile temizlenir (bina yoksa projedeki SP_Buildings* kullanılır), araç yolu >= 2.5 m, binaya yapışık < 5 m² kırıntılar atılır.
- Açık veri füzyonu (v4.3): uydu piksel tahmini YOK, uydurma geometri YOK. Eksik bina/yol yalnız GERÇEK Overture PMTiles (stdlib urllib+gzip, ODbL; Microsoft ML `ml_buildings`) kaynaklarından: `SP_Buildings_ML` (`shape_src=ML_FOOTPRINT`, yükseklik varsa `ML_HEIGHT`), `SP_Roads_ML` (`OVERTURE_ROAD`, OSM'e 4 m içindeki kopyalar elenir). Öncelik: resmi proje katmanı (`sp_official`, USER_VERIFIED) > OSM > ML. Servis hatası -> yalnız OSM + tek uyarı. Atıf: OSM/Overture/Microsoft (ODbL). Overture karoları 'production değil' uyarılıdır.
- Dijital ikiz (v5.0, varsayılan KAPALI, %100 ücretsiz): `twin.py` (saf stdlib) + `street_pip.py` (yerleşik PiP). Sokak foto: KartaView (iki host, heading istemci süzgeci) + isteğe bağlı kullanıcı Mapillary token'ı; ücretli API YOK. VLM zinciri (kilitli varsayılan, 8 GB RAM dostu): 1) Google AI Studio Gemini Flash 2) OpenRouter 72B VLM `:free` 3) Groq Vision 4) yerel Ollama (yalnız opsiyonel/çevrimdışı yedek; qwen2.5vl/minicpm-v/llava otomatik). Yalnız anahtarı olanlar kullanılır; 429/hata -> sıradaki; anahtar yoksa Ollama. Kullanıcı açıkça Ollama seçerse yalnız yerel (gizlilik). Anahtarlar `QgsSettings`, projeye/log'a yazılmaz.
- VLM çıktısı: zorunlu `visible_facade` + `confidence >= 0.70`, katı şema; aşama 2 `cross_check` (kat <-> ayak izi m², gerçek yükseklik ±1 kat/%25). Reddedilen bina v4.3 değerinde kalır. `height_src=VLM_VERIFIED`/`facade_src=STREET_VLM`; PiP onayı `USER_VERIFIED`/`USER_VLM`. Gerçek OSM/ML/resmi yükseklik asla ezilmez.
- Blender: yalnız twin binaları <= 300 detay, <= 48 `D5_Facade_<Mat>_<RRGGBB>` kovası; pencere yalnız serbest dış kenar >= 1.9 m (bitişik duvar yok); çıkma balkon yalnız QGIS'in `free_segs` (komşu bina + yol asfaltı kesişmeyen şerit) kanıtladığı kenarda. Arazi oturuşu/BVH sözleşmesi aynen (roof = max arazi + yükseklik).
- Test (v5): `python -m unittest tests.test_fetchers tests.test_twin` + `blender_check.py` + `blender_bvh_check.py` + `blender_twin_check.py`.
- İçbükey (L/U) bina: sivri/kırma çatı (gabled/hipped) fan üçgenlemesi içbükey köşede yırtılır -> düz çatı (ridge seviyesinde, toplam yükseklik korunur); parapet girintisi yalnız kenarlar arası boşluk >= 2×PARAPET_T iken. Test: `blender_check.py` 12 içbükey çatı × {arazisiz, düz, tepe} (alt-yüz yok, taşma yok, çatı alanı = ayak izi).
- v5.1 otonom akış: Fetch sırasında arka planda (QgsTask) Google Street View (Metadata ÜCRETSİZ önce, yalnız `OK` ise Static `pano=`+`heading`=panodan cepheye bakış, pitch 10, fov 80) -> KartaView -> Mapillary -> Gemini zinciri -> `STREET_VLM`. Street View ayrı Maps anahtarı (faturalı, çalıştırma başına <= 300 indirme); Google görüntüsü ASLA diske yazılmaz (yalnız bellek), anahtar hiçbir hata/loga girmez; 3 ardışık hata veren kaynak o çalıştırmada kapatılır. PiP: QtWebEngine/tarayıcı YOK, foto `QgsTask` ile inip `QLabel`'de gösterilir, AI aynı baytları okur.
- ML bina budaması: `SP_Buildings_ML` UTM'de OSM+ML yol tamponlarından (yarı `road_width`, düz uç, araç yolu >= MIN_ROAD_WIDTH) `difference`; < 15 m² (`MIN_BUILDING_PIECE`) kalıntı atılır; resmi/OSM binaları budanmaz. Overture yol mükerrer tamponu `OVERTURE_DEDUPE_BUFFER = 2.0` (paralel yan sokak korunur).
- Kota freni: dialog `Maks. Cephe Fotoğrafı Limiti` (QSpinBox 5..250, varsayılan 40) -> `enrich_buildings(max_photos=)`: indirilen foto sayısı sınırı (Google Static dâhil); anahtar boşsa Google hiç çağrılmaz, uyarısız KartaView/Mapillary.
