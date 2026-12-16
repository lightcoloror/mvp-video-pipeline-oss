"""Upstream insurance creative intake, child-shot substitution, and human-check gates.

All checks run locally without calling external generators, providers, or network APIs.
"""

from __future__ import annotations

import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .contract_io import (
    artifact_reference,
    atomic_write_json,
    payload_sha256,
    read_json_object,
    validate_artifact_reference,
)
from .errors import ContractError
from .insurance_content_gate import (
    build_insurance_content_scan_request,
    run_insurance_content_scan,
)

INSURANCE_INTAKE_SCHEMA = "video_creation_pipeline.insurance_creative_intake.v1"
CHILD_SUBSTITUTION_REVIEW_SCHEMA = "video_creation_pipeline.child_shot_substitution_review.v1"
CHILD_SAFETY_AUDIT_SCHEMA = "video_creation_pipeline.child_shot_safety_audit.v1"

INSURANCE_SIX_QUESTIONS = (
    "target_audience",
    "core_pain_point",
    "coverage_and_fact_scope",
    "narrative_hook_and_story_angle",
    "visual_persona_and_safety_bounds",
    "cta_and_compliance_boundary",
)

SUBSTITUTION_MODES = {"text_only", "non_person"}

_PLACEHOLDER_VALUES = {
    "todo",
    "tbd",
    "n/a",
    "na",
    "none",
    "null",
    "pending",
    "placeholder",
    "待定",
    "待补",
    "待填写",
    "略",
    "无",
    "暂无",
    "...",
    "???",
}

_CHILD_ZH_TERMS = (
    "儿童",
    "小孩",
    "小朋友",
    "宝宝",
    "婴儿",
    "幼儿",
    "幼童",
    "少儿",
    "男童",
    "女童",
    "男孩",
    "女孩",
    "小学生",
    "中学生",
    "未成年",
    "童模",
    "孩子",
)

_CHILD_EN_RE = re.compile(
    r"\b(child|children|kid|kids|minor|minors|toddler|toddlers|infant|infants|"
    r"baby|babies|schoolchild|schoolchildren|schoolboy|schoolgirl|boy|girl|"
    r"teenager|teenagers|youth)\b",
    re.IGNORECASE,
)

_PERSON_ZH_TERMS = (
    "人物",
    "真人",
    "人脸",
    "肖像",
    "模特",
    "头像",
    "出镜",
    "家长",
    "父母",
    "妈妈",
    "爸爸",
    "父亲",
    "母亲",
    "老人",
    "长辈",
    "成人",
    "家庭成员",
    "一家人",
)

_PERSON_EN_RE = re.compile(
    r"\b(person|people|human|humans|portrait|portraits|face|faces|model|models|"
    r"man|men|woman|women|parent|parents|mother|father|mom|dad|family\s+member)\b",
    re.IGNORECASE,
)

_VISUAL_NEGATION_ZH = ("无儿童", "不含儿童", "不出现儿童", "不出镜", "无人物", "纯文字", "非人物")
_VISUAL_NEGATION_EN_RE = re.compile(
    r"\b(no\s+child|no\s+children|no\s+person|non-person|text-only|text\s+only)\b",
    re.IGNORECASE,
)


def _seal(payload: dict[str, Any], hash_field: str) -> dict[str, Any]:
    payload[hash_field] = payload_sha256(payload, hash_field)
    return payload


def _lock_reference(ref: Any, label: str) -> Path:
    if not isinstance(ref, dict):
        raise ContractError(f"{label} must have a bound local artifact")
    path = validate_artifact_reference(ref, label)
    if not path.stat().st_size:
        raise ContractError(f"{label} is empty")
    return path


def _parse_tz_datetime(value: Any, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ContractError(f"{label} requires a timezone-aware ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError(f"{label} timestamp is invalid") from exc
    if parsed.tzinfo is None:
        raise ContractError(f"{label} requires a timezone offset")
    return parsed


def _require_answer_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ContractError(f"insurance intake question '{field}' must be a non-empty string")
    text = value.strip()
    if len(text) < 2 or text.casefold() in _PLACEHOLDER_VALUES:
        raise ContractError(f"insurance intake question '{field}' is missing or placeholder")
    return text


def find_child_cues(text: str) -> list[str]:
    """Return deterministic child/minor terms detected in text."""
    if not text:
        return []
    hits = [term for term in _CHILD_ZH_TERMS if term in text]
    hits.extend(sorted({match.group(0).lower() for match in _CHILD_EN_RE.finditer(text)}))
    return hits


_PERSON_NEGATION_RE = re.compile(
    r"(?:非人物|无任何人物出镜|无任何人物|无人出镜|无人物|不含人物|不出现人物|不出镜|non-person|no\s+persons?|no\s+people)",
    re.IGNORECASE,
)


def find_person_cues(text: str) -> list[str]:
    """Return deterministic person/portrait terms detected in text."""
    if not text:
        return []
    cleaned = _PERSON_NEGATION_RE.sub(" ", text)
    hits = [term for term in _PERSON_ZH_TERMS if term in cleaned]
    hits.extend(sorted({match.group(0).lower() for match in _PERSON_EN_RE.finditer(cleaned)}))
    return hits


def _has_visual_negation(text: str) -> bool:
    return any(token in text for token in _VISUAL_NEGATION_ZH) or bool(_VISUAL_NEGATION_EN_RE.search(text))


def _flatten_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            items.extend(_flatten_strings(entry))
        return items
    if isinstance(value, dict):
        items = []
        for entry in value.values():
            items.extend(_flatten_strings(entry))
        return items
    return []


def build_insurance_intake(
    project_id: str,
    answers_path: str | Path,
    *,
    insurance_policy_path: str | Path | None = None,
    check_at: str | None = None,
) -> dict[str, Any]:
    """Validate and seal the six-question insurance creative intake record."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise ContractError("project ID is required")
    clean_project_id = project_id.strip()
    answers_ref = artifact_reference(answers_path, "insurance creative intake answers")
    raw = read_json_object(answers_ref["path"], "insurance creative intake answers")
    if raw.get("project_id") is not None and raw.get("project_id") != clean_project_id:
        raise ContractError("insurance creative intake project_id does not match")
    if type(raw.get("synthetic_only")) is not bool:
        raise ContractError("insurance creative intake must declare synthetic_only as a boolean")
    if type(raw.get("contains_children_planned")) is not bool:
        raise ContractError("insurance creative intake must declare contains_children_planned as a boolean")

    raw_questions = raw.get("six_questions")
    if not isinstance(raw_questions, dict):
        raise ContractError("insurance creative intake requires a six_questions object")
    six_questions = {
        key: _require_answer_text(raw_questions.get(key), key)
        for key in INSURANCE_SIX_QUESTIONS
    }

    if (
        raw.get("decision") != "confirmed"
        or raw.get("reviewer_kind") != "human"
        or not isinstance(raw.get("confirmed_by"), str)
        or not raw["confirmed_by"].strip()
    ):
        raise ContractError("insurance creative intake requires explicit human confirmation")
    confirmed_at = _parse_tz_datetime(raw.get("confirmed_at"), "intake confirmation")

    visual_bounds = six_questions["visual_persona_and_safety_bounds"]
    visual_child_cues = find_child_cues(visual_bounds)
    contains_children_planned = raw["contains_children_planned"]
    if visual_child_cues and not _has_visual_negation(visual_bounds) and not contains_children_planned:
        raise ContractError(
            "visual_persona_and_safety_bounds describes children while contains_children_planned is false"
        )

    topic_child_cues = sorted(
        {
            cue
            for key in INSURANCE_SIX_QUESTIONS
            for cue in find_child_cues(six_questions[key])
        }
    )

    policy_scan: dict[str, Any] = {
        "status": "not_run",
        "compliance_passed": False,
        "policy": None,
        "blocking_matches": 0,
    }
    if insurance_policy_path is not None:
        policy_ref = artifact_reference(insurance_policy_path, "insurance content policy pack")
        scan_request = build_insurance_content_scan_request(
            policy_ref["path"],
            content=[
                {
                    "content_id": "insurance_intake_answers",
                    "role": "script",
                    "path": answers_ref["path"],
                }
            ],
            created_at=check_at,
        )
        with tempfile.TemporaryDirectory() as scan_tmp:
            req_path = atomic_write_json(scan_request, Path(scan_tmp) / "scan-request.json")
            scan_report = run_insurance_content_scan(req_path, Path(scan_tmp) / "scan-report.json")
        readiness = scan_report["readiness"]
        if readiness["status"] == "blocked":
            raise ContractError("insurance creative intake blocked by insurance content policy")
        policy_scan = {
            "status": readiness["status"],
            "compliance_passed": False,
            "policy": policy_ref,
            "blocking_matches": readiness["blocking_count"],
        }

    intake = {
        "schema": INSURANCE_INTAKE_SCHEMA,
        "project_id": clean_project_id,
        "source_answers": answers_ref,
        "six_questions": six_questions,
        "contains_children_planned": contains_children_planned,
        "topic_mentions_children": bool(topic_child_cues),
        "topic_child_cues": topic_child_cues,
        "visual_child_cues": visual_child_cues,
        "confirmation": {
            "decision": "confirmed",
            "reviewer_kind": "human",
            "confirmed_by": raw["confirmed_by"].strip(),
            "confirmed_at": confirmed_at.isoformat(),
        },
        "policy_scan": policy_scan,
        "synthetic_only": raw["synthetic_only"],
        "candidate_only": True,
        "human_review_required": True,
        "external_generation_called": False,
    }
    return _seal(intake, "intake_sha256")


def validate_insurance_intake(
    intake: dict[str, Any],
    *,
    expected_project_id: str | None = None,
    expected_synthetic_only: bool | None = None,
) -> dict[str, Any]:
    """Validate integrity and completeness of a sealed insurance intake record."""
    if not isinstance(intake, dict) or intake.get("schema") != INSURANCE_INTAKE_SCHEMA:
        raise ContractError("unsupported insurance creative intake schema")
    if intake.get("intake_sha256") != payload_sha256(intake, "intake_sha256"):
        raise ContractError("insurance creative intake integrity check failed")
    if (
        intake.get("candidate_only") is not True
        or intake.get("human_review_required") is not True
        or intake.get("external_generation_called") is not False
    ):
        raise ContractError("insurance creative intake authority boundary is invalid")
    if expected_project_id is not None and intake.get("project_id") != expected_project_id:
        raise ContractError("insurance creative intake belongs to a different project")
    if expected_synthetic_only is not None and intake.get("synthetic_only") is not expected_synthetic_only:
        raise ContractError("insurance creative intake synthetic scope differs from the project")
    _lock_reference(intake.get("source_answers"), "insurance creative intake answers")
    questions = intake.get("six_questions")
    if not isinstance(questions, dict):
        raise ContractError("insurance creative intake lacks six_questions")
    for key in INSURANCE_SIX_QUESTIONS:
        _require_answer_text(questions.get(key), key)
    confirmation = intake.get("confirmation")
    if (
        not isinstance(confirmation, dict)
        or confirmation.get("decision") != "confirmed"
        or confirmation.get("reviewer_kind") != "human"
        or not isinstance(confirmation.get("confirmed_by"), str)
        or not confirmation["confirmed_by"].strip()
    ):
        raise ContractError("insurance creative intake lacks human confirmation")
    _parse_tz_datetime(confirmation.get("confirmed_at"), "intake confirmation")
    return intake


def inspect_shot_child_risk(
    unit: dict[str, Any],
    *,
    selected_look: dict[str, Any] | None = None,
    extra_references: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """Deterministically inspect whether a shot unit or its visual refs depict children."""
    explicit_flag = unit.get("contains_children")
    if explicit_flag is not None and type(explicit_flag) is not bool:
        raise ContractError("shot unit contains_children must be a boolean when provided")

    reasons: list[str] = []
    if explicit_flag is True:
        reasons.append("unit_contains_children_flag")

    tags = unit.get("subject_tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, str) and find_child_cues(tag):
                reasons.append(f"subject_tag:{tag.strip()}")

    visual_surfaces: list[tuple[str, str]] = [
        ("title", str(unit.get("title") or "")),
        ("visual_prompt", str(unit.get("visual_prompt") or "")),
    ]
    for item in _flatten_strings(unit.get("visual_notes")):
        visual_surfaces.append(("visual_notes", item))
    continuity = unit.get("continuity")
    if isinstance(continuity, dict):
        for key in ("characters", "props", "environment"):
            for item in _flatten_strings(continuity.get(key)):
                visual_surfaces.append((f"continuity.{key}", item))

    for ref in unit.get("reference_assets") or ():
        artifact = ref.get("artifact", ref) if isinstance(ref, dict) else ref
        if isinstance(artifact, dict) and artifact.get("path"):
            visual_surfaces.append(("unit_reference", Path(str(artifact["path"])).name))
        if isinstance(ref, dict) and ref.get("label"):
            visual_surfaces.append(("unit_reference_label", str(ref["label"])))

    for ref in extra_references:
        if isinstance(ref, dict) and ref.get("path"):
            visual_surfaces.append(("board_reference", Path(str(ref["path"])).name))

    if isinstance(selected_look, dict) and selected_look.get("path"):
        visual_surfaces.append(("selected_look", Path(str(selected_look["path"])).name))

    visual_cues_found: list[str] = []
    for surface, text in visual_surfaces:
        cues = find_child_cues(text)
        if cues:
            visual_cues_found.extend(cues)
            reasons.append(f"{surface}:{','.join(cues)}")

    if explicit_flag is False and visual_cues_found:
        raise ContractError(
            f"shot '{unit.get('scene_id')}' marks contains_children=false but visual fields mention children: "
            + ", ".join(sorted(set(visual_cues_found)))
        )

    narration_cues = find_child_cues(str(unit.get("narration") or ""))
    detected = bool(explicit_flag is True or reasons)
    return {
        "child_depiction_detected": detected,
        "detection_reasons": sorted(set(reasons)),
        "narration_mentions_children": bool(narration_cues),
        "narration_cues": sorted(set(narration_cues)),
    }


def _validate_clean_replacement_text(text: str, mode: str) -> str:
    clean = str(text or "").strip()
    if len(clean) < 4 or clean.casefold() in _PLACEHOLDER_VALUES:
        raise ContractError("child shot substitution requires a substantive replacement prompt")
    child_hits = find_child_cues(clean)
    if child_hits:
        raise ContractError(
            "child shot replacement prompt cannot still depict children: " + ", ".join(child_hits)
        )
    person_hits = find_person_cues(clean)
    if person_hits:
        raise ContractError(
            f"'{mode}' substitution prompt must avoid person/portrait depiction: " + ", ".join(person_hits)
        )
    return clean


def _validate_replacement_look_ref(
    look_ref: dict[str, Any] | None,
    mode: str,
) -> dict[str, Any] | None:
    if mode == "text_only":
        if look_ref is not None:
            raise ContractError("text_only substitution cannot bind a visual replacement look")
        return None
    if look_ref is None:
        return None
    path = _lock_reference(look_ref, "non-person replacement look")
    name_hits = find_child_cues(path.name) + find_person_cues(path.name)
    if name_hits:
        raise ContractError(
            "non_person replacement look filename implies child or person depiction: " + ", ".join(name_hits)
        )
    return look_ref


def build_child_substitution_record(
    *,
    project_id: str,
    scene_id: str,
    synthetic_only: bool,
    unit: dict[str, Any],
    render_fingerprint: str,
    story_sha256: str,
    intake_sha256: str | None,
    chosen_look: dict[str, Any] | None,
    extra_references: list[dict[str, Any]],
    review_path: str | Path,
    mode: str | None = None,
    replacement_prompt: str | None = None,
    replacement_look: str | Path | None = None,
) -> dict[str, Any]:
    """Validate and bind a human-checked text-only or non-person substitution for a child shot."""
    risk = inspect_shot_child_risk(unit, selected_look=chosen_look, extra_references=extra_references)
    review_ref = artifact_reference(review_path, "child substitution human review")
    review = read_json_object(review_ref["path"], "child substitution human review")
    if review.get("schema") != CHILD_SUBSTITUTION_REVIEW_SCHEMA:
        raise ContractError("unsupported child substitution review schema")
    if review.get("project_id") != project_id or review.get("scene_id") != scene_id:
        raise ContractError("child substitution review does not bind this project and scene")
    if review.get("synthetic_only") is not synthetic_only:
        raise ContractError("child substitution review synthetic scope differs from the project")
    if review.get("external_generation_called") is not False:
        raise ContractError("child substitution review cannot claim external generation ran")
    if (
        review.get("decision") != "confirmed"
        or review.get("reviewer_kind") != "human"
        or not isinstance(review.get("reviewed_by"), str)
        or not review["reviewed_by"].strip()
        or not isinstance(review.get("review_note"), str)
        or not review["review_note"].strip()
    ):
        raise ContractError("child substitution requires explicit human confirmation and review note")
    reviewed_at = _parse_tz_datetime(review.get("reviewed_at"), "child substitution review")
    if (
        review.get("no_child_depiction_verified") is not True
        or review.get("no_person_in_substitution_verified") is not True
    ):
        raise ContractError("child substitution review must explicitly confirm no child or person remains")
    if review.get("unit_sha256") is not None and review.get("unit_sha256") != unit["unit_sha256"]:
        raise ContractError("child substitution review does not bind the current shot unit")
    if review.get("render_fingerprint") is not None and review.get("render_fingerprint") != render_fingerprint:
        raise ContractError("child substitution review does not bind the current shot fingerprint")
    if review.get("story_sha256") is not None and review.get("story_sha256") != story_sha256:
        raise ContractError("child substitution review does not bind the current story")
    if review.get("intake_sha256") is not None and review.get("intake_sha256") != intake_sha256:
        raise ContractError("child substitution review does not bind the current insurance intake")

    review_mode = str(review.get("substitution_mode") or "").strip()
    if review_mode not in SUBSTITUTION_MODES:
        raise ContractError("child substitution mode must be text_only or non_person")
    if mode is not None and mode != review_mode:
        raise ContractError("CLI substitution mode does not match the human-reviewed mode")

    review_prompt = str(review.get("replacement_prompt") or "").strip()
    if replacement_prompt is not None and replacement_prompt.strip() != review_prompt:
        raise ContractError("CLI replacement prompt does not match the human-reviewed prompt")
    clean_prompt = _validate_clean_replacement_text(review_prompt, review_mode)

    cli_look_ref = artifact_reference(replacement_look, "non-person replacement look") if replacement_look else None
    raw_review_look = review.get("replacement_look")
    if isinstance(raw_review_look, str) and raw_review_look.strip():
        review_look_ref = artifact_reference(raw_review_look, "non-person replacement look")
    elif isinstance(raw_review_look, dict):
        review_look_ref = raw_review_look
    elif raw_review_look is None:
        review_look_ref = None
    else:
        raise ContractError("child substitution review replacement_look is invalid")

    if cli_look_ref is not None and review_look_ref is not None and cli_look_ref != review_look_ref:
        raise ContractError("CLI replacement look does not match the human-reviewed look")
    final_look_ref = _validate_replacement_look_ref(cli_look_ref or review_look_ref, review_mode)

    record = {
        "scene_id": scene_id,
        "child_depiction_detected": risk["child_depiction_detected"],
        "detection_reasons": risk["detection_reasons"],
        "substitution_mode": review_mode,
        "replacement_prompt": clean_prompt,
        "replacement_look": final_look_ref,
        "human_check": review_ref,
        "reviewed_by": review["reviewed_by"].strip(),
        "reviewed_at": reviewed_at.isoformat(),
        "bound_unit_sha256": unit["unit_sha256"],
        "bound_render_fingerprint": render_fingerprint,
        "bound_story_sha256": story_sha256,
        "bound_intake_sha256": intake_sha256,
        "bound_chosen_look": chosen_look,
        "external_generation_called": False,
    }
    return _seal(record, "substitution_sha256")


def evaluate_shot_child_safety(
    *,
    scene_id: str,
    unit: dict[str, Any],
    render_fingerprint: str,
    story_sha256: str,
    intake_sha256: str | None,
    chosen_look: dict[str, Any] | None,
    extra_references: list[dict[str, Any]],
    substitution: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate child-shot detection and substitution validity for one shot."""
    risk = inspect_shot_child_risk(unit, selected_look=chosen_look, extra_references=extra_references)
    detected = risk["child_depiction_detected"]
    if substitution is None:
        return {
            "scene_id": scene_id,
            "child_depiction_detected": detected,
            "detection_reasons": risk["detection_reasons"],
            "narration_mentions_children": risk["narration_mentions_children"],
            "substitution_required": detected,
            "substitution_status": "pending_substitution_and_human_check" if detected else "not_required",
            "stale_reasons": [],
            "human_checked": False,
            "substitution_mode": None,
            "replacement_prompt": None,
            "replacement_look": None,
            "human_check": None,
            "external_generation_called": False,
        }

    stale_reasons: list[str] = []
    if not isinstance(substitution, dict) or substitution.get("substitution_sha256") != payload_sha256(
        substitution, "substitution_sha256"
    ):
        stale_reasons.append("substitution_integrity_failed")
    else:
        try:
            _lock_reference(substitution.get("human_check"), "child substitution human review")
            review_obj = read_json_object(substitution["human_check"]["path"], "child substitution human review")
            if review_obj.get("decision") != "confirmed" or review_obj.get("reviewer_kind") != "human":
                stale_reasons.append("human_check_invalid")
        except (ContractError, OSError):
            stale_reasons.append("human_check_unavailable")

        mode = str(substitution.get("substitution_mode") or "")
        if mode not in SUBSTITUTION_MODES:
            stale_reasons.append("invalid_substitution_mode")
        else:
            try:
                _validate_clean_replacement_text(str(substitution.get("replacement_prompt") or ""), mode)
                _validate_replacement_look_ref(substitution.get("replacement_look"), mode)
            except (ContractError, OSError):
                stale_reasons.append("replacement_content_or_look_invalid")

        if substitution.get("bound_unit_sha256") != unit["unit_sha256"]:
            stale_reasons.append("shot_unit_changed")
        if substitution.get("bound_render_fingerprint") != render_fingerprint:
            stale_reasons.append("shot_references_changed")
        if substitution.get("bound_story_sha256") != story_sha256:
            stale_reasons.append("story_changed")
        if substitution.get("bound_intake_sha256") != intake_sha256:
            stale_reasons.append("intake_changed")
        if substitution.get("bound_chosen_look") != chosen_look:
            stale_reasons.append("selected_look_changed")

    resolved = not stale_reasons
    return {
        "scene_id": scene_id,
        "child_depiction_detected": detected,
        "detection_reasons": risk["detection_reasons"],
        "narration_mentions_children": risk["narration_mentions_children"],
        "substitution_required": detected,
        "substitution_status": "substituted_and_human_checked" if resolved else "stale_recheck_required",
        "stale_reasons": stale_reasons,
        "human_checked": resolved,
        "substitution_mode": substitution.get("substitution_mode") if isinstance(substitution, dict) else None,
        "replacement_prompt": substitution.get("replacement_prompt") if resolved else None,
        "replacement_look": substitution.get("replacement_look") if resolved else None,
        "human_check": substitution.get("human_check") if isinstance(substitution, dict) else None,
        "external_generation_called": False,
    }
