from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from video_creation_pipeline.contract_io import (
    artifact_reference,
    atomic_write_json,
    file_sha256,
    payload_sha256,
    read_json_object,
)
from video_creation_pipeline.creative_gates import build_approval_record
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.generation_contracts import (
    CAPABILITY_PREFLIGHT_SCHEMA,
    GENERATOR_CAPABILITIES,
    SHOT_GENERATION_UNIT_SCHEMA,
)
from video_creation_pipeline.video_revision import snapshot
from video_creation_pipeline import video_revision_project as project
from video_creation_pipeline.video_upstream_intake import (
    CHILD_SUBSTITUTION_REVIEW_SCHEMA,
    INSURANCE_INTAKE_SCHEMA,
)

REVISION_SCRIPT = ROOT / "scripts" / "video_revision.py"


def _run_managed_cli(tmp_path: Path, *args: object, expect_ok: bool = True) -> tuple[int, dict]:
    pythonpath = os.environ.get("PYTHONPATH", "")
    merged_pythonpath = f"{SRC}{os.pathsep}{pythonpath}" if pythonpath else str(SRC)
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": merged_pythonpath,
    }

    cmd = [
        sys.executable,
        "-B",
        str(REVISION_SCRIPT),
        *map(str, args),
    ]
    proc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", check=False)
    if expect_ok:
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
        return proc.returncode, json.loads(proc.stdout)
    assert proc.returncode != 0, (args, proc.stdout, proc.stderr)
    err_text = proc.stderr.strip() or proc.stdout.strip()
    return proc.returncode, json.loads(err_text)


def _write_intake_answers(
    path: Path,
    *,
    project_id: str,
    contains_children_planned: bool,
    visual_bounds: str,
    overrides: dict | None = None,
) -> Path:
    payload = {
        "project_id": project_id,
        "synthetic_only": True,
        "contains_children_planned": contains_children_planned,
        "decision": "confirmed",
        "reviewer_kind": "human",
        "confirmed_by": "simulated-author",
        "confirmed_at": "2026-12-06T12:00:00+08:00",
        "six_questions": {
            "target_audience": "虚构受众：关注家庭医疗保障条款解释的成年投保人",
            "core_pain_point": "虚构痛点：分不清等待期、免赔额与报销范围的区别",
            "coverage_and_fact_scope": "虚构范围：仅解释一般医疗条款结构，不涉及具体在售产品或赔付承诺",
            "narrative_hook_and_story_angle": "虚构角度：用三段式日常账单对比说明条款阅读顺序",
            "visual_persona_and_safety_bounds": visual_bounds,
            "cta_and_compliance_boundary": "虚构引导：提醒先核对合同条款，不做买了就赔承诺",
        },
    }
    if overrides:
        for k, v in overrides.items():
            if k == "six_questions" and isinstance(v, dict):
                payload["six_questions"] = {**payload["six_questions"], **v}
            else:
                payload[k] = v
    return atomic_write_json(payload, path)


def _setup_common_assets(root: Path, *, project_id: str, scenes: list[dict], looks: list[str]):
    brief = root / "brief.md"
    brief.write_text("虚构需求简报：用于测试上游流程。\n", encoding="utf-8")
    script = root / "script.md"
    script.write_text("虚构剧本：理赔审核以合同条款为准。\n", encoding="utf-8")
    story_a = root / "story-a.md"
    story_a.write_text("虚构故事版本A：家庭保障清单拆解。\n", encoding="utf-8")
    story_b = root / "story-b.md"
    story_b.write_text("虚构故事版本B：保单条款核对三步法。\n", encoding="utf-8")

    look_paths = {}
    for idx, name in enumerate(looks):
        p = root / name
        Image.new("RGB", (16, 16), color=(40 + idx * 30, 100 + idx * 20, 160)).save(p)
        look_paths[name] = p

    edit_job = atomic_write_json({"synthetic_only": True}, root / "edit-job.json")

    def build_board(tag: str, scene_specs: list[dict], *, story_file: Path, references: dict[str, list[Path]]):
        units = []
        for spec in scene_specs:
            sid = spec["scene_id"]
            unit = {
                "schema": SHOT_GENERATION_UNIT_SCHEMA,
                "source_edit_job": artifact_reference(edit_job, "job"),
                "scene_id": sid,
                "title": spec.get("title", sid),
                "duration_s": 2,
                "media_type": "image",
                "output": {"width": 16, "height": 16},
                "generator": "remotion",
                "required_capability": GENERATOR_CAPABILITIES["remotion"],
                "narration": spec.get("narration", "虚构口播说明条款。"),
                "visual_prompt": spec["visual_prompt"],
                "reference_assets": [],
                "status": "candidate_only",
                "human_confirmed": False,
                "mutates_vkp_timeline": False,
            }
            if "contains_children" in spec:
                unit["contains_children"] = spec["contains_children"]
            if "subject_tags" in spec:
                unit["subject_tags"] = spec["subject_tags"]
            unit["unit_sha256"] = payload_sha256(unit, "unit_sha256")
            units.append(atomic_write_json(unit, root / f"{tag}-{sid}.json"))
        board = snapshot(script, units, {}, references)
        board_path = atomic_write_json(board, root / f"{tag}-board.json")
        review_path = atomic_write_json(
            {
                "schema": project.PLAN_REVIEW_SCHEMA,
                "project_id": project_id,
                "board_sha256": board["sha256"],
                "story_sha256": file_sha256(story_file),
                "decision": "confirmed",
                "reviewer_kind": "human",
                "synthetic_only": True,
                "qc_profile": "insurance",
                "look_review": {row["scene_id"]: "虚构定妆参考已核对" for row in board["shots"]},
            },
            root / f"{tag}-plan-review.json",
        )
        return board_path, review_path, units

    preflight = atomic_write_json(
        {
            "schema": CAPABILITY_PREFLIGHT_SCHEMA,
            "checked_at": "2026-12-06T12:00:00+08:00",
            "capabilities": [
                {
                    "id": "remotion_render",
                    "ready": True,
                    "installation_performed": False,
                    "probe_method": "manual_operator_verification",
                }
            ],
        },
        root / "preflight.json",
    )
    return {
        "brief": brief,
        "script": script,
        "story_a": story_a,
        "story_b": story_b,
        "looks": look_paths,
        "preflight": preflight,
        "build_board": build_board,
    }


def _approve_storyboard(path: Path, artifact: Path, attachments: list[dict]) -> Path:
    return atomic_write_json(
        build_approval_record(
            "storyboard",
            artifact,
            approved_by="simulated-author",
            approved_at="2026-12-06T12:05:00+08:00",
            attachments=attachments,
        ),
        path,
    )


def _write_child_review(
    path: Path,
    *,
    project_id: str,
    scene_id: str,
    mode: str,
    replacement_prompt: str,
    replacement_look: Path | None = None,
    unit_sha256: str | None = None,
    overrides: dict | None = None,
) -> Path:
    payload: dict = {
        "schema": CHILD_SUBSTITUTION_REVIEW_SCHEMA,
        "project_id": project_id,
        "scene_id": scene_id,
        "substitution_mode": mode,
        "replacement_prompt": replacement_prompt,
        "replacement_look": artifact_reference(replacement_look, "non-person replacement look") if replacement_look else None,
        "no_child_depiction_verified": True,
        "no_person_in_substitution_verified": True,
        "decision": "confirmed",
        "reviewer_kind": "human",
        "reviewed_by": "simulated-compliance-reviewer",
        "reviewed_at": "2026-12-06T12:10:00+08:00",
        "review_note": "已人工确认替换为非人物/纯文本镜头，不调用生成",
        "synthetic_only": True,
        "external_generation_called": False,
    }
    if unit_sha256:
        payload["unit_sha256"] = unit_sha256
    if overrides:
        payload.update(overrides)
    return atomic_write_json(payload, path)


def test_fictional_no_children_path_intake_options_reselect_and_prepare_shot_via_managed_cli(tmp_path):
    project_id = "SYN-NO-CHILD-01"
    assets = _setup_common_assets(
        tmp_path,
        project_id=project_id,
        scenes=[],
        looks=["adult-host-a.png", "adult-host-b.png", "prop-card.png"],
    )
    answers = _write_intake_answers(
        tmp_path / "answers.json",
        project_id=project_id,
        contains_children_planned=False,
        visual_bounds="成年讲解人与纯文字条款卡片出镜，无儿童出镜",
    )
    intake_json = tmp_path / "intake.json"
    _, intake_res = _run_managed_cli(
        tmp_path,
        "project",
        "intake",
        "--project-id",
        project_id,
        "--answers",
        answers,
        "--output",
        intake_json,
    )
    assert intake_res["schema"] == INSURANCE_INTAKE_SCHEMA
    assert intake_res["contains_children_planned"] is False
    assert intake_res["external_generation_called"] is False

    options_json = tmp_path / "options.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "options",
        "--project-id",
        project_id,
        "--brief",
        assets["brief"],
        "--script",
        assets["script"],
        "--intake",
        intake_json,
        "--story-option",
        assets["story_a"],
        "--story-option",
        assets["story_b"],
        "--look-option",
        assets["looks"]["adult-host-a.png"],
        "--look-option",
        assets["looks"]["adult-host-b.png"],
        "--look-option",
        assets["looks"]["prop-card.png"],
        "--output",
        options_json,
    )
    board_path, review_path, units = assets["build_board"](
        "b1",
        [
            {"scene_id": "s1", "visual_prompt": "成年讲者展示合同封面"},
            {"scene_id": "s2", "visual_prompt": "蓝色条款卡片展开等待期说明"},
        ],
        story_file=assets["story_a"],
        references={
            "s1": [assets["looks"]["adult-host-a.png"], assets["looks"]["adult-host-b.png"]],
            "s2": [assets["looks"]["adult-host-a.png"], assets["looks"]["prop-card.png"]],
        },
    )
    approval_1 = _approve_storyboard(
        tmp_path / "approval-1.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s1", "path": str(assets["looks"]["adult-host-a.png"])},
            {"role": "look:s2", "path": str(assets["looks"]["adult-host-a.png"])},
        ],
    )
    v1 = tmp_path / "v1.json"
    _, start_res = _run_managed_cli(
        tmp_path,
        "project",
        "start",
        "--project-id",
        project_id,
        "--board",
        board_path,
        "--story",
        assets["story_a"],
        "--review",
        review_path,
        "--creative-options",
        options_json,
        "--creative-approval",
        approval_1,
        "--output",
        v1,
    )
    assert start_res["intake"]["sha256"] == file_sha256(intake_json)

    _, audit_res = _run_managed_cli(tmp_path, "project", "check-children", "--project", v1)
    assert audit_res["all_child_shots_resolved"] is True
    assert audit_res["blocked_scenes"] == []
    assert audit_res["external_generation_called"] is False
    assert all(row["substitution_status"] == "not_required" for row in audit_res["shots"])

    # Attach candidate on s1 and prepare local task for s2 without calling generation.
    s1_cand = tmp_path / "s1-cand.png"
    Image.new("RGB", (16, 16), color=(10, 20, 30)).save(s1_cand)
    v2 = tmp_path / "v2.json"
    _run_managed_cli(
        tmp_path, "project", "record", "--project", v1, "--scene", "s1", "--event", "candidate", "--candidate", s1_cand, "--output", v2
    )
    s2_approval = _approve_storyboard(tmp_path / "s2-unit-approval.json", units[1], [])
    v3 = tmp_path / "v3.json"
    task_dir_1 = tmp_path / "task-s2-1"
    _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v2,
        "--scene",
        "s2",
        "--approval",
        s2_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        task_dir_1,
        "--output",
        v3,
    )
    reviewed_inputs_1 = read_json_object(task_dir_1 / "reviewed-inputs.json", "reviewed inputs")
    assert reviewed_inputs_1["child_safety"]["status"] == "clear_no_children"
    assert reviewed_inputs_1["external_execution_submitted"] is False

    # Re-select look ONLY on s2 -> impact predicts s2 only, s1 remains reusable.
    approval_2 = _approve_storyboard(
        tmp_path / "approval-2.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s1", "path": str(assets["looks"]["adult-host-a.png"])},
            {"role": "look:s2", "path": str(assets["looks"]["prop-card.png"])},
        ],
    )
    impact_out = tmp_path / "impact-look.json"
    _, impact_res = _run_managed_cli(
        tmp_path,
        "project",
        "impact",
        "--project",
        v3,
        "--creative-approval",
        approval_2,
        "--output",
        impact_out,
    )
    assert impact_res["recompute_layers"]["look_changed_scenes"] == ["s2"]
    assert impact_res["recompute_layers"]["shots_to_regenerate"] == ["s2"]
    assert impact_res["recompute_layers"]["reusable_shots"] == ["s1"]

    v4 = tmp_path / "v4.json"
    _, reselect_look_res = _run_managed_cli(
        tmp_path,
        "project",
        "reselect",
        "--project",
        v3,
        "--creative-approval",
        approval_2,
        "--output",
        v4,
    )
    assert reselect_look_res["jobs"]["s1"]["status"] == "ready_for_review"
    assert reselect_look_res["jobs"]["s2"]["status"] == "needs_rework"
    assert "generation_task" not in reselect_look_res["jobs"]["s2"]

    # Prepare s2 again after look re-selection.
    v5 = tmp_path / "v5.json"
    task_dir_2 = tmp_path / "task-s2-2"
    _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v4,
        "--scene",
        "s2",
        "--approval",
        s2_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        task_dir_2,
        "--output",
        v5,
    )
    assert read_json_object(task_dir_2 / "reviewed-inputs.json", "inputs")["chosen_look"]["sha256"] == file_sha256(
        assets["looks"]["prop-card.png"]
    )

    # Re-select story (story-a -> story-b) -> s1 candidate invalidated for new story.
    board_doc = read_json_object(board_path, "board")
    review_story_b = atomic_write_json(
        {
            "schema": project.PLAN_REVIEW_SCHEMA,
            "project_id": project_id,
            "board_sha256": board_doc["sha256"],
            "story_sha256": file_sha256(assets["story_b"]),
            "decision": "confirmed",
            "reviewer_kind": "human",
            "synthetic_only": True,
            "qc_profile": "insurance",
            "look_review": {row["scene_id"]: "切到故事B后已复核定妆" for row in board_doc["shots"]},
        },
        tmp_path / "review-story-b.json",
    )
    approval_3 = _approve_storyboard(
        tmp_path / "approval-3.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_b"])},
            {"role": "look:s1", "path": str(assets["looks"]["adult-host-a.png"])},
            {"role": "look:s2", "path": str(assets["looks"]["prop-card.png"])},
        ],
    )
    v6 = tmp_path / "v6.json"
    _, reselect_story_res = _run_managed_cli(
        tmp_path,
        "project",
        "reselect",
        "--project",
        v5,
        "--creative-approval",
        approval_3,
        "--review",
        review_story_b,
        "--output",
        v6,
    )
    assert reselect_story_res["project_event"]["story_changed"] is True
    assert reselect_story_res["jobs"]["s1"]["status"] == "needs_rework"
    assert reselect_story_res["jobs"]["s1"]["reason"] == "selected story changed"
    assert "generation_task" not in reselect_story_res["jobs"]["s2"]


def test_fictional_with_children_path_blocks_until_text_or_non_person_substitution_and_human_check(tmp_path):
    project_id = "SYN-WITH-CHILD-01"
    assets = _setup_common_assets(
        tmp_path,
        project_id=project_id,
        scenes=[],
        looks=["adult-host.png", "child-park-look.png", "prop-umbrella.png"],
    )
    answers = _write_intake_answers(
        tmp_path / "answers.json",
        project_id=project_id,
        contains_children_planned=True,
        visual_bounds="草拟方案中 s2/s3 涉及儿童日常场景，正式交付前须做纯文本或非人物替代并经人工检查",
    )
    intake_json = tmp_path / "intake.json"
    _run_managed_cli(
        tmp_path, "project", "intake", "--project-id", project_id, "--answers", answers, "--output", intake_json
    )
    options_json = tmp_path / "options.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "options",
        "--project-id",
        project_id,
        "--brief",
        assets["brief"],
        "--script",
        assets["script"],
        "--intake",
        intake_json,
        "--story-option",
        assets["story_a"],
        "--look-option",
        assets["looks"]["adult-host.png"],
        "--look-option",
        assets["looks"]["child-park-look.png"],
        "--look-option",
        assets["looks"]["prop-umbrella.png"],
        "--output",
        options_json,
    )
    board_path, review_path, units = assets["build_board"](
        "child",
        [
            {"scene_id": "s1", "visual_prompt": "成年讲者翻阅保单条款目录"},
            {"scene_id": "s2", "visual_prompt": "小女孩在客厅地毯玩耍，引出少儿医疗免赔额"},
            {"scene_id": "s3", "visual_prompt": "周末公园出行提示", "contains_children": True, "subject_tags": ["child"]},
        ],
        story_file=assets["story_a"],
        references={
            "s1": [assets["looks"]["adult-host.png"]],
            "s2": [assets["looks"]["child-park-look.png"]],
            "s3": [assets["looks"]["child-park-look.png"], assets["looks"]["prop-umbrella.png"]],
        },
    )
    approval = _approve_storyboard(
        tmp_path / "approval.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s1", "path": str(assets["looks"]["adult-host.png"])},
            {"role": "look:s2", "path": str(assets["looks"]["child-park-look.png"])},
            {"role": "look:s3", "path": str(assets["looks"]["child-park-look.png"])},
        ],
    )
    v1 = tmp_path / "v1.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "start",
        "--project-id",
        project_id,
        "--board",
        board_path,
        "--story",
        assets["story_a"],
        "--review",
        review_path,
        "--creative-options",
        options_json,
        "--creative-approval",
        approval,
        "--output",
        v1,
    )
    _, audit_1 = _run_managed_cli(tmp_path, "project", "check-children", "--project", v1)
    assert audit_1["all_child_shots_resolved"] is False
    assert audit_1["blocked_scenes"] == ["s2", "s3"]
    assert audit_1["external_generation_called"] is False

    # Preparing child shot before substitution must fail closed.
    s2_unit_approval = _approve_storyboard(tmp_path / "s2-approval.json", units[1], [])
    _, blocked_prepare = _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v1,
        "--scene",
        "s2",
        "--approval",
        s2_unit_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        tmp_path / "blocked-task-s2",
        "--output",
        tmp_path / "blocked-v2.json",
        expect_ok=False,
    )
    assert blocked_prepare["status"] == "blocked"
    assert not (tmp_path / "blocked-task-s2").exists()

    # Negative substitution checks: still mentioning child / person / attaching look to text_only / AI reviewer.
    bad_child_prompt = _write_child_review(
        tmp_path / "bad-child-prompt.json",
        project_id=project_id,
        scene_id="s2",
        mode="text_only",
        replacement_prompt="文字卡片配小朋友和雨伞图案",
    )
    _run_managed_cli(
        tmp_path, "project", "substitute-child", "--project", v1, "--scene", "s2", "--human-check", bad_child_prompt, "--output", tmp_path / "bad1.json", expect_ok=False
    )
    bad_person_prompt = _write_child_review(
        tmp_path / "bad-person-prompt.json",
        project_id=project_id,
        scene_id="s2",
        mode="non_person",
        replacement_prompt="家长手持保单站在窗边",
    )
    _run_managed_cli(
        tmp_path, "project", "substitute-child", "--project", v1, "--scene", "s2", "--human-check", bad_person_prompt, "--output", tmp_path / "bad2.json", expect_ok=False
    )
    bad_text_look = _write_child_review(
        tmp_path / "bad-text-look.json",
        project_id=project_id,
        scene_id="s2",
        mode="text_only",
        replacement_prompt="纯文字条款卡片：展示等待期与免赔额计算示例",
        replacement_look=assets["looks"]["prop-umbrella.png"],
    )
    _run_managed_cli(
        tmp_path, "project", "substitute-child", "--project", v1, "--scene", "s2", "--human-check", bad_text_look, "--output", tmp_path / "bad3.json", expect_ok=False
    )
    bad_ai_review = _write_child_review(
        tmp_path / "bad-ai-review.json",
        project_id=project_id,
        scene_id="s2",
        mode="text_only",
        replacement_prompt="纯文字条款卡片：展示等待期与免赔额计算示例",
        overrides={"reviewer_kind": "ai"},
    )
    _run_managed_cli(
        tmp_path, "project", "substitute-child", "--project", v1, "--scene", "s2", "--human-check", bad_ai_review, "--output", tmp_path / "bad4.json", expect_ok=False
    )

    # Valid text_only substitution for s2.
    s2_review = _write_child_review(
        tmp_path / "s2-human-check.json",
        project_id=project_id,
        scene_id="s2",
        mode="text_only",
        replacement_prompt="纯文字条款卡片：医疗保障等待期与免赔额计算说明",
        unit_sha256=read_json_object(units[1], "u2")["unit_sha256"],
    )
    v2 = tmp_path / "v2.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "substitute-child",
        "--project",
        v1,
        "--scene",
        "s2",
        "--human-check",
        s2_review,
        "--mode",
        "text_only",
        "--output",
        v2,
    )

    # Valid non_person substitution for s3 with non-person prop look.
    s3_review = _write_child_review(
        tmp_path / "s3-human-check.json",
        project_id=project_id,
        scene_id="s3",
        mode="non_person",
        replacement_prompt="非人物静物画面：桌上的蓝色雨伞、存钱罐与合同文件夹，无任何人物出镜",
        replacement_look=assets["looks"]["prop-umbrella.png"],
        unit_sha256=read_json_object(units[2], "u3")["unit_sha256"],
    )
    v3 = tmp_path / "v3.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "substitute-child",
        "--project",
        v2,
        "--scene",
        "s3",
        "--human-check",
        s3_review,
        "--mode",
        "non_person",
        "--replacement-look",
        assets["looks"]["prop-umbrella.png"],
        "--output",
        v3,
    )

    audit_file = tmp_path / "child-audit-final.json"
    _, audit_2 = _run_managed_cli(tmp_path, "project", "check-children", "--project", v3, "--output", audit_file)
    assert audit_2["all_child_shots_resolved"] is True
    assert audit_2["blocked_scenes"] == []
    assert audit_2["external_generation_called"] is False

    # Prepare s2 (text_only) and s3 (non_person): verifies prompt replacement, look override, and no generation call.
    task_s2 = tmp_path / "task-s2"
    v4 = tmp_path / "v4.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v3,
        "--scene",
        "s2",
        "--approval",
        s2_unit_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        task_s2,
        "--output",
        v4,
    )
    gen_task_s2 = read_json_object(task_s2 / "generation-task.json", "s2 task")
    rev_inputs_s2 = read_json_object(task_s2 / "reviewed-inputs.json", "s2 inputs")
    assert gen_task_s2["visual_prompt"] == "纯文字条款卡片：医疗保障等待期与免赔额计算说明"
    assert gen_task_s2["execution_policy"]["network_execution_performed"] is False
    assert gen_task_s2["execution_policy"]["render_execution_performed"] is False
    assert rev_inputs_s2["chosen_look"] is None
    assert rev_inputs_s2["scene_references"] == []
    assert rev_inputs_s2["child_safety"]["substitution_mode"] == "text_only"
    assert rev_inputs_s2["external_execution_submitted"] is False

    s3_unit_approval = _approve_storyboard(tmp_path / "s3-approval.json", units[2], [])
    task_s3 = tmp_path / "task-s3"
    v5 = tmp_path / "v5.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v4,
        "--scene",
        "s3",
        "--approval",
        s3_unit_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        task_s3,
        "--output",
        v5,
    )
    gen_task_s3 = read_json_object(task_s3 / "generation-task.json", "s3 task")
    rev_inputs_s3 = read_json_object(task_s3 / "reviewed-inputs.json", "s3 inputs")
    assert gen_task_s3["visual_prompt"] == "非人物静物画面：桌上的蓝色雨伞、存钱罐与合同文件夹，无任何人物出镜"
    assert rev_inputs_s3["chosen_look"]["sha256"] == file_sha256(assets["looks"]["prop-umbrella.png"])
    assert rev_inputs_s3["scene_references"] == [rev_inputs_s3["chosen_look"]]
    assert rev_inputs_s3["child_safety"]["original_look_superseded"] is True


def test_legacy_project_compatibility_and_upgrade_via_reselect(tmp_path):
    project_id = "LEGACY-COMPAT-01"
    assets = _setup_common_assets(
        tmp_path,
        project_id=project_id,
        scenes=[],
        looks=["adult-host.png"],
    )
    board_path, review_path, _ = assets["build_board"](
        "legacy",
        [{"scene_id": "s1", "visual_prompt": "抽象盾牌图标与条款目录"}],
        story_file=assets["story_a"],
        references={"s1": [assets["looks"]["adult-host.png"]]},
    )
    legacy_plan = read_json_object(review_path, "legacy plan review")
    legacy_plan.pop("qc_profile", None)
    review_path = atomic_write_json(legacy_plan, review_path)
    # Build an older project state without intake, creative, child_substitutions, or qc_profile.
    cand = tmp_path / "legacy-s1.png"
    Image.new("RGB", (16, 16)).save(cand)
    legacy_state = {
        "schema": project.SCHEMA,
        "project_id": project_id,
        "board": artifact_reference(board_path, "shot board"),
        "story": artifact_reference(assets["story_a"], "story"),
        "plan_review": artifact_reference(review_path, "plan review"),
        "synthetic_only": True,
        "jobs": {"s1": {"status": "ready_for_review", "candidate": artifact_reference(cand, "candidate"), "reason": None}},
        "project_event": {"action": "start"},
        "previous_revision": None,
        "assembly": None,
        "qc": None,
        "delivery": None,
        "candidate_only": True,
        "human_video_review_required": True,
        "publish_authorized": False,
    }
    legacy_path = atomic_write_json(project._seal(legacy_state), tmp_path / "legacy-v1.json")

    _, status_res = _run_managed_cli(tmp_path, "project", "status", "--project", legacy_path)
    assert status_res["intake"] is None
    assert status_res["next_action"] == "assembly_review"
    assert status_res["child_safety"]["all_child_shots_resolved"] is True

    _, child_audit = _run_managed_cli(tmp_path, "project", "check-children", "--project", legacy_path)
    assert child_audit["intake_contains_children_planned"] is None
    assert child_audit["all_child_shots_resolved"] is True

    # Legacy project without creative can adopt story & look via reselect.
    options_json = tmp_path / "legacy-options.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "options",
        "--project-id",
        project_id,
        "--brief",
        assets["brief"],
        "--script",
        assets["script"],
        "--story-option",
        assets["story_a"],
        "--look-option",
        assets["looks"]["adult-host.png"],
        "--output",
        options_json,
    )
    approval = _approve_storyboard(
        tmp_path / "legacy-approval.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s1", "path": str(assets["looks"]["adult-host.png"])},
        ],
    )
    upgraded = tmp_path / "legacy-v2.json"
    _, up_res = _run_managed_cli(
        tmp_path,
        "project",
        "reselect",
        "--project",
        legacy_path,
        "--creative-options",
        options_json,
        "--creative-approval",
        approval,
        "--output",
        upgraded,
    )
    assert up_res["creative"]["looks"]["s1"]["sha256"] == file_sha256(assets["looks"]["adult-host.png"])


def test_input_changes_and_missing_inputs_fail_closed(tmp_path):
    project_id = "SYN-INPUT-FAIL-01"
    assets = _setup_common_assets(
        tmp_path,
        project_id=project_id,
        scenes=[],
        looks=["child-look-a.png", "child-look-b.png", "prop-card.png"],
    )

    # 1. Incomplete / placeholder / contradictory six-question intake fails closed.
    missing_q = _write_intake_answers(
        tmp_path / "missing-q.json",
        project_id=project_id,
        contains_children_planned=False,
        visual_bounds="纯文字卡片",
        overrides={"six_questions": {"cta_and_compliance_boundary": "待定"}},
    )
    _run_managed_cli(
        tmp_path, "project", "intake", "--project-id", project_id, "--answers", missing_q, "--output", tmp_path / "bad-in1.json", expect_ok=False
    )
    contradictory = _write_intake_answers(
        tmp_path / "contradictory.json",
        project_id=project_id,
        contains_children_planned=False,
        visual_bounds="安排小朋友在公园玩耍的镜头",
    )
    _run_managed_cli(
        tmp_path, "project", "intake", "--project-id", project_id, "--answers", contradictory, "--output", tmp_path / "bad-in2.json", expect_ok=False
    )

    # 2. Valid intake -> options -> start -> substitute-child on s2.
    answers = _write_intake_answers(
        tmp_path / "answers.json",
        project_id=project_id,
        contains_children_planned=True,
        visual_bounds="草拟中含儿童画面，须替代为非人物卡片并人工确认",
    )
    intake_json = tmp_path / "intake.json"
    _run_managed_cli(tmp_path, "project", "intake", "--project-id", project_id, "--answers", answers, "--output", intake_json)

    options_json = tmp_path / "options.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "options",
        "--project-id",
        project_id,
        "--brief",
        assets["brief"],
        "--script",
        assets["script"],
        "--intake",
        intake_json,
        "--story-option",
        assets["story_a"],
        "--story-option",
        assets["story_b"],
        "--look-option",
        assets["looks"]["child-look-a.png"],
        "--look-option",
        assets["looks"]["child-look-b.png"],
        "--look-option",
        assets["looks"]["prop-card.png"],
        "--output",
        options_json,
    )
    board_path, review_path, units = assets["build_board"](
        "inchange",
        [{"scene_id": "s2", "visual_prompt": "小男孩与家长在客厅看书"}],
        story_file=assets["story_a"],
        references={"s2": [assets["looks"]["child-look-a.png"], assets["looks"]["child-look-b.png"]]},
    )
    approval_1 = _approve_storyboard(
        tmp_path / "approval-1.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s2", "path": str(assets["looks"]["child-look-a.png"])},
        ],
    )
    v1 = tmp_path / "v1.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "start",
        "--project-id",
        project_id,
        "--board",
        board_path,
        "--story",
        assets["story_a"],
        "--review",
        review_path,
        "--creative-options",
        options_json,
        "--creative-approval",
        approval_1,
        "--output",
        v1,
    )
    s2_review = _write_child_review(
        tmp_path / "s2-review.json",
        project_id=project_id,
        scene_id="s2",
        mode="non_person",
        replacement_prompt="非人物静物画面：书桌上的护眼灯与合同条款卡",
        replacement_look=assets["looks"]["prop-card.png"],
    )
    v2 = tmp_path / "v2.json"
    _run_managed_cli(
        tmp_path, "project", "substitute-child", "--project", v1, "--scene", "s2", "--human-check", s2_review, "--output", v2
    )

    # 3. Changing look via reselect invalidates previous child human check (stale_recheck_required).
    approval_2 = _approve_storyboard(
        tmp_path / "approval-2.json",
        options_json,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s2", "path": str(assets["looks"]["child-look-b.png"])},
        ],
    )
    _, impact_res = _run_managed_cli(
        tmp_path,
        "project",
        "impact",
        "--project",
        v2,
        "--creative-approval",
        approval_2,
        "--output",
        tmp_path / "impact-stale.json",
    )
    assert impact_res["recompute_layers"]["child_safety_recheck_scenes"] == ["s2"]

    v3 = tmp_path / "v3.json"
    _run_managed_cli(
        tmp_path, "project", "reselect", "--project", v2, "--creative-approval", approval_2, "--output", v3
    )
    _, stale_audit = _run_managed_cli(tmp_path, "project", "check-children", "--project", v3)
    assert stale_audit["shots"][0]["substitution_status"] == "stale_recheck_required"
    assert "selected_look_changed" in stale_audit["shots"][0]["stale_reasons"]

    s2_unit_approval = _approve_storyboard(tmp_path / "s2-unit-approval.json", units[0], [])
    _run_managed_cli(
        tmp_path,
        "project",
        "prepare-shot",
        "--project",
        v3,
        "--scene",
        "s2",
        "--approval",
        s2_unit_approval,
        "--capability-preflight",
        assets["preflight"],
        "--work-dir",
        tmp_path / "stale-task",
        "--output",
        tmp_path / "stale-out.json",
        expect_ok=False,
    )

    # 4. Direct candidate attachment + export on unresolved child shot fails closed.
    s2_cand = tmp_path / "s2-cand.png"
    Image.new("RGB", (16, 16), color=(15, 25, 35)).save(s2_cand)
    v1_rec = tmp_path / "v1-recorded.json"
    _run_managed_cli(
        tmp_path, "project", "record", "--project", v1, "--scene", "s2", "--event", "candidate", "--candidate", s2_cand, "--output", v1_rec
    )
    dummy_master = tmp_path / "unused-master.mp4"
    dummy_master.write_bytes(b"00")
    dummy_srt = tmp_path / "unused.srt"
    dummy_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n测试\n", encoding="utf-8")
    dummy_asm = atomic_write_json(
        {
            "schema": project.ASSEMBLY_REVIEW_SCHEMA,
            "project_id": project_id,
            "revision_sha256": read_json_object(v1_rec, "v1_rec")["sha256"],
            "reviewer_kind": "human",
            "decision": "confirmed",
            "master_sha256": file_sha256(dummy_master),
            "srt_sha256": file_sha256(dummy_srt),
            "included_shots": ["s2"],
        },
        tmp_path / "dummy-asm.json",
    )
    _, blocked_export = _run_managed_cli(
        tmp_path,
        "project",
        "export",
        "--project",
        v1_rec,
        "--clean-master",
        dummy_master,
        "--reviewed-srt",
        dummy_srt,
        "--review",
        dummy_asm,
        "--output-dir",
        tmp_path / "blocked-pair",
        "--output",
        tmp_path / "blocked-export.json",
        expect_ok=False,
    )
    assert blocked_export["status"] == "blocked"
    assert "child-depicting shots" in blocked_export["reason"]

    # 5. Changing intake via options + reselect marks existing child substitution stale.
    answers_v2 = _write_intake_answers(
        tmp_path / "answers-v2.json",
        project_id=project_id,
        contains_children_planned=True,
        visual_bounds="更新后的六问：仍须非人物替代并重新人工确认",
    )
    intake_v2 = tmp_path / "intake-v2.json"
    _run_managed_cli(
        tmp_path, "project", "intake", "--project-id", project_id, "--answers", answers_v2, "--output", intake_v2
    )
    options_v2 = tmp_path / "options-v2.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "options",
        "--project-id",
        project_id,
        "--brief",
        assets["brief"],
        "--script",
        assets["script"],
        "--intake",
        intake_v2,
        "--story-option",
        assets["story_a"],
        "--look-option",
        assets["looks"]["child-look-a.png"],
        "--look-option",
        assets["looks"]["child-look-b.png"],
        "--output",
        options_v2,
    )
    approval_intake_v2 = _approve_storyboard(
        tmp_path / "approval-intake-v2.json",
        options_v2,
        [
            {"role": "story", "path": str(assets["story_a"])},
            {"role": "look:s2", "path": str(assets["looks"]["child-look-a.png"])},
        ],
    )
    v4_intake = tmp_path / "v4-intake.json"
    _run_managed_cli(
        tmp_path,
        "project",
        "reselect",
        "--project",
        v2,
        "--creative-options",
        options_v2,
        "--creative-approval",
        approval_intake_v2,
        "--output",
        v4_intake,
    )
    _, intake_stale_audit = _run_managed_cli(tmp_path, "project", "check-children", "--project", v4_intake)
    assert intake_stale_audit["shots"][0]["substitution_status"] == "stale_recheck_required"
    assert "intake_changed" in intake_stale_audit["shots"][0]["stale_reasons"]

    # 6. Missing replacement look or missing intake file fails closed.
    assets["looks"]["prop-card.png"].unlink()
    _, missing_look_audit = _run_managed_cli(tmp_path, "project", "check-children", "--project", v2)
    assert missing_look_audit["shots"][0]["substitution_status"] == "stale_recheck_required"
    assert "replacement_content_or_look_invalid" in missing_look_audit["shots"][0]["stale_reasons"]

    intake_json.unlink()
    _run_managed_cli(tmp_path, "project", "status", "--project", v2, expect_ok=False)


def test_intake_optional_synthetic_policy_scan_blocks_prohibited_claim(tmp_path):
    from datetime import datetime, timedelta, timezone
    from video_creation_pipeline.insurance_content_gate import default_insurance_policy_path

    now = datetime.now(timezone.utc).replace(microsecond=0)
    policy = json.loads(default_insurance_policy_path().read_text(encoding="utf-8"))
    policy["policy_id"] = "synthetic-intake-policy"
    policy["reviewed_at"] = (now - timedelta(days=1)).isoformat()
    policy["review_due_at"] = (now + timedelta(days=30)).isoformat()
    for src in policy["official_sources"]:
        src["lifecycle"] = "effective"
        src["effective_from"] = (now - timedelta(days=2)).isoformat()
    policy["policy_pack_sha256"] = payload_sha256(policy, "policy_pack_sha256")
    policy_path = atomic_write_json(policy, tmp_path / "synthetic-policy.json")

    risky_answers = _write_intake_answers(
        tmp_path / "risky-answers.json",
        project_id="SYN-POLICY-01",
        contains_children_planned=False,
        visual_bounds="纯文字条款卡片",
        overrides={"six_questions": {"cta_and_compliance_boundary": "这款保险买了就赔"}},
    )
    _, blocked = _run_managed_cli(
        tmp_path,
        "project",
        "intake",
        "--project-id",
        "SYN-POLICY-01",
        "--answers",
        risky_answers,
        "--insurance-policy",
        policy_path,
        "--check-at",
        now.isoformat(),
        "--output",
        tmp_path / "risky-intake.json",
        expect_ok=False,
    )
    assert blocked["status"] == "blocked"
    assert "policy" in blocked["reason"]

    clean_answers = _write_intake_answers(
        tmp_path / "clean-answers.json",
        project_id="SYN-POLICY-01",
        contains_children_planned=False,
        visual_bounds="纯文字条款卡片",
        overrides={"six_questions": {"cta_and_compliance_boundary": "虚构引导：提醒先核对合同条款与责任范围，不做确定赔付或收益保证"}},
    )
    _, clean_res = _run_managed_cli(
        tmp_path,
        "project",
        "intake",
        "--project-id",
        "SYN-POLICY-01",
        "--answers",
        clean_answers,
        "--insurance-policy",
        policy_path,
        "--check-at",
        now.isoformat(),
        "--output",
        tmp_path / "clean-intake.json",
    )
    assert clean_res["policy_scan"]["policy"]["sha256"] == file_sha256(policy_path)
    assert clean_res["policy_scan"]["blocking_matches"] == 0
