"""One-click Python dependency installer & environment checker for Hiroba (`hiroba-setup`)."""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


OPTIONAL_GROUPS: dict[str, list[str]] = {
    "en": ["nltk>=3.8"],
    "ja": ["fugashi>=1.3", "unidic-lite>=1.0"],
    "ocr": ["rapidocr-onnxruntime"],
    "manga-ocr": ["manga-ocr"],
}


def _in_venv() -> bool:
    return sys.prefix != sys.base_prefix


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _check_gtk4() -> tuple[bool, str]:
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: F401

        return True, f"PyGObject + GTK4 + Adw ({gi.__file__})"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _check_nltk_tagger() -> bool:
    if not _has_module("nltk"):
        return False
    try:
        import nltk

        for path in ("taggers/averaged_perceptron_tagger_eng", "taggers/averaged_perceptron_tagger"):
            try:
                nltk.data.find(path)
                return True
            except LookupError:
                continue
        return False
    except Exception:
        return False


def inspect_environment() -> dict[str, Any]:
    """Collect status of Python interpreter, core deps, optional Python deps, and system binaries."""
    gtk_ok, gtk_detail = _check_gtk4()
    return {
        "python": sys.executable,
        "version": sys.version.split()[0],
        "in_venv": _in_venv(),
        "core": {
            "gtk4_adw": {"ok": gtk_ok, "detail": gtk_detail},
            "pillow": {"ok": _has_module("PIL"), "detail": "Pillow"},
            "requests": {"ok": _has_module("requests"), "detail": "requests"},
        },
        "python_optional": {
            "nltk": {"ok": _has_module("nltk"), "tagger_data": _check_nltk_tagger()},
            "spacy": {"ok": _has_module("spacy")},
            "sudachipy": {"ok": _has_module("sudachipy")},
            "fugashi": {"ok": _has_module("fugashi")},
            "rapidocr": {
                "ok": _has_module("rapidocr_onnxruntime") or _has_module("rapidocr"),
            },
            "manga_ocr": {"ok": _has_module("manga_ocr")},
        },
        "system_tools": {
            "mecab": shutil.which("mecab"),
            "tesseract": shutil.which("tesseract"),
            "mpv": shutil.which("mpv"),
            "ffmpeg": shutil.which("ffmpeg"),
            "wl-copy": shutil.which("wl-copy"),
            "uv": shutil.which("uv"),
            "pipx": shutil.which("pipx"),
        },
    }


def _build_pip_install_cmd(packages: list[str], *, python_exe: str | None = None) -> list[str]:
    """Choose the best package installer for the active environment (`uv pip` or `python -m pip`)."""
    exe = python_exe or sys.executable
    # If running inside a uv-managed venv (often without pip installed), use `uv pip install --python`
    has_pip = importlib.util.find_spec("pip") is not None
    uv_bin = shutil.which("uv")
    if not has_pip and uv_bin:
        return [uv_bin, "pip", "install", "--python", exe, *packages]
    if uv_bin and _in_venv():
        return [uv_bin, "pip", "install", "--python", exe, *packages]
    return [exe, "-m", "pip", "install", *packages]


def install_python_packages(packages: list[str], *, python_exe: str | None = None) -> bool:
    """Install Python packages into the current Hiroba environment."""
    if not packages:
        return True
    cmd = _build_pip_install_cmd(packages, python_exe=python_exe)
    print(f"[hiroba-setup] 执行: {' '.join(cmd)}")
    proc = subprocess.run(cmd, check=False)
    return proc.returncode == 0


def ensure_nltk_tagger_data() -> bool:
    """Download NLTK ``averaged_perceptron_tagger_eng`` with the ``nltk.pathsec`` compatibility patch."""
    if _check_nltk_tagger():
        print("[hiroba-setup] ✓ NLTK averaged_perceptron_tagger_eng 数据已就绪")
        return True
    try:
        import nltk

        try:
            import nltk.pathsec as ps  # type: ignore[import-not-found]

            ps.ENFORCE = False
        except Exception:
            pass

        print("[hiroba-setup] 正在下载 NLTK averaged_perceptron_tagger_eng 模型数据...")
        ok = bool(nltk.download("averaged_perceptron_tagger_eng", quiet=False))
        if ok or _check_nltk_tagger():
            print("[hiroba-setup] ✓ NLTK 词性模型下载完成")
            return True
        print("[hiroba-setup] ✗ NLTK 词性模型下载失败，请检查网络连接")
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"[hiroba-setup] ✗ 下载 NLTK 模型时出错: {exc}")
        return False


def print_status_report(env: dict[str, Any] | None = None) -> None:
    """Print a human-readable environment readiness report."""
    info = env or inspect_environment()
    venv_tag = "venv 虚拟环境" if info["in_venv"] else "系统 Python"
    print(f"Hiroba Python 环境: {info['python']} (Python {info['version']}, {venv_tag})")
    print("\n[核心依赖]")
    for key, val in info["core"].items():
        mark = "✓" if val["ok"] else "✗"
        print(f"  {mark} {key}: {'就绪' if val['ok'] else val['detail']}")

    print("\n[Python 可选增强依赖]")
    opt = info["python_optional"]
    nltk_ok = opt["nltk"]["ok"]
    nltk_data = opt["nltk"]["tagger_data"]
    print(
        f"  {'✓' if (nltk_ok and nltk_data) else ('⚠' if nltk_ok else '·')} "
        f"nltk (英文词性推断): {'已安装 + 模型就绪' if (nltk_ok and nltk_data) else ('已安装但缺少模型数据' if nltk_ok else '未安装')}"
    )
    for key, label in (
        ("spacy", "spaCy (英文词性推断)"),
        ("sudachipy", "SudachiPy (日语分词)"),
        ("fugashi", "fugashi (日语分词)"),
        ("rapidocr", "RapidOCR (本地 ONNX OCR)"),
        ("manga_ocr", "MangaOCR (本地漫画日语 OCR)"),
    ):
        ok = bool(opt[key]["ok"])
        print(f"  {'✓' if ok else '·'} {label}: {'已安装' if ok else '未安装'}")

    print("\n[系统二进制工具]")
    for key, path in info["system_tools"].items():
        print(f"  {'✓' if path else '·'} {key}: {path or '未检测到'}")

    if not info["core"]["gtk4_adw"]["ok"]:
        print(
            "\n提示：当前环境无法导入 GTK4/Adwaita (PyGObject)。"
            "请确认已安装系统包 python3-gobject / gtk4 / libadwaita，并使用 --system-site-packages 创建 venv。"
        )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for `hiroba-setup` and `hiroba --setup-deps`."""
    parser = argparse.ArgumentParser(
        prog="hiroba-setup",
        description="一键检测并安装 Hiroba 的 Python 可选依赖与离线模型数据（NLTK 等）。",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅检测当前环境与依赖状态，不执行安装。",
    )
    parser.add_argument(
        "--en",
        dest="with_en",
        action="store_true",
        default=True,
        help="安装英文上下文词性标注依赖 (nltk + averaged_perceptron_tagger_eng)（默认开启）。",
    )
    parser.add_argument(
        "--no-en",
        dest="with_en",
        action="store_false",
        help="跳过英文词性依赖 (nltk)。",
    )
    parser.add_argument(
        "--ja",
        dest="with_ja",
        action="store_true",
        default=False,
        help="安装 Python 日语分词依赖 (fugashi + unidic-lite)。",
    )
    parser.add_argument(
        "--ocr",
        dest="with_ocr",
        action="store_true",
        default=False,
        help="安装本地 RapidOCR (rapidocr-onnxruntime)。",
    )
    parser.add_argument(
        "--manga-ocr",
        dest="with_manga_ocr",
        action="store_true",
        default=False,
        help="安装本地 MangaOCR (manga-ocr，体积较大)。",
    )
    parser.add_argument(
        "--all",
        dest="with_all",
        action="store_true",
        default=False,
        help="安装全部常用 Python 可选依赖（nltk + rapidocr + manga-ocr）。",
    )
    args = parser.parse_args(argv)

    if args.check:
        print_status_report()
        return 0

    env = inspect_environment()
    packages: list[str] = []

    if not env["core"]["pillow"]["ok"]:
        packages.append("Pillow>=10.0")
    if not env["core"]["requests"]["ok"]:
        packages.append("requests>=2.31")

    want_en = args.with_en or args.with_all
    want_ja = args.with_ja
    want_ocr = args.with_ocr or args.with_all
    want_manga = args.with_manga_ocr or args.with_all

    if want_en and not env["python_optional"]["nltk"]["ok"]:
        packages.extend(OPTIONAL_GROUPS["en"])
    if want_ja and not env["python_optional"]["fugashi"]["ok"]:
        packages.extend(OPTIONAL_GROUPS["ja"])
    if want_ocr and not env["python_optional"]["rapidocr"]["ok"]:
        packages.extend(OPTIONAL_GROUPS["ocr"])
    if want_manga and not env["python_optional"]["manga_ocr"]["ok"]:
        packages.extend(OPTIONAL_GROUPS["manga-ocr"])

    ok = True
    if packages:
        ok = install_python_packages(packages)
    else:
        print("[hiroba-setup] 所有选定的 Python 包均已安装，无需重复下载。")

    if ok and want_en:
        ok = ensure_nltk_tagger_data() and ok

    print("")
    print_status_report()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
