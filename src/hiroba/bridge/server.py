"""Local threaded HTTP bridge server for browser extension communication."""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from hiroba import __version__
from hiroba.models import CapturePayload, LookupResult

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 1024 * 1024  # 1 MiB safety limit for local JSON payloads
_REQUEST_SOCKET_TIMEOUT = 10.0
_ALLOWED_ORIGIN_SCHEMES = ("chrome-extension://", "moz-extension://", "safari-web-extension://")
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_allowed_origin(origin: str) -> bool:
    """Allow browser extension origins and loopback origins; reject external web pages."""
    raw = (origin or "").strip()
    if not raw:
        return True
    low = raw.lower()
    if low.startswith(_ALLOWED_ORIGIN_SCHEMES):
        return True
    try:
        parsed = urlparse(raw)
        if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in _ALLOWED_LOOPBACK_HOSTS:
            return True
    except ValueError:
        return False
    return False


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _payload_from_dict(data: dict[str, Any]) -> CapturePayload:
    is_sentence = bool(data.get("is_sentence", False))
    card_type = str(data.get("card_type", "") or "").strip().lower()
    expression = str(data.get("expression", "") or "").strip()
    sentence = str(data.get("sentence", "") or "").strip()
    if card_type == "vocab":
        sentence = ""
        is_sentence = False
    elif card_type == "sentence":
        is_sentence = True
    if not expression and is_sentence and sentence:
        expression = sentence

    return CapturePayload(
        expression=expression,
        sentence=sentence,
        reading=str(data.get("reading", "") or "").strip(),
        definition=str(data.get("definition", "") or "").strip(),
        url=str(data.get("url", "") or "").strip(),
        title=str(data.get("title", "") or "").strip(),
        is_sentence=is_sentence,
        card_type=card_type,
    )


def _enrich_lookup_payload(
    result: LookupResult,
    payload: dict[str, Any],
    *,
    sentence: str = "",
    use_external_tagger: bool = True,
) -> dict[str, Any]:
    """Attach unified parser summaries & contextual POS so browser matches Hiroba 1:1."""
    from hiroba.formatting import summarize_compound_result, summarize_entry_text
    from hiroba.language import detect_language, extract_english_pos_from_entries

    sent = (sentence or "").strip()
    exact_dicts = payload.get("exact_entries")
    if isinstance(exact_dicts, list) and result.exact_entries:
        deduped_dicts: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for entry, item in zip(result.exact_entries, exact_dicts):
            summary = summarize_entry_text(
                entry,
                sentence=sent,
                use_external_tagger=use_external_tagger,
            )
            item["summary"] = summary
            item["clean_lines"] = [ln for ln in summary.splitlines() if ln.strip()]
            if detect_language(entry.expression) == "en":
                item["pos"] = extract_english_pos_from_entries(
                    [entry],
                    word=entry.expression,
                    sentence=sent,
                    use_external_tagger=use_external_tagger,
                )
            else:
                item["pos"] = ""
            dedup_key = (
                str(item.get("dictionary") or entry.dictionary or "").strip(),
                summary.strip(),
            )
            if dedup_key[1] and dedup_key in seen_keys:
                continue
            if dedup_key[1]:
                seen_keys.add(dedup_key)
            deduped_dicts.append(item)
        payload["exact_entries"] = deduped_dicts

    if result.exact_entries and not result.is_compound_fallback:
        payload["summary_definition"] = summarize_entry_text(
            result.exact_entries[0],
            sentence=sent,
            use_external_tagger=use_external_tagger,
        )
    elif result.components:
        payload["summary_definition"] = summarize_compound_result(result)
    else:
        payload["summary_definition"] = ""
    return payload


class BridgeServer:
    """Background HTTP JSON bridge with strict Origin/token checks for browser extensions."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18765,
        lookup_fn: Callable[..., LookupResult] | None = None,
        on_capture: Callable[[CapturePayload], None] | None = None,
        on_quick_add: Callable[[CapturePayload], dict[str, Any]] | None = None,
        lookup_prefix_fn: Callable[[str, int], LookupResult] | None = None,
        on_action: Callable[[str], bool] | None = None,
        auth_token: str = "",
        use_english_pos_tagger_fn: Callable[[], bool] | None = None,
    ) -> None:
        self.host = host
        self._requested_port = int(port)
        self.lookup_fn = lookup_fn
        self.lookup_prefix_fn = lookup_prefix_fn
        self.on_capture = on_capture
        self.on_quick_add = on_quick_add
        self.on_action = on_action
        self.auth_token = (auth_token or "").strip()
        self.use_english_pos_tagger_fn = use_english_pos_tagger_fn

        self._server: _ReusableThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        """Return the bound port (resolves ephemeral port 0 after ``start()``)."""
        if self._server is not None:
            return int(self._server.server_port)
        return self._requested_port

    @property
    def is_running(self) -> bool:
        with self._lock:
            return (
                self._server is not None
                and self._thread is not None
                and self._thread.is_alive()
            )

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        bridge = self

        class BridgeRequestHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                try:
                    self.request.settimeout(_REQUEST_SOCKET_TIMEOUT)
                except OSError:
                    pass

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("bridge %s - " + format, self.address_string(), *args)

            def _send_cors_headers(self) -> None:
                origin = (self.headers.get("Origin") or "").strip()
                if origin and _is_allowed_origin(origin):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, X-Hiroba-Token",
                )

            def _check_origin(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip()
                if origin and not _is_allowed_origin(origin):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Origin not allowed."},
                    )
                    return False
                return True

            def _check_auth(self) -> bool:
                expected = bridge.auth_token
                if not expected:
                    return True
                token = (self.headers.get("X-Hiroba-Token") or "").strip()
                if not token:
                    auth_hdr = (self.headers.get("Authorization") or "").strip()
                    if auth_hdr.lower().startswith("bearer "):
                        token = auth_hdr[7:].strip()
                if not token or not hmac.compare_digest(token, expected):
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {"ok": False, "error": "Missing or invalid bridge token."},
                    )
                    return False
                return True

            def _send_json(self, status: int, data: dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.close_connection = True
                try:
                    self.send_response(status)
                    self._send_cors_headers()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    logger.debug("bridge client disconnected while sending HTTP %s", status)

            def _read_json_body(self) -> dict[str, Any] | None:
                raw_len = self.headers.get("Content-Length")
                if not raw_len:
                    return {}
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "Invalid Content-Length header."},
                    )
                    return None
                if length < 0 or length > _MAX_BODY_BYTES:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"ok": False, "error": "Request body too large."},
                    )
                    return None
                raw = self.rfile.read(length) if length > 0 else b""
                if not raw:
                    return {}
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": f"Invalid JSON body: {exc}"},
                    )
                    return None
                if not isinstance(parsed, dict):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "JSON body must be an object."},
                    )
                    return None
                return parsed

            def _handle_lookup(
                self,
                text: str,
                offset: int = 0,
                mode: str = "exact",
                sentence: str = "",
            ) -> None:
                if not text:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": "Missing required 'text' parameter."},
                    )
                    return

                use_prefix = (mode == "prefix" or offset > 0) and bridge.lookup_prefix_fn is not None
                query = text[offset:] if 0 < offset < len(text) else text
                if not use_prefix and bridge.lookup_fn is None:
                    self._send_json(
                        HTTPStatus.NOT_IMPLEMENTED,
                        {"ok": False, "error": "Lookup handler is not configured."},
                    )
                    return

                try:
                    if use_prefix and bridge.lookup_prefix_fn is not None:
                        result = bridge.lookup_prefix_fn(text, offset)
                    else:
                        assert bridge.lookup_fn is not None
                        try:
                            result = bridge.lookup_fn(query, sentence=sentence)
                        except TypeError:
                            result = bridge.lookup_fn(query)
                    payload = result.to_dict() if hasattr(result, "to_dict") else dict(result)
                    if isinstance(result, LookupResult):
                        use_ext_tagger = (
                            bool(bridge.use_english_pos_tagger_fn())
                            if bridge.use_english_pos_tagger_fn is not None
                            else True
                        )
                        payload = _enrich_lookup_payload(
                            result,
                            payload,
                            sentence=sentence,
                            use_external_tagger=use_ext_tagger,
                        )
                    self._send_json(HTTPStatus.OK, payload)
                except Exception as exc:
                    logger.exception("Bridge /api/lookup error")
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"ok": False, "error": str(exc)},
                    )

            def do_OPTIONS(self) -> None:  # noqa: N802
                if not self._check_origin():
                    return
                self.close_connection = True
                try:
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self._send_cors_headers()
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    logger.debug("bridge client disconnected during OPTIONS preflight")

            def do_GET(self) -> None:  # noqa: N802
                if not self._check_origin():
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"

                if path == "/api/health":
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "app": "hiroba",
                            "version": __version__,
                            "auth_required": bool(bridge.auth_token),
                        },
                    )
                    return

                if path == "/api/lookup":
                    if not self._check_auth():
                        return
                    qs = parse_qs(parsed.query)
                    text = (qs.get("text") or [""])[0]
                    sentence = (qs.get("sentence") or [""])[0]
                    offset_raw = (qs.get("offset") or ["0"])[0]
                    mode = str((qs.get("mode") or ["exact"])[0] or "exact").lower()
                    try:
                        offset = max(0, int(offset_raw))
                    except ValueError:
                        offset = 0
                    self._handle_lookup(text, offset=offset, mode=mode, sentence=sentence)
                    return

                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": f"Unknown endpoint: {path}"},
                )

            def do_POST(self) -> None:  # noqa: N802
                if not self._check_origin():
                    return
                if not self._check_auth():
                    return
                parsed = urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"

                if path == "/api/lookup":
                    data = self._read_json_body()
                    if data is None:
                        return
                    text = str(data.get("text", "") or "")
                    sentence = str(data.get("sentence", "") or "")
                    mode = str(data.get("mode", "exact") or "exact").lower()
                    try:
                        offset = max(0, int(data.get("offset", 0) or 0))
                    except (TypeError, ValueError):
                        offset = 0
                    self._handle_lookup(text, offset=offset, mode=mode, sentence=sentence)
                    return

                if path == "/api/capture":
                    data = self._read_json_body()
                    if data is None:
                        return
                    payload = _payload_from_dict(data)
                    if not payload.expression:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "Missing required 'expression' field."},
                        )
                        return
                    if bridge.on_capture is None:
                        self._send_json(
                            HTTPStatus.NOT_IMPLEMENTED,
                            {"ok": False, "error": "Capture handler is not configured."},
                        )
                        return
                    try:
                        bridge.on_capture(payload)
                        self._send_json(HTTPStatus.OK, {"ok": True})
                    except Exception as exc:
                        logger.exception("Bridge /api/capture error")
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"ok": False, "error": str(exc)},
                        )
                    return

                if path == "/api/quick-add":
                    data = self._read_json_body()
                    if data is None:
                        return
                    if bridge.on_quick_add is None:
                        self._send_json(
                            HTTPStatus.NOT_IMPLEMENTED,
                            {"ok": False, "error": "Quick-add handler is not configured."},
                        )
                        return
                    payload = _payload_from_dict(data)
                    if not payload.expression:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "Missing required 'expression' field."},
                        )
                        return
                    try:
                        result = bridge.on_quick_add(payload)
                        response_body = (
                            dict(result) if isinstance(result, dict) else {"ok": True, "result": result}
                        )
                        response_body.setdefault("ok", True)
                        self._send_json(HTTPStatus.OK, response_body)
                    except Exception as exc:
                        logger.exception("Bridge /api/quick-add error")
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"ok": False, "error": str(exc)},
                        )
                    return

                if path == "/api/action":
                    data = self._read_json_body()
                    if data is None:
                        return
                    action = str(data.get("action", "") or "").strip()
                    if not action:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "Missing required 'action' field."},
                        )
                        return
                    if bridge.on_action is None:
                        self._send_json(
                            HTTPStatus.NOT_IMPLEMENTED,
                            {"ok": False, "error": "Action handler is not configured."},
                        )
                        return
                    try:
                        handled = bool(bridge.on_action(action))
                        if not handled:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"ok": False, "error": f"Unknown action: {action}"},
                            )
                            return
                        self._send_json(HTTPStatus.OK, {"ok": True, "action": action})
                    except Exception as exc:
                        logger.exception("Bridge /api/action error")
                        self._send_json(
                            HTTPStatus.INTERNAL_SERVER_ERROR,
                            {"ok": False, "error": str(exc)},
                        )
                    return

                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": f"Unknown endpoint: {path}"},
                )

        return BridgeRequestHandler

    def start(self) -> None:
        """Start the HTTP server on a background daemon thread."""
        with self._lock:
            if self._server is not None:
                return
            server = _ReusableThreadingHTTPServer(
                (self.host, self._requested_port),
                self._make_handler(),
            )
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.25},
                name="hiroba-bridge",
                daemon=True,
            )
            self._server = server
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        """Stop the background HTTP server and release its socket."""
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None

        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
