"""OpenAI-compatible LLM client for Japanese expression analysis and Vision OCR."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import io
import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests
from PIL import Image

from hiroba.config import AppConfig
from hiroba.models import LLMAnalysisResult
from hiroba.net import PooledHttpClient, is_local_url as _is_local_url

logger = logging.getLogger(__name__)


def _parse_retry_after(headers: Any) -> float | None:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date) into positive seconds."""
    if not headers or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        secs = float(text)
        return secs if secs > 0 else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return delta if delta > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _sanitize_for_log(obj: Any) -> Any:
    """Replace huge base64 data URIs with compact placeholders for readable INFO logs."""
    if isinstance(obj, str):
        if obj.startswith("data:image/") and ";base64," in obj:
            prefix, b64 = obj.split(";base64,", 1)
            return f"{prefix};base64,<{len(b64)} chars omitted>"
        return obj
    if isinstance(obj, list):
        return [_sanitize_for_log(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_for_log(v) for k, v in obj.items()}
    return obj


class LLMError(Exception):
    """Raised when an LLM API call fails or returns an unusable response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


_THINK_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```(?:json|text|markdown)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

_MAX_IMAGE_EDGE = 2048
_PITCH_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)


def _is_non_retryable_llm_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and 400 <= status_code < 500 and status_code not in (408, 429):
        return True
    msg = str(exc).lower()
    return any(
        kw in msg
        for kw in (
            "api key is required",
            "base url is not configured",
            "model name is not configured",
            "empty expression",
            "http 400",
            "http 401",
            "http 403",
            "http 404",
            "http 422",
        )
    )


def _supports_thinking_toggle(base_url: str, model: str) -> bool:
    """Return True when the endpoint accepts DeepSeek's ``thinking`` control field.

    DeepSeek's official API accepts ``{"thinking": {"type": "disabled"}}``;
    third-party proxies (OpenRouter/Ollama/etc.) serving DeepSeek models may reject
    that non-standard field with HTTP 400, so match strictly on DeepSeek hosts.
    """
    _ = model
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        host = ""
    return host == "api.deepseek.com" or host.endswith(".deepseek.com")


def _extract_json_dict(raw_text: str) -> dict[str, Any] | None:
    """Robustly extract a JSON object from LLM output (stripping think tags / fences)."""
    cleaned = _THINK_TAG_RE.sub("", raw_text).strip()
    if not cleaned:
        return None

    candidates: list[str] = [cleaned]

    # Prefer fenced blocks if present
    for match in _CODE_FENCE_RE.finditer(cleaned):
        inner = match.group(1).strip()
        if inner:
            candidates.insert(0, inner)

    # Also try slicing from the outermost '{' to '}'
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidates.append(cleaned[start : end + 1])

    for candidate in candidates:
        for attempt in (candidate, _TRAILING_COMMA_RE.sub(r"\1", candidate)):
            try:
                parsed = json.loads(attempt)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue

    return None


def _coerce_str(value: Any) -> str:
    """Safely convert a parsed JSON value into a trimmed string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "\n".join(str(item).strip() for item in value if str(item).strip())
    return str(value).strip()


def _encode_image_to_data_uri(image_path: Path, max_edge: int = _MAX_IMAGE_EDGE) -> str:
    """Load an image, resize down if huge, and return a base64 data URI."""
    if not image_path.is_file():
        raise LLMError(f"Image file not found: {image_path}")

    try:
        with Image.open(image_path) as img:
            width, height = img.size
            needs_resize = max(width, height) > max_edge
            if needs_resize:
                img = img.copy()
                img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)

            buf = io.BytesIO()
            # Keep lossless PNG for crisp Japanese text; convert exotic modes cleanly.
            if img.mode not in {"RGB", "RGBA", "L"}:
                img = img.convert("RGB")
            img.save(buf, format="PNG", optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/png;base64,{encoded}"
    except LLMError:
        raise
    except Exception as exc:
        raise LLMError(f"Failed to read or encode image {image_path}: {exc}") from exc


class LLMClient:
    """OpenAI-compatible Chat & Vision API client."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._http = PooledHttpClient(pool_maxsize=4)

    def _http_post(self, url: str, **kwargs: Any) -> requests.Response:
        return self._http.post(url, **kwargs)

    def close(self) -> None:
        """Close the underlying HTTP session pool (idempotent)."""
        self._http.close()

    def __enter__(self) -> "LLMClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _retry_call(
        self,
        tag: str,
        subject: str,
        fn: Callable[[], Any],
        *,
        sleep_fn: Any = None,
        cancel_event: threading.Event | None = None,
    ) -> Any:
        sleeper = sleep_fn if callable(sleep_fn) else None
        last_exc: Exception | None = None
        for attempt in range(len(_PITCH_RETRY_DELAYS) + 1):
            if cancel_event is not None and cancel_event.is_set():
                raise LLMError("LLM request cancelled.")
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_non_retryable_llm_error(exc) or attempt >= len(_PITCH_RETRY_DELAYS):
                    raise
                base_delay = _PITCH_RETRY_DELAYS[attempt]
                retry_after = getattr(exc, "retry_after", None)
                if isinstance(retry_after, (int, float)) and retry_after > 0:
                    delay = min(float(retry_after), 60.0)
                else:
                    delay = base_delay if sleeper is not None else base_delay * random.uniform(0.85, 1.15)
                logger.warning(
                    "[%s] %r 第 %d 次请求失败 (%s)，%.1fs 后重试 (最多 60s)",
                    tag,
                    subject,
                    attempt + 1,
                    exc,
                    delay,
                )
                if sleeper is not None:
                    sleeper(delay)
                elif cancel_event is not None:
                    if cancel_event.wait(timeout=delay):
                        raise LLMError("LLM request cancelled.") from exc
                else:
                    time.sleep(delay)
        assert last_exc is not None
        raise last_exc

    @property
    def chat_completions_url(self) -> str:
        base = self.config.llm_base_url.strip().rstrip("/")
        if not base:
            raise LLMError("LLM base URL is not configured.")
        if base.endswith("/chat/completions"):
            return base
        return f"{base}/chat/completions"

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        api_key = self.config.llm_api_key.strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        elif not _is_local_url(self.config.llm_base_url):
            raise LLMError(
                "LLM API key is required for non-local endpoints. "
                "Please set llm_api_key in Settings."
            )
        return headers

    def _chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        thinking: bool | None = None,
    ) -> str:
        """Send a chat completion request and return the assistant message content.

        ``thinking`` is only sent when explicitly set: ``False`` disables the
        provider's reasoning pass, ``True`` enables it. ``None`` leaves the
        provider default untouched.
        """
        target_model = (model or self.config.llm_model).strip()
        if not target_model:
            raise LLMError("LLM model name is not configured.")

        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": (
                self.config.llm_temperature if temperature is None else temperature
            ),
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if thinking is not None:
            payload["thinking"] = {"type": "enabled" if thinking else "disabled"}

        url = self.chat_completions_url
        log_payload = json.dumps(_sanitize_for_log(payload), ensure_ascii=False)
        logger.info("[LLM请求] POST %s | payload=%s", url, log_payload)

        t0 = time.monotonic()
        read_timeout = max(1.0, float(self.config.llm_timeout))
        connect_timeout = min(10.0, read_timeout)
        try:
            response = self._http_post(
                url,
                headers=self._build_headers(),
                json=payload,
                timeout=(connect_timeout, read_timeout),
            )
        except requests.RequestException as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            logger.warning("[LLM返回] 请求失败 (%dms): %s", elapsed_ms, exc)
            raise LLMError(f"LLM request failed: {exc}") from exc

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        if response.status_code >= 400:
            detail = response.text.strip()[:300]
            try:
                err_json = response.json()
                if isinstance(err_json, dict) and "error" in err_json:
                    err_obj = err_json["error"]
                    detail = (
                        err_obj.get("message", detail)
                        if isinstance(err_obj, dict)
                        else str(err_obj)
                    )
            except ValueError:
                pass
            logger.warning(
                "[LLM返回] HTTP %d (%dms) | error=%s",
                response.status_code,
                elapsed_ms,
                detail,
            )
            retry_after = (
                _parse_retry_after(getattr(response, "headers", None))
                if response.status_code in (429, 503)
                else None
            )
            raise LLMError(
                f"LLM API error (HTTP {response.status_code}): {detail}",
                status_code=response.status_code,
                retry_after=retry_after,
            )

        try:
            body = response.json()
        except ValueError as exc:
            logger.warning(
                "[LLM返回] HTTP %d (%dms) | 非法 JSON: %s",
                response.status_code,
                elapsed_ms,
                response.text[:300],
            )
            raise LLMError(f"LLM API returned invalid JSON: {exc}") from exc

        choices = body.get("choices") if isinstance(body, dict) else None
        if not choices or not isinstance(choices, list):
            logger.warning("[LLM返回] HTTP %d (%dms) | 异常响应=%r", response.status_code, elapsed_ms, body)
            raise LLMError(f"Unexpected LLM API response structure: {body!r}")

        message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
        content = message.get("content", "")
        if isinstance(content, list):
            # Some providers return a list of text segments
            parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            content = "\n".join(parts)

        text = str(content or "").strip()
        finish_reason = choices[0].get("finish_reason") if isinstance(choices[0], dict) else None
        reasoning = str(message.get("reasoning_content") or "").strip() if isinstance(message, dict) else ""
        usage = body.get("usage") if isinstance(body, dict) else None
        usage_str = ""
        if isinstance(usage, dict) and usage.get("total_tokens") is not None:
            usage_str = f", tokens={usage['total_tokens']}"
        reason_str = f", finish={finish_reason}" if finish_reason and finish_reason != "stop" else ""
        logger.info(
            "[LLM返回] HTTP %d (%dms%s%s) | content=%s",
            response.status_code,
            elapsed_ms,
            usage_str,
            reason_str,
            text if text else (f"<empty; reasoning_len={len(reasoning)}>" if reasoning else "<empty>"),
        )
        if not text:
            if finish_reason == "length" and reasoning:
                raise LLMError("LLM API hit max_tokens during reasoning before producing final content.")
            raise LLMError("LLM API returned an empty response.")
        return text

    def analyze_expression(
        self,
        expression: str,
        sentence: str = "",
        reading_hint: str = "",
        is_sentence: bool = False,
        language: str = "auto",
    ) -> LLMAnalysisResult:
        """Analyze a Japanese or English word, phrase, or sentence and return structured fields."""
        expr = expression.strip()
        if not expr:
            raise LLMError("Cannot analyze an empty expression.")

        from hiroba.language import detect_language

        eff_lang = language if language in ("ja", "en") else detect_language(expr or sentence)
        target_lang = self.config.llm_target_lang.strip() or "简体中文"

        if eff_lang == "en":
            system_prompt = (
                "You are an expert English lexicographer and language tutor helping build Anki flashcards. "
                "Respond with ONLY a single valid JSON object (no markdown fences, no commentary) "
                "containing these exact string keys:\n"
                '- "reading": IPA phonetic transcription (e.g. "UK /ɪˈfem.ər.əl/ · US /ɪˈfem.ɚ.əl/"), '
                "or empty string for full sentences\n"
                '- "part_of_speech": concise part of speech (e.g. "adj.", "n.", "v.", "phrasal verb", "idiom")\n'
                f'- "main_definition": concise, natural meaning in {target_lang} (with brief core English gloss if helpful)\n'
                f'- "glossary_html": clean HTML (using <div>, <ul>, <li>, <b>, <br>) giving '
                f"a structured explanation in {target_lang} including common collocations, synonyms/nuances, "
                "and 1-2 short example sentences\n"
                f'- "sentence_translation": natural translation of the context sentence in {target_lang} '
                '(empty string if no sentence provided)\n'
                '- "furigana": ""\n'
                '- "sentence_furigana": ""\n'
                '- "pitch_hint": ""\n'
                f'- "notes": brief memory tip, register (formal/informal), or etymology in {target_lang} (may be empty)\n'
            )
            mode_desc = "English sentence" if is_sentence else "English word, phrasal verb, or idiom"
        else:
            system_prompt = (
                "You are an expert Japanese linguistics assistant helping build Anki Lapis flashcards. "
                "Respond with ONLY a single valid JSON object (no markdown fences, no commentary) "
                "containing these exact string keys:\n"
                '- "reading": pure hiragana reading of the expression\n'
                '- "furigana": Anki Japanese furigana syntax with brackets on kanji only, '
                'e.g. "中国人[ちゅうごくじん]", "食[た]べる", "日本語[にほんご]を 勉強[べんきょう]する"\n'
                f'- "main_definition": concise, natural meaning in {target_lang}\n'
                f'- "glossary_html": clean HTML (using <div>, <ul>, <li>, <b>, <br>) giving '
                f"a structured explanation in {target_lang} including compound word breakdown, "
                "grammar/usage notes, and nuances\n"
                f'- "sentence_translation": natural translation of the context sentence in {target_lang} '
                '(empty string if no sentence provided)\n'
                '- "sentence_furigana": Anki furigana bracket syntax for the context sentence '
                '(empty string if no sentence provided)\n'
                '- "pitch_hint": Tokyo standard Japanese (共通語 / NHK日本語発音アクセント新辞典) pitch accent '
                'downstep number ONLY (e.g. "0", "1", "4", or "0, 2"), without category words, or "" if uncertain.\n'
                "  * N is the LAST HIGH mora right BEFORE the pitch drops (下がり目の直前の拍), NOT the first low mora (0 = no drop).\n"
                "  * When counting moras (拍), strictly follow standard Japanese mora rules: "
                "促音 (っ / ッ), 長音 (ー), and 撥音 (ん / ン) each count as 1 independent mora; "
                "拗音 / small kana (ゃ ゅ ょ ぁ ぃ ぅ ぇ ぉ ゎ / ャ ュ ョ ァ ィ ゥ ェ ォ ヮ) merge with the preceding kana into 1 mora.\n"
                '  * Example: 中国人 (1:ちゅ 2:う 3:ご 4:く 5:じ 6:ん, L-H-H-H-L-L, last HIGH is 4:く) -> "4".\n'
                f'- "notes": brief memory tip or nuance in {target_lang} (may be empty)\n'
            )
            mode_desc = "full Japanese sentence" if is_sentence else "Japanese word or compound expression"

        user_lines = [
            f"Analyze the following {mode_desc}:",
            f"Expression: {expr}",
        ]
        if reading_hint.strip():
            user_lines.append(f"Reading hint: {reading_hint.strip()}")
            if eff_lang == "ja":
                from hiroba.yomitan.furigana import split_kana_moras

                moras = split_kana_moras(reading_hint.strip())
                if moras:
                    numbered = " ".join(f"{i}:{m}" for i, m in enumerate(moras, 1))
                    user_lines.append(f"Moras ({len(moras)}拍): {numbered}")
        if sentence.strip():
            user_lines.append(f"Context sentence: {sentence.strip()}")
        elif is_sentence:
            user_lines.append(f"Context sentence: {expr}")

        raw_response = self._chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "\n".join(user_lines)},
            ]
        )

        parsed = _extract_json_dict(raw_response)
        if parsed is None:
            # Graceful fallback when a smaller/local model ignores strict JSON formatting.
            cleaned = _THINK_TAG_RE.sub("", raw_response).strip()
            return LLMAnalysisResult(
                expression=expr,
                reading=reading_hint.strip(),
                furigana="",
                main_definition=cleaned,
                glossary_html=f"<div>{html.escape(cleaned)}</div>" if cleaned else "",
                sentence_translation=cleaned if is_sentence else "",
                sentence_furigana="",
                pitch_hint="",
                part_of_speech="",
                language=eff_lang,
                notes="",
                raw_response=raw_response,
            )

        return LLMAnalysisResult(
            expression=expr,
            reading=_coerce_str(parsed.get("reading")) or reading_hint.strip(),
            furigana="" if eff_lang == "en" else _coerce_str(parsed.get("furigana")),
            main_definition=_coerce_str(parsed.get("main_definition")),
            glossary_html=_coerce_str(parsed.get("glossary_html")),
            sentence_translation=_coerce_str(parsed.get("sentence_translation")),
            sentence_furigana="" if eff_lang == "en" else _coerce_str(parsed.get("sentence_furigana")),
            pitch_hint="" if eff_lang == "en" else _coerce_str(parsed.get("pitch_hint")),
            part_of_speech=_coerce_str(parsed.get("part_of_speech")),
            language=eff_lang,
            notes=_coerce_str(parsed.get("notes")),
            raw_response=raw_response,
        )

    def analyze_pitch(
        self,
        expression: str,
        reading: str = "",
        sentence: str = "",
        *,
        sleep_fn: Any = None,
    ) -> tuple[str, bool]:
        """Lightweight LLM call dedicated to Japanese pitch accent analysis.

        Automatically retries transient failures with hardcoded exponential backoff
        (1s -> 2s -> 4s -> 8s -> 16s -> 32s).

        Thinking mode is disabled on DeepSeek endpoints: it is enabled by
        default there, ignores ``temperature``, and makes the pitch answer
        non-deterministic and slow. Other providers keep their default.

        Returns ``(pitch_hint, is_verb_or_adj)`` such as ``("4", False)``.
        """
        expr = expression.strip()
        if not expr:
            raise LLMError("Cannot analyze pitch for an empty expression.")

        system_prompt = (
            "You are a Tokyo standard Japanese (共通語 / 東京標準語 / NHK日本語発音アクセント新辞典) pitch accent expert. "
            "Respond with ONLY a single valid JSON object (no markdown fences, no commentary) "
            "containing these exact keys:\n"
            '- "pitch_hint": Tokyo standard downstep number ONLY (e.g. "0", "1", "4", or "0, 2"), without any category names, '
            'or "" if genuinely uncertain.\n'
            "  * N is the LAST HIGH mora right BEFORE the pitch drops (下がり目の直前の拍), NOT the first low mora (0 = no drop).\n"
            "  * If a numbered Moras list is provided below (e.g. 1:ちゅ 2:う 3:ご 4:く 5:じ 6:ん), "
            "USE THOSE EXACT MORA NUMBERS to locate the last HIGH mora — do NOT recount raw characters!\n"
            "  * Strictly follow Japanese mora (拍) rules: 促音 (っ / ッ), 長音 (ー), and 撥音 (ん / ン) each count as 1 mora; "
            "拗音 / small kana (ゃ ゅ ょ ぁ ぃ ぅ ぇ ぉ ゎ / ャ ュ ョ ァ ィ ゥ ェ ォ ヮ) merge with the preceding kana into 1 mora.\n"
            '  * Examples: 学生(1:が 2:く 3:せ 4:い, L-H-H-H) -> "0"; '
            '雨(1:あ 2:め, H-L, last HIGH is 1:あ) -> "1"; '
            '中国人(1:ちゅ 2:う 3:ご 4:く 5:じ 6:ん, L-H-H-H-L-L, last HIGH is 4:く, NOT 5) -> "4".\n'
            '- "is_verb_or_adj": boolean, true if the word is a verb or i-adjective, else false.\n'
        )
        user_lines = [f"Word: {expr}"]
        if reading.strip():
            from hiroba.yomitan.furigana import split_kana_moras

            user_lines.append(f"Reading: {reading.strip()}")
            moras = split_kana_moras(reading.strip())
            if moras:
                numbered = " ".join(f"{i}:{m}" for i, m in enumerate(moras, 1))
                user_lines.append(f"Moras ({len(moras)}拍): {numbered}")
        if sentence.strip():
            user_lines.append(f"Context sentence: {sentence.strip()}")

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n".join(user_lines)},
        ]
        thinking_setting = (
            False
            if _supports_thinking_toggle(self.config.llm_base_url, self.config.llm_model)
            else None
        )

        def _once() -> tuple[str, bool]:
            raw = self._chat_completion(
                messages=messages,
                temperature=0.0,
                thinking=thinking_setting,
            )
            parsed = _extract_json_dict(raw)
            if parsed is None:
                cleaned = _THINK_TAG_RE.sub("", raw).strip()
                return cleaned, False
            hint = _coerce_str(parsed.get("pitch_hint"))
            is_va = bool(parsed.get("is_verb_or_adj", False))
            return hint, is_va

        return self._retry_call("声调重试", expr, _once, sleep_fn=sleep_fn)

    def translate_sentence(
        self,
        sentence: str,
        *,
        language: str | None = None,
        target_lang: str | None = None,
        sleep_fn: Any = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Translate a full Japanese or English sentence into ``target_lang``.

        Automatically retries transient failures with exponential backoff
        (1s -> 2s -> 4s -> 8s -> 16s -> 32s).
        """
        plain = sentence.strip()
        if not plain:
            raise LLMError("Cannot translate an empty sentence.")

        from hiroba.language import detect_language

        eff_lang = language if language in ("ja", "en") else detect_language(plain)
        tgt = (target_lang or self.config.llm_target_lang or "简体中文").strip()
        src_name = "English" if eff_lang == "en" else "Japanese"

        system_prompt = (
            f"You are an accurate, natural {src_name}-to-{tgt} translator. "
            f"Translate the user's {src_name} sentence into natural, faithful {tgt}. "
            "Output ONLY the translation text with no quotes, no markdown fences, and no commentary."
        )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": plain},
        ]
        thinking_setting = (
            False
            if _supports_thinking_toggle(self.config.llm_base_url, self.config.llm_model)
            else None
        )

        def _once() -> str:
            raw = self._chat_completion(
                messages=messages,
                temperature=0.2,
                thinking=thinking_setting,
            )
            cleaned = _THINK_TAG_RE.sub("", raw).strip()
            fence_m = _CODE_FENCE_RE.search(cleaned)
            if fence_m:
                cleaned = fence_m.group(1).strip()
            if cleaned.startswith(('"', "「")) and cleaned.endswith(('"', "」")) and len(cleaned) >= 2:
                if not (plain.startswith(('"', "「")) and plain.endswith(('"', "」"))):
                    cleaned = cleaned[1:-1].strip()
            if not cleaned:
                raise LLMError("LLM API returned an empty translation.")
            return cleaned

        return self._retry_call(
            "整句翻译重试",
            plain[:40],
            _once,
            sleep_fn=sleep_fn,
            cancel_event=cancel_event,
        )

    def ocr_image(self, image_path: Path | str) -> str:
        """Extract Japanese or English text from an image using an OpenAI-compatible Vision model."""
        data_uri = _encode_image_to_data_uri(Path(image_path))
        vision_model = (
            self.config.llm_vision_model.strip() or self.config.llm_model.strip()
        )

        prompt = (
            "Extract all Japanese or English text visible in this image verbatim. "
            "Handle horizontal and vertical (tategaki) layouts accurately in natural reading order. "
            "Output ONLY the extracted text without explanations, translations, or markdown code fences."
        )

        raw = self._chat_completion(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
            model=vision_model,
            temperature=0.0,
        )

        cleaned = _THINK_TAG_RE.sub("", raw).strip()
        fence_match = _CODE_FENCE_RE.fullmatch(cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()
        return cleaned

    def test_connection(self) -> tuple[bool, str]:
        """Verify connectivity and credentials against the configured LLM endpoint."""
        try:
            reply = self._chat_completion(
                messages=[{"role": "user", "content": "Reply with OK."}],
                temperature=0.0,
                max_tokens=16,
            )
            preview = reply.splitlines()[0][:60]
            return True, f"Connected to {self.config.llm_model}: {preview}"
        except LLMError as exc:
            return False, str(exc)
