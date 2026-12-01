import fitz
from pathlib import Path

pdf = Path(r"C:\Users\amnsa\Downloads\_Sales And Stock (Summary) 021026121246925.pdf")
doc = fitz.open(pdf)
print("pages", doc.page_count)
for i, page in enumerate(doc):
    text = page.get_text("text")
    print("==== PAGE", i, "chars", len(text))
    print(text)
    print("---WORDS---")
    words = page.get_text("words")
    # group by approx y
    rows = {}
    for w in words:
        x0, y0, x1, y1, t, *_ = w
        key = round(y0 / 2) * 2
        rows.setdefault(key, []).append((x0, t))
    for y in sorted(rows)[:80]:
        line = " | ".join(t for _, t in sorted(rows[y], key=lambda p: p[0]))
        print(f"{y:6.1f}: {line}")
