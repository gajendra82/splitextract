"""Priority B: OP/PUR identity retry and portrait ORIC stay inside the Gemini budget."""

from __future__ import annotations

import unittest
from unittest import mock

from services.sales_statement_extractor import (
    _extract_op_pur_sale_bal_qnty_photo,
    _ssa_oric_vision_call_once,
    _try_ssa_oric_portrait_noise,
)


_HEADER = "PRODUCT UNIT OP QNTY PUR-QNTY SALE-QNTY BAL-QNTY"


def _rows(closing_offset: int) -> dict:
    items = []
    for index in range(8):
        items.append(
            {
                "product_name": f"ROW {index}",
                "opening_qty": 10,
                "receipts_qty": 0,
                "sales_qty": 4,
                "closing_qty": 6 if closing_offset == 0 else 0,
            }
        )
    return {"line_items": items}


class OpPurIdentityRetryTests(unittest.TestCase):
    def _run(self, responses, start_calls=0):
        state = {"n": start_calls}
        models = []

        def _calls():
            return state["n"]

        def _generate(model, payload, timeout=120):
            state["n"] += 1
            models.append(model)
            return payload["contents"][0]["parts"][0]["text"]

        def _json(text):
            if "RETRY" in str(text):
                return responses[1]
            if state["n"] == start_calls + 1 and len(responses) > 2:
                return responses[0]
            return responses[0]

        with mock.patch(
            "services.sales_statement_extractor._op_pur_sale_bal_qnty_header_text",
            return_value=_HEADER,
        ), mock.patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
            side_effect=_generate,
        ), mock.patch(
            "services.sales_statement_extractor._request_gemini_calls",
            side_effect=_calls,
        ), mock.patch(
            "services.sales_statement_extractor._gemini_response_text",
            side_effect=lambda response: response,
        ), mock.patch(
            "services.sales_statement_extractor._extract_json_object",
            side_effect=_json,
        ):
            result = _extract_op_pur_sale_bal_qnty_photo(b"not-an-image", "op.jpg")
        return result, models, state["n"]

    def test_identity_retry_keeps_the_better_read_on_the_current_model(self):
        result, models, used = self._run([_rows(1), _rows(0)])
        self.assertEqual(models, ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite"])
        self.assertEqual(used, 2)
        self.assertEqual(result["line_items"][0]["closing_qty"], 6.0)
        self.assertTrue(
            result["totals"]["extra"].get("op_pur_sale_bal_identity_retry")
        )

    def test_identity_retry_does_not_start_when_the_budget_is_spent(self):
        result, models, used = self._run([_rows(1), _rows(0)], start_calls=1)
        self.assertEqual(models, ["gemini-3.5-flash-lite"])
        self.assertEqual(used, 2)
        self.assertEqual(result["line_items"][0]["closing_qty"], 0.0)
        self.assertNotIn(
            "op_pur_sale_bal_identity_retry", result["totals"]["extra"]
        )

    def test_no_call_when_the_budget_is_already_exhausted(self):
        result, models, used = self._run([_rows(0)], start_calls=2)
        self.assertIsNone(result)
        self.assertEqual(models, [])
        self.assertEqual(used, 2)


class PortraitOricBudgetTests(unittest.TestCase):
    def test_portrait_route_does_not_call_when_the_budget_is_closed(self):
        with mock.patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=2,
        ), mock.patch(
            "services.sales_statement_extractor._ssa_oric_vision_call_once",
        ) as vision:
            self.assertIsNone(
                _try_ssa_oric_portrait_noise(b"jpeg", "side.jpg", ".jpg")
            )
        vision.assert_not_called()

    def test_portrait_route_uses_one_existing_oric_read(self):
        parsed = {"line_items": [{"product_name": "LIV 52", "opening_qty": 12}]}

        def _apply(result, raw):
            result["line_items"] = list(raw.get("line_items") or [])
            return result

        with mock.patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=0,
        ), mock.patch(
            "services.sales_statement_extractor._ssa_dump_ensure_landscape_bytes",
            return_value=(b"jpeg", True),
        ), mock.patch(
            "services.sales_statement_extractor._ssa_oric_vision_call_once",
            return_value=parsed,
        ) as vision, mock.patch(
            "services.sales_statement_extractor._apply_ssa_oric_qty_only_vision_fields",
            side_effect=_apply,
        ):
            result = _try_ssa_oric_portrait_noise(b"jpeg", "side.jpg", ".jpg")
        vision.assert_called_once()
        self.assertEqual(
            result["totals"]["extra"]["early_vision_reason"],
            "ssa_oric_qty_only_portrait_noise",
        )
        self.assertTrue(result["totals"]["extra"]["ssa_landscape_upright"])
        self.assertEqual(result["line_items"][0]["opening_qty"], 12)

    def test_oric_call_stops_before_generate_when_the_budget_is_closed(self):
        with mock.patch(
            "services.sales_statement_extractor._request_gemini_calls",
            return_value=2,
        ), mock.patch(
            "services.sales_extraction_runtime.sales_generate_content_via_vertex",
        ) as generate:
            parsed = _ssa_oric_vision_call_once(
                b"jpeg",
                filename="side.jpg",
                mime="image/jpeg",
                model="gemini-3.5-flash-lite",
            )
        self.assertIsNone(parsed)
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
