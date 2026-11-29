"""OCR backend detection and execution (Vision LLM, MangaOCR, RapidOCR, Tesseract)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from lapis_miner.config import AppConfig
from lapis_miner.llm import LLMClient
from lapis_miner.models import OCRResult

_MANGA_OCR_INSTANCE: Any = None
_RAPID_OCR_INSTANCE: Any = None


def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _vision_llm_configured(config: AppConfig) -> bool:
    return bool(config.llm_api_key.strip()) or _is_local_url(config.llm_base_url)


def _get_tesseract_langs() -> list[str]:
    """Return the list of installed Tesseract language codes."""
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return []
    try:
        res = subprocess.run(
            [tesseract, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    output = (res.stdout or "") + "\n" + (res.stderr or "")
    langs: list[str] = []
    for line in output.splitlines():
        item = line.strip()
        if not item or item.lower().startswith("list of available languages"):
            continue
        # Ignore warning/error lines containing spaces
        if " " in item:
            continue
        langs.append(item)
    return langs


def detect_available_backends(config: AppConfig) -> list[dict[str, Any]]:
    """Inspect installed/configured OCR backends and return status descriptors."""
    results: list[dict[str, Any]] = []

    # 1. Vision LLM
    vision_available = _vision_llm_configured(config)
    vision_model = config.llm_vision_model.strip() or config.llm_model.strip()
    if vision_available:
        vision_detail = f"Configured ({vision_model} @ {config.llm_base_url})"
    else:
        vision_detail = "Set LLM API key (or a local OpenAI-compatible base URL) in Settings."
    results.append(
        {
            "id": "vision_llm",
            "name": "Vision LLM (OpenAI-compatible)",
            "available": vision_available,
            "detail": vision_detail,
        }
    )

    # 2. MangaOCR
    manga_available = importlib.util.find_spec("manga_ocr") is not None
    results.append(
        {
            "id": "manga_ocr",
            "name": "MangaOCR (Local Japanese)",
            "available": manga_available,
            "detail": (
                "Installed (offline Japanese manga/game OCR)."
                if manga_available
                else "Not installed. Install with: pip install manga-ocr"
            ),
        }
    )

    # 3. RapidOCR
    rapid_available = (
        importlib.util.find_spec("rapidocr_onnxruntime") is not None
        or importlib.util.find_spec("rapidocr") is not None
    )
    results.append(
        {
            "id": "rapidocr",
            "name": "RapidOCR (ONNX Local)",
            "available": rapid_available,
            "detail": (
                "Installed (fast offline ONNX OCR)."
                if rapid_available
                else "Not installed. Install with: pip install rapidocr-onnxruntime"
            ),
        }
    )

    # 4. Tesseract
    tesseract_bin = shutil.which("tesseract")
    if tesseract_bin:
        langs = _get_tesseract_langs()
        lang_list = ", ".join(langs) if langs else "none detected"
        has_jpn = "jpn" in langs
        if has_jpn:
            tess_detail = f"Installed ({tesseract_bin}); languages: {lang_list}"
        else:
            tess_detail = (
                f"Installed ({tesseract_bin}); languages: {lang_list}. "
                "Missing Japanese tessdata (jpn) — install with: "
                "sudo dnf install tesseract-langpack-jpn tesseract-langpack-jpn_vert "
                "(or sudo apt install tesseract-ocr-jpn)"
            )
        tess_available = True
    else:
        tess_available = False
        tess_detail = (
            "tesseract binary not found. Install tesseract and Japanese tessdata "
            "(e.g. sudo dnf install tesseract tesseract-langpack-jpn)."
        )

    results.append(
        {
            "id": "tesseract",
            "name": "Tesseract OCR",
            "available": tess_available,
            "detail": tess_detail,
        }
    )

    return results


def _resolve_auto_backend(config: AppConfig) -> str:
    """Pick the best available OCR backend: manga_ocr -> rapidocr -> vision_llm -> tesseract."""
    backends = {b["id"]: b for b in detect_available_backends(config)}
    for candidate in ("manga_ocr", "rapidocr", "vision_llm", "tesseract"):
        if backends.get(candidate, {}).get("available"):
            return candidate
    return "tesseract"


def _run_manga_ocr(image_path: Path) -> OCRResult:
    global _MANGA_OCR_INSTANCE
    try:
        from manga_ocr import MangaOcr  # type: ignore[import-not-found]
    except ImportError as exc:
        return OCRResult(
            text="",
            image_path=str(image_path),
            backend="manga_ocr",
            error=f"manga_ocr is not installed ({exc}). Install with: pip install manga-ocr",
        )

    if _MANGA_OCR_INSTANCE is None:
        _MANGA_OCR_INSTANCE = MangaOcr()

    text = str(_MANGA_OCR_INSTANCE(str(image_path)) or "").strip()
    return OCRResult(text=text, image_path=str(image_path), backend="manga_ocr")


def _run_rapidocr(image_path: Path) -> OCRResult:
    global _RAPID_OCR_INSTANCE
    if _RAPID_OCR_INSTANCE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
        except ImportError:
            try:
                from rapidocr import RapidOCR  # type: ignore[import-not-found]
            except ImportError as exc:
                return OCRResult(
                    text="",
                    image_path=str(image_path),
                    backend="rapidocr",
                    error=(
                        f"rapidocr is not installed ({exc}). "
                        "Install with: pip install rapidocr-onnxruntime"
                    ),
                )
        _RAPID_OCR_INSTANCE = RapidOCR()

    output = _RAPID_OCR_INSTANCE(str(image_path))
    lines: list[str] = []
    scores: list[float] = []

    items = output[0] if isinstance(output, tuple) and output else output
    if items:
        for item in items:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                txt = str(item[1]).strip()
                if txt:
                    lines.append(txt)
                if len(item) >= 3:
                    try:
                        scores.append(float(item[2]))
                    except (TypeError, ValueError):
                        pass

    avg_conf = (sum(scores) / len(scores)) if scores else None
    return OCRResult(
        text="\n".join(lines).strip(),
        image_path=str(image_path),
        backend="rapidocr",
        confidence=avg_conf,
    )


def _run_vision_llm(image_path: Path, config: AppConfig) -> OCRResult:
    client = LLMClient(config)
    text = client.ocr_image(image_path)
    return OCRResult(text=text.strip(), image_path=str(image_path), backend="vision_llm")


def _select_tesseract_lang(requested: str, installed: list[str]) -> str:
    """Filter requested ``lang+lang`` spec to languages actually installed in Tesseract."""
    req_parts = [part.strip() for part in requested.split("+") if part.strip()]
    if not installed:
        return "+".join(req_parts) if req_parts else "eng"

    installed_set = set(installed)
    matched = [lang for lang in req_parts if lang in installed_set]
    if matched:
        return "+".join(matched)
    if "eng" in installed_set:
        return "eng"
    return installed[0]


def _run_tesseract(image_path: Path, config: AppConfig) -> OCRResult:
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return OCRResult(
            text="",
            image_path=str(image_path),
            backend="tesseract",
            error="tesseract binary is not installed.",
        )

    installed_langs = _get_tesseract_langs()
    effective_lang = _select_tesseract_lang(config.ocr_tesseract_lang, installed_langs)

    cmd = [tesseract, str(image_path), "stdout", "-l", effective_lang]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return OCRResult(
            text="",
            image_path=str(image_path),
            backend="tesseract",
            error=f"Tesseract execution failed: {exc}",
        )

    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        if "jpn" not in installed_langs:
            err_msg += (
                " (Hint: install Japanese tessdata with "
                "`sudo dnf install tesseract-langpack-jpn tesseract-langpack-jpn_vert`)"
            )
        return OCRResult(
            text="",
            image_path=str(image_path),
            backend="tesseract",
            error=err_msg,
        )

    text = (res.stdout or "").strip()
    return OCRResult(text=text, image_path=str(image_path), backend="tesseract")


def run_ocr(
    image_path: Path | str,
    config: AppConfig,
    backend: str | None = None,
) -> OCRResult:
    """Run OCR on ``image_path`` using the requested or auto-detected backend."""
    path = Path(image_path)
    chosen = (backend or config.ocr_backend or "auto").strip().lower()
    resolved = _resolve_auto_backend(config) if chosen == "auto" else chosen

    if not path.is_file():
        return OCRResult(
            text="",
            image_path=str(path),
            backend=resolved,
            error=f"Image file not found: {path}",
        )

    try:
        if resolved == "manga_ocr":
            return _run_manga_ocr(path)
        if resolved == "rapidocr":
            return _run_rapidocr(path)
        if resolved == "vision_llm":
            return _run_vision_llm(path, config)
        if resolved == "tesseract":
            return _run_tesseract(path, config)
        return OCRResult(
            text="",
            image_path=str(path),
            backend=resolved,
            error=f"Unknown OCR backend: {resolved!r}",
        )
    except Exception as exc:
        return OCRResult(
            text="",
            image_path=str(path),
            backend=resolved,
            error=str(exc),
        )
