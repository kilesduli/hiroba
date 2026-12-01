"""OCR backend detection and execution (Vision LLM, MangaOCR, RapidOCR, Tesseract)."""

from __future__ import annotations

import importlib.util
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageOps

from hiroba.config import AppConfig
from hiroba.llm import LLMClient
from hiroba.models import OCRResult

logger = logging.getLogger(__name__)

_MANGA_OCR_INSTANCE: Any = None
_RAPID_OCR_INSTANCE: Any = None

_CJK_INTER_SPACE_RE = re.compile(
    r"(?<=[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef])[ \t]+"
    r"(?=[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff00-\uffef])"
)

_LANG_FALLBACK_ALIASES: dict[str, tuple[str, ...]] = {
    "jpn": ("jpn", "script/Japanese"),
    "jpn_vert": ("jpn_vert", "script/Japanese_vert"),
    "script/Japanese": ("script/Japanese", "jpn"),
    "script/Japanese_vert": ("script/Japanese_vert", "jpn_vert"),
}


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
        has_jpn = any(code in langs for code in ("jpn", "script/Japanese"))
        if has_jpn:
            tess_detail = f"Installed ({tesseract_bin}); languages: {lang_list}"
        else:
            tess_detail = (
                f"Installed ({tesseract_bin}); languages: {lang_list}. "
                "Missing Japanese tessdata (jpn / script/Japanese) — install with: "
                "sudo dnf install tesseract-langpack-jpn tesseract-langpack-jpn_vert "
                "(or tesseract-script-japanese)"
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


DEFAULT_OCR_BACKEND_ORDER: tuple[str, ...] = (
    "manga_ocr",
    "rapidocr",
    "vision_llm",
    "tesseract",
)


def normalize_ocr_order(order: list[str] | tuple[str, ...] | None) -> list[str]:
    """Return a deduplicated list containing all known OCR backends in priority order."""
    known = set(DEFAULT_OCR_BACKEND_ORDER)
    out: list[str] = []
    for item in order or ():
        key = str(item).strip().lower()
        if key in known and key not in out:
            out.append(key)
    for item in DEFAULT_OCR_BACKEND_ORDER:
        if item not in out:
            out.append(item)
    return out


def _resolve_ordered_candidates(config: AppConfig) -> list[str]:
    """Return enabled & available OCR backends in user-configured priority order."""
    detected = {b["id"]: b for b in detect_available_backends(config)}
    order = normalize_ocr_order(getattr(config, "ocr_backend_order", None))
    enabled_raw = getattr(config, "ocr_enabled_backends", None)
    enabled = set(DEFAULT_OCR_BACKEND_ORDER) if enabled_raw is None else {
        str(x).strip().lower() for x in enabled_raw
    }
    return [
        bid
        for bid in order
        if bid in enabled and detected.get(bid, {}).get("available")
    ]


def _resolve_auto_backend(config: AppConfig) -> str:
    """Pick the highest-priority enabled & available OCR backend."""
    candidates = _resolve_ordered_candidates(config)
    return candidates[0] if candidates else "tesseract"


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


def _select_tesseract_lang(
    requested: str,
    installed: list[str],
    *,
    is_vertical: bool = False,
) -> str:
    """Resolve requested ``lang+lang`` spec against installed Tesseract languages.

    Automatically maps ``jpn`` <-> ``script/Japanese`` and ``jpn_vert`` <->
    ``script/Japanese_vert``, and picks horizontal vs vertical Japanese models
    according to image aspect ratio so they do not conflict.
    """
    req_parts = [part.strip() for part in requested.split("+") if part.strip()]
    if not installed:
        return "+".join(req_parts) if req_parts else "eng"

    installed_set = set(installed)
    matched: list[str] = []
    for lang in req_parts:
        candidates = _LANG_FALLBACK_ALIASES.get(lang, (lang,))
        for cand in candidates:
            if cand in installed_set:
                if cand not in matched:
                    matched.append(cand)
                break

    if matched:
        vert_models = {"jpn_vert", "script/Japanese_vert"}
        horiz_models = {"jpn", "script/Japanese"}
        has_horiz = any(m in horiz_models for m in matched)
        has_vert = any(m in vert_models for m in matched)

        if is_vertical and has_vert:
            # Prefer vertical Japanese model for tall vertical text blocks
            matched = [m for m in matched if m not in horiz_models]
        elif not is_vertical and has_horiz:
            # Avoid mixing vertical model into horizontal text (reduces accuracy)
            matched = [m for m in matched if m not in vert_models]

        return "+".join(matched)

    for fallback in ("jpn", "script/Japanese", "eng"):
        if fallback in installed_set:
            return fallback
    return installed[0]


def _clean_japanese_ocr_text(text: str) -> str:
    """Strip spurious spaces Tesseract inserts between adjacent CJK/kana characters."""
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = _CJK_INTER_SPACE_RE.sub("", raw_line.strip())
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


_CJK_OR_KANA_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")
_ASCII_ARTIFACT_RE = re.compile(r"[\[\]|{}~^\\`]")


def _estimate_border_color(rgb_img: Image.Image) -> tuple[int, int, int]:
    """Estimate background color from edge pixels so padding blends with light or dark crops."""
    w, h = rgb_img.size
    if w <= 0 or h <= 0:
        return (255, 255, 255)
    coords = [
        (0, 0),
        (w - 1, 0),
        (0, h - 1),
        (w - 1, h - 1),
        (w // 2, 0),
        (w // 2, h - 1),
        (0, h // 2),
        (w - 1, h // 2),
    ]
    samples = [rgb_img.getpixel((x, y)) for x, y in coords]
    r = sorted(int(p[0]) for p in samples)[len(samples) // 2]
    g = sorted(int(p[1]) for p in samples)[len(samples) // 2]
    b = sorted(int(p[2]) for p in samples)[len(samples) // 2]
    return (r, g, b)


def _looks_like_cjk_misread_as_ascii(text: str) -> bool:
    """Return True when mixed ``jpn+eng`` OCR output looks like CJK misread as ASCII noise."""
    cleaned = (text or "").strip()
    if not cleaned:
        return True
    if _CJK_OR_KANA_RE.search(cleaned):
        return False
    # Bracket/pipe/brace artifacts inside short text strongly indicate broken kanji strokes (e.g. "fee Fe] A.")
    if _ASCII_ARTIFACT_RE.search(cleaned):
        return True
    tokens = cleaned.split()
    if 1 <= len(tokens) <= 6 and len(cleaned) <= 32:
        # Uncommon single-char fragments or weird casing like "wee Le A"
        weird = sum(
            1
            for tok in tokens
            if len(re.sub(r"[^A-Za-z]", "", tok)) <= 1
            or (len(tok) >= 2 and any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok))
        )
        if weird >= max(1, (len(tokens) + 1) // 2):
            return True
    return False


def _prepare_tesseract_image(image_path: Path) -> tuple[Path, bool, Path | None]:
    """Inspect orientation and gently prepare small crops for Tesseract 5 LSTM recognition.

    Tesseract 5 LSTM works best around ~30-64px glyph height. Only truly small crops
    (``min(w, h) < 64``) are upscaled so already-large word screenshots (e.g. 130px tall)
    are never over-enlarged into broken strokes.

    Returns ``(effective_path, is_vertical, temp_path_to_cleanup)``.
    """
    try:
        with Image.open(image_path) as img:
            w, h = img.size
            is_vertical = h > max(w, 1) * 1.5 and w < 260
            minor = min(w, h)
            if minor < 64:
                scale = 3 if minor < 32 else 2
                rgb = img.convert("RGB")
                fill = _estimate_border_color(rgb)
                resized = rgb.resize(
                    (w * scale, h * scale),
                    Image.Resampling.LANCZOS,
                )
                padded = ImageOps.expand(resized, border=16, fill=fill)
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_path = Path(tf.name)
                padded.save(tmp_path, format="PNG")
                return tmp_path, is_vertical, tmp_path
            if minor < 220 and max(w, h) < 600:
                # Tight crop with already-good resolution: add only a quiet matching border (no upscaling)
                rgb = img.convert("RGB")
                fill = _estimate_border_color(rgb)
                padded = ImageOps.expand(rgb, border=16, fill=fill)
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_path = Path(tf.name)
                padded.save(tmp_path, format="PNG")
                return tmp_path, is_vertical, tmp_path
            return image_path, is_vertical, None
    except Exception:
        return image_path, False, None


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
    eff_img, is_vertical, tmp_path = _prepare_tesseract_image(image_path)
    effective_lang = _select_tesseract_lang(
        config.ocr_tesseract_lang,
        installed_langs,
        is_vertical=is_vertical,
    )

    psm = "5" if is_vertical else "6"
    cmd = [tesseract, str(eff_img), "stdout", "-l", effective_lang, "--psm", psm]
    logger.debug(
        "[OCR:tesseract] 执行命令: lang=%s, psm=%s, vertical=%s, preprocessed=%s",
        effective_lang,
        psm,
        is_vertical,
        tmp_path is not None,
    )
    try:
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
            has_jpn = any(code in installed_langs for code in ("jpn", "script/Japanese"))
            if not has_jpn:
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

        raw_text = (res.stdout or "").strip()
        text = _clean_japanese_ocr_text(raw_text)

        # If mixed Japanese+eng produced empty or noisy ASCII gibberish, retry with Japanese-only model
        lang_parts = [p.strip() for p in effective_lang.split("+") if p.strip()]
        jpn_parts = [p for p in lang_parts if p in {"jpn", "jpn_vert", "script/Japanese", "script/Japanese_vert"}]
        if jpn_parts and len(lang_parts) > len(jpn_parts) and _looks_like_cjk_misread_as_ascii(text):
            jpn_only_lang = "+".join(jpn_parts)
            retry_cmd = [tesseract, str(eff_img), "stdout", "-l", jpn_only_lang, "--psm", psm]
            logger.debug(
                "[OCR:tesseract] 混合语言输出疑似误识 (%r)，尝试纯日语重识: lang=%s",
                text[:80],
                jpn_only_lang,
            )
            try:
                retry_res = subprocess.run(
                    retry_cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if retry_res.returncode == 0:
                    retry_clean = _clean_japanese_ocr_text((retry_res.stdout or "").strip())
                    if retry_clean and _CJK_OR_KANA_RE.search(retry_clean):
                        text = retry_clean
            except (OSError, subprocess.SubprocessError):
                pass

        logger.debug("[OCR:tesseract] 原始=%r -> 清理后=%r", raw_text[:120], text[:120])
        return OCRResult(text=text, image_path=str(image_path), backend="tesseract")
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _execute_single_backend(resolved: str, path: Path, config: AppConfig) -> OCRResult:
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


def run_ocr(
    image_path: Path | str,
    config: AppConfig,
    backend: str | None = None,
) -> OCRResult:
    """Run OCR on ``image_path`` using an explicit backend or user-ordered priority cascade."""
    path = Path(image_path)
    chosen = (backend or config.ocr_backend or "auto").strip().lower()

    if not path.is_file():
        return OCRResult(
            text="",
            image_path=str(path),
            backend=chosen if chosen != "auto" else _resolve_auto_backend(config),
            error=f"Image file not found: {path}",
        )

    if chosen != "auto":
        logger.debug("[OCR] 使用指定引擎: %s", chosen)
        return _execute_single_backend(chosen, path, config)

    candidates = _resolve_ordered_candidates(config)
    if not candidates:
        logger.warning("[OCR] 没有已启用且可用的 OCR 引擎")
        return OCRResult(
            text="",
            image_path=str(path),
            backend="none",
            error="没有已启用且可用的 OCR 引擎，请在「设置 → OCR 与扩展」中启用至少一个可用引擎。",
        )

    logger.debug("[OCR] 按优先级尝试引擎: %s", candidates)
    last_result: OCRResult | None = None
    for cand in candidates:
        res = _execute_single_backend(cand, path, config)
        if not res.error and res.text.strip():
            logger.debug("[OCR] 引擎 %s 识别成功 (%d 字符)", cand, len(res.text.strip()))
            return res
        logger.debug(
            "[OCR] 引擎 %s 未返回有效文本 (error=%r)，尝试下一个引擎",
            cand,
            res.error,
        )
        last_result = res

    return last_result or OCRResult(
        text="",
        image_path=str(path),
        backend=candidates[-1],
        error="所有已启用的 OCR 引擎均未能识别到文字。",
    )
