"""AnkiConnect HTTP client with Lapis note model helpers."""

from __future__ import annotations

import base64
import hashlib
import re
import threading
from pathlib import Path
from typing import Any

import requests

from hiroba.dictionaries.parsers import normalize_english_pos
from hiroba.models import (
    HIROBA_ENGLISH_SCHEMA,
    LAPIS_SCHEMA,
    LapisNoteDraft,
    resolve_note_schema,
)
from hiroba.net import PooledHttpClient


class AnkiConnectError(Exception):
    """Raised when an AnkiConnect API request fails or returns an error."""


def _escape_anki_query(value: str) -> str:
    """Escape backslashes and double quotes for Anki search queries."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


_MULTIWORD_POS_PHRASES: tuple[str, ...] = (
    "phrasal verb",
    "auxiliary verb",
    "modal verb",
)
_EXTRA_POS_ABBREV: dict[str, str] = {
    "art": "article",
    "aux": "auxiliary verb",
    "phr": "phrase",
}


def normalize_pos_tokens(raw_pos: str) -> set[str]:
    """Normalize a PartOfSpeech field string (e.g. ``'adj. · verb'``) into canonical POS tokens."""
    text = re.sub(r"\s+", " ", (raw_pos or "").strip().lower())
    if not text:
        return set()
    tokens: set[str] = set()
    # Extract multi-word POS labels BEFORE splitting on whitespace so e.g.
    # "auxiliary verb" does not decompose into "verb" and collide with verb cards.
    for phrase in _MULTIWORD_POS_PHRASES:
        pat = re.compile(rf"\b{re.escape(phrase)}\b")
        if pat.search(text):
            tokens.add(normalize_english_pos(phrase) or phrase)
            text = pat.sub(" ", text)

    for part in re.split(r"[·•/,;|&()\s]+", text):
        cleaned = part.strip()
        if not cleaned:
            continue
        canonical = normalize_english_pos(cleaned)
        if not canonical:
            stripped = cleaned.rstrip(".")
            canonical = _EXTRA_POS_ABBREV.get(stripped, stripped)
        if canonical:
            tokens.add(canonical)
    return tokens


def classify_duplicate_notes(
    note_ids: list[int],
    notes_info: list[dict[str, Any]] | None,
    *,
    current_pos: str = "",
    current_reading: str = "",
) -> dict[str, Any]:
    """Classify same-headword existing Anki notes into conflicting vs non-conflicting (other POS/reading).

    When an existing English note has a different ``PartOfSpeech`` (e.g. existing ``verb`` vs
    current ``adjective``), or an existing Japanese note has a different ``ExpressionReading``
    (homograph with different pronunciation), it is treated as non-conflicting so Hiroba can
    safely submit with ``allowDuplicate=True`` without interrupting the user.
    """
    all_ids = [int(nid) for nid in (note_ids or [])]
    if not all_ids:
        return {
            "all_ids": [],
            "conflict_ids": [],
            "other_pos": [],
            "other_readings": [],
            "allow_auto_duplicate": False,
        }

    if not notes_info:
        return {
            "all_ids": all_ids,
            "conflict_ids": list(all_ids),
            "other_pos": [],
            "other_readings": [],
            "allow_auto_duplicate": False,
        }

    cur_pos_tokens = normalize_pos_tokens(current_pos)
    cur_reading = (current_reading or "").strip()

    conflict_ids: list[int] = []
    other_pos: list[str] = []
    other_readings: list[str] = []
    inspected_ids: set[int] = set()

    for info in notes_info:
        if not isinstance(info, dict):
            continue
        nid = int(info.get("noteId", 0))
        inspected_ids.add(nid)
        fields = info.get("fields") or {}

        def _fval(name: str) -> str:
            obj = fields.get(name)
            if isinstance(obj, dict):
                return str(obj.get("value") or "").strip()
            return str(obj or "").strip()

        if HIROBA_ENGLISH_SCHEMA.part_of_speech_field in fields:
            ex_pos_raw = _fval(HIROBA_ENGLISH_SCHEMA.part_of_speech_field)
            ex_pos_tokens = normalize_pos_tokens(ex_pos_raw)
            if cur_pos_tokens and ex_pos_tokens and cur_pos_tokens.isdisjoint(ex_pos_tokens):
                if ex_pos_raw and ex_pos_raw not in other_pos:
                    other_pos.append(ex_pos_raw)
                continue
            conflict_ids.append(nid)
        elif LAPIS_SCHEMA.reading_field in fields:
            ex_reading = _fval(LAPIS_SCHEMA.reading_field)
            if cur_reading and ex_reading and ex_reading != cur_reading:
                if ex_reading not in other_readings:
                    other_readings.append(ex_reading)
                continue
            conflict_ids.append(nid)
        else:
            conflict_ids.append(nid)

    # Any ID not returned by notes_info is conservatively treated as conflicting
    for nid in all_ids:
        if nid not in inspected_ids and nid not in conflict_ids:
            conflict_ids.append(nid)

    return {
        "all_ids": all_ids,
        "conflict_ids": conflict_ids,
        "other_pos": other_pos,
        "other_readings": other_readings,
        "allow_auto_duplicate": bool(all_ids) and not bool(conflict_ids),
    }


def _sanitize_extension(path: Path) -> str:
    """Return a safe lowercase file extension including leading dot, or '.bin'."""
    suffix = path.suffix.lower()
    if suffix and re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        return suffix
    return ".bin"


def _sanitize_filename(filename: str) -> str:
    """Sanitize a media filename so Anki media storage accepts it cleanly."""
    name = Path(filename).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned or "hiroba_media.bin"


class AnkiConnectClient:
    """Client for the local AnkiConnect v6 HTTP API."""

    API_VERSION = 6

    def __init__(
        self,
        url: str = "http://127.0.0.1:8765",
        api_key: str = "",
        timeout: float = 10.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._cache_lock = threading.Lock()
        self._field_cache: dict[str, list[str]] = {}
        self._http = PooledHttpClient(pool_maxsize=4)

    def _http_post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._http.post(url, **kwargs)

    def close(self) -> None:
        """Close the underlying HTTP session pool (idempotent)."""
        self._http.close()

    def __enter__(self) -> "AnkiConnectClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def invoke(
        self,
        action: str,
        *,
        request_timeout: float | None = None,
        **params: Any,
    ) -> Any:
        """Invoke an AnkiConnect action and return its ``result`` field."""
        payload: dict[str, Any] = {
            "action": action,
            "version": self.API_VERSION,
        }
        if params:
            payload["params"] = params
        if self.api_key:
            payload["key"] = self.api_key

        try:
            response = self._http_post(
                self.url,
                json=payload,
                timeout=self.timeout if request_timeout is None else request_timeout,
            )
        except requests.RequestException as exc:
            raise AnkiConnectError(
                f"Failed to connect to AnkiConnect at {self.url}: {exc}"
            ) from exc

        if response.status_code != 200:
            raise AnkiConnectError(
                f"AnkiConnect HTTP {response.status_code}: {response.text[:200]}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise AnkiConnectError(
                f"Invalid JSON response from AnkiConnect: {exc}"
            ) from exc

        if not isinstance(body, dict) or "error" not in body or "result" not in body:
            raise AnkiConnectError(
                f"Malformed AnkiConnect response for action '{action}': {body!r}"
            )

        if body["error"] is not None:
            raise AnkiConnectError(str(body["error"]))

        return body["result"]

    def version(self, *, timeout: float | None = None) -> int:
        """Return the AnkiConnect API version number."""
        result = self.invoke("version", request_timeout=timeout)
        return int(result)

    def is_connected(self) -> bool:
        """Return True if AnkiConnect responds cleanly to a version check."""
        try:
            return self.version() >= 6
        except AnkiConnectError:
            return False

    def deck_names(self) -> list[str]:
        """Return all deck names available in Anki."""
        result = self.invoke("deckNames")
        return [str(name) for name in (result or [])]

    def model_names(self) -> list[str]:
        """Return all note model (note type) names available in Anki."""
        result = self.invoke("modelNames")
        return [str(name) for name in (result or [])]

    def model_field_names(self, model_name: str, *, use_cache: bool = True) -> list[str]:
        """Return the ordered field names for ``model_name`` (cached)."""
        if use_cache:
            with self._cache_lock:
                cached = self._field_cache.get(model_name)
                if cached is not None:
                    return list(cached)
        result = self.invoke("modelFieldNames", modelName=model_name)
        fields = [str(f) for f in (result or [])]
        with self._cache_lock:
            self._field_cache[model_name] = fields
        return list(fields)

    def clear_field_cache(self) -> None:
        """Clear cached model field name lists."""
        with self._cache_lock:
            self._field_cache.clear()

    def store_media_file(self, filename: str, data: bytes) -> str:
        """Upload raw bytes to Anki's media collection via ``storeMediaFile``."""
        safe_name = _sanitize_filename(filename)
        encoded = base64.b64encode(data).decode("ascii")
        stored = self.invoke("storeMediaFile", filename=safe_name, data=encoded)
        return str(stored) if stored else safe_name

    def store_media_file_from_path(
        self,
        path: Path | str,
        filename: str | None = None,
    ) -> str:
        """Read a local file and upload it to Anki's media collection.

        When ``filename`` is omitted, a deterministic safe filename of the form
        ``hiroba_<sha256[:16]>.<ext>`` is generated from the file contents.
        """
        file_path = Path(path)
        if not file_path.is_file():
            raise AnkiConnectError(f"Media file not found: {file_path}")

        try:
            data = file_path.read_bytes()
        except OSError as exc:
            raise AnkiConnectError(f"Unable to read media file {file_path}: {exc}") from exc

        if filename is None:
            digest = hashlib.sha256(data).hexdigest()[:16]
            ext = _sanitize_extension(file_path)
            target_name = f"hiroba_{digest}{ext}"
        else:
            target_name = _sanitize_filename(filename)

        return self.store_media_file(target_name, data)

    def create_deck(self, deck_name: str) -> int:
        """Ensure ``deck_name`` exists in Anki (creates it if missing)."""
        result = self.invoke("createDeck", deck=deck_name)
        return int(result) if result is not None else 0

    def ensure_english_model(self, model_name: str = "Hiroba English") -> bool:
        """Create the Hiroba English Anki note model if it does not already exist.

        Returns True if a new model was created, False if it already existed.
        """
        from hiroba.anki.templates import build_hiroba_english_create_model_params

        existing = self.model_names()
        if model_name in existing:
            return False
        params = build_hiroba_english_create_model_params(model_name=model_name)
        self.invoke("createModel", **params)
        with self._cache_lock:
            self._field_cache.pop(model_name, None)
        return True

    def find_duplicates(
        self,
        expression: str,
        deck_name: str | None = None,
        model_name: str = "Lapis",
    ) -> list[int]:
        """Find existing note IDs matching ``expression`` in the target deck/model."""
        expr = expression.strip()
        if not expr:
            return []

        schema = resolve_note_schema("", model_name)
        first_field = schema.expression_field
        if model_name and model_name != "Lapis":
            try:
                fnames = self.model_field_names(model_name)
                if fnames:
                    first_field = fnames[0]
            except AnkiConnectError:
                pass

        parts = [f'{first_field}:"{_escape_anki_query(expr)}"']
        if deck_name:
            parts.append(f'deck:"{_escape_anki_query(deck_name)}"')
        if model_name:
            parts.append(f'note:"{_escape_anki_query(model_name)}"')

        query = " ".join(parts)
        result = self.invoke("findNotes", query=query)
        return [int(nid) for nid in (result or [])]

    def add_lapis_note(
        self,
        draft: LapisNoteDraft,
        allow_duplicate: bool = False,
    ) -> int:
        """Upload attached media and add a Lapis or Hiroba English note to Anki.

        Fields are filtered against ``model_field_names(draft.model_name)`` so standard
        Lapis, Hiroba English, and customized variants are all supported cleanly.
        """
        schema = resolve_note_schema(draft.language, draft.model_name)
        fields = draft.to_anki_fields()

        # Filter outgoing fields against the target model BEFORE uploading media so
        # unsupported media slots never leave orphaned files in Anki's collection.media.
        try:
            valid_fields = self.model_field_names(draft.model_name)
        except AnkiConnectError:
            valid_fields = []

        if valid_fields:
            valid_set = set(valid_fields)
            fields = {k: v for k, v in fields.items() if k in valid_set}

        # Upload attached media files and populate audio/picture fields driven by NoteModelSchema.
        audio_field = ""
        for cand_audio in (
            schema.audio_field,
            HIROBA_ENGLISH_SCHEMA.audio_field,
            LAPIS_SCHEMA.audio_field,
        ):
            if cand_audio and cand_audio in fields:
                audio_field = cand_audio
                break
        if draft.expression_audio_path and audio_field and not fields[audio_field].strip():
            stored = self.store_media_file_from_path(draft.expression_audio_path)
            fields[audio_field] = f"[sound:{stored}]"

        sent_audio_field = schema.sentence_audio_field
        if (
            draft.sentence_audio_path
            and sent_audio_field
            and sent_audio_field in fields
            and not fields[sent_audio_field].strip()
        ):
            stored = self.store_media_file_from_path(draft.sentence_audio_path)
            fields[sent_audio_field] = f"[sound:{stored}]"

        picture_field = schema.picture_field
        if (
            draft.picture_path
            and picture_field
            and picture_field in fields
            and not fields[picture_field].strip()
        ):
            stored = self.store_media_file_from_path(draft.picture_path)
            fields[picture_field] = f'<img src="{stored}">'

        note_payload: dict[str, Any] = {
            "deckName": draft.deck_name,
            "modelName": draft.model_name,
            "fields": fields,
            "options": {
                "allowDuplicate": bool(allow_duplicate),
                "duplicateScope": "deck",
            },
            "tags": [str(t) for t in draft.tags if str(t).strip()],
        }

        note_id = self.invoke("addNote", note=note_payload)
        if note_id is None:
            raise AnkiConnectError("AnkiConnect returned null note ID from addNote.")
        return int(note_id)

    def find_notes(self, query: str) -> list[int]:
        """Return note IDs matching an Anki search query."""
        result = self.invoke("findNotes", query=query)
        return [int(nid) for nid in (result or [])]

    def notes_info(self, note_ids: list[int]) -> list[dict[str, Any]]:
        """Return detailed note info dicts from AnkiConnect ``notesInfo``."""
        if not note_ids:
            return []
        result = self.invoke("notesInfo", notes=[int(nid) for nid in note_ids])
        return [dict(item) for item in (result or []) if isinstance(item, dict)]

    def update_note_fields(
        self,
        note_id: int,
        fields: dict[str, str],
        model_name: str | None = None,
    ) -> None:
        """Update specific fields on an existing Anki note via ``updateNoteFields``."""
        if not fields:
            return
        outgoing = dict(fields)
        if model_name:
            try:
                valid_fields = self.model_field_names(model_name)
            except AnkiConnectError:
                valid_fields = []
            if valid_fields:
                valid_set = set(valid_fields)
                outgoing = {k: v for k, v in outgoing.items() if k in valid_set}
        if not outgoing:
            return
        self.invoke("updateNoteFields", note={"id": int(note_id), "fields": outgoing})

    def delete_notes(self, note_ids: list[int]) -> None:
        """Delete Anki notes by ID via ``deleteNotes``."""
        ids = [int(nid) for nid in (note_ids or [])]
        if not ids:
            return
        self.invoke("deleteNotes", notes=ids)
