"""Screenshot capture and OCR backends for Lapis Miner."""

from lapis_miner.ocr.backends import detect_available_backends, run_ocr
from lapis_miner.ocr.screenshot import (
    ScreenshotError,
    capture_area_screenshot,
    get_clipboard_image,
)

__all__ = [
    "ScreenshotError",
    "capture_area_screenshot",
    "detect_available_backends",
    "get_clipboard_image",
    "run_ocr",
]
