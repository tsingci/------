"""Synthetic single coordinate region containing BOTH bars and a line."""
from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent
im = Image.new("RGB", (900, 600), "white")
d = ImageDraw.Draw(im)
d.text((40, 20), "Combo", fill="black")
L, R, T, B = 120, 820, 80, 500
for seg in [((L, T), (L, B)), ((L, B), (R, B))]:
    d.line(seg, fill="black", width=3)
for i in range(5):
    y = B - (B - T) * i / 4
    d.line((L - 8, y, L, y), fill="black", width=2)
    d.text((L - 50, y - 8), str(25 * i), fill="black")
for i, v in enumerate([60, 80, 40]):
    x = L + 120 + i * 220
    d.rectangle((x - 40, B - 4 * v, x + 40, B), fill=(200, 60, 60))
    d.text((x - 15, B + 12), "C%d" % (i + 1), fill="black")
pts = [(L + 120 + i * 220, B - 4 * v) for i, v in enumerate([70, 55, 90])]
d.line(pts, fill=(40, 100, 220), width=3)
d.text((850, 100), "series", fill="black")
im.save(OUT / "synthetic_combo_bar_line.png")
print(OUT / "synthetic_combo_bar_line.png")
