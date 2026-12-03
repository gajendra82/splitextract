from pathlib import Path

w = Path("services/sales_statement_extractor.py").read_text(encoding="utf-8", errors="replace")
out = []

i = w.find("_saleable_note_identity(item)")
out.append("=== note_identity ===")
out.append(w[i - 500 : i + 200])

j = w.find("Prefer the Packing column when present")
out.append("=== pack prefer ===")
out.append(w[j : j + 350])

needle = 'pack = _clean_name(matched.get("pack")'
out.append("=== matched pack count %s ===" % w.count(needle))
k = w.find(needle)
out.append(w[k : k + 280] if k >= 0 else "missing")

m = w.find("pair_fields = _saleable_pair_column_map")
out.append("=== pair_fields ===")
out.append(w[m - 250 : m + 120] if m >= 0 else "missing")

Path("_saleable_ctx.txt").write_text("\n".join(out), encoding="utf-8")
print("wrote _saleable_ctx.txt")
