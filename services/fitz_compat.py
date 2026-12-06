"""pdfplumber / pypdfium2 stand-in when native PyMuPDF DLL is blocked.

Windows Application Control often blocks ``_mupdf.pyd``. ``app.py`` falls back
to ``install()`` so text PDFs and page renders still work for stock extraction.
"""

from __future__ import annotations

import builtins
import io
import logging
import sys
import types
from typing import Any, Iterable, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)

FITZ_COMPAT = True
_builtin_open = builtins.open


class Rect:
    __slots__ = ("x0", "y0", "x1", "y1")

    def __init__(self, x0: float = 0.0, y0: float = 0.0, x1: float = 0.0, y1: float = 0.0):
        self.x0 = float(x0)
        self.y0 = float(y0)
        self.x1 = float(x1)
        self.y1 = float(y1)

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    def __iter__(self):
        yield self.x0
        yield self.y0
        yield self.x1
        yield self.y1


class Matrix:
    __slots__ = ("a", "b", "c", "d", "e", "f")

    def __init__(self, *args: float, **kwargs: float):
        # fitz.Matrix(sx, sy) and fitz.Matrix(a,b,c,d,e,f) both appear in-tree.
        if len(args) == 2 and not kwargs:
            sx, sy = float(args[0]), float(args[1])
            self.a, self.b, self.c, self.d, self.e, self.f = sx, 0.0, 0.0, sy, 0.0, 0.0
            return
        vals = list(args) + [
            kwargs.get(k, default)
            for k, default in (
                ("a", 1.0),
                ("b", 0.0),
                ("c", 0.0),
                ("d", 1.0),
                ("e", 0.0),
                ("f", 0.0),
            )[len(args) :]
        ]
        while len(vals) < 6:
            vals.append(0.0 if len(vals) != 0 and len(vals) != 3 else 1.0)
        self.a, self.b, self.c, self.d, self.e, self.f = (float(v) for v in vals[:6])

    @property
    def scale_x(self) -> float:
        return self.a if self.a else 1.0

    @property
    def scale_y(self) -> float:
        return self.d if self.d else 1.0


class Pixmap:
    def __init__(self, png_bytes: bytes, width: int = 0, height: int = 0):
        self._png = png_bytes or b""
        self.width = int(width)
        self.height = int(height)

    def tobytes(self, output: str = "png", **_kwargs: Any) -> bytes:
        fmt = (output or "png").lower()
        if fmt in {"png", "ppm"}:
            return self._png
        if fmt in {"jpg", "jpeg"}:
            try:
                from PIL import Image

                img = Image.open(io.BytesIO(self._png)).convert("RGB")
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=90)
                return buf.getvalue()
            except Exception:
                return self._png
        return self._png


def _words_from_pdfplumber(page: Any) -> List[Tuple[float, float, float, float, str, int, int, int]]:
    out: List[Tuple[float, float, float, float, str, int, int, int]] = []
    try:
        words = page.extract_words() or []
    except Exception:
        words = []
    for i, w in enumerate(words):
        text = str(w.get("text") or "")
        if not text:
            continue
        x0 = float(w.get("x0") or 0.0)
        top = float(w.get("top") or w.get("y0") or 0.0)
        x1 = float(w.get("x1") or x0)
        bottom = float(w.get("bottom") or w.get("y1") or top)
        # fitz words: x0, y0, x1, y1, text, block, line, word
        out.append((x0, top, x1, bottom, text, 0, 0, i))
    return out


class Page:
    def __init__(self, parent: "Document", index: int):
        self._parent = parent
        self.number = int(index)

    @property
    def rect(self) -> Rect:
        w, h = self._parent._page_size(self.number)
        return Rect(0.0, 0.0, w, h)

    def get_text(self, option: str = "text", **_kwargs: Any) -> Any:
        kind = (option or "text").lower()
        if kind in {"text", "plain"}:
            return self._parent._page_text(self.number)
        if kind == "words":
            return self._parent._page_words(self.number)
        if kind == "dict":
            blocks = []
            for x0, y0, x1, y1, text, *_rest in self._parent._page_words(self.number):
                blocks.append(
                    {
                        "type": 0,
                        "bbox": (x0, y0, x1, y1),
                        "lines": [
                            {
                                "spans": [{"text": text, "bbox": (x0, y0, x1, y1)}],
                                "bbox": (x0, y0, x1, y1),
                            }
                        ],
                    }
                )
            return {"blocks": blocks}
        return self._parent._page_text(self.number)

    def get_pixmap(self, matrix: Optional[Matrix] = None, alpha: bool = False, **_kwargs: Any) -> Pixmap:
        sx = float(getattr(matrix, "scale_x", 1.0) or 1.0) if matrix else 1.0
        sy = float(getattr(matrix, "scale_y", 1.0) or 1.0) if matrix else 1.0
        scale = max(sx, sy, 1.0)
        return self._parent._render_page(self.number, scale=scale, alpha=bool(alpha))

    def get_images(self, full: bool = False) -> List[Any]:
        return []

    def insert_text(self, point: Any, text: str, fontsize: float = 11, fontname: str = "helv", **_kwargs: Any) -> None:
        self._parent._ensure_writable()
        self._parent._write_ops.append(
            ("text", self.number, point, str(text or ""), float(fontsize), fontname)
        )

    def insert_textbox(self, rect: Any, text: str, fontsize: float = 11, fontname: str = "helv", **_kwargs: Any) -> float:
        self.insert_text((getattr(rect, "x0", 36), getattr(rect, "y0", 36)), text, fontsize=fontsize, fontname=fontname)
        return 0.0

    def insert_image(self, rect: Any, stream: Optional[bytes] = None, **_kwargs: Any) -> None:
        self._parent._ensure_writable()
        self._parent._write_ops.append(("image", self.number, rect, stream or b""))


class Document:
    def __init__(
        self,
        *,
        path: Optional[str] = None,
        stream: Optional[bytes] = None,
        empty: bool = False,
    ):
        self._path = path
        self._stream = stream
        self._empty = bool(empty)
        self._closed = False
        self._plumber = None
        self._pdfium_doc = None
        self._pypdf_reader = None
        self._writable_pages: List[Tuple[float, float]] = []
        self._write_ops: List[Tuple[Any, ...]] = []
        self._page_count_cache: Optional[int] = None
        if not empty:
            self._open_readers()

    def _open_readers(self) -> None:
        data = self._stream
        if data is None and self._path:
            with _builtin_open(self._path, "rb") as fh:
                data = fh.read()
            self._stream = data
        if not data:
            self._empty = True
            return
        try:
            import pdfplumber

            self._plumber = pdfplumber.open(io.BytesIO(data))
        except Exception as exc:
            logger.info("FITZ_COMPAT pdfplumber_open_failed err=%s", type(exc).__name__)
            self._plumber = None
        try:
            import pypdfium2 as pdfium

            self._pdfium_doc = pdfium.PdfDocument(data)
        except Exception as exc:
            logger.info("FITZ_COMPAT pdfium_open_failed err=%s", type(exc).__name__)
            self._pdfium_doc = None
        try:
            from pypdf import PdfReader

            self._pypdf_reader = PdfReader(io.BytesIO(data))
        except Exception:
            self._pypdf_reader = None

    @property
    def page_count(self) -> int:
        if self._page_count_cache is not None:
            return self._page_count_cache
        if self._empty:
            self._page_count_cache = len(self._writable_pages)
            return self._page_count_cache
        if self._plumber is not None:
            self._page_count_cache = len(self._plumber.pages)
        elif self._pdfium_doc is not None:
            self._page_count_cache = len(self._pdfium_doc)
        elif self._pypdf_reader is not None:
            self._page_count_cache = len(self._pypdf_reader.pages)
        else:
            self._page_count_cache = 0
        return self._page_count_cache

    def __len__(self) -> int:
        return self.page_count

    def __iter__(self):
        for i in range(self.page_count):
            yield self[i]

    def __getitem__(self, key: Union[int, slice]) -> Union[Page, List[Page]]:
        if isinstance(key, slice):
            idxs = range(*key.indices(self.page_count))
            return [Page(self, i) for i in idxs]
        idx = int(key)
        if idx < 0:
            idx += self.page_count
        if idx < 0 or idx >= self.page_count:
            raise IndexError(idx)
        return Page(self, idx)

    def load_page(self, index: int) -> Page:
        return self[index]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._plumber is not None:
                self._plumber.close()
        except Exception:
            pass
        try:
            if self._pdfium_doc is not None:
                self._pdfium_doc.close()
        except Exception:
            pass
        self._plumber = None
        self._pdfium_doc = None
        self._pypdf_reader = None

    def _page_size(self, index: int) -> Tuple[float, float]:
        if self._empty and index < len(self._writable_pages):
            return self._writable_pages[index]
        if self._plumber is not None and index < len(self._plumber.pages):
            page = self._plumber.pages[index]
            return float(page.width or 595.0), float(page.height or 842.0)
        if self._pdfium_doc is not None and index < len(self._pdfium_doc):
            page = self._pdfium_doc[index]
            w, h = page.get_size()
            return float(w), float(h)
        return 595.0, 842.0

    def _page_text(self, index: int) -> str:
        if self._plumber is not None and index < len(self._plumber.pages):
            try:
                return self._plumber.pages[index].extract_text() or ""
            except Exception:
                return ""
        if self._pypdf_reader is not None and index < len(self._pypdf_reader.pages):
            try:
                return self._pypdf_reader.pages[index].extract_text() or ""
            except Exception:
                return ""
        return ""

    def _page_words(self, index: int) -> List[Tuple[float, float, float, float, str, int, int, int]]:
        if self._plumber is not None and index < len(self._plumber.pages):
            return _words_from_pdfplumber(self._plumber.pages[index])
        # Fallback: split plain text lines with synthetic geometry.
        text = self._page_text(index)
        words: List[Tuple[float, float, float, float, str, int, int, int]] = []
        y = 20.0
        wi = 0
        for line in (text or "").splitlines():
            x = 40.0
            for tok in line.split():
                w = max(12.0, 6.0 * len(tok))
                words.append((x, y, x + w, y + 10.0, tok, 0, 0, wi))
                x += w + 6.0
                wi += 1
            y += 14.0
        return words

    def _render_page(self, index: int, *, scale: float = 2.0, alpha: bool = False) -> Pixmap:
        if self._pdfium_doc is not None and index < len(self._pdfium_doc):
            try:
                page = self._pdfium_doc[index]
                bitmap = page.render(scale=scale)
                pil = bitmap.to_pil()
                if not alpha:
                    pil = pil.convert("RGB")
                buf = io.BytesIO()
                pil.save(buf, format="PNG")
                return Pixmap(buf.getvalue(), pil.width, pil.height)
            except Exception as exc:
                logger.info(
                    "FITZ_COMPAT render_failed page=%s err=%s",
                    index,
                    type(exc).__name__,
                )
        # Last resort: rasterize extracted text so Vision still gets something.
        try:
            from PIL import Image, ImageDraw

            w, h = self._page_size(index)
            sx = max(1.0, float(scale))
            img = Image.new("RGB", (max(1, int(w * sx)), max(1, int(h * sx))), "white")
            draw = ImageDraw.Draw(img)
            y = 8
            for line in (self._page_text(index) or "").splitlines()[:120]:
                draw.text((8, y), line[:180], fill="black")
                y += 14
                if y >= img.height - 14:
                    break
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return Pixmap(buf.getvalue(), img.width, img.height)
        except Exception:
            return Pixmap(b"", 0, 0)

    def _ensure_writable(self) -> None:
        if not self._empty and not self._writable_pages:
            # Clone size list so new_page / text builders can append.
            for i in range(self.page_count):
                self._writable_pages.append(self._page_size(i))
            self._empty = True

    def new_page(self, width: float = 595, height: float = 842, **_kwargs: Any) -> Page:
        self._ensure_writable()
        self._writable_pages.append((float(width), float(height)))
        self._page_count_cache = len(self._writable_pages)
        return Page(self, len(self._writable_pages) - 1)

    def insert_pdf(self, src_doc: "Document", from_page: int = 0, to_page: int = -1, **_kwargs: Any) -> None:
        self._ensure_writable()
        if to_page < 0:
            to_page = src_doc.page_count - 1
        for i in range(int(from_page), int(to_page) + 1):
            if 0 <= i < src_doc.page_count:
                self._writable_pages.append(src_doc._page_size(i))
                # Keep source bytes for later export when possible.
                self._write_ops.append(("pdf_page", len(self._writable_pages) - 1, src_doc, i))
        self._page_count_cache = len(self._writable_pages)

    def tobytes(self, garbage: int = 0, deflate: bool = False, **_kwargs: Any) -> bytes:
        # Prefer re-exporting original bytes when unchanged.
        if self._stream and not self._write_ops and not self._empty:
            return self._stream
        try:
            from pypdf import PdfReader, PdfWriter, PageObject
            from pypdf.generic import (
                DecObject,
                NameObject,
                NumberObject,
                DictionaryObject,
            )
        except Exception:
            return self._stream or b"%PDF-1.4\n%%EOF\n"

        writer = PdfWriter()
        # Copy pages referenced via insert_pdf when source stream exists.
        copied = False
        for op in self._write_ops:
            if op[0] == "pdf_page":
                _idx, src_doc, src_i = op[1], op[2], op[3]
                src_bytes = getattr(src_doc, "_stream", None)
                if not src_bytes:
                    continue
                try:
                    reader = PdfReader(io.BytesIO(src_bytes))
                    if 0 <= src_i < len(reader.pages):
                        writer.add_page(reader.pages[src_i])
                        copied = True
                except Exception:
                    continue
        if not copied:
            # Blank pages for text builders.
            for w, h in self._writable_pages or [(595.0, 842.0)]:
                page = writer.add_blank_page(width=float(w), height=float(h))
                # Best-effort text: pypdf has limited text drawing; leave blank.
                _ = page
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()


def open(
    filename: Optional[Union[str, bytes]] = None,
    *,
    stream: Optional[bytes] = None,
    filetype: Optional[str] = None,
    **_kwargs: Any,
) -> Document:
    if stream is not None:
        raw = stream if isinstance(stream, (bytes, bytearray)) else bytes(stream)
        return Document(stream=bytes(raw))
    if filename is None:
        return Document(empty=True)
    if isinstance(filename, (bytes, bytearray)):
        return Document(stream=bytes(filename))
    return Document(path=str(filename))


def install() -> types.ModuleType:
    """Install this shim as ``fitz`` / ``pymupdf`` and return the module."""
    mod = types.ModuleType("fitz")
    mod.FITZ_COMPAT = True
    mod.Document = Document
    mod.Page = Page
    mod.Rect = Rect
    mod.Matrix = Matrix
    mod.Pixmap = Pixmap
    mod.open = open
    mod.install = install
    # Match common pymupdf aliases used by callers.
    sys.modules["fitz"] = mod
    # Only override pymupdf when native import is broken.
    native = sys.modules.get("pymupdf")
    if native is None or not hasattr(native, "open"):
        sys.modules["pymupdf"] = mod
    logger.warning(
        "FITZ_COMPAT installed backend=pdfplumber+pypdfium2 "
        "(native PyMuPDF unavailable)"
    )
    return mod
