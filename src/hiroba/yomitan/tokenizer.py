"""Independent Japanese morphological tokenizer (SudachiPy / fugashi / system MeCab).

Decouples Japanese word segmentation and context-aware kana reading generation
from user-imported Yomitan/MDX definition dictionaries, while gracefully falling
back when no morphological analyzer is installed.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import Any, Callable

from hiroba.yomitan.furigana import has_kanji, is_kana, katakana_to_hiragana

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MorphToken:
    """One morphological token produced by MeCab / Sudachi / fugashi."""

    surface: str
    base_form: str
    reading: str  # Hiragana reading (empty if unavailable)
    pos: str = ""
    pos_detail: str = ""


def _clean_reading(raw: str, surface: str) -> str:
    """Normalize katakana reading from MeCab/Sudachi into hiragana."""
    val = (raw or "").strip()
    if not val or val == "*":
        return katakana_to_hiragana(surface) if is_kana(surface) else ""
    return katakana_to_hiragana(val)


def parse_mecab_output(output: str) -> list[MorphToken]:
    """Parse standard MeCab tabular output across IPADIC, UniDic, and JUMANDIC layouts."""
    tokens: list[MorphToken] = []
    for raw_line in output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line or line == "EOS":
            continue
        if "\t" not in line:
            continue
        surface, feat_str = line.split("\t", 1)
        if not surface:
            continue
        fields = feat_str.split(",")
        n = len(fields)
        pos = fields[0] if n >= 1 else ""
        pos_detail = fields[1] if n >= 2 else ""

        base_form = surface
        raw_reading = ""

        if n >= 17:
            # UniDic layout:
            # 0..3: pos1..4, 4: cType, 5: cForm, 6: lForm(katakana lemma reading),
            # 7: lemma, 8: orth, 9: pron(katakana surface pronunciation), ...
            lemma = fields[7].strip() if fields[7] and fields[7] != "*" else ""
            if lemma:
                # UniDic lemmas may have "-reading" suffix, e.g. "中国-ちゅうごく" or "食べる"
                base_form = lemma.split("-", 1)[0]
            # Prefer surface reading/pron when available; lForm is lemma reading
            cand_pron = fields[9].strip() if n > 9 and fields[9] not in ("", "*") else ""
            cand_lform = fields[6].strip() if fields[6] not in ("", "*") else ""
            # UniDic pron uses long vowel marks (チューゴク); lForm or surface kana is often cleaner
            if surface == base_form and cand_lform and is_kana(cand_lform):
                raw_reading = cand_lform
            elif cand_pron and is_kana(cand_pron):
                raw_reading = cand_pron
            elif cand_lform and is_kana(cand_lform):
                raw_reading = cand_lform
        elif n >= 8:
            # IPADIC layout (9 columns):
            # 0: pos, 1..3: subpos, 4: cType, 5: cForm, 6: base_form, 7: reading, 8: pron
            if fields[6] and fields[6] != "*":
                base_form = fields[6].strip()
            if fields[7] and fields[7] != "*":
                raw_reading = fields[7].strip()
            elif n >= 9 and fields[8] and fields[8] != "*":
                raw_reading = fields[8].strip()
        elif n >= 6:
            # JUMANDIC layout (7 columns):
            # 0: pos, 1: subpos, 2: cType, 3: cForm, 4: base_form, 5: reading, 6: rep
            if fields[4] and fields[4] != "*":
                base_form = fields[4].strip()
            if fields[5] and fields[5] != "*":
                raw_reading = fields[5].strip()

        reading = _clean_reading(raw_reading, surface)
        tokens.append(
            MorphToken(
                surface=surface,
                base_form=base_form or surface,
                reading=reading,
                pos=pos,
                pos_detail=pos_detail,
            )
        )
    return tokens


class MorphTokenizer:
    """Unified Japanese morphological analyzer backed by SudachiPy, fugashi, or MeCab CLI."""

    def __init__(
        self,
        *,
        mecab_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        backend_override: str | None = None,
    ) -> None:
        self._run = mecab_runner or subprocess.run
        self._which = which_fn or shutil.which
        self._sudachi: Any = None
        self._sudachi_mode: Any = None
        self._fugashi: Any = None
        self._fugashi_lock = threading.Lock()
        self._mecab_bin: str | None = None
        self.backend_name: str = "none"
        self.detail: str = ""
        self._init_backend(backend_override)

    @property
    def is_available(self) -> bool:
        return self.backend_name != "none"

    def _init_backend(self, override: str | None) -> None:
        order = [override] if override else ["sudachipy", "fugashi", "mecab"]
        for cand in order:
            if cand == "sudachipy" and self._try_init_sudachi():
                return
            if cand == "fugashi" and self._try_init_fugashi():
                return
            if cand == "mecab" and self._try_init_mecab():
                return
        self.backend_name = "none"
        self.detail = (
            "未安装外部形态素引擎（当前使用词典 DP 回退）。"
            "推荐安装: sudo dnf install mecab mecab-ipadic"
        )

    def _try_init_sudachi(self) -> bool:
        try:
            from sudachipy import dictionary as sudachi_dict  # type: ignore[import-not-found]
            from sudachipy import tokenizer as sudachi_tok  # type: ignore[import-not-found]

            self._sudachi = sudachi_dict.Dictionary().create()
            self._sudachi_mode = sudachi_tok.Tokenizer.SplitMode.B
            self.backend_name = "sudachipy"
            self.detail = "SudachiPy 已就绪（高精度日语形态素分词与读音）"
            return True
        except Exception:
            return False

    def _try_init_fugashi(self) -> bool:
        try:
            import fugashi  # type: ignore[import-not-found]

            self._fugashi = fugashi.Tagger()
            self.backend_name = "fugashi"
            self.detail = "fugashi (MeCab + UniDic) 已就绪"
            return True
        except Exception:
            return False

    def _try_init_mecab(self) -> bool:
        mecab_bin = self._which("mecab")
        if not mecab_bin:
            return False
        # Verify MeCab actually has a working system dictionary (e.g., mecab-ipadic)
        try:
            probe = self._run(
                [mecab_bin],
                input="テスト\n",
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if probe.returncode != 0 or "EOS" not in (probe.stdout or ""):
                return False
        except Exception:
            return False

        self._mecab_bin = mecab_bin
        self.backend_name = "mecab"
        self.detail = f"MeCab 已就绪 ({mecab_bin})，与导入词典联合分词注音"
        return True

    def tokenize(self, text: str) -> list[MorphToken]:
        """Segment Japanese text into MorphTokens with base forms and hiragana readings."""
        cleaned = (text or "").strip()
        if not cleaned or not self.is_available:
            return []

        if self.backend_name == "sudachipy" and self._sudachi is not None:
            return self._tokenize_sudachi(cleaned)
        if self.backend_name == "fugashi" and self._fugashi is not None:
            return self._tokenize_fugashi(cleaned)
        if self.backend_name == "mecab" and self._mecab_bin:
            return self._tokenize_mecab(cleaned)
        return []

    def _tokenize_sudachi(self, text: str) -> list[MorphToken]:
        tokens: list[MorphToken] = []
        for m in self._sudachi.tokenize(text, self._sudachi_mode):
            surface = m.surface()
            if not surface:
                continue
            pos_tuple = m.part_of_speech()
            pos = pos_tuple[0] if pos_tuple else ""
            pos_detail = pos_tuple[1] if len(pos_tuple) > 1 else ""
            base = m.dictionary_form() or surface
            reading = _clean_reading(m.reading_form(), surface)
            tokens.append(
                MorphToken(
                    surface=surface,
                    base_form=base,
                    reading=reading,
                    pos=pos,
                    pos_detail=pos_detail,
                )
            )
        return tokens

    def _tokenize_fugashi(self, text: str) -> list[MorphToken]:
        tokens: list[MorphToken] = []
        with self._fugashi_lock:
            words = list(self._fugashi(text))
        for word in words:
            surface = str(word.surface)
            if not surface:
                continue
            feat = word.feature
            pos = getattr(feat, "pos1", "") or ""
            pos_detail = getattr(feat, "pos2", "") or ""
            lemma = getattr(feat, "lemma", None) or surface
            base = str(lemma).split("-", 1)[0]
            raw_read = getattr(feat, "kana", None) or getattr(feat, "pron", None) or ""
            reading = _clean_reading(str(raw_read), surface)
            tokens.append(
                MorphToken(
                    surface=surface,
                    base_form=base,
                    reading=reading,
                    pos=str(pos),
                    pos_detail=str(pos_detail),
                )
            )
        return tokens

    def _tokenize_mecab(self, text: str) -> list[MorphToken]:
        assert self._mecab_bin is not None
        try:
            proc = self._run(
                [self._mecab_bin],
                input=text + "\n",
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[形态素:mecab] 调用失败: %s", exc)
            return []
        if proc.returncode != 0:
            logger.warning("[形态素:mecab] 退出码 %s: %s", proc.returncode, (proc.stderr or "").strip())
            return []
        return parse_mecab_output(proc.stdout or "")


def detect_tokenizer_status() -> dict[str, Any]:
    """Probe available Japanese morphological analyzer for Settings UI."""
    tok = MorphTokenizer()
    return {
        "backend": tok.backend_name,
        "available": tok.is_available,
        "name": (
            f"形态素引擎: {tok.backend_name}"
            if tok.is_available
            else "形态素引擎: 未安装 (MeCab / Sudachi)"
        ),
        "detail": tok.detail,
    }


def token_needs_reading(token: MorphToken) -> bool:
    """Return True if token contains kanji and has a usable kana reading."""
    return has_kanji(token.surface) and bool(token.reading) and not has_kanji(token.reading)
