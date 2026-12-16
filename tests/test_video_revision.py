from pathlib import Path

import pytest

from video_creation_pipeline.contract_io import artifact_reference, atomic_write_json, payload_sha256
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.generation_contracts import GENERATOR_CAPABILITIES, SHOT_GENERATION_UNIT_SCHEMA
from video_creation_pipeline.video_revision import board_status, compare_boards, snapshot


def test_changed_shot_does_not_invalidate_unchanged_candidates(tmp_path):
    def write_text(name, value):
        path = tmp_path / name
        path.write_text(value, encoding="utf-8")
        return path

    def revision(version, script, job, change, refs):
        shots, candidates = [], {}
        for index in (1, 2, 3):
            scene_id = f"scene-{index}"
            unit = {
                "schema": SHOT_GENERATION_UNIT_SCHEMA,
                "source_edit_job": artifact_reference(job, "job"),
                "scene_id": scene_id, "title": scene_id, "duration_s": 4,
                "media_type": "video", "output": {"width": 270, "height": 480},
                "generator": "remotion", "required_capability": GENERATOR_CAPABILITIES["remotion"],
                "visual_prompt": "revised" if change and index == 2 else "placeholder",
                "status": "candidate_only", "human_confirmed": False,
                "mutates_vkp_timeline": False, "reference_assets": [],
            }
            unit["unit_sha256"] = payload_sha256(unit, "unit_sha256")
            shots.append(atomic_write_json(unit, tmp_path / f"{version}-{scene_id}.json"))
            if version == "old":
                candidates[scene_id] = write_text(f"candidate-{scene_id}.txt", "local placeholder")
        return snapshot(script, shots, candidates, refs)

    first_script = write_text("old.md", "first script")
    next_script = write_text("new.md", "revised script")
    old_job = write_text("old-job.json", '{"revision":1}')
    new_job = write_text("new-job.json", '{"revision":2}')
    reference = write_text("reference.txt", "fixed reference placeholder")
    references = {"scene-1": [reference]}
    first = revision("old", first_script, old_job, False, references)
    revised = revision("new", next_script, new_job, True, references)
    inventory = board_status(first)
    assert inventory["status"] == "candidates_ready_for_review"
    assert inventory["candidate_only"] and inventory["human_video_review_required"]
    assert inventory["script"]["sha256"] == first["script"]["sha256"]
    assert inventory["shots"][0]["reference_assets"] == first["shots"][0]["references"]
    assert board_status(revised)["status"] == "candidates_pending"
    report = compare_boards(first, revised)
    assert [row["status"] for row in report["shots"]] == [
        "reusable_candidate", "needs_rework", "reusable_candidate",
    ]
    assert report["script_to_shots_needs_review"] and report["assembly_needs_review"]
    assert report["shots"][1]["reuse_candidate"] is None

    Path(first["shots"][0]["references"][0]["path"]).write_text("changed", encoding="utf-8")
    with pytest.raises(ContractError, match="changed after"):
        compare_boards(first, revised)
    with pytest.raises(ContractError, match="changed after"):
        board_status(first)
