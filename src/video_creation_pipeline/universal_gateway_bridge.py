"""Universal 7-capability gateway bridge for the MVP video pipeline.

Works in two modes without modifying existing v1 `gateway_consumer.py` contracts:
  1. Standalone mode (no extra package): resolves the 6 host presets
     (`antigravity`, `codex`, `claude_code`, `cursor`, `headless_online`,
     `strict_local`) against standard single-provider environment variables.
  2. MPG-backed mode: when `model-provider-gateway` is installed, delegates
     routing, keyring reuse, `RC=11` handoffs, and loopback/authorized execution
     to `model-provider-gateway`.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from .contract_io import (
    artifact_reference,
    atomic_write_json,
    payload_sha256,
    read_json_object,
)
from .errors import ContractError
from .local_multimodal import (
    DEFAULT_LLAMA_ENDPOINT,
    build_local_multimodal_plan,
    validate_frame_manifest,
)
from .tts_pipeline import TTS_JOB_SCHEMA

UNIVERSAL_GATEWAY_DOCTOR_SCHEMA = "video_creation_pipeline.universal_gateway_doctor.v2"
UNIVERSAL_GATEWAY_RECEIPT_SCHEMA = "video_creation_pipeline.universal_gateway_receipt.v2"
MULTIMODAL_ROUTE_PLAN_SCHEMA = "video_creation_pipeline.multimodal_route_plan.v2"
TTS_GATEWAY_DISPATCH_PLAN_SCHEMA = "video_creation_pipeline.tts_gateway_dispatch_plan.v2"
EXIT_AWAITING_HOST_AGENT = 11

MVP_USE_CASE_TO_CAPABILITY: dict[str, str] = {
    "script": "text",
    "storyboard": "text",
    "narration": "text",
    "text": "text",
    "visual": "vision",
    "frame_review": "vision",
    "vision": "vision",
    "tts": "tts",
    "voiceover": "tts",
    "asr": "asr",
    "ocr": "ocr",
    "embedding": "embedding",
    "music_semantic": "embedding",
    "cover": "image_gen",
    "broll_image": "image_gen",
    "image_gen": "image_gen",
}

STANDALONE_ENV_VARS: dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "dashscope": "DASHSCOPE_API_KEY",
    "ark": "ARK_API_KEY",
    "siliconflow": "SILICONFLOW_API_KEY",
    "minimax": "MINIMAX_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "assemblyai": "ASSEMBLYAI_API_KEY",
}

_MVP_CORE_CAPABILITIES = ("text", "vision", "asr", "ocr", "tts", "embedding", "image_gen")

_STANDALONE_HOST_SLOTS: dict[str, dict[str, str]] = {
    "antigravity": {
        "text": "host_agent",
        "vision": "host_agent",
        "ocr": "host_agent",
        "image_gen": "host_agent",
        "asr": "online_api",
        "tts": "online_api",
        "embedding": "online_api",
    },
    "codex": {
        "text": "host_agent",
        "vision": "host_agent",
        "ocr": "host_agent",
        "image_gen": "host_agent",
        "asr": "online_api",
        "tts": "online_api",
        "embedding": "online_api",
    },
    "claude_code": {
        "text": "host_agent",
        "vision": "host_agent",
        "ocr": "host_agent",
        "image_gen": "online_api",
        "asr": "online_api",
        "tts": "online_api",
        "embedding": "online_api",
    },
    "cursor": {
        "text": "host_agent",
        "vision": "host_agent",
        "ocr": "host_agent",
        "image_gen": "online_api",
        "asr": "online_api",
        "tts": "online_api",
        "embedding": "online_api",
    },
    "headless_online": {cap: "online_api" for cap in _MVP_CORE_CAPABILITIES},
    "strict_local": {cap: "local" for cap in _MVP_CORE_CAPABILITIES},
}


def _shared(module: str) -> Any:
    try:
        return import_module(f"model_provider_gateway.{module}")
    except ImportError as exc:
        raise ContractError("model-provider-gateway is not installed or on PYTHONPATH") from exc


def _default_secret_store() -> Any | None:
    try:
        return _shared("secrets").KeyringSecretStore()
    except (ContractError, ImportError, OSError, RuntimeError, ValueError, KeyError, AttributeError):
        return None


def normalize_mvp_capability(use_case_or_capability: str) -> str:
    key = str(use_case_or_capability or "").strip().lower()
    if key not in MVP_USE_CASE_TO_CAPABILITY:
        raise ContractError(f"unsupported MVP use case/capability: {use_case_or_capability}")
    return MVP_USE_CASE_TO_CAPABILITY[key]


_ROUTING_MODES = ("local", "host_agent", "online_api")
_ROUTE_FIELDS = ("local_first_recommended", "privacy_advisory", "cloud_override_active", "detail")


@dataclass
class _RoutingSnapshot:
    state_dir: Path
    document: dict[str, Any]

    def load(self) -> dict[str, Any]:
        return self.document


def _host_preset(host_runtime: str | None) -> str | None:
    if not host_runtime:
        return None
    preset = host_runtime.strip().lower()
    if preset not in _STANDALONE_HOST_SLOTS:
        raise ContractError(f"unsupported host_runtime preset: {host_runtime}")
    return preset


def _routing_context(
    router: Any,
    state_dir: str | Path | None,
    capability: str,
    host_runtime: str | None,
    *,
    sensitive: bool,
) -> tuple[Any, str]:
    store = router.CapabilityRoutingStore(Path(state_dir) if state_dir is not None else None)
    preset = _host_preset(host_runtime)
    document = store.load()
    if preset is None:
        return _RoutingSnapshot(store.state_dir, document), document["host_agent_preset"]

    # Apply a requested runtime without rewriting persisted bindings.
    slot = document["slots"][capability]
    if not sensitive or (slot["mode"] != "local" and preset != document["host_agent_preset"]):
        slot["mode"] = router.HOST_AGENT_PRESETS[preset]["slot_modes"][capability]
    document["host_agent_preset"] = preset
    document["routing_revision"] = router.routing_revision(document)
    return _RoutingSnapshot(store.state_dir, document), preset


def _standalone_route(
    capability: str,
    *,
    host_runtime: str | None,
    strict_local: bool,
    privacy_tier: str,
    biometric_data: bool,
    allow_cloud_override: bool,
    override_mode: str | None,
    authorized: bool,
    max_cost_usd: float | None,
) -> dict[str, Any]:
    if privacy_tier not in ("public", "synthetic", "sensitive"):
        raise ValueError(f"unsupported privacy_tier: {privacy_tier}")
    if override_mode is not None and override_mode not in _ROUTING_MODES:
        raise ValueError(f"unsupported override_mode: {override_mode}")
    preset = _host_preset(host_runtime) or "antigravity"
    strict_local = strict_local or preset == "strict_local"
    sensitive = biometric_data or privacy_tier == "sensitive"
    cloud_override = allow_cloud_override and sensitive and not strict_local
    slot_mode = _STANDALONE_HOST_SLOTS[preset][capability]
    mode = override_mode or slot_mode
    base = {
        "capability": capability,
        "effective_mode": mode,
        "privacy_tier": "sensitive" if sensitive else privacy_tier,
        "allow_cloud_override": allow_cloud_override,
        "cloud_override_active": cloud_override,
        "automatic_fallback_allowed": False,
        "provider_id": None,
        "preset_id": None,
        "backend": "standalone",
    }
    if sensitive:
        base["local_first_recommended"] = True
        base["privacy_advisory"] = "Prefer local processing for sensitive or biometric data."

    reason = None
    detail = None
    if mode != "local" and (strict_local or (sensitive and not cloud_override)):
        reason = "privacy_requires_local"
        detail = (
            "Strict local routing requires a local slot."
            if strict_local
            else "Sensitive requests default to local. Enable cloud routing explicitly to opt in."
        )
    elif mode == "host_agent" and preset == "headless_online":
        reason = "host_agent_unavailable_in_headless_mode"
        detail = "This slot is bound to host_agent, which is unavailable in headless mode."
    elif mode == "host_agent" and sensitive and slot_mode != "host_agent":
        reason = "host_agent_capability_unsupported"
    elif mode == "online_api" and sensitive:
        if not authorized:
            reason = "authorization_required"
            detail = "Sensitive online routing requires authorized=True."
        elif max_cost_usd is None or not math.isfinite(max_cost_usd) or max_cost_usd <= 0:
            reason = "invalid_cost_ceiling"
            detail = "Sensitive online routing requires an explicit, finite, positive max_cost_usd."
    if reason:
        blocked = dict(base, status="blocked", reason=reason, dispatch_target=None, exit_code=2)
        if detail:
            blocked["detail"] = detail
        return blocked

    if mode == "online_api":
        provider = next(
            (pid for pid, env in STANDALONE_ENV_VARS.items() if os.environ.get(env, "").strip()),
            None,
        )
        if provider is None:
            return dict(
                base, status="needs_configuration", reason="credential_missing",
                dispatch_target=None, exit_code=2,
            )
        base["provider_id"] = provider
    return dict(
        base, status="ready", reason=None, dispatch_target=mode,
        exit_code=EXIT_AWAITING_HOST_AGENT if mode == "host_agent" else 0,
    )


def resolve_mvp_capability_route(
    use_case_or_capability: str,
    *,
    state_dir: str | Path | None = None,
    host_runtime: str | None = None,
    strict_local: bool = False,
    privacy_tier: str = "public",
    biometric_data: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
    secret_store: Any | None = None,
) -> dict[str, Any]:
    """Resolve one MVP use case via MPG when installed, else standalone."""
    capability = normalize_mvp_capability(use_case_or_capability)
    try:
        router_mod = _shared("capability_router")
        catalog_mod = _shared("universal_catalog")
    except ContractError:
        return _standalone_route(
            capability,
            host_runtime=host_runtime,
            strict_local=strict_local,
            privacy_tier=privacy_tier,
            biometric_data=biometric_data,
            allow_cloud_override=allow_cloud_override,
            override_mode=override_mode,
            authorized=authorized,
            max_cost_usd=max_cost_usd,
        )
    r_store, preset = _routing_context(
        router_mod, state_dir, capability, host_runtime,
        sensitive=biometric_data or privacy_tier == "sensitive",
    )
    eff_strict = strict_local or preset == "strict_local"
    p_store = catalog_mod.UniversalProfileStore(r_store.state_dir)
    s_store = secret_store if secret_store is not None else _default_secret_store()
    return router_mod.resolve_capability_route(
        capability,
        routing_store=r_store,
        profile_store=p_store,
        secret_store=s_store,
        privacy_tier=privacy_tier,
        biometric_data=biometric_data,
        host_agent_available=preset != "headless_online",
        strict_local=eff_strict,
        allow_cloud_override=allow_cloud_override,
        authorized=authorized,
        max_cost_usd=max_cost_usd,
        **({"override_mode": override_mode} if override_mode is not None else {}),
    )


def build_universal_gateway_doctor(
    *,
    state_dir: str | Path | None = None,
    host_runtime: str | None = None,
    secret_store: Any | None = None,
) -> dict[str, Any]:
    """Build a non-network readiness report across all 7 MVP capabilities."""
    backend = "model_provider_gateway"
    host_preset = host_runtime or "antigravity"
    routing_rev: str | None = None
    try:
        router_mod = _shared("capability_router")
        doc = router_mod.CapabilityRoutingStore(Path(state_dir) if state_dir else None).load()
        host_preset = host_runtime or doc["host_agent_preset"]
        routing_rev = doc["routing_revision"]
    except ContractError:
        backend = "standalone"

    capabilities_out: dict[str, dict[str, Any]] = {}
    for cap in _MVP_CORE_CAPABILITIES:
        decision = resolve_mvp_capability_route(
            cap,
            state_dir=state_dir,
            host_runtime=host_runtime,
            secret_store=secret_store,
        )
        capabilities_out[cap] = {
            "mode": decision.get("effective_mode"),
            "status": decision.get("status"),
            "reason": decision.get("reason"),
            "dispatch_target": decision.get("dispatch_target"),
            "provider_id": decision.get("provider_id"),
            "preset_id": decision.get("preset_id"),
        }
    return {
        "schema": UNIVERSAL_GATEWAY_DOCTOR_SCHEMA,
        "backend": backend,
        "host_preset": host_preset,
        "routing_revision": routing_rev,
        "capabilities": capabilities_out,
        "real_provider_called": False,
        "automatic_fallback_allowed": False,
    }


def execute_mvp_universal_capability(
    use_case_or_capability: str,
    *,
    prompt_text: str = "",
    artifact_paths: Iterable[str | Path] = (),
    output_dir: str | Path,
    state_dir: str | Path | None = None,
    host_runtime: str | None = None,
    strict_local: bool = False,
    privacy_tier: str = "public",
    biometric_data: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
    transport: Any | None = None,
    ledger_path: str | Path | None = None,
    secret_store: Any | None = None,
    voice: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Execute one MVP use case via MPG and write a hashed candidate-only receipt."""
    capability = normalize_mvp_capability(use_case_or_capability)
    router_mod = _shared("capability_router")
    catalog_mod = _shared("universal_catalog")
    exec_mod = _shared("multimodal_execution")
    r_store, preset = _routing_context(
        router_mod, state_dir, capability, host_runtime,
        sensitive=biometric_data or privacy_tier == "sensitive",
    )
    eff_strict = strict_local or preset == "strict_local"
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    p_store = catalog_mod.UniversalProfileStore(r_store.state_dir)
    s_store = secret_store if secret_store is not None else _default_secret_store()
    instruction = prompt_text or f"Execute MVP task: {use_case_or_capability}"
    if voice:
        instruction = f"{instruction}\n[voice={voice}]"

    result = exec_mod.execute_capability_via_router(
        capability=capability,
        consumer_id="mvp_video_pipeline",
        task=str(use_case_or_capability),
        instruction=instruction,
        artifacts=tuple(artifact_paths),
        output_dir=out_dir,
        routing_store=r_store,
        profile_store=p_store,
        secret_store=s_store,
        data_type="mvp_input",
        privacy_tier=privacy_tier,
        biometric_data=biometric_data,
        host_agent_available=preset != "headless_online",
        strict_local=eff_strict,
        allow_cloud_override=allow_cloud_override,
        authorized=authorized,
        max_cost_usd=(
            max_cost_usd if max_cost_usd is not None or biometric_data or privacy_tier == "sensitive"
            else 0.0
        ),
        request_id=request_id,
        transport=transport,
        ledger_path=ledger_path,
        **({"override_mode": override_mode} if override_mode is not None else {}),
    )
    receipt: dict[str, Any] = {
        "schema": UNIVERSAL_GATEWAY_RECEIPT_SCHEMA,
        "use_case": str(use_case_or_capability),
        "capability": capability,
        "ok": bool(result.get("ok")),
        "status": result.get("status"),
        "exit_code": int(result.get("exit_code", 2)),
        "dispatch_target": result.get("dispatch_target"),
        "candidate_only": True,
        "mutates_timeline": False,
        "automatic_fallback": False,
        "gateway_result": result,
    }
    metadata = result["metadata"]
    receipt["cloud_override_active"] = bool(
        metadata.get("local_first_recommended") and allow_cloud_override and not eff_strict
    )
    for field in ("local_first_recommended", "privacy_advisory"):
        if field in metadata:
            receipt[field] = metadata[field]
    if result.get("error_message"):
        receipt["detail"] = result["error_message"]
    receipt["receipt_sha256"] = payload_sha256(receipt, "receipt_sha256")
    atomic_write_json(receipt, out_dir / "universal-gateway-receipt.json")
    return receipt


def build_multimodal_route_plan(
    frame_manifest_path: str | Path,
    prompt_path: str | Path,
    *,
    state_dir: str | Path | None = None,
    host_runtime: str | None = None,
    strict_local: bool = False,
    privacy_tier: str = "public",
    biometric_data: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
    model_path: str | Path | None = None,
    prompt_version: str = "v2",
    endpoint: str | None = None,
    secret_store: Any | None = None,
) -> dict[str, Any]:
    """Build a vision route plan choosing `local`, `host_agent` (RC=11), or `online_api`."""
    decision = resolve_mvp_capability_route(
        "frame_review",
        state_dir=state_dir,
        host_runtime=host_runtime,
        strict_local=strict_local,
        privacy_tier=privacy_tier,
        biometric_data=biometric_data,
        allow_cloud_override=allow_cloud_override,
        override_mode=override_mode,
        authorized=authorized,
        max_cost_usd=max_cost_usd,
        secret_store=secret_store,
    )
    target = decision.get("dispatch_target")
    if target == "local":
        if model_path is None:
            raise ContractError("local multimodal route requires model_path")
        plan = build_local_multimodal_plan(
            frame_manifest_path,
            prompt_path,
            model_path,
            prompt_version=prompt_version,
            endpoint=endpoint or DEFAULT_LLAMA_ENDPOINT,
        )
        plan.update({field: decision[field] for field in _ROUTE_FIELDS if field in decision})
        plan["plan_sha256"] = payload_sha256(plan, "plan_sha256")
        return plan

    frame_p = Path(frame_manifest_path).expanduser().resolve()
    prompt_p = Path(prompt_path).expanduser().resolve()
    manifest = read_json_object(frame_p, "frame manifest")
    validate_frame_manifest(manifest)

    plan: dict[str, Any] = {
        "schema": MULTIMODAL_ROUTE_PLAN_SCHEMA,
        "execution_mode": str(decision.get("effective_mode") or ""),
        "status": decision.get("status"),
        "reason": decision.get("reason"),
        "source_frames": artifact_reference(frame_p, "frame manifest"),
        "prompt": artifact_reference(prompt_p, "multimodal prompt"),
        "prompt_version": str(prompt_version),
        "frame_artifacts": [
            {"frame_id": row["frame_id"], "artifact": dict(row["artifact"])}
            for row in manifest["frames"]
        ],
        "handoff_exit_code": EXIT_AWAITING_HOST_AGENT if target == "host_agent" else None,
        "provider_id": decision.get("provider_id"),
        "preset_id": decision.get("preset_id"),
        "requires_explicit_authorization": target == "online_api",
        "candidate_only": True,
        "mutates_timeline": False,
        "automatic_fallback": False,
    }
    plan.update({field: decision[field] for field in _ROUTE_FIELDS if field in decision})
    plan["plan_sha256"] = payload_sha256(plan, "plan_sha256")
    return plan


def build_tts_gateway_dispatch_plan(
    tts_job: dict[str, Any],
    *,
    state_dir: str | Path | None = None,
    host_runtime: str | None = None,
    strict_local: bool = False,
    privacy_tier: str = "public",
    biometric_data: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
    secret_store: Any | None = None,
) -> dict[str, Any]:
    """Map validated TTS job chunks onto explicit `online_api` or `local` dispatch targets."""
    if not isinstance(tts_job, dict) or tts_job.get("schema") != TTS_JOB_SCHEMA:
        raise ContractError(f"TTS dispatch plan requires {TTS_JOB_SCHEMA}")
    decision = resolve_mvp_capability_route(
        "tts",
        state_dir=state_dir,
        host_runtime=host_runtime,
        strict_local=strict_local,
        privacy_tier=privacy_tier,
        biometric_data=biometric_data,
        allow_cloud_override=allow_cloud_override,
        override_mode=override_mode,
        authorized=authorized,
        max_cost_usd=max_cost_usd,
        secret_store=secret_store,
    )
    target = decision.get("dispatch_target")
    if target is None and not (decision.get("local_first_recommended") or override_mode):
        target = "local"
    provider_id = decision.get("provider_id")
    preset_id = decision.get("preset_id")
    chunks_out = [
        {
            "chunk_id": row["chunk_id"],
            "input_sha256": row["input_sha256"],
            "idempotency_key": row["idempotency_key"],
            "normalized_text": row["normalized_text"],
            "dispatch_target": target,
            "provider_id": "sherpa-onnx" if target == "local" else provider_id,
            "preset_id": preset_id if target == "online_api" else None,
        }
        for row in tts_job.get("chunks") or []
    ]
    plan: dict[str, Any] = {
        "schema": TTS_GATEWAY_DISPATCH_PLAN_SCHEMA,
        "run_id": tts_job["run_id"],
        "tts_job_sha256": tts_job["job_sha256"],
        "routing_status": decision.get("status"),
        "dispatch_target": target,
        "provider_id": "sherpa-onnx" if target == "local" else provider_id,
        "preset_id": preset_id if target == "online_api" else None,
        "chunks": chunks_out,
        "candidate_only": True,
        "automatic_local_cloud_fallback": False,
        "tts_executed": False,
    }
    plan.update({field: decision[field] for field in _ROUTE_FIELDS if field in decision})
    plan["dispatch_plan_sha256"] = payload_sha256(plan, "dispatch_plan_sha256")
    return plan


__all__ = [
    "EXIT_AWAITING_HOST_AGENT",
    "MULTIMODAL_ROUTE_PLAN_SCHEMA",
    "MVP_USE_CASE_TO_CAPABILITY",
    "STANDALONE_ENV_VARS",
    "TTS_GATEWAY_DISPATCH_PLAN_SCHEMA",
    "UNIVERSAL_GATEWAY_DOCTOR_SCHEMA",
    "UNIVERSAL_GATEWAY_RECEIPT_SCHEMA",
    "build_multimodal_route_plan",
    "build_tts_gateway_dispatch_plan",
    "build_universal_gateway_doctor",
    "execute_mvp_universal_capability",
    "normalize_mvp_capability",
    "resolve_mvp_capability_route",
]
