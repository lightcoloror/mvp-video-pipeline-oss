from pathlib import Path

import pytest
from PIL import Image

from video_creation_pipeline.contract_io import artifact_reference, atomic_write_json, file_sha256, payload_sha256
from video_creation_pipeline.creative_gates import build_approval_record
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.generation_contracts import (
    CAPABILITY_PREFLIGHT_SCHEMA, GENERATION_RECEIPT_SCHEMA, GENERATOR_CAPABILITIES, SHOT_GENERATION_UNIT_SCHEMA,
)
from video_creation_pipeline.video_revision import snapshot
from video_creation_pipeline import video_revision_project as project


def make_project(root: Path):
    def write_json(name, value):
        return atomic_write_json(value, root / name)

    story = root / "story.md"
    story.write_text("Synthetic story", encoding="utf-8")
    script = root / "script.md"
    script.write_text("Synthetic script", encoding="utf-8")
    job = write_json("edit-job.json", {"synthetic_only": True})

    def reviewed_board(version, changed_scene=None, include_candidates=False):
        units, candidates = [], {}
        for scene in ("s1", "s2", "s3"):
            unit = {
                "schema": SHOT_GENERATION_UNIT_SCHEMA, "scene_id": scene, "title": scene,
                "source_edit_job": artifact_reference(job, "job"), "media_type": "image",
                "duration_s": 1, "output": {"width": 16, "height": 16}, "generator": "remotion",
                "required_capability": GENERATOR_CAPABILITIES["remotion"], "visual_prompt": "revised" if scene == changed_scene else "original",
                "reference_assets": [], "status": "candidate_only", "human_confirmed": False, "mutates_vkp_timeline": False,
            }
            unit["unit_sha256"] = payload_sha256(unit, "unit_sha256")
            units.append(write_json(f"{version}-{scene}.json", unit))
            if include_candidates:
                candidate = root / f"{scene}.png"
                Image.new("RGB", (16, 16)).save(candidate)
                candidates[scene] = candidate
        board = snapshot(script, units, candidates)
        review = {
            "schema": project.PLAN_REVIEW_SCHEMA, "project_id": "test-project", "board_sha256": board["sha256"],
            "story_sha256": file_sha256(story), "decision": "confirmed", "reviewer_kind": "human", "synthetic_only": True,
            "look_review": {row["scene_id"]: "synthetic abstract graphic" for row in board["shots"]},
        }
        return write_json(f"{version}-board.json", board), write_json(f"{version}-review.json", review)

    return story, write_json, reviewed_board


def test_lost_candidates_recover_without_moving_other_shots(tmp_path):
    story, write, reviewed = make_project(tmp_path)
    board, review = reviewed("start", include_candidates=True)
    first = write("v1.json", project.start("test-project", board, story, review))
    (tmp_path / "s1.png").unlink()
    (tmp_path / "s2.png").unlink()
    assert [shot["status"] for shot in project.status(first)["shots"]] == [
        "candidate_unavailable", "candidate_unavailable", "ready_for_review",
    ]
    second = write("v2.json", project.record(first, "s1", "rework", reason="replace missing asset"))
    third = write("v3.json", project.record(second, "s2", "rework", reason="replace missing asset"))
    assert [shot["status"] for shot in project.status(third)["shots"]] == [
        "needs_rework", "needs_rework", "ready_for_review",
    ]
    first_job = project.status(third)["shots"][0]
    assert first_job["candidate"] is None and first_job["reason"] == "replace missing asset"


def test_revised_board_requires_same_version_review_and_preserves_failures(tmp_path):
    story, write, reviewed = make_project(tmp_path)
    board, review = reviewed("start")
    first = write("v1.json", project.start("test-project", board, story, review))
    failed = write("v2.json", project.record(first, "s3", "failed", reason="no candidate returned"))
    newer, newer_review = reviewed("updated", changed_scene="s2")
    with pytest.raises(ContractError, match="review the current story"):
        project.revise(failed, newer, story, review)
    revised = project.revise(failed, newer, story, newer_review)
    assert [row["status"] for row in revised["jobs"].values()] == ["queued", "needs_rework", "failed"]
    assert revised["jobs"]["s3"]["reason"] == "no candidate returned"
    assert revised["previous_revision"]["path"] == str(failed)
    path = write("v3.json", revised)
    with pytest.raises(ContractError, match="not valid"):
        project.record(path, "s1", "retry", reason="cannot retry a queued shot")
    with pytest.raises(ContractError, match="record each shot"):
        project.export(path, tmp_path / "unused.mp4", tmp_path / "unused.srt", newer_review, tmp_path / "pair")


def test_creative_choices_and_current_return_are_bound_to_the_project(tmp_path):
    story, write, reviewed = make_project(tmp_path)
    board, review = reviewed("start")
    script = tmp_path / "script.md"
    brief = tmp_path / "brief.md"
    brief.write_text("Synthetic requirements brief.", encoding="utf8")
    other_story = tmp_path / "other-story.md"
    other_story.write_text("Unselected synthetic option.", encoding="utf8")
    options = write("options.json", project.creative_options("test-project", brief, script, [story, other_story], []))

    def approve(name, artifact, attachments=()):
        return write(name, build_approval_record(
            "storyboard", artifact, approved_by="simulated operator", approved_at="2026-12-05T12:00:00+08:00",
            attachments=attachments,
        ))

    other = approve("other-approval.json", options, [{"role": "story", "path": str(other_story)}])
    with pytest.raises(ContractError, match="exact story"):
        project.start("test-project", board, story, review, options, other)
    choice = approve("approval.json", options, [{"role": "story", "path": str(story)}])
    selected = write("selected.json", project.start("test-project", board, story, review, options, choice))
    unit = tmp_path / "start-s1.json"
    scene_review = approve("shot-approval.json", unit)
    preflight = write("preflight.json", {
        "schema": CAPABILITY_PREFLIGHT_SCHEMA, "checked_at": "2026-12-05T12:00:00+08:00",
        "capabilities": [{"id": "remotion_render", "ready": True, "installation_performed": False,
                          "probe_method": "manual_operator_verification"}],
    })
    previous_task = tmp_path / "task-1"
    prepare = write("prepared.json", project.prepare_shot(selected, "s1", scene_review, preflight, previous_task))
    assert project.status(prepare)["shots"][0]["generation_stage"] == "local_task_prepared_no_submission"
    with pytest.raises(ContractError, match="unassigned queued"):
        project.prepare_shot(prepare, "s1", scene_review, preflight, tmp_path / "redundant-task")
    task = project.read_json_object(previous_task / "generation-task.json", "task")
    failure_data = {
        "schema": GENERATION_RECEIPT_SCHEMA, "task_id": task["task_id"], "task_sha256": task["task_sha256"],
        "generator": "remotion", "published": False, "fallback_used": False, "status": "failed", "error": "fixture failed",
    }
    with pytest.raises(ContractError, match="synthetic scope"):
        project.import_shot(prepare, "s1", write("unmarked.json", failure_data))
    failure = write("failure.json", {**failure_data, "synthetic_only": True})
    failed = write("failed.json", project.import_shot(prepare, "s1", failure))
    assert project.status(failed)["shots"][0]["generation_result"]["reported_status"] == "failed"
    retry = write("retry.json", project.record(failed, "s1", "retry", reason="operator requested retry"))
    new_task = tmp_path / "task-2"
    prepared_new = write("prepared-new.json", project.prepare_shot(retry, "s1", scene_review, preflight, new_task))
    with pytest.raises(ContractError, match="exact task"):
        project.import_shot(prepared_new, "s1", failure)

    new = project.read_json_object(new_task / "generation-task.json", "task")
    output_dir = new_task / "media"
    output_dir.mkdir()
    output = output_dir / "mock-claimed-size.png"
    Image.new("RGB", (12, 12)).save(output)
    data = {
        **failure_data, "task_id": new["task_id"], "task_sha256": new["task_sha256"], "synthetic_only": True,
        "status": "completed", "output": artifact_reference(output, "simulated image"),
        "technical_verification": {"width": 16, "height": 16, "probe_method": "synthetic", "decodable_image": True},
        "visual_verification": {"inspected": True, "blank": False, "black": False, "wrong_composition": False,
                                "representative_frames": [artifact_reference(output, "simulated image")]},
    }
    with pytest.raises(ContractError, match="local media probe found mismatched"):
        project.import_shot(prepared_new, "s1", write("wrong-geometry.json", data))
