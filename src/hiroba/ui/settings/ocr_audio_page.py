"""OCR, Audio, HTTP Bridge, and Tray preference page for Hiroba SettingsWindow."""

from __future__ import annotations

from copy import deepcopy
import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from hiroba.config import AppConfig
from hiroba.ui.settings.drag_reorder import attach_drag_reorder, reorder_id_list

logger = logging.getLogger(__name__)


class SettingsOcrAudioMixin:
    """OCR/Audio priority drag-reorder lists, Bridge, and Tray settings tab."""

    def _build_ocr_audio_page(self) -> None:
        page = Adw.PreferencesPage(
            title="OCR 与扩展",
            icon_name="camera-photo-symbolic",
        )

        # OCR Group
        self.ocr_group = Adw.PreferencesGroup(
            title="截图 OCR 设置",
            description="拖动重新排列顺序，按从上到下依次尝试已启用且可用的引擎",
        )

        self.ocr_attach_row = Adw.SwitchRow(
            title="默认附带截图到 Picture 字段",
            subtitle="OCR 截图后自动勾选图片附件",
        )
        self.ocr_attach_row.set_active(bool(self.config.ocr_attach_screenshot))
        self.ocr_group.add(self.ocr_attach_row)

        from hiroba.ocr.backends import DEFAULT_OCR_BACKEND_ORDER, normalize_ocr_order

        self._ocr_order: list[str] = normalize_ocr_order(self.config.ocr_backend_order)
        self._ocr_enabled: set[str] = set(
            self.config.ocr_enabled_backends
            if self.config.ocr_enabled_backends is not None
            else DEFAULT_OCR_BACKEND_ORDER
        )
        self._tesseract_lang_value: str = self.config.ocr_tesseract_lang or "jpn+jpn_vert+eng"

        self._populate_ocr_backend_statuses()
        page.add(self.ocr_group)

        # Audio Group (same drag-priority + enable/disable logic as OCR)
        self.audio_group = Adw.PreferencesGroup(
            title="单词发音音频",
            description="配置英文口音偏好与日语在线音源优先级（拖动重新排列顺序）",
        )

        self.audio_auto_play_row = Adw.SwitchRow(
            title="查词 / AI 后自动请求音频并播放",
            subtitle="在查词和 AI 查词点击后，自动按顺序请求音源，以命中的填入主界面音频来源并自动播放",
        )
        self.audio_auto_play_row.set_active(bool(self.config.audio_auto_play_on_fetch))
        self.audio_group.add(self.audio_auto_play_row)

        self._english_accent_codes: list[str] = ["us", "gb"]
        self.english_accent_row = Adw.ComboRow(
            title="英文发音口音偏好",
            subtitle="本地 MDX/MDD 词典及在线英文发音同时包含美式与英式发音时的优先选择",
        )
        self.english_accent_row.set_model(
            Gtk.StringList.new(["美式发音 (US)", "英式发音 (UK / GB)"])
        )
        cur_accent = (getattr(self.config, "english_accent", "us") or "us").strip().lower()
        self.english_accent_row.set_selected(1 if cur_accent in ("gb", "uk") else 0)
        self.audio_group.add(self.english_accent_row)

        from hiroba.audio.service import DEFAULT_AUDIO_SOURCE_ORDER, normalize_audio_order

        self._audio_order: list[str] = normalize_audio_order(self.config.audio_source_order)
        self._audio_enabled: set[str] = set(
            self.config.audio_enabled_sources
            if self.config.audio_enabled_sources is not None
            else DEFAULT_AUDIO_SOURCE_ORDER
        )
        self._audio_status_map: dict[str, dict[str, Any]] = {}
        self._voicevox_url_value: str = self.config.voicevox_url or "http://127.0.0.1:50021"
        self._voicevox_speaker_value: int = int(self.config.voicevox_speaker)

        self._populate_audio_source_rows()
        self._probe_audio_sources_async()
        page.add(self.audio_group)

        # Browser Extension Bridge Group
        bridge_group = Adw.PreferencesGroup(
            title="浏览器扩展桥接服务",
            description="供 Chrome / Edge / Firefox 悬停与划词扩展连接",
        )

        self.bridge_enable_row = Adw.SwitchRow(
            title="启用本地 HTTP 桥接服务",
            subtitle="监听 127.0.0.1，接收扩展取词与查词请求",
        )
        self.bridge_enable_row.set_active(bool(self.config.bridge_enabled))
        bridge_group.add(self.bridge_enable_row)

        self.bridge_port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        self.bridge_port_row.set_title("监听端口")
        self.bridge_port_row.set_value(int(self.config.bridge_port))
        bridge_group.add(self.bridge_port_row)

        self.bridge_token_row = Adw.PasswordEntryRow(title="访问令牌 (Bridge Token，可选)")
        self.bridge_token_row.set_text(self.config.bridge_token or "")
        self.bridge_token_row.set_tooltip_text(
            "留空则允许本机浏览器扩展免密访问；填写后需在扩展选项页填写相同 Token"
        )
        bridge_group.add(self.bridge_token_row)

        is_running = bool(
            self.services.bridge is not None and getattr(self.services.bridge, "is_running", False)
        )
        status_title = "运行中" if is_running else "未启动"
        status_sub = f"http://{self.config.bridge_host}:{self.config.bridge_port}/api/health"
        self.bridge_status_row = Adw.ActionRow(
            title=f"服务状态：{status_title}",
            subtitle=status_sub,
        )
        dot = Gtk.Box()
        dot.set_valign(Gtk.Align.CENTER)
        dot.add_css_class("status-dot")
        dot.add_css_class("status-dot-ok" if is_running else "status-dot-err")
        self.bridge_status_row.add_prefix(dot)
        bridge_group.add(self.bridge_status_row)

        page.add(bridge_group)

        # Background Resident & System Tray Group
        tray_group = Adw.PreferencesGroup(
            title="后台常驻与系统托盘",
            description="在 GNOME 右上角显示托盘图标，关闭窗口时保持后台监听",
        )

        self.enable_tray_row = Adw.SwitchRow(
            title="启用右上角系统托盘图标",
            subtitle="通过 StatusNotifierItem 显示托盘图标与快捷菜单",
        )
        self.enable_tray_row.set_active(bool(self.config.enable_tray))
        tray_group.add(self.enable_tray_row)

        self.minimize_to_tray_row = Adw.SwitchRow(
            title="关闭窗口时最小化到托盘常驻",
            subtitle="后台保持浏览器插件与快捷键随时可用，可从托盘菜单退出",
        )
        self.minimize_to_tray_row.set_active(bool(self.config.minimize_to_tray))
        tray_group.add(self.minimize_to_tray_row)

        page.add(tray_group)
        self.add(page)

    def _apply_ocr_audio_to_config(self, cfg: AppConfig) -> None:
        """Persist OCR, audio, bridge, and tray widget values into ``cfg``."""
        if cfg.ocr_backend != "none":
            cfg.ocr_backend = "auto"
        cfg.ocr_backend_order = list(self._ocr_order)
        cfg.ocr_enabled_backends = [bid for bid in self._ocr_order if bid in self._ocr_enabled]
        cfg.ocr_tesseract_lang = self._tesseract_lang_value.strip() or "jpn+jpn_vert+eng"
        cfg.ocr_attach_screenshot = bool(self.ocr_attach_row.get_active())

        if cfg.audio_source != "none":
            cfg.audio_source = "auto"
        cfg.audio_source_order = list(self._audio_order)
        cfg.audio_enabled_sources = [sid for sid in self._audio_order if sid in self._audio_enabled]
        cfg.audio_auto_play_on_fetch = bool(self.audio_auto_play_row.get_active())
        acc_idx = self.english_accent_row.get_selected()
        cfg.english_accent = (
            self._english_accent_codes[acc_idx]
            if 0 <= acc_idx < len(self._english_accent_codes)
            else "us"
        )
        cfg.voicevox_url = self._voicevox_url_value.strip() or "http://127.0.0.1:50021"
        cfg.voicevox_speaker = int(self._voicevox_speaker_value)

        cfg.bridge_enabled = bool(self.bridge_enable_row.get_active())
        cfg.bridge_port = int(self.bridge_port_row.get_value())
        cfg.bridge_token = self.bridge_token_row.get_text().strip()

        cfg.enable_tray = bool(self.enable_tray_row.get_active())
        cfg.minimize_to_tray = bool(self.minimize_to_tray_row.get_active())

    def _make_tesseract_config_button(self, parent_row: Adw.ActionRow, base_detail: str) -> Gtk.MenuButton:
        """Create a compact gear popover button for Tesseract language settings."""
        btn = Gtk.MenuButton(icon_name="emblem-system-symbolic")
        btn.add_css_class("flat")
        btn.add_css_class("circular")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text("配置 Tesseract 语言包")

        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_size_request(260, -1)

        title = Gtk.Label(label="Tesseract 语言包")
        title.set_xalign(0.0)
        title.add_css_class("heading")
        box.append(title)

        entry = Gtk.Entry()
        entry.set_text(self._tesseract_lang_value)
        entry.set_placeholder_text("jpn+jpn_vert+eng")

        def _on_changed(e: Gtk.Entry) -> None:
            self._tesseract_lang_value = e.get_text().strip() or "jpn+jpn_vert+eng"
            parent_row.set_subtitle(f"语言包: {self._tesseract_lang_value} · {base_detail}")

        entry.connect("changed", _on_changed)
        box.append(entry)

        hint = Gtk.Label(label="自动兼容 jpn 与 script/Japanese 模型，按图片横竖排切换")
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        box.append(hint)

        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _make_voicevox_config_button(self, parent_row: Adw.ActionRow) -> Gtk.MenuButton:
        """Create a compact gear popover button for VOICEVOX URL & speaker settings."""
        btn = Gtk.MenuButton(icon_name="emblem-system-symbolic")
        btn.add_css_class("flat")
        btn.add_css_class("circular")
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text("配置 VOICEVOX 地址与说话人 ID")

        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_size_request(280, -1)

        url_lbl = Gtk.Label(label="VOICEVOX 服务地址")
        url_lbl.set_xalign(0.0)
        url_lbl.add_css_class("heading")
        box.append(url_lbl)

        url_entry = Gtk.Entry()
        url_entry.set_text(self._voicevox_url_value)
        url_entry.set_placeholder_text("http://127.0.0.1:50021")
        box.append(url_entry)

        spk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        spk_lbl = Gtk.Label(label="说话人 ID")
        spk_lbl.set_xalign(0.0)
        spk_lbl.set_hexpand(True)
        spk_spin = Gtk.SpinButton.new_with_range(0, 200, 1)
        spk_spin.set_value(self._voicevox_speaker_value)
        spk_row.append(spk_lbl)
        spk_row.append(spk_spin)
        box.append(spk_row)

        def _sync_vvx(*_args: Any) -> None:
            self._voicevox_url_value = url_entry.get_text().strip() or "http://127.0.0.1:50021"
            self._voicevox_speaker_value = int(spk_spin.get_value())
            parent_row.set_subtitle(
                f"本地语音合成 · {self._voicevox_url_value} (说话人 #{self._voicevox_speaker_value})"
            )

        url_entry.connect("changed", _sync_vvx)
        spk_spin.connect("value-changed", _sync_vvx)

        recheck_btn = Gtk.Button(label="检测 VOICEVOX 状态")
        recheck_btn.connect("clicked", lambda *_: self._probe_audio_sources_async())
        box.append(recheck_btn)

        pop.set_child(box)
        btn.set_popover(pop)
        return btn

    def _populate_ocr_backend_statuses(self) -> None:
        for row in self._ocr_status_rows:
            self.ocr_group.remove(row)
        self._ocr_status_rows.clear()

        detected = {
            str(info.get("id", "")): info
            for info in self.services.ocr_detect_fn(self.config)
            if info.get("id")
        }
        ordered_ids = list(self._ocr_order)
        for bid in detected:
            if bid not in ordered_ids:
                ordered_ids.append(bid)
        self._ocr_order = ordered_ids

        visible_ids = [bid for bid in ordered_ids if bid in detected]
        for bid in visible_ids:
            info = detected[bid]
            avail = bool(info.get("available"))
            title = str(info.get("name") or bid)
            base_detail = str(info.get("detail") or ("可用" if avail else "不可用"))
            subtitle = (
                f"语言包: {self._tesseract_lang_value} · {base_detail}"
                if bid == "tesseract"
                else base_detail
            )

            row = Adw.ActionRow(title=title, subtitle=subtitle)

            prefix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prefix_box.set_valign(Gtk.Align.CENTER)
            handle = attach_drag_reorder(row, bid, "ocr", self._reorder_ocr_backend)
            dot = Gtk.Box()
            dot.set_valign(Gtk.Align.CENTER)
            dot.add_css_class("status-dot")
            dot.add_css_class("status-dot-ok" if avail else "status-dot-err")
            prefix_box.append(handle)
            prefix_box.append(dot)
            row.add_prefix(prefix_box)

            suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            suffix_box.set_valign(Gtk.Align.CENTER)
            if bid == "tesseract":
                suffix_box.append(self._make_tesseract_config_button(row, base_detail))

            switch = Gtk.Switch()
            switch.set_active(bid in self._ocr_enabled)
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_tooltip_text("启用 / 关闭此 OCR 引擎")
            switch.connect(
                "state-set",
                lambda _sw, state, b=bid: self._toggle_ocr_backend(b, state),
            )
            suffix_box.append(switch)
            row.add_suffix(suffix_box)

            self.ocr_group.add(row)
            self._ocr_status_rows.append(row)

    def _toggle_ocr_backend(self, backend_id: str, enabled: bool) -> bool:
        if enabled:
            self._ocr_enabled.add(backend_id)
        else:
            self._ocr_enabled.discard(backend_id)
        return False

    def _reorder_ocr_backend(self, src_id: str, dst_id: str) -> None:
        self._ocr_order = reorder_id_list(self._ocr_order, src_id, dst_id)
        self._populate_ocr_backend_statuses()

    def _probe_audio_sources_async(self) -> None:
        """Probe audio source reachability in background and refresh red/green status dots."""
        probe_cfg = deepcopy(self.config)
        probe_cfg.voicevox_url = self._voicevox_url_value
        probe_cfg.voicevox_speaker = self._voicevox_speaker_value

        def _work() -> dict[str, dict[str, Any]]:
            return self.services.audio_detect_fn(probe_cfg)

        def _ok(status_map: dict[str, dict[str, Any]]) -> None:
            self._audio_status_map = status_map or {}
            self._populate_audio_source_rows()

        self._tasks.submit(_work, _ok, lambda _e: None, key="audio_probe")

    def _populate_audio_source_rows(self) -> None:
        for row in self._audio_source_rows:
            self.audio_group.remove(row)
        self._audio_source_rows.clear()

        default_meta: dict[str, tuple[str, str]] = {
            "jpod101": ("JapanesePod101", "正在检测接口 · JapanesePod101 真人日语词典发音"),
            "voicevox": (
                "VOICEVOX 本地",
                f"正在检测接口 · {self._voicevox_url_value} (说话人 #{self._voicevox_speaker_value})",
            ),
            "google_tts": ("Google Translate TTS", "正在检测接口 · Google Translate 日语在线 TTS"),
        }

        for sid in self._audio_order:
            if sid not in default_meta:
                continue
            title, default_sub = default_meta[sid]
            status_info = self._audio_status_map.get(sid)
            if status_info is not None:
                avail = bool(status_info.get("available"))
                subtitle = str(status_info.get("detail") or default_sub)
            else:
                avail = None
                subtitle = default_sub

            row = Adw.ActionRow(title=title, subtitle=subtitle)

            prefix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prefix_box.set_valign(Gtk.Align.CENTER)
            handle = attach_drag_reorder(row, sid, "audio", self._reorder_audio_source)
            dot = Gtk.Box()
            dot.set_valign(Gtk.Align.CENTER)
            dot.add_css_class("status-dot")
            if avail is True:
                dot.add_css_class("status-dot-ok")
            elif avail is False:
                dot.add_css_class("status-dot-err")
            else:
                dot.add_css_class("status-dot-pending")
            prefix_box.append(handle)
            prefix_box.append(dot)
            row.add_prefix(prefix_box)

            suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            suffix_box.set_valign(Gtk.Align.CENTER)
            if sid == "voicevox":
                suffix_box.append(self._make_voicevox_config_button(row))

            switch = Gtk.Switch()
            switch.set_active(sid in self._audio_enabled)
            switch.set_valign(Gtk.Align.CENTER)
            switch.set_tooltip_text("启用 / 关闭此音频来源")
            switch.connect(
                "state-set",
                lambda _sw, state, s=sid: self._toggle_audio_source(s, state),
            )
            suffix_box.append(switch)
            row.add_suffix(suffix_box)

            self.audio_group.add(row)
            self._audio_source_rows.append(row)

    def _sync_audio_source_selection_live(self) -> None:
        """Propagate audio source enable/order edits to MainWindow without full save/toast spam."""
        order = list(self._audio_order)
        enabled = [sid for sid in self._audio_order if sid in self._audio_enabled]
        for target_cfg in (self.config, getattr(self, "_live_config", None)):
            if target_cfg is None:
                continue
            if target_cfg.audio_source != "none":
                target_cfg.audio_source = "auto"
            target_cfg.audio_source_order = list(order)
            target_cfg.audio_enabled_sources = list(enabled)
        cb = getattr(self, "_on_audio_sources_changed", None)
        if cb is not None:
            cb(getattr(self, "_live_config", self.config))

    def _toggle_audio_source(self, source_id: str, enabled: bool) -> bool:
        if enabled:
            self._audio_enabled.add(source_id)
        else:
            self._audio_enabled.discard(source_id)
        self._sync_audio_source_selection_live()
        return False

    def _reorder_audio_source(self, src_id: str, dst_id: str) -> None:
        self._audio_order = reorder_id_list(self._audio_order, src_id, dst_id)
        self._populate_audio_source_rows()
        self._sync_audio_source_selection_live()
