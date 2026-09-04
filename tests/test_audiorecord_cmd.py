from datetime import datetime
from pathlib import Path

import numpy as np

import audiorecord_cmd
from audiorecord_cmd import ContinuousRecorder, has_input_device, main


BCM2835_HEADPHONES = {
    "name": "bcm2835 Headphones",
    "max_input_channels": 0,
    "max_output_channels": 8,
}

USB_MIC = {
    "name": "USB Audio",
    "max_input_channels": 1,
    "max_output_channels": 0,
}


def test_has_input_device_false_for_headphones_only() -> None:
    assert has_input_device([BCM2835_HEADPHONES]) is False


def test_has_input_device_true_when_input_present() -> None:
    assert has_input_device([BCM2835_HEADPHONES, USB_MIC]) is True


def test_main_exits_1_when_no_input_device(monkeypatch, capsys) -> None:
    monkeypatch.setattr(audiorecord_cmd, "has_input_device", lambda: False)
    code = main(["--duration", "1", "--filename", "recording.wav"])
    captured = capsys.readouterr()
    assert code == 1
    assert "No input audio device" in captured.err


def test_stop_recording_empty_does_not_claim_saved(tmp_path: Path, capsys) -> None:
    recorder = ContinuousRecorder(
        filename=str(tmp_path / "recording.wav"),
        duration=2,
        require_input=False,
        capture=lambda: (_ for _ in ()).throw(RuntimeError("should not capture")),
    )
    recorder.start_time = datetime.now()
    saved = recorder.stop_recording()
    captured = capsys.readouterr()
    assert saved is False
    assert "saved to" not in captured.out.lower()
    assert "Nothing was saved" in captured.out


def test_stop_file_ends_before_max_duration(tmp_path: Path) -> None:
    stop = tmp_path / "STOP"
    chunks = {"n": 0}

    def capture() -> np.ndarray:
        chunks["n"] += 1
        if chunks["n"] == 1:
            stop.write_text("stop\n")
        return np.zeros((32000, 1), dtype=np.float32)

    recorder = ContinuousRecorder(
        filename=str(tmp_path / "recording.wav"),
        duration=90,
        icao="ABC123",
        stop_file=str(stop),
        chunk_seconds=1,
        require_input=False,
        capture=capture,
    )
    recorder.start_recording()
    recorder.thread.join(timeout=5)
    saved = recorder.stop_recording()
    assert saved is True
    assert chunks["n"] == 1
    assert "ABC123" in recorder.filename
    assert "mean_" in recorder.filename
    assert "range_" in recorder.filename
    assert Path(recorder.filename).is_file()
