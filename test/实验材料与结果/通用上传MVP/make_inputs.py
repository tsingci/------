"""Generate synthetic single-chart inputs + independent annotations for MVP regression."""
from pathlib import Path
from PIL import Image, ImageDraw
from openpyxl import Workbook

OUT = Path(__file__).resolve().parent
OUT.mkdir(parents=True, exist_ok=True)


def chart(path, cats, vals, title, ymax, legend=None, colors=None):
    W, H = 980, 620
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    d.text((60, 24), title, fill="black")
    left, right, top, bottom = 120, 820, 80, 500
    for (a, b) in [((left, top), (left, bottom)), ((left, bottom), (right, bottom)),
                   ((right, top), (right, bottom)), ((left, top), (right, top))]:
        d.line((a, b), fill="black", width=3)
    for i in range(5):
        y = bottom - (bottom - top) * i / 4
        d.line((left - 8, y, left, y), fill="black", width=2)
        d.text((left - 60, y - 8), str(int(ymax * i / 4)), fill="black")
    d.text((60, 55), "Shared DEGs", fill="black")
    n = len(cats)
    slot = (right - left) / n
    palette = colors or [(200, 60, 60)] * n
    for i, (cat, v) in enumerate(zip(cats, vals)):
        x0 = left + slot * i + slot * 0.25
        x1 = x0 + slot * 0.5
        y = bottom - (bottom - top) * (v / ymax)
        d.rectangle((x0, y, x1, bottom), fill=palette[i])
        d.text((x0, bottom + 12), cat, fill="black")
    if legend:
        lx = 850
        for i, name in enumerate(legend):
            ly = 100 + i * 30
            d.rectangle((lx, ly, lx + 16, ly + 14), fill=palette[i % len(palette)])
            d.text((lx + 22, ly - 2), name, fill="black")
    im.save(path)


def wide_xlsx(path, two_series=False):
    wb = Workbook(); ws = wb.active; ws.title = "Fig2"
    ws.append(["Series", "Alpha", "Beta", "Gamma"])
    ws.append(["Up", 80, 60, 40])
    if two_series:
        ws.append(["Down", 20, 30, 10])
    ws.append(["Unit", "Shared DEGs", "Shared DEGs", "Shared DEGs"])
    wb.save(path)


def long_xlsx(path, with_unit=True):
    wb = Workbook(); ws = wb.active; ws.title = "long"
    ws.append(["category", "series", "mean", "unit"])
    ws.append(["Alpha", "s1", 80, "Shared DEGs"])
    ws.append(["Beta", "s1", 60, "Shared DEGs"])
    ws.append(["Gamma", "s1", 40, "Shared DEGs"])
    if with_unit:
        ws.append(["Unit", "", "Shared DEGs", ""])
    wb.save(path)


if __name__ == "__main__":
    chart(OUT / "case1_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case1", 100)
    wide_xlsx(OUT / "case1_source.xlsx")
    wide_xlsx(OUT / "case1_two_series_source.xlsx", two_series=True)
    chart(OUT / "case2_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case2", 100)
    long_xlsx(OUT / "case2_source.xlsx")
    print("generated", OUT)
