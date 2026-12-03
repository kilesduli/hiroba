"""Wayland/X11 area screenshot capture and clipboard image retrieval."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlparse

from PIL import Image

from hiroba.config import get_cache_dir


class ScreenshotError(Exception):
    """Raised when interactive screenshot capture fails or is cancelled."""


class _UserCancelledError(ScreenshotError):
    """Internal sentinel indicating the user explicitly cancelled selection."""


def _default_screenshot_path(prefix: str = "capture") -> Path:
    screenshots_dir = get_cache_dir() / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    token = uuid.uuid4().hex[:8]
    return screenshots_dir / f"{prefix}_{ts}_{token}.png"


def _file_uri_to_path(uri: str) -> Path:
    """Convert a ``file://`` URI returned by xdg-desktop-portal to a local Path."""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        raise ScreenshotError(f"Unsupported screenshot URI scheme: {uri!r}")
    return Path(unquote(parsed.path))


def _capture_via_portal(target_path: Path, timeout_seconds: int = 90) -> Path:
    """Capture an interactive screenshot via org.freedesktop.portal.Screenshot."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception as exc:
        raise ScreenshotError(f"PyGObject Gio/GLib unavailable: {exc}") from exc

    context = GLib.MainContext.new()
    context.push_thread_default()
    loop = GLib.MainLoop.new(context, False)

    result_box: dict[str, object] = {}
    sub_id: int | None = None
    bus = None

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        unique_name = bus.get_unique_name()
        if not unique_name:
            raise ScreenshotError("Unable to determine D-Bus unique sender name.")

        sender_token = unique_name.lstrip(":").replace(".", "_")
        handle_token = f"hiroba_{uuid.uuid4().hex[:12]}"
        expected_request_path = (
            f"/org/freedesktop/portal/desktop/request/{sender_token}/{handle_token}"
        )

        def on_response(
            _connection: object,
            _sender: str,
            _object_path: str,
            _interface_name: str,
            _signal_name: str,
            parameters: object,
        ) -> None:
            try:
                response_code, results = parameters.unpack()
                result_box["code"] = int(response_code)
                result_box["results"] = results if isinstance(results, dict) else {}
            except Exception as exc:  # pragma: no cover - defensive
                result_box["error"] = exc
            finally:
                loop.quit()

        sub_id = bus.signal_subscribe(
            "org.freedesktop.portal.Desktop",
            "org.freedesktop.portal.Request",
            "Response",
            expected_request_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )

        options = {
            "handle_token": GLib.Variant("s", handle_token),
            "modal": GLib.Variant("b", True),
            "interactive": GLib.Variant("b", True),
        }
        call_params = GLib.Variant("(sa{sv})", ("", options))
        reply = bus.call_sync(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Screenshot",
            "Screenshot",
            call_params,
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NONE,
            10_000,
            None,
        )
        returned_path = reply.unpack()[0]
        if returned_path != expected_request_path:
            # Re-subscribe if portal ignored handle_token (very old portal versions)
            bus.signal_unsubscribe(sub_id)
            sub_id = bus.signal_subscribe(
                "org.freedesktop.portal.Desktop",
                "org.freedesktop.portal.Request",
                "Response",
                returned_path,
                None,
                Gio.DBusSignalFlags.NO_MATCH_RULE,
                on_response,
            )

        timeout_source = GLib.timeout_source_new_seconds(timeout_seconds)

        def on_timeout(_data: object = None) -> bool:
            result_box["timeout"] = True
            loop.quit()
            return False

        timeout_source.set_callback(on_timeout)
        timeout_source.attach(context)

        loop.run()
        timeout_source.destroy()
    except ScreenshotError:
        raise
    except Exception as exc:
        raise ScreenshotError(f"xdg-desktop-portal screenshot failed: {exc}") from exc
    finally:
        if bus is not None and sub_id is not None:
            try:
                bus.signal_unsubscribe(sub_id)
            except Exception:
                pass
        context.pop_thread_default()

    if result_box.get("timeout"):
        raise ScreenshotError("Timed out waiting for xdg-desktop-portal screenshot.")
    if "error" in result_box:
        raise ScreenshotError(f"Portal response error: {result_box['error']}")

    code = int(result_box.get("code", 2))
    if code == 1:
        raise _UserCancelledError("Screenshot cancelled by user.")
    if code != 0:
        raise ScreenshotError(f"Portal screenshot returned error code {code}.")

    results = result_box.get("results") or {}
    uri = results.get("uri") if isinstance(results, dict) else None
    if not uri:
        raise ScreenshotError("Portal screenshot succeeded but returned no URI.")

    source_path = _file_uri_to_path(str(uri))
    if not source_path.is_file():
        raise ScreenshotError(f"Portal screenshot file missing: {source_path}")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.resolve() != target_path.resolve():
        shutil.copy2(source_path, target_path)
    return target_path


def _capture_via_grim_slurp(target_path: Path) -> Path:
    grim = shutil.which("grim")
    slurp = shutil.which("slurp")
    if not grim or not slurp:
        raise ScreenshotError("grim/slurp not installed.")

    try:
        sel = subprocess.run([slurp], capture_output=True, text=True, check=False, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ScreenshotError("slurp timed out waiting for region selection.") from exc
    if sel.returncode != 0:
        stderr = (sel.stderr or "").strip()
        if "cancelled" in stderr.lower() or sel.returncode == 1 and not stderr:
            raise _UserCancelledError("Screenshot cancelled by user.")
        raise ScreenshotError(f"slurp failed: {stderr or f'exit {sel.returncode}'}")

    geometry = sel.stdout.strip()
    if not geometry:
        raise _UserCancelledError("Screenshot cancelled by user.")

    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(
            [grim, "-g", geometry, str(target_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except subprocess.TimeoutExpired as exc:
        raise ScreenshotError("grim timed out capturing screenshot.") from exc
    if res.returncode != 0 or not target_path.is_file():
        raise ScreenshotError(f"grim failed: {(res.stderr or '').strip()}")
    return target_path


def _capture_via_cli_tool(cmd: list[str], target_path: Path, name: str) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise ScreenshotError(f"{name} timed out waiting for screenshot.") from exc
    if res.returncode != 0:
        stderr = (res.stderr or "").strip()
        low_err = stderr.lower()
        if (
            "cancel" in low_err
            or "abort" in low_err
            or (
                res.returncode == 1
                and not stderr
                and name in ("spectacle", "gnome-screenshot", "scrot")
            )
        ):
            raise _UserCancelledError(f"{name} cancelled by user.")
        raise ScreenshotError(f"{name} failed (exit {res.returncode}): {stderr}")
    if not target_path.is_file() or target_path.stat().st_size == 0:
        raise _UserCancelledError(f"{name} did not produce an image (cancelled?).")
    return target_path


def capture_area_screenshot(output_path: Path | None = None) -> Path:
    """Interactively capture a screen region and save it as PNG.

    Tries xdg-desktop-portal first (recommended for GNOME & KDE Wayland), then
    falls back to ``grim``+``slurp``, ``spectacle``, ``gnome-screenshot``, and ``scrot``.
    """
    target = Path(output_path) if output_path is not None else _default_screenshot_path("capture")
    target.parent.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []

    # 1. Primary: xdg-desktop-portal (works natively on GNOME/KDE Wayland)
    try:
        return _capture_via_portal(target)
    except _UserCancelledError:
        raise
    except ScreenshotError as exc:
        errors.append(f"portal: {exc}")

    # 2. Fallbacks: wlroots grim+slurp, KDE spectacle, GNOME legacy, X11 scrot
    fallbacks: list[tuple[str, object]] = []
    if shutil.which("grim") and shutil.which("slurp"):
        fallbacks.append(("grim+slurp", lambda: _capture_via_grim_slurp(target)))
    if shutil.which("spectacle"):
        fallbacks.append(
            (
                "spectacle",
                lambda: _capture_via_cli_tool(
                    ["spectacle", "-r", "-b", "-n", "-o", str(target)],
                    target,
                    "spectacle",
                ),
            )
        )
    if shutil.which("gnome-screenshot"):
        fallbacks.append(
            (
                "gnome-screenshot",
                lambda: _capture_via_cli_tool(
                    ["gnome-screenshot", "-a", "-f", str(target)],
                    target,
                    "gnome-screenshot",
                ),
            )
        )
    if shutil.which("scrot"):
        fallbacks.append(
            (
                "scrot",
                lambda: _capture_via_cli_tool(
                    ["scrot", "-s", str(target)],
                    target,
                    "scrot",
                ),
            )
        )

    for name, fn in fallbacks:
        try:
            return fn()  # type: ignore[operator]
        except _UserCancelledError:
            raise
        except ScreenshotError as exc:
            errors.append(f"{name}: {exc}")

    raise ScreenshotError(
        "Unable to capture area screenshot. Tried: " + "; ".join(errors)
    )


def _save_image_bytes_as_png(raw: bytes, target: Path) -> Path | None:
    """Validate raw image bytes with Pillow and save atomically as PNG."""
    if not raw:
        return None
    try:
        from hiroba.net import atomic_write_bytes

        with Image.open(io.BytesIO(raw)) as img:
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            atomic_write_bytes(target, buf.getvalue())
            return target
    except Exception:
        return None


def _read_wayland_clipboard_image() -> bytes | None:
    wl_paste = shutil.which("wl-paste")
    if not wl_paste:
        return None

    preferred = ("image/png", "image/jpeg", "image/webp", "image/bmp")
    mimes = list(preferred)
    try:
        listed = subprocess.run(
            [wl_paste, "--list-types"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        if listed.returncode == 0 and isinstance(listed.stdout, str) and listed.stdout:
            avail = {ln.strip().lower() for ln in listed.stdout.splitlines() if ln.strip()}
            matched = [m for m in preferred if m in avail]
            if not matched:
                return None
            mimes = matched
    except (OSError, subprocess.SubprocessError):
        pass

    for mime in mimes:
        try:
            res = subprocess.run(
                [wl_paste, "--no-newline", "--type", mime],
                capture_output=True,
                check=False,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout:
                return res.stdout
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _read_x11_clipboard_image() -> bytes | None:
    xclip = shutil.which("xclip")
    if not xclip:
        return None

    preferred = ("image/png", "image/jpeg", "image/bmp")
    mimes = list(preferred)
    try:
        listed = subprocess.run(
            [xclip, "-selection", "clipboard", "-t", "TARGETS", "-o"],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
        if listed.returncode == 0 and isinstance(listed.stdout, str) and listed.stdout:
            avail = {ln.strip().lower() for ln in listed.stdout.splitlines() if ln.strip()}
            matched = [m for m in preferred if m in avail]
            if not matched:
                return None
            mimes = matched
    except (OSError, subprocess.SubprocessError):
        pass

    for mime in mimes:
        try:
            res = subprocess.run(
                [xclip, "-selection", "clipboard", "-t", mime, "-o"],
                capture_output=True,
                check=False,
                timeout=3,
            )
            if res.returncode == 0 and res.stdout:
                return res.stdout
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def get_clipboard_image(output_path: Path | None = None) -> Path | None:
    """Read an image from the Wayland (wl-paste) or X11 (xclip) clipboard.

    Returns the saved PNG path, or ``None`` if the clipboard does not contain an image.
    """
    target = Path(output_path) if output_path is not None else _default_screenshot_path("clipboard")

    is_wayland = bool(
        os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    )

    readers = (
        (_read_wayland_clipboard_image, _read_x11_clipboard_image)
        if is_wayland
        else (_read_x11_clipboard_image, _read_wayland_clipboard_image)
    )

    for reader in readers:
        raw = reader()
        if raw:
            saved = _save_image_bytes_as_png(raw, target)
            if saved is not None:
                return saved

    return None


def get_clipboard_text() -> str | None:
    """Read plain text from the Wayland (wl-paste) or X11 (xclip) clipboard."""
    is_wayland = bool(
        os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    )

    def _try_wl_paste() -> str | None:
        wl_paste = shutil.which("wl-paste")
        if not wl_paste:
            return None
        for extra in (["--no-newline", "--type", "text/plain;charset=utf-8"], ["--no-newline"]):
            try:
                res = subprocess.run(
                    [wl_paste, *extra],
                    capture_output=True,
                    check=False,
                    timeout=3,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            if res.returncode == 0 and res.stdout:
                txt = res.stdout.decode("utf-8", errors="replace").strip()
                if txt:
                    return txt
        return None

    def _try_xclip() -> str | None:
        xclip = shutil.which("xclip")
        if not xclip:
            return None
        try:
            res = subprocess.run(
                [xclip, "-selection", "clipboard", "-o"],
                capture_output=True,
                check=False,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode == 0 and res.stdout:
            txt = res.stdout.decode("utf-8", errors="replace").strip()
            if txt:
                return txt
        return None

    try:
        if is_wayland:
            return _try_wl_paste() or _try_xclip()
        return _try_xclip() or _try_wl_paste()
    except Exception:
        return None
