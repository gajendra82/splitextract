"""Prompt v2 and the forced re-run."""

import json

import pytest

import openai_sales_api as api
from services import openai_sales_extraction as provider
from services import openai_sales_prompt_v2 as v2


def _config(**over):
    return provider.load_config({"OPENAI_SALES_ENABLED": "true", "OPENAI_API_KEY": "k", **over})


def test_v1_request_and_snapshot_are_unchanged():
    config = _config()
    assert "prompt_version" not in config.snapshot() and "rerun" not in config.snapshot()
    payload = provider.build_request_payload(config, [])
    assert payload["text"]["format"]["schema"] is provider.STATEMENT_SCHEMA
    assert "version 2" not in payload["input"][0]["content"][0]["text"]


def test_v2_request():
    config = provider.versioned(_config(), "v2", True)
    assert config.snapshot()["prompt_version"] == "v2" and config.snapshot()["rerun"] is True
    assert config.max_output_tokens >= v2.MIN_OUTPUT_TOKENS
    payload = provider.build_request_payload(config, [])
    line = payload["text"]["format"]["schema"]["properties"]["line_items"]["items"]
    for name in ("free_qty", "sales_return_qty", "rate", "unit_basis", "pack_size", "line_check"):
        assert name in line["required"]
    assert "rate" not in line["properties"]["extra"]["properties"]
    assert "Return JSON only" not in payload["input"][0]["content"][0]["text"]


def test_server_checks():
    row = {"product_name": "A", "opening_qty": 10, "receipts_qty": 5, "sales_qty": 4, "free_qty": 1,
           "closing_qty": 10, "sales_value": 100.0}
    checks = v2.server_checks(
        {"line_items": [row, dict(row), {**row, "product_name": "B", "closing_qty": 2}],
         "totals": {"sales_value": 300.0}}
    )
    assert checks["lines_failed"] == 1 and checks["identical_duplicate_rows"] == 1
    assert checks["total_check"] == {"printed": 300.0, "line_sum": 300.0, "difference_pct": 0.0}


@pytest.fixture()
def service(tmp_path):
    def never(*args, **kwargs):
        raise AssertionError("nothing may be sent")

    svc = api.SalesService(_config(), tmp_path / "c.sqlite3", never, rerun_budget_usd=2.9)
    svc.start()
    svc._schedule = lambda run_id: None
    yield svc
    svc.stop()


def _png():
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    return buffer.getvalue()


def _finish(svc, run_id):
    with svc.store._db() as db:
        db.execute("UPDATE openai_items SET status='completed' WHERE run_id=?", (run_id,))


def test_force_bypasses_finished_result_but_not_the_budget(service):
    data = _png()
    first = service.submit(data, "a.png", "1", "key-00000001")
    again = service.submit(data, "a.png", "1", "key-00000002", "v2")
    assert again["duplicate"] and again["request_id"] == first["request_id"]
    _finish(service, first["request_id"])
    forced = service.submit(data, "a.png", "1", "key-00000003", "v2", True)
    assert not forced["duplicate"] and forced["request_id"] != first["request_id"]
    run = service.store.run(forced["request_id"])
    assert json.loads(run["config_json"])["prompt_version"] == "v2"
    # Still in flight: a second force must not send it again.
    assert service.submit(data, "a.png", "1", "key-00000004", "v2", True)["request_id"] == forced["request_id"]
    with pytest.raises(api.ApiError) as error:
        service.submit(data + b"\0", "a.png", "2", "key-00000005", "v2", True)
    assert error.value.body["error"] == "rerun_budget_exceeded"


def test_group_wise_sales_title_keeps_printed_amounts():
    """Statement 965651: the shared normaliser nulled every amount under this title."""
    def row(name, sales_value, closing_value):
        return {
            "product_code": None, "product_name": name, "packing": "60's", "opening_qty": 191,
            "receipts_qty": 0, "sales_qty": 137, "sales_value": sales_value, "closing_qty": 54,
            "closing_value": closing_value,
            "extra": {key: None for key in provider.STATEMENT_SCHEMA["properties"]["line_items"]
                      ["items"]["properties"]["extra"]["properties"]},
        }

    candidate = {
        "stockist_name": "MODERN PHARMA COMPANY", "stockist_address": None, "company_name": "Himalaya OTX",
        "period_from": "2026-11-01", "period_to": "2026-11-30", "report_title": "Group Wise Sales",
        "line_items": [row("ASHVAGANDHA CAP 60's", 24181.87, 9531.54), row("BRAHMI CAP 60's", 4059.73, None)],
        "totals": {"sales_value": 28241.6, "closing_value": 9531.54,
                   "extra": {"opening_value": None, "purchase_value": None}},
    }
    statement, report = provider._normalise(candidate, "statement.pdf", ".pdf")
    lines = statement["line_items"]
    assert [line["sales_value"] for line in lines] == [24181.87, 4059.73]
    assert [line["closing_value"] for line in lines] == [9531.54, None]
    assert [line["sales_qty"] for line in lines] == [137, 137]
    assert statement["totals"]["sales_value"] == 28241.6
    assert "money_cleared" not in report["flags"]
    assert "money_cleared" in report["overridden_flags"]
