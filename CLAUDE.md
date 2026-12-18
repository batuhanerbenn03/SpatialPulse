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
- Testler: `python -m unittest tests.test_fetchers` + `blender.exe -b --python tests/blender_check.py`.

## 5. Geometri sözleşmesi (v3.5)
- Z üst yüzeyleri (DEM üstü): asfalt 0.08 < çizgi/zebra 0.12 < park 0.18 < kaldırım/bisiklet/refüj 0.22 < bordür 0.25 (`fetchers.Z_OFF`).
- Deniz: ayrı düzlem YOK. DEM <= 0.10 m hücreler 0.0'a düzleşir ve aynı arazi mesh'inde `D5_Water` slotunu alır. DEM ızgarası ~10 m, >= 64x64. Cephe detayı varsayılan KAPALI.
- Bina: giriş kotu = max(max(köşe DEM), ort+0.25); koyu `D5_Foundation` bloğu min(köşe)-1.5 m'ye iner (gövde asla arazide gömülmez). Yol/kaldırım/park/bordür/zebra arazi üçgenlerine giydirilir (`follow`, Blender `_make_zfn`). Yükseklik 3..120 m (USER_VERIFIED hariç). Ağaç/lamba z = DEM + 0.16, template origin tabanda.
- Düz çatı: 0.35 m parapet + 0.25 m teras girintisi (yalnız binalar). Zebra: kavşak ağzından 3.5 m geride, 0.5/0.5 şerit, dar/bozuk kesişimde üretme.
- Lamba/ağaç: yalnız kaldırım/refüj/park, asfalt/zebra/bina(<1.5 m) dışı. Tüm katmanlar seçili bbox'a kırpılır (binalar centroid ile).
- İndirme `QgsTask` ile arka planda; QGIS nesnelerine yalnızca ana iş parçacığında dokun.
- Yükseklikte (Z~120 m) float32 hassasiyeti ~1e-5: Z eşitlik toleransı en az 1e-3 olsun (1e-6 çatıları sessizce yok eder). Testlerde 120 m'lik tepe senaryosu zorunlu.
