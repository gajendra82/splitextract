from PIL import Image, ImageOps, ImageEnhance
import pytesseract
pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
path = r"C:\Users\Prerana Bhalerao\Downloads\1000009672.jpg"
img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
print("size", img.size)
w, h = img.size
top = img.crop((0, 0, w, int(h * 0.22)))
top = ImageEnhance.Contrast(top).enhance(1.4)
text = pytesseract.image_to_string(top, config="--psm 6")
print("=== HEADER ===")
print(text[:3000])
from services.stock_direct_vision import _has_stock_sales_op_qty_val_headers, _looks_like_stock_sales_detail_report_title
print("detail_title", _looks_like_stock_sales_detail_report_title(text))
print("op_qty_headers", _has_stock_sales_op_qty_val_headers(text))
