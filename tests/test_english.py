"""Tests for automatic English/Japanese detection, English lookup/audio/LLM, and Hiroba English Anki template."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk

from hiroba.anki.client import AnkiConnectClient
from hiroba.anki.templates import HIROBA_ENGLISH_FIELDS, HIROBA_ENGLISH_MODEL_NAME
from hiroba.audio.service import AudioService
from hiroba.config import AppConfig
from hiroba.language import (
    detect_language,
    extract_english_ipa_from_text,
    extract_english_pos_from_entries,
    is_english_sentence,
    lemmatize_english_candidates,
    tokenize_english_sentence,
)
from hiroba.llm.client import LLMClient
from hiroba.models import CardType, LapisNoteDraft, LookupResult, TermEntry
from hiroba.ui.main_window import MainWindow, _get_text
from hiroba.ui.services import UIServices, summarize_entry_text
from hiroba.ui.settings_window import SettingsWindow


def _mock_resp(status: int = 200, json_data: object = None, content: bytes = b"") -> mock.Mock:
    resp = mock.Mock()
    resp.status_code = status
    resp.headers = {"Content-Type": "application/json" if json_data is not None else "audio/mpeg"}
    resp.content = content
    resp.text = ""
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


class TestEnglishSupport(unittest.TestCase):
    def test_language_detection_and_sentence_tokenization(self) -> None:
        self.assertEqual(detect_language("中国人"), "ja")
        self.assertEqual(detect_language("食べている"), "ja")
        self.assertEqual(detect_language("ephemeral"), "en")
        self.assertEqual(detect_language("There was their white wooden house."), "en")

        self.assertFalse(is_english_sentence("ephemeral"))
        self.assertFalse(is_english_sentence("take off"))
        self.assertTrue(is_english_sentence("There was their white wooden house with the green porch."))
        self.assertTrue(is_english_sentence("Run fast!"))

        self.assertIn("run", lemmatize_english_candidates("running"))
        self.assertIn("go", lemmatize_english_candidates("went"))
        self.assertIn("study", lemmatize_english_candidates("studied"))

        sent = "There was their white wooden house."
        toks = tokenize_english_sentence(sent)
        surfaces = [t.surface for t in toks]
        self.assertEqual(surfaces, ["There", "was", "their", "white", "wooden", "house", "."])
        wooden = toks[4]
        self.assertTrue(wooden.is_content_word)
        self.assertEqual(sent[wooden.start : wooden.end], "wooden")
        self.assertFalse(toks[1].is_content_word)  # was
        self.assertTrue(toks[-1].is_punctuation)

    def test_english_ipa_pos_summary_and_draft_fields(self) -> None:
        oald_entry = TermEntry(
            expression="student",
            reading="",
            dictionary="OALDPE En-Cn",
            glossary_text=[
                "student",
                "noun",
                "OPAL S",
                "/ˈstjuːdnt/",
                "/ˈstuːdnt/",
                "1",
                "a person who is studying at a university or college大学生；研究生",
                "a college/university student大学生",
            ],
        )
        self.assertEqual(
            extract_english_ipa_from_text(oald_entry.glossary_text),
            "UK /ˈstjuːdnt/ · US /ˈstuːdnt/",
        )
        self.assertEqual(extract_english_pos_from_entries([oald_entry]), "noun")
        summary = summarize_entry_text(oald_entry)
        self.assertIn("大学生", summary)
        self.assertNotIn("OPAL S", summary)

        draft = LapisNoteDraft(
            deck_name="english",
            model_name=HIROBA_ENGLISH_MODEL_NAME,
            expression="wooden",
            expression_reading="/ˈwʊdn/",
            part_of_speech="adjective",
            main_definition="木制的；木头的\n呆板的",
            sentence="There was their white <b>wooden</b> house.",
            sentence_translation="那里是他们白色的木房子。",
            card_type=CardType.CLICK,
            language="en",
        )
        fields = draft.to_anki_fields()
        self.assertEqual(list(fields.keys()), HIROBA_ENGLISH_FIELDS)
        self.assertEqual(fields["Word"], "wooden")
        self.assertEqual(fields["Phonetic"], "/ˈwʊdn/")
        self.assertEqual(fields["PartOfSpeech"], "adjective")
        self.assertEqual(fields["MainDefinition"], "木制的；木头的<br>呆板的")
        self.assertEqual(fields["SentenceTranslation"], "那里是他们白色的木房子。")
        self.assertEqual(fields["IsClickCard"], "x")
        self.assertEqual(fields["IsWordAndSentenceCard"], "")

    @mock.patch("hiroba.anki.client.requests.post")
    def test_ankiconnect_ensure_english_model_and_word_duplicate_query(self, mock_post: mock.Mock) -> None:
        actions: list[tuple[str, dict]] = []

        def fake_post(url: str, json: dict, timeout: float) -> mock.Mock:
            action = json["action"]
            params = json.get("params", {})
            actions.append((action, params))
            if action == "modelNames":
                return _mock_resp(json_data={"result": ["Basic", "Lapis"], "error": None})
            if action == "createModel":
                return _mock_resp(json_data={"result": {"id": 12345}, "error": None})
            if action == "modelFieldNames":
                return _mock_resp(json_data={"result": HIROBA_ENGLISH_FIELDS, "error": None})
            if action == "findNotes":
                return _mock_resp(json_data={"result": [42], "error": None})
            raise AssertionError(f"Unexpected action: {action}")

        mock_post.side_effect = fake_post
        client = AnkiConnectClient()
        created = client.ensure_english_model()
        self.assertTrue(created)
        self.assertEqual(actions[1][0], "createModel")
        self.assertEqual(actions[1][1]["modelName"], HIROBA_ENGLISH_MODEL_NAME)
        self.assertEqual(actions[1][1]["inOrderFields"], HIROBA_ENGLISH_FIELDS)

        dups = client.find_duplicates("wooden", deck_name="english", model_name=HIROBA_ENGLISH_MODEL_NAME)
        self.assertEqual(dups, [42])
        find_params = actions[-1][1]
        self.assertIn('Word:"wooden"', find_params["query"])
        self.assertIn('deck:"english"', find_params["query"])

    @mock.patch("hiroba.audio.service.requests.get")
    def test_english_audio_uses_dict_api_and_google_en_fallback(self, mock_get: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            svc = AudioService(cfg)

            # 1) Free Dictionary API hit
            def fake_get_dict(url: str, **kwargs: object) -> mock.Mock:
                if "dictionaryapi.dev" in url:
                    return _mock_resp(
                        json_data=[
                            {"phonetics": [{"audio": "https://audio.example.com/wooden-us.mp3"}]}
                        ]
                    )
                return _mock_resp(content=b"ID3" + b"\x00" * 512)

            mock_get.side_effect = fake_get_dict
            path, src = svc.fetch_audio_with_source("wooden", output_dir=Path(tmp), lang="en")
            self.assertEqual(src, "en_dict")
            self.assertTrue(path.is_file())

            # 2) Phrase skips single-word dict API and falls back to Google TTS tl=en
            seen_params: list[dict] = []

            def fake_get_tts(url: str, **kwargs: object) -> mock.Mock:
                seen_params.append(kwargs.get("params") or {})
                return _mock_resp(content=b"ID3" + b"\x11" * 512)

            mock_get.side_effect = fake_get_tts
            path2, src2 = svc.fetch_audio_with_source("take off", output_dir=Path(tmp), lang="en")
            self.assertEqual(src2, "google_tts")
            self.assertTrue(path2.is_file())
            self.assertEqual(seen_params[-1].get("tl"), "en")

    @mock.patch("hiroba.llm.client.requests.post")
    def test_llm_english_mode_prompt_and_parsing(self, mock_post: mock.Mock) -> None:
        cfg = AppConfig(llm_api_key="sk-test")
        client = LLMClient(cfg)
        mock_post.return_value = _mock_resp(
            json_data={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"reading":"UK /ɪˈfem.ər.əl/ · US /ɪˈfem.ɚ.əl/",'
                                '"part_of_speech":"adj.",'
                                '"main_definition":"短暂的；瞬息的",'
                                '"glossary_html":"<div><b>ephemeral</b>: short-lived</div>",'
                                '"sentence_translation":"时尚转瞬即逝。",'
                                '"notes":"正式用语"}'
                            )
                        }
                    }
                ]
            }
        )
        res = client.analyze_expression("ephemeral", sentence="Fashion is ephemeral.")
        self.assertEqual(res.language, "en")
        self.assertEqual(res.part_of_speech, "adj.")
        self.assertEqual(res.reading, "UK /ɪˈfem.ər.əl/ · US /ɪˈfem.ɚ.əl/")
        self.assertEqual(res.furigana, "")
        self.assertEqual(res.pitch_hint, "")
        sent_payload = mock_post.call_args.kwargs["json"]
        self.assertIn("English lexicographer", sent_payload["messages"][0]["content"])

    def test_mainwindow_auto_switches_ja_and_en_decks_and_fields(self) -> None:
        class DummyLookup:
            def is_sentence(self, text: str) -> bool:
                return is_english_sentence(text) if detect_language(text) == "en" else ("。" in text)

            def analyze_sentence_tokens(self, sentence: str):
                return tokenize_english_sentence(sentence)

            def lookup(self, query: str) -> LookupResult:
                if detect_language(query) == "en":
                    entry = TermEntry(
                        expression=query,
                        reading="/ˈwʊdn/",
                        dictionary="OALDPE En-Cn",
                        glossary_text=["wooden", "adjective", "/ˈwʊdn/", "made of wood 木制的"],
                    )
                    return LookupResult(query=query, exact_entries=[entry], suggested_reading="/ˈwʊdn/")
                return LookupResult(query=query, suggested_reading="ちゅうごくじん")

        cfg = AppConfig(default_deck="japanese", english_deck="english", english_model="Hiroba English")
        services = UIServices(
            config=cfg,
            lookup_engine=DummyLookup(),
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: ok(fn()) if ok else fn(),
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            win.update_decks(["japanese", "english"])
            self.assertEqual(win.get_language_mode(), "ja")
            self.assertEqual(win.get_selected_deck(), "japanese")

            # Staging an English sentence auto-switches to EN mode + 'english' deck + Token Chips!
            win.expression_entry.set_text("There was their white wooden house.")
            win.trigger_lookup()
            self.assertEqual(win.get_language_mode(), "en")
            self.assertEqual(win.get_selected_deck(), "english")
            self.assertEqual(win.lang_mode_btn.get_label(), "英文")
            self.assertTrue(win.pos_entry.get_visible())
            self.assertFalse(win.furigana_entry.get_visible())
            self.assertFalse(win.pitch_entry.get_visible())
            self.assertTrue(win.sentence_tokens_revealer.get_reveal_child())

            # Click 'wooden' chip (index 4) -> populates Word, IPA, POS, bolds <b>wooden</b>
            win.select_sentence_token(4)
            self.assertEqual(win.expression_entry.get_text(), "wooden")
            self.assertEqual(win.reading_entry.get_text(), "/ˈwʊdn/")
            self.assertEqual(win.pos_entry.get_text(), "adjective")
            self.assertEqual(_get_text(win.sentence_view), "There was their white <b>wooden</b> house.")

            draft = win.build_note_draft()
            self.assertEqual(draft.deck_name, "english")
            self.assertEqual(draft.model_name, "Hiroba English")
            self.assertEqual(draft.language, "en")
            self.assertEqual(draft.to_anki_fields()["Word"], "wooden")
            self.assertEqual(draft.to_anki_fields()["Phonetic"], "/ˈwʊdn/")

            # Typing Japanese switches right back to JA mode + 'japanese' deck + Lapis!
            win.clear_fields()
            win.expression_entry.set_text("中国人")
            self.assertEqual(win.get_language_mode(), "ja")
            self.assertEqual(win.get_selected_deck(), "japanese")
            self.assertTrue(win.furigana_entry.get_visible())
            self.assertFalse(win.pos_entry.get_visible())
            self.assertEqual(win.build_note_draft().model_name, "Lapis")

            # SettingsWindow persists english_deck, english_model, auto_detect_language
            sw = SettingsWindow(services=services, transient_for=win)
            try:
                sw.english_deck_row.set_text("english::vocab")
                sw.english_model_row.set_text("Hiroba English")
                sw.auto_detect_lang_row.set_active(True)
                updated = sw.apply_to_config()
                self.assertEqual(updated.english_deck, "english::vocab")
                self.assertEqual(updated.english_model, "Hiroba English")
                self.assertTrue(updated.auto_detect_language)
            finally:
                sw.destroy()
        finally:
            win.destroy()

    def test_multi_pos_extraction_and_contextual_ranking_pretend(self) -> None:
        from hiroba.language import (
            extract_english_pos_from_entries,
            extract_english_pos_sections,
            infer_english_pos_in_sentence,
        )

        # Simulated OALDPE multi-POS HTML for "pretend" (verb + adjective)
        oald_pretend_html = (
            '<div class="mdx-entry">'
            '<div class="entry" id="pretend">'
            '<span class="pos">verb</span>'
            '<span class="def">to behave as if something is true</span>'
            '<deft>假装；佯装</deft>'
            '</div>'
            '<div class="entry" id="pretend_1">'
            '<span class="pos">adjective</span>'
            '<span class="def">not real, imaginary</span>'
            '<deft>假装的；想象的</deft>'
            '</div>'
            '</div>'
        )
        # Simulated LDOCE5++ HTML with Word Family noise (<span class="pos newfamily">noun</span>)
        ldoce_pretend_html = (
            '<div class="mdx-entry">'
            '<span class="pos newfamily">noun</span>'
            '<span class="lm5pp_POS"> verb</span>'
            '<span class="DEF LDOCE_switch_lang">to behave as if something is true 假装</span>'
            '<span class="lm5pp_POS"> <span class="landscape">adjective</span><span class="portrait">adj</span></span>'
            '<span class="DEF LDOCE_switch_lang">imaginary or not real 假想的</span>'
            '</div>'
        )
        oald_entry = TermEntry(
            expression="pretend",
            reading="/prɪˈtend/",
            dictionary="OALDPE En-Cn",
            glossary_text=["verbadjectiveAll", "pretend", "verb"],
            glossary_html=oald_pretend_html,
        )
        ldoce_entry = TermEntry(
            expression="pretend",
            reading="/prɪˈtend/",
            dictionary="LDOCE5++",
            glossary_text=["pretend", "verb"],
            glossary_html=ldoce_pretend_html,
        )

        # 1) Single word (no sentence): shows ALL POS (verb · adjective), ignores Word Family "noun"
        secs = extract_english_pos_sections([oald_entry, ldoce_entry])
        self.assertEqual([s.pos for s in secs], ["verb", "adjective"])
        self.assertEqual(extract_english_pos_from_entries([oald_entry], word="pretend"), "verb · adjective")
        single_summary = summarize_entry_text(oald_entry)
        self.assertIn("[verb]", single_summary)
        self.assertIn("[adjective]", single_summary)

        # 2) Context sentence "Annie loved pretend thing." -> ONLY matched POS 'adjective' in card field!
        self.assertEqual(
            infer_english_pos_in_sentence("pretend", "Annie loved pretend thing.", ["verb", "adjective"]),
            "adjective",
        )
        self.assertEqual(
            extract_english_pos_from_entries(
                [oald_entry], word="pretend", sentence="Annie loved pretend thing."
            ),
            "adjective",
        )
        self.assertEqual(
            extract_english_pos_from_entries(
                [oald_entry],
                word="pretend",
                sentence="Annie loved pretend thing.",
                prefer_matched_only=False,
            ),
            "adjective · verb",
        )
        ctx_summary = summarize_entry_text(oald_entry, sentence="Annie loved pretend thing.")
        self.assertTrue(ctx_summary.startswith("[adjective]"), ctx_summary)
        self.assertIn("假装的；想象的", ctx_summary.splitlines()[0])
        self.assertNotIn("[verb]", ctx_summary)

        # 3) Other common English multi-POS patterns
        self.assertEqual(
            infer_english_pos_in_sentence("pretend", "She pretended to sleep.", ["verb", "adjective"]),
            "verb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence("pretend", "We ate a pretend cake.", ["verb", "adjective"]),
            "adjective",
        )
        self.assertEqual(
            infer_english_pos_in_sentence("book", "I will book a room.", ["noun", "verb"]),
            "verb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence("book", "She read a book.", ["noun", "verb"]),
            "noun",
        )
        self.assertEqual(
            infer_english_pos_in_sentence("fast", "She runs fast.", ["adjective", "adverb", "noun"]),
            "adverb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence("fast", "The car is fast.", ["adjective", "adverb", "noun"]),
            "adjective",
        )

        # 4) MainWindow end-to-end: click [pretend] in "Annie loved pretend thing." -> adjective first,
        #    and verify ZERO dictionary queries for neighboring words ("thing", "loved", etc.)!
        lookup_calls: list[str] = []

        class PretendLookup:
            def is_sentence(self, text: str) -> bool:
                return is_english_sentence(text)

            def analyze_sentence_tokens(self, sentence: str):
                return tokenize_english_sentence(sentence)

            def lookup(self, query: str) -> LookupResult:
                lookup_calls.append(query.lower())
                if query.lower() == "pretend":
                    return LookupResult(
                        query="pretend",
                        exact_entries=[oald_entry],
                        suggested_reading="/prɪˈtend/",
                    )
                return LookupResult(query=query)

        cfg = AppConfig(default_deck="japanese", english_deck="english", english_model="Hiroba English")
        services = UIServices(
            config=cfg,
            lookup_engine=PretendLookup(),
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: ok(fn()) if ok else fn(),
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            win.stage_sentence("Annie loved pretend thing.")
            # Tokens: Annie(0), loved(1), pretend(2), thing(3), .(4)
            win.select_sentence_token(2)
            # Contextual POS field fills ONLY the matched POS ('adjective'), not 'adjective · verb'!
            self.assertEqual(win.pos_entry.get_text(), "adjective")
            self.assertTrue(_get_text(win.main_def_view).startswith("[adjective]"))
            # Must NEVER query dictionary for neighboring words like "thing" or "loved"
            self.assertEqual(lookup_calls, ["pretend"])
        finally:
            win.destroy()

    def test_english_pos_tagger_dictionary_free_backends_and_settings(self) -> None:
        from types import SimpleNamespace

        from hiroba.english_pos import (
            EnglishPOSTagger,
            detect_english_pos_status,
            map_tag_to_canonical_pos,
        )
        from hiroba.language import infer_english_pos_in_sentence

        # 1) Tag mapping sanity
        self.assertEqual(map_tag_to_canonical_pos("JJ"), "adjective")
        self.assertEqual(map_tag_to_canonical_pos("VBD"), "verb")
        self.assertEqual(map_tag_to_canonical_pos("NNS"), "noun")
        self.assertEqual(map_tag_to_canonical_pos("RB"), "adverb")
        self.assertEqual(map_tag_to_canonical_pos("ADJ"), "adjective")

        # 2) Mocked NLTK Averaged Perceptron backend
        nltk_calls: list[list[str]] = []

        def fake_nltk(words: list[str]) -> list[tuple[str, str]]:
            nltk_calls.append(list(words))
            mapping = {
                "Annie": "NNP",
                "loved": "VBD",
                "pretend": "JJ",
                "thing": "NN",
                ".": ".",
                "will": "MD",
                "book": "VB",
                "a": "DT",
                "room": "NN",
            }
            return [(w, mapping.get(w, "NN")) for w in words]

        nltk_tagger = EnglishPOSTagger(backend_override="nltk", nltk_tagger_fn=fake_nltk)
        self.assertEqual(nltk_tagger.backend_name, "nltk")
        self.assertTrue(nltk_tagger.has_external_backend)
        self.assertEqual(
            infer_english_pos_in_sentence(
                "pretend",
                "Annie loved pretend thing.",
                ["verb", "adjective"],
                tagger=nltk_tagger,
            ),
            "adjective",
        )
        self.assertEqual(len(nltk_calls), 1)

        # Repeat identical call 4 more times -> LRU cache prevents redundant NLTK invocations!
        for _ in range(4):
            self.assertEqual(
                infer_english_pos_in_sentence(
                    "pretend",
                    "Annie loved pretend thing.",
                    ["verb", "adjective"],
                    tagger=nltk_tagger,
                ),
                "adjective",
            )
        self.assertEqual(len(nltk_calls), 1)

        # Disabling external tagger skips NLTK and still works via builtin rules
        self.assertEqual(
            infer_english_pos_in_sentence(
                "pretend",
                "Annie loved pretend thing.",
                ["verb", "adjective"],
                use_external_tagger=False,
                tagger=nltk_tagger,
            ),
            "adjective",
        )
        self.assertEqual(len(nltk_calls), 1)

        # 3) Mocked spaCy backend
        def fake_spacy(text: str):
            words = text.split()
            tags = {"Annie": "PROPN", "loved": "VERB", "pretend": "ADJ", "thing": "NOUN", ".": "PUNCT"}
            return [SimpleNamespace(pos_=tags.get(w, "NOUN"), tag_="") for w in words]

        spacy_tagger = EnglishPOSTagger(backend_override="spacy", spacy_nlp=fake_spacy)
        self.assertEqual(spacy_tagger.backend_name, "spacy")
        self.assertTrue(spacy_tagger.has_external_backend)
        self.assertEqual(
            infer_english_pos_in_sentence(
                "pretend",
                "Annie loved pretend thing.",
                ["verb", "adjective"],
                tagger=spacy_tagger,
            ),
            "adjective",
        )

        # 4) Builtin zero-dependency fallback (explicitly forced)
        builtin_tagger = EnglishPOSTagger(backend_override="builtin")
        self.assertEqual(builtin_tagger.backend_name, "builtin")
        self.assertFalse(builtin_tagger.has_external_backend)
        self.assertEqual(
            infer_english_pos_in_sentence(
                "pretend", "Annie loved pretend thing.", ["verb", "adjective"], tagger=builtin_tagger
            ),
            "adjective",
        )
        self.assertEqual(
            infer_english_pos_in_sentence(
                "pretend", "She pretended to sleep.", ["verb", "adjective"], tagger=builtin_tagger
            ),
            "verb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence(
                "book", "I will book a room.", ["noun", "verb"], tagger=builtin_tagger
            ),
            "verb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence(
                "book", "She read a book.", ["noun", "verb"], tagger=builtin_tagger
            ),
            "noun",
        )
        self.assertEqual(
            infer_english_pos_in_sentence(
                "fast", "She runs fast.", ["adjective", "adverb", "noun"], tagger=builtin_tagger
            ),
            "adverb",
        )
        self.assertEqual(
            infer_english_pos_in_sentence(
                "fast", "The car is fast.", ["adjective", "adverb", "noun"], tagger=builtin_tagger
            ),
            "adjective",
        )

        # 5) Status detection structure
        status = detect_english_pos_status()
        self.assertIn("available", status)
        self.assertIn("backend", status)
        self.assertIn("name", status)
        self.assertIn("detail", status)

        # 6) SettingsWindow persists use_english_pos_tagger
        cfg = AppConfig(use_english_pos_tagger=True)
        services = UIServices(config=cfg, audio_detect_fn=lambda _c: {})
        sw = SettingsWindow(services=services)
        try:
            self.assertTrue(sw.use_en_pos_row.get_active())
            sw.use_en_pos_row.set_active(False)
            updated = sw.apply_to_config()
            self.assertFalse(updated.use_english_pos_tagger)
        finally:
            sw.destroy()

    def test_pluggable_parser_registry_bridge_unified_summary_and_3_capture_modes(self) -> None:
        from hiroba.bridge.server import _enrich_lookup_payload, _payload_from_dict
        from hiroba.dictionaries.parsers import (
            DictionaryEntryParser,
            DictionaryParserRegistry,
            POSSection,
            ParsedEntry,
            extract_audio_refs_from_entries,
        )

        # 1) Custom pluggable DictionaryEntryParser in isolated registry
        class CustomDictParser(DictionaryEntryParser):
            name = "custom_test"
            priority = 5

            def matches(self, entry: TermEntry) -> bool:
                return entry.dictionary == "MyCustomDict"

            def parse(self, entry: TermEntry) -> ParsedEntry:
                return ParsedEntry(
                    phonetic="/tɛst/",
                    sections=[POSSection(pos="adjective", definitions=["custom parsed def"], dictionary=entry.dictionary)],
                    clean_lines=["custom parsed def"],
                    parser_name=self.name,
                )

        reg = DictionaryParserRegistry()
        reg.register(CustomDictParser())
        custom_entry = TermEntry(
            expression="pretend",
            reading="",
            dictionary="MyCustomDict",
            glossary_text=["raw noise"],
            glossary_html="<custom>raw</custom>",
        )
        parsed = reg.parse_entry(custom_entry)
        self.assertEqual(parsed.parser_name, "custom_test")
        self.assertEqual(parsed.phonetic, "/tɛst/")
        self.assertEqual(parsed.sections[0].definitions, ["custom parsed def"])

        # 2) OALDPE & LDOCE5++ audio_refs extraction skips example audio & prefers US headword
        oald_with_audio = TermEntry(
            expression="pretend",
            reading="/prɪˈtend/",
            dictionary="OALDPE En-Cn",
            glossary_text=["verbadjectiveAll", "Verb Forms动词形式", "pretend"],
            glossary_html=(
                '<div class="mdx-entry">'
                '<a href="sound://pretend__gb_1.mp3">GB</a>'
                '<a href="sound://pretend__us_4.mp3">US</a>'
                '<a href="sound://_pretend#_uss_1.mp3">EX</a>'
                '<div class="entry"><span class="pos">verb</span>'
                '<span class="def">to behave as if true</span><deft>假装</deft></div>'
                '<div class="entry"><span class="pos">adjective</span>'
                '<span class="def">not real</span><deft>假想的</deft></div>'
                '</div>'
            ),
        )
        refs = extract_audio_refs_from_entries([oald_with_audio])
        self.assertGreaterEqual(len(refs), 2)
        self.assertEqual(refs[0].uri, "sound://pretend__us_4.mp3")
        self.assertEqual(refs[0].accent, "us")
        self.assertFalse(any("#_" in r.uri for r in refs))

        # 3) Bridge /api/lookup enrichment produces IDENTICAL clean summary & single matched POS
        lres = LookupResult(query="pretend", exact_entries=[oald_with_audio], suggested_reading="/prɪˈtend/")
        enriched = _enrich_lookup_payload(lres, lres.to_dict(), sentence="Annie loved pretend thing.")
        self.assertTrue(enriched["summary_definition"].startswith("[adjective]"))
        self.assertNotIn("verbadjectiveAll", enriched["summary_definition"])
        self.assertEqual(enriched["exact_entries"][0]["pos"], "adjective")
        self.assertTrue(enriched["exact_entries"][0]["clean_lines"][0].startswith("[adjective]"))

        # 4) 3 browser send modes (word_and_sentence / click / vocab) + local MDD audio priority
        class FakeMDDDB:
            def __init__(self) -> None:
                self.mdd_calls: list[tuple[str, str]] = []

            def extract_mdx_resource(self, uri: str, dictionary_title: str = ""):
                self.mdd_calls.append((uri, dictionary_title))
                if uri == "sound://pretend__us_4.mp3":
                    return b"\xff\xfb\x90\xc4" + b"\x00" * 512, ".mp3"
                return None

        class FailOnlineAudio:
            def fetch_audio_with_source(self, *args, **kwargs):
                raise AssertionError("Online audio must NOT be called when local MDD audio succeeds!")

            def play_audio(self, _path) -> None:
                pass

        class OneWordLookup:
            def is_sentence(self, text: str) -> bool:
                return is_english_sentence(text)

            def analyze_sentence_tokens(self, sentence: str):
                return tokenize_english_sentence(sentence)

            def lookup(self, query: str) -> LookupResult:
                return lres

        fake_db = FakeMDDDB()
        cfg = AppConfig(default_deck="japanese", english_deck="english", english_model="Hiroba English")
        services = UIServices(
            config=cfg,
            db=fake_db,
            lookup_engine=OneWordLookup(),
            audio=FailOnlineAudio(),
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: ok(fn()) if ok else fn(),
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            # Mode A: 词+句 (word_and_sentence)
            p_ws = _payload_from_dict({
                "expression": "pretend",
                "sentence": "Annie loved pretend thing.",
                "definition": enriched["summary_definition"],
                "card_type": "word_and_sentence",
            })
            win.apply_capture_payload(p_ws, auto_lookup=True)
            self.assertEqual(win.get_card_type(), CardType.WORD_AND_SENTENCE)
            self.assertEqual(_get_text(win.sentence_view), "Annie loved <b>pretend</b> thing.")
            self.assertEqual(win.pos_entry.get_text(), "adjective")
            # Local MDD audio was extracted automatically without calling FailOnlineAudio!
            self.assertEqual(win._audio_attached_source, "mdx")
            self.assertEqual(win.audio_source_btn.get_label(), "词典")
            self.assertEqual(len(fake_db.mdd_calls), 1)

            # Mode B: 点击 (click)
            p_click = _payload_from_dict({
                "expression": "pretend",
                "sentence": "Annie loved pretend thing.",
                "card_type": "click",
            })
            win.apply_capture_payload(p_click, auto_lookup=False)
            self.assertEqual(win.get_card_type(), CardType.CLICK)
            self.assertEqual(_get_text(win.sentence_view), "Annie loved <b>pretend</b> thing.")

            # Mode C: 仅词 (vocab) clears sentence cleanly
            p_vocab = _payload_from_dict({
                "expression": "pretend",
                "sentence": "Annie loved pretend thing.",
                "card_type": "vocab",
            })
            self.assertEqual(p_vocab.sentence, "")
            win.apply_capture_payload(p_vocab, auto_lookup=False)
            self.assertEqual(win.get_card_type(), CardType.VOCAB)
            self.assertEqual(_get_text(win.sentence_view), "")
        finally:
            win.destroy()

    def test_english_accent_preference_and_language_scoped_audio_sources(self) -> None:
        from hiroba.audio.service import get_audio_sources_for_language
        from hiroba.dictionaries.parsers import extract_audio_refs_from_entries

        entry = TermEntry(
            expression="pretend",
            reading="",
            dictionary="OALDPE",
            glossary_html=(
                '<div class="entry">'
                '<a href="sound://pretend__gb_1.mp3">UK</a>'
                '<a href="sound://pretend__us_1.mp3">US</a>'
                '<span class="pos">verb</span><span class="def">to behave falsely</span>'
                "</div>"
            ),
        )
        # Prefer US vs GB accent
        us_refs = extract_audio_refs_from_entries([entry], preferred_accent="us")
        gb_refs = extract_audio_refs_from_entries([entry], preferred_accent="gb")
        self.assertEqual(us_refs[0].accent, "us")
        self.assertEqual(gb_refs[0].accent, "gb")

        # Decoupled audio catalog: English excludes jpod101 & voicevox, keeps mdx + google_tts
        cfg = AppConfig()
        en_ids = [s.id for s in get_audio_sources_for_language("en", cfg)]
        ja_ids = [s.id for s in get_audio_sources_for_language("ja", cfg)]
        self.assertEqual(en_ids, ["mdx", "google_tts"])
        self.assertNotIn("jpod101", en_ids)
        self.assertNotIn("voicevox", en_ids)
        self.assertIn("jpod101", ja_ids)

        # UI: MainWindow audio popover switches cleanly between JA and EN; SettingsWindow persists accent
        services = UIServices(
            config=cfg,
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: ok(fn()) if ok else fn(),
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            win.set_language_mode("ja")
            self.assertIn("jpod101", win._audio_source_checks)
            win.set_language_mode("en")
            self.assertNotIn("jpod101", win._audio_source_checks)
            self.assertEqual(list(win._audio_source_checks.keys()), ["mdx", "google_tts"])

            sw = SettingsWindow(services=services, transient_for=win)
            try:
                self.assertEqual(sw.english_accent_row.get_selected(), 0)
                sw.english_accent_row.set_selected(1)
                sw.apply_to_config()
                self.assertEqual(cfg.english_accent, "gb")
            finally:
                sw.destroy()
        finally:
            win.destroy()


        # 5) Multi-word English prefix hover: "real things" must NOT hijack to MDX redirect "the real thing"
        from hiroba.yomitan.lookup import _english_phrase_entry_matches_candidates

        self.assertFalse(
            _english_phrase_entry_matches_candidates("the real thing", ["real things", "real thing"])
        )
        self.assertTrue(
            _english_phrase_entry_matches_candidates("the real thing", ["the real thing"])
        )
        self.assertTrue(
            _english_phrase_entry_matches_candidates("take-off", ["took off", "take off"])
        )
        self.assertTrue(
            _english_phrase_entry_matches_candidates("high-school", ["high schools", "high school"])
        )
        self.assertTrue(
            _english_phrase_entry_matches_candidates(
                "in terms of something | in… terms", ["in terms of"]
            )
        )

    def test_dictionary_language_classification_filtering_and_settings_groups(self) -> None:
        import json
        import zipfile
        from hiroba.language import infer_dictionary_language
        from hiroba.yomitan.database import DictionaryDatabase
        from hiroba.yomitan.lookup import YomitanLookupEngine

        # 1) Language auto-detection heuristics
        self.assertEqual(infer_dictionary_language("OALDPE En-Cn 精装版 V2025.02.14"), "en")
        self.assertEqual(infer_dictionary_language("LDOCE5++ En-Cn V2.15"), "en")
        self.assertEqual(infer_dictionary_language("小学館日中辞典"), "ja")
        self.assertEqual(infer_dictionary_language("明鏡日汉双解辞典"), "ja")
        self.assertEqual(infer_dictionary_language("Custom Glossary"), "all")

        # 2) Real SQLite database language filtering: JA dict indexing "race" must NOT leak into EN lookup
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ja_zip = tmp_path / "shogakukan_ja.zip"
            with zipfile.ZipFile(ja_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"title": "小学館日中辞典", "revision": "1", "format": 3}))
                zf.writestr(
                    "term_bank_1.json",
                    json.dumps([
                        ["race", "レース", "n", "", 10, ["レース〔race〕速度比赛"], 1, ""],
                        ["レース", "れーす", "n", "", 10, ["速度比赛；竞赛"], 2, ""],
                    ]),
                )
            en_zip = tmp_path / "oald_en.zip"
            with zipfile.ZipFile(en_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"title": "OALDPE En-Cn", "revision": "1", "format": 3}))
                zf.writestr(
                    "term_bank_1.json",
                    json.dumps([
                        ["race", "/reɪs/", "v", "", 10, ["to move very fast （使）快速移动"], 1, ""],
                    ]),
                )

            db = DictionaryDatabase(tmp_path / "dicts.db")
            try:
                ja_info = db.import_zip(ja_zip)
                en_info = db.import_zip(en_zip)
                self.assertEqual(ja_info.language, "ja")
                self.assertEqual(en_info.language, "en")

                engine = YomitanLookupEngine(db)
                en_res = engine.lookup("race")
                self.assertEqual([e.dictionary for e in en_res.exact_entries], ["OALDPE En-Cn"])

                ja_res = engine.lookup("レース")
                self.assertEqual({e.dictionary for e in ja_res.exact_entries}, {"小学館日中辞典"})
                self.assertTrue(len(ja_res.exact_entries) >= 1)

                # Changing language to 'all' makes it visible again & bumps mutation_version
                ver_before = db.mutation_version
                db.set_language(ja_info.id, "all")
                self.assertGreater(db.mutation_version, ver_before)
                en_res_after = engine.lookup("race")
                self.assertIn("小学館日中辞典", [e.dictionary for e in en_res_after.exact_entries])

                # Reset to 'ja' and verify SettingsWindow manage & sort subpages
                db.set_language(ja_info.id, "ja")
                services = UIServices(config=AppConfig(), db=db, audio_detect_fn=lambda _c: {})
                sw = SettingsWindow(services=services)
                try:
                    self.assertIn("已启用 2 / 共 2 本", sw.dict_manage_nav_row.get_subtitle())
                    self.assertIn("英语:", sw.dict_sort_nav_row.get_subtitle())
                    self.assertIn("日语:", sw.dict_sort_nav_row.get_subtitle())

                    sw.open_dict_manage_subpage()
                    self.assertTrue(sw._dict_manage_groups["en"].get_visible())
                    self.assertTrue(sw._dict_manage_groups["ja"].get_visible())
                    self.assertFalse(sw._dict_manage_groups["all"].get_visible())
                    self.assertEqual(len(sw._dict_manage_rows["en"]), 1)
                    self.assertEqual(len(sw._dict_manage_rows["ja"]), 1)
                    sw._set_dict_language(ja_info.id, "all")
                    self.assertFalse(sw._dict_manage_groups["ja"].get_visible())
                    self.assertTrue(sw._dict_manage_groups["all"].get_visible())
                    sw._set_dict_language(ja_info.id, "ja")

                    sw.open_dict_sort_subpage()
                    self.assertTrue(sw._dict_sort_groups["en"].get_visible())
                    self.assertTrue(sw._dict_sort_groups["ja"].get_visible())
                    self.assertEqual(len(sw._dict_sort_rows["en"]), 1)
                    self.assertEqual(len(sw._dict_sort_rows["ja"]), 1)
                finally:
                    sw.destroy()
            finally:
                db.close()

    def test_english_lemmatization_rejects_bogus_acronym_rac_and_picks_winning_lemma(self) -> None:
        import json
        import zipfile
        from hiroba.yomitan.database import DictionaryDatabase
        from hiroba.yomitan.lookup import YomitanLookupEngine

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            en_zip = tmp_path / "oald_en.zip"
            rac_html = (
                '<div class="mdx-entry"><div class="entry">'
                '<span class="pos">abbreviation</span>'
                '<span class="def">a British organization that provides services for car owners</span>'
                "<deft><chn>（英国）皇家汽车俱乐部</chn></deft></div></div>"
            )
            race_html = (
                '<div class="mdx-entry"><div class="entry">'
                '<span class="pos">verb</span>'
                '<span class="def">to move very fast</span><deft><chn>（使）快速移动</chn></deft>'
                "</div></div>"
            )
            car_html = (
                '<div class="mdx-entry"><div class="entry">'
                '<span class="pos">noun</span>'
                '<span class="def">a road vehicle</span><deft><chn>汽车</chn></deft>'
                "</div></div>"
            )
            care_html = (
                '<div class="mdx-entry"><div class="entry">'
                '<span class="pos">verb</span>'
                '<span class="def">to feel that something is important</span><deft><chn>关心；在意</chn></deft>'
                "</div></div>"
            )
            with zipfile.ZipFile(en_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"title": "OALDPE En-Cn", "revision": "1", "format": 3}))
                zf.writestr(
                    "term_bank_1.json",
                    json.dumps([
                        ["RAC", "/ˌɑːr eɪ ˈsiː/", "abbr", "", 10, [{"type": "mdx-html", "text": ["abbreviation", "Royal Automobile Club"], "html": rac_html}], 1, ""],
                        ["rac", "/ˌɑːr eɪ ˈsiː/", "abbr", "", 10, [{"type": "mdx-html", "text": ["the RAC", "abbreviation", "Royal Automobile Club"], "html": rac_html}], 2, ""],
                        ["race", "/reɪs/", "v", "", 10, [{"type": "mdx-html", "text": ["race", "verb", "to move very fast"], "html": race_html}], 3, ""],
                        ["car", "/kɑːr/", "n", "", 10, [{"type": "mdx-html", "text": ["car", "noun", "a road vehicle"], "html": car_html}], 4, ""],
                        ["care", "/keər/", "v", "", 10, [{"type": "mdx-html", "text": ["care", "verb", "to feel that something is important"], "html": care_html}], 5, ""],
                    ]),
                )

            db = DictionaryDatabase(tmp_path / "en_lemma.db")
            try:
                db.import_zip(en_zip)
                engine = YomitanLookupEngine(db)

                # 1) "raced" must match ONLY "race", NEVER "RAC" (Royal Automobile Club)!
                res_raced = engine.lookup("raced")
                self.assertEqual([e.expression for e in res_raced.exact_entries], ["race"])

                # 2) Browser hover prefix lookup on "Annie raced alone into the woods."
                res_hover = engine.lookup_sentence_prefix("Annie raced alone into the woods.", 6)
                self.assertEqual([e.expression for e in res_hover.exact_entries], ["race"])

                # 3) Explicit "RAC" query still works
                res_rac = engine.lookup("RAC")
                self.assertIn("RAC", [e.expression for e in res_rac.exact_entries])
                self.assertNotIn("race", [e.expression for e in res_rac.exact_entries])

                # 4) "cared" must match ONLY "care" (verb + silent-e), NEVER "car" (noun)
                res_cared = engine.lookup("cared")
                self.assertEqual([e.expression for e in res_cared.exact_entries], ["care"])
            finally:
                db.close()

        # 5) NLTK POS + WordNetLemmatizer & spaCy NLP-first lemmatization (never emits 'rac')
        from types import SimpleNamespace
        from hiroba.english_pos import EnglishPOSTagger

        class FakeWordNet:
            _MAP = {
                ("raced", "v"): "race",
                ("cared", "v"): "care",
                ("used", "v"): "use",
                ("mice", "n"): "mouse",
            }

            def lemmatize(self, word: str, pos: str = "n") -> str:
                return self._MAP.get((word, pos), word)

        def fake_nltk_tag(words: list[str]) -> list[tuple[str, str]]:
            tags = {
                "Annie": "NNP",
                "raced": "VBD",
                "alone": "RB",
                "into": "IN",
                "the": "DT",
                "woods": "NNS",
                "She": "PRP",
                "used": "VBD",
                "a": "DT",
                "pen": "NN",
                "He": "PRP",
                "bought": "VBD",
                "car": "NN",
            }
            out = []
            for i, w in enumerate(words):
                if w == "used" and i + 1 < len(words) and words[i + 1] == "car":
                    out.append((w, "JJ"))
                else:
                    out.append((w, tags.get(w, "NN")))
            return out

        wn_tagger = EnglishPOSTagger(
            backend_override="nltk",
            nltk_tagger_fn=fake_nltk_tag,
            wordnet_lemmatizer=FakeWordNet(),
        )
        self.assertTrue(wn_tagger.has_wordnet_lemmatizer)
        # Contextual verb -> lemma first, NEVER emits 'rac'
        self.assertEqual(
            wn_tagger.lemmatize("raced", sentence="Annie raced alone into the woods."),
            ["race", "raced"],
        )
        self.assertEqual(
            wn_tagger.lemmatize("used", sentence="She used a pen."),
            ["use", "used"],
        )
        # Contextual adjective "used car" -> keeps "used" first
        self.assertEqual(
            wn_tagger.lemmatize("used", sentence="He bought a used car."),
            ["used", "use"],
        )
        # Standalone -> exact + real WordNet lemma only
        self.assertEqual(wn_tagger.lemmatize("raced"), ["raced", "race"])
        self.assertEqual(wn_tagger.lemmatize("mice"), ["mice", "mouse"])
        self.assertEqual(wn_tagger.lemmatize("RAC"), ["RAC", "rac"])

        # spaCy lemmatizer path
        def fake_spacy(text: str):
            mapping = {
                "Annie": ("PROPN", "Annie"),
                "raced": ("VERB", "race"),
                "alone": ("ADV", "alone"),
                "into": ("ADP", "into"),
                "the": ("DET", "the"),
                "woods": ("NOUN", "wood"),
            }
            return [
                SimpleNamespace(pos_=mapping.get(w, ("NOUN", w))[0], tag_="", lemma_=mapping.get(w, ("NOUN", w))[1])
                for w in text.split()
            ]

        sp_tagger = EnglishPOSTagger(backend_override="spacy", spacy_nlp=fake_spacy)
        self.assertEqual(
            sp_tagger.lemmatize("raced", sentence="Annie raced alone into the woods."),
            ["race", "raced"],
        )

    def test_inflected_pos_matching_uncapped_senses_and_interactive_sense_picker(self) -> None:
        from hiroba.dictionaries.parsers import OaldpeEntryParser
        from hiroba.formatting import get_selectable_english_senses
        from hiroba.language import infer_english_pos_in_sentence

        # 1) Inflected form "raced" in sentence must match lemma "race" and infer 'verb'
        self.assertEqual(
            infer_english_pos_in_sentence("race", "Annie raced alone into the woods.", ["noun", "verb"]),
            "verb",
        )

        # 2) OALDPE entry with 6 verb senses + 2 noun senses must NOT be truncated at 4
        race_html = (
            '<div class="mdx-entry">'
            '<div class="entry">'
            '<span class="pos">noun</span>'
            '<span class="def">a competition between people, animals, vehicles, etc.</span><deft><chn>赛跑；速度比赛</chn></deft>'
            '<span class="def">one of the main groups that humans can be divided into</span><deft><chn>人种；种族</chn></deft>'
            "</div>"
            '<div class="entry">'
            '<span class="pos">verb</span>'
            '<span class="def">to compete against somebody/something to see who is fastest</span><deft><chn>参加比赛；与…赛跑</chn></deft>'
            '<span class="def">to move very fast; to move somebody/something very fast</span><deft><chn>（使）快速移动，快速运转</chn></deft>'
            '<span class="def">to cause an engine to run too fast</span><deft><chn>使（发动机）空转</chn></deft>'
            '<span class="def">to beat or work very quickly</span><deft><chn>（心脏）剧烈跳动；（头脑）飞速运转</chn></deft>'
            '<span class="def">to rush to finish something before a deadline</span><deft><chn>抢着完成</chn></deft>'
            '<span class="def">to hurry along a path</span><deft><chn>疾驰而过</chn></deft>'
            "</div>"
            "</div>"
        )
        race_entry = TermEntry(
            expression="race",
            reading="/reɪs/",
            dictionary="OALDPE En-Cn",
            glossary_text=["race"],
            glossary_html=race_html,
        )
        parsed = OaldpeEntryParser().parse(race_entry)
        verb_sec = next(s for s in parsed.sections if s.pos == "verb")
        self.assertEqual(len(verb_sec.definitions), 6)
        self.assertTrue(any("（使）快速移动，快速运转" in d for d in verb_sec.definitions))

        matched_pos, ranked = get_selectable_english_senses(
            race_entry, sentence="Annie raced alone into the woods."
        )
        self.assertEqual(matched_pos, "verb")
        self.assertEqual(ranked[0].pos, "verb")
        self.assertEqual(len(ranked[0].definitions), 6)

        # 3) MainWindow interactive sense picker: click to replace, '+' to append
        class RaceLookup:
            def is_sentence(self, text: str) -> bool:
                return is_english_sentence(text)

            def analyze_sentence_tokens(self, sentence: str):
                return tokenize_english_sentence(sentence)

            def lookup(self, query: str) -> LookupResult:
                return LookupResult(query="race", exact_entries=[race_entry], suggested_reading="/reɪs/")

        cfg = AppConfig(default_deck="japanese", english_deck="english", english_model="Hiroba English")
        services = UIServices(
            config=cfg,
            lookup_engine=RaceLookup(),
            audio_detect_fn=lambda _c: {},
            run_async=lambda fn, ok=None, err=None: ok(fn()) if ok else fn(),
        )
        win = MainWindow(services=services, auto_refresh_anki=False)
        try:
            # Case A: Context sentence determines POS -> verb senses all selectable
            win.stage_sentence("Annie raced alone into the woods.")
            win.select_sentence_token(1)  # "raced"
            self.assertEqual(win.pos_entry.get_text(), "verb")
            self.assertGreaterEqual(len(win._sense_pick_buttons), 8)  # 6 verb + 2 hidden noun

            # Pick sense #2 directly (replace)
            sense2 = verb_sec.definitions[1]
            win.select_english_sense(race_entry, "verb", sense2, append=False)
            self.assertEqual(_get_text(win.main_def_view), f"[verb] {sense2}")
            self.assertEqual(win.pos_entry.get_text(), "verb")

            # Append sense #4 via '+'
            sense4 = verb_sec.definitions[3]
            win.select_english_sense(race_entry, "verb", sense4, append=True)
            lines = _get_text(win.main_def_view).splitlines()
            self.assertEqual(lines, [f"[verb] {sense2}", f"[verb] {sense4}"])

            # Case B: Standalone lookup (no sentence) -> unmatched POS lists ALL senses across noun + verb
            win.clear_fields()
            win.expression_entry.set_text("race")
            win.trigger_lookup()
            all_keys = [k for _btn, k in win._sense_pick_buttons]
            self.assertEqual(len(all_keys), 8)
            self.assertTrue(any(k.startswith("[noun]") for k in all_keys))
            self.assertTrue(any("（使）快速移动，快速运转" in k for k in all_keys))
        finally:
            win.destroy()

    def test_acyclic_language_imports_and_primary_lemma_rules(self) -> None:
        import subprocess
        import sys
        from pathlib import Path

        from hiroba.language import (
            lemmatize_english_candidates,
            normalize_english_pos,
            primary_english_lemma,
        )

        # Clean subprocess importing hiroba.language must NOT pull in english_pos or dictionaries.parsers
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys, hiroba.language; "
                    "assert 'hiroba.english_pos' not in sys.modules; "
                    "assert 'hiroba.dictionaries.parsers' not in sys.modules; "
                    "fn = hiroba.language.extract_english_pos_from_entries; "
                    "assert callable(fn)"
                ),
            ],
            env={"PYTHONPATH": src_dir, "PATH": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

        # Consistent CVC silent-e & ('ss', 'us', 'is') guards
        self.assertEqual(normalize_english_pos("adj."), "adjective")
        self.assertEqual(primary_english_lemma("making"), "make")
        self.assertEqual(primary_english_lemma("raced"), "race")
        self.assertEqual(primary_english_lemma("needed"), "need")
        self.assertEqual(primary_english_lemma("focus"), "focus")
        self.assertEqual(primary_english_lemma("basis"), "basis")
        self.assertNotIn("focu", lemmatize_english_candidates("focus"))
        self.assertNotIn("basi", lemmatize_english_candidates("basis"))

    def test_spacy_contraction_alignment_and_wordnet_possessive_and_fallback(self) -> None:
        import sys
        import types
        from types import SimpleNamespace

        from hiroba.english_pos import EnglishPOSTagger

        # 1) spaCy path uses Doc(vocab, words=...) + pipeline so "don't" and "well-known"
        # never get re-split and shift doc[idx]
        captured_words: list[list[str]] = []

        class FakeDoc(list):
            def __init__(self, vocab, words):
                captured_words.append(list(words))
                super().__init__(
                    [SimpleNamespace(text=w, pos_="NOUN", tag_="", lemma_=w.lower()) for w in words]
                )

        def fake_lemmatizer_proc(doc):
            for tok in doc:
                if tok.text == "raced":
                    tok.pos_ = "VERB"
                    tok.lemma_ = "race"
                elif tok.text == "don't":
                    tok.pos_ = "AUX"
                    tok.lemma_ = "do"
            return doc

        class FakeSpacyNlp:
            vocab = object()
            pipeline = [("lemmatizer", fake_lemmatizer_proc)]

            def __call__(self, text: str):
                raise AssertionError("Should use Doc(vocab, words=...) instead of re-tokenizing text")

        fake_spacy_mod = types.ModuleType("spacy")
        fake_tokens_mod = types.ModuleType("spacy.tokens")
        fake_tokens_mod.Doc = FakeDoc  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"spacy": fake_spacy_mod, "spacy.tokens": fake_tokens_mod}):
            sp_tagger = EnglishPOSTagger(backend_override="spacy", spacy_nlp=FakeSpacyNlp())
            cands = sp_tagger.lemmatize(
                "raced",
                sentence="I don't like well-known people who raced yesterday.",
            )
            self.assertEqual(cands, ["race", "raced"])
            self.assertEqual(len(captured_words), 1)
            self.assertIn("don't", captured_words[0])
            self.assertIn("well-known", captured_words[0])

        # 2) WordNet strips possessive 's / ’s before lookup AND falls back to builtin rules when unchanged
        class SparseWordNet:
            def lemmatize(self, word: str, pos: str = "n") -> str:
                if (word, pos) == ("children", "n"):
                    return "child"
                return word

        wn_tagger = EnglishPOSTagger(
            backend_override="nltk",
            nltk_tagger_fn=lambda words: [(w, "NN") for w in words],
            wordnet_lemmatizer=SparseWordNet(),
        )
        self.assertIn("dog", wn_tagger.lemmatize("dog's"))
        self.assertIn("dog", wn_tagger.lemmatize("dog’s"))
        child_cands = wn_tagger.lemmatize("children's")
        self.assertIn("children", child_cands)
        self.assertIn("child", child_cands)

        # WordNet returns unchanged for "blorping" -> falls back to builtin candidates
        fallback_cands = wn_tagger.lemmatize("blorping")
        self.assertIn("blorp", fallback_cands)

    def test_lookup_engine_use_english_pos_tagger_toggle_and_parser_cache_key(self) -> None:
        import json
        import zipfile
        from pathlib import Path

        from hiroba.dictionaries.parsers import DictionaryParserRegistry, YomitanEntryParser
        from hiroba.yomitan.database import DictionaryDatabase
        from hiroba.yomitan.lookup import YomitanLookupEngine

        # 1) use_english_pos_tagger propagates to lemmatize_english_with_nlp and participates in cache_key
        with tempfile.TemporaryDirectory() as tmp:
            en_zip = Path(tmp) / "en_toggle.zip"
            with zipfile.ZipFile(en_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"title": "Oxford Test", "revision": "1", "format": 3}))
                zf.writestr(
                    "term_bank_1.json",
                    json.dumps([
                        ["race", "/reɪs/", "v", "", 10, ["to move fast"], 1, ""],
                        ["rac", "", "n", "", 10, ["acronym"], 2, ""],
                    ]),
                )
            db = DictionaryDatabase(Path(tmp) / "toggle.db")
            try:
                db.import_zip(en_zip)
                engine = YomitanLookupEngine(db, use_english_pos_tagger=True)
                seen_flags: list[bool] = []

                def fake_lemmatize(word: str, *, sentence: str = "", use_external: bool = True, tagger=None):
                    seen_flags.append(bool(use_external))
                    return ["race", "raced"] if use_external else ["rac", "race"]

                with mock.patch("hiroba.english_pos.lemmatize_english_with_nlp", side_effect=fake_lemmatize):
                    res_on = engine.lookup("raced")
                    self.assertEqual(res_on.exact_entries[0].expression, "race")
                    self.assertEqual(seen_flags, [True])

                    # Cached hit when flag unchanged
                    res_on_cached = engine.lookup("raced")
                    self.assertEqual(res_on_cached.exact_entries[0].expression, "race")
                    self.assertEqual(seen_flags, [True])

                    # Toggling use_english_pos_tagger invalidates cache and passes use_external=False
                    engine.use_english_pos_tagger = False
                    res_off = engine.lookup("raced")
                    self.assertEqual(res_off.exact_entries[0].expression, "rac")
                    self.assertEqual(seen_flags, [True, False])

                    # lookup_sentence_prefix also respects use_english_pos_tagger
                    res_pref = engine.lookup_sentence_prefix("raced away", 0)
                    self.assertEqual(res_pref.exact_entries[0].expression, "rac")
                    self.assertEqual(seen_flags, [True, False, False])
            finally:
                db.close()

        # 2) Parser registry cache key uses full glossary_text & definition_tags (not [:4])
        reg = DictionaryParserRegistry()
        reg.register(YomitanEntryParser())
        e1 = TermEntry(
            expression="test",
            reading="",
            dictionary="D",
            glossary_text=["l1", "l2", "l3", "l4", "verb"],
            definition_tags=["t1", "t2", "t3", "t4", "noun"],
        )
        e2 = TermEntry(
            expression="test",
            reading="",
            dictionary="D",
            glossary_text=["l1", "l2", "l3", "l4", "adjective"],
            definition_tags=["t1", "t2", "t3", "t4", "verb"],
        )
        p1 = reg.parse_entry(e1)
        p2 = reg.parse_entry(e2)
        self.assertEqual([s.pos for s in p1.sections], ["noun"])
        self.assertEqual([s.pos for s in p2.sections], ["verb"])

    def test_wordnet_morphy_prefers_silent_e_over_shortest_stem(self) -> None:
        import json
        import zipfile
        from pathlib import Path

        from hiroba.english_pos import EnglishPOSTagger, get_english_pos_tagger
        from hiroba.yomitan.database import DictionaryDatabase
        from hiroba.yomitan.lookup import YomitanLookupEngine

        class MorphyWordNet:
            """Reproduces NLTK WordNetLemmatizer's min-len bug while exposing _morphy."""

            _MORPHY = {
                ("sloping", "v"): ["slope", "slop"],
                ("sloped", "v"): ["slope", "slop"],
                ("slopes", "v"): ["slope", "slop"],
                ("slopping", "v"): ["slop"],
                ("hoping", "v"): ["hope", "hop"],
                ("hoped", "v"): ["hope", "hop"],
                ("swinging", "v"): ["swinge", "swing"],
                ("singed", "v"): ["singe", "sing"],
                ("cutest", "a"): ["cut", "cute"],
            }

            def _morphy(self, word: str, pos: str = "n") -> list[str]:
                return list(self._MORPHY.get((word, pos), []))

            def lemmatize(self, word: str, pos: str = "n") -> str:
                lemmas = self._morphy(word, pos)
                return min(lemmas, key=len) if lemmas else word

        def fake_tag(words: list[str]) -> list[tuple[str, str]]:
            mapping = {
                "A": "DT",
                "sloping": "NN",  # Mirrors NLTK perceptron tagger on "A sloping hill."
                "hill": "NN",
                "The": "DT",
                "sloped": "VBD",
                "down": "RB",
                "She": "PRP",
                "was": "VBD",
                "swinging": "VBG",
                "the": "DT",
                "cutest": "JJS",
                "puppy": "NN",
            }
            return [(w, mapping.get(w, "NN")) for w in words]

        tagger = EnglishPOSTagger(
            backend_override="nltk",
            nltk_tagger_fn=fake_tag,
            wordnet_lemmatizer=MorphyWordNet(),
        )

        self.assertEqual(
            tagger.lemmatize("sloping", sentence="A sloping hill."),
            ["sloping", "slope", "slop"],
        )
        self.assertEqual(
            tagger.lemmatize("sloped", sentence="The hill sloped down."),
            ["slope", "sloped", "slop"],
        )
        self.assertEqual(tagger.lemmatize("slopes"), ["slopes", "slope", "slop"])
        self.assertEqual(tagger.lemmatize("slopping"), ["slopping", "slop"])
        self.assertEqual(tagger.lemmatize("hoping"), ["hoping", "hope", "hop"])
        self.assertEqual(
            tagger.lemmatize("swinging", sentence="She was swinging."),
            ["swing", "swinging", "swinge"],
        )
        self.assertEqual(tagger.lemmatize("singed"), ["singed", "singe", "sing"])
        self.assertEqual(
            tagger.lemmatize("cutest", sentence="the cutest puppy"),
            ["cutest", "cute", "cut"],
        )

        # End-to-end dictionary lookup with both "slop" and "slope" must resolve "sloping" to "slope"
        with tempfile.TemporaryDirectory() as tmp:
            en_zip = Path(tmp) / "en_slope.zip"
            with zipfile.ZipFile(en_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"title": "Oxford Test", "revision": "1", "format": 3}))
                zf.writestr(
                    "term_bank_1.json",
                    json.dumps([
                        ["slop", "/slɒp/", "n", "", 10, ["waste food"], 1, ""],
                        ["slope", "/sləʊp/", "v", "", 10, ["to slant up or down"], 2, ""],
                    ]),
                )
            db = DictionaryDatabase(Path(tmp) / "slope.db")
            try:
                db.import_zip(en_zip)
                engine = YomitanLookupEngine(db, use_english_pos_tagger=True)
                with mock.patch("hiroba.english_pos.get_english_pos_tagger", return_value=tagger):
                    res = engine.lookup_sentence_prefix("A sloping hill.", 2)
                    self.assertTrue(res.exact_entries)
                    self.assertEqual(res.exact_entries[0].expression, "slope")
            finally:
                db.close()

        # Verify against real NLTK WordNet when installed in the test environment
        real_tagger = get_english_pos_tagger()
        if real_tagger.has_wordnet_lemmatizer and real_tagger.backend_name == "nltk":
            cands = real_tagger.lemmatize("sloping", sentence="A sloping hill.")
            self.assertIn("slope", cands)
            self.assertLess(cands.index("slope"), cands.index("slop"))
            for inflected, expected in (
                ("sloped", "slope"),
                ("slopes", "slope"),
                ("hoping", "hope"),
                ("hating", "hate"),
                ("shining", "shine"),
                ("swinging", "swing"),
                ("cutest", "cute"),
            ):
                got = real_tagger.lemmatize(inflected)
                self.assertIn(expected, got, f"{inflected} -> {got}")
                self.assertEqual(got[1], expected, f"{inflected} -> {got}")


if __name__ == "__main__":
    unittest.main()
