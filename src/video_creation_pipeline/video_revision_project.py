"""Resume the existing local shot and subtitle workflow from one project record."""

from __future__ import annotations

from pathlib import Path

from .contract_io import artifact_reference, atomic_write_json, payload_sha256, read_json_object
from .creative_gates import validate_approval_record
from .errors import ContractError
from .generation_contracts import build_generation_task, validate_generation_receipt, write_generation_contract
from .video_revision import (
    _lock_reference,
    _media_shape,
    _validate_board,
    board_status,
    compare_boards,
    export_pair,
    probe_media_metadata,
)
from .video_upstream_intake import (
    CHILD_SAFETY_AUDIT_SCHEMA,
    build_child_substitution_record,
    build_insurance_intake,
    evaluate_shot_child_safety,
    validate_insurance_intake,
)


SCHEMA = "video_creation_pipeline.shot_revision_project.v1"
PLAN_REVIEW_SCHEMA = "video_creation_pipeline.shot_plan_review.v1"
ASSEMBLY_REVIEW_SCHEMA = "video_creation_pipeline.shot_assembly_review.v1"
CREATIVE_OPTIONS_SCHEMA = "video_creation_pipeline.shot_creative_options.v1"
TRANSITIONS = {
    "candidate": ({"queued", "needs_rework"}, "ready_for_review"),
    "failed": ({"queued", "needs_rework"}, "failed"),
    "retry": ({"failed", "skipped", "needs_rework"}, "queued"),
    "skip": ({"queued", "failed", "needs_rework"}, "skipped"),
    "rework": ({"ready_for_review"}, "needs_rework"),
}


def _read_bound(ref, label):
    return read_json_object(_lock_reference(ref, label), label)


def _load_validated_intake(intake_ref_or_path, *, expected_project_id=None, expected_synthetic_only=None):
    if isinstance(intake_ref_or_path, dict):
        intake_ref = intake_ref_or_path
        _lock_reference(intake_ref, "insurance creative intake")
    else:
        intake_ref = artifact_reference(intake_ref_or_path, "insurance creative intake")
    intake_doc = _read_bound(intake_ref, "insurance creative intake")
    validate_insurance_intake(
        intake_doc,
        expected_project_id=expected_project_id,
        expected_synthetic_only=expected_synthetic_only,
    )
    return intake_ref, intake_doc


def intake(project_id, answers_path, *, insurance_policy_path=None, check_at=None):
    return build_insurance_intake(
        project_id,
        answers_path,
        insurance_policy_path=insurance_policy_path,
        check_at=check_at,
    )


def creative_options(project_id, brief, script, stories, looks, *, intake_path=None):
    values = {
        "schema": CREATIVE_OPTIONS_SCHEMA, "project_id": project_id,
        "brief": artifact_reference(brief, "requirements brief"),
        "script": artifact_reference(script, "author-reviewed script"),
        "stories": [artifact_reference(path, "story option") for path in stories],
        "looks": [artifact_reference(path, "visual reference option") for path in looks],
        "candidate_only": True,
    }
    if not project_id.strip() or not stories:
        raise ContractError("provide a project ID and at least one story option")
    for ref in [values["brief"], values["script"], *values["stories"], *values["looks"]]:
        _lock_reference(ref, "creative option")
    if intake_path is not None:
        intake_ref, _ = _load_validated_intake(intake_path, expected_project_id=project_id.strip())
        values["intake"] = intake_ref
    return _seal(values)


def _select_creative(project_id, board, story_ref, options_path, approval_path, *, expected_intake_ref=None):
    if not options_path and not approval_path:
        return None
    if not options_path or not approval_path:
        raise ContractError("creative options and operator approval are both required")
    option_ref = artifact_reference(options_path, "creative options")
    options = _read_bound(option_ref, "creative options")
    approval_ref = artifact_reference(approval_path, "creative approval")
    approval = _read_bound(approval_ref, "creative approval")
    validate_approval_record(approval)
    if (
        options.get("schema") != CREATIVE_OPTIONS_SCHEMA or options.get("sha256") != payload_sha256(options, "sha256")
        or options.get("project_id") != project_id or options.get("script") != board["script"]
        or approval["target"] != "storyboard" or approval["artifact"] != option_ref
    ):
        raise ContractError("creative choice must confirm this project's current script and options")
    options_intake_ref = options.get("intake")
    if options_intake_ref is not None:
        _load_validated_intake(options_intake_ref, expected_project_id=project_id)
        if expected_intake_ref is not None and options_intake_ref != expected_intake_ref:
            raise ContractError("creative options and project intake do not match")
    attachments = {item["role"]: item["artifact"] for item in approval["attachments"]}
    selected_story = attachments.pop("story", None)
    if selected_story != story_ref or selected_story not in options["stories"]:
        raise ContractError("operator must select the exact story from current options")
    selected_looks = {}
    for item in board_status(board, validate_candidates=False)["shots"]:
        role = "look:" + item["scene_id"]
        refs = item["reference_assets"]
        chosen = attachments.pop(role, None)
        if (refs or chosen) and (chosen not in refs or chosen not in options["looks"]):
            raise ContractError(f"operator must select a bound look for {item['scene_id']}")
        if chosen:
            selected_looks[item["scene_id"]] = chosen
    if attachments:
        raise ContractError("creative approval contains unrecognized attachments")
    _lock_reference(options["brief"], "requirements brief")
    result = {
        "options": option_ref, "approval": approval_ref, "brief": options["brief"], "looks": selected_looks,
    }
    if options_intake_ref is not None:
        result["intake"] = options_intake_ref
    return result


def _candidate(path, row, *, task=None):
    unit = _read_bound(row["unit"], "shot generation unit")
    path = Path(path).resolve()
    candidate = artifact_reference(path, "local shot candidate")
    if unit["media_type"] == "video":
        if path.suffix.lower() != ".mp4":
            raise ContractError("a video shot expects a local MP4 candidate")
        width, height, _, duration = _media_shape(probe_media_metadata(path))
        if task and abs(duration - task["duration_s"]) > task["output"]["duration_tolerance_s"]:
            raise ContractError("local media probe found a mismatched video duration")
    else:
        from PIL import Image

        with Image.open(path) as image:
            width, height = image.size
            image.verify()
    if task and (width, height) != (task["output"]["width"], task["output"]["height"]):
        raise ContractError("local media probe found mismatched output dimensions")
    _lock_reference(candidate, "local shot candidate")
    return candidate


def _plan(project_id, board_path, story_path, review_path):
    if not isinstance(project_id, str) or not project_id.strip():
        raise ContractError("project ID is required")
    board_ref = artifact_reference(board_path, "shot board")
    story_ref = artifact_reference(story_path, "story")
    review_ref = artifact_reference(review_path, "shot plan review")
    board = _read_bound(board_ref, "shot board")
    status = board_status(board)
    _lock_reference(story_ref, "story")
    review = _read_bound(review_ref, "shot plan review")
    notes = review.get("look_review")
    if (
        review.get("schema") != PLAN_REVIEW_SCHEMA
        or review.get("project_id") != project_id
        or review.get("board_sha256") != board["sha256"]
        or review.get("story_sha256") != story_ref["sha256"]
        or review.get("decision") != "confirmed"
        or review.get("reviewer_kind") != "human"
        or type(review.get("synthetic_only")) is not bool
        or not isinstance(notes, dict)
        or set(notes) != {shot["scene_id"] for shot in status["shots"]}
        or any(not isinstance(note, str) or not note.strip() for note in notes.values())
    ):
        raise ContractError("review the current story, script and each shot's visual references")
    profile = review.get("qc_profile", "general")
    if profile not in ("general", "insurance"):
        raise ContractError("unsupported project QC profile")
    return board, board_ref, story_ref, review_ref, review["synthetic_only"], profile


def _seal(state):
    state["sha256"] = payload_sha256(state, "sha256")
    return state


def start(
    project_id,
    board_path,
    story_path,
    review_path,
    options_path=None,
    creative_approval=None,
    *,
    intake_path=None,
):
    board, board_ref, story_ref, review_ref, synthetic_only, profile = _plan(project_id, board_path, story_path, review_path)
    explicit_intake_ref = None
    if intake_path is not None:
        explicit_intake_ref, _ = _load_validated_intake(
            intake_path,
            expected_project_id=project_id,
            expected_synthetic_only=synthetic_only,
        )
    jobs = {}
    for row in board["shots"]:
        candidate = _candidate(row["candidate"]["path"], row) if row["candidate"] else None
        jobs[row["scene_id"]] = {
            "status": "ready_for_review" if candidate else "queued", "candidate": candidate, "reason": None,
        }
    result = {
        "schema": SCHEMA, "project_id": project_id, "board": board_ref, "story": story_ref,
        "plan_review": review_ref, "synthetic_only": synthetic_only, "jobs": jobs,
        "qc_profile": profile,
        "project_event": {"action": "start"}, "previous_revision": None, "assembly": None, "qc": None, "delivery": None,
        "candidate_only": True, "human_video_review_required": True, "publish_authorized": False,
    }
    creative = _select_creative(
        project_id,
        board,
        story_ref,
        options_path,
        creative_approval,
        expected_intake_ref=explicit_intake_ref,
    )
    if creative:
        result["creative"] = creative
    intake_ref = (creative or {}).get("intake") or explicit_intake_ref
    if intake_ref is not None:
        _load_validated_intake(
            intake_ref,
            expected_project_id=project_id,
            expected_synthetic_only=synthetic_only,
        )
        result["intake"] = intake_ref
    return _seal(result)


def _load(path):
    ref = artifact_reference(path, "project revision")
    state = _read_bound(ref, "project revision")
    if (
        state.get("schema") != SCHEMA
        or state.get("sha256") != payload_sha256(state, "sha256")
        or state.get("candidate_only") is not True
        or state.get("human_video_review_required") is not True
        or state.get("publish_authorized") is not False
    ):
        raise ContractError("project revision integrity check failed")
    board = _read_bound(state["board"], "shot board")
    rows = _validate_board(board, validate_candidates=False)
    _lock_reference(state["story"], "story")
    plan = _read_bound(state["plan_review"], "shot plan review")
    if plan.get("qc_profile") == "insurance" and state.get("qc_profile") != "insurance":
        raise ContractError("insurance QC profile does not match the reviewed plan")
    if state.get("intake") is not None:
        _load_validated_intake(
            state["intake"],
            expected_project_id=state["project_id"],
            expected_synthetic_only=state["synthetic_only"],
        )
    if state.get("creative"):
        for key in ("options", "approval", "brief"):
            _lock_reference(state["creative"][key], f"creative {key}")
        if state["creative"].get("intake") is not None:
            _load_validated_intake(
                state["creative"]["intake"],
                expected_project_id=state["project_id"],
                expected_synthetic_only=state["synthetic_only"],
            )
    jobs = state.get("jobs")
    valid_statuses = {target for _, target in TRANSITIONS.values()}
    if (
        not isinstance(jobs, dict) or set(jobs) != set(rows)
        or any(
            not isinstance(job, dict) or job.get("status") not in valid_statuses
            or (job["status"] == "ready_for_review") != isinstance(job.get("candidate"), dict)
            for job in jobs.values()
        )
    ):
        raise ContractError("project revision and storyboard disagree")
    return state, ref, board, rows


def _evaluate_project_child_safety(state, board, rows):
    intake_ref = state.get("intake")
    intake_doc = _read_bound(intake_ref, "insurance creative intake") if intake_ref else None
    intake_sha = intake_ref.get("sha256") if isinstance(intake_ref, dict) else None
    looks = (state.get("creative") or {}).get("looks") or {}
    substitutions = state.get("child_substitutions") or {}
    shots = []
    blocked_scenes = []
    for row in board["shots"]:
        scene_id = row["scene_id"]
        unit = _read_bound(rows[scene_id]["unit"], "shot generation unit")
        entry = evaluate_shot_child_safety(
            scene_id=scene_id,
            unit=unit,
            render_fingerprint=rows[scene_id]["render_fingerprint"],
            story_sha256=state["story"]["sha256"],
            intake_sha256=intake_sha,
            chosen_look=looks.get(scene_id),
            extra_references=rows[scene_id]["references"],
            substitution=substitutions.get(scene_id),
        )
        job_status = (state["jobs"].get(scene_id) or {}).get("status")
        entry["job_status"] = job_status
        if entry["substitution_required"] and entry["substitution_status"] != "substituted_and_human_checked" and job_status != "skipped":
            blocked_scenes.append(scene_id)
        shots.append(entry)
    return {
        "schema": CHILD_SAFETY_AUDIT_SCHEMA,
        "project_id": state["project_id"],
        "project_revision_sha256": state["sha256"],
        "intake_contains_children_planned": intake_doc.get("contains_children_planned") if intake_doc else None,
        "shots": shots,
        "blocked_scenes": blocked_scenes,
        "all_child_shots_resolved": not blocked_scenes,
        "external_generation_called": False,
    }


def _next(state, previous, event):
    return {
        **state, "previous_revision": previous, "project_event": event,
        "assembly": None, "qc": None, "delivery": None,
    }


def _check_job_artifacts(jobs):
    for job in jobs.values():
        if job["candidate"]:
            _lock_reference(job["candidate"], "local shot candidate")


def status(path):
    state, _, board, rows = _load(path)
    child_audit = _evaluate_project_child_safety(state, board, rows)
    safety_by_scene = {row["scene_id"]: row for row in child_audit["shots"]}
    shots = []
    pending = False
    for item in board_status(board, validate_candidates=False)["shots"]:
        scene_id = item["scene_id"]
        job = state["jobs"][scene_id]
        try:
            _check_job_artifacts({scene_id: job})
        except (ContractError, OSError) as error:
            job = {**job, "status": "candidate_unavailable", "reason": str(error)}
        pending |= job["status"] not in {"ready_for_review", "skipped"}
        shot = {**item, **job, "unit": rows[scene_id]["unit"],
                "render_fingerprint": rows[scene_id]["render_fingerprint"],
                "child_safety": safety_by_scene[scene_id]}
        if job.get("generation_task"):
            shot["generation_stage"] = "local_task_prepared_no_submission"
        shots.append(shot)
    assembly = state["assembly"]
    qc_info = state.get("qc")
    delivery = state["delivery"]
    if assembly:
        _lock_reference(assembly["pair"], "subtitle review pair")
    qc_valid = False
    if qc_info:
        from .video_revision_qc import validate_comprehensive_qc_report

        try:
            qc_report = validate_comprehensive_qc_report(_read_bound(qc_info["report"], "comprehensive QC report"))
            qc_valid = (
                assembly is not None
                and qc_info.get("pair_sha256") == assembly["pair"]["sha256"]
                and (qc_report["inputs"].get("pair") or {}).get("sha256") == assembly["pair"]["sha256"]
            )
        except (ContractError, OSError) as error:
            qc_info = {**qc_info, "status": "qc_unavailable", "reason": str(error)}
    if delivery:
        _lock_reference(delivery["manifest"], "managed delivery manifest")
    ready = any(shot["status"] == "ready_for_review" for shot in shots)
    next_action = "shots" if pending or not ready else "assembly_review"
    if not child_audit["all_child_shots_resolved"] and next_action == "assembly_review":
        next_action = "child_shot_substitution_required"
    if assembly and not pending and ready:
        if delivery:
            next_action = "managed_preflight_and_human_review"
        elif not qc_info:
            next_action = "pre_selection_qc" if state.get("qc_profile") == "insurance" else "subtitle_selection"
        elif not qc_valid or not qc_info.get("selection_eligible"):
            next_action = "fix_qc_or_policy_before_selection"
        else:
            next_action = "subtitle_selection"
    return {
        "project_id": state["project_id"], "project_revision_sha256": state["sha256"], "story": state["story"],
        "script": board["script"], "synthetic_only": state["synthetic_only"], "shots": shots,
        "intake": state.get("intake"),
        "creative": state.get("creative"),
        "child_safety": child_audit,
        "event": state["project_event"], "next_action": next_action, "assembly": assembly,
        "qc": qc_info, "delivery": delivery,
        "candidate_only": True, "human_video_review_required": True, "publish_authorized": False,
    }


def record(path, scene_id, action, candidate=None, reason=None):
    state, previous, _, rows = _load(path)
    permitted, target = TRANSITIONS[action]
    job = state["jobs"].get(scene_id)
    if job is None or job["status"] not in permitted:
        raise ContractError("action is not valid for this shot's current state")
    if action == "candidate" and job.get("generation_task"):
        raise ContractError("import the receipt for this shot's current prepared task")
    if (action == "candidate") != bool(candidate) or (action != "candidate" and not (reason and reason.strip())):
        raise ContractError("attach the local candidate or record an explicit reason")
    jobs = {**state["jobs"], scene_id: {
        "status": target, "candidate": _candidate(candidate, rows[scene_id]) if candidate else None,
        "reason": reason,
    }}
    return _seal({**_next(state, previous, {"action": action, "scene_id": scene_id}), "jobs": jobs})


def revise(
    path,
    board_path,
    story_path,
    review_path,
    options_path=None,
    creative_approval=None,
    *,
    intake_path=None,
):
    state, previous, prior_board, _ = _load(path)
    board, board_ref, story_ref, review_ref, synthetic_only, profile = _plan(
        state["project_id"], board_path, story_path, review_path,
    )
    if synthetic_only != state["synthetic_only"]:
        raise ContractError("the project's synthetic evidence scope cannot change")
    explicit_intake_ref = None
    if intake_path is not None:
        explicit_intake_ref, _ = _load_validated_intake(
            intake_path,
            expected_project_id=state["project_id"],
            expected_synthetic_only=state["synthetic_only"],
        )
    previous_creative = state.get("creative")
    if previous_creative and not options_path and not creative_approval:
        options_path = previous_creative["options"]["path"]
        creative_approval = previous_creative["approval"]["path"]
    creative = _select_creative(
        state["project_id"],
        board,
        story_ref,
        options_path,
        creative_approval,
        expected_intake_ref=explicit_intake_ref,
    )
    story_changed = story_ref != state["story"]
    for row in prior_board["shots"]:
        row["candidate"] = state["jobs"][row["scene_id"]]["candidate"]
    prior_board["sha256"] = payload_sha256(prior_board, "sha256")
    delta = compare_boards(prior_board, board)
    jobs = {}
    for row in delta["shots"]:
        scene_id, change = row["scene_id"], row["status"]
        if change == "removed":
            continue
        if change in {"needs_rework", "new_shot"}:
            jobs[scene_id] = {
                "status": "needs_rework" if change == "needs_rework" else "queued",
                "candidate": None, "reason": change,
            }
            continue
        old_look = (previous_creative or {}).get("looks", {}).get(scene_id)
        new_look = (creative or {}).get("looks", {}).get(scene_id)
        if old_look != new_look:
            jobs[scene_id] = {"status": "needs_rework", "candidate": None, "reason": "selected look changed"}
        elif story_changed and state["jobs"][scene_id]["status"] == "ready_for_review":
            jobs[scene_id] = {"status": "needs_rework", "candidate": None, "reason": "selected story changed"}
        else:
            jobs[scene_id] = {k: v for k, v in state["jobs"][scene_id].items() if k != "generation_task"}
    _check_job_artifacts(jobs)
    intake_ref = explicit_intake_ref or (creative or {}).get("intake") or state.get("intake")
    if intake_ref is not None:
        _load_validated_intake(
            intake_ref,
            expected_project_id=state["project_id"],
            expected_synthetic_only=state["synthetic_only"],
        )
    result = {
        **_next(state, previous, {"action": "revise", "comparison": delta, "story_changed": story_changed}),
        "board": board_ref, "story": story_ref, "plan_review": review_ref, "jobs": jobs,
        "qc_profile": "insurance" if state.get("qc_profile") == "insurance" else profile,
    }
    if creative:
        result["creative"] = creative
    elif "creative" in result:
        result.pop("creative", None)
    if intake_ref is not None:
        result["intake"] = intake_ref
    if state.get("child_substitutions"):
        result["child_substitutions"] = {
            sid: sub for sid, sub in state["child_substitutions"].items() if sid in jobs
        }
    return _seal(result)


def reselect(
    path,
    creative_approval,
    *,
    options_path=None,
    story_path=None,
    board_path=None,
    review_path=None,
    intake_path=None,
):
    state, previous, prior_board, _ = _load(path)
    previous_creative = state.get("creative")
    effective_options = options_path or ((previous_creative or {}).get("options") or {}).get("path")
    if not effective_options:
        raise ContractError("creative options and operator approval are both required")

    explicit_intake_ref = None
    if intake_path is not None:
        explicit_intake_ref, _ = _load_validated_intake(
            intake_path,
            expected_project_id=state["project_id"],
            expected_synthetic_only=state["synthetic_only"],
        )

    approval_ref = artifact_reference(creative_approval, "creative approval")
    approval = _read_bound(approval_ref, "creative approval")
    validate_approval_record(approval)
    story_attachment = next((item["artifact"] for item in approval["attachments"] if item["role"] == "story"), None)
    if story_attachment is None:
        raise ContractError("operator must select the exact story from current options")
    if story_path is not None:
        story_ref_arg = artifact_reference(story_path, "story")
        if story_ref_arg != story_attachment:
            raise ContractError("story path does not match the creative approval story attachment")
        target_story_path = story_path
    else:
        target_story_path = story_attachment["path"]

    target_board_path = board_path or state["board"]["path"]
    target_review_path = review_path or state["plan_review"]["path"]
    board, board_ref, story_ref, review_ref, synthetic_only, profile = _plan(
        state["project_id"], target_board_path, target_story_path, target_review_path,
    )
    if synthetic_only != state["synthetic_only"]:
        raise ContractError("the project's synthetic evidence scope cannot change")

    creative = _select_creative(
        state["project_id"],
        board,
        story_ref,
        effective_options,
        creative_approval,
        expected_intake_ref=explicit_intake_ref,
    )
    story_changed = story_ref != state["story"]
    board_changed = board_ref != state["board"]
    intake_ref = explicit_intake_ref or creative.get("intake") or state.get("intake")
    if intake_ref is not None:
        _load_validated_intake(
            intake_ref,
            expected_project_id=state["project_id"],
            expected_synthetic_only=state["synthetic_only"],
        )
    intake_changed = intake_ref != state.get("intake")

    for row in prior_board["shots"]:
        row["candidate"] = state["jobs"][row["scene_id"]]["candidate"]
    prior_board["sha256"] = payload_sha256(prior_board, "sha256")
    delta = compare_boards(prior_board, board) if board_changed else None
    delta_by_scene = {row["scene_id"]: row["status"] for row in delta["shots"]} if delta else {}

    jobs = {}
    changed_looks = []
    for row in board["shots"]:
        scene_id = row["scene_id"]
        board_status_change = delta_by_scene.get(scene_id)
        if board_status_change in {"needs_rework", "new_shot"}:
            jobs[scene_id] = {
                "status": "needs_rework" if board_status_change == "needs_rework" else "queued",
                "candidate": None,
                "reason": board_status_change,
            }
            continue
        old_look = (previous_creative or {}).get("looks", {}).get(scene_id)
        new_look = creative["looks"].get(scene_id)
        prior_job = state["jobs"][scene_id]
        if old_look != new_look:
            changed_looks.append(scene_id)
            reason = "selected story and look changed" if story_changed else "selected look changed"
            jobs[scene_id] = {"status": "needs_rework", "candidate": None, "reason": reason}
        elif story_changed:
            if prior_job["status"] == "ready_for_review":
                jobs[scene_id] = {"status": "needs_rework", "candidate": None, "reason": "selected story changed"}
            else:
                jobs[scene_id] = {k: v for k, v in prior_job.items() if k != "generation_task"}
        else:
            jobs[scene_id] = dict(prior_job)
    _check_job_artifacts(jobs)

    result = {
        **_next(
            state,
            previous,
            {
                "action": "reselect",
                "story_changed": story_changed,
                "intake_changed": intake_changed,
                "board_changed": board_changed,
                "changed_looks": sorted(changed_looks),
            },
        ),
        "board": board_ref,
        "story": story_ref,
        "plan_review": review_ref,
        "jobs": jobs,
        "creative": creative,
        "qc_profile": "insurance" if state.get("qc_profile") == "insurance" else profile,
    }
    if intake_ref is not None:
        result["intake"] = intake_ref
    if state.get("child_substitutions"):
        result["child_substitutions"] = {
            sid: sub for sid, sub in state["child_substitutions"].items() if sid in jobs
        }
    return _seal(result)


def check_children(path):
    state, _, board, rows = _load(path)
    return _evaluate_project_child_safety(state, board, rows)


def substitute_child(
    path,
    scene_id,
    human_check_path,
    *,
    mode=None,
    replacement_prompt=None,
    replacement_look=None,
):
    state, previous, board, rows = _load(path)
    if scene_id not in rows:
        raise ContractError(f"unknown shot scene_id: {scene_id}")
    unit = _read_bound(rows[scene_id]["unit"], "shot generation unit")
    chosen_look = ((state.get("creative") or {}).get("looks") or {}).get(scene_id)
    intake_ref = state.get("intake")
    record = build_child_substitution_record(
        project_id=state["project_id"],
        scene_id=scene_id,
        synthetic_only=state["synthetic_only"],
        unit=unit,
        render_fingerprint=rows[scene_id]["render_fingerprint"],
        story_sha256=state["story"]["sha256"],
        intake_sha256=intake_ref["sha256"] if isinstance(intake_ref, dict) else None,
        chosen_look=chosen_look,
        extra_references=rows[scene_id]["references"],
        review_path=human_check_path,
        mode=mode,
        replacement_prompt=replacement_prompt,
        replacement_look=replacement_look,
    )
    prior_job = state["jobs"][scene_id]
    updated_job = {k: v for k, v in prior_job.items() if k != "generation_task"}
    if updated_job["status"] == "ready_for_review":
        updated_job = {
            "status": "needs_rework",
            "candidate": None,
            "reason": "child shot substituted; regenerate with non-child prompt",
        }
    jobs = {**state["jobs"], scene_id: updated_job}
    substitutions = {**(state.get("child_substitutions") or {}), scene_id: record}
    return _seal({
        **_next(
            state,
            previous,
            {
                "action": "substitute_child",
                "scene_id": scene_id,
                "substitution_mode": record["substitution_mode"],
            },
        ),
        "jobs": jobs,
        "child_substitutions": substitutions,
    })


def prepare_shot(path, scene_id, approval, preflight, work_dir, visual_strategy=None):
    state, previous, board, rows = _load(path)
    job = state["jobs"].get(scene_id)
    if job is None or job["status"] not in {"queued", "needs_rework"} or job.get("generation_task"):
        raise ContractError("prepare a new task only for an unassigned queued or rework shot")
    if not state.get("creative"):
        raise ContractError("select the current project story and look before preparing a generation handoff")
    work = Path(work_dir).resolve()
    if work.exists():
        raise ContractError("choose a new shot handoff directory")
    row = rows[scene_id]
    child_audit = _evaluate_project_child_safety(state, board, rows)
    shot_safety = next(item for item in child_audit["shots"] if item["scene_id"] == scene_id)
    if shot_safety["substitution_required"] and shot_safety["substitution_status"] != "substituted_and_human_checked":
        raise ContractError(
            f"shot '{scene_id}' depicts children ({shot_safety['substitution_status']}) and requires "
            "text_only or non_person substitution with explicit human check before task preparation"
        )
    task = build_generation_task(
        row["unit"]["path"], approval, preflight, output_dir=work / "media", visual_strategy_path=visual_strategy,
    )
    shot = next(item for item in board_status(board, validate_candidates=False)["shots"] if item["scene_id"] == scene_id)
    creative = state["creative"]
    alternatives = _read_bound(creative["options"], "creative options")["looks"]
    chosen = creative["looks"].get(scene_id)
    if shot_safety["substitution_status"] == "substituted_and_human_checked":
        task["visual_prompt"] = shot_safety["replacement_prompt"]
        effective_look = shot_safety["replacement_look"]
        scene_references = [effective_look] if effective_look else []
        child_safety_inputs = {
            "child_depiction_detected": shot_safety["child_depiction_detected"],
            "substitution_applied": True,
            "substitution_mode": shot_safety["substitution_mode"],
            "human_check": shot_safety["human_check"],
            "original_look_superseded": True,
            "external_generation_called": False,
        }
    else:
        effective_look = chosen
        scene_references = [ref for ref in shot["reference_assets"] if ref == chosen or ref not in alternatives]
        child_safety_inputs = {
            "child_depiction_detected": False,
            "substitution_applied": False,
            "status": "clear_no_children",
            "human_check_required": False,
            "external_generation_called": False,
        }
    inputs = {
        "project_id": state["project_id"], "scene_id": scene_id, "story": state["story"], "script": board["script"],
        "brief": creative["brief"], "intake": state.get("intake"), "chosen_look": effective_look,
        "scene_references": scene_references,
        "child_safety": child_safety_inputs,
        "project_revision_sha256": state["sha256"],
        "synthetic_only": state["synthetic_only"], "external_execution_submitted": False,
    }
    work.mkdir(parents=True, exist_ok=False)
    inputs_path = atomic_write_json(inputs, work / "reviewed-inputs.json")
    task["design"] = artifact_reference(inputs_path, "reviewed shot inputs")
    task["task_sha256"] = payload_sha256(task, "task_sha256")
    task_path = write_generation_contract(task, work / "generation-task.json")
    jobs = {**state["jobs"], scene_id: {**job, "generation_task": artifact_reference(task_path, "prepared generation task")}}
    return _seal({**_next(state, previous, {"action": "prepare_shot", "scene_id": scene_id}), "jobs": jobs})


def import_shot(path, scene_id, receipt_path):
    state, previous, _, rows = _load(path)
    job = state["jobs"].get(scene_id)
    if job is None or job["status"] not in {"queued", "needs_rework"} or not job.get("generation_task"):
        raise ContractError("this shot has no current prepared generation task")
    task_ref = job["generation_task"]
    task = _read_bound(task_ref, "prepared generation task")
    receipt_ref = artifact_reference(receipt_path, "generation receipt")
    receipt = _read_bound(receipt_ref, "generation receipt")
    if receipt.get("synthetic_only", False) is not state["synthetic_only"]:
        raise ContractError("generation receipt synthetic scope differs from the project")
    if task.get("source_unit") != rows[scene_id]["unit"]:
        raise ContractError("generation task belongs to an earlier shot version")
    validation = validate_generation_receipt(task, receipt)
    candidate = None
    if validation["status"] == "completed":
        output_path = _lock_reference(receipt["output"], "generated output")
        candidate = _candidate(output_path, rows[scene_id], task=task)
        if candidate != receipt["output"]:
            raise ContractError("returned output changed during local verification")
    jobs = {**state["jobs"], scene_id: {
        "status": "ready_for_review" if candidate else "failed", "candidate": candidate,
        "reason": receipt.get("error") if not candidate else None,
        "generation_result": {
            "task": task_ref, "receipt": receipt_ref, "reported_status": validation["status"],
            "provider_authenticity_verified": False, "synthetic_only": state["synthetic_only"],
        },
    }}
    return _seal({**_next(state, previous, {"action": "import_shot", "scene_id": scene_id}), "jobs": jobs})


def export(path, clean_master, reviewed_srt, review_path, output_dir):
    state, previous, board, rows = _load(path)
    if state["assembly"]:
        raise ContractError("this revision already has an exported pair")
    if any(job["status"] not in {"ready_for_review", "skipped"} for job in state["jobs"].values()):
        raise ContractError("record each shot candidate or an explicit decision to skip it")
    child_audit = _evaluate_project_child_safety(state, board, rows)
    if not child_audit["all_child_shots_resolved"]:
        blocked = ", ".join(child_audit["blocked_scenes"])
        raise ContractError(
            f"child-depicting shots require text_only or non_person substitution and human check before export: {blocked}"
        )
    _check_job_artifacts(state["jobs"])
    included = [row["scene_id"] for row in board["shots"] if state["jobs"][row["scene_id"]]["candidate"]]
    master = artifact_reference(clean_master, "clean video master")
    subtitle = artifact_reference(reviewed_srt, "reviewed subtitles")
    review_ref = artifact_reference(review_path, "assembly review")
    review = _read_bound(review_ref, "assembly review")
    if (
        not included
        or review.get("schema") != ASSEMBLY_REVIEW_SCHEMA
        or review.get("project_id") != state["project_id"]
        or review.get("revision_sha256") != state["sha256"]
        or review.get("decision") != "confirmed"
        or review.get("reviewer_kind") != "human"
        or review.get("included_shots") != included
        or review.get("master_sha256") != master["sha256"]
        or review.get("srt_sha256") != subtitle["sha256"]
    ):
        raise ContractError("review the current assembly, ordered shot selection and exact reviewed subtitles")
    pair = export_pair(clean_master, reviewed_srt, output_dir)
    if pair["source_clean_master"] != master or pair["reviewed_subtitles"] != subtitle:
        raise ContractError("reviewed master or subtitles changed during export")
    return _seal({
        **_next(state, previous, {"action": "export_pair"}),
        "assembly": {"review": review_ref, "pair": artifact_reference(Path(output_dir) / "variants.json", "subtitle review pair")},
    })


def impact(
    path,
    *,
    board_path=None,
    story_path=None,
    options_path=None,
    creative_approval=None,
    intake_path=None,
    feedback_path=None,
    reviewed_srt=None,
    clean_master=None,
    music_edit_plan=None,
):
    from .video_revision_qc import preview_revision_impact

    state, ref, _, _ = _load(path)
    return preview_revision_impact(
        project_state=state,
        project_ref=ref,
        after_board_path=board_path,
        after_story_path=story_path,
        after_creative_options_path=options_path,
        after_creative_approval_path=creative_approval,
        after_intake_path=intake_path,
        feedback_path=feedback_path,
        after_srt_path=reviewed_srt,
        after_master_path=clean_master,
        after_music_plan_path=music_edit_plan,
    )


def qc(
    path,
    work_dir,
    *,
    qc_output=None,
    impact_preview_path=None,
    extra_content=None,
    run_ffmpeg_checks=False,
    measure_audio=False,
    target_lufs=-16.0,
    target_true_peak_db=-1.0,
    target_lra_lu=5.0,
    technical_qa_path=None,
    audio_verification_path=None,
    pcm_audio_path=None,
    pcm_intervals_path=None,
    music_edit_plan_path=None,
    music_timing_qa_path=None,
    packaging_plan_path=None,
    spoken_edit_plan_path=None,
    insurance_policy_path=None,
    insurance_evidence_spec_path=None,
    check_at=None,
):
    from .video_revision_qc import run_comprehensive_qc

    state, previous, _, _ = _load(path)
    if not state["assembly"] or state["delivery"]:
        raise ContractError("export a pair from the current unbound project revision before QC")
    _check_job_artifacts(state["jobs"])
    assembly = state["assembly"]
    _lock_reference(assembly["review"], "assembly review")
    pair_ref = assembly["pair"]
    _lock_reference(pair_ref, "subtitle review pair")
    work = Path(work_dir).expanduser().resolve()
    report_target = Path(qc_output).expanduser().resolve() if qc_output else (work / "qc-report.json")
    if report_target.exists():
        raise ContractError("choose a new QC report output path")
    report = run_comprehensive_qc(
        work_dir=work,
        pair_path=pair_ref["path"],
        project_state=state,
        project_ref=previous,
        impact_preview_path=impact_preview_path,
        extra_content=extra_content,
        run_ffmpeg_checks=run_ffmpeg_checks,
        measure_audio=measure_audio,
        target_lufs=target_lufs,
        target_true_peak_db=target_true_peak_db,
        target_lra_lu=target_lra_lu,
        technical_qa_path=technical_qa_path,
        audio_verification_path=audio_verification_path,
        pcm_audio_path=pcm_audio_path,
        pcm_intervals_path=pcm_intervals_path,
        music_edit_plan_path=music_edit_plan_path,
        music_timing_qa_path=music_timing_qa_path,
        packaging_plan_path=packaging_plan_path,
        spoken_edit_plan_path=spoken_edit_plan_path,
        insurance_policy_path=insurance_policy_path,
        insurance_evidence_spec_path=insurance_evidence_spec_path,
        check_at=check_at,
    )
    saved_report = atomic_write_json(report, report_target)
    report_ref = artifact_reference(saved_report, "comprehensive QC report")
    readiness = report["readiness"]
    return _seal({
        **state,
        "previous_revision": previous,
        "project_event": {"action": "qc", "overall_status": readiness["overall_status"]},
        "qc_profile": "insurance",
        "qc": {
            "report": report_ref,
            "pair_sha256": pair_ref["sha256"],
            "overall_status": readiness["overall_status"],
            "selection_eligible": readiness["selection_eligible"],
            "blocking_failures": readiness["blocking_failures"],
            "untested_checks": readiness["untested_checks"],
            "compliance_passed": False,
        },
    })


def prepare_delivery(path, delivery_input):
    from .video_revision_qc import validate_comprehensive_qc_report

    state, previous, _, _ = _load(path)
    if not state["assembly"] or state["delivery"]:
        raise ContractError("export a pair from the current unbound project revision first")
    _check_job_artifacts(state["jobs"])
    assembly = state["assembly"]
    _lock_reference(assembly["review"], "assembly review")
    pair = _read_bound(assembly["pair"], "subtitle review pair")
    qc_info = state.get("qc")
    if qc_info is not None or state.get("qc_profile") == "insurance":
        if not isinstance(qc_info, dict) or not qc_info.get("report"):
            raise ContractError("run comprehensive QC on the exported pair before subtitle selection")
        if qc_info.get("pair_sha256") != assembly["pair"]["sha256"]:
            raise ContractError("comprehensive QC is stale for the current exported pair")
        qc_report = validate_comprehensive_qc_report(_read_bound(qc_info["report"], "comprehensive QC report"))
        if (qc_report["inputs"].get("pair") or {}).get("sha256") != assembly["pair"]["sha256"]:
            raise ContractError("comprehensive QC report does not bind the current exported pair")
        if qc_report["readiness"].get("selection_eligible") is not True:
            failures = ", ".join(qc_report["readiness"].get("blocking_failures") or ["unknown"])
            raise ContractError(f"comprehensive QC blocked subtitle selection: {failures}")
        if not state["synthetic_only"]:
            from .insurance_content_gate import validate_insurance_content_policy_pack
            validate_insurance_content_policy_pack(_read_bound(qc_report["inputs"]["insurance_policy"], "insurance policy"))
    manifest = read_json_object(delivery_input, "video delivery manifest")
    edited = manifest.get("edited_media") or {}
    master = pair["source_clean_master"]
    if (
        manifest.get("project_id") != state["project_id"]
        or edited.get("sha256") != master["sha256"]
        or Path(edited.get("path", "")).resolve() != Path(master["path"]).resolve()
    ):
        raise ContractError("delivery manifest must bind this project and the exported clean master")
    return state, previous


def record_delivery(state, previous, variant, manifest_path):
    manifest_ref = artifact_reference(manifest_path, "managed delivery manifest")
    manifest = _read_bound(manifest_ref, "managed delivery manifest")
    selection = manifest.get("subtitle_variant_selection") or {}
    if (
        manifest.get("project_id") != state["project_id"]
        or selection.get("variant") != variant
        or (selection.get("pair_ref") or {}).get("sha256") != state["assembly"]["pair"]["sha256"]
        or manifest.get("acceptance_ref") is not None
    ):
        raise ContractError("managed delivery output is not the requested candidate selection")
    return _seal({
        **state, "previous_revision": previous, "project_event": {"action": "bind_delivery"},
        "delivery": {"variant": variant, "manifest": manifest_ref},
    })
