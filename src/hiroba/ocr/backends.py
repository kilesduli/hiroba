"""OCR backend detection and execution (Vision LLM, MangaOCR, RapidOCR, Tesseract)."""

from __future__ import annotations

import atexit
from collections import deque
import importlib.util
import json
import logging
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from hiroba.config import AppConfig, get_data_dir
from hiroba.llm import LLMClient
from hiroba.models import OCRResult
from hiroba.net import normalize_priority_order
from hiroba.services.card_builder import is_llm_configured

logger = logging.getLogger(__name__)

_MANGA_OCR_INSTANCE: Any = None
_MANGA_OCR_LOCK = threading.Lock()
_RAPID_OCR_INSTANCE: Any = None
_RAPID_OCR_LOCK = threading.Lock()
_SIDECAR_WORKERS: dict[str, "_SidecarOCRProcess"] = {}
_SIDECAR_LOCK = threading.Lock()
_SIDECAR_MODULES_CACHE: tuple[Path | None, float, set[str]] | None = None
_SIDECAR_MODULES_LOCK = threading.Lock()
_TESSERACT_LANGS_CACHE: tuple[str, float, float, float, list[str]] | None = None
_TESSERACT_LANGS_LOCK = threading.Lock()
_TESSERACT_LANGS_TTL = 30.0
_SIDECAR_INFER_TIMEOUT = 120.0


def invalidate_sidecar_cache() -> None:
    """Clear the cached OCR sidecar installed-module probe."""
    global _SIDECAR_MODULES_CACHE
    with _SIDECAR_MODULES_LOCK:
        _SIDECAR_MODULES_CACHE = None


def shutdown_sidecar_workers() -> None:
    """Terminate all active OCR sidecar processes cleanly."""
    with _SIDECAR_LOCK:
        workers = list(_SIDECAR_WORKERS.values())
        _SIDECAR_WORKERS.clear()
    for worker in workers:
        worker.close()


atexit.register(shutdown_sidecar_workers)


def get_ocr_sidecar_python() -> Path | None:
    """Return the Python binary inside Hiroba's dedicated OCR sidecar venv if present."""
    py = get_data_dir() / "ocr-venv" / "bin" / "python"
    return py if py.is_file() else None


def _sidecar_site_packages_mtime(py: Path) -> float:
    """Compute a freshness key covering site-packages inside the sidecar venv."""
    venv_root = py.parent.parent
    candidates = list((venv_root / "lib").glob("python*/site-packages"))
    candidates.append(venv_root / "lib")
    candidates.append(py)
    latest = 0.0
    for path in candidates:
        try:
            if path.exists():
                latest = max(latest, path.stat().st_mtime)
        except OSError:
            continue
    return latest


def _sidecar_installed_modules() -> set[str]:
    """Probe which OCR packages are installed in the sidecar OCR venv (mtime-cached)."""
    global _SIDECAR_MODULES_CACHE
    py = get_ocr_sidecar_python()
    if py is None:
        return set()
    mtime = _sidecar_site_packages_mtime(py)
    with _SIDECAR_MODULES_LOCK:
        if (
            _SIDECAR_MODULES_CACHE is not None
            and _SIDECAR_MODULES_CACHE[0] == py
            and _SIDECAR_MODULES_CACHE[1] == mtime
        ):
            return set(_SIDECAR_MODULES_CACHE[2])

    probe_code = (
        "import importlib.util, json; "
        "mods=['manga_ocr','rapidocr_onnxruntime','rapidocr']; "
        "print(json.dumps([m for m in mods if importlib.util.find_spec(m) is not None]))"
    )
    found: set[str] = set()
    try:
        res = subprocess.run(
            [str(py), "-c", probe_code],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip())
            if isinstance(data, list):
                found = {str(x) for x in data}
    except Exception:
        found = set()
    with _SIDECAR_MODULES_LOCK:
        _SIDECAR_MODULES_CACHE = (py, mtime, set(found))
    return found


class _SidecarOCRProcess:
    """Persistent JSON-lines subprocess running an OCR model inside the isolated OCR venv."""

    def __init__(self, python_path: Path, backend: str, timeout: float = _SIDECAR_INFER_TIMEOUT) -> None:
        self.python_path = python_path
        self.backend = backend
        self.timeout = float(timeout)
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_buf = bytearray()
        self._stderr_tail: deque[str] = deque(maxlen=64)
        self._stderr_thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _drain_stderr(self, stream: Any, buf: deque[str]) -> None:
        try:
            for line in stream:
                stripped = line.rstrip()
                if stripped:
                    buf.append(stripped)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        worker_script = Path(__file__).with_name("_sidecar_worker.py")
        self._stdout_buf.clear()
        self._stderr_tail = deque(maxlen=64)
        proc = subprocess.Popen(
            [str(self.python_path), str(worker_script), self.backend],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._proc = proc
        if proc.stderr is not None:
            t = threading.Thread(
                target=self._drain_stderr,
                args=(proc.stderr, self._stderr_tail),
                name=f"hiroba-ocr-stderr-{self.backend}",
                daemon=True,
            )
            self._stderr_thread = t
            t.start()
        return proc

    def _readline_with_timeout(self, stream: Any, timeout: float) -> tuple[bool, str]:
        """Read one UTF-8 line using raw ``os.read`` into a per-instance buffer with a monotonic deadline."""
        try:
            fd = stream.fileno()
        except Exception:
            return True, stream.readline()

        deadline = time.monotonic() + max(0.0, float(timeout))
        sel = selectors.DefaultSelector()
        try:
            sel.register(fd, selectors.EVENT_READ)
            while True:
                nl_idx = self._stdout_buf.find(b"\n")
                if nl_idx != -1:
                    raw_line = bytes(self._stdout_buf[: nl_idx + 1])
                    del self._stdout_buf[: nl_idx + 1]
                    return True, raw_line.decode("utf-8", errors="replace")

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False, ""

                events = sel.select(timeout=remaining)
                if not events:
                    return False, ""

                chunk = os.read(fd, 4096)
                if not chunk:
                    if self._stdout_buf:
                        raw_line = bytes(self._stdout_buf)
                        self._stdout_buf.clear()
                        return True, raw_line.decode("utf-8", errors="replace")
                    return True, ""
                self._stdout_buf.extend(chunk)
        finally:
            sel.close()

    def infer(self, image_path: Path) -> OCRResult:
        with self._lock:
            proc = self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(json.dumps({"image": str(image_path)}, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                ready, line = self._readline_with_timeout(proc.stdout, self.timeout)
            except Exception as exc:  # noqa: BLE001
                self._reset()
                return OCRResult(
                    text="",
                    image_path=str(image_path),
                    backend=self.backend,
                    error=f"OCR sidecar communication failed: {exc}",
                )

            if not ready:
                err_tail = "\n".join(self._stderr_tail)[-300:]
                self._reset()
                return OCRResult(
                    text="",
                    image_path=str(image_path),
                    backend=self.backend,
                    error=f"OCR sidecar timed out after {int(self.timeout)}s. {err_tail}".strip(),
                )

            if not line:
                err_tail = "\n".join(self._stderr_tail)[-300:]
                self._reset()
                return OCRResult(
                    text="",
                    image_path=str(image_path),
                    backend=self.backend,
                    error=err_tail or "OCR sidecar worker exited unexpectedly.",
                )

            try:
                data = json.loads(line)
            except ValueError as exc:
                self._reset()
                return OCRResult(
                    text="",
                    image_path=str(image_path),
                    backend=self.backend,
                    error=f"Invalid JSON from OCR sidecar: {exc}",
                )
            return OCRResult(
                text=str(data.get("text") or "").strip(),
                image_path=str(image_path),
                backend=self.backend,
                confidence=data.get("confidence"),
                error=data.get("error"),
            )

    def _reset(self) -> None:
        proc = self._proc
        self._proc = None
        self._stdout_buf.clear()
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
            else:
                proc.wait(timeout=0.5)
        except Exception:
            pass

    def close(self) -> None:
        with self._lock:
            self._reset()


def _run_sidecar_ocr(backend: str, image_path: Path) -> OCRResult | None:
    py = get_ocr_sidecar_python()
    if py is None:
        return None
    mods = _sidecar_installed_modules()
    needed = {"manga_ocr"} if backend == "manga_ocr" else {"rapidocr_onnxruntime", "rapidocr"}
    if not (mods & needed):
        return None
    old_worker: _SidecarOCRProcess | None = None
    with _SIDECAR_LOCK:
        worker = _SIDECAR_WORKERS.get(backend)
        if worker is None or worker.python_path != py:
            old_worker = worker
            worker = _SidecarOCRProcess(py, backend)
            _SIDECAR_WORKERS[backend] = worker
    if old_worker is not None:
        old_worker.close()
    return worker.infer(image_path)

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


def _tessdata_dir_mtime(tesseract_bin: str) -> float:
    """Return latest mtime across known tessdata directories so newly installed langpacks invalidate cache."""
    candidates: list[Path] = []
    env_dir = os.environ.get("TESSDATA_PREFIX", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
        candidates.append(Path(env_dir) / "tessdata")
    try:
        bin_prefix = Path(tesseract_bin).resolve().parent.parent
        candidates.append(bin_prefix / "share" / "tesseract" / "tessdata")
        candidates.append(bin_prefix / "share" / "tessdata")
    except OSError:
        pass
    candidates.extend(
        [
            Path("/usr/share/tesseract/tessdata"),
            Path("/usr/share/tesseract-ocr/5/tessdata"),
            Path("/usr/share/tesseract-ocr/4.00/tessdata"),
            Path("/usr/local/share/tessdata"),
        ]
    )
    latest = 0.0
    for directory in candidates:
        try:
            if directory.is_dir():
                latest = max(latest, directory.stat().st_mtime)
        except OSError:
            continue
    return latest


def _get_tesseract_langs() -> list[str]:
    """Return installed Tesseract language codes (cached by binary/tessdata mtime + short TTL)."""
    global _TESSERACT_LANGS_CACHE
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return []
    try:
        bin_mtime = Path(tesseract).stat().st_mtime
    except OSError:
        bin_mtime = 0.0
    tessdata_mtime = _tessdata_dir_mtime(tesseract)
    now = time.monotonic()
    with _TESSERACT_LANGS_LOCK:
        if (
            _TESSERACT_LANGS_CACHE is not None
            and _TESSERACT_LANGS_CACHE[0] == tesseract
            and _TESSERACT_LANGS_CACHE[1] == bin_mtime
            and _TESSERACT_LANGS_CACHE[2] == tessdata_mtime
            and (now - _TESSERACT_LANGS_CACHE[3]) < _TESSERACT_LANGS_TTL
        ):
            return list(_TESSERACT_LANGS_CACHE[4])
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
    with _TESSERACT_LANGS_LOCK:
        _TESSERACT_LANGS_CACHE = (tesseract, bin_mtime, tessdata_mtime, time.monotonic(), list(langs))
    return langs


def detect_available_backends(config: AppConfig) -> list[dict[str, Any]]:
    """Inspect installed/configured OCR backends and return status descriptors."""
    results: list[dict[str, Any]] = []

    # 1. Vision LLM
    vision_available = is_llm_configured(config)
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

    sidecar_mods = _sidecar_installed_modules()

    # 2. MangaOCR
    manga_in_proc = importlib.util.find_spec("manga_ocr") is not None
    manga_in_sidecar = "manga_ocr" in sidecar_mods
    manga_available = manga_in_proc or manga_in_sidecar
    results.append(
        {
            "id": "manga_ocr",
            "name": "MangaOCR (Local Japanese)",
            "available": manga_available,
            "detail": (
                "Installed (offline Japanese manga/game OCR)."
                if manga_in_proc
                else (
                    "Installed in isolated OCR venv (offline Japanese manga/game OCR)."
                    if manga_in_sidecar
                    else "Not installed. Run: hiroba-setup --manga-ocr"
                )
            ),
        }
    )

    # 3. RapidOCR
    rapid_in_proc = (
        importlib.util.find_spec("rapidocr_onnxruntime") is not None
        or importlib.util.find_spec("rapidocr") is not None
    )
    rapid_in_sidecar = bool({"rapidocr_onnxruntime", "rapidocr"} & sidecar_mods)
    rapid_available = rapid_in_proc or rapid_in_sidecar
    results.append(
        {
            "id": "rapidocr",
            "name": "RapidOCR (ONNX Local)",
            "available": rapid_available,
            "detail": (
                "Installed (fast offline ONNX OCR)."
                if rapid_in_proc
                else (
                    "Installed in isolated OCR venv (fast offline ONNX OCR)."
                    if rapid_in_sidecar
                    else "Not installed. Run: hiroba-setup --ocr"
                )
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
    return normalize_priority_order(order, DEFAULT_OCR_BACKEND_ORDER)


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
        sidecar_res = _run_sidecar_ocr("manga_ocr", image_path)
        if sidecar_res is not None:
            return sidecar_res
        return OCRResult(
            text="",
            image_path=str(image_path),
            backend="manga_ocr",
            error=f"manga_ocr is not installed ({exc}). Run: hiroba-setup --manga-ocr",
        )

    with _MANGA_OCR_LOCK:
        if _MANGA_OCR_INSTANCE is None:
            _MANGA_OCR_INSTANCE = MangaOcr()
        text = str(_MANGA_OCR_INSTANCE(str(image_path)) or "").strip()
    return OCRResult(text=text, image_path=str(image_path), backend="manga_ocr")


def _run_rapidocr(image_path: Path) -> OCRResult:
    global _RAPID_OCR_INSTANCE
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except ImportError:
        try:
            from rapidocr import RapidOCR  # type: ignore[import-not-found]
        except ImportError as exc:
            sidecar_res = _run_sidecar_ocr("rapidocr", image_path)
            if sidecar_res is not None:
                return sidecar_res
            return OCRResult(
                text="",
                image_path=str(image_path),
                backend="rapidocr",
                error=(
                    f"rapidocr is not installed ({exc}). "
                    "Run: hiroba-setup --ocr"
                ),
            )

    with _RAPID_OCR_LOCK:
        if _RAPID_OCR_INSTANCE is None:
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
    with LLMClient(config) as client:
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
    tmp_path: Path | None = None
    try:
        with Image.open(image_path) as img:
            w, h = img.size
            is_vertical = h > max(w, 1) * 1.5 and w < 260
            minor = min(w, h)
            if minor < 64:
                scale = 3 if minor < 32 else 2
                rgb = img.convert("RGB")
                fill = _estimate_border_color(rgb)
                prepared = rgb.resize((w * scale, h * scale), Image.Resampling.LANCZOS)
            elif minor < 220 and max(w, h) < 600:
                # Tight crop with already-good resolution: add only a quiet matching border
                rgb = img.convert("RGB")
                fill = _estimate_border_color(rgb)
                prepared = rgb
            else:
                return image_path, is_vertical, None

            padded = ImageOps.expand(prepared, border=16, fill=fill)
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                tmp_path = Path(tf.name)
            padded.save(tmp_path, format="PNG")
            return tmp_path, is_vertical, tmp_path
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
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
