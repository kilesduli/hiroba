"""Fast ZIP archive importer for Yomitan v1/v2/v3 dictionaries."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from hiroba.models import DictionaryInfo
from hiroba.yomitan.furigana import katakana_to_hiragana

if TYPE_CHECKING:
    from hiroba.yomitan.database import DictionaryDatabase

_BANK_NUM_RE = re.compile(r"_(\d+)\.json$")


def _bank_sort_key(name: str) -> tuple[int, str]:
    m = _BANK_NUM_RE.search(name)
    return (int(m.group(1)) if m else 0, name)


def import_yomitan_zip(
    db: DictionaryDatabase,
    zip_path: Path | str,
    progress_cb: Callable[[float, str], None] | None = None,
) -> DictionaryInfo:
    """Import a Yomitan v1/v2/v3 dictionary ZIP archive into ``db``."""
    archive_path = Path(zip_path)
    if not archive_path.is_file():
        raise FileNotFoundError(f"Dictionary ZIP not found: {archive_path}")

    def report(pct: float, msg: str) -> None:
        if progress_cb is not None:
            progress_cb(max(0.0, min(1.0, pct)), msg)

    report(0.0, f"Opening {archive_path.name}...")

    with zipfile.ZipFile(archive_path, "r") as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        index_member = None
        for n in names:
            base = n.rsplit("/", 1)[-1]
            if base == "index.json":
                # Prefer shallowest index.json
                if index_member is None or n.count("/") < index_member.count("/"):
                    index_member = n

        if index_member is None:
            raise ValueError(f"Invalid Yomitan archive (missing index.json): {archive_path}")

        prefix = index_member[: -len("index.json")]
        index_data = json.loads(zf.read(index_member).decode("utf-8"))
        if not isinstance(index_data, dict) or not index_data.get("title"):
            raise ValueError("Invalid Yomitan index.json: missing 'title'")

        title = str(index_data["title"])
        revision = str(index_data.get("revision", ""))
        fmt_raw = index_data.get("format", index_data.get("version", 3))
        format_version = int(fmt_raw) if isinstance(fmt_raw, (int, float)) else 3
        author = str(index_data.get("author", "") or "")
        description = str(index_data.get("description", "") or "")

        term_banks: list[str] = []
        meta_banks: list[str] = []
        tag_banks: list[str] = []

        for n in names:
            if not n.startswith(prefix):
                continue
            rel = n[len(prefix) :]
            if "/" in rel:
                continue
            if rel.startswith("term_bank_") and rel.endswith(".json"):
                term_banks.append(n)
            elif rel.startswith("term_meta_bank_") and rel.endswith(".json"):
                meta_banks.append(n)
            elif rel.startswith("tag_bank_") and rel.endswith(".json"):
                tag_banks.append(n)

        term_banks.sort(key=_bank_sort_key)
        meta_banks.sort(key=_bank_sort_key)
        tag_banks.sort(key=_bank_sort_key)

        total_steps = max(1, len(tag_banks) + len(term_banks) + len(meta_banks))
        done_steps = 0

        # Create dictionary entry disabled during import so concurrent lookups do not see partial rows.
        dict_id = db._create_pending_yomitan_dictionary(
            title=title,
            revision=revision,
            format_version=format_version,
            author=author,
            description=description,
        )

        try:
            # Legacy tagMeta inside index.json + tag_bank files (parsed outside DB lock)
            tag_rows: list[tuple[Any, ...]] = []
            legacy_tags = index_data.get("tagMeta")
            if isinstance(legacy_tags, dict):
                for t_name, t_meta in legacy_tags.items():
                    if isinstance(t_meta, dict):
                        tag_rows.append(
                            (
                                dict_id,
                                str(t_name),
                                str(t_meta.get("category", "") or ""),
                                int(t_meta.get("order", 0) or 0),
                                str(t_meta.get("notes", "") or ""),
                                int(t_meta.get("score", 0) or 0),
                            )
                        )

            for tb in tag_banks:
                raw_tags = json.loads(zf.read(tb).decode("utf-8"))
                if isinstance(raw_tags, list):
                    for item in raw_tags:
                        if isinstance(item, list) and len(item) >= 5:
                            tag_rows.append(
                                (
                                    dict_id,
                                    str(item[0]),
                                    str(item[1] or ""),
                                    int(item[2] or 0),
                                    str(item[3] or ""),
                                    int(item[4] or 0),
                                )
                            )
                done_steps += 1
                report(done_steps / total_steps, f"Imported {tb.rsplit('/', 1)[-1]}")

            if tag_rows:
                db._insert_tag_rows(tag_rows)

            # Term banks (v1, v2, v3): decompress/parse outside lock, insert per-bank under brief lock
            term_count = 0
            sample_expressions: list[str] = []
            for tb in term_banks:
                raw_terms = json.loads(zf.read(tb).decode("utf-8"))
                batch: list[tuple[Any, ...]] = []
                if isinstance(raw_terms, list):
                    for item in raw_terms:
                        if not isinstance(item, list) or len(item) < 5:
                            continue
                        expr = str(item[0])
                        if len(sample_expressions) < 60 and expr:
                            sample_expressions.append(expr)
                        reading = str(item[1] or "")
                        def_tags = str(item[2] or "")
                        rules = str(item[3] or "")
                        score = int(item[4] or 0)

                        if format_version == 1 or (
                            len(item) >= 6 and not isinstance(item[5], list)
                        ):
                            glossaries = list(item[5:])
                            sequence = 0
                            term_tags = ""
                        else:
                            glossaries = (
                                item[5]
                                if len(item) > 5 and isinstance(item[5], list)
                                else []
                            )
                            sequence = (
                                int(item[6] or 0)
                                if len(item) > 6 and isinstance(item[6], (int, float))
                                else 0
                            )
                            term_tags = (
                                str(item[7] or "") if len(item) > 7 else ""
                            )

                        expr_hira = katakana_to_hiragana(expr, keep_prolonged=False)
                        read_src = reading if reading else expr
                        read_hira = katakana_to_hiragana(read_src, keep_prolonged=False)

                        batch.append(
                            (
                                dict_id,
                                expr,
                                reading,
                                expr_hira,
                                read_hira,
                                def_tags,
                                rules,
                                score,
                                json.dumps(glossaries, ensure_ascii=False),
                                sequence,
                                term_tags,
                            )
                        )

                if batch:
                    db._insert_term_rows(batch)
                    term_count += len(batch)

                done_steps += 1
                report(
                    done_steps / total_steps,
                    f"Imported {tb.rsplit('/', 1)[-1]} ({term_count} terms)",
                )

            # Term meta banks (pitch, freq, ipa)
            meta_count = 0
            for mb in meta_banks:
                raw_meta = json.loads(zf.read(mb).decode("utf-8"))
                meta_batch: list[tuple[Any, ...]] = []
                if isinstance(raw_meta, list):
                    for item in raw_meta:
                        if not isinstance(item, list) or len(item) < 3:
                            continue
                        expr = str(item[0])
                        mode = str(item[1])
                        payload = item[2]
                        reading = ""
                        if isinstance(payload, dict):
                            r = payload.get("reading")
                            if isinstance(r, str):
                                reading = r
                        meta_batch.append(
                            (
                                dict_id,
                                expr,
                                mode,
                                reading,
                                json.dumps(payload, ensure_ascii=False),
                            )
                        )

                if meta_batch:
                    db._insert_term_meta_rows(meta_batch)
                    meta_count += len(meta_batch)

                done_steps += 1
                report(
                    done_steps / total_steps,
                    f"Imported {mb.rsplit('/', 1)[-1]} ({meta_count} meta)",
                )

            from hiroba.language import infer_dictionary_language

            inferred_lang = infer_dictionary_language(
                title,
                description=description,
                source_path=str(zip_path),
                source_type="yomitan",
                sample_expressions=sample_expressions,
            )
            info = db._finalize_yomitan_dictionary(
                dict_id=dict_id,
                term_count=term_count,
                meta_count=meta_count,
                language=inferred_lang,
            )
        except Exception:
            db.delete_dictionary(dict_id)
            raise

    report(1.0, f"Imported {title} ({term_count} terms, {meta_count} meta)")
    return info
