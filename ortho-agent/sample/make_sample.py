"""Генерация синтетического ортофотоплана (GeoTIFF) для тестов."""
import numpy as np
import rasterio
from rasterio.transform import from_origin

rng = np.random.default_rng(42)
W, H = 1600, 1200
img = rng.integers(95, 130, (H, W, 3), dtype=np.uint8)  # "земля/газон" шум
img[:, :, 1] = np.clip(img[:, :, 1].astype(int) + 25, 0, 255).astype(np.uint8)

def rect(x1, y1, x2, y2, color):
    img[y1:y2, x1:x2] = color

# дороги
rect(0, 560, W, 640, (120, 118, 115))
rect(760, 0, 840, H, (120, 118, 115))
# здания
rect(150, 150, 420, 420, (200, 195, 190))
rect(950, 120, 1350, 380, (180, 175, 172))
rect(200, 750, 520, 1000, (210, 205, 198))
rect(1000, 720, 1250, 950, (190, 185, 180))
# деревья (зелёные круги)
yy, xx = np.mgrid[0:H, 0:W]
for cx, cy, r in [(600, 250, 60), (640, 950, 70), (1450, 500, 55), (90, 900, 50)]:
    m = (xx - cx) ** 2 + (yy - cy) ** 2 < r * r
    img[m] = (40, 120, 45)
# водоём
m = ((xx - 1450) / 130) ** 2 + ((yy - 1050) / 90) ** 2 < 1
img[m] = (30, 80, 150)
# машины
for cx, cy in [(300, 600), (500, 590), (800, 300), (790, 900)]:
    rect(cx, cy, cx + 45, cy + 22, (230, 60, 60) if (cx % 2) else (60, 60, 230))

transform = from_origin(500000.0, 1000000.0, 0.05, 0.05)  # 5 см/пиксель
with rasterio.open(
    "/workspace/ortho-agent/sample/ortho_demo.tif", "w", driver="GTiff",
    height=H, width=W, count=3, dtype="uint8", crs="EPSG:32633",
    transform=transform, photometric="rgb", compress="lzw",
) as dst:
    dst.write(img.transpose(2, 0, 1))
print("sample written")
