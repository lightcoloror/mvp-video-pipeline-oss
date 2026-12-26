import sys

import pytest

from video_creation_pipeline import _sentryblur_runner
from video_creation_pipeline.background_processing import (
    build_background_processing_plan,
)
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.reframe_detectors import detect_faces_with_mediapipe


def test_environment_skip_bypasses_local_model_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("MVP_SKIP_OPTIONAL_LOCAL_MODELS", "true")
    missing = tmp_path / "missing"
    assert build_background_processing_plan(
        missing, missing, missing, missing, missing, mode="blur", device="cpu"
    ) == {"status": "skipped", "component": "rvm", "reason": "disabled_by_environment"}
    assert detect_faces_with_mediapipe(missing, missing) == {
        "status": "skipped",
        "component": "mediapipe",
        "reason": "disabled_by_environment",
    }


def test_mediapipe_missing_weight_and_dependency_skip_only_when_opted_in(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.mp4"
    source.touch()
    model = tmp_path / "face.tflite"
    assert detect_faces_with_mediapipe(source, model, optional_local_fallback=True) == {
        "status": "skipped",
        "component": "mediapipe",
        "reason": "missing_model",
    }
    model.touch()
    monkeypatch.setitem(sys.modules, "mediapipe", None)
    assert detect_faces_with_mediapipe(source, model, optional_local_fallback=True) == {
        "status": "skipped",
        "component": "mediapipe",
        "reason": "missing_runtime_dependency",
    }
    with pytest.raises(
        ContractError, match="optional MediaPipe runtime is unavailable"
    ):
        detect_faces_with_mediapipe(source, model)


def test_sentryblur_runner_reports_missing_insightface(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["_sentryblur_runner.py", "faces"])
    monkeypatch.setattr(
        _sentryblur_runner,
        "_configure_provider_audit",
        lambda *, gpu_requested: "CPUExecutionProvider",
    )
    monkeypatch.setitem(sys.modules, "insightface.app", None)
    with pytest.raises(SystemExit) as exc:
        _sentryblur_runner.main()
    assert exc.value.code == 78
    assert "VIDEO_CREATION_SENTRYBLUR_DEPENDENCY_UNAVAILABLE" in capsys.readouterr().err
