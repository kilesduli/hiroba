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


def _check_nltk_wordnet() -> bool:
    if not _has_module("nltk"):
        return False
    try:
        import nltk

        for path in ("corpora/wordnet", "corpora/wordnet.zip"):
            try:
                nltk.data.find(path)
                return True
            except LookupError:
                continue
        return False
    except Exception:
        return False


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


def get_ocr_venv_dir() -> Path:
    """Return the dedicated sidecar venv path for heavy ML OCR backends (RapidOCR / MangaOCR)."""
    from hiroba.config import get_data_dir

    return get_data_dir() / "ocr-venv"


def get_ocr_venv_python() -> Path | None:
    py = get_ocr_venv_dir() / "bin" / "python"
    return py if py.is_file() else None


def find_compatible_ocr_python(override: str | None = None) -> str | None:
    """Find a Python 3.11-3.13 interpreter compatible with ``onnxruntime`` & ``torch`` wheels."""
    candidates: list[str] = []
    if override:
        candidates.append(override)
    for name in ("python3.12", "python3.13", "python3.11"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
        sys_path = Path("/usr/bin") / name
        if sys_path.is_file():
            candidates.append(str(sys_path))

    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        try:
            proc = subprocess.run(
                [cand, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode != 0:
                continue
            ver_parts = proc.stdout.strip().split(".")
            if len(ver_parts) == 2:
                maj, minor = int(ver_parts[0]), int(ver_parts[1])
                if maj == 3 and 10 <= minor <= 13:
                    return cand
        except Exception:
            continue
    return None


def ensure_ocr_venv(python_bin: str | None = None) -> Path | None:
    """Create or reuse ``~/.local/share/hiroba/ocr-venv`` with a compatible Python 3.11-3.13."""
    existing = get_ocr_venv_python()
    if existing is not None:
        return existing

    py = find_compatible_ocr_python(python_bin)
    if not py:
        print(
            "[hiroba-setup] ✗ 未找到兼容 onnxruntime/torch 的 Python 3.11–3.13 解释器。\n"
            "  当前主环境为 Python "
            f"{sys.version_info.major}.{sys.version_info.minor}，PyPI 暂未提供该版本的 onnxruntime/torch 预编译包。\n"
            "  请安装 python3.11 或 python3.12（例如 Fedora: sudo dnf install python3.11），\n"
            "  然后重新运行: hiroba-setup --ocr --manga-ocr"
        )
        return None

    venv_dir = get_ocr_venv_dir()
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "venv", "--python", py, str(venv_dir)]
    else:
        cmd = [py, "-m", "venv", str(venv_dir)]
    print(f"[hiroba-setup] 创建独立 OCR 虚拟环境 ({py}): {' '.join(cmd)}")
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        print("[hiroba-setup] ✗ 创建 OCR 虚拟环境失败。")
        return None
    return get_ocr_venv_python()


def inspect_environment() -> dict[str, Any]:
    """Collect status of Python interpreter, core deps, optional Python deps, and system binaries."""
    from hiroba.ocr.backends import _sidecar_installed_modules

    gtk_ok, gtk_detail = _check_gtk4()
    sidecar_py = get_ocr_venv_python()
    sidecar_mods = _sidecar_installed_modules() if sidecar_py is not None else set()

    rapid_in_proc = _has_module("rapidocr_onnxruntime") or _has_module("rapidocr")
    rapid_in_sidecar = bool({"rapidocr_onnxruntime", "rapidocr"} & sidecar_mods)
    manga_in_proc = _has_module("manga_ocr")
    manga_in_sidecar = "manga_ocr" in sidecar_mods

    return {
        "python": sys.executable,
        "version": sys.version.split()[0],
        "in_venv": _in_venv(),
        "ocr_sidecar_python": str(sidecar_py) if sidecar_py is not None else None,
        "core": {
            "gtk4_adw": {"ok": gtk_ok, "detail": gtk_detail},
            "pillow": {"ok": _has_module("PIL"), "detail": "Pillow"},
            "requests": {"ok": _has_module("requests"), "detail": "requests"},
        },
        "python_optional": {
            "nltk": {
                "ok": _has_module("nltk"),
                "tagger_data": _check_nltk_tagger(),
                "wordnet_data": _check_nltk_wordnet(),
            },
            "spacy": {"ok": _has_module("spacy")},
            "sudachipy": {"ok": _has_module("sudachipy")},
            "fugashi": {"ok": _has_module("fugashi")},
            "rapidocr": {
                "ok": rapid_in_proc or rapid_in_sidecar,
                "sidecar": rapid_in_sidecar and not rapid_in_proc,
            },
            "manga_ocr": {
                "ok": manga_in_proc or manga_in_sidecar,
                "sidecar": manga_in_sidecar and not manga_in_proc,
            },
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
    """Choose the best package installer for the target Python (`uv pip` or `python -m pip`)."""
    exe = python_exe or sys.executable
    uv_bin = shutil.which("uv")
    if python_exe is not None and python_exe != sys.executable:
        if uv_bin:
            return [uv_bin, "pip", "install", "--python", exe, *packages]
        return [exe, "-m", "pip", "install", *packages]
    has_pip = importlib.util.find_spec("pip") is not None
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
    """Download NLTK ``averaged_perceptron_tagger_eng`` & ``wordnet`` with ``nltk.pathsec`` patch."""
    has_tagger = _check_nltk_tagger()
    has_wordnet = _check_nltk_wordnet()
    if has_tagger and has_wordnet:
        print("[hiroba-setup] ✓ NLTK averaged_perceptron_tagger_eng + wordnet 数据已就绪")
        return True
    try:
        import nltk

        ps_mod: Any = None
        prev_enforce: Any = None
        try:
            import nltk.pathsec as ps  # type: ignore[import-not-found]

            ps_mod = ps
            prev_enforce = getattr(ps, "ENFORCE", None)
            ps.ENFORCE = False
        except Exception:
            pass

        try:
            if not has_tagger:
                print("[hiroba-setup] 正在下载 NLTK averaged_perceptron_tagger_eng 模型数据...")
                nltk.download("averaged_perceptron_tagger_eng", quiet=False)
            if not has_wordnet:
                print("[hiroba-setup] 正在下载 NLTK wordnet 词元还原语料...")
                nltk.download("wordnet", quiet=False)
        finally:
            if ps_mod is not None and prev_enforce is not None:
                try:
                    ps_mod.ENFORCE = prev_enforce
                except Exception:
                    pass
        tagger_ok = _check_nltk_tagger()
        wordnet_ok = _check_nltk_wordnet()
        if tagger_ok and wordnet_ok:
            print("[hiroba-setup] ✓ NLTK 词性标注 + WordNet 词元模型下载完成")
            return True
        if tagger_ok:
            print("[hiroba-setup] ⚠ 词性模型就绪，但 wordnet 下载失败，将回退内置词元规则")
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
    nltk_wn = opt["nltk"].get("wordnet_data", False)
    if nltk_ok and nltk_data and nltk_wn:
        nltk_status = "已安装 + POS & WordNet 就绪"
    elif nltk_ok and nltk_data:
        nltk_status = "已安装 + POS 就绪（缺少 wordnet，可运行 hiroba-setup 补装）"
    elif nltk_ok:
        nltk_status = "已安装但缺少模型数据"
    else:
        nltk_status = "未安装"
    print(
        f"  {'✓' if (nltk_ok and nltk_data and nltk_wn) else ('⚠' if nltk_ok else '·')} "
        f"nltk (英文词性 & 词元还原): {nltk_status}"
    )
    for key, label in (
        ("spacy", "spaCy (英文词性推断)"),
        ("sudachipy", "SudachiPy (日语分词)"),
        ("fugashi", "fugashi (日语分词)"),
        ("rapidocr", "RapidOCR (本地 ONNX OCR)"),
        ("manga_ocr", "MangaOCR (本地漫画日语 OCR)"),
    ):
        ok = bool(opt[key]["ok"])
        in_sidecar = bool(opt[key].get("sidecar"))
        status_txt = "已安装 (独立 OCR 环境)" if (ok and in_sidecar) else ("已安装" if ok else "未安装")
        print(f"  {'✓' if ok else '·'} {label}: {status_txt}")
    if info.get("ocr_sidecar_python"):
        print(f"  ℹ 独立 OCR 虚拟环境: {info['ocr_sidecar_python']}")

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
    parser.add_argument(
        "--ocr-python",
        default=None,
        help="指定用于独立 OCR 虚拟环境的 Python 3.11–3.13 路径（主环境为 Python 3.14+ 时自动探测）。",
    )
    args = parser.parse_args(argv)

    if args.check:
        print_status_report()
        return 0

    env = inspect_environment()
    main_packages: list[str] = []
    ocr_packages: list[str] = []

    if not env["core"]["pillow"]["ok"]:
        main_packages.append("Pillow>=10.0")
    if not env["core"]["requests"]["ok"]:
        main_packages.append("requests>=2.31")

    want_en = args.with_en or args.with_all
    want_ja = args.with_ja
    want_ocr = args.with_ocr or args.with_all
    want_manga = args.with_manga_ocr or args.with_all

    if want_en and not env["python_optional"]["nltk"]["ok"]:
        main_packages.extend(OPTIONAL_GROUPS["en"])
    if want_ja and not env["python_optional"]["fugashi"]["ok"]:
        main_packages.extend(OPTIONAL_GROUPS["ja"])
    if want_ocr and not env["python_optional"]["rapidocr"]["ok"]:
        ocr_packages.extend(OPTIONAL_GROUPS["ocr"])
    if want_manga and not env["python_optional"]["manga_ocr"]["ok"]:
        ocr_packages.extend(OPTIONAL_GROUPS["manga-ocr"])

    ok = True
    if main_packages:
        ok = install_python_packages(main_packages)
    if ok and ocr_packages:
        use_sidecar = (
            sys.version_info >= (3, 14)
            or bool(args.ocr_python)
            or get_ocr_venv_python() is not None
        )
        if use_sidecar:
            if sys.version_info >= (3, 14):
                print(
                    f"[hiroba-setup] 检测到主环境为 Python {sys.version_info.major}.{sys.version_info.minor}，"
                    "onnxruntime / torch 暂未提供该版本预编译包，改用独立 OCR 虚拟环境安装。"
                )
            sidecar_py = ensure_ocr_venv(args.ocr_python)
            if sidecar_py is None:
                ok = False
            else:
                ok = install_python_packages(ocr_packages, python_exe=str(sidecar_py))
        else:
            ok = install_python_packages(ocr_packages)
    elif not main_packages:
        print("[hiroba-setup] 所有选定的 Python 包均已安装，无需重复下载。")

    if ok and want_en:
        ok = ensure_nltk_tagger_data() and ok

    # Clear cached sidecar module probe so the final status report reflects newly installed OCR packages
    from hiroba.ocr.backends import invalidate_sidecar_cache

    invalidate_sidecar_cache()

    print("")
    print_status_report()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
