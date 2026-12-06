"""Patch missing call-sites so restored ours-only helpers are actually used."""
from __future__ import annotations

from pathlib import Path

PATH = Path("services/sales_statement_extractor.py")


def replace_once(text: str, old: str, new: str, label: str) -> str:
    n = text.count(old)
    if n != 1:
        raise SystemExit(f"{label}: old block count={n}")
    return text.replace(old, new, 1)


def main() -> int:
    text = PATH.read_text(encoding="utf-8", errors="replace")

    # 1) ORIC promote rejected footer qty as values
    old_reject = '''    if reject_reason:
        # Keep OCR debug fields; replace qty totals with line sums.
        for key, value in line_sums.items():
            totals[key] = value
        totals["extra"]["total_row_raw"] = parsed.get("total_row_raw")
        totals["extra"]["total_row_numbers"] = parsed.get("total_row_numbers")
        totals["extra"]["total_row_format"] = parsed.get("total_row_format")
        totals["extra"]["total_row_labels"] = parsed.get("total_row_labels")
        totals["extra"]["total_row_source"] = "line_item_sum"
        totals["extra"]["total_row_rejected"] = reject_reason
        totals["extra"]["total_row_rejected_footer"] = {
            k: parsed.get(k)
            for k in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
            )
            if k in parsed
        }
        logger.info(
            "STOCK_FOOTER_QTY_TOTALS_REJECTED reason=%s method=%s "
            "footer_closing=%s line_closing=%s footer_opening=%s line_opening=%s",
            reject_reason,
            portrait_method or None,
            parsed.get("closing_qty"),
            line_sums.get("closing_qty"),
            parsed.get("opening_qty"),
            line_sums.get("opening_qty"),
        )
        totals["sales_value"] = None
        totals["closing_value"] = None
        return result'''

    new_reject = '''    if reject_reason:
        # Keep OCR debug fields; replace qty totals with line sums.
        for key, value in line_sums.items():
            totals[key] = value
        totals["extra"]["total_row_raw"] = parsed.get("total_row_raw")
        totals["extra"]["total_row_numbers"] = parsed.get("total_row_numbers")
        totals["extra"]["total_row_format"] = parsed.get("total_row_format")
        totals["extra"]["total_row_labels"] = parsed.get("total_row_labels")
        totals["extra"]["total_row_source"] = "line_item_sum"
        totals["extra"]["total_row_rejected_footer"] = {
            k: parsed.get(k)
            for k in (
                "opening_qty",
                "receipts_qty",
                "sales_qty",
                "closing_qty",
            )
            if k in parsed
        }
        # Footer digits were VALUE-scale (sale total / closing total), not qty.
        # Park them on universal totals.sales_value / closing_value so this
        # OPENING|RECEIPT|ISSUE|CLOSING money footer is not discarded.
        promoted = _promote_rejected_footer_qty_as_values(
            totals, parsed, line_sums
        )
        if promoted:
            # Success path for UI: keep ISSUE sales total on totals.sales_value.
            totals["extra"].pop("total_row_rejected", None)
            totals["extra"]["oric_footer_qty_remapped"] = reject_reason
            totals["extra"]["product_rows_qty_only"] = True
            totals["extra"]["qty_only"] = False
            totals["extra"]["has_printed_sales_value"] = True
            totals["extra"]["total_value_row_source"] = "footer_total_as_value"
            # Never leave sales total blank after a successful ORIC remap.
            if totals.get("sales_value") in (None, ""):
                try:
                    issue_fallback = float(
                        (totals["extra"].get("total_row_rejected_footer") or {}).get(
                            "sales_qty"
                        )
                    )
                except (TypeError, ValueError):
                    issue_fallback = None
                if issue_fallback is not None and abs(issue_fallback) >= 1.0:
                    totals["sales_value"] = issue_fallback
                    totals["extra"]["sales_value_source"] = "footer_total_as_value"
        else:
            # Only mark rejected when we did not already map a printed sale total.
            if not totals["extra"].get("has_printed_sales_value"):
                totals["extra"]["total_row_rejected"] = reject_reason
                if totals.get("sales_value") in (None, ""):
                    totals["sales_value"] = None
                if totals.get("closing_value") in (None, ""):
                    totals["closing_value"] = None
        logger.info(
            "STOCK_FOOTER_QTY_TOTALS_REJECTED reason=%s method=%s "
            "footer_closing=%s line_closing=%s footer_opening=%s line_opening=%s "
            "promoted_values=%s",
            reject_reason,
            portrait_method or None,
            parsed.get("closing_qty"),
            line_sums.get("closing_qty"),
            parsed.get("opening_qty"),
            line_sums.get("opening_qty"),
            promoted,
        )
        return result'''

    if "_promote_rejected_footer_qty_as_values(\n            totals, parsed, line_sums" not in text:
        text = replace_once(text, old_reject, new_reject, "oric-promote")
        print("patched oric-promote")
    else:
        print("oric-promote already present")

    # 2) saleable blank bal derive
    old_bal = '''            )
    _saleable_note_identity(item)
    return item


def _saleable_store_pair_totals('''
    new_bal = '''            )
    _saleable_apply_blank_bal_derive(item, cells, fields)
    _saleable_note_identity(item)
    return item


def _saleable_store_pair_totals('''
    if "_saleable_apply_blank_bal_derive(item, cells, fields)" not in text:
        text = replace_once(text, old_bal, new_bal, "saleable-bal-derive")
        print("patched saleable-bal-derive")
    else:
        print("saleable-bal-derive already present")

    # 3) OPG/INW parser dispatch
    old_opg = '''        balaji_hz = _parse_balaji_himalaya_zeal_vertical_pdf(doc, filename)
        if balaji_hz and balaji_hz.get("line_items"):
            balaji_hz["totals"]["extra"]["statement_count"] = 1
            return balaji_hz

        # CHOPADA-style ZANDRA report: Opening/Receipt/Total/Sales/Closing with'''
    new_opg = '''        balaji_hz = _parse_balaji_himalaya_zeal_vertical_pdf(doc, filename)
        if balaji_hz and balaji_hz.get("line_items"):
            balaji_hz["totals"]["extra"]["statement_count"] = 1
            return balaji_hz

        # Opg Qty | Inw Qty | Out Qty | Clg Qty (+ Values: money footer).
        # Gmail-forwarded Data Spec / Melaram Zandra statements — qty-only
        # product grid with aggregate Opening/Inward/Outward/Closing money.
        opg_inw = _parse_opg_inw_out_clg_values_statement(doc, filename)
        if opg_inw and opg_inw.get("line_items"):
            opg_inw["totals"]["extra"]["statement_count"] = 1
            return opg_inw

        # CHOPADA-style ZANDRA report: Opening/Receipt/Total/Sales/Closing with'''
    if "opg_inw = _parse_opg_inw_out_clg_values_statement" not in text:
        text = replace_once(text, old_opg, new_opg, "opg-inw-dispatch")
        print("patched opg-inw-dispatch")
    else:
        print("opg-inw-dispatch already present")

    # 4) nt_pur_sale column map
    old_nt = '''    result = empty_result(filename, source_format)
    result["report_title"] = "Saleable Stock Report"
    items: List[Dict[str, Any]] = []
    pair_fields = _saleable_pair_column_map(text)'''
    new_nt = '''    result = empty_result(filename, source_format)
    result["report_title"] = "Saleable Stock Report"
    items: List[Dict[str, Any]] = []
    nt_pur_sale_fields = _saleable_nt_pur_sale_column_map(text)
    pair_fields = nt_pur_sale_fields or _saleable_pair_column_map(text)'''
    if "nt_pur_sale_fields = _saleable_nt_pur_sale_column_map" not in text:
        text = replace_once(text, old_nt, new_nt, "nt-pur-sale-map")
        print("patched nt-pur-sale-map")
    else:
        print("nt-pur-sale-map already present")

    # 5) fix truncated pack — pack_col path
    old_pack1 = '''    if pack_col:
        pack = pack_col
    else:
        name, pack = _saleable_split_packing(name)
    item = empty_line_item()'''
    new_pack1 = '''    if pack_col:
        pack = _saleable_fix_truncated_pack(name, pack_col)
    else:
        name, pack = _saleable_split_packing(name)
    item = empty_line_item()'''
    if "pack = _saleable_fix_truncated_pack(name, pack_col)" not in text:
        text = replace_once(text, old_pack1, new_pack1, "fix-pack-col")
        print("patched fix-pack-col")
    else:
        print("fix-pack-col already present")

    # 6) fix truncated pack — matched path
    old_pack2 = '''        pack = _clean_name(matched.get("pack") or "") or None
        if not pack:
            name, pack = _saleable_split_packing(name)
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = pack
        item["opening_qty"] = _saleable_qty(matched["opn"])'''
    new_pack2 = '''        pack = _clean_name(matched.get("pack") or "") or None
        if pack:
            pack = _saleable_fix_truncated_pack(name, pack)
        if not pack:
            name, pack = _saleable_split_packing(name)
        item = empty_line_item()
        item["product_name"] = name
        item["packing"] = pack
        item["opening_qty"] = _saleable_qty(matched["opn"])'''
    if text.count("_saleable_fix_truncated_pack(") < 3:
        text = replace_once(text, old_pack2, new_pack2, "fix-pack-matched")
        print("patched fix-pack-matched")
    else:
        print("fix-pack-matched already present")

    PATH.write_text(text, encoding="utf-8", newline="\n")

    checks = {
        "_promote_rejected_footer_qty_as_values(": 2,
        "_saleable_apply_blank_bal_derive(": 2,
        "_parse_opg_inw_out_clg_values_statement(": 2,
        "_saleable_nt_pur_sale_column_map(": 2,
        "_saleable_fix_truncated_pack(": 3,
    }
    for needle, want in checks.items():
        got = text.count(needle)
        print(f"{needle}: {got} (want>={want}) {'OK' if got >= want else 'LOW'}")

    if "<<<<<<<" in text or ">>>>>>>" in text:
        raise SystemExit("conflict markers reappeared")
    print("wrote", PATH, "lines", len(text.splitlines()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
