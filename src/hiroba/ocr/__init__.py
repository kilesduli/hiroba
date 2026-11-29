"""Screenshot capture and OCR backends for Hiroba."""

from hiroba.ocr.backends import detect_available_backends, run_ocr
from hiroba.ocr.screenshot import (
    ScreenshotError,
    capture_area_screenshot,
    get_clipboard_image,
    get_clipboard_text,
)

__all__ = [
    "ScreenshotError",
    "capture_area_screenshot",
    "detect_available_backends",
    "get_clipboard_image",
    "get_clipboard_text",
    "run_ocr",
]
