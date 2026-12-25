from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from video_creation_pipeline.gateway_consumer import (
    build_tts_gateway_dispatch_plan,
    build_universal_gateway_doctor,
    execute_mvp_universal_capability,
    resolve_mvp_capability_route,
)
from video_creation_pipeline.tts_pipeline import TTS_CONFIG_SCHEMA, build_tts_job
from video_creation_pipeline.universal_gateway_bridge import (
    EXIT_AWAITING_HOST_AGENT,
    STANDALONE_ENV_VARS,
    TTS_GATEWAY_DISPATCH_PLAN_SCHEMA,
    UNIVERSAL_GATEWAY_DOCTOR_SCHEMA,
    UNIVERSAL_GATEWAY_RECEIPT_SCHEMA,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _sample_tts_job() -> dict:
    recipe = {
        "schema": "video_creation_pipeline.reference_recipe.v1",
        "shots": [
            {
                "shot_id": "shot-001",
                "start_s": 0,
                "end_s": 2,
                "script": "第一句话。第二句话。",
                "requirements": {},
            }
        ],
    }
    config = {
        "schema": TTS_CONFIG_SCHEMA,
        "intended_use": "research_noncommercial",
        "provider": {
            "id": "local-sherpa",
            "kind": "local_adapter",
            "model": "vits-zh",
            "source_commit": "77b89ee281cd479f5b1a787ada330dc975ca1f2a",
            "license_scope": "Apache-2.0",
            "commercial_use_allowed": True,
        },
        "voice_profile": {
            "profile_id": "speaker-a",
            "speaker_embedding_ref": "voices/speaker-a.json",
            "seed": 42,
            "temperature": 0.3,
            "top_p": 0.7,
            "top_k": 20,
        },
        "chunk_policy": {
            "max_chars": 140,
            "max_tokens": 180,
            "max_estimated_duration_s": 18,
            "chars_per_second": 4,
            "retry_limit": 3,
        },
        "run_registry": {
            "reference": "project-run-registry",
            "authoritative": True,
        },
    }
    return build_tts_job(recipe, config)


def test_standalone_doctor_and_tts_dispatch(monkeypatch) -> None:
    for env_name in STANDALONE_ENV_VARS.values():
        monkeypatch.delenv(env_name, raising=False)

    doc = build_universal_gateway_doctor(host_runtime="antigravity")
    assert doc["schema"] == UNIVERSAL_GATEWAY_DOCTOR_SCHEMA
    assert doc["real_provider_called"] is False
    assert doc["capabilities"]["text"]["mode"] == "host_agent"
    assert doc["capabilities"]["image_gen"]["mode"] == "host_agent"
    assert doc["capabilities"]["tts"]["mode"] == "online_api"

    claude = build_universal_gateway_doctor(host_runtime="claude_code")
    assert claude["capabilities"]["image_gen"]["mode"] == "online_api"

    sens = resolve_mvp_capability_route(
        "frame_review", host_runtime="antigravity", privacy_tier="sensitive"
    )
    assert sens["dispatch_target"] == "local"

    sens_override = resolve_mvp_capability_route(
        "frame_review",
        host_runtime="antigravity",
        privacy_tier="sensitive",
        allow_cloud_override=True,
    )
    assert sens_override["dispatch_target"] == "host_agent"

    strict_wins = resolve_mvp_capability_route(
        "frame_review",
        host_runtime="antigravity",
        privacy_tier="sensitive",
        strict_local=True,
        allow_cloud_override=True,
    )
    assert strict_wins["dispatch_target"] == "local"

    job = _sample_tts_job()
    local_plan = build_tts_gateway_dispatch_plan(job, strict_local=True)
    assert local_plan["schema"] == TTS_GATEWAY_DISPATCH_PLAN_SCHEMA
    assert local_plan["dispatch_target"] == "local"
    assert local_plan["provider_id"] == "sherpa-onnx"
    assert local_plan["automatic_local_cloud_fallback"] is False

    ag_text = resolve_mvp_capability_route("script", host_runtime="antigravity")
    assert ag_text["exit_code"] == EXIT_AWAITING_HOST_AGENT


def test_mpg_backed_loopback_execution(tmp_path: Path) -> None:
    pytest.importorskip("model_provider_gateway")
    from model_provider_gateway.capability_router import CapabilityRoutingStore
    from model_provider_gateway.mock_server import _minimal_wav_bytes, mock_server
    from model_provider_gateway.multimodal_execution import MultimodalHttpTransport
    from model_provider_gateway.universal_catalog import (
        UniversalOnboardingService,
        UniversalProfileStore,
    )

    class _MemorySecrets:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def get(self, name: str) -> str | None:
            return self.values.get(name)

        def set(self, name: str, value: str) -> None:
            self.values[name] = value

    secrets = _MemorySecrets()
    r_store = CapabilityRoutingStore(tmp_path)
    svc = UniversalOnboardingService(UniversalProfileStore(tmp_path), secrets)
    for use_case, cap, provider_id, preset_id, kind in (
        ("script", "text", "openai", "openai-gpt-5-6-luna", "text"),
        ("visual", "vision", "openai", "openai-gpt-5-6-luna", "image"),
        ("tts", "tts", "openai", "openai-gpt-4o-mini-tts", "text"),
        ("asr", "asr", "assemblyai", "assemblyai-universal-2", "audio"),
        ("ocr", "ocr", "mistral", "mistral-ocr-4-0", "image"),
        ("embedding", "embedding", "siliconflow", "siliconflow-bge-m3", "text"),
        ("cover", "image_gen", "openai", "openai-gpt-image-1", "text"),
    ):
        svc.onboard_provider(provider_id, preset_id=preset_id, api_key="synthetic-mvp-secret")
        r_store.bind_slot(
            cap,
            mode="online_api",
            provider_id=provider_id,
            preset_id=preset_id,
            max_cost_usd_per_call=1.0,
            daily_budget_usd=5.0,
        )
        if kind == "image":
            art = tmp_path / f"{use_case}.png"
            art.write_bytes(PNG_1X1)
        elif kind == "audio":
            art = tmp_path / f"{use_case}.wav"
            art.write_bytes(_minimal_wav_bytes())
        else:
            art = tmp_path / f"{use_case}.txt"
            art.write_text("synthetic oss mvp input", encoding="utf-8")

        with mock_server() as base_url:
            receipt = execute_mvp_universal_capability(
                use_case,
                prompt_text="Run synthetic OSS MVP check.",
                artifact_paths=[art],
                output_dir=tmp_path / f"out-{use_case}",
                state_dir=tmp_path,
                host_runtime="headless_online",
                authorized=True,
                max_cost_usd=0.25,
                secret_store=secrets,
                voice="alloy" if use_case == "tts" else None,
                transport=MultimodalHttpTransport.loopback_stub(base_url),
            )
        assert receipt["schema"] == UNIVERSAL_GATEWAY_RECEIPT_SCHEMA
        assert receipt["ok"] is True
        assert receipt["candidate_only"] is True
        assert receipt["mutates_timeline"] is False
        assert "synthetic-mvp-secret" not in json.dumps(receipt)
