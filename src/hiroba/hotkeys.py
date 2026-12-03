"""Global shortcut registration (GNOME Wayland/X11) and accelerator helpers for Hiroba."""

from __future__ import annotations

import ast
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from hiroba.config import AppConfig

GNOME_MEDIA_KEYS_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
GNOME_CUSTOM_KEYBINDING_SCHEMA = (
    "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
)
GNOME_CUSTOM_BASE_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"


@dataclass(frozen=True)
class GlobalShortcutSpec:
    """Metadata describing one Hiroba global shortcut action."""

    action: str
    slot_name: str
    config_field: str
    label: str
    description: str


GLOBAL_SHORTCUT_SPECS: tuple[GlobalShortcutSpec, ...] = (
    GlobalShortcutSpec(
        action="clipboard-text",
        slot_name="hiroba-clipboard-text",
        config_field="global_shortcut_clipboard_text",
        label="Hiroba: 剪贴板文本取词",
        description="读取剪贴板中的日语词条或句子并自动查词制卡",
    ),
    GlobalShortcutSpec(
        action="ocr-screenshot",
        slot_name="hiroba-ocr-screenshot",
        config_field="global_shortcut_ocr_screenshot",
        label="Hiroba: 区域截图 OCR 取词",
        description="框选屏幕区域进行 OCR 识别并填入 Hiroba",
    ),
    GlobalShortcutSpec(
        action="ocr-clipboard",
        slot_name="hiroba-ocr-clipboard",
        config_field="global_shortcut_ocr_clipboard",
        label="Hiroba: 剪贴板图片 OCR",
        description="直接对剪贴板里的截图运行 OCR 识别",
    ),
    GlobalShortcutSpec(
        action="toggle-window",
        slot_name="hiroba-toggle-window",
        config_field="global_shortcut_toggle_window",
        label="Hiroba: 显示 / 隐藏窗口",
        description="快速呼出或收起 Hiroba 制卡小窗",
    ),
)

_MOD_MAP = {
    "control": "Ctrl",
    "ctrl": "Ctrl",
    "primary": "Ctrl",
    "alt": "Alt",
    "mod1": "Alt",
    "shift": "Shift",
    "super": "Super",
    "meta": "Meta",
}

_KEY_DISPLAY = {
    "return": "Enter",
    "kp_enter": "NumEnter",
    "escape": "Esc",
    "space": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
}

_ACCEL_TOKEN_RE = re.compile(r"^(?:<[A-Za-z0-9_]+>)*[A-Za-z0-9_+\-]+$")


def format_accel_human(accel: str) -> str:
    """Format a GTK accelerator like '<Alt><Shift>c' into 'Alt+Shift+C'."""
    raw = (accel or "").strip()
    if not raw:
        return "未设置"
    mods = re.findall(r"<([^>]+)>", raw)
    key = re.sub(r"<[^>]+>", "", raw).strip()
    parts: list[str] = []
    for m in mods:
        nice = _MOD_MAP.get(m.lower(), m)
        if nice not in parts:
            parts.append(nice)
    if key:
        nice_key = _KEY_DISPLAY.get(key.lower(), key.upper() if len(key) == 1 else key)
        parts.append(nice_key)
    return "+".join(parts) if parts else "未设置"


def is_valid_accel(accel: str) -> bool:
    """Validate GTK accelerator string (empty string is valid and means disabled)."""
    raw = (accel or "").strip()
    if not raw:
        return True
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        ok, keyval, _mods = Gtk.accelerator_parse(raw)
        return bool(ok and keyval != 0)
    except Exception:
        return bool(_ACCEL_TOKEN_RE.match(raw))


def build_trigger_command(action: str) -> str:
    """Build the shell command GNOME global keybindings execute to trigger a Hiroba action."""
    hiroba_bin = shutil.which("hiroba")
    if hiroba_bin:
        return f"{shlex.quote(hiroba_bin)} --trigger {shlex.quote(action)}"

    src_dir = Path(__file__).resolve().parent.parent
    python_bin = sys.executable or "/usr/bin/python3"
    return (
        f"env PYTHONPATH={shlex.quote(str(src_dir))} "
        f"{shlex.quote(python_bin)} -m hiroba --trigger {shlex.quote(action)}"
    )


def _parse_gvariant_str_list(raw: str) -> list[str]:
    """Parse output of `gsettings get ... custom-keybindings` (e.g. `@as []` or `['/.../']`)."""
    text = raw.strip()
    if text.startswith("@as"):
        text = text[3:].strip()
    if not text or text == "[]":
        return []
    try:
        parsed = ast.literal_eval(text)
        if isinstance(parsed, (list, tuple)):
            return [str(x) for x in parsed]
    except Exception:
        pass
    return []


def _format_gvariant_str_list(items: list[str]) -> str:
    if not items:
        return "@as []"
    escaped = ", ".join("'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'" for s in items)
    return f"[{escaped}]"


class GnomeGlobalShortcutManager:
    """Sync Hiroba global shortcuts cleanly into GNOME custom keybindings via gsettings.

    Only manages slots named `/org/gnome/.../custom-keybindings/hiroba-*`, leaving
    all existing user custom keybindings untouched.
    """

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
    ) -> None:
        self._run = runner or subprocess.run
        self._which = which_fn or shutil.which

    def _try_get_current_paths(self) -> list[str] | None:
        """Read GNOME custom-keybindings once; returns None when gsettings/schema is unavailable."""
        if not self._which("gsettings"):
            return None
        try:
            proc = self._run(
                ["gsettings", "get", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode != 0:
                return None
            return _parse_gvariant_str_list(proc.stdout)
        except Exception:
            return None

    def is_supported(self) -> bool:
        """Check whether gsettings and GNOME media-keys custom-keybindings schema exist."""
        return self._try_get_current_paths() is not None

    def _slot_path(self, slot_name: str) -> str:
        return f"{GNOME_CUSTOM_BASE_PATH}/{slot_name}/"

    def _get_current_paths(self) -> list[str]:
        proc = self._run(
            ["gsettings", "get", GNOME_MEDIA_KEYS_SCHEMA, "custom-keybindings"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "无法读取 GNOME 自定义快捷键列表")
        return _parse_gvariant_str_list(proc.stdout)

    def _set_current_paths(self, paths: list[str]) -> None:
        proc = self._run(
            [
                "gsettings",
                "set",
                GNOME_MEDIA_KEYS_SCHEMA,
                "custom-keybindings",
                _format_gvariant_str_list(paths),
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or "无法写入 GNOME 自定义快捷键列表")

    def _set_slot_field(self, slot_path: str, key: str, value: str) -> None:
        proc = self._run(
            [
                "gsettings",
                "set",
                f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{slot_path}",
                key,
                value,
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"无法设置快捷键属性 {key}")

    def apply_shortcuts(self, config: AppConfig) -> tuple[bool, str]:
        """Write Hiroba's configured global shortcuts into GNOME Settings."""
        # Validate every configured binding up front so invalid input never leaves partial dconf writes.
        pending_slots: list[tuple[GlobalShortcutSpec, str, str]] = []
        for spec in GLOBAL_SHORTCUT_SPECS:
            binding = str(getattr(config, spec.config_field, "") or "").strip()
            if not binding:
                continue
            if not is_valid_accel(binding):
                return False, f"无效的快捷键格式: {binding}"
            pending_slots.append((spec, self._slot_path(spec.slot_name), binding))

        existing_paths = self._try_get_current_paths()
        if existing_paths is None:
            return False, "当前桌面未检测到 GNOME gsettings，请在系统快捷键设置中绑定 hiroba --trigger 命令。"

        try:
            hiroba_paths = {self._slot_path(spec.slot_name) for spec in GLOBAL_SHORTCUT_SPECS}
            preserved = [p for p in existing_paths if p not in hiroba_paths]

            active_hiroba_paths: list[str] = []
            for spec, slot_path, binding in pending_slots:
                cmd = build_trigger_command(spec.action)
                self._set_slot_field(slot_path, "name", spec.label)
                self._set_slot_field(slot_path, "command", cmd)
                self._set_slot_field(slot_path, "binding", binding)
                active_hiroba_paths.append(slot_path)

            self._set_current_paths(preserved + active_hiroba_paths)
            return True, f"已同步 {len(active_hiroba_paths)} 个全局快捷键到 GNOME 系统设置"
        except Exception as exc:  # noqa: BLE001
            return False, f"同步全局快捷键失败: {exc}"

    def remove_all_shortcuts(self) -> tuple[bool, str]:
        """Remove all Hiroba slots from GNOME custom keybindings while keeping user slots."""
        existing_paths = self._try_get_current_paths()
        if existing_paths is None:
            return False, "当前桌面未检测到 GNOME gsettings。"
        try:
            hiroba_paths = {self._slot_path(spec.slot_name) for spec in GLOBAL_SHORTCUT_SPECS}
            preserved = [p for p in existing_paths if p not in hiroba_paths]
            removed = len(existing_paths) - len(preserved)
            self._set_current_paths(preserved)
            return True, f"已清除 {removed} 个 Hiroba 全局快捷键"
        except Exception as exc:  # noqa: BLE001
            return False, f"清除全局快捷键失败: {exc}"

    def read_applied_shortcuts(self) -> dict[str, str]:
        """Read currently registered Hiroba bindings from GNOME Settings."""
        paths_list = self._try_get_current_paths()
        if paths_list is None:
            return {}
        existing_paths = set(paths_list)

        applied: dict[str, str] = {}
        for spec in GLOBAL_SHORTCUT_SPECS:
            slot_path = self._slot_path(spec.slot_name)
            if slot_path not in existing_paths:
                continue
            try:
                proc = self._run(
                    [
                        "gsettings",
                        "get",
                        f"{GNOME_CUSTOM_KEYBINDING_SCHEMA}:{slot_path}",
                        "binding",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                if proc.returncode == 0:
                    val = proc.stdout.strip().strip("'\"")
                    if val:
                        applied[spec.action] = val
            except Exception:
                continue
        return applied
