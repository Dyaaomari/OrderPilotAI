import io
import wave

from unittest.mock import MagicMock, patch

import pytest

from ui.speech_to_text import (
    SpeechToTextError,
    transcribe_audio
)


def wav(seconds=1):

    data = io.BytesIO()

    with wave.open(data, "wb") as recording:

        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(16000)

        recording.writeframes(
            b"\x00\x00" * 16000 * seconds
        )

    return data.getvalue()


def test_transcribes_with_original_wav_and_config(monkeypatch):

    monkeypatch.setenv("GOOGLE_API_KEY", "test-only-key")
    monkeypatch.setenv("GEMINI_MODEL", "agent-model")
    monkeypatch.setenv("GEMINI_SPEECH_MODEL", "speech-model")

    audio = wav()

    with patch("ui.speech_to_text.genai.Client") as factory:

        client = factory.return_value.__enter__.return_value

        generate = client.models.generate_content

        generate.return_value = MagicMock(
            text="  بدي ٢ كيلو كنافة بكرا للزرقا  "
        )

        assert transcribe_audio(audio) == (
            "بدي ٢ كيلو كنافة بكرا للزرقا"
        )

        kwargs = generate.call_args.kwargs

        assert kwargs["model"] == "speech-model"

        assert kwargs["contents"][1].inline_data.data == audio

        assert (
            kwargs["contents"][1].inline_data.mime_type
            == "audio/wav"
        )


@pytest.mark.parametrize(
    "audio",
    [b"", b"not wav", wav(46)]
)
def test_rejects_invalid_or_long_recording(audio, monkeypatch):

    monkeypatch.setenv("GOOGLE_API_KEY", "test-only-key")

    with patch("ui.speech_to_text.genai.Client") as factory:

        with pytest.raises(SpeechToTextError):

            transcribe_audio(audio)

        factory.assert_not_called()


def test_missing_key(monkeypatch):

    monkeypatch.delenv(
        "GOOGLE_API_KEY",
        raising=False
    )

    with patch("ui.speech_to_text.genai.Client") as factory:

        with pytest.raises(SpeechToTextError, match="key"):

            transcribe_audio(wav())

        factory.assert_not_called()


@pytest.mark.parametrize(
    "text",
    ["", None, "[NO_SPEECH]"]
)
def test_no_speech(text, monkeypatch):

    monkeypatch.setenv("GOOGLE_API_KEY", "test-only-key")

    with patch("ui.speech_to_text.genai.Client") as factory:

        client = factory.return_value.__enter__.return_value

        client.models.generate_content.return_value = (
            MagicMock(text=text)
        )

        with pytest.raises(
            SpeechToTextError,
            match="No intelligible"
        ):

            transcribe_audio(wav())


def test_gemini_error_is_safe(monkeypatch):

    monkeypatch.setenv("GOOGLE_API_KEY", "test-only-key")

    with patch("ui.speech_to_text.genai.Client") as factory:

        client = factory.return_value.__enter__.return_value

        client.models.generate_content.side_effect = (
            RuntimeError("sensitive SDK detail")
        )

        with pytest.raises(
            SpeechToTextError,
            match=r"^Gemini transcription failed\.$"
        ):

            transcribe_audio(wav())


def test_voice_ui_requires_review_and_clears_on_new_order(conn):

    from pathlib import Path
    from streamlit.testing.v1 import AppTest

    db_file = Path(
        conn.execute("PRAGMA database_list").fetchone()[2]
    )

    fake_agent = MagicMock()

    fake_agent.start_order.return_value = {
        "outcome": "no_commit",
        "state": {},
        "agent_steps": []
    }

    with (

        patch("db.connection.db_path", return_value=db_file),

        patch("agent.create_gemini_llm"),

        patch("agent.OrderPilotAgent", return_value=fake_agent),

        patch("agent.HttpCourierClient"),

        patch("agent.sqlite_checkpointer"),

        patch("httpx.get", return_value=MagicMock(status_code=200)),

        patch(
            "ui.speech_to_text.transcribe_audio",
            return_value="بدي 2 كيلو كنافة"
        ) as speech,

    ):

        app = AppTest.from_file(
            Path(__file__).resolve().parents[1] / "ui/app.py",
            default_timeout=15
        ).run()

        assert not app.exception

        app.audio_input[0].set_value(
            ("order.wav", wav(), "audio/wav")
        ).run()

        assert not app.exception

        assert speech.call_count == 0

        app.button(key="transcribe_order").click().run()

        assert not app.exception

        assert app.text_area[0].value == "بدي 2 كيلو كنافة"

        assert speech.call_count == 1

        assert not fake_agent.start_order.called

        app.text_area[0].set_value(
            "بدي 3 كيلو كنافة"
        ).run()

        next(
            b for b in app.button
            if b.label == "Send to agent"
        ).click().run()

        assert fake_agent.start_order.call_args.args[0] == (
            "بدي 3 كيلو كنافة"
        )

        next(
            b for b in app.button
            if b.label == "New order"
        ).click().run()

        assert not app.exception

        assert app.text_area[0].value == ""

        assert app.audio_input[0].value is None