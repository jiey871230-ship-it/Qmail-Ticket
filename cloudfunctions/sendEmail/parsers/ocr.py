"""可选 OCR 兜底模块（零成本方案失败时触发）

支持按优先级自动探测本地免费 OCR 引擎（无需收费 API）：
1. rapidocr_onnxruntime（轻量级中文离线 OCR，pip install rapidocr-onnxruntime）
2. pytesseract + tesseract（需系统安装 tesseract 及 chi_sim 语言包）

默认未安装任何 OCR 库时安全返回空字符串，不影响主流程。
可通过环境变量 QMAIL_ENABLE_OCR=0 强制关闭。
"""
from __future__ import annotations

import io
import os

import fitz


def ocr_pdf_to_text(pdf_bytes: bytes, dpi: int = 200) -> str:
    """将图片型 PDF 渲染为图像并尝试使用本地 OCR 识别文本。失败返回空字符串。"""
    if os.environ.get("QMAIL_ENABLE_OCR", "1") == "0":
        return ""

    img_bytes = _render_first_page_png(pdf_bytes, dpi=dpi)
    if not img_bytes:
        return ""

    # 1. 尝试 RapidOCR（中文识别率高且无需外部二进制）
    text = _try_rapidocr(img_bytes)
    if text:
        return text

    # 2. 尝试 pytesseract
    text = _try_pytesseract(img_bytes)
    if text:
        return text

    return ""


def _render_first_page_png(pdf_bytes: bytes, dpi: int = 200) -> bytes | None:
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        pix = doc[0].get_pixmap(dpi=dpi)
        data = pix.tobytes("png")
        doc.close()
        return data
    except Exception:
        return None


def _try_rapidocr(png_bytes: bytes) -> str:
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except ImportError:
        return ""

    try:
        engine = RapidOCR()
        result, _ = engine(png_bytes)
        if not result:
            return ""
        lines = [item[1].strip() for item in result if len(item) >= 2 and item[1]]
        return "\n".join(lines)
    except Exception:
        return ""


def _try_pytesseract(png_bytes: bytes) -> str:
    try:
        import pytesseract  # type: ignore
        from PIL import Image
    except ImportError:
        return ""

    try:
        img = Image.open(io.BytesIO(png_bytes))
        return (pytesseract.image_to_string(img, lang="chi_sim+eng") or "").strip()
    except Exception:
        return ""
