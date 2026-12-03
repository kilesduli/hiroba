"""Japanese pronunciation audio fetching, playback, and microphone recording."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urljoin

import requests

from hiroba.config import AppConfig, get_cache_dir
from hiroba.net import (
    PooledHttpClient,
    atomic_write_bytes,
    is_safe_public_http_url,
    normalize_priority_order,
)

logger = logging.getLogger(__name__)


class AudioError(Exception):
    """Raised when audio fetching, playback, or recording fails."""


# Known JapanesePod101 "audio unavailable" placeholder MP3 fingerprint.
_JPOD101_INVALID_MD5 = "7e2c2f954ef6051373ba916f000168dc"
_JPOD101_INVALID_SIZE = 52288

DEFAULT_AUDIO_SOURCE_ORDER: tuple[str, ...] = ("jpod101", "voicevox", "google_tts")


@dataclass(frozen=True)
class AudioSourceSpec:
    """Declarative metadata for a selectable audio source in a given language mode."""

    id: str
    short_label: str
    label: str
    languages: tuple[str, ...]


_JA_AUDIO_SOURCE_SPECS: dict[str, AudioSourceSpec] = {
    "jpod101": AudioSourceSpec("jpod101", "JPod", "JapanesePod101 真人日语发音", ("ja",)),
    "voicevox": AudioSourceSpec("voicevox", "VVX", "VOICEVOX 本地语音合成", ("ja",)),
    "google_tts": AudioSourceSpec("google_tts", "TTS", "Google Translate 日语 TTS", ("ja",)),
}

_EN_AUDIO_SOURCE_SPECS: tuple[AudioSourceSpec, ...] = (
    AudioSourceSpec("mdx", "词典", "本地词典发音 (MDX/MDD)", ("en",)),
    AudioSourceSpec("google_tts", "TTS", "Google Translate 英文 TTS", ("en",)),
)

_EXTRA_AUDIO_SOURCE_SPECS: dict[str, AudioSourceSpec] = {
    "mdx": AudioSourceSpec("mdx", "词典", "本地 MDX/MDD 词典内置音频", ("ja", "en")),
    "en_dict": AudioSourceSpec("en_dict", "英音", "英文词典真人发音", ("en",)),
    "local": AudioSourceSpec("local", "本地", "本地录音（麦克风录制）", ("ja", "en")),
    "none": AudioSourceSpec("none", "已关", "所有在线音源已关闭（可在设置中开启或使用麦克风录音）", ("ja", "en")),
}


def normalize_english_accent(accent: str | None) -> str:
    """Normalize English pronunciation accent preference to ``'us'`` or ``'gb'``."""
    val = (accent or "us").strip().lower()
    if val in ("gb", "uk", "br", "british"):
        return "gb"
    return "us"


def get_audio_sources_for_language(lang: str, config: AppConfig) -> list[AudioSourceSpec]:
    """Return selectable audio sources for ``lang`` in priority order (decoupled from UI)."""
    if (config.audio_source or "auto").strip().lower() == "none":
        return []
    if (lang or "ja").strip().lower() == "en":
        return list(_EN_AUDIO_SOURCE_SPECS)

    enabled_raw = getattr(config, "audio_enabled_sources", None)
    enabled = (
        set(_JA_AUDIO_SOURCE_SPECS.keys())
        if enabled_raw is None
        else {str(x).strip().lower() for x in enabled_raw}
    )
    ordered_ids = normalize_audio_order(getattr(config, "audio_source_order", None))
    return [
        _JA_AUDIO_SOURCE_SPECS[sid]
        for sid in ordered_ids
        if sid in _JA_AUDIO_SOURCE_SPECS and sid in enabled
    ]


def get_audio_source_spec(source_id: str, lang: str = "ja") -> AudioSourceSpec | None:
    """Look up display metadata for ``source_id`` under ``lang``."""
    sid = (source_id or "").strip().lower()
    if (lang or "ja").strip().lower() == "en":
        for spec in _EN_AUDIO_SOURCE_SPECS:
            if spec.id == sid:
                return spec
    if sid in _JA_AUDIO_SOURCE_SPECS:
        return _JA_AUDIO_SOURCE_SPECS[sid]
    return _EXTRA_AUDIO_SOURCE_SPECS.get(sid)


def normalize_audio_order(order: list[str] | tuple[str, ...] | None) -> list[str]:
    """Return deduplicated list of all concrete audio sources in priority order."""
    return normalize_priority_order(order, DEFAULT_AUDIO_SOURCE_ORDER)

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class RecordingSession:
    """Active microphone recording process that can be stopped cleanly."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        output_path: Path,
        tool: str,
    ) -> None:
        self.process = process
        self.output_path = output_path
        self.tool = tool
        self._stopped = False

    @property
    def is_recording(self) -> bool:
        return not self._stopped and self.process.poll() is None

    def __enter__(self) -> "RecordingSession":
        return self

    def __exit__(self, *_exc: object) -> None:
        if not self._stopped:
            try:
                self.stop()
            except AudioError:
                pass

    def stop(self, timeout: float = 5.0) -> Path:
        """Stop recording gracefully so audio headers finalize, then return the file path."""
        if not self._stopped:
            self._stopped = True
            if self.process.poll() is None:
                try:
                    self.process.send_signal(signal.SIGINT)
                    self.process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=2.0)
                except OSError:
                    pass
            if self.process.stderr is not None:
                try:
                    self.process.stderr.close()
                except OSError:
                    pass

        if not self.output_path.is_file() or self.output_path.stat().st_size == 0:
            raise AudioError(
                f"Recording via {self.tool} did not produce a valid audio file at {self.output_path}."
            )
        return self.output_path


def _cache_filename(source: str, expression: str, reading: str, ext: str) -> str:
    key = f"{source}:{expression}:{reading}".encode("utf-8")
    digest = hashlib.sha256(key).hexdigest()[:16]
    return f"audio_{source}_{digest}.{ext.lstrip('.')}"


def _is_jpod101_placeholder(data: bytes) -> bool:
    if len(data) < 1024:
        return True
    if len(data) == _JPOD101_INVALID_SIZE:
        return True
    if hashlib.md5(data).hexdigest() == _JPOD101_INVALID_MD5:
        return True
    return False


def detect_available_audio_sources(
    config: AppConfig,
    timeout: float = 1.8,
) -> dict[str, dict[str, object]]:
    """Probe reachability of JPod101, local VOICEVOX, and Google TTS in parallel."""
    from concurrent.futures import ThreadPoolExecutor

    vvx_url = (config.voicevox_url or "http://127.0.0.1:50021").strip().rstrip("/")
    speaker = int(config.voicevox_speaker)

    def _check_jpod() -> tuple[str, dict[str, object]]:
        try:
            resp = requests.head(
                "https://assets.languagepod101.com/dictionary/japanese/audiomp3.php",
                headers={"User-Agent": _USER_AGENT},
                timeout=timeout,
                allow_redirects=True,
            )
            ok = 200 <= resp.status_code < 400
            return "jpod101", {
                "id": "jpod101",
                "available": ok,
                "detail": (
                    "接口可用 · JapanesePod101 真人日语发音"
                    if ok
                    else f"接口异常 (HTTP {resp.status_code})"
                ),
            }
        except requests.RequestException as exc:
            return "jpod101", {
                "id": "jpod101",
                "available": False,
                "detail": f"无法连接 JapanesePod101: {exc.__class__.__name__}",
            }

    def _check_voicevox() -> tuple[str, dict[str, object]]:
        try:
            resp = requests.get(f"{vvx_url}/version", timeout=min(timeout, 1.2))
            if resp.status_code == 200:
                ver = resp.text.strip().strip('"')
                return "voicevox", {
                    "id": "voicevox",
                    "available": True,
                    "detail": f"已连接 (v{ver}) · {vvx_url} (说话人 #{speaker})",
                }
            return "voicevox", {
                "id": "voicevox",
                "available": False,
                "detail": f"VOICEVOX 响应异常 (HTTP {resp.status_code}) · {vvx_url}",
            }
        except requests.RequestException:
            return "voicevox", {
                "id": "voicevox",
                "available": False,
                "detail": f"未检测到运行中的 VOICEVOX · {vvx_url} (说话人 #{speaker})",
            }

    def _check_google_tts() -> tuple[str, dict[str, object]]:
        try:
            resp = requests.head(
                "https://translate.google.com/translate_tts",
                params={"ie": "UTF-8", "q": "あ", "tl": "ja", "client": "tw-ob"},
                headers={"User-Agent": _USER_AGENT},
                timeout=timeout,
                allow_redirects=True,
            )
            ok = 200 <= resp.status_code < 400
            return "google_tts", {
                "id": "google_tts",
                "available": ok,
                "detail": (
                    "接口可用 · Google Translate 日语 TTS"
                    if ok
                    else f"接口异常 (HTTP {resp.status_code})"
                ),
            }
        except requests.RequestException as exc:
            return "google_tts", {
                "id": "google_tts",
                "available": False,
                "detail": f"无法连接 Google TTS: {exc.__class__.__name__}",
            }

    results: dict[str, dict[str, object]] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(fn) for fn in (_check_jpod, _check_voicevox, _check_google_tts)]
        for fut in futs:
            key, info = fut.result()
            results[key] = info
    return results


class AudioService:
    """Fetch Japanese audio (JPod101, VOICEVOX, Google TTS), play audio, or record mic."""

    def __init__(self, config: AppConfig, timeout: float = 12.0) -> None:
        self.config = config
        self.timeout = timeout
        self._source_lock = threading.Lock()
        self._last_fetched_source: str | None = None
        self._play_lock = threading.Lock()
        self._active_player: subprocess.Popen[bytes] | None = None
        self._http = PooledHttpClient(pool_maxsize=4)

    @property
    def last_fetched_source(self) -> str | None:
        with self._source_lock:
            return self._last_fetched_source

    @last_fetched_source.setter
    def last_fetched_source(self, value: str | None) -> None:
        with self._source_lock:
            self._last_fetched_source = value

    def _http_get(self, url: str, **kwargs: object) -> requests.Response:
        return self._http.get(url, **kwargs)

    def _http_post(self, url: str, **kwargs: object) -> requests.Response:
        return self._http.post(url, **kwargs)

    def close(self) -> None:
        """Close the underlying HTTP session pool (idempotent)."""
        self._http.close()

    def __enter__(self) -> "AudioService":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _get_audio_dir(self, output_dir: Path | None) -> Path:
        target_dir = Path(output_dir) if output_dir is not None else (get_cache_dir() / "audio")
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir

    def _fetch_jpod101(self, expression: str, reading: str, target_dir: Path) -> Path:
        out_path = target_dir / _cache_filename("jpod101", expression, reading, "mp3")
        if out_path.is_file() and out_path.stat().st_size > 1024:
            return out_path

        kana = reading.strip() or expression.strip()
        params: dict[str, str] = {"kana": kana}
        if expression.strip() and expression.strip() != kana:
            params["kanji"] = expression.strip()

        try:
            resp = self._http_get(
                "https://assets.languagepod101.com/dictionary/japanese/audiomp3.php",
                params=params,
                headers={"User-Agent": _USER_AGENT},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AudioError(f"JPod101 request failed: {exc}") from exc

        if resp.status_code != 200:
            raise AudioError(f"JPod101 returned HTTP {resp.status_code}.")

        content_type = resp.headers.get("Content-Type", "").lower()
        if "text/html" in content_type:
            raise AudioError("JPod101 returned HTML instead of audio.")

        data = resp.content
        if _is_jpod101_placeholder(data):
            raise AudioError(f"JPod101 has no audio for '{expression}' ({kana}).")

        atomic_write_bytes(out_path, data)
        return out_path

    def _fetch_voicevox(self, expression: str, reading: str, target_dir: Path) -> Path:
        text = expression.strip() or reading.strip()
        speaker = int(self.config.voicevox_speaker)
        out_path = target_dir / _cache_filename(f"voicevox_s{speaker}", text, "", "wav")
        if out_path.is_file() and out_path.stat().st_size > 256:
            return out_path

        base_url = self.config.voicevox_url.strip().rstrip("/")
        if not base_url:
            raise AudioError("VOICEVOX URL is not configured.")

        try:
            q_resp = self._http_post(
                f"{base_url}/audio_query",
                params={"text": text, "speaker": speaker},
                timeout=min(self.timeout, 5.0),
            )
        except requests.RequestException as exc:
            raise AudioError(f"VOICEVOX engine unreachable at {base_url}: {exc}") from exc

        if q_resp.status_code != 200:
            raise AudioError(f"VOICEVOX /audio_query failed (HTTP {q_resp.status_code}).")

        try:
            query_data = q_resp.json()
        except ValueError as exc:
            raise AudioError(f"VOICEVOX returned invalid JSON: {exc}") from exc

        try:
            s_resp = self._http_post(
                f"{base_url}/synthesis",
                params={"speaker": speaker},
                json=query_data,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AudioError(f"VOICEVOX /synthesis failed: {exc}") from exc

        if s_resp.status_code != 200 or len(s_resp.content) < 128:
            raise AudioError(
                f"VOICEVOX /synthesis returned invalid audio (HTTP {s_resp.status_code})."
            )

        atomic_write_bytes(out_path, s_resp.content)
        return out_path

    def _fetch_english_dict_audio(self, expression: str, _reading: str, target_dir: Path) -> Path:
        """Fetch real English human pronunciation MP3 from Free Dictionary API."""
        word = expression.strip().lower()
        if not word or " " in word:
            raise AudioError("English dictionary audio supports single words only.")
        accent = normalize_english_accent(getattr(self.config, "english_accent", "us"))
        out_path = target_dir / _cache_filename(f"en_dict_{accent}", word, "", "mp3")
        if out_path.is_file() and out_path.stat().st_size > 256:
            return out_path

        try:
            resp = self._http_get(
                f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word)}",
                headers={"User-Agent": _USER_AGENT},
                timeout=min(self.timeout, 8.0),
            )
        except requests.RequestException as exc:
            raise AudioError(f"English dictionary API request failed: {exc}") from exc

        if resp.status_code != 200:
            raise AudioError(f"English dictionary has no audio for {word!r}.")

        preferred_tokens = ("-uk.", "-gb.") if accent == "gb" else ("-us.",)
        audio_url = ""
        try:
            data = resp.json()
            if isinstance(data, list):
                fallback_url = ""
                for entry in data:
                    for ph in (entry.get("phonetics") or []):
                        candidate = str(ph.get("audio") or "").strip()
                        if not is_safe_public_http_url(candidate):
                            continue
                        if not fallback_url:
                            fallback_url = candidate
                        low_cand = candidate.lower()
                        if any(tok in low_cand for tok in preferred_tokens):
                            audio_url = candidate
                            break
                    if audio_url:
                        break
                if not audio_url:
                    audio_url = fallback_url
        except ValueError as exc:
            raise AudioError(f"Invalid JSON from English dictionary API: {exc}") from exc

        if not audio_url:
            raise AudioError(f"English dictionary has no audio URL for {word!r}.")

        current_url = audio_url
        a_resp: requests.Response | None = None
        for _hop in range(4):
            if not is_safe_public_http_url(current_url):
                raise AudioError(f"Blocked unsafe English audio URL: {current_url!r}")
            try:
                a_resp = self._http_get(
                    current_url,
                    headers={"User-Agent": _USER_AGENT},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise AudioError(f"Failed to download English pronunciation audio: {exc}") from exc

            if a_resp.status_code in (301, 302, 303, 307, 308):
                hdrs = getattr(a_resp, "headers", None) or {}
                loc = str(hdrs.get("Location") or hdrs.get("location") or "").strip()
                if not loc:
                    raise AudioError(
                        f"English audio redirect missing Location header (HTTP {a_resp.status_code})."
                    )
                current_url = urljoin(current_url, loc)
                continue
            break
        else:
            raise AudioError("Too many redirects while downloading English pronunciation audio.")

        assert a_resp is not None
        if a_resp.status_code != 200 or len(a_resp.content) < 256:
            raise AudioError(f"Invalid English audio payload (HTTP {a_resp.status_code}).")

        atomic_write_bytes(out_path, a_resp.content)
        return out_path

    def _fetch_google_tts(
        self,
        expression: str,
        reading: str,
        target_dir: Path,
        *,
        lang: str = "ja",
    ) -> Path:
        text = expression.strip() or reading.strip()
        if lang == "en":
            accent = normalize_english_accent(getattr(self.config, "english_accent", "us"))
            tl = "en-GB" if accent == "gb" else "en"
            cache_tag = f"google_tts_{tl.lower()}"
        else:
            tl = "ja"
            cache_tag = "google_tts"
        out_path = target_dir / _cache_filename(cache_tag, text, "" if lang == "en" else reading, "mp3")
        if out_path.is_file() and out_path.stat().st_size > 256:
            return out_path

        try:
            resp = self._http_get(
                "https://translate.google.com/translate_tts",
                params={
                    "ie": "UTF-8",
                    "q": text,
                    "tl": tl,
                    "client": "tw-ob",
                },
                headers={"User-Agent": _USER_AGENT},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise AudioError(f"Google TTS request failed: {exc}") from exc

        if resp.status_code != 200:
            raise AudioError(f"Google TTS returned HTTP {resp.status_code}.")

        content_type = resp.headers.get("Content-Type", "").lower()
        if "text/html" in content_type or len(resp.content) < 256:
            raise AudioError("Google TTS returned invalid audio content.")

        atomic_write_bytes(out_path, resp.content)
        return out_path

    def fetch_audio_with_source(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
        lang: str = "ja",
    ) -> tuple[Path, str]:
        """Fetch pronunciation audio and return ``(path, actual_source_id)``."""
        expr = expression.strip()
        read = reading.strip()
        if not expr and not read:
            raise AudioError("Cannot fetch audio for an empty expression.")

        chosen = (source if source is not None else (self.config.audio_source or "auto")).strip().lower()
        if chosen == "none":
            raise AudioError("Audio fetching is disabled (audio_source='none').")

        target_dir = self._get_audio_dir(output_dir)

        if lang == "en":
            en_fetchers: dict[str, Callable[[str, str, Path], Path]] = {
                "en_dict": self._fetch_english_dict_audio,
                "google_tts": lambda e, r, d: self._fetch_google_tts(e, r, d, lang="en"),
            }
            if chosen == "google_tts":
                order = ["google_tts"]
            else:
                order = ["en_dict", "google_tts"]
            errors: list[str] = []
            logger.debug("[音频:EN] 请求英文发音: expr=%r, 顺序=%s", expr, order)
            for name in order:
                try:
                    path = en_fetchers[name](expr, "", target_dir)
                    reported = "google_tts" if name == "google_tts" else "en_dict"
                    self.last_fetched_source = reported
                    logger.debug("[音频:EN] 命中音源 %s -> %s", reported, path.name)
                    return path, reported
                except AudioError as exc:
                    logger.debug("[音频:EN] 音源 %s 跳过: %s", name, exc)
                    errors.append(f"{name}: {exc}")
            raise AudioError("All English audio sources failed: " + "; ".join(errors))

        fetchers: dict[str, Callable[[str, str, Path], Path]] = {
            "jpod101": self._fetch_jpod101,
            "voicevox": self._fetch_voicevox,
            "google_tts": self._fetch_google_tts,
        }

        if chosen == "auto":
            ordered = normalize_audio_order(getattr(self.config, "audio_source_order", None))
            enabled_raw = getattr(self.config, "audio_enabled_sources", None)
            enabled = (
                set(DEFAULT_AUDIO_SOURCE_ORDER)
                if enabled_raw is None
                else {str(x).strip().lower() for x in enabled_raw}
            )
            order = [s for s in ordered if s in enabled]
            if not order:
                raise AudioError("所有在线音频来源均已关闭，请在设置中启用至少一个音源。")
        elif chosen in fetchers:
            order = [chosen]
        else:
            raise AudioError(f"Unknown audio source: {chosen!r}")

        errors = []
        logger.debug("[音频] 请求发音: expr=%r, reading=%r, 顺序=%s", expr, read, order)
        for name in order:
            try:
                path = fetchers[name](expr, read, target_dir)
                self.last_fetched_source = name
                logger.debug("[音频] 命中音源 %s -> %s", name, path.name)
                return path, name
            except AudioError as exc:
                logger.debug("[音频] 音源 %s 跳过: %s", name, exc)
                errors.append(f"{name}: {exc}")

        raise AudioError("All audio sources failed: " + "; ".join(errors))

    def fetch_audio(
        self,
        expression: str,
        reading: str = "",
        output_dir: Path | None = None,
        source: str | None = None,
        lang: str = "ja",
    ) -> Path:
        """Fetch pronunciation audio using the configured source or ``auto`` cascade."""
        path, _actual = self.fetch_audio_with_source(
            expression,
            reading=reading,
            output_dir=output_dir,
            source=source,
            lang=lang,
        )
        return path

    def stop_playback(self) -> None:
        """Stop any currently playing audio subprocess (and its process group) cleanly."""
        with self._play_lock:
            proc = self._active_player
            self._active_player = None
        if proc is not None and proc.poll() is None:
            pgid: int | None = None
            if hasattr(os, "killpg") and hasattr(os, "getpgid") and isinstance(proc.pid, int):
                try:
                    pgid = os.getpgid(proc.pid)
                except OSError:
                    pgid = None
            try:
                if pgid is not None:
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    if pgid is not None:
                        try:
                            os.killpg(pgid, signal.SIGKILL)
                        except OSError:
                            proc.kill()
                    else:
                        proc.kill()
                    proc.wait(timeout=1.0)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass

    def _reap_player(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            proc.wait()
        except Exception:
            pass
        finally:
            with self._play_lock:
                if self._active_player is proc:
                    self._active_player = None

    def play_audio(self, path: Path | str) -> None:
        """Start non-blocking audio playback via mpv, pw-play, paplay, or ffplay."""
        audio_path = Path(path)
        if not audio_path.is_file():
            raise AudioError(f"Audio file not found: {audio_path}")

        self.stop_playback()

        candidates: list[list[str]] = [
            ["mpv", "--no-video", "--really-quiet", "--", str(audio_path)],
            ["pw-play", str(audio_path)],
            ["paplay", str(audio_path)],
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(audio_path)],
        ]

        last_err: OSError | None = None
        for cmd in candidates:
            executable = shutil.which(cmd[0])
            if executable:
                full_cmd = [executable, *cmd[1:]]
                try:
                    proc = subprocess.Popen(
                        full_cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    with self._play_lock:
                        self._active_player = proc
                    threading.Thread(
                        target=self._reap_player,
                        args=(proc,),
                        name="hiroba-audio-reap",
                        daemon=True,
                    ).start()
                    return
                except OSError as exc:
                    last_err = exc
                    logger.debug("Audio player %s failed to launch: %s", cmd[0], exc)
                    continue

        if last_err is not None:
            raise AudioError(f"Failed to launch audio player: {last_err}") from last_err
        raise AudioError(
            "No supported audio player found (tried mpv, pw-play, paplay, ffplay)."
        )

    def start_recording(self, output_path: Path | None = None) -> RecordingSession:
        """Start recording microphone audio to WAV via pw-record or ffmpeg."""
        if output_path is None:
            rec_dir = self._get_audio_dir(None)
            ts = time.strftime("%Y%m%d_%H%M%S")
            target = rec_dir / f"rec_{ts}_{uuid.uuid4().hex[:8]}.wav"
        else:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)

        pw_record = shutil.which("pw-record")
        if pw_record:
            cmd = [pw_record, str(target)]
            tool = "pw-record"
        else:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise AudioError(
                    "No supported audio recorder found (tried pw-record, ffmpeg)."
                )
            cmd = [
                ffmpeg,
                "-y",
                "-loglevel",
                "error",
                "-f",
                "pulse",
                "-i",
                "default",
                str(target),
            ]
            tool = "ffmpeg"

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise AudioError(f"Failed to start {tool}: {exc}") from exc

        return RecordingSession(process=proc, output_path=target, tool=tool)
