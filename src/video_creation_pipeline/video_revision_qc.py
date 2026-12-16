"""Modification impact preview and comprehensive pre-selection QC for video revision."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .audio_edit_quality import inspect_pcm_levels
from .audio_mastering import (
    measure_final_audio,
    validate_audio_mastering_output_verification,
)
from .contract_io import (
    artifact_reference,
    atomic_write_json,
    payload_sha256,
    read_json_object,
    validate_artifact_reference,
)
from .errors import ContractError
from .execution_receipts import (
    execute_ffmpeg_with_receipt,
    probe_media_metadata,
    validate_ffmpeg_execution_receipt,
)
from .insurance_content_gate import (
    build_insurance_content_scan_request,
    default_insurance_policy_path,
    run_insurance_content_scan,
    validate_insurance_content_policy_pack,
    validate_insurance_content_scan_report,
)
from .music_pipeline import _load_srt_subtitles, validate_music_edit_plan
from .music_timing_qa import validate_music_timing_qa_report
from .production_strategy import build_audio_mastering_plan, write_production_strategy_contract
from .subtitle_readability import subtitle_layout, units
from .technical_qa import (
    _subtitle_metrics,
    build_technical_qa_report,
    validate_technical_qa_report,
    write_technical_qa_report,
)
from .video_revision import (
    _lock_reference,
    _media_shape,
    _validate_board,
    board_status,
    compare_boards,
)

IMPACT_PREVIEW_SCHEMA = "video_creation_pipeline.video_revision_impact_preview.v1"
QC_REPORT_SCHEMA = "video_creation_pipeline.video_revision_qc_report.v1"

FEEDBACK_LAYERS = {
    "subtitles",
    "music",
    "audio_mix",
    "transition",
    "assembly",
    "shot",
    "look",
    "script",
}

_AV_SYNC_TOLERANCE_S = 0.25
_PAIR_DURATION_TOLERANCE_S = 0.10


def _read_bound(ref: dict[str, Any], label: str) -> dict[str, Any]:
    return read_json_object(_lock_reference(ref, label), label)


def _seal(payload: dict[str, Any], sha_field: str) -> dict[str, Any]:
    payload[sha_field] = payload_sha256(payload, sha_field)
    return payload


def _parse_iso_timestamp(value: str | None) -> datetime:
    if value is None or not str(value).strip():
        return datetime.now(timezone.utc).replace(microsecond=0)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("check timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ContractError("check timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).replace(microsecond=0)


def _artifact_changed(before_ref: dict[str, Any] | None, after_path: str | Path | None) -> tuple[bool, dict[str, Any] | None]:
    if after_path is None:
        return False, before_ref
    after_ref = artifact_reference(after_path, "revised artifact")
    _lock_reference(after_ref, "revised artifact")
    if before_ref is None:
        return True, after_ref
    _lock_reference(before_ref, "previous artifact")
    return before_ref["sha256"] != after_ref["sha256"], after_ref


def _parse_feedback(feedback_path: str | Path | None, known_scenes: set[str] | None) -> dict[str, Any]:
    if feedback_path is None:
        return {
            "reference": None,
            "summary": "",
            "layers": set(),
            "shot_targets": set(),
            "reasons": [],
        }
    ref = artifact_reference(feedback_path, "revision feedback")
    payload = _read_bound(ref, "revision feedback")
    changes = payload.get("changes")
    if not isinstance(changes, list) or not changes:
        raise ContractError("revision feedback requires a non-empty changes list")
    layers: set[str] = set()
    shot_targets: set[str] = set()
    reasons: list[str] = []
    for item in changes:
        if not isinstance(item, dict):
            raise ContractError("revision feedback entry must be an object")
        layer = str(item.get("layer") or "").strip()
        if layer not in FEEDBACK_LAYERS:
            raise ContractError(f"unsupported revision feedback layer: {layer}")
        layers.add(layer)
        reason = str(item.get("reason") or "").strip()
        if reason:
            reasons.append(f"{layer}: {reason}")
        scene_ids = item.get("scene_ids")
        if layer in {"shot", "look"}:
            if not isinstance(scene_ids, list) or not scene_ids:
                raise ContractError(f"feedback layer '{layer}' requires explicit scene_ids")
            for raw_id in scene_ids:
                sid = str(raw_id or "").strip()
                if not sid:
                    raise ContractError("feedback scene_ids must be non-empty")
                if known_scenes is not None and sid not in known_scenes:
                    raise ContractError(f"feedback targets unknown scene: {sid}")
                shot_targets.add(sid)
    return {
        "reference": ref,
        "summary": str(payload.get("summary") or "").strip(),
        "layers": layers,
        "shot_targets": shot_targets,
        "reasons": reasons,
    }


def _select_look_changes(
    board: dict[str, Any],
    story_ref: dict[str, Any],
    project_id: str | None,
    previous_looks: dict[str, Any] | None,
    options_path: str | Path | None,
    approval_path: str | Path | None,
) -> set[str]:
    if not options_path and not approval_path:
        return set()
    if not options_path or not approval_path:
        raise ContractError("creative options and operator approval are both required")
    from .creative_gates import validate_approval_record

    option_ref = artifact_reference(options_path, "creative options")
    options = _read_bound(option_ref, "creative options")
    approval_ref = artifact_reference(approval_path, "creative approval")
    approval = _read_bound(approval_ref, "creative approval")
    validate_approval_record(approval)
    if (
        options.get("sha256") != payload_sha256(options, "sha256")
        or (project_id is not None and options.get("project_id") != project_id)
        or options.get("script") != board["script"]
        or approval["target"] != "storyboard"
        or approval["artifact"] != option_ref
    ):
        raise ContractError("creative choice must confirm this project's current script and options")
    attachments = {item["role"]: item["artifact"] for item in approval["attachments"]}
    selected_story = attachments.pop("story", None)
    if selected_story != story_ref or selected_story not in options["stories"]:
        raise ContractError("operator must select the exact story from current options")
    changed: set[str] = set()
    prev_map = previous_looks or {}
    for item in board_status(board, validate_candidates=False)["shots"]:
        sid = item["scene_id"]
        chosen = attachments.pop(f"look:{sid}", None)
        if (item["reference_assets"] or chosen) and (
            chosen not in item["reference_assets"] or chosen not in options["looks"]
        ):
            raise ContractError(f"operator must select a bound look for {sid}")
        if prev_map.get(sid) != chosen:
            changed.add(sid)
    if attachments:
        raise ContractError("creative approval contains unrecognized attachments")
    return changed


def preview_revision_impact(
    *,
    before_board_path: str | Path | None = None,
    after_board_path: str | Path | None = None,
    project_state: dict[str, Any] | None = None,
    project_ref: dict[str, Any] | None = None,
    after_story_path: str | Path | None = None,
    after_creative_options_path: str | Path | None = None,
    after_creative_approval_path: str | Path | None = None,
    after_intake_path: str | Path | None = None,
    feedback_path: str | Path | None = None,
    before_srt_path: str | Path | None = None,
    after_srt_path: str | Path | None = None,
    before_master_path: str | Path | None = None,
    after_master_path: str | Path | None = None,
    before_music_plan_path: str | Path | None = None,
    after_music_plan_path: str | Path | None = None,
) -> dict[str, Any]:
    """Predict which shot, assembly, music, subtitle, and QC layers require rebuild."""
    before_board: dict[str, Any] | None = None
    before_board_ref: dict[str, Any] | None = None
    before_srt_ref = artifact_reference(before_srt_path, "previous subtitles") if before_srt_path else None
    before_master_ref = artifact_reference(before_master_path, "previous clean master") if before_master_path else None
    before_music_ref = artifact_reference(before_music_plan_path, "previous music plan") if before_music_plan_path else None
    before_intake_ref = project_state.get("intake") if project_state else None
    before_story_ref = project_state.get("story") if project_state else None

    if project_state is not None:
        before_board_ref = project_state["board"]
        before_board = _read_bound(before_board_ref, "shot board")
        for row in before_board["shots"]:
            row["candidate"] = project_state["jobs"][row["scene_id"]]["candidate"]
        before_board["sha256"] = payload_sha256(before_board, "sha256")
        if project_state.get("assembly"):
            pair = _read_bound(project_state["assembly"]["pair"], "subtitle review pair")
            if before_srt_ref is None:
                before_srt_ref = pair["reviewed_subtitles"]
            if before_master_ref is None:
                before_master_ref = pair["source_clean_master"]
    elif before_board_path is not None:
        before_board_ref = artifact_reference(before_board_path, "previous shot board")
        before_board = _read_bound(before_board_ref, "previous shot board")
        _validate_board(before_board)

    known_scenes = {row["scene_id"] for row in before_board["shots"]} if before_board else None
    after_board: dict[str, Any] | None = None
    after_board_ref: dict[str, Any] | None = None
    if after_board_path is not None:
        after_board_ref = artifact_reference(after_board_path, "revised shot board")
        after_board = _read_bound(after_board_ref, "revised shot board")
        _validate_board(after_board, validate_candidates=False)
        if known_scenes is not None:
            known_scenes = known_scenes | {row["scene_id"] for row in after_board["shots"]}
        else:
            known_scenes = {row["scene_id"] for row in after_board["shots"]}

    feedback = _parse_feedback(feedback_path, known_scenes)

    if after_intake_path is not None:
        from .video_upstream_intake import validate_insurance_intake

        intake_doc = read_json_object(after_intake_path, "revised insurance creative intake")
        validate_insurance_intake(
            intake_doc,
            expected_project_id=project_state["project_id"] if project_state else None,
            expected_synthetic_only=project_state["synthetic_only"] if project_state else None,
        )
    if after_srt_path is not None:
        _load_srt_subtitles(after_srt_path)
    if after_master_path is not None:
        _media_shape(probe_media_metadata(after_master_path))
    if after_music_plan_path is not None:
        validate_music_edit_plan(read_json_object(after_music_plan_path, "revised music edit plan"))

    intake_changed, after_intake_ref = _artifact_changed(before_intake_ref, after_intake_path)
    story_changed, after_story_ref = _artifact_changed(before_story_ref, after_story_path)
    srt_changed, after_srt_ref = _artifact_changed(before_srt_ref, after_srt_path)
    master_changed, after_master_ref = _artifact_changed(before_master_ref, after_master_path)
    music_plan_changed, after_music_ref = _artifact_changed(before_music_ref, after_music_plan_path)

    shot_delta: dict[str, Any] | None = None
    shots_to_regenerate: set[str] = set(feedback["shot_targets"])
    removed_shots: list[str] = []
    reusable_shots: list[str] = []
    script_changed = "script" in feedback["layers"]
    shot_order_changed = False
    look_changed: set[str] = set()

    effective_options_path = after_creative_options_path or (
        ((project_state.get("creative") or {}).get("options") or {}).get("path") if project_state else None
    )
    target_board = after_board if after_board is not None else before_board
    if (after_creative_options_path or after_creative_approval_path) and target_board is not None:
        if after_story_path:
            story_ref = artifact_reference(after_story_path, "story")
        elif after_creative_approval_path:
            approval_doc = read_json_object(after_creative_approval_path, "creative approval")
            story_att = next(
                (item.get("artifact") for item in approval_doc.get("attachments") or [] if isinstance(item, dict) and item.get("role") == "story"),
                None,
            )
            story_ref = story_att or (project_state["story"] if project_state else None)
            if story_ref is not None and project_state and story_ref != project_state["story"]:
                story_changed = True
                after_story_ref = story_ref
        else:
            story_ref = project_state["story"] if project_state else None
        if story_ref is None:
            raise ContractError("story path is required when checking creative look changes")
        _lock_reference(story_ref, "story")
        look_changed = _select_look_changes(
            target_board,
            story_ref,
            project_state["project_id"] if project_state else None,
            (project_state.get("creative") or {}).get("looks") if project_state else None,
            effective_options_path,
            after_creative_approval_path,
        )

    if before_board is not None and after_board is not None:
        shot_delta = compare_boards(before_board, after_board)
        script_changed = script_changed or shot_delta["script_changed"]
        shot_order_changed = shot_delta["shot_order_changed"]
        for row in shot_delta["shots"]:
            sid = row["scene_id"]
            has_candidate = (project_state["jobs"].get(sid) or {}).get("candidate") is not None if project_state else False
            if row["status"] in {"needs_rework", "new_shot"} or sid in look_changed or (story_changed and has_candidate):
                shots_to_regenerate.add(sid)
            elif row["status"] == "removed":
                removed_shots.append(sid)
            elif row["status"] == "reusable_candidate" and sid not in shots_to_regenerate:
                reusable_shots.append(sid)
    elif before_board is not None:
        for row in before_board["shots"]:
            sid = row["scene_id"]
            has_candidate = row.get("candidate") is not None
            if sid in look_changed or (story_changed and has_candidate):
                shots_to_regenerate.add(sid)
            elif sid not in shots_to_regenerate and has_candidate:
                reusable_shots.append(sid)

    ordered_regen = sorted(shots_to_regenerate)
    ordered_reusable = sorted(reusable_shots)
    ordered_removed = sorted(removed_shots)
    existing_subs = (project_state.get("child_substitutions") or {}) if project_state else {}
    child_safety_recheck_scenes = sorted(
        sid
        for sid in existing_subs
        if sid in shots_to_regenerate or sid in look_changed or story_changed or intake_changed
    )

    music_layer_changed = bool(music_plan_changed or ({"music", "audio_mix"} & feedback["layers"]))
    assembly_layer_changed = bool(
        master_changed
        or ({"transition", "assembly"} & feedback["layers"])
        or ordered_regen
        or ordered_removed
        or shot_order_changed
    )
    subtitle_layer_changed = bool(srt_changed or ("subtitles" in feedback["layers"]) or assembly_layer_changed)
    music_ducking_recompute = bool(music_layer_changed or (assembly_layer_changed and (before_music_ref or after_music_ref)))

    any_change = bool(
        ordered_regen
        or ordered_removed
        or shot_order_changed
        or script_changed
        or story_changed
        or intake_changed
        or look_changed
        or assembly_layer_changed
        or music_ducking_recompute
        or subtitle_layer_changed
    )
    has_fresh_qc = bool(
        project_state
        and project_state.get("qc")
        and project_state.get("assembly")
        and project_state["qc"].get("pair_sha256") == project_state["assembly"]["pair"]["sha256"]
    )
    qc_rerun_required = bool(any_change or not has_fresh_qc)
    delivery_invalidated = bool(project_state and project_state.get("delivery") and any_change)

    if ordered_regen or ordered_removed or shot_order_changed:
        impact_scope = "shot_regeneration_required"
        estimated_rework = "selective_shot_rework_and_rebuild"
    elif script_changed or story_changed or intake_changed:
        impact_scope = "script_review_required"
        estimated_rework = "script_to_board_review"
    elif any_change:
        impact_scope = "local_recompute_only"
        estimated_rework = "local_render_and_qc_only"
    else:
        impact_scope = "none"
        estimated_rework = "none"

    recommended_actions: list[str] = []
    if story_changed or look_changed or intake_changed:
        if after_board_ref is not None:
            recommended_actions.append("project revise")
        elif after_creative_approval_path is not None:
            recommended_actions.append("project reselect")
    elif ordered_regen or ordered_removed or shot_order_changed or script_changed:
        if after_board_ref is not None:
            recommended_actions.append("project revise")
    if child_safety_recheck_scenes:
        recommended_actions.append("project substitute-child (re-verify child-shot substitutions)")
    if ordered_regen:
        recommended_actions.append("project record --event rework / prepare-shot / import-shot")
    if assembly_layer_changed and ordered_regen:
        recommended_actions.append("rebuild clean master from updated shots")
    elif assembly_layer_changed and not ordered_regen:
        recommended_actions.append("rebuild clean master locally (no shot regeneration)")
    if music_ducking_recompute:
        recommended_actions.append("recompute music mix and ducking QA")
    if subtitle_layer_changed:
        recommended_actions.append("project export (re-render subtitle review pair)")
    if qc_rerun_required:
        recommended_actions.append("project qc (pre-selection comprehensive QC)")
    if delivery_invalidated or qc_rerun_required:
        recommended_actions.append("project bind-delivery (after QC passes)")

    payload: dict[str, Any] = {
        "schema": IMPACT_PREVIEW_SCHEMA,
        "preview_only": True,
        "mutates_project": False,
        "publish_authorized": False,
        "confirmation_required": any_change,
        "impact_scope": impact_scope,
        "estimated_rework": estimated_rework,
        "inputs": {
            "project": project_ref,
            "before_intake": before_intake_ref,
            "after_intake": after_intake_ref,
            "before_story": before_story_ref,
            "after_story": after_story_ref,
            "before_board": before_board_ref,
            "after_board": after_board_ref,
            "feedback": feedback["reference"],
            "before_subtitles": before_srt_ref,
            "after_subtitles": after_srt_ref,
            "before_clean_master": before_master_ref,
            "after_clean_master": after_master_ref,
            "before_music_plan": before_music_ref,
            "after_music_plan": after_music_ref,
        },
        "recompute_layers": {
            "shot_regeneration_required": bool(ordered_regen or ordered_removed),
            "shots_to_regenerate": ordered_regen,
            "reusable_shots": ordered_reusable,
            "removed_shots": ordered_removed,
            "shot_order_changed": shot_order_changed,
            "script_changed": script_changed,
            "intake_changed": intake_changed,
            "story_changed": story_changed,
            "look_changed_scenes": sorted(look_changed),
            "child_safety_recheck_scenes": child_safety_recheck_scenes,
            "clean_master_rebuild_required": assembly_layer_changed,
            "music_or_ducking_recompute_required": music_ducking_recompute,
            "subtitle_realign_or_rebuild_required": subtitle_layer_changed,
            "qc_rerun_required": qc_rerun_required,
            "delivery_binding_invalidated": delivery_invalidated,
        },
        "feedback_summary": feedback["summary"],
        "feedback_reasons": feedback["reasons"],
        "shot_comparison": shot_delta,
        "recommended_actions": recommended_actions,
    }
    return _seal(payload, "preview_sha256")


def validate_impact_preview(payload: dict[str, Any]) -> None:
    if payload.get("schema") != IMPACT_PREVIEW_SCHEMA:
        raise ContractError("unsupported revision impact preview schema")
    if payload.get("preview_sha256") != payload_sha256(payload, "preview_sha256"):
        raise ContractError("revision impact preview integrity check failed")
    if (
        payload.get("preview_only") is not True
        or payload.get("mutates_project") is not False
        or payload.get("publish_authorized") is not False
    ):
        raise ContractError("revision impact preview authority boundary is invalid")
    inputs = payload.get("inputs")
    if not isinstance(inputs, dict):
        raise ContractError("revision impact preview inputs are invalid")
    for key, label in (
        ("project", "project revision"),
        ("before_intake", "previous insurance creative intake"),
        ("after_intake", "revised insurance creative intake"),
        ("before_story", "previous story"),
        ("after_story", "revised story"),
        ("before_board", "previous shot board"),
        ("after_board", "revised shot board"),
        ("feedback", "revision feedback"),
        ("before_subtitles", "previous subtitles"),
        ("after_subtitles", "revised subtitles"),
        ("before_clean_master", "previous clean master"),
        ("after_clean_master", "revised clean master"),
        ("before_music_plan", "previous music plan"),
        ("after_music_plan", "revised music plan"),
    ):
        ref = inputs.get(key)
        if ref is not None:
            _lock_reference(ref, label)


def _stream_duration_alignment(metadata: dict[str, Any]) -> dict[str, Any]:
    streams = metadata.get("streams") or []
    videos = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    container_dur = float(metadata["format"]["duration"])
    v_dur = _optional_stream_duration(videos[0]) if videos else None
    a_dur = _optional_stream_duration(audios[0]) if audios else None
    if not audios:
        return {
            "audio_stream_present": False,
            "container_duration_s": round(container_dur, 4),
            "video_stream_duration_s": v_dur,
            "audio_stream_duration_s": None,
            "av_duration_delta_s": None,
            "av_sync_status": "untested",
            "reason": "no_audio_stream_in_media",
        }
    if v_dur is None or a_dur is None:
        return {
            "audio_stream_present": True,
            "container_duration_s": round(container_dur, 4),
            "video_stream_duration_s": v_dur,
            "audio_stream_duration_s": a_dur,
            "av_duration_delta_s": None,
            "av_sync_status": "untested",
            "reason": "stream_duration_missing_from_ffprobe",
        }
    delta = round(abs(v_dur - a_dur), 4)
    return {
        "audio_stream_present": True,
        "container_duration_s": round(container_dur, 4),
        "video_stream_duration_s": v_dur,
        "audio_stream_duration_s": a_dur,
        "av_duration_delta_s": delta,
        "av_sync_status": "passed" if delta <= _AV_SYNC_TOLERANCE_S else "failed",
        "tolerance_s": _AV_SYNC_TOLERANCE_S,
    }


def _optional_stream_duration(stream: dict[str, Any]) -> float | None:
    raw = stream.get("duration")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return round(val, 4) if val > 0 else None


def _evaluate_subtitles(
    srt_path: Path,
    duration_s: float,
    spoken_edit_plan_path: Path | None,
) -> dict[str, Any]:
    cues, _ = _load_srt_subtitles(srt_path)
    metrics = _subtitle_metrics(srt_path, duration_s)
    readability_warnings: list[dict[str, Any]] = []
    layout_failures: list[str] = []
    for index, cue in enumerate(cues, start=1):
        cue_duration = cue["end_s"] - cue["start_s"]
        if cue_duration <= 0:
            layout_failures.append(f"cue_{index}:non_positive_duration")
            continue
        try:
            # Measure layout against default 1080-width 18-unit line limit without shrinking font.
            width_units = units(cue["text"].replace("\n", ""))
            max_units = 18.0
            if "\n" not in cue["text"] and width_units > max_units:
                layout = subtitle_layout(
                    cue["text"],
                    duration_s=cue_duration,
                    review={"readability_checked": True, "evidence": "qc_auto_probe"},
                    max_line_units=max_units,
                )
            else:
                layout = subtitle_layout(
                    cue["text"],
                    duration_s=cue_duration,
                    review={"readability_checked": True, "evidence": "qc_auto_probe"},
                    max_line_units=max(max_units, max(units(line) for line in cue["text"].split("\n"))),
                )
            if layout["warnings"]:
                readability_warnings.append({"cue_index": index, "warnings": layout["warnings"]})
        except ContractError as exc:
            layout_failures.append(f"cue_{index}:{exc}")

    speech_alignment: dict[str, Any] = {
        "status": "untested",
        "reason": "no_verified_word_alignment_measurement",
    }
    plan_bounds = {"status": "untested", "reason": "spoken_edit_plan_not_provided"}
    if spoken_edit_plan_path is not None:
        plan = read_json_object(spoken_edit_plan_path, "spoken edit plan")
        from .spoken_rough_cut import validate_spoken_edit_plan

        validate_spoken_edit_plan(plan)
        expected_duration = round(sum(float(seg["duration_s"]) for seg in plan["nle_segments"]), 4)
        max_cue_end = max((cue["end_s"] for cue in cues), default=0.0)
        aligned = bool(cues) and max_cue_end <= expected_duration + _PAIR_DURATION_TOLERANCE_S
        plan_bounds = {
            "status": "passed" if aligned else "failed",
            "expected_spoken_duration_s": expected_duration,
            "max_cue_end_s": round(max_cue_end, 4),
        }

    structural_ok = (
        metrics["exists"]
        and metrics["cue_count"] > 0
        and metrics["invalid_cue_count"] == 0
        and metrics["overlap_count"] == 0
        and metrics["out_of_bounds_count"] == 0
        and metrics["longest_line_chars"] <= 80
        and plan_bounds["status"] != "failed"
    )
    status = "passed" if structural_ok else "failed"
    if structural_ok and (readability_warnings or layout_failures):
        status = "warning"
    return {
        "id": "subtitle_bounds_overlap_and_readability",
        "status": status,
        "blocking": True,
        "evidence_status": "verified" if structural_ok else "failed",
        "metrics": metrics,
        "readability_warnings": readability_warnings,
        "layout_notes": layout_failures,
        "speech_word_alignment": speech_alignment,
        "spoken_plan_duration_bounds": plan_bounds,
    }


def _evaluate_visual_detector_qa(
    target_media: Path,
    target_media_ref: dict[str, Any],
    srt_path: Path,
    *,
    has_audio: bool,
    width: int,
    height: int,
    fps: float,
    duration_s: float,
    work_dir: Path,
    run_ffmpeg_checks: bool,
    technical_qa_path: Path | None,
    packaging_plan_path: Path | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if technical_qa_path is not None:
        report = read_json_object(technical_qa_path, "technical QA report")
        validate_technical_qa_report(report)
        if report["inputs"]["media"]["sha256"] != target_media_ref["sha256"]:
            raise ContractError("technical QA report is bound to different media")
        report_ref = artifact_reference(technical_qa_path, "technical QA report")
        ready = report["readiness"]["technical_ready"] is True
        return (
            {
                "id": "visual_detector_qa",
                "status": "passed" if ready else "failed",
                "blocking": True,
                "evidence_status": "verified" if ready else "failed",
                "detector_metrics": report["detector_metrics"],
                "blocking_failures": report["readiness"]["blocking_failures"],
                "warnings": report["readiness"]["warnings"],
                "report": report_ref,
            },
            report_ref,
        )

    if not run_ffmpeg_checks:
        return (
            {
                "id": "visual_detector_qa",
                "status": "untested",
                "blocking": False,
                "evidence_status": "insufficient_evidence",
                "reason": "ffmpeg_detector_pass_not_run_or_bound",
            },
            None,
        )

    qa_dir = work_dir / "technical-qa"
    qa_dir.mkdir(parents=True, exist_ok=False)
    probe_path = atomic_write_json(probe_media_metadata(target_media), qa_dir / "ffprobe.json")
    detector_log = qa_dir / "ffmpeg-detection.log"
    receipt_path = qa_dir / "ffmpeg-technical-qa-receipt.json"
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-v",
        "info",
        "-i",
        str(target_media),
        "-vf",
        "blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-50dB:d=1.5",
    ]
    if has_audio:
        cmd.extend(["-af", "silencedetect=n=-50dB:d=1.0"])
    cmd.extend(["-f", "null", "-"])
    execute_ffmpeg_with_receipt(
        "technical_qa",
        cmd,
        [{"role": "media", "path": target_media}],
        [{"role": "detector_log", "path": detector_log}],
        receipt_path,
        capture_log_path=detector_log,
        timeout_s=120.0,
    )
    policy = {
        "target_width": width,
        "target_height": height,
        "target_fps": round(fps if fps > 0 else 30.0, 4),
        "fps_tolerance": 0.5,
        "require_audio": has_audio,
        "require_subtitles": True,
        "require_packaging_plan": packaging_plan_path is not None,
    }
    report = build_technical_qa_report(
        target_media,
        probe_path,
        receipt_path,
        subtitles_path=srt_path,
        packaging_plan_path=packaging_plan_path,
        expected_duration_s=duration_s,
        policy=policy,
    )
    report_path = write_technical_qa_report(report, qa_dir / "technical-qa-report.json")
    report_ref = artifact_reference(report_path, "technical QA report")
    ready = report["readiness"]["technical_ready"] is True
    return (
        {
            "id": "visual_detector_qa",
            "status": "passed" if ready else "failed",
            "blocking": True,
            "evidence_status": "verified" if ready else "failed",
            "detector_metrics": report["detector_metrics"],
            "blocking_failures": report["readiness"]["blocking_failures"],
            "warnings": report["readiness"]["warnings"],
            "report": report_ref,
        },
        report_ref,
    )


def _evaluate_audio_loudness(
    target_media: Path,
    target_media_ref: dict[str, Any],
    *,
    has_audio: bool,
    work_dir: Path,
    run_ffmpeg_checks: bool,
    measure_audio: bool,
    target_lufs: float,
    target_true_peak_db: float,
    target_lra_lu: float,
    audio_verification_path: Path | None,
    pcm_audio_path: Path | None,
    pcm_intervals_path: Path | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    pcm_result: dict[str, Any] | None = None
    if pcm_audio_path is not None or pcm_intervals_path is not None:
        if not (pcm_audio_path and pcm_intervals_path):
            raise ContractError("PCM level check requires both audio WAV and speech intervals JSON")
        intervals = read_json_object(pcm_intervals_path, "speech intervals")
        windows = intervals.get("windows") if isinstance(intervals, dict) else None
        pcm_result = inspect_pcm_levels(pcm_audio_path, windows)

    if audio_verification_path is not None:
        verification = read_json_object(audio_verification_path, "audio mastering output verification")
        validate_audio_mastering_output_verification(verification)
        if verification["mastered_audio"]["sha256"] != target_media_ref["sha256"]:
            raise ContractError("audio verification report is bound to different media")
        verif_ref = artifact_reference(audio_verification_path, "audio mastering output verification")
        ready = verification["readiness"]["technical_ready"] is True
        return (
            {
                "id": "audio_loudness_and_peaks",
                "status": "passed" if ready else "failed",
                "blocking": True,
                "evidence_status": "verified" if ready else "failed",
                "measurements": verification["measurements"],
                "blocking_failures": verification["readiness"]["blocking_failures"],
                "verification_report": verif_ref,
                "pcm_level_inspection": pcm_result,
            },
            verif_ref,
        )

    if not has_audio:
        return (
            {
                "id": "audio_loudness_and_peaks",
                "status": "untested",
                "blocking": False,
                "evidence_status": "insufficient_evidence",
                "reason": "no_audio_stream_in_media",
                "pcm_level_inspection": pcm_result,
            },
            None,
        )

    if not (run_ffmpeg_checks or measure_audio):
        return (
            {
                "id": "audio_loudness_and_peaks",
                "status": "untested",
                "blocking": False,
                "evidence_status": "insufficient_evidence",
                "reason": "loudness_measurement_not_run_or_bound",
                "pcm_level_inspection": pcm_result,
            },
            None,
        )

    audio_dir = work_dir / "audio-loudness"
    audio_dir.mkdir(parents=True, exist_ok=False)
    plan = build_audio_mastering_plan(
        target_media,
        audio_dir / "unused-mastered.wav",
        target_lufs=target_lufs,
        delivery_profile="custom" if target_lufs != -16.0 else "web_spoken_candidate",
        target_true_peak_db=target_true_peak_db,
        target_lra_lu=target_lra_lu,
    )
    plan_path = write_production_strategy_contract(plan, audio_dir / "audio-mastering-plan.json")
    verif_path = measure_final_audio(target_media, plan_path, audio_dir)
    verification = read_json_object(verif_path, "audio mastering output verification")
    verif_ref = artifact_reference(verif_path, "audio mastering output verification")
    ready = verification["readiness"]["technical_ready"] is True
    return (
        {
            "id": "audio_loudness_and_peaks",
            "status": "passed" if ready else "failed",
            "blocking": True,
            "evidence_status": "verified" if ready else "failed",
            "measurements": verification["measurements"],
            "blocking_failures": verification["readiness"]["blocking_failures"],
            "verification_report": verif_ref,
            "pcm_level_inspection": pcm_result,
        },
        verif_ref,
    )


def _evaluate_bgm_ducking(
    music_edit_plan_path: Path | None,
    music_timing_qa_path: Path | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    plan_ref: dict[str, Any] | None = None
    timing_ref: dict[str, Any] | None = None
    if music_edit_plan_path is not None:
        plan = read_json_object(music_edit_plan_path, "music edit plan")
        validate_music_edit_plan(plan)
        plan_ref = artifact_reference(music_edit_plan_path, "music edit plan")

    if music_timing_qa_path is not None:
        qa = read_json_object(music_timing_qa_path, "music timing QA report")
        validate_music_timing_qa_report(qa)
        timing_ref = artifact_reference(music_timing_qa_path, "music timing QA report")
        passed = qa["status"] != "blocked"
        ducking = qa.get("ducking") or {}
        return (
            {
                "id": "bgm_ducking_and_balance",
                "status": "passed" if passed else "failed",
                "blocking": True,
                "evidence_status": "verified" if passed else "failed",
                "music_timing_qa_status": qa["status"],
                "ducking": ducking,
                "music_edit_plan": plan_ref,
                "music_timing_qa": timing_ref,
            },
            plan_ref,
            timing_ref,
        )

    reason = (
        "post_mix_music_timing_qa_not_provided"
        if plan_ref is not None
        else "verified_same_run_voice_music_evidence_unavailable"
    )
    return (
        {
            "id": "bgm_ducking_and_balance",
            "status": "untested",
            "blocking": False,
            "evidence_status": "insufficient_evidence",
            "reason": reason,
            "plan_validated": plan_ref is not None,
            "music_edit_plan": plan_ref,
            "music_timing_qa": None,
        },
        plan_ref,
        None,
    )


def _evaluate_insurance_scan(
    *,
    srt_path: Path,
    script_path: Path | None,
    extra_content: list[dict[str, Any]],
    insurance_policy_path: Path | None,
    insurance_evidence_spec_path: Path | None,
    check_at: datetime,
    synthetic_only: bool,
    work_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any] | None]:
    policy_path = (insurance_policy_path or default_insurance_policy_path()).resolve()
    policy_ref = artifact_reference(policy_path, "insurance content policy pack")
    policy = read_json_object(policy_path, "insurance content policy pack")

    try:
        validate_insurance_content_policy_pack(policy, at=check_at)
    except ContractError as exc:
        if "requires current review" not in str(exc):
            raise
        return (
            {
                "id": "insurance_content_scan",
                "status": "blocked",
                "blocking": True,
                "evidence_status": "expired_policy",
                "policy_expired": True,
                "policy_id": policy.get("policy_id"),
                "reviewed_at": policy.get("reviewed_at"),
                "review_due_at": policy.get("review_due_at"),
                "checked_at": check_at.isoformat(),
                "machine_gate_passed": False,
                "compliance_passed": False,
                "human_compliance_review_required": True,
                "synthetic_only": synthetic_only,
                "reason": "insurance content policy pack review_due_at expired; owner-confirmed policy version required",
            },
            policy_ref,
            None,
        )

    content_items: list[dict[str, Any]] = [{"content_id": "reviewed_subtitles", "role": "subtitle", "path": srt_path}]
    if script_path is not None:
        content_items.append({"content_id": "locked_script", "role": "script", "path": script_path})
    for row in extra_content:
        content_items.append(row)

    evidence_items: list[dict[str, Any]] = []
    if insurance_evidence_spec_path is not None:
        spec = read_json_object(insurance_evidence_spec_path, "insurance evidence spec")
        raw_ev = spec.get("evidence")
        if not isinstance(raw_ev, list):
            raise ContractError("insurance evidence spec requires an evidence list")
        base_dir = Path(insurance_evidence_spec_path).resolve().parent
        for entry in raw_ev:
            if not isinstance(entry, dict) or not entry.get("path"):
                raise ContractError("insurance evidence entry requires path")
            p = Path(str(entry["path"])).expanduser()
            resolved = p.resolve() if p.is_absolute() else (base_dir / p).resolve()
            evidence_items.append({**entry, "path": resolved})

    scan_dir = work_dir / "insurance-scan"
    scan_dir.mkdir(parents=True, exist_ok=False)
    request = build_insurance_content_scan_request(
        policy_path,
        content=content_items,
        evidence=evidence_items,
        created_at=check_at.isoformat(),
        distribution_channel="synthetic_video_revision_qc" if synthetic_only else "video_revision_qc",
    )
    req_path = atomic_write_json(request, scan_dir / "insurance-scan-request.json")
    report = run_insurance_content_scan(req_path, scan_dir / "insurance-scan-report.json")
    report_ref = artifact_reference(scan_dir / "insurance-scan-report.json", "insurance content scan report")
    readiness = report["readiness"]
    gate_status = readiness["status"]
    if gate_status == "review_ready_candidate":
        status = "passed"
        evidence_status = "verified"
    elif gate_status == "blocked":
        status = "blocked"
        evidence_status = "failed"
    else:
        status = "failed"
        evidence_status = "failed"

    return (
        {
            "id": "insurance_content_scan",
            "status": status,
            "blocking": True,
            "evidence_status": evidence_status,
            "policy_expired": False,
            "policy_id": policy.get("policy_id"),
            "reviewed_at": policy.get("reviewed_at"),
            "review_due_at": policy.get("review_due_at"),
            "checked_at": check_at.isoformat(),
            "machine_scan_status": gate_status,
            "finding_count": readiness["finding_count"],
            "evidence_gap_count": readiness["evidence_gap_count"],
            "blocking_count": readiness["blocking_count"],
            "machine_gate_passed": readiness["machine_gate_passed"],
            # Machine rules and synthetic fixtures never prove legal or regulatory compliance.
            "compliance_passed": False,
            "human_compliance_review_required": True,
            "synthetic_only": synthetic_only,
            "scan_report": report_ref,
        },
        policy_ref,
        report_ref,
    )


def run_comprehensive_qc(
    *,
    work_dir: str | Path,
    pair_path: str | Path | None = None,
    clean_master_path: str | Path | None = None,
    reviewed_srt_path: str | Path | None = None,
    burned_media_path: str | Path | None = None,
    project_state: dict[str, Any] | None = None,
    project_ref: dict[str, Any] | None = None,
    impact_preview_path: str | Path | None = None,
    script_path: str | Path | None = None,
    extra_content: list[dict[str, Any]] | None = None,
    run_ffmpeg_checks: bool = False,
    measure_audio: bool = False,
    target_lufs: float = -16.0,
    target_true_peak_db: float = -1.0,
    target_lra_lu: float = 5.0,
    technical_qa_path: str | Path | None = None,
    audio_verification_path: str | Path | None = None,
    pcm_audio_path: str | Path | None = None,
    pcm_intervals_path: str | Path | None = None,
    music_edit_plan_path: str | Path | None = None,
    music_timing_qa_path: str | Path | None = None,
    packaging_plan_path: str | Path | None = None,
    spoken_edit_plan_path: str | Path | None = None,
    insurance_policy_path: str | Path | None = None,
    insurance_evidence_spec_path: str | Path | None = None,
    check_at: str | None = None,
    synthetic_only: bool | None = None,
) -> dict[str, Any]:
    """Run integrated pre-selection QC across media, subtitles, loudness, ducking, and insurance rules."""
    work = Path(work_dir).expanduser().resolve()
    if work.exists() and any(work.iterdir()):
        raise ContractError("choose a new or empty QC work directory")
    work.mkdir(parents=True, exist_ok=True)

    pair_ref: dict[str, Any] | None = None
    without_ref: dict[str, Any] | None = None
    with_ref: dict[str, Any] | None = None
    render_receipt_ref: dict[str, Any] | None = None

    if pair_path is not None:
        pair_ref = artifact_reference(pair_path, "subtitle review pair")
        pair = _read_bound(pair_ref, "subtitle review pair")
        if pair.get("schema") != "video_creation_pipeline.subtitle_review_pair.v1":
            raise ContractError("unsupported subtitle review pair schema")
        master_ref = pair["source_clean_master"]
        srt_ref = pair["reviewed_subtitles"]
        without_ref = pair["without_subtitles"]
        with_ref = pair["with_subtitles"]
        render_receipt_ref = pair["render_receipt"]
        clean_master = _lock_reference(master_ref, "clean video master")
        reviewed_srt = _lock_reference(srt_ref, "reviewed subtitles")
        without_path = _lock_reference(without_ref, "clean variant")
        with_path = _lock_reference(with_ref, "burned variant")
        receipt_path = _lock_reference(render_receipt_ref, "canonical render receipt")
        validate_ffmpeg_execution_receipt(read_json_object(receipt_path, "canonical render receipt"))
    else:
        if not clean_master_path or not reviewed_srt_path:
            raise ContractError("provide either --pair or both --clean-master and --reviewed-srt")
        clean_master = Path(clean_master_path).expanduser().resolve()
        reviewed_srt = Path(reviewed_srt_path).expanduser().resolve()
        master_ref = artifact_reference(clean_master, "clean video master")
        srt_ref = artifact_reference(reviewed_srt, "reviewed subtitles")
        _lock_reference(master_ref, "clean video master")
        _lock_reference(srt_ref, "reviewed subtitles")
        without_path = clean_master
        with_path = Path(burned_media_path).expanduser().resolve() if burned_media_path else None
        if with_path is not None:
            with_ref = artifact_reference(with_path, "burned variant")
            _lock_reference(with_ref, "burned variant")

    resolved_synthetic = (
        bool(project_state["synthetic_only"])
        if project_state is not None
        else bool(synthetic_only)
    )
    if check_at is not None and not resolved_synthetic:
        raise ContractError("only a synthetic rehearsal may override the insurance review clock")
    resolved_script: Path | None = Path(script_path).expanduser().resolve() if script_path else None
    script_ref: dict[str, Any] | None = None
    if resolved_script is not None:
        script_ref = artifact_reference(resolved_script, "script")
        _lock_reference(script_ref, "script")
    elif project_state is not None:
        board = _read_bound(project_state["board"], "shot board")
        script_ref = board["script"]
        resolved_script = _lock_reference(script_ref, "script")

    if project_state is not None:
        if any(job["status"] not in {"ready_for_review", "skipped"} for job in project_state["jobs"].values()):
            raise ContractError("all project shots must be ready or skipped before QC")
        if project_state.get("assembly") and pair_ref is not None:
            if project_state["assembly"]["pair"]["sha256"] != pair_ref["sha256"]:
                raise ContractError("QC pair does not match current project assembly")

    impact_ref: dict[str, Any] | None = None
    if impact_preview_path is not None:
        impact_ref = artifact_reference(impact_preview_path, "revision impact preview")
        validate_impact_preview(_read_bound(impact_ref, "revision impact preview"))

    master_meta = probe_media_metadata(clean_master)
    master_shape = _media_shape(master_meta)
    width, height, audio_count, duration_s = master_shape
    video_stream = next(
        s for s in master_meta.get("streams", [])
        if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")
    )
    fps_raw = str(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or "30/1")
    if "/" in fps_raw and float(fps_raw.split("/", 1)[1] or 0):
        num, den = fps_raw.split("/", 1)
        fps = float(num) / float(den)
    else:
        fps = float(fps_raw or 30.0)

    pair_parity_errors: list[str] = []
    if pair_path is not None:
        for label, variant_path in (("without_subtitles", without_path), ("with_subtitles", with_path)):
            v_meta = probe_media_metadata(variant_path)
            v_shape = _media_shape(v_meta)
            if v_shape[:3] != master_shape[:3] or abs(v_shape[3] - duration_s) > _PAIR_DURATION_TOLERANCE_S:
                pair_parity_errors.append(f"{label}_shape_or_duration_mismatch")
            if any(stream.get("codec_type") == "subtitle" for stream in v_meta.get("streams", [])):
                pair_parity_errors.append(f"{label}_contains_embedded_subtitle_stream")

    av_sync = _stream_duration_alignment(master_meta)
    integrity_check = {
        "id": "project_and_pair_integrity",
        "status": "passed" if not pair_parity_errors else "failed",
        "blocking": True,
        "evidence_status": "verified" if not pair_parity_errors else "failed",
        "pair_bound": pair_ref is not None,
        "project_bound": project_ref is not None,
        "parity_errors": pair_parity_errors,
    }
    media_check = {
        "id": "media_streams_and_av_duration",
        "status": "failed" if av_sync["av_sync_status"] == "failed" or pair_parity_errors else "passed",
        "blocking": True,
        "evidence_status": "failed" if av_sync["av_sync_status"] == "failed" else "verified",
        "width": width,
        "height": height,
        "fps": round(fps, 4),
        "audio_tracks": audio_count,
        "av_duration_alignment": av_sync,
    }

    target_media = with_path if with_path is not None else clean_master
    target_media_ref = with_ref if with_ref is not None else master_ref

    subtitle_check = _evaluate_subtitles(
        reviewed_srt,
        duration_s,
        Path(spoken_edit_plan_path).expanduser().resolve() if spoken_edit_plan_path else None,
    )
    visual_check, tech_qa_ref = _evaluate_visual_detector_qa(
        target_media,
        target_media_ref,
        reviewed_srt,
        has_audio=audio_count > 0,
        width=width,
        height=height,
        fps=fps,
        duration_s=duration_s,
        work_dir=work,
        run_ffmpeg_checks=run_ffmpeg_checks,
        technical_qa_path=Path(technical_qa_path).expanduser().resolve() if technical_qa_path else None,
        packaging_plan_path=Path(packaging_plan_path).expanduser().resolve() if packaging_plan_path else None,
    )
    loudness_check, audio_verif_ref = _evaluate_audio_loudness(
        target_media,
        target_media_ref,
        has_audio=audio_count > 0,
        work_dir=work,
        run_ffmpeg_checks=run_ffmpeg_checks,
        measure_audio=measure_audio,
        target_lufs=target_lufs,
        target_true_peak_db=target_true_peak_db,
        target_lra_lu=target_lra_lu,
        audio_verification_path=Path(audio_verification_path).expanduser().resolve() if audio_verification_path else None,
        pcm_audio_path=Path(pcm_audio_path).expanduser().resolve() if pcm_audio_path else None,
        pcm_intervals_path=Path(pcm_intervals_path).expanduser().resolve() if pcm_intervals_path else None,
    )
    bgm_check, music_plan_ref, music_qa_ref = _evaluate_bgm_ducking(
        Path(music_edit_plan_path).expanduser().resolve() if music_edit_plan_path else None,
        Path(music_timing_qa_path).expanduser().resolve() if music_timing_qa_path else None,
    )
    insurance_check, policy_ref, insurance_report_ref = _evaluate_insurance_scan(
        srt_path=reviewed_srt,
        script_path=resolved_script,
        extra_content=extra_content or [],
        insurance_policy_path=Path(insurance_policy_path).expanduser().resolve() if insurance_policy_path else None,
        insurance_evidence_spec_path=(
            Path(insurance_evidence_spec_path).expanduser().resolve() if insurance_evidence_spec_path else None
        ),
        check_at=_parse_iso_timestamp(check_at),
        synthetic_only=resolved_synthetic,
        work_dir=work,
    )

    checks = [
        integrity_check,
        media_check,
        subtitle_check,
        visual_check,
        loudness_check,
        bgm_check,
        insurance_check,
    ]
    blocking_failures = [
        row["id"] for row in checks if row["blocking"] and row["status"] in {"failed", "blocked"}
    ]
    untested_checks = [row["id"] for row in checks if row["status"] == "untested"]
    blocked_checks = [row["id"] for row in checks if row["status"] == "blocked"]
    warning_checks = [row["id"] for row in checks if row["status"] == "warning"]
    untested_details = []
    if av_sync["av_sync_status"] == "untested":
        untested_details.append("av_duration_alignment")
    if subtitle_check["speech_word_alignment"]["status"] == "untested":
        untested_details.append("speech_word_alignment")

    if blocked_checks:
        overall_status = "blocked"
    elif blocking_failures:
        overall_status = "failed"
    elif untested_checks or untested_details:
        overall_status = "passed_with_untested"
    elif warning_checks:
        overall_status = "passed_with_warnings"
    else:
        overall_status = "passed"

    report: dict[str, Any] = {
        "schema": QC_REPORT_SCHEMA,
        "checked_at": _parse_iso_timestamp(check_at).isoformat(),
        "synthetic_only": resolved_synthetic,
        "inputs": {
            "project": project_ref,
            "pair": pair_ref,
            "clean_master": master_ref,
            "reviewed_subtitles": srt_ref,
            "without_subtitles": without_ref,
            "with_subtitles": with_ref,
            "render_receipt": render_receipt_ref,
            "script": script_ref,
            "impact_preview": impact_ref,
            "insurance_policy": policy_ref,
            "insurance_scan_report": insurance_report_ref,
            "technical_qa_report": tech_qa_ref,
            "audio_verification_report": audio_verif_ref,
            "music_edit_plan": music_plan_ref,
            "music_timing_qa_report": music_qa_ref,
        },
        "checks": checks,
        "readiness": {
            "overall_status": overall_status,
            "selection_eligible": len(blocking_failures) == 0,
            "blocking_failures": blocking_failures,
            "untested_checks": untested_checks,
            "untested_details": untested_details,
            "warning_checks": warning_checks,
            "compliance_passed": False,
            "human_video_review_required": True,
            "human_compliance_review_required": True,
            "publish_authorized": False,
        },
        "authority_boundary": {
            "candidate_only": True,
            "compliance_passed": False,
            "human_video_review_required": True,
            "human_compliance_review_required": True,
            "publish_authorized": False,
        },
    }
    return _seal(report, "report_sha256")


def validate_comprehensive_qc_report(report: dict[str, Any]) -> dict[str, Any]:
    if report.get("schema") != QC_REPORT_SCHEMA:
        raise ContractError("unsupported comprehensive QC report schema")
    if report.get("report_sha256") != payload_sha256(report, "report_sha256"):
        raise ContractError("comprehensive QC report integrity check failed")
    boundary = report.get("authority_boundary") or {}
    if (
        boundary.get("candidate_only") is not True
        or boundary.get("compliance_passed") is not False
        or boundary.get("human_video_review_required") is not True
        or boundary.get("human_compliance_review_required") is not True
        or boundary.get("publish_authorized") is not False
    ):
        raise ContractError("comprehensive QC report authority boundary is invalid")
    inputs = report.get("inputs")
    if not isinstance(inputs, dict):
        raise ContractError("comprehensive QC report inputs are invalid")
    for key, label in (
        ("project", "project revision"),
        ("pair", "subtitle review pair"),
        ("clean_master", "clean video master"),
        ("reviewed_subtitles", "reviewed subtitles"),
        ("without_subtitles", "clean variant"),
        ("with_subtitles", "burned variant"),
        ("render_receipt", "canonical render receipt"),
        ("script", "script"),
        ("impact_preview", "revision impact preview"),
        ("insurance_policy", "insurance content policy pack"),
        ("insurance_scan_report", "insurance content scan report"),
        ("technical_qa_report", "technical QA report"),
        ("audio_verification_report", "audio mastering output verification"),
        ("music_edit_plan", "music edit plan"),
        ("music_timing_qa_report", "music timing QA report"),
    ):
        ref = inputs.get(key)
        if ref is not None:
            _lock_reference(ref, label)
    if inputs.get("impact_preview") is not None:
        validate_impact_preview(_read_bound(inputs["impact_preview"], "revision impact preview"))
    if inputs.get("insurance_scan_report") is not None:
        validate_insurance_content_scan_report(
            _read_bound(inputs["insurance_scan_report"], "insurance content scan report")
        )
    if inputs.get("technical_qa_report") is not None:
        validate_technical_qa_report(
            _read_bound(inputs["technical_qa_report"], "technical QA report")
        )
    if inputs.get("audio_verification_report") is not None:
        validate_audio_mastering_output_verification(
            _read_bound(inputs["audio_verification_report"], "audio mastering output verification")
        )
    if inputs.get("music_timing_qa_report") is not None:
        validate_music_timing_qa_report(
            _read_bound(inputs["music_timing_qa_report"], "music timing QA report")
        )
    expected_ids = {"project_and_pair_integrity", "media_streams_and_av_duration",
                    "subtitle_bounds_overlap_and_readability", "visual_detector_qa", "audio_loudness_and_peaks",
                    "bgm_ducking_and_balance", "insurance_content_scan"}
    checks = report.get("checks")
    if (not isinstance(checks, list) or len(checks) != len(expected_ids)
            or not all(isinstance(row, dict) and row.get("status") in {"passed", "failed", "blocked", "warning", "untested"}
                       and type(row.get("blocking")) is bool for row in checks)
            or {row.get("id") for row in checks} != expected_ids):
        raise ContractError("comprehensive QC check list is incomplete")
    failures = [row["id"] for row in checks if row["status"] in ("failed", "blocked") and row["blocking"]]
    eligible = not failures
    readiness = report.get("readiness")
    if (not isinstance(readiness, dict) or readiness.get("blocking_failures") != failures
            or readiness.get("selection_eligible") is not eligible
            or readiness.get("publish_authorized") is not False or readiness.get("compliance_passed") is not False):
        raise ContractError("comprehensive QC summary disagrees with its checks")
    return report
