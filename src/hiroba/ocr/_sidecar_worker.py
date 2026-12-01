"""Standalone JSON-lines OCR worker executed inside Hiroba's isolated OCR venv.

Allows heavy ML OCR backends (``rapidocr-onnxruntime`` / ``manga-ocr``) to run under a
compatible Python version (e.g. Python 3.11-3.13) even when Hiroba's GTK4 host runs on
Python 3.15+, while keeping ML memory isolated from the GUI process.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any


def _load_backend(backend: str) -> Any:
    if backend == "manga_ocr":
        from manga_ocr import MangaOcr  # type: ignore[import-not-found]

        return MangaOcr()
    if backend == "rapidocr":
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
        except ImportError:
            from rapidocr import RapidOCR  # type: ignore[import-not-found]
        return RapidOCR()
    raise ValueError(f"Unsupported sidecar OCR backend: {backend!r}")


def _run_once(backend: str, engine: Any, image_path: str) -> dict[str, Any]:
    if backend == "manga_ocr":
        text = str(engine(image_path) or "").strip()
        return {"text": text, "confidence": None, "error": None}

    output = engine(image_path)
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
    return {"text": "\n".join(lines).strip(), "confidence": avg_conf, "error": None}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        sys.stderr.write("Usage: _sidecar_worker.py <manga_ocr|rapidocr>\n")
        return 2
    backend = argv[1].strip().lower()
    engine: Any = None

    # Dedicate the original stdout FD exclusively to JSON-lines IPC and route any
    # stray Python/C++ library stdout output to stderr so the protocol never desyncs.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                image_path = str(req.get("image") or "").strip()
                if not image_path:
                    resp = {"text": "", "confidence": None, "error": "Missing image path"}
                else:
                    if engine is None:
                        engine = _load_backend(backend)
                    resp = _run_once(backend, engine, image_path)
            except Exception as exc:  # noqa: BLE001
                resp = {"text": "", "confidence": None, "error": str(exc)}
            proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            proto_out.flush()
    finally:
        try:
            proto_out.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
