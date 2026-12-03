"""Unit & contract tests for the Hiroba Companion browser extension."""

from __future__ import annotations

import dataclasses
import http.server
import json
import re
import struct
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "browser-extension"
SRC_DIR = REPO_ROOT / "src"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from hiroba.models import (  # noqa: E402
    CapturePayload,
    CompoundComponent,
    FrequencyEntry,
    LookupResult,
    PitchAccentEntry,
    TermEntry,
)


def _read_png_dimensions(path: Path) -> tuple[int, int]:
    raw = path.read_bytes()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError(f"{path} is not a valid PNG file")
    width, height = struct.unpack(">II", raw[16:24])
    return width, height


def _run_node_json(js_code: str, env_payload: dict[str, Any] | None = None) -> Any:
    """Execute a Node snippet that prints a JSON result to stdout."""
    proc = subprocess.run(
        ["node", "-e", js_code],
        cwd=str(REPO_ROOT),
        input=json.dumps(env_payload) if env_payload is not None else None,
        text=True,
        capture_output=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestExtensionManifestAndAssets(unittest.TestCase):
    """Validate Manifest V3 structure, referenced files, icons, and HTML/docs."""

    def setUp(self) -> None:
        self.manifest_path = EXT_DIR / "manifest.json"
        self.assertTrue(self.manifest_path.is_file(), "manifest.json must exist")
        self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def test_manifest_v3_required_fields(self) -> None:
        m = self.manifest
        self.assertEqual(m.get("manifest_version"), 3)
        self.assertTrue(m.get("name"))
        self.assertTrue(m.get("version"))

        perms = set(m.get("permissions", []))
        self.assertTrue({"storage", "contextMenus", "activeTab"}.issubset(perms))

        host_perms = set(m.get("host_permissions", []))
        self.assertIn("http://127.0.0.1/*", host_perms)
        self.assertIn("http://localhost/*", host_perms)

        # Firefox compatibility metadata
        gecko = m.get("browser_specific_settings", {}).get("gecko", {})
        self.assertTrue(gecko.get("id"), "Firefox browser_specific_settings.gecko.id required")

    def test_manifest_referenced_files_exist(self) -> None:
        m = self.manifest

        # Background service worker
        sw = m.get("background", {}).get("service_worker")
        self.assertEqual(sw, "background.js")
        self.assertTrue((EXT_DIR / sw).is_file())

        # Action popup & icons
        action = m.get("action", {})
        self.assertTrue((EXT_DIR / action["default_popup"]).is_file())
        for size_str, rel_path in action.get("default_icon", {}).items():
            icon_path = EXT_DIR / rel_path
            self.assertTrue(icon_path.is_file(), f"Missing action icon {rel_path}")
            self.assertEqual(_read_png_dimensions(icon_path), (int(size_str), int(size_str)))

        # Top-level icons
        icons = m.get("icons", {})
        self.assertEqual(set(icons.keys()), {"16", "48", "128"})
        for size_str, rel_path in icons.items():
            icon_path = EXT_DIR / rel_path
            self.assertTrue(icon_path.is_file(), f"Missing icon {rel_path}")
            self.assertEqual(_read_png_dimensions(icon_path), (int(size_str), int(size_str)))

        # Options page
        options_page = m.get("options_ui", {}).get("page") or m.get("options_page")
        self.assertTrue(options_page)
        self.assertTrue((EXT_DIR / options_page).is_file())

        # Content scripts & stylesheets
        cs_list = m.get("content_scripts", [])
        self.assertGreaterEqual(len(cs_list), 1)
        for cs in cs_list:
            for js_file in cs.get("js", []):
                self.assertTrue((EXT_DIR / js_file).is_file(), f"Missing content js: {js_file}")
            for css_file in cs.get("css", []):
                self.assertTrue((EXT_DIR / css_file).is_file(), f"Missing content css: {css_file}")

    def test_html_pages_and_docs_valid(self) -> None:
        for html_name in ("popup.html", "options.html"):
            html_path = EXT_DIR / html_name
            self.assertTrue(html_path.is_file())
            html = html_path.read_text(encoding="utf-8")
            refs = re.findall(r'(?:src|href)="([^"]+)"', html)
            self.assertGreater(len(refs), 0)
            for ref in refs:
                if ref.startswith(("http://", "https://", "#")):
                    continue
                self.assertTrue((EXT_DIR / ref).is_file(), f"{html_name} references missing file: {ref}")

        readme = EXT_DIR / "README.md"
        self.assertTrue(readme.is_file())
        readme_text = readme.read_text(encoding="utf-8")
        self.assertIn("Chrome", readme_text)
        self.assertIn("Firefox", readme_text)

        test_page = EXT_DIR / "test_page.html"
        self.assertTrue(test_page.is_file())
        page_text = test_page.read_text(encoding="utf-8")
        self.assertIn("私は中国人です。東京で働いています。", page_text)
        self.assertIn("<ruby>", page_text)


class TestJavaScriptSyntax(unittest.TestCase):
    """Run `node --check` on every JS file to guarantee zero syntax errors."""

    def test_all_js_files_pass_node_check(self) -> None:
        js_files = sorted(EXT_DIR.glob("*.js"))
        expected = {"background.js", "content.js", "popup.js", "options.js", "text_scanner.js"}
        found = {p.name for p in js_files}
        self.assertTrue(expected.issubset(found), f"Missing expected JS files: {expected - found}")

        for js_file in js_files:
            with self.subTest(file=js_file.name):
                proc = subprocess.run(
                    ["node", "--check", str(js_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Syntax error in {js_file.name}:\n{proc.stderr}",
                )


class TestTextScannerPureLogic(unittest.TestCase):
    """Test pure scanning, sentence extraction, and lookup summarization via Node."""

    def test_english_hover_word_and_sentence_extraction(self) -> None:
        result = _run_node_json(
            """
            const S = require('./browser-extension/text_scanner.js');
            const text = 'Mr. Smith visited. There was their white wooden house with pi=3.14 inside. Next line.';
            const woodenMid = text.indexOf('wooden') + 3; // pointer on 'd'
            const snippet = S.extractHoverSnippet(text, woodenMid, 24);
            const sentence = S.extractSentence(text, woodenMid, woodenMid + 1);
            console.log(JSON.stringify({
              scannableEn: S.containsScannableText(snippet),
              langEn: S.detectTextLanguage(snippet),
              snippet,
              sentence,
            }));
            """
        )
        self.assertTrue(result["scannableEn"])
        self.assertEqual(result["langEn"], "en")
        self.assertTrue(result["snippet"].startswith("wooden"))
        self.assertEqual(
            result["sentence"],
            "There was their white wooden house with pi=3.14 inside.",
        )

    def test_japanese_detection_and_modifiers(self) -> None:
        result = _run_node_json(
            """
            const S = require('./browser-extension/text_scanner.js');
            console.log(JSON.stringify({
              kanji: S.isJapaneseChar('中'),
              hiragana: S.isJapaneseChar('あ'),
              katakana: S.isJapaneseChar('カ'),
              ascii: S.isJapaneseChar('A'),
              containsJp: S.containsJapanese('Hello 中国人 world'),
              noJp: S.containsJapanese('Hello world 123'),
              shiftMatch: S.matchesModifier({ shiftKey: true, altKey: false }, 'shift'),
              shiftMiss: S.matchesModifier({ shiftKey: false, altKey: true }, 'shift'),
              altMatch: S.matchesModifier({ altKey: true }, 'alt'),
              ctrlMatch: S.matchesModifier({ ctrlKey: true }, 'ctrl'),
              alwaysMatch: S.matchesModifier({ shiftKey: false }, 'always'),
              offDisabled: S.matchesModifier({ shiftKey: true, altKey: true }, 'off'),
              noneDisabled: S.matchesModifier({ shiftKey: true }, 'none'),
              urlTrim: S.normalizeBridgeUrl('http://127.0.0.1:18765///'),
              urlBad: S.normalizeBridgeUrl('javascript:alert(1)'),
            }));
            """
        )
        self.assertTrue(result["kanji"])
        self.assertTrue(result["hiragana"])
        self.assertTrue(result["katakana"])
        self.assertFalse(result["ascii"])
        self.assertTrue(result["containsJp"])
        self.assertFalse(result["noJp"])
        self.assertTrue(result["shiftMatch"])
        self.assertFalse(result["shiftMiss"])
        self.assertTrue(result["altMatch"])
        self.assertTrue(result["ctrlMatch"])
        self.assertTrue(result["alwaysMatch"])
        self.assertFalse(result["offDisabled"])
        self.assertFalse(result["noneDisabled"])
        self.assertEqual(result["urlTrim"], "http://127.0.0.1:18765")
        self.assertEqual(result["urlBad"], "http://127.0.0.1:18765")

    def test_sentence_and_hover_snippet_extraction(self) -> None:
        result = _run_node_json(
            """
            const S = require('./browser-extension/text_scanner.js');
            const text1 = '私は中国人です。東京で働いています。';
            const idxChugoku = text1.indexOf('中国人');
            const idxTokyo = text1.indexOf('東京');

            const text2 = '「明日はきっと晴れるでしょう！」と彼女は言った。本当にそうなればいいな。';
            const idxAshita = text2.indexOf('明日');
            const idxHontou = text2.indexOf('本当');

            const text3 = '一行目の文です\\n二行目の新しい単語です。';
            const idxLine2 = text3.indexOf('新しい');

            console.log(JSON.stringify({
              sent1: S.extractSentence(text1, idxChugoku, idxChugoku + 3),
              sent2: S.extractSentence(text1, idxTokyo, idxTokyo + 2),
              snip1: S.extractHoverSnippet(text1, idxChugoku, 24),
              snip2: S.extractHoverSnippet(text1, idxTokyo, 24),
              snipMax: S.extractHoverSnippet(text1, idxChugoku, 3),
              quoteInner: S.extractSentence(text2, idxAshita, idxAshita + 2),
              afterQuote: S.extractSentence(text2, idxHontou, idxHontou + 2),
              multiline: S.extractSentence(text3, idxLine2, idxLine2 + 3),
              pitch0: S.formatPitchLabel(0, 'ちゅうごく'),
              pitch1: S.formatPitchLabel(1, 'いのち'),
              pitchOdaka: S.formatPitchLabel(2, 'はな'),
              pitchNakadaka: S.formatPitchLabel(2, 'たべる'),
            }));
            """
        )
        self.assertEqual(result["sent1"], "私は中国人です。")
        self.assertEqual(result["sent2"], "東京で働いています。")
        self.assertEqual(result["snip1"], "中国人です")
        self.assertEqual(result["snip2"], "東京で働いています")
        self.assertEqual(result["snipMax"], "中国人")
        self.assertEqual(result["quoteInner"], "明日はきっと晴れるでしょう！")
        self.assertEqual(result["afterQuote"], "本当にそうなればいいな。")
        self.assertEqual(result["multiline"], "二行目の新しい単語です。")
        self.assertEqual(result["pitch0"], "[0]")
        self.assertEqual(result["pitch1"], "[1]")
        self.assertEqual(result["pitchOdaka"], "[2]")
        self.assertEqual(result["pitchNakadaka"], "[2]")

    def test_lookup_result_and_capture_payload_contract(self) -> None:
        """Verify compatibility with models.LookupResult.to_dict() and models.CapturePayload."""
        exact_lookup = LookupResult(
            query="食べました",
            suggested_reading="たべる",
            suggested_furigana="食[た]べる",
            exact_entries=[
                TermEntry(
                    expression="食べる",
                    reading="たべる",
                    dictionary="JMdict",
                    glossary_text=["to eat", "to live on"],
                    definition_tags=["v1", "vt"],
                    deinflection_reasons=["polite past"],
                )
            ],
            pitches=[PitchAccentEntry(dictionary="Kanjium", reading="たべる", position=2)],
            frequencies=[FrequencyEntry(dictionary="JPDB", display_value="180", value=180)],
        )

        compound_lookup = LookupResult(
            query="中国人",
            suggested_reading="ちゅうごくじん",
            suggested_furigana="中国[ちゅうごく] 人[じん]",
            is_compound_fallback=True,
            components=[
                CompoundComponent(text="中国", reading="ちゅうごく", furigana="中国[ちゅうごく]", summary="China"),
                CompoundComponent(text="人", reading="じん", furigana="人[じん]", summary="person; -ian"),
            ],
        )

        out = _run_node_json(
            """
            const fs = require('fs');
            const S = require('./browser-extension/text_scanner.js');
            const input = JSON.parse(fs.readFileSync(0, 'utf8'));
            const exactSummary = S.summarizeLookupResult(input.exact, '食べました');
            const compSummary = S.summarizeLookupResult(input.compound, '中国人');
            const wordPayload = S.buildCapturePayload({
              expression: compSummary.expression,
              sentence: '私は中国人です。',
              reading: compSummary.reading,
              definition: compSummary.definition,
              url: 'https://example.com/article',
              title: 'Example Article',
              isSentence: false,
            });
            const sentPayload = S.buildCapturePayload({
              expression: compSummary.expression,
              sentence: '私は中国人です。',
              reading: compSummary.reading,
              definition: compSummary.definition,
              url: 'https://example.com/article',
              title: 'Example Article',
              isSentence: true,
            });
            console.log(JSON.stringify({ exactSummary, compSummary, wordPayload, sentPayload }));
            """,
            env_payload={
                "exact": exact_lookup.to_dict(),
                "compound": compound_lookup.to_dict(),
            },
        )

        self.assertEqual(out["exactSummary"]["expression"], "食べる")
        self.assertEqual(out["exactSummary"]["reading"], "たべる")
        self.assertEqual(out["exactSummary"]["deinflectionReasons"], ["polite past"])
        self.assertIn("to eat", out["exactSummary"]["definition"])

        self.assertEqual(out["compSummary"]["expression"], "中国人")
        self.assertEqual(out["compSummary"]["reading"], "ちゅうごくじん")
        self.assertTrue(out["compSummary"]["isCompoundFallback"])
        self.assertIn("China", out["compSummary"]["definition"])
        self.assertIn("person", out["compSummary"]["definition"])

        # Validate exact CapturePayload field compatibility
        expected_fields = {f.name for f in dataclasses.fields(CapturePayload)}
        self.assertEqual(set(out["wordPayload"].keys()), expected_fields)
        self.assertEqual(set(out["sentPayload"].keys()), expected_fields)

        word_cp = CapturePayload(**out["wordPayload"])
        self.assertEqual(word_cp.expression, "中国人")
        self.assertEqual(word_cp.reading, "ちゅうごくじん")
        self.assertEqual(word_cp.sentence, "私は中国人です。")
        self.assertFalse(word_cp.is_sentence)

        sent_cp = CapturePayload(**out["sentPayload"])
        self.assertEqual(sent_cp.expression, "私は中国人です。")
        self.assertEqual(sent_cp.sentence, "私は中国人です。")
        self.assertTrue(sent_cp.is_sentence)


class TestBridgeHTTPContract(unittest.TestCase):
    """Verify end-to-end JSON HTTP contract with /api/health, /api/lookup, /api/capture."""

    def test_http_contract_with_mock_bridge(self) -> None:
        captured: list[CapturePayload] = []

        class MockBridgeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, data: dict[str, Any]) -> None:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/api/health":
                    self._send_json(200, {"ok": True, "app": "hiroba", "version": "0.1.0"})
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw) if raw else {}

                if self.path == "/api/lookup":
                    text = payload.get("text", "")
                    res = LookupResult(
                        query=text,
                        suggested_reading="ちゅうごくじん",
                        suggested_furigana="中国[ちゅうごく] 人[じん]",
                        is_compound_fallback=True,
                        components=[
                            CompoundComponent(text="中国", reading="ちゅうごく", furigana="中国[ちゅうごく]", summary="China"),
                            CompoundComponent(text="人", reading="じん", furigana="人[じん]", summary="person"),
                        ],
                    )
                    self._send_json(200, res.to_dict())
                    return

                if self.path == "/api/capture":
                    captured.append(CapturePayload(**payload))
                    self._send_json(200, {"ok": True})
                    return

                self._send_json(404, {"ok": False, "error": "not found"})

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockBridgeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            res = _run_node_json(
                f"""
                (async () => {{
                  const S = require('./browser-extension/text_scanner.js');
                  const base = 'http://127.0.0.1:{port}';

                  const health = await (await fetch(base + '/api/health')).json();
                  const lookupData = await (await fetch(base + '/api/lookup', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ text: '中国人', offset: 0 }}),
                  }})).json();

                  const summary = S.summarizeLookupResult(lookupData, '中国人');
                  const payload1 = S.buildCapturePayload({{
                    expression: summary.expression,
                    sentence: '私は中国人です。',
                    reading: summary.reading,
                    definition: summary.definition,
                    url: 'http://localhost/test',
                    title: 'Test Page',
                    isSentence: false,
                  }});
                  const cap1 = await (await fetch(base + '/api/capture', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify(payload1),
                  }})).json();

                  const payload2 = S.buildCapturePayload({{
                    expression: '私は中国人です。',
                    sentence: '私は中国人です。',
                    url: 'http://localhost/test',
                    title: 'Test Page',
                    isSentence: true,
                  }});
                  const cap2 = await (await fetch(base + '/api/capture', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify(payload2),
                  }})).json();

                  console.log(JSON.stringify({{ health, summary, cap1, cap2 }}));
                }})();
                """
            )
            self.assertTrue(res["health"]["ok"])
            self.assertEqual(res["health"]["app"], "hiroba")
            self.assertEqual(res["summary"]["expression"], "中国人")
            self.assertEqual(res["summary"]["reading"], "ちゅうごくじん")
            self.assertTrue(res["cap1"]["ok"])
            self.assertTrue(res["cap2"]["ok"])

            self.assertEqual(len(captured), 2)
            self.assertEqual(captured[0].expression, "中国人")
            self.assertEqual(captured[0].reading, "ちゅうごくじん")
            self.assertFalse(captured[0].is_sentence)
            self.assertEqual(captured[1].expression, "私は中国人です。")
            self.assertTrue(captured[1].is_sentence)
        finally:
            server.shutdown()
            server.server_close()

    def test_live_real_bridge_server_compatibility(self) -> None:
        """Verify end-to-end compatibility directly against hiroba.bridge.BridgeServer."""
        from hiroba.bridge import BridgeServer

        captured: list[CapturePayload] = []

        def fake_lookup(query: str) -> LookupResult:
            return LookupResult(
                query=query,
                suggested_reading="ちゅうごくじん",
                suggested_furigana="中国人[ちゅうごくじん]",
                exact_entries=[
                    TermEntry(
                        expression="中国人",
                        reading="ちゅうごくじん",
                        dictionary="JMdict",
                        glossary_text=["Chinese person"],
                    )
                ],
            )

        bridge = BridgeServer(
            host="127.0.0.1",
            port=0,
            lookup_fn=fake_lookup,
            on_capture=captured.append,
        )
        bridge.start()
        try:
            res = _run_node_json(
                f"""
                (async () => {{
                  const S = require('./browser-extension/text_scanner.js');
                  const base = 'http://127.0.0.1:{bridge.port}';
                  const health = await (await fetch(base + '/api/health')).json();
                  const lookup = await (await fetch(base + '/api/lookup', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ text: '私は中国人です。', offset: 2 }}),
                  }})).json();
                  const summary = S.summarizeLookupResult(lookup, '中国人');
                  const payload = S.buildCapturePayload({{
                    expression: summary.expression,
                    sentence: '私は中国人です。',
                    reading: summary.reading,
                    definition: summary.definition,
                    url: 'https://example.jp/news',
                    title: 'News',
                    isSentence: false,
                  }});
                  const cap = await (await fetch(base + '/api/capture', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify(payload),
                  }})).json();
                  console.log(JSON.stringify({{ health, lookup, summary, cap }}));
                }})();
                """
            )
            self.assertTrue(res["health"]["ok"])
            self.assertEqual(res["lookup"]["query"], "中国人です。")
            self.assertEqual(res["summary"]["expression"], "中国人")
            self.assertTrue(res["cap"]["ok"])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0].expression, "中国人")
            self.assertEqual(captured[0].reading, "ちゅうごくじん")
            self.assertEqual(captured[0].sentence, "私は中国人です。")
        finally:
            bridge.stop()


class TestExtensionBehaviorFixes(unittest.TestCase):
    """Node-backed unit tests for AbortSignal combining, hidePopup, bridgeToken, and shared helpers."""

    def test_default_settings_bridge_token_and_shared_scanner_helpers(self) -> None:
        out = _run_node_json(
            """
            const S = require('./browser-extension/text_scanner.js');
            const bg = require('./browser-extension/background.js');

            const glossaryClean = S.extractEntryGlossaryLines(
              { clean_lines: [' line1 ', '', 'line2', 'line3'], summary: 'fallback' },
              'test',
              2
            );
            const glossarySummary = S.extractEntryGlossaryLines(
              { summary: 'first\\n\\n second \\nthird' },
              'test',
              2
            );
            const glossaryRaw = S.extractEntryGlossaryLines(
              {
                expression: 'pretend',
                glossary_text: ['pretend', 'verb', '/prɪˈtend/', 'word family: X', 'to behave as if true', 'to claim'],
              },
              'pretend',
              4
            );
            const pitchBadges = S.collectPitchBadges(
              [
                { position: 0, dictionary: 'Kanjium' },
                { position: 0, dictionary: 'NHK' },
                { position: 2, dictionary: 'NHK' },
                { position: 4, dictionary: 'Shinmeikai' },
              ],
              2
            );
            const freqBadges = S.collectFrequencyBadges(
              [
                { dictionary: 'JPDB', display_value: '180', value: 180 },
                { dictionary: 'JPDB', display_value: '180', value: 180 },
                { dictionary: 'BCCWJ', value: 420 },
                { dictionary: 'Innocent', display_value: '99' },
              ],
              2
            );

            const headersWithTok = bg.buildBridgeHeaders({ bridgeToken: '  my-secret  ' }, { 'Content-Type': 'application/json' });
            const headersBlank = bg.buildBridgeHeaders({ bridgeToken: '   ' }, { 'Content-Type': 'application/json' });

            console.log(JSON.stringify({
              scannerDefaultToken: S.DEFAULT_SETTINGS.bridgeToken,
              sameDefaults: bg.DEFAULT_SETTINGS === S.DEFAULT_SETTINGS,
              sameNormalize: bg.normalizeBridgeUrl === S.normalizeBridgeUrl,
              sameParseSiteRules: bg.parseSiteRules === S.parseSiteRules,
              pitchSingleArg: S.formatPitchLabel(0),
              glossaryClean,
              glossarySummary,
              glossaryRaw,
              pitchBadges,
              freqBadges,
              headersWithTok,
              headersBlank,
            }));
            """
        )
        self.assertEqual(out["scannerDefaultToken"], "")
        self.assertTrue(out["sameDefaults"])
        self.assertTrue(out["sameNormalize"])
        self.assertTrue(out["sameParseSiteRules"])
        self.assertEqual(out["pitchSingleArg"], "[0]")
        self.assertEqual(out["glossaryClean"], ["line1", "line2"])
        self.assertEqual(out["glossarySummary"], ["first", "second"])
        self.assertEqual(out["glossaryRaw"], ["to behave as if true", "to claim"])
        self.assertEqual(
            out["pitchBadges"],
            [
                {"label": "[0]", "dictionary": "Kanjium"},
                {"label": "[2]", "dictionary": "NHK"},
            ],
        )
        self.assertEqual(
            out["freqBadges"],
            [
                {"label": "JPDB: 180", "dictionary": "JPDB"},
                {"label": "BCCWJ: 420", "dictionary": "BCCWJ"},
            ],
        )
        self.assertEqual(out["headersWithTok"]["X-Hiroba-Token"], "my-secret")
        self.assertNotIn("X-Hiroba-Token", out["headersBlank"])

        options_html = (EXT_DIR / "options.html").read_text(encoding="utf-8")
        options_js = (EXT_DIR / "options.js").read_text(encoding="utf-8")
        self.assertIn('id="bridge-token"', options_html)
        self.assertIn("bridgeToken", options_js)

    def test_fetch_with_timeout_caller_signal_cancellation_and_timeout(self) -> None:
        out = _run_node_json(
            """
            (async () => {
              const bg = require('./browser-extension/background.js');

              function makeHangingFetch(onStart) {
                return (_url, opts) =>
                  new Promise((_resolve, reject) => {
                    const sig = opts && opts.signal;
                    if (onStart) onStart(sig);
                    const fail = () => {
                      const err = new Error('Aborted');
                      err.name = 'AbortError';
                      reject(err);
                    };
                    if (sig && sig.aborted) {
                      fail();
                      return;
                    }
                    if (sig) sig.addEventListener('abort', fail, { once: true });
                  });
              }

              // 1) Pre-aborted caller signal short-circuits before fetch
              let calledPreAborted = false;
              globalThis.fetch = () => {
                calledPreAborted = true;
                return Promise.resolve();
              };
              const preCtrl = new AbortController();
              preCtrl.abort();
              const preRes = await bg.fetchWithTimeout('http://127.0.0.1:18765/api/lookup', { signal: preCtrl.signal }, 5000);

              // 2) Caller aborts in-flight (using AbortSignal.any when available)
              let receivedSignalAny = null;
              globalThis.fetch = makeHangingFetch((sig) => {
                receivedSignalAny = sig;
              });
              const ctrlAny = new AbortController();
              const pAny = bg.fetchWithTimeout('http://127.0.0.1:18765/api/lookup', { signal: ctrlAny.signal }, 5000);
              ctrlAny.abort();
              const resAny = await pAny;

              // 3) Caller aborts in-flight using fallback listener (without AbortSignal.any)
              const origAny = AbortSignal.any;
              AbortSignal.any = undefined;
              let receivedSignalFallback = null;
              let resFallback = null;
              try {
                globalThis.fetch = makeHangingFetch((sig) => {
                  receivedSignalFallback = sig;
                });
                const ctrlFallback = new AbortController();
                const pFallback = bg.fetchWithTimeout('http://127.0.0.1:18765/api/lookup', { signal: ctrlFallback.signal }, 5000);
                ctrlFallback.abort();
                resFallback = await pFallback;
              } finally {
                AbortSignal.any = origAny;
              }

              // 4) Real timeout without caller abort reports offline timeout
              globalThis.fetch = makeHangingFetch();
              const ctrlTimeout = new AbortController();
              const resTimeout = await bg.fetchWithTimeout('http://127.0.0.1:18765/api/lookup', { signal: ctrlTimeout.signal }, 25);

              // 5) Rapid callLookup on same tabKey cancels first request without fake offline error
              let callIdx = 0;
              globalThis.fetch = (_url, opts) => {
                const idx = ++callIdx;
                if (idx === 1) {
                  return makeHangingFetch()(_url, opts);
                }
                return Promise.resolve({
                  ok: true,
                  status: 200,
                  text: async () => JSON.stringify({ query: '猫', exact_entries: [] }),
                });
              };
              const firstLookup = bg.callLookup('犬', 0, 'prefix', '', 42);
              await new Promise((r) => setTimeout(r, 5));
              const secondLookup = bg.callLookup('猫', 0, 'prefix', '', 42);
              const [r1, r2] = await Promise.all([firstLookup, secondLookup]);

              console.log(JSON.stringify({
                calledPreAborted,
                preRes,
                anySignalAborted: Boolean(receivedSignalAny && receivedSignalAny.aborted),
                resAny,
                fallbackSignalAborted: Boolean(receivedSignalFallback && receivedSignalFallback.aborted),
                resFallback,
                resTimeout,
                r1,
                r2,
              }));
            })();
            """
        )
        self.assertFalse(out["calledPreAborted"])
        self.assertTrue(out["preRes"]["aborted"])
        self.assertFalse(out["preRes"]["offline"])

        self.assertTrue(out["anySignalAborted"])
        self.assertTrue(out["resAny"]["aborted"])
        self.assertFalse(out["resAny"]["offline"])
        self.assertNotIn("连接超时", out["resAny"]["error"])

        self.assertTrue(out["fallbackSignalAborted"])
        self.assertTrue(out["resFallback"]["aborted"])
        self.assertFalse(out["resFallback"]["offline"])
        self.assertNotIn("连接超时", out["resFallback"]["error"])

        self.assertFalse(out["resTimeout"]["ok"])
        self.assertTrue(out["resTimeout"]["offline"])
        self.assertFalse(out["resTimeout"]["aborted"])
        self.assertIn("连接超时", out["resTimeout"]["error"])

        self.assertTrue(out["r1"]["aborted"])
        self.assertFalse(out["r1"]["offline"])
        self.assertTrue(out["r2"]["ok"])
        self.assertEqual(out["r2"]["data"]["query"], "猫")

    def test_content_hide_popup_non_resurrection_alt_l_and_storage_area(self) -> None:
        out = _run_node_json(
            """
            (async () => {
              const fs = require('fs');
              const vm = require('vm');
              const Scanner = require('./browser-extension/text_scanner.js');
              const contentSrc = fs.readFileSync('./browser-extension/content.js', 'utf8');

              class FakeClassList {
                constructor() { this._set = new Set(); }
                add(...cls) { for (const c of cls) this._set.add(c); }
                remove(...cls) { for (const c of cls) this._set.delete(c); }
                contains(c) { return this._set.has(c); }
              }

              class FakeElement {
                constructor(tag) {
                  this.tagName = String(tag || 'DIV').toUpperCase();
                  this.nodeType = 1;
                  this.children = [];
                  this.parentElement = null;
                  this.style = {};
                  this.classList = new FakeClassList();
                  this.listeners = new Map();
                  this.id = '';
                  this.title = '';
                  this._textContent = '';
                  this._className = '';
                  this.shadowRoot = null;
                }
                get className() { return this._className; }
                set className(v) {
                  this._className = String(v || '');
                  this.classList = new FakeClassList();
                  for (const part of this._className.split(/\\s+/).filter(Boolean)) {
                    this.classList.add(part);
                  }
                }
                get textContent() { return this._textContent; }
                set textContent(v) {
                  this._textContent = String(v || '');
                  if (this._textContent === '') this.children = [];
                }
                get childElementCount() { return this.children.length; }
                appendChild(child) {
                  child.parentElement = this;
                  this.children.push(child);
                  return child;
                }
                contains(node) {
                  if (node === this) return true;
                  return this.children.some((c) => c === node || (c.contains && c.contains(node)));
                }
                attachShadow() {
                  this.shadowRoot = new FakeElement('SHADOW-ROOT');
                  return this.shadowRoot;
                }
                addEventListener(type, fn) {
                  if (!this.listeners.has(type)) this.listeners.set(type, []);
                  this.listeners.get(type).push(fn);
                }
                getBoundingClientRect() {
                  return { left: 20, top: 20, right: 120, bottom: 40, width: 100, height: 20 };
                }
              }

              const docListeners = new Map();
              const winListeners = new Map();
              const storageListeners = [];
              const capturedPayloads = [];
              let pendingLookupResolve = null;

              const bodyEl = new FakeElement('BODY');
              const pEl = new FakeElement('P');
              const textNode = {
                nodeType: 3,
                nodeValue: '私は中国人です。',
                parentElement: pEl,
              };
              pEl.children.push(textNode);
              bodyEl.appendChild(pEl);
              const docEl = new FakeElement('HTML');
              docEl.appendChild(bodyEl);

              const documentMock = {
                documentElement: docEl,
                body: bodyEl,
                title: 'Test Page',
                activeElement: null,
                createElement: (tag) => new FakeElement(tag),
                createRange: () => ({
                  setStart() {},
                  setEnd() {},
                  getClientRects: () => [{ left: 0, right: 200, top: 0, bottom: 200 }],
                  getBoundingClientRect: () => ({ left: 20, top: 20, right: 80, bottom: 40, width: 60, height: 20 }),
                }),
                createTreeWalker: () => ({
                  currentNode: textNode,
                  previousNode: () => null,
                  nextNode: () => null,
                }),
                caretPositionFromPoint: () => ({ offsetNode: textNode, offset: 2 }),
                addEventListener: (type, fn) => {
                  if (!docListeners.has(type)) docListeners.set(type, []);
                  docListeners.get(type).push(fn);
                },
              };

              const windowMock = {
                location: { href: 'https://example.com/article' },
                innerWidth: 1280,
                innerHeight: 800,
                addEventListener: (type, fn) => {
                  if (!winListeners.has(type)) winListeners.set(type, []);
                  winListeners.get(type).push(fn);
                },
                getSelection: () => ({
                  isCollapsed: false,
                  rangeCount: 1,
                  toString: () => '中国人',
                  getRangeAt: () => ({
                    commonAncestorContainer: pEl,
                    startContainer: textNode,
                    startOffset: 2,
                    endContainer: textNode,
                    endOffset: 5,
                    getBoundingClientRect: () => ({ left: 20, top: 20, right: 80, bottom: 40, width: 60, height: 20 }),
                  }),
                }),
              };

              const chromeMock = {
                storage: {
                  sync: {},
                  local: {},
                  onChanged: { addListener: (fn) => storageListeners.push(fn) },
                },
                runtime: {
                  lastError: null,
                  onMessage: { addListener: () => {} },
                  sendMessage: (msg, cb) => {
                    if (msg.type === 'LAPIS_GET_SETTINGS') {
                      cb({ ok: true, data: { ...Scanner.DEFAULT_SETTINGS }, storageArea: 'sync' });
                      return;
                    }
                    if (msg.type === 'LAPIS_LOOKUP') {
                      pendingLookupResolve = cb;
                      return;
                    }
                    if (msg.type === 'LAPIS_CAPTURE') {
                      capturedPayloads.push(msg.payload);
                      cb({ ok: true });
                      return;
                    }
                    cb({ ok: true });
                  },
                },
              };

              const timers = new Map();
              let nextTimerId = 1;
              const setTimeoutMock = (fn, _ms) => {
                const id = nextTimerId++;
                timers.set(id, fn);
                return id;
              };
              const clearTimeoutMock = (id) => {
                timers.delete(id);
              };

              const sandbox = {
                globalThis: null,
                window: windowMock,
                document: documentMock,
                chrome: chromeMock,
                Node: { TEXT_NODE: 3 },
                NodeFilter: { SHOW_TEXT: 4, FILTER_ACCEPT: 1, FILTER_REJECT: 2 },
                LapisTextScanner: Scanner,
                setTimeout: setTimeoutMock,
                clearTimeout: clearTimeoutMock,
                URL,
                Set,
                Map,
                Promise,
                console,
              };
              sandbox.globalThis = sandbox;
              vm.runInNewContext(contentSrc, sandbox);
              await new Promise((r) => setImmediate(r));

              const dispatchDoc = (type, evt) => {
                for (const fn of docListeners.get(type) || []) fn(evt);
              };

              // 1) Schedule hover debounce timer, then dismiss via Escape -> timer must be cleared
              dispatchDoc('mousemove', { clientX: 50, clientY: 50, shiftKey: true, target: pEl });
              const pendingTimersBeforeEsc = timers.size;
              dispatchDoc('keydown', { key: 'Escape', repeat: false });
              const pendingTimersAfterEsc = timers.size;

              // 2) Start an in-flight lookup (Shift keydown at lastMouse), dismiss via Escape,
              //    then resolve stale lookup -> popup must NOT resurrect.
              dispatchDoc('keydown', { key: 'Shift', repeat: false });
              const hostEl = docEl.children.find((c) => c.id === 'hiroba-root');
              const popupEl = hostEl.shadowRoot.children.find((c) => c.className.includes('lm-card'));
              const visibleWhileLoading = popupEl.classList.contains('lm-visible');
              dispatchDoc('keydown', { key: 'Escape', repeat: false });
              const visibleAfterEsc = popupEl.classList.contains('lm-visible');

              // Resolve stale in-flight lookup response after popup was dismissed
              pendingLookupResolve({
                ok: true,
                data: {
                  query: '中国人',
                  suggested_reading: 'ちゅうごくじん',
                  exact_entries: [{ expression: '中国人', reading: 'ちゅうごくじん', dictionary: 'JMdict', glossary_text: ['Chinese person'] }],
                },
              });
              await new Promise((r) => setImmediate(r));
              const visibleAfterStaleResolve = popupEl.classList.contains('lm-visible');

              // 3) Alt+L shortcut with context sentence sends card_type: 'word_and_sentence'
              dispatchDoc('keydown', {
                key: 'l',
                altKey: true,
                ctrlKey: false,
                metaKey: false,
                repeat: false,
                preventDefault() {},
              });
              await new Promise((r) => setImmediate(r));

              // 4) storage.onChanged from non-matching area ('local' or 'session') must NOT disable sync-backed extension
              for (const fn of storageListeners) {
                fn({ enabled: { newValue: false } }, 'session');
                fn({ enabled: { newValue: false } }, 'local');
              }
              dispatchDoc('keydown', {
                key: 'l',
                altKey: true,
                ctrlKey: false,
                metaKey: false,
                repeat: false,
                preventDefault() {},
              });
              await new Promise((r) => setImmediate(r));

              // Matching 'sync' area disabling extension blocks subsequent Alt+L
              for (const fn of storageListeners) {
                fn({ enabled: { newValue: false } }, 'sync');
              }
              dispatchDoc('keydown', {
                key: 'l',
                altKey: true,
                ctrlKey: false,
                metaKey: false,
                repeat: false,
                preventDefault() {},
              });
              await new Promise((r) => setImmediate(r));

              console.log(JSON.stringify({
                pendingTimersBeforeEsc,
                pendingTimersAfterEsc,
                visibleWhileLoading,
                visibleAfterEsc,
                visibleAfterStaleResolve,
                captureCount: capturedPayloads.length,
                firstCapture: capturedPayloads[0] || null,
              }));
            })();
            """
        )
        self.assertEqual(out["pendingTimersBeforeEsc"], 1)
        self.assertEqual(out["pendingTimersAfterEsc"], 0)
        self.assertTrue(out["visibleWhileLoading"])
        self.assertFalse(out["visibleAfterEsc"])
        self.assertFalse(out["visibleAfterStaleResolve"])
        self.assertEqual(out["captureCount"], 2)
        self.assertEqual(out["firstCapture"]["card_type"], "word_and_sentence")
        self.assertEqual(out["firstCapture"]["expression"], "中国人")
        self.assertEqual(out["firstCapture"]["sentence"], "私は中国人です。")

    def test_english_anki_template_markdown_matches_python_constants(self) -> None:
        from hiroba.anki.templates import (
            HIROBA_ENGLISH_BACK_HTML,
            HIROBA_ENGLISH_CSS,
            HIROBA_ENGLISH_FRONT_HTML,
        )

        md_path = REPO_ROOT / "templates" / "hiroba_english_anki_template.md"
        md_text = md_path.read_text(encoding="utf-8")
        html_blocks = re.findall(r"```html\n(.*?)\n```", md_text, flags=re.DOTALL)
        css_blocks = re.findall(r"```css\n(.*?)\n```", md_text, flags=re.DOTALL)
        self.assertEqual(len(html_blocks), 2)
        self.assertEqual(len(css_blocks), 1)
        self.assertEqual(html_blocks[0].strip(), HIROBA_ENGLISH_FRONT_HTML.strip())
        self.assertEqual(html_blocks[1].strip(), HIROBA_ENGLISH_BACK_HTML.strip())
        self.assertEqual(css_blocks[0].strip(), HIROBA_ENGLISH_CSS.strip())


if __name__ == "__main__":
    unittest.main()
