import fitz
import pdfplumber

path = r"C:\Users\Prerana Bhalerao\Downloads\MAHAJAN ANDMAHAJANPHARMACEUTICAL.PDF"
doc = fitz.open(path)
for pi, page in enumerate(doc):
    words = page.get_text("words")
    for w in words:
        t = w[4].upper()
        if any(
            k in t
            for k in (
                "HIMCOCID",
                "BANANA",
                "210",
                "120",
                "BRAHMI",
                "AYURSLIM",
                "RESTORE",
                "DIAP",
                "TRIPL",
                "2G10",
                "SAUNF",
            )
        ):
            print(f"fitz p{pi}", f"{w[0]:6.1f}", f"{w[1]:6.1f}", repr(w[4]))

print("--- plumber ---")
with pdfplumber.open(path) as pdf:
    for pi, p in enumerate(pdf.pages):
        for w in p.extract_words() or []:
            t = w["text"].upper()
            if any(
                k in t
                for k in (
                    "HIMCOCID",
                    "BANANA",
                    "120X",
                    "210X",
                    "BRAHMI",
                    "SAUNF",
                    "RESTORE",
                )
            ):
                print(
                    f"plumb p{pi}",
                    f"{w['x0']:6.1f}",
                    f"{w['top']:6.1f}",
                    repr(w["text"]),
                )

print("--- fitz context BRAHMI/AYURSLIM/RESTORE/DIAP ---")
text = "\n".join(p.get_text() for p in doc)
lines = text.splitlines()
for i, ln in enumerate(lines):
    u = ln.upper()
    if any(
        k in u
        for k in (
            "BRAHMI TAB",
            "BRAHMI SYRUP",
            "AYURSLIM",
            "RESTORE",
            "DIAP",
            "HIMCOCID SUSP",
            "TRIPL",
        )
    ):
        for j in range(i, min(len(lines), i + 10)):
            print(f"{j}: {lines[j]!r}")
        print("---")
