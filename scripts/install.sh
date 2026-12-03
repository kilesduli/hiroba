#!/usr/bin/env bash
# One-click installer for Hiroba into an isolated venv (supporting uv, pipx, or built-in venv)
# with --system-site-packages so system GTK4 / Libadwaita (PyGObject) works with zero C builds.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
METHOD="auto"
EDITABLE=0
WITH_EN=1
WITH_JA=0
WITH_OCR=0
WITH_MANGA_OCR=0
INSTALL_DESKTOP=0
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
VENV_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/hiroba/venv"
BIN_DIR="${HOME}/.local/bin"

usage() {
  cat <<'EOF'
Usage: ./scripts/install.sh [OPTIONS]

Options:
  --method auto|pipx|uv|venv   Install method (default: auto)
  -e, --editable               Install repo in editable mode (for development)
  --no-en                      Skip NLTK English POS tagger & model download
  --with-ja                    Also install Python MeCab fallback (fugashi + unidic-lite)
  --with-ocr                   Also install RapidOCR (rapidocr-onnxruntime)
  --with-manga-ocr             Also install MangaOCR (manga-ocr)
  --desktop                    Create ~/.local/share/applications/hiroba.desktop
  --python PATH                System Python with PyGObject (default: /usr/bin/python3)
  -h, --help                   Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --method)
      METHOD="${2:?--method requires a value}"
      shift 2
      ;;
    -e|--editable)
      EDITABLE=1
      shift
      ;;
    --no-en)
      WITH_EN=0
      shift
      ;;
    --with-ja)
      WITH_JA=1
      shift
      ;;
    --with-ocr)
      WITH_OCR=1
      shift
      ;;
    --with-manga-ocr)
      WITH_MANGA_OCR=1
      shift
      ;;
    --desktop)
      INSTALL_DESKTOP=1
      shift
      ;;
    --python)
      PYTHON_BIN="${2:?--python requires a path}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ ! -x "$PYTHON_BIN" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

if ! "$PYTHON_BIN" -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')" >/dev/null 2>&1; then
  echo "[!] 警告: $PYTHON_BIN 无法导入 GTK4/Libadwaita (PyGObject)。"
  echo "    请先安装系统依赖："
  echo "    Fedora: sudo dnf install gtk4 libadwaita python3-gobject python3-pillow python3-requests"
  echo "    Ubuntu: sudo apt install libgtk-4-1 libadwaita-1-0 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-pil python3-requests"
  echo "    Arch:   sudo pacman -S gtk4 libadwaita python-gobject python-pillow python-requests"
fi

if [[ "$METHOD" == "auto" ]]; then
  if command -v uv >/dev/null 2>&1; then
    METHOD="uv"
  elif command -v pipx >/dev/null 2>&1; then
    METHOD="pipx"
  else
    METHOD="venv"
  fi
fi

EXTRAS=()
[[ "$WITH_EN" -eq 1 ]] && EXTRAS+=("en")
[[ "$WITH_JA" -eq 1 ]] && EXTRAS+=("ja")
# --with-ocr / --with-manga-ocr are delegated solely to hiroba-setup below,
# which creates an isolated sidecar venv on Python 3.14+.

TARGET="$REPO_DIR"
if [[ ${#EXTRAS[@]} -gt 0 ]]; then
  JOINED_EXTRAS="$(IFS=,; echo "${EXTRAS[*]}")"
  TARGET="${REPO_DIR}[${JOINED_EXTRAS}]"
fi

echo "[Hiroba] 安装方式: $METHOD (Python: $PYTHON_BIN)"

SETUP_BIN=""
HIROBA_BIN=""

case "$METHOD" in
  pipx)
    PIPX_ARGS=(install --force --system-site-packages --python "$PYTHON_BIN")
    [[ "$EDITABLE" -eq 1 ]] && PIPX_ARGS+=(-e)
    pipx "${PIPX_ARGS[@]}" "$TARGET"
    HIROBA_BIN="$(command -v hiroba || echo "$BIN_DIR/hiroba")"
    SETUP_BIN="$(command -v hiroba-setup || echo "$BIN_DIR/hiroba-setup")"
    ;;
  uv)
    mkdir -p "$(dirname "$VENV_DIR")" "$BIN_DIR"
    if [[ ! -d "$VENV_DIR" ]]; then
      uv venv --system-site-packages --python "$PYTHON_BIN" "$VENV_DIR"
    fi
    if [[ "$EDITABLE" -eq 1 ]]; then
      uv pip install --python "$VENV_DIR/bin/python" -e "$TARGET"
    else
      uv pip install --python "$VENV_DIR/bin/python" "$TARGET"
    fi
    ln -sf "$VENV_DIR/bin/hiroba" "$BIN_DIR/hiroba"
    ln -sf "$VENV_DIR/bin/hiroba-setup" "$BIN_DIR/hiroba-setup"
    HIROBA_BIN="$BIN_DIR/hiroba"
    SETUP_BIN="$BIN_DIR/hiroba-setup"
    ;;
  venv)
    mkdir -p "$(dirname "$VENV_DIR")" "$BIN_DIR"
    if [[ ! -d "$VENV_DIR" ]]; then
      "$PYTHON_BIN" -m venv --system-site-packages "$VENV_DIR"
    fi
    if [[ "$EDITABLE" -eq 1 ]]; then
      "$VENV_DIR/bin/python" -m pip install -e "$TARGET"
    else
      "$VENV_DIR/bin/python" -m pip install "$TARGET"
    fi
    ln -sf "$VENV_DIR/bin/hiroba" "$BIN_DIR/hiroba"
    ln -sf "$VENV_DIR/bin/hiroba-setup" "$BIN_DIR/hiroba-setup"
    HIROBA_BIN="$BIN_DIR/hiroba"
    SETUP_BIN="$BIN_DIR/hiroba-setup"
    ;;
  *)
    echo "Unsupported --method: $METHOD (use auto|pipx|uv|venv)" >&2
    exit 2
    ;;
esac

if [[ -x "$SETUP_BIN" ]]; then
  SETUP_FLAGS=()
  [[ "$WITH_EN" -eq 0 ]] && SETUP_FLAGS+=(--no-en)
  [[ "$WITH_JA" -eq 1 ]] && SETUP_FLAGS+=(--ja)
  [[ "$WITH_OCR" -eq 1 ]] && SETUP_FLAGS+=(--ocr)
  [[ "$WITH_MANGA_OCR" -eq 1 ]] && SETUP_FLAGS+=(--manga-ocr)
  "$SETUP_BIN" "${SETUP_FLAGS[@]}"
fi

if [[ "$INSTALL_DESKTOP" -eq 1 ]]; then
  APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
  mkdir -p "$APP_DIR"
  cat > "$APP_DIR/hiroba.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Hiroba
Comment=Compact GTK4 Anki Lapis & English Card Maker
Exec=${HIROBA_BIN}
Terminal=false
Categories=Education;Languages;Utility;
StartupNotify=true
EOF
  echo "[Hiroba] ✓ 已写入桌面快捷方式: $APP_DIR/hiroba.desktop"
fi

echo ""
echo "[Hiroba] ✓ 安装完成！可直接运行："
echo "  hiroba              # 打开 Hiroba 窗口"
echo "  hiroba --background # 静默驻留托盘"
echo "  hiroba-setup --check # 检测 Python 依赖与离线模型状态"
