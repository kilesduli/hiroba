"""Regression and unit tests for security hardening, concurrency, caching, and modular architecture."""

from __future__ import annotations

import ast
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hiroba.anki.templates import HIROBA_ENGLISH_FRONT_HTML
from hiroba.config import AppConfig
from hiroba.dictionaries.parsers import OaldpeEntryParser
from hiroba.dictionaries.sources import DictionarySource, MdxDictionarySource
from hiroba.llm.client import LLMError, _is_non_retryable_llm_error, _supports_thinking_toggle
from hiroba.logging_utils import HirobaLogBuffer, redact_secrets
from hiroba.mdx.reader import sanitize_mdx_html
from hiroba.models import CapturePayload, CardType, LapisNoteDraft, TermEntry
from hiroba.net import (
    atomic_write_bytes,
    is_local_url,
    is_safe_public_http_url,
    normalize_priority_order,
    prune_cache_dir,
)
from hiroba.services.card_builder import (
    BASIC_SCHEMA,
    HIROBA_ENGLISH_SCHEMA,
    LAPIS_SCHEMA,
    resolve_note_schema,
)
from hiroba.services.enrichment import enrich_note_pitch, enrich_note_sentence_translation
from hiroba.ui.async_runner import AsyncTaskRunner
from hiroba.yomitan.database import DictionaryDatabase
from hiroba.yomitan.lookup import YomitanLookupEngine


class TestSecurityHardening(unittest.TestCase):
    def test_mdx_sanitizer_blocks_xss_vectors_and_preserves_safe_markup(self) -> None:
        malicious = (
            '<div class="entry">'
            '<script>alert(1)</script>'
            '<svg/onload="alert(2)">bad</svg>'
            '<img/onerror="alert(3)" src="javascript:alert(4)">'
            '<a href="&#106;avascript:alert(5)">evil-link</a>'
            '<a href="sound://us_test.mp3">audio</a>'
            '<span class="def" style="background:url(javascript:alert(6))">a <span class="ndv">safe</span> def</span>'
            '<iframe srcdoc="<script>alert(7)</script>">frame</iframe>'
            '<meta http-equiv="refresh" content="0;url=https://evil.example">'
            "<ruby>漢字<rt>かんじ</rt></ruby>"
            "</div>"
        )
        lines, safe_html = sanitize_mdx_html(malicious)
        low = safe_html.lower()
        self.assertNotIn("<script", low)
        self.assertNotIn("<svg", low)
        self.assertNotIn("<iframe", low)
        self.assertNotIn("<meta", low)
        self.assertNotIn("onload", low)
        self.assertNotIn("onerror", low)
        self.assertNotIn("javascript:", low)
        self.assertNotIn("alert(", low)
        self.assertIn('href="sound://us_test.mp3"', safe_html)
        self.assertIn('<span class="def">a <span class="ndv">safe</span> def</span>', safe_html)
        self.assertIn("<ruby>漢字<rt>かんじ</rt></ruby>", safe_html)
        joined_plain = "\n".join(lines)
        self.assertIn("a safe def", joined_plain)
        self.assertIn("漢字", joined_plain)
        self.assertNotIn("かんじ", joined_plain)

    def test_oaldpe_parser_handles_nested_spans_inside_def(self) -> None:
        raw_html = (
            '<div class="entry">'
            '<span class="pos">verb</span>'
            '<span class="def">to make <span class="ndv">someone</span> believe something</span>'
            '<deft onclick="alert(1)"><chn>假装</chn></deft>'
            "</div>"
            '<div class="entry">'
            '<span class="pos">adjective</span>'
            '<span class="sensetop">'
            '<span class="def">not real, imaginary</span>'
            '<deft><chn>假装的；想象的</chn></deft>'
            "</span>"
            "</div>"
        )
        lines, safe_html = sanitize_mdx_html(raw_html)
        self.assertNotIn("onclick", safe_html.lower())
        self.assertNotIn("alert(", safe_html.lower())
        self.assertIn("<deft><chn>假装的；想象的</chn></deft>", safe_html)

        entry = TermEntry(
            expression="pretend",
            reading="/prɪˈtend/",
            dictionary="OALDPE",
            glossary_html=safe_html,
            glossary_text=lines,
        )
        parsed = OaldpeEntryParser().parse(entry)
        self.assertEqual([s.pos for s in parsed.sections], ["verb", "adjective"])
        self.assertEqual(
            parsed.sections[0].definitions[0],
            "to make someone believe something 假装",
        )
        self.assertEqual(
            parsed.sections[1].definitions[0],
            "not real, imaginary 假装的；想象的",
        )

        # Fallback: bare CJK translation directly after <span class="def">...</span>
        bare_html = (
            '<div class="entry">'
            '<span class="pos">adjective</span>'
            '<span class="sensetop"><span class="def">not real, imaginary</span>假装的；想象的</span>'
            "</div>"
        )
        bare_entry = TermEntry(
            expression="pretend",
            reading="/prɪˈtend/",
            dictionary="OALDPE",
            glossary_html=bare_html,
            glossary_text=["pretend"],
        )
        bare_parsed = OaldpeEntryParser().parse(bare_entry)
        self.assertEqual(
            bare_parsed.sections[0].definitions[0],
            "not real, imaginary 假装的；想象的",
        )

    def test_english_anki_template_avoids_js_sentence_interpolation_and_cleans_listener(self) -> None:
        self.assertIn('<template id="hiroba-click-sentence">', HIROBA_ENGLISH_FRONT_HTML)
        self.assertIn("window._hirobaClickKeyHandler", HIROBA_ENGLISH_FRONT_HTML)
        script_part = HIROBA_ENGLISH_FRONT_HTML.split("<script>", 1)[1]
        self.assertNotIn("{{Sentence}}", script_part)

    def test_config_atomic_save_permissions_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = AppConfig(llm_api_key="sk-secret-key", bridge_token="tok-123")
            cfg.save(cfg_path)
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            reloaded = AppConfig.load(cfg_path)
            self.assertEqual(reloaded.llm_api_key, "sk-secret-key")
            self.assertEqual(reloaded.bridge_token, "tok-123")

            # Corrupt file should be backed up instead of silently lost
            cfg_path.write_text("{corrupt json", encoding="utf-8")
            fallback = AppConfig.load(cfg_path)
            self.assertEqual(fallback.llm_api_key, "")
            backups = list(Path(tmp).glob("config.json.corrupt.*"))
            self.assertEqual(len(backups), 1)

    def test_llm_thinking_toggle_and_non_retryable_status_codes(self) -> None:
        self.assertTrue(_supports_thinking_toggle("https://api.deepseek.com/v1", "deepseek-chat"))
        self.assertFalse(_supports_thinking_toggle("https://openrouter.ai/api/v1", "deepseek-chat"))
        self.assertFalse(_supports_thinking_toggle("http://127.0.0.1:11434/v1", "deepseek-r1:7b"))

        self.assertTrue(_is_non_retryable_llm_error(LLMError("bad request", status_code=400)))
        self.assertTrue(_is_non_retryable_llm_error(LLMError("unprocessable", status_code=422)))
        self.assertFalse(_is_non_retryable_llm_error(LLMError("rate limited", status_code=429)))
        self.assertFalse(_is_non_retryable_llm_error(LLMError("server error", status_code=503)))

    def test_logging_redaction_and_non_deadlocking_listener(self) -> None:
        masked = redact_secrets('Authorization: Bearer sk-1234567890abcdef {"api_key": "secret-value-123"}')
        self.assertNotIn("sk-1234567890abcdef", masked)
        self.assertNotIn("secret-value-123", masked)
        self.assertIn("Bearer ***", masked)

        buf = HirobaLogBuffer(maxlen=10)
        nested_seen: list[str] = []

        def _listener(line: str) -> None:
            nested_seen.append(line)
            if "outer" in line:
                # Emit a nested record from inside the listener; must not deadlock Handler.lock
                rec = logging.LogRecord("hiroba.test", logging.INFO, "", 1, "inner", (), None)
                buf.handle(rec)

        buf.add_listener(_listener)
        rec = logging.LogRecord("hiroba.test", logging.INFO, "", 1, "outer", (), None)
        buf.handle(rec)
        self.assertEqual(len(nested_seen), 2)

        # RedactingFormatter must redact secrets on StreamHandler as well as HirobaLogBuffer
        import io
        from hiroba.logging_utils import RedactingFormatter

        stream = io.StringIO()
        sh = logging.StreamHandler(stream)
        sh.setFormatter(RedactingFormatter("%(message)s"))
        secret_rec = logging.LogRecord(
            "hiroba.test",
            logging.INFO,
            "",
            1,
            'Authorization: Bearer sk-supersecret999 {"token": "tok-abcdef123"}',
            (),
            None,
        )
        sh.emit(secret_rec)
        logged = stream.getvalue()
        self.assertNotIn("sk-supersecret999", logged)
        self.assertNotIn("tok-abcdef123", logged)
        self.assertIn("Bearer ***", logged)

    def test_pooled_http_client_and_service_close_idempotent(self) -> None:
        from hiroba.anki.client import AnkiConnectClient
        from hiroba.audio.service import AudioService
        from hiroba.llm.client import LLMClient
        from hiroba.net import PooledHttpClient

        http = PooledHttpClient(pool_maxsize=2)
        self.assertFalse(http.is_closed)
        http.close()
        self.assertTrue(http.is_closed)
        # Second close must be a safe no-op
        http.close()
        self.assertTrue(http.is_closed)

        for client in (AnkiConnectClient(), LLMClient(AppConfig()), AudioService(AppConfig())):
            client.close()
            client.close()

    def test_config_load_migrates_legacy_overrides_and_preserves_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "legacy.json"
            p.write_text(
                json.dumps({"ocr_backend": "tesseract", "audio_source": "voicevox"}),
                encoding="utf-8",
            )
            migrated = AppConfig.load(p)
            self.assertEqual(migrated.ocr_backend, "auto")
            self.assertEqual(migrated.ocr_backend_order[0], "tesseract")
            self.assertEqual(migrated.ocr_enabled_backends, ["tesseract"])
            self.assertEqual(migrated.audio_source, "auto")
            self.assertEqual(migrated.audio_source_order[0], "voicevox")
            self.assertEqual(migrated.audio_enabled_sources, ["voicevox"])

            # Explicit "none" must be kept intact
            p_none = Path(tmp) / "none.json"
            p_none.write_text(
                json.dumps({"ocr_backend": "none", "audio_source": "none"}),
                encoding="utf-8",
            )
            kept_none = AppConfig.load(p_none)
            self.assertEqual(kept_none.ocr_backend, "none")
            self.assertEqual(kept_none.audio_source, "none")

            # Direct Python construction keeps explicit override untouched
            direct = AppConfig(ocr_backend="tesseract", audio_source="voicevox")
            self.assertEqual(direct.ocr_backend, "tesseract")
            self.assertEqual(direct.audio_source, "voicevox")


class TestNetAndAsyncInfrastructure(unittest.TestCase):
    def test_url_helpers_and_priority_normalization(self) -> None:
        self.assertTrue(is_local_url("http://127.0.0.1:11434/v1"))
        self.assertTrue(is_local_url("http://localhost:8765"))
        self.assertFalse(is_local_url("https://api.openai.com/v1"))

        self.assertTrue(is_safe_public_http_url("https://api.dictionaryapi.dev/media/a.mp3"))
        self.assertFalse(is_safe_public_http_url("http://127.0.0.1/internal.mp3"))
        self.assertFalse(is_safe_public_http_url("http://169.254.169.254/latest/meta-data"))
        self.assertFalse(is_safe_public_http_url("http://10.0.0.1/secret.mp3"))
        self.assertFalse(is_safe_public_http_url("file:///etc/passwd"))

        self.assertEqual(
            normalize_priority_order(["b", "unknown", "b"], ("a", "b", "c")),
            ["b", "a", "c"],
        )

    def test_atomic_write_and_cache_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for i in range(5):
                p = atomic_write_bytes(d / f"f{i}.bin", b"x" * 100)
                os.utime(p, (1000 + i, 1000 + i))
            removed = prune_cache_dir(d, max_files=2, max_bytes=10_000, max_age_seconds=None)
            self.assertEqual(removed, 3)
            remaining = sorted(p.name for p in d.iterdir())
            self.assertEqual(remaining, ["f3.bin", "f4.bin"])

    def test_async_task_runner_latest_wins_and_lifecycle_guard(self) -> None:
        alive = True
        results: list[str] = []
        discarded: list[str] = []
        deferred_callbacks: list[tuple[object, object]] = []

        def _deferred_runner(work, ok, err):
            res = work()
            deferred_callbacks.append((ok, res))

        runner = AsyncTaskRunner(
            is_alive=lambda: alive,
            run_async_getter=lambda: _deferred_runner,
        )
        runner.submit(
            lambda: "stale",
            on_success=lambda r: results.append(r),
            key="lookup",
            on_discard=lambda: discarded.append("stale_discarded"),
        )
        runner.submit(
            lambda: "fresh",
            on_success=lambda r: results.append(r),
            key="lookup",
        )
        # Deliver callbacks out-of-order (stale finishes after fresh was started)
        for cb, val in deferred_callbacks:
            cb(val)
        self.assertEqual(results, ["fresh"])
        self.assertEqual(discarded, ["stale_discarded"])

        # When widget is destroyed, callbacks must be suppressed completely
        alive = False
        deferred_callbacks.clear()
        runner.submit(lambda: "after_destroy", on_success=lambda r: results.append(r), key="lookup")
        for cb, val in deferred_callbacks:
            cb(val)
        self.assertEqual(results, ["fresh"])


class TestArchitectureBoundariesAndDomainServices(unittest.TestCase):
    def test_bridge_server_does_not_import_ui_layer(self) -> None:
        bridge_path = Path(__file__).resolve().parent.parent / "src" / "hiroba" / "bridge" / "server.py"
        tree = ast.parse(bridge_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertFalse(
                    node.module.startswith("hiroba.ui"),
                    f"Layering inversion: bridge/server.py imports {node.module}",
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith("hiroba.ui"),
                        f"Layering inversion: bridge/server.py imports {alias.name}",
                    )

    def test_note_model_schemas_and_enrichment_service(self) -> None:
        self.assertEqual(resolve_note_schema("ja", "Lapis"), LAPIS_SCHEMA)
        self.assertEqual(resolve_note_schema("en", "Hiroba English"), HIROBA_ENGLISH_SCHEMA)
        self.assertEqual(resolve_note_schema("en", "Basic"), BASIC_SCHEMA)

        fake_anki = mock.Mock()
        fake_llm = mock.Mock()
        fake_llm.analyze_pitch.return_value = ("0 (平板)", False)
        fake_llm.translate_sentence.return_value = "我喜欢猫。"

        ja_draft = LapisNoteDraft(
            expression="猫",
            expression_reading="ねこ",
            sentence="猫が好きです。",
            model_name="Lapis",
            language="ja",
        )
        p_html, p_cat = enrich_note_pitch(note_id=101, draft=ja_draft, llm=fake_llm, anki=fake_anki)
        self.assertIn("[0]", p_html)
        self.assertEqual(p_cat, "heiban")
        fake_anki.update_note_fields.assert_called_once()

        en_draft = LapisNoteDraft(
            expression="I like cats.",
            sentence="I like cats.",
            model_name="Hiroba English",
            language="en",
            card_type=CardType.SENTENCE,
        )
        tr = enrich_note_sentence_translation(
            note_id=202,
            draft=en_draft,
            llm=fake_llm,
            anki=fake_anki,
            target_lang="简体中文",
        )
        self.assertEqual(tr, "我喜欢猫。")
        self.assertEqual(
            fake_anki.update_note_fields.call_args.args[1],
            {"SentenceTranslation": "我喜欢猫。"},
        )

        # English-on-Lapis sentence_translation must stay consistent between to_anki_fields() and enrichment
        en_lapis_draft = LapisNoteDraft(
            expression="I like cats.",
            sentence="I like cats.",
            sentence_translation="我喜欢猫。",
            model_name="Lapis",
            language="en",
            card_type=CardType.SENTENCE,
        )
        en_lapis_fields = en_lapis_draft.to_anki_fields()
        self.assertEqual(en_lapis_fields["MainDefinition"], "我喜欢猫。")
        self.assertEqual(en_lapis_fields["SentenceFurigana"], "")

        en_lapis_empty = LapisNoteDraft(
            expression="I like cats.",
            sentence="I like cats.",
            model_name="Lapis",
            language="en",
            card_type=CardType.SENTENCE,
        )
        enrich_note_sentence_translation(
            note_id=203,
            draft=en_lapis_empty,
            llm=fake_llm,
            anki=fake_anki,
        )
        self.assertEqual(
            fake_anki.update_note_fields.call_args.args[1],
            {"MainDefinition": "我喜欢猫。"},
        )

    def test_is_word_audio_enabled_and_post_add_enrichments(self) -> None:
        from hiroba.formatting import is_japanese_verb_or_adj_entry
        from hiroba.services.enrichment import is_word_audio_enabled, run_post_add_enrichments

        # Disabling all 3 Japanese online sources must NOT block English or local MDD audio
        cfg_no_ja_online = AppConfig(audio_source="auto", audio_enabled_sources=[])
        self.assertFalse(is_word_audio_enabled(cfg_no_ja_online, language="ja"))
        self.assertTrue(is_word_audio_enabled(cfg_no_ja_online, language="ja", has_local_db=True))
        self.assertTrue(is_word_audio_enabled(cfg_no_ja_online, language="en"))

        cfg_none = AppConfig(audio_source="none")
        self.assertFalse(is_word_audio_enabled(cfg_none, language="ja"))
        self.assertFalse(is_word_audio_enabled(cfg_none, language="en"))

        # Japanese verb/i-adj helper matches desktop UI rules
        self.assertTrue(is_japanese_verb_or_adj_entry(TermEntry("食べる", "たべる", "JMdict", rules=["v1"])))
        self.assertFalse(is_japanese_verb_or_adj_entry(TermEntry("猫", "ねこ", "JMdict", rules=["n"])))

        # Unified post-add enrichment runs pitch + audio for JA word, and translation for whole sentence
        fake_anki = mock.Mock()
        fake_anki.model_field_names.return_value = ["Expression", "ExpressionAudio", "PitchPosition", "PitchCategories"]
        fake_anki.store_media_file_from_path.return_value = "hiroba_test.mp3"
        fake_llm = mock.Mock()
        fake_llm.analyze_pitch.return_value = ("0", False)
        fake_llm.translate_sentence.return_value = "我喜欢猫。"

        with tempfile.TemporaryDirectory() as tmp:
            mp3 = Path(tmp) / "neko.mp3"
            mp3.write_bytes(b"ID3" + b"\x00" * 512)
            fake_audio = mock.Mock()
            fake_audio.fetch_audio_with_source.return_value = (mp3, "jpod101")

            cfg = AppConfig(llm_api_key="sk-test", llm_auto_pitch_after_add=True, llm_auto_translate_sentence_after_add=True)
            word_draft = LapisNoteDraft(expression="猫", expression_reading="ねこ", language="ja", model_name="Lapis")
            ran_word = run_post_add_enrichments(
                note_id=10,
                draft=word_draft,
                config=cfg,
                anki=fake_anki,
                llm=fake_llm,
                audio_service=fake_audio,
            )
            self.assertEqual(ran_word, ["pitch", "audio"])

            sent_draft = LapisNoteDraft(
                expression="I like cats.",
                sentence="I like cats.",
                language="en",
                model_name="Hiroba English",
                card_type=CardType.SENTENCE,
            )
            ran_sent = run_post_add_enrichments(
                note_id=11,
                draft=sent_draft,
                config=cfg,
                anki=fake_anki,
                llm=fake_llm,
                audio_service=fake_audio,
            )
            self.assertEqual(ran_sent, ["sentence_translation"])

    def test_hotkeys_single_get_and_atomic_validation(self) -> None:
        from hiroba.hotkeys import GNOME_MEDIA_KEYS_SCHEMA, GnomeGlobalShortcutManager

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(list(cmd))
            if cmd[1] == "get":
                return subprocess.CompletedProcess(cmd, 0, stdout="@as []\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        mgr = GnomeGlobalShortcutManager(runner=fake_run, which_fn=lambda _: "/usr/bin/gsettings")
        # Invalid second binding must reject BEFORE any gsettings set writes
        bad_cfg = AppConfig(
            global_shortcut_clipboard_text="<Alt><Shift>c",
            global_shortcut_ocr_screenshot="not a valid accel !!!",
        )
        ok, _msg = mgr.apply_shortcuts(bad_cfg)
        self.assertFalse(ok)
        self.assertEqual([c for c in calls if c[1] == "set"], [])

        # Valid apply must call gsettings get ONLY once
        calls.clear()
        good_cfg = AppConfig(
            global_shortcut_clipboard_text="<Alt><Shift>c",
            global_shortcut_ocr_screenshot="",
            global_shortcut_ocr_clipboard="",
            global_shortcut_toggle_window="",
        )
        ok2, _msg2 = mgr.apply_shortcuts(good_cfg)
        self.assertTrue(ok2)
        get_calls = [c for c in calls if c[1] == "get" and c[2] == GNOME_MEDIA_KEYS_SCHEMA]
        self.assertEqual(len(get_calls), 1)

    def test_dictionary_source_protocol_and_lookup_cache_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = DictionaryDatabase(Path(tmp) / "cache.db")
            try:
                self.assertIsInstance(db.mdx_source, MdxDictionarySource)
                self.assertIsInstance(db.mdx_source, DictionarySource)
                engine = YomitanLookupEngine(db, use_morphological=False)
                v0 = db.mutation_version
                res1 = engine.lookup("猫")
                self.assertEqual(res1.exact_entries, [])
                # Importing a dictionary must bump mutation_version and invalidate lookup cache
                import zipfile

                zpath = Path(tmp) / "mini.zip"
                with zipfile.ZipFile(zpath, "w") as zf:
                    zf.writestr("index.json", json.dumps({"title": "Mini", "format": 3, "revision": "1"}))
                    zf.writestr(
                        "term_bank_1.json",
                        json.dumps([["猫", "ねこ", "n", "", 10, ["cat"], 1, ""]]),
                    )
                info = db.import_zip(zpath)
                self.assertGreater(db.mutation_version, v0)
                res2 = engine.lookup("猫")
                self.assertEqual(len(res2.exact_entries), 1)

                db.set_enabled(info.id, False)
                res3 = engine.lookup("猫")
                self.assertEqual(res3.exact_entries, [])
            finally:
                db.close()

    def test_extension_site_rules_and_capture_modes_in_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        scanner_path = Path(__file__).resolve().parent.parent / "browser-extension" / "text_scanner.js"
        script = f"""
        const S = require({json.dumps(str(scanner_path))});
        const rules = S.parseSiteRules("# comment\\nyoutube.com/watch*\\n*.nhk.or.jp\\n/example\\\\.org\\\\/news/i\\n");
        const activeOnYt = S.isExtensionActiveForUrl("https://www.youtube.com/watch?v=123", {{ enabled: false, autoEnableSites: rules }});
        const activeOnNhk = S.isExtensionActiveForUrl("https://www3.nhk.or.jp/news/", {{ enabled: false, autoEnableSites: rules }});
        const inactiveOther = S.isExtensionActiveForUrl("https://other.invalid/", {{ enabled: false, autoEnableSites: rules }});
        const cleaned = S.filterCleanGlossaryLines(["word family: pretend", "Word", "To behave as if something is true."], "pretend");
        const payloadVocab = S.buildCapturePayload({{ expression: "pretend", sentence: "She likes to pretend.", cardType: "vocab" }});
        const payloadClick = S.buildCapturePayload({{ expression: "pretend", sentence: "She likes to pretend.", cardType: "click" }});
        console.log(JSON.stringify({{ rules, activeOnYt, activeOnNhk, inactiveOther, cleaned, payloadVocab, payloadClick }}));
        """
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=10)
        out = json.loads(proc.stdout)
        self.assertEqual(len(out["rules"]), 3)
        self.assertTrue(out["activeOnYt"]["active"])
        self.assertTrue(out["activeOnNhk"]["active"])
        self.assertFalse(out["inactiveOther"]["active"])
        self.assertEqual(out["cleaned"], ["Word", "To behave as if something is true."])
        self.assertEqual(out["payloadVocab"]["card_type"], "vocab")
        self.assertEqual(out["payloadVocab"]["sentence"], "")
        self.assertEqual(out["payloadClick"]["card_type"], "click")
        self.assertEqual(out["payloadClick"]["sentence"], "She likes to pretend.")


if __name__ == "__main__":
    unittest.main()
