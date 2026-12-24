"""Tests for stt/whisper.py's Transcriber against real WAV fixtures (Windows-SAPI-
synthesized speech — see tests/fixtures/audio/). Loads the real "tiny" model (the
configured default), so this test is slow (~model load + a few short transcriptions)
but exercises the genuine faster-whisper path end to end, not a mock."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from remote_agent.stt.whisper import (
    Transcriber,
    _confidence_from,
    wav_duration_s,
)

FIXTURES = Path(__file__).parent / "fixtures" / "audio"


@pytest.fixture(scope="module")
def transcriber():
    return Transcriber(model_size="tiny", device="cpu", compute_type="int8")


class TestTranscribeSync:
    def test_transcribes_a_real_utterance(self, transcriber):
        audio_bytes = (FIXTURES / "scroll_down.wav").read_bytes()
        result = transcriber.transcribe_sync(audio_bytes)
        assert "scroll" in result.text.lower()
        assert result.audio_duration_s > 0
        assert result.elapsed_s > 0
        assert result.language == "en"

    def test_returns_nonempty_text_for_every_fixture(self, transcriber):
        for wav_path in sorted(FIXTURES.glob("*.wav")):
            audio_bytes = wav_path.read_bytes()
            result = transcriber.transcribe_sync(audio_bytes)
            assert result.text.strip(), f"empty transcription for {wav_path.name}"


class TestTranscribeAsync:
    async def test_runs_in_executor_without_blocking(self, transcriber):
        loop = asyncio.get_running_loop()
        audio_bytes = (FIXTURES / "go_back.wav").read_bytes()
        result = await transcriber.transcribe(loop, audio_bytes)
        assert "back" in result.text.lower()


BENCH_FIXTURES = FIXTURES / "bench"


class TestLazyLoad:
    def test_model_not_loaded_until_first_transcribe(self):
        t = Transcriber(model_size="tiny", device="cpu", compute_type="int8")
        assert t._models == {}
        t.transcribe_sync((FIXTURES / "pause.wav").read_bytes())
        assert "tiny" in t._models

    def test_the_long_model_is_not_loaded_by_a_short_utterance(self):
        # The whole point of routing by length: a user who only ever says "pause" never
        # pays to load the bigger model at all.
        t = Transcriber(model_size="tiny", long_model="base", device="cpu",
                        compute_type="int8")
        t.transcribe_sync((FIXTURES / "pause.wav").read_bytes())
        assert "base" not in t._models


class _RecordingModel:
    """Minimal stand-in for faster_whisper.WhisperModel: records the kwargs it was
    called with and returns an empty transcription."""

    def __init__(self) -> None:
        self.kwargs: dict = {}

    def transcribe(self, audio, **kwargs):
        self.kwargs = kwargs
        info = SimpleNamespace(language="en", duration=1.0, language_probability=1.0)
        return [], info


class TestLengthBasedRouting:
    """The model is chosen per utterance (stt/whisper.py's docstring has the benchmark).

    Measured on this corpus: `tiny` drops from 97.75% on short commands to 91.36% on long
    multi-clause ones, `base` from 96.89% to 94.28%. Routing at 4.0s beat either model
    used alone (96.77% vs 96.33% / 96.31%).
    """

    def test_a_short_utterance_uses_the_fast_model(self):
        t = Transcriber(model_size="tiny", long_model="base", long_utterance_s=4.0)
        size, duration = t._model_for((FIXTURES / "pause.wav").read_bytes())
        assert size == "tiny"
        assert duration is not None and duration < 4.0

    def test_a_long_utterance_uses_the_accurate_model(self):
        long_wav = BENCH_FIXTURES / "long_send_file.wav"
        t = Transcriber(model_size="tiny", long_model="base", long_utterance_s=4.0)
        size, duration = t._model_for(long_wav.read_bytes())
        assert size == "base"
        assert duration is not None and duration >= 4.0

    def test_the_split_can_be_turned_off(self):
        long_wav = BENCH_FIXTURES / "long_send_file.wav"
        t = Transcriber(model_size="tiny", long_model="", long_utterance_s=4.0)
        assert t._model_for(long_wav.read_bytes())[0] == "tiny"

    def test_the_same_model_for_both_is_not_treated_as_a_split(self):
        t = Transcriber(model_size="base", long_model="base")
        assert t._long_model_size is None

    def test_unreadable_audio_falls_back_to_the_fast_model(self):
        # A malformed utterance is not a reason to load a bigger model.
        t = Transcriber(model_size="tiny", long_model="base")
        assert t._model_for(b"not a wav at all")[0] == "tiny"

    def test_the_result_says_which_model_ran(self):
        t = Transcriber(model_size="tiny", long_model="base")
        result = t.transcribe_sync((FIXTURES / "pause.wav").read_bytes())
        assert result.model == "tiny"


class TestWavDuration:
    def test_a_real_wav_reports_its_length(self):
        duration = wav_duration_s((FIXTURES / "pause.wav").read_bytes())
        assert duration is not None and 0.5 < duration < 10.0

    @pytest.mark.parametrize("payload", [b"", b"not a wav", b"RIFF" + bytes(20)])
    def test_junk_reports_nothing_rather_than_guessing(self, payload):
        assert wav_duration_s(payload) is None


class TestTranscriptionConfidence:
    """The number `engine/memory.py` uses to refuse to learn from a guess."""

    def test_a_clean_utterance_is_confident(self):
        # A longer, cleanly-heard sentence — the case where this signal is actually
        # informative. See MIN_TRANSCRIPTION_CONFIDENCE for why short commands are not.
        t = Transcriber()
        result = t.transcribe_sync((FIXTURES / "hello_freeform.wav").read_bytes())
        assert result.confidence is not None
        assert result.confident, f"clean speech scored only {result.confidence}"

    def test_the_signal_is_weak_on_short_commands(self):
        """Pinned as a LIMITATION, not a feature.

        Measured over the fixture corpus: correctly-heard short commands score 0.42-0.52
        and genuinely misheard ones score 0.46-0.48 — overlapping populations. This is
        why `engine/memory.py` treats confidence as a floor against garbled audio rather
        than as a quality gate, and why the real protection is elsewhere. If someone
        later raises the threshold expecting it to separate good from bad, this test says
        why it won't.
        """
        t = Transcriber()
        correct = t.transcribe_sync((FIXTURES / "volume_up.wav").read_bytes())
        misheard = t.transcribe_sync((FIXTURES / "open_chrome.wav").read_bytes())

        assert "volume up" in correct.text.lower()
        assert "chrome" not in misheard.text.lower()  # it hears "Crow"
        # The wrong one does NOT score meaningfully below the right one.
        assert misheard.confidence > correct.confidence - 0.15

    def test_no_segments_means_unknown_rather_than_zero(self):
        # Unknown and low are different, and conflating them would make silence look
        # like a bad transcript instead of an absent one.
        assert _confidence_from([]) is None

    def test_a_low_scoring_segment_is_not_confident(self):
        segment = SimpleNamespace(avg_logprob=-1.4, no_speech_prob=0.1, start=0.0, end=1.0)
        score = _confidence_from([segment])
        assert score is not None and score < 0.55

    def test_probable_silence_scores_low(self):
        segment = SimpleNamespace(avg_logprob=-0.2, no_speech_prob=0.9, start=0.0, end=1.0)
        score = _confidence_from([segment])
        assert score is not None and score < 0.3


class TestForcedLanguage:
    """FIX 1: the decode language is forced, not auto-detected. Real-device logs showed
    English commands detected as hi/te/tr/nl/pl/ur at low confidence and then decoded AS
    that language ("volume" -> "Valium"/"Ballium"; one Urdu misdetection took 8.12s)."""

    def test_language_defaults_to_english(self):
        assert Transcriber().language == "en"

    def test_empty_language_means_auto_detect(self):
        # "" in config.toml is the documented way back to the old behavior.
        assert Transcriber(language="").language is None
        assert Transcriber(language=None).language is None

    def test_the_forced_language_is_passed_to_faster_whisper(self):
        # A stub model rather than a spy around the real one: what's under test is the
        # ARGUMENT, and running inference to check an argument is pure waste.
        t = Transcriber(model_size="tiny", device="cpu", compute_type="int8")
        stub = _RecordingModel()
        t._models["tiny"] = stub
        # Bytes that are not a WAV: `wav_duration_s` returns None, which routes to the
        # configured model — exactly the fallback that keeps a malformed utterance from
        # loading a second model.
        t.transcribe_sync(b"not really audio")
        assert stub.kwargs["language"] == "en"

    def test_auto_detection_passes_none(self):
        t = Transcriber(model_size="tiny", device="cpu", compute_type="int8", language="")
        stub = _RecordingModel()
        t._models["tiny"] = stub
        # Bytes that are not a WAV: `wav_duration_s` returns None, which routes to the
        # configured model — exactly the fallback that keeps a malformed utterance from
        # loading a second model.
        t.transcribe_sync(b"not really audio")
        assert stub.kwargs["language"] is None

    def test_beam_size_is_unchanged(self):
        t = Transcriber(model_size="tiny", device="cpu", compute_type="int8")
        stub = _RecordingModel()
        t._models["tiny"] = stub
        # Bytes that are not a WAV: `wav_duration_s` returns None, which routes to the
        # configured model — exactly the fallback that keeps a malformed utterance from
        # loading a second model.
        t.transcribe_sync(b"not really audio")
        assert stub.kwargs["beam_size"] == 5

    def test_every_fixture_reports_english(self, transcriber):
        # With the language forced this is guaranteed rather than hoped for — which is
        # the point: no fixture can be quietly decoded as another language again.
        for wav_path in sorted(FIXTURES.glob("*.wav")):
            result = transcriber.transcribe_sync(wav_path.read_bytes())
            assert result.language == "en", f"{wav_path.name} decoded as {result.language}"
