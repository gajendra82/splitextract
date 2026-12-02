from pathlib import Path
import base64
import os

from services.sales_extraction_runtime import (
    sales_generate_content_via_vertex as g,
)
from services.sales_statement_extractor import (
    _extract_json_object,
    _gemini_response_text,
)

fb = Path(
    r"C:\Users\adity\Downloads\d839669d-5b57-4f69-9b90-55caa934bfb73211641483822365431.jpg"
).read_bytes()
prompt = """
This is a PharmAssist Stock and Sale Report photo.
Find the row RUMALAYA GEL 30GM.
Read the printed numbers under these headers ONLY, left to right:
Sep | Aug | Op. | Pur | Sale | Bal. | BVal | SVal

Return JSON only:
{
  "product_name": "RUMALAYA GEL",
  "sep": 0,
  "aug": 0,
  "op": 0,
  "pur": 0,
  "sale": 0,
  "bal": 0,
  "bval": 0,
  "sval": 0
}

Dash/blank = 0. Do not skip columns. Op. is NOT Sep. Sale is NOT Op.
Example of correct mapping on this family:
Sep=1 Aug=17 Op.=54 Pur=0 Sale=5 Bal.=49 BVal=4900 SVal=500
"""
b64 = base64.b64encode(fb).decode()
payload = {
    "contents": [
        {
            "role": "user",
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
            ],
        }
    ],
    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 1024},
}
resp = g(
    model=os.getenv("VISION_MODEL", "gemini-2.5-flash-lite"),
    payload=payload,
    timeout=90,
)
text = _gemini_response_text(resp)
print(text[:1500])
print("parsed", _extract_json_object(text))
