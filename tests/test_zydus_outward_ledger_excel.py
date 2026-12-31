"""25 Dec Zydus outward-detail Excel: Ledger Account is the hospital/customer."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from services.excel_invoice_extract import (
    HeaderNormalizer,
    clear_zydus_outward_distributor_gstin_from_customer,
    extract_invoices_from_excel,
    merge_missing_excel_identity_fields,
    zydus_outward_invoices_missing_customer,
)

WB_DIR = Path(r"C:\Users\gajen\Downloads\zydus_workbook")
LIVE_FILES = [
    WB_DIR / "RediffMail.262221798180175__zydus_institute_sep_2026.xlsx",
    WB_DIR / "RediffMail.146161798180181__ZYDUS_INSTITUTE_Outward_Details_13_11_26.xlsx",
    WB_DIR / "RediffMail.46241798180186__Outward_Details_18_12_26_zydus_institute.xlsx",
]
EXPECTED_NUMBERED = {
    LIVE_FILES[0].name: 50,
    LIVE_FILES[1].name: 57,
    LIVE_FILES[2].name: 55,
}


def _write_xlsx(rows, sheet_name: str = "Sheet1") -> str:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    for r_idx, row in enumerate(rows, start=1):
        for c_idx, value in enumerate(row, start=1):
            ws.cell(row=r_idx, column=c_idx, value=value)
    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    wb.save(path)
    wb.close()
    return path


def _outward_rows(include_footer: bool = True, include_city: bool = False):
    headers = [
        "InvDate",
        "InvNo",
        "OrdNo",
        "BatchNo",
        "Product Name",
        "QTY",
        "FREE",
        "Rate",
        "NPR",
        "Ledger Account",
        "Manufacturer / Division",
        "PInvNo",
        "PInvDt",
    ]
    if include_city:
        headers.extend(["Area", "City", "MRP"])
    rows = [
        ["ARIHANT CHEMIST LLP."],
        ["CIN No : AAM-5179  PAN No : ABLFA7907J  GSTIN No : 27ABLFA7907J1Z2"],
        ["Outward Detail(s)"],
        ["From : 01/09/26 Upto : 30/09/26 Mode : SALE Mfg : ZYDUS. INSTITUTE"],
        headers,
        [
            "2026-09-09",
            149341,
            "3035",
            "GB0836A",
            "PROLUTON DEPOT 500MG INJ (H)",
            15,
            0,
            234,
            210.6,
            "KIDS CLINIC (IND) PVT.LTD.",
            "ZYDUS. INSTITUTE",
            "2279439932",
            "2026-08-29",
        ],
        [
            "2026-09-09",
            149341,
            "3035",
            "LRG5P6013",
            "GYARGIN SACHET 5G-H",
            20,
            0,
            42.55,
            38.3,
            "KIDS CLINIC (IND) PVT.LTD.",
            "ZYDUS. INSTITUTE",
            "2279434980",
            "2026-07-21",
        ],
        [
            "2026-09-16",
            155855,
            "3134",
            "TB0773A",
            "JONAC (A) SUPP. 5T (H)",
            3,
            0,
            75,
            67.5,
            "RUBY HALL CLINIC SERVICES PVT LTD",
            "ZYDUS. INSTITUTE",
            "2279439932",
            "2026-08-29",
        ],
    ]
    if include_city:
        for row in rows[5:]:
            row.extend(["KALYANI NAGAR", "PUNE", 100])
    if include_footer:
        rows.append(["Prepared by, 'Monika' on 13-Nov-2026 16:34 From System 'Acllp-46'"])
        rows.append(
            [
                "***This is a Computer Generated Report Which Does Not Require Stamp or Signature***"
            ]
        )
    return rows


class TestZydusOutwardLedgerExcel(unittest.TestCase):
    def tearDown(self):
        for path in getattr(self, "_temps", []):
            try:
                os.remove(path)
            except OSError:
                pass

    def _track(self, path: str) -> str:
        if not hasattr(self, "_temps"):
            self._temps = []
        self._temps.append(path)
        return path

    def test_ledger_account_is_not_a_global_customer_alias(self):
        self.assertIsNone(HeaderNormalizer().canonicalize("Ledger Account"))
        self.assertEqual(HeaderNormalizer().canonicalize("Hospital Name"), "customer")
        self.assertEqual(HeaderNormalizer().canonicalize("Customer"), "customer")

    def test_outward_layout_maps_ledger_account_to_customer(self):
        path = self._track(_write_xlsx(_outward_rows(include_footer=True)))
        result = extract_invoices_from_excel(path, "zydus_outward.xlsx")
        self.assertTrue(result.success)
        numbered = [
            inv
            for inv in result.invoices
            if not str(inv.get("invoice_no") or "").upper().startswith("UNKNOWN")
        ]
        self.assertEqual(len(numbered), 2)
        by_no = {inv["invoice_no"]: inv for inv in numbered}
        self.assertEqual(by_no["149341"]["customer"], "KIDS CLINIC (IND) PVT.LTD.")
        self.assertEqual(by_no["155855"]["customer"], "RUBY HALL CLINIC SERVICES PVT LTD")
        self.assertEqual(len(by_no["149341"]["line_items"]), 2)
        self.assertEqual(
            by_no["149341"]["line_items"][0]["product_description"],
            "PROLUTON DEPOT 500MG INJ (H)",
        )
        self.assertEqual(by_no["149341"]["line_items"][0]["quantity"], "15")
        self.assertEqual(by_no["149341"]["line_items"][0]["unit_price"], "234")
        self.assertEqual(by_no["149341"]["line_items"][0]["lot_batch_number"], "GB0836A")
        self.assertEqual(
            (by_no["149341"]["line_items"][0].get("additional_fields") or {}).get(
                "free_quantity"
            ),
            "0",
        )
        self.assertEqual(by_no["149341"]["vendor"], "ARIHANT CHEMIST LLP.")
        self.assertEqual(by_no["149341"]["vendor_gstin"], "27ABLFA7907J1Z2")
        self.assertEqual(by_no["149341"]["customer_gstin"], "")
        self.assertEqual(by_no["155855"]["customer_gstin"], "")
        self.assertFalse(
            any(
                str(inv.get("invoice_no") or "").upper().startswith("UNKNOWN")
                for inv in result.invoices
            )
        )
        self.assertFalse(zydus_outward_invoices_missing_customer(result.invoices))

    def test_city_area_fill_customer_address_without_overwriting_customer(self):
        path = self._track(
            _write_xlsx(_outward_rows(include_footer=False, include_city=True), "Sheet2")
        )
        result = extract_invoices_from_excel(path, "zydus_outward_city.xlsx")
        inv = result.invoices[0]
        self.assertEqual(inv["customer"], "KIDS CLINIC (IND) PVT.LTD.")
        self.assertEqual(inv["customer_address"], "KALYANI NAGAR, PUNE")

    def test_existing_customer_column_is_not_overwritten(self):
        rows = [
            ["Outward Detail(s)"],
            [
                "InvDate",
                "InvNo",
                "Customer",
                "Product Name",
                "QTY",
                "Ledger Account",
            ],
            [
                "2026-09-09",
                "149341",
                "ALREADY MAPPED HOSPITAL",
                "PROD",
                1,
                "LEDGER HOSPITAL",
            ],
        ]
        path = self._track(_write_xlsx(rows))
        result = extract_invoices_from_excel(path, "already.xlsx")
        self.assertEqual(result.invoices[0]["customer"], "ALREADY MAPPED HOSPITAL")

    def test_grn_unknown_with_line_items_unchanged(self):
        path = self._track(
            _write_xlsx(
                [
                    ["Date", "Customer", "Product", "Qty", "Amount"],
                    ["10/03/2026", "C1", "P1", 1, 10],
                    ["11/03/2026", "C2", "P2", 2, 20],
                ]
            )
        )
        result = extract_invoices_from_excel(path)
        self.assertEqual(len(result.invoices), 2)
        self.assertEqual(result.invoices[0]["invoice_no"], "UNKNOWN_1")
        self.assertEqual(len(result.invoices[0]["line_items"]), 1)
        self.assertEqual(result.invoices[0]["customer"], "C1")

    def test_identity_merge_does_not_overwrite_existing_fields(self):
        invoices = [
            {
                "invoice_no": "149341",
                "customer": "KEEP ME",
                "customer_address": "",
                "line_items": [{"product_description": "P"}],
            }
        ]
        fallback = [
            {
                "invoice_no": "149341",
                "customer": "GEMINI HOSPITAL",
                "customer_address": "PUNE",
                "line_items": [{"product_description": "OTHER"}],
            }
        ]
        merge_missing_excel_identity_fields(invoices, fallback)
        self.assertEqual(invoices[0]["customer"], "KEEP ME")
        self.assertEqual(invoices[0]["customer_address"], "PUNE")
        self.assertEqual(invoices[0]["line_items"][0]["product_description"], "P")

    def test_distributor_gstin_is_not_copied_to_customer_gstin(self):
        invoices = [
            {
                "invoice_no": "149341",
                "customer": "KIDS CLINIC (IND) PVT.LTD.",
                "customer_gstin": "27ABLFA7907J1Z2",
                "vendor": "ARIHANT CHEMIST LLP.",
                "vendor_gstin": "27ABLFA7907J1Z2",
                "line_items": [{"product_description": "P"}],
            },
            {
                "invoice_no": "155855",
                "customer": "RUBY HALL CLINIC SERVICES PVT LTD",
                "customer_gstin": "27AAAAA0000A1Z5",
                "vendor_gstin": "27ABLFA7907J1Z2",
                "line_items": [{"product_description": "P"}],
            },
        ]
        clear_zydus_outward_distributor_gstin_from_customer(invoices)
        self.assertEqual(invoices[0]["customer_gstin"], "")
        self.assertEqual(invoices[0]["vendor_gstin"], "27ABLFA7907J1Z2")
        self.assertEqual(invoices[1]["customer_gstin"], "27AAAAA0000A1Z5")

    @unittest.skipUnless(all(p.is_file() for p in LIVE_FILES), "live workbooks missing")
    def test_live_three_workbooks_populate_customer(self):
        total = 0
        for path in LIVE_FILES:
            result = extract_invoices_from_excel(str(path), path.name)
            numbered = [
                inv
                for inv in result.invoices
                if not str(inv.get("invoice_no") or "").upper().startswith("UNKNOWN")
            ]
            unknown = [
                inv
                for inv in result.invoices
                if str(inv.get("invoice_no") or "").upper().startswith("UNKNOWN")
            ]
            self.assertEqual(len(numbered), EXPECTED_NUMBERED[path.name], path.name)
            self.assertEqual(unknown, [], path.name)
            self.assertTrue(all(str(inv.get("customer") or "").strip() for inv in numbered))
            self.assertTrue(
                all(not str(inv.get("customer_gstin") or "").strip() for inv in numbered),
                path.name,
            )
            self.assertTrue(
                all(
                    str(inv.get("vendor_gstin") or "").strip() == "27ABLFA7907J1Z2"
                    for inv in numbered
                ),
                path.name,
            )
            self.assertFalse(zydus_outward_invoices_missing_customer(numbered))
            total += len(numbered)
        self.assertEqual(total, 162)


if __name__ == "__main__":
    unittest.main()
