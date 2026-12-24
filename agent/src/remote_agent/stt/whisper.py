"""faster-whisper wrapper — Phase 3 voice pipeline.

Transcribes a COMPLETE utterance (hold-to-talk: record on phone, send whole on release
— see docs/PROTOCOL.md "Voice audio (binary)"). Deliberately not streaming: bounded
utterance length makes streaming transcription unnecessary complexity here.

**Language is FORCED, not auto-detected** (`language="en"` by default, `[stt] language`
in config.toml). Real-device testing found Whisper's auto-detection misfiring constantly
on short English utterances — a 1-2 second command carries very little language
evidence, so the detector picked hi/te/tr/nl/pl/ur at low confidence and then decoded
the audio *as that language*: "volume" came back "Valium"/"Ballium"/"Voilium", "Nebula"
came back "Hakuri", and one Urdu misdetection cost 8.12s (detection + a decode that was
never going to be right). Passing `language=` skips detection entirely: it is both
faster (no detection pass) and strictly more accurate for a single-language user. Set
`language = ""` in config to restore auto-detection if a user genuinely needs it.

**The model is chosen per utterance, by length.** That is the answer to a question the
original benchmark could not have answered, because it only measured SHORT commands —
the case `tiny` is best at. Re-running it with twelve 8-9 second multi-clause sentences
added (`scripts/bench_whisper.py`, 54 utterances, Windows SAPI speech at 16kHz mono, two
voices, language forced) splits cleanly:

    SHORT (1-2s, 42 utterances)      accuracy   exact    mean
    tiny  en                          97.75%    39/42   1.29s
    base  en                          96.89%    38/42   2.43s

    LONG (8-9s, 12 utterances)       accuracy   exact    mean
    tiny  en                          91.36%     6/12   1.40s
    base  en                          94.28%     6/12   2.72s

So neither is simply better. `tiny` loses **6.4 points** of accuracy going from short
commands to long ones (97.75% -> 91.36%) — the degradation that prompted this — while
`base` loses 2.6 and ends up **2.9 points ahead** on exactly the sentences that matter
most, because a long utterance is usually a compound command where a dropped word
changes what gets done. On short commands `base` is slightly WORSE and always about
twice the latency.

Picking one default would have meant paying for that everywhere to fix it somewhere. So
`transcribe_sync` measures the incoming audio (from its WAV header, before any decoding)
and routes: under `long_utterance_s` to the fast model, over it to the accurate one. A
user who only ever says "scroll down" never loads the second model at all, and a user
dictating a whole request gets the model that keeps their words. Set
`[stt] long_model = ""` to disable the split and use one model for everything.

The threshold is measured, not guessed. Replaying every utterance's result under each
rule (`scripts/bench_whisper.py`'s own numbers, all 54):

    always tiny        96.33%   1.32s mean
    always base        96.31%   2.49s mean
    route at 3.0s      96.31%   1.69s
    route at 4.0s      96.77%   1.65s   <- best accuracy of any rule tested
    route at 5.0s      96.53%   1.46s

4.0s it is: better than either model used alone, at a mean latency much nearer tiny's
than base's, because most commands are short and never reach the bigger model.

Forcing the language remains on regardless of size: it left accuracy untouched and
**halved** per-utterance latency for both models by skipping the detection pass.

All faster-whisper calls are synchronous/CPU-bound and MUST be invoked via
loop.run_in_executor — never on the event loop (agent/CLAUDE.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import math
import time
import wave
from dataclasses import dataclass

from faster_whisper import WhisperModel

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TranscriptionResult:
    text: str
    language: str
    audio_duration_s: float  # length of the utterance itself
    elapsed_s: float  # wall-clock time transcription took
    language_probability: float = 1.0  # 1.0 when the language was forced (no detection)
    # How sure the model was about the WORDS, 0..1 — see `_confidence_from`. `None` when
    # the model reported nothing usable, which callers must treat as "unknown", never as
    # "fine". engine/memory.py refuses to learn a nickname from an utterance it cannot
    # show was confidently heard, because "all the local deaths" — a mistranscription —
    # became a permanent learned fact when nothing was checking.
    confidence: float | None = None
    #: Which model actually transcribed this. Not always the configured default — see
    #: the module docstring on length-based routing.
    model: str = ""

    @property
    def confident(self) -> bool:
        """Whether this transcript is clear enough to LEARN a nickname from.

        The threshold lives in `engine/memory.py`, which is where the decision it informs
        is made and where the calibration is documented — it is deliberately low, because
        on short commands this signal barely separates a correct transcript from a wrong
        one.
        """
        from ..engine.memory import MIN_TRANSCRIPTION_CONFIDENCE

        return (
            self.confidence is not None
            and self.confidence >= MIN_TRANSCRIPTION_CONFIDENCE
        )


def wav_duration_s(audio_bytes: bytes) -> float | None:
    """How long a WAV payload is, read from its header. `None` if it isn't readable.

    Header-only, so it costs microseconds and can be asked before deciding which model to
    load. The phone always sends a complete WAV container (docs/PROTOCOL.md "Voice audio
    (binary)"), so this is the normal case rather than a lucky one.
    """
    try:
        with contextlib.closing(wave.open(io.BytesIO(audio_bytes), "rb")) as handle:
            rate = handle.getframerate()
            if rate <= 0:
                return None
            return handle.getnframes() / float(rate)
    except (wave.Error, EOFError, OSError, ValueError):
        return None


def _confidence_from(segments: list) -> float | None:
    """How sure the model was about the words, as a 0..1 number, or None.

    faster-whisper reports `avg_logprob` per segment — a mean log-probability, typically
    around -0.15 for a clean short command and below -0.8 for a guess — plus
    `no_speech_prob`. Both are turned into one duration-weighted number here so callers
    do not each have to know the units.

    The mapping is `exp(avg_logprob)`, which is just the geometric mean per-token
    probability, discounted by the model's own estimate that the audio was not speech at
    all. That produces a number in the right range with no fitted constants, and the
    threshold that uses it lives in `engine/memory.py`, where the decision it informs is.

    Returns None when the model reported nothing usable — a real state (an empty
    utterance, an older faster-whisper), and one that must not be confused with a low
    score. Callers treat None as "don't learn from this", not as zero.
    """
    if not segments:
        return None

    total_weight = 0.0
    total = 0.0
    for segment in segments:
        avg_logprob = getattr(segment, "avg_logprob", None)
        if avg_logprob is None:
            continue
        start = getattr(segment, "start", 0.0) or 0.0
        end = getattr(segment, "end", 0.0) or 0.0
        weight = max(end - start, 0.05)  # a very short segment still counts for something
        probability = math.exp(min(float(avg_logprob), 0.0))
        no_speech = float(getattr(segment, "no_speech_prob", 0.0) or 0.0)
        total += probability * (1.0 - min(no_speech, 1.0)) * weight
        total_weight += weight

    if total_weight <= 0:
        return None
    return max(0.0, min(1.0, total / total_weight))


class Transcriber:
    """Wraps a single faster-whisper `WhisperModel`. The model is loaded lazily on
    first use (not at construction) so agent startup isn't blocked by a multi-second
    model load when voice hasn't been used yet — and always inside the executor, since
    loading is itself a blocking, CPU-bound operation.
    """

    def __init__(
        self,
        model_size: str = "tiny",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str | None = "en",
        long_model: str | None = "base",
        long_utterance_s: float = 4.0,
    ) -> None:
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        # `None`/"" means "auto-detect" — the OLD behavior, kept reachable by config but
        # never the default (see the module docstring for what auto-detection actually
        # did to real English commands).
        self._language = language or None
        # The larger model used for long utterances only, and the threshold. "" disables
        # the split entirely — one model for everything, the pre-benchmark behaviour.
        self._long_model_size = (long_model or "").strip() or None
        if self._long_model_size == model_size:
            self._long_model_size = None  # nothing to switch to
        self._long_utterance_s = long_utterance_s
        self._models: dict[str, WhisperModel] = {}

    @property
    def language(self) -> str | None:
        """The forced decode language, or None when auto-detection is in use."""
        return self._language

    def _ensure_loaded(self, size: str) -> WhisperModel:
        # SYNC — only ever called from within an executor thread (see transcribe()).
        # Cached per size: a user who never speaks a long sentence never pays to load the
        # larger model, and one who does pays only once.
        model = self._models.get(size)
        if model is None:
            log.info(
                "loading faster-whisper model %r (device=%s compute_type=%s)...",
                size, self._device, self._compute_type,
            )
            t0 = time.monotonic()
            model = WhisperModel(size, device=self._device, compute_type=self._compute_type)
            self._models[size] = model
            log.info("model %r loaded in %.1fs", size, time.monotonic() - t0)
        return model

    def _model_for(self, audio_bytes: bytes) -> tuple[str, float | None]:
        """Which model this utterance should use, and how long it is.

        The length comes from the WAV header, so the decision is made BEFORE any decoding
        — there is no way to route by duration after the fact without transcribing twice.
        An unreadable header falls back to the fast model: a malformed utterance is not a
        reason to load a bigger one.
        """
        duration = wav_duration_s(audio_bytes)
        if self._long_model_size is None or duration is None:
            return self._model_size, duration
        if duration >= self._long_utterance_s:
            return self._long_model_size, duration
        return self._model_size, duration

    def transcribe_sync(self, audio_bytes: bytes) -> TranscriptionResult:
        """SYNC — must only ever be called via loop.run_in_executor. `audio_bytes` is
        a complete audio file (WAV, header included — see docs/PROTOCOL.md "Voice
        audio (binary)"), never a raw/headerless PCM buffer or a stream chunk."""
        size, duration = self._model_for(audio_bytes)
        model = self._ensure_loaded(size)
        if duration is not None and size != self._model_size:
            log.info("%.1fs utterance — using the %r model for accuracy", duration, size)
        t0 = time.monotonic()
        # `language=None` restores faster-whisper's own auto-detection; anything else
        # skips detection entirely and decodes AS that language (see module docstring).
        segments, info = model.transcribe(
            io.BytesIO(audio_bytes), beam_size=5, language=self._language
        )
        # `segments` is a generator; it has to be materialized before the per-segment
        # scores can be read, and the text join consumes it either way.
        collected = list(segments)
        text = " ".join(segment.text for segment in collected).strip()
        confidence = _confidence_from(collected)
        elapsed = time.monotonic() - t0
        if self._language is not None and info.language != self._language:
            # Shouldn't happen (we told it the language), but never silently report a
            # language we didn't decode in.
            log.warning(
                "forced language=%r but info.language=%r", self._language, info.language
            )
        return TranscriptionResult(
            text=text,
            language=info.language,
            audio_duration_s=info.duration,
            elapsed_s=elapsed,
            language_probability=getattr(info, "language_probability", 1.0) or 1.0,
            confidence=confidence,
            model=size,
        )

    async def transcribe(
        self, loop: asyncio.AbstractEventLoop, audio_bytes: bytes
    ) -> TranscriptionResult:
        """Async entry point: runs `transcribe_sync` in the executor."""
        return await loop.run_in_executor(None, self.transcribe_sync, audio_bytes)
