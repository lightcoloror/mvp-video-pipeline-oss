"""Local candidate review on top of existing shot and FFmpeg contracts."""

from __future__ import annotations

import math
from pathlib import Path

from .contract_io import (
    artifact_reference,
    atomic_write_json,
    canonical_json_sha256,
    file_sha256,
    payload_sha256,
    read_json_object,
    validate_artifact_reference,
)
from .errors import ContractError
from .execution_receipts import execute_ffmpeg_with_receipt, probe_media_metadata
from .generation_contracts import validate_shot_generation_unit
from .music_pipeline import _load_srt_subtitles

BOARD_SCHEMA = "video_creation_pipeline.shot_revision_board.v1"


def _unit(path):
    unit = read_json_object(path, "shot generation unit")
    validate_shot_generation_unit(unit)
    scene_id = unit.get("scene_id")
    if not isinstance(scene_id, str) or not scene_id.strip():
        raise ContractError("shot generation unit needs a scene ID")
    if not isinstance(unit.get("title"), str):
        raise ContractError("shot generation unit needs a title")
    return unit


def _lock_reference(ref, label):
    if not isinstance(ref, dict):
        raise ContractError(f"{label} must have a bound local artifact")
    path = validate_artifact_reference(ref, label)
    if not path.stat().st_size:
        raise ContractError(f"{label} is empty")
    return path


def _render_fingerprint(unit, extra_references):
    # A new project/job receipt may wrap exactly the same shot.
    shot = {key: value for key, value in unit.items() if key not in {"source_edit_job", "unit_sha256"}}
    evidence = shot.get("reference_assets")
    if not isinstance(evidence, list):
        raise ContractError("shot reference assets must be a list")
    for entry in evidence:
        artifact = entry.get("artifact", entry) if isinstance(entry, dict) else entry
        _lock_reference(artifact, "shot unit reference")
    for ref in extra_references:
        _lock_reference(ref, "shot review reference")
    return canonical_json_sha256({"shot": shot, "references": [ref["sha256"] for ref in extra_references]})


def snapshot(script, units, candidates, references=None):
    references = references or {}
    shots = {}
    for path in units:
        unit = _unit(path)
        scene_id = unit["scene_id"]
        if scene_id in shots:
            raise ContractError(f"duplicate scene: {scene_id}")
        extra = [artifact_reference(item, "shot review reference") for item in references.get(scene_id, [])]
        candidate = candidates.get(scene_id)
        shots[scene_id] = {
            "scene_id": scene_id,
            "title": unit["title"],
            "unit": artifact_reference(path, "shot generation unit"),
            "references": extra,
            "render_fingerprint": _render_fingerprint(unit, extra),
            "candidate": artifact_reference(candidate, "local shot candidate") if candidate else None,
        }
        if shots[scene_id]["candidate"]:
            _lock_reference(shots[scene_id]["candidate"], "local shot candidate")
    if not shots or (set(candidates) | set(references)) - set(shots):
        raise ContractError("each candidate and reference must belong to a listed scene")
    board = {
        "schema": BOARD_SCHEMA,
        "script": artifact_reference(script, "script revision"),
        "shots": list(shots.values()),
        "candidate_only": True,
    }
    _lock_reference(board["script"], "script revision")
    board["sha256"] = payload_sha256(board, "sha256")
    return board


def _validate_board(board, *, validate_candidates=True):
    if (board.get("schema") != BOARD_SCHEMA or board.get("candidate_only") is not True
            or board.get("sha256") != payload_sha256(board, "sha256")):
        raise ContractError("shot board integrity check failed")
    _lock_reference(board.get("script"), "script revision")
    shots = {}
    rows = board.get("shots")
    if not isinstance(rows, list) or not rows:
        raise ContractError("shot board needs scenes")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("references"), list):
            raise ContractError("invalid shot row")
        unit = _unit(_lock_reference(row.get("unit"), "shot generation unit"))
        scene_id = unit["scene_id"]
        if scene_id in shots or (row.get("scene_id"), row.get("title")) != (scene_id, unit["title"]):
            raise ContractError("shot board identifier or title mismatch")
        if row.get("render_fingerprint") != _render_fingerprint(unit, row["references"]):
            raise ContractError("shot fingerprint changed after review")
        if validate_candidates and row.get("candidate") is not None:
            _lock_reference(row["candidate"], "local shot candidate")
        shots[scene_id] = row
    return shots


def compare_boards(before, after):
    previous, revised = _validate_board(before), _validate_board(after)
    script_changed = before["script"]["sha256"] != after["script"]["sha256"]
    order_changed = list(previous) != list(revised)
    rows = []
    for scene_id, shot in revised.items():
        earlier = previous.get(scene_id)
        candidate = None
        if earlier is None:
            status = "new_shot"
        elif earlier["render_fingerprint"] != shot["render_fingerprint"]:
            status = "needs_rework"
        elif earlier["candidate"] is not None:
            status, candidate = "reusable_candidate", earlier["candidate"]
        else:
            status = "needs_candidate"
        rows.append({"scene_id": scene_id, "title": shot["title"], "status": status, "reuse_candidate": candidate})
    rows.extend({"scene_id": sid, "title": shot["title"], "status": "removed", "reuse_candidate": None}
                for sid, shot in previous.items() if sid not in revised)
    changed_shots = any(row["status"] in {"new_shot", "needs_rework", "removed"} for row in rows)
    return {
        "schema": "video_creation_pipeline.shot_revision_review.v1",
        "status": "review_only",
        "previous_board_sha256": before["sha256"],
        "revised_board_sha256": after["sha256"],
        "script_changed": script_changed,
        "shot_order_changed": order_changed,
        "assembly_needs_review": script_changed or order_changed or changed_shots,
        "script_to_shots_needs_review": script_changed,
        "shots": rows,
    }


def board_status(board, *, validate_candidates=True):
    """Show which locked local artifacts are available for the author to review."""
    shots = _validate_board(board, validate_candidates=validate_candidates)
    rows = []
    for shot in shots.values():
        unit = _unit(Path(shot["unit"]["path"]))
        references = [
            entry.get("artifact", entry) if isinstance(entry, dict) else entry
            for entry in unit["reference_assets"]
        ] + shot["references"]
        rows.append({
            "scene_id": shot["scene_id"],
            "title": shot["title"],
            "reference_assets": references,
            "candidate": shot["candidate"],
            "status": "ready_for_review" if shot["candidate"] else "candidate_missing",
        })
    missing = sum(row["candidate"] is None for row in rows)
    return {
        "status": "candidates_pending" if missing else "candidates_ready_for_review",
        "board_sha256": board["sha256"],
        "script": board["script"],
        "shots": rows,
        "candidate_only": True,
        "human_video_review_required": True,
    }


def _media_shape(metadata):
    streams = metadata.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"
              and not stream.get("disposition", {}).get("attached_pic")]
    if len(videos) != 1 or not videos[0].get("width") or not videos[0].get("height"):
        raise ContractError("clean master must have a single playable video track")
    video = videos[0]
    try:
        duration = float(metadata["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise ContractError("media duration could not be verified") from exc
    return video["width"], video["height"], sum(stream.get("codec_type") == "audio" for stream in streams), duration


def export_pair(clean_master, reviewed_srt, output_dir):
    master = Path(clean_master).expanduser().resolve()
    subtitle = Path(reviewed_srt).expanduser().resolve()
    output = Path(output_dir).expanduser().resolve()
    if master.suffix.lower() != ".mp4" or subtitle.suffix.lower() != ".srt":
        raise ContractError("provide a clean MP4 master and a reviewed SRT")
    if "'" in output.as_posix():
        raise ContractError("choose an output directory without an apostrophe for the subtitle filter")
    # Bind original files before copying or rendering.
    master_ref = artifact_reference(master, "clean video master")
    cues, subtitle_ref = _load_srt_subtitles(subtitle)
    before = _media_shape(probe_media_metadata(master))
    if any(not 0 <= cue["start_s"] < cue["end_s"] <= before[3] + .05 for cue in cues):
        raise ContractError("subtitle cues must fit within the master timeline")
    output.mkdir(parents=True, exist_ok=False)
    # Use a fixed local filename so subtitle text and user paths never act as filter options.
    local_subtitle = output / "reviewed.srt"
    local_subtitle.write_bytes(subtitle.read_bytes())
    _lock_reference(subtitle_ref, "reviewed subtitles")
    if file_sha256(local_subtitle) != subtitle_ref["sha256"]:
        raise ContractError("subtitles changed during export")
    clean = output / "without-subtitles.mp4"
    burned = output / "with-subtitles.mp4"
    escaped = local_subtitle.as_posix().replace(":", r"\:")
    base = ["ffmpeg", "-nostdin", "-v", "error", "-n", "-protocol_whitelist", "file", "-i", str(master)]
    maps = ["-map", "0:V:0", "-map", "0:a?", "-map_metadata", "-1"]
    receipt_path = output / "render-receipt.json"
    execute_ffmpeg_with_receipt(
        "render",
        [*base, *maps, "-c", "copy", "-movflags", "+faststart", str(clean),
         *maps, "-vf", f"subtitles=filename='{escaped}'", "-c:v", "libx264", "-preset", "fast",
         "-crf", "18", "-c:a", "copy", "-movflags", "+faststart", str(burned)],
        [{"role": "clean_master", "path": master}, {"role": "reviewed_subtitle", "path": local_subtitle}],
        [{"role": "without_subtitles", "path": clean}, {"role": "with_subtitles", "path": burned}],
        receipt_path,
    )
    _lock_reference(master_ref, "clean video master")
    _lock_reference(subtitle_ref, "reviewed subtitles")
    for path in (clean, burned):
        metadata = probe_media_metadata(path)
        after = _media_shape(metadata)
        if (after[:3] != before[:3] or abs(after[3] - before[3]) > .10
                or any(stream.get("codec_type") == "subtitle" for stream in metadata["streams"])):
            raise ContractError("export changed video dimensions, duration or audio tracks")
    result = {
        "schema": "video_creation_pipeline.subtitle_review_pair.v1",
        "status": "candidate_pair",
        "candidate_only": True,
        "human_video_review_required": True,
        "source_clean_master": master_ref,
        "reviewed_subtitles": subtitle_ref,
        "without_subtitles": artifact_reference(clean, "clean variant"),
        "with_subtitles": artifact_reference(burned, "burned variant"),
        "render_receipt": artifact_reference(receipt_path, "canonical render receipt"),
    }
    atomic_write_json(result, output / "variants.json")
    return result
