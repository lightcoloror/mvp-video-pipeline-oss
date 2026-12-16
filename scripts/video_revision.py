"""Review changed shots and export two local subtitle variants as candidates."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from video_creation_pipeline.contract_io import atomic_write_json, read_json_object
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.video_revision import board_status, compare_boards, export_pair, snapshot
from video_creation_pipeline import video_revision_project as project
from video_creation_pipeline.video_revision_qc import (
    preview_revision_impact,
    run_comprehensive_qc,
    validate_comprehensive_qc_report,
)


def _add_qc_arguments(parser, *, include_standalone_media=False):
    if include_standalone_media:
        parser.add_argument("--pair", type=Path)
        parser.add_argument("--clean-master", type=Path)
        parser.add_argument("--reviewed-srt", type=Path)
        parser.add_argument("--burned-media", type=Path)
        parser.add_argument("--script", type=Path)
        parser.add_argument("--synthetic-only", action="store_true")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--impact-preview", type=Path)
    parser.add_argument("--run-ffmpeg-checks", action="store_true")
    parser.add_argument("--measure-audio", action="store_true")
    parser.add_argument("--target-lufs", type=float, default=-16.0)
    parser.add_argument("--target-true-peak-db", type=float, default=-1.0)
    parser.add_argument("--target-lra-lu", type=float, default=5.0)
    parser.add_argument("--technical-qa", type=Path)
    parser.add_argument("--audio-verification", type=Path)
    parser.add_argument("--pcm-audio", type=Path)
    parser.add_argument("--pcm-intervals", type=Path)
    parser.add_argument("--music-edit-plan", type=Path)
    parser.add_argument("--music-timing-qa", type=Path)
    parser.add_argument("--packaging-plan", type=Path)
    parser.add_argument("--spoken-edit-plan", type=Path)
    parser.add_argument("--insurance-policy", type=Path)
    parser.add_argument("--insurance-evidence-spec", type=Path)
    parser.add_argument("--check-at")


def _project_arguments(actions):
    root = actions.add_parser("project", help="Resume a project from story and shot plan through delivery selection")
    steps = root.add_subparsers(dest="step", required=True)
    desk = steps.add_parser("desk", help="Open the local synthetic video project desk")
    desk.add_argument("--workspace", type=Path, required=True, help="Existing local folder for the synthetic project")
    creative_intake = steps.add_parser("intake", help="Validate and seal the six-question insurance creative intake")
    creative_intake.add_argument("--project-id", required=True)
    creative_intake.add_argument("--answers", type=Path, required=True)
    creative_intake.add_argument("--insurance-policy", type=Path)
    creative_intake.add_argument("--check-at")
    options = steps.add_parser("options", help="Prepare reviewable local story and visual reference options")
    options.add_argument("--project-id", required=True)
    options.add_argument("--brief", type=Path, required=True)
    options.add_argument("--script", type=Path, required=True)
    options.add_argument("--story-option", type=Path, action="append", required=True)
    options.add_argument("--look-option", type=Path, action="append", default=[])
    options.add_argument("--intake", type=Path)
    start = steps.add_parser("start", help="Begin with a verified storyboard and reviewed story and visual references")
    start.add_argument("--project-id", required=True)
    status = steps.add_parser("status", help="Read shot status, retained candidates and the next review point")
    reselect_step = steps.add_parser("reselect", help="Re-select story or visual look references with selective rework")
    check_children_step = steps.add_parser(
        "check-children",
        help="Audit child-depicting shots and substitution status without calling generation",
    )
    substitute_child_step = steps.add_parser(
        "substitute-child",
        help="Apply text_only or non_person substitution and human check for a child-depicting shot",
    )
    record = steps.add_parser("record", help="Attach an existing candidate or record a failure, retry, skip or rework")
    revise = steps.add_parser("revise", help="Compare a revised board and carry forward unchanged shot candidates")
    impact = steps.add_parser("impact", help="Preview modification scope across shots, assembly, music, subtitles and QC")
    export = steps.add_parser("export", help="Create two review variants of the approved assembly")
    qc = steps.add_parser("qc", help="Run comprehensive pre-selection QC on the exported candidate pair")
    bind = steps.add_parser("bind-delivery", help="Bind the author's selection using the managed delivery entry")
    prepare = steps.add_parser("prepare-shot", help="Write a version-bound shot task without submitting externally")
    intake = steps.add_parser("import-shot", help="Validate a local generation receipt for the current shot task")

    for step in (
        status,
        reselect_step,
        check_children_step,
        substitute_child_step,
        record,
        revise,
        impact,
        export,
        qc,
        bind,
        prepare,
        intake,
    ):
        step.add_argument("--project", type=Path, required=True)
    for step in (
        creative_intake,
        options,
        start,
        reselect_step,
        substitute_child_step,
        record,
        revise,
        impact,
        export,
        qc,
        bind,
        prepare,
        intake,
    ):
        step.add_argument("--output", type=Path, required=True, help="New project revision or preview JSON")
    check_children_step.add_argument("--output", type=Path, help="Optional JSON audit output path")
    for step in (start, revise):
        step.add_argument("--board", type=Path, required=True)
        step.add_argument("--story", type=Path, required=True)
        step.add_argument("--review", type=Path, required=True)
        step.add_argument("--creative-options", type=Path)
        step.add_argument("--creative-approval", type=Path)
        step.add_argument("--intake", type=Path)
    reselect_step.add_argument("--creative-approval", type=Path, required=True)
    reselect_step.add_argument("--creative-options", type=Path)
    reselect_step.add_argument("--story", type=Path)
    reselect_step.add_argument("--board", type=Path)
    reselect_step.add_argument("--review", type=Path)
    reselect_step.add_argument("--intake", type=Path)
    substitute_child_step.add_argument("--scene", required=True)
    substitute_child_step.add_argument("--human-check", type=Path, required=True)
    substitute_child_step.add_argument("--mode", choices=("text_only", "non_person"))
    substitute_child_step.add_argument("--replacement-prompt")
    substitute_child_step.add_argument("--replacement-look", type=Path)
    impact.add_argument("--board", type=Path)
    impact.add_argument("--story", type=Path)
    impact.add_argument("--creative-options", type=Path)
    impact.add_argument("--creative-approval", type=Path)
    impact.add_argument("--intake", type=Path)
    impact.add_argument("--feedback", type=Path)
    impact.add_argument("--reviewed-srt", type=Path)
    impact.add_argument("--clean-master", type=Path)
    impact.add_argument("--music-edit-plan", type=Path)
    record.add_argument("--scene", required=True)
    record.add_argument("--event", choices=project.TRANSITIONS, required=True)
    record.add_argument("--candidate", type=Path)
    record.add_argument("--reason")
    export.add_argument("--clean-master", type=Path, required=True)
    export.add_argument("--reviewed-srt", type=Path, required=True)
    export.add_argument("--review", type=Path, required=True)
    export.add_argument("--output-dir", type=Path, required=True)
    _add_qc_arguments(qc, include_standalone_media=False)
    qc.add_argument("--qc-output", type=Path)
    bind.add_argument("--variant", choices=("with_subtitles", "without_subtitles"), required=True)
    bind.add_argument("--author-source", type=Path, required=True)
    bind.add_argument("--delivery-input", type=Path, required=True)
    bind.add_argument("--delivery-output", type=Path, required=True)
    bind.add_argument("--mode-b-state-root", type=Path)
    bind.add_argument("--mode-b-releases-root", type=Path)
    bind.add_argument("--require-release")
    for step in (prepare, intake):
        step.add_argument("--scene", required=True)
    prepare.add_argument("--approval", type=Path, required=True)
    prepare.add_argument("--capability-preflight", type=Path, required=True)
    prepare.add_argument("--visual-strategy", type=Path)
    prepare.add_argument("--work-dir", type=Path, required=True)
    intake.add_argument("--receipt", type=Path, required=True)


def _bind_managed_delivery(args):
    if args.delivery_output.resolve() == args.output.resolve():
        raise ContractError("choose distinct project and managed delivery outputs")
    state, previous = project.prepare_delivery(args.project, args.delivery_input)
    env_launcher = os.environ.get("SELF_MEDIA_MODE_B_LAUNCHER", "").strip()
    parents = Path(__file__).resolve().parents
    launcher = (
        Path(env_launcher).expanduser().resolve()
        if env_launcher
        else (parents[3] / "invoke_main.py" if len(parents) > 3 else None)
    )
    if launcher is None or not launcher.is_file():
        raise ContractError("managed Mode B entry unavailable")
    command = [sys.executable, "-B", str(launcher)]
    for flag, value in (
        ("--state-root", args.mode_b_state_root),
        ("--releases-root", args.mode_b_releases_root),
        ("--require-release", args.require_release),
    ):
        if value is not None:
            command.extend([flag, str(value)])
    command.extend([
        "self", "scripts/self_media_agent.py", "video-delivery", "subtitle-variant-bind",
        "--input", str(args.delivery_input.resolve()), "--output", str(args.delivery_output.resolve()),
        "--variant-pair", state["assembly"]["pair"]["path"], "--subtitle-variant", args.variant,
        "--variant-author-source", str(args.author_source.resolve()),
    ])
    completed = subprocess.run(
        command, capture_output=True, encoding="utf-8", timeout=45, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if completed.returncode != 0:
        detail = completed.stdout.strip() or completed.stderr.strip()
        raise ContractError(f"managed delivery binding blocked: {detail}")
    return project.record_delivery(state, previous, args.variant, args.delivery_output)


def _run_project(args):
    if args.step == "desk":
        try:
            from video_revision_desk import display
        except ImportError:
            from scripts.video_revision_desk import display

        display(args.workspace)
        return {"status": "closed"}
    if args.step == "status":
        return project.status(args.project)
    if args.step == "check-children":
        result = project.check_children(args.project)
        if args.output is None:
            return result
        target = args.output.resolve()
        if target.exists() or args.output.is_symlink():
            raise ContractError("choose a new child audit output path")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as staging:
            staged = atomic_write_json(result, Path(staging) / "child-audit.json")
            os.link(staged, target)
        return result
    target = args.output.resolve()
    if target.exists() or args.output.is_symlink():
        raise ContractError("choose a new project revision")
    if args.step == "intake":
        result = project.intake(
            args.project_id,
            args.answers,
            insurance_policy_path=args.insurance_policy,
            check_at=args.check_at,
        )
    elif args.step == "options":
        result = project.creative_options(
            args.project_id,
            args.brief,
            args.script,
            args.story_option,
            args.look_option,
            intake_path=args.intake,
        )
    elif args.step == "start":
        result = project.start(
            args.project_id,
            args.board,
            args.story,
            args.review,
            args.creative_options,
            args.creative_approval,
            intake_path=args.intake,
        )
    elif args.step == "reselect":
        result = project.reselect(
            args.project,
            args.creative_approval,
            options_path=args.creative_options,
            story_path=args.story,
            board_path=args.board,
            review_path=args.review,
            intake_path=args.intake,
        )
    elif args.step == "substitute-child":
        result = project.substitute_child(
            args.project,
            args.scene,
            args.human_check,
            mode=args.mode,
            replacement_prompt=args.replacement_prompt,
            replacement_look=args.replacement_look,
        )
    elif args.step == "record":
        result = project.record(args.project, args.scene, args.event, args.candidate, args.reason)
    elif args.step == "revise":
        result = project.revise(
            args.project,
            args.board,
            args.story,
            args.review,
            args.creative_options,
            args.creative_approval,
            intake_path=args.intake,
        )
    elif args.step == "impact":
        result = project.impact(
            args.project,
            board_path=args.board,
            story_path=args.story,
            options_path=args.creative_options,
            creative_approval=args.creative_approval,
            intake_path=args.intake,
            feedback_path=args.feedback,
            reviewed_srt=args.reviewed_srt,
            clean_master=args.clean_master,
            music_edit_plan=args.music_edit_plan,
        )
    elif args.step == "export":
        result = project.export(args.project, args.clean_master, args.reviewed_srt, args.review, args.output_dir)
    elif args.step == "qc":
        result = project.qc(
            args.project,
            args.work_dir,
            qc_output=args.qc_output,
            impact_preview_path=args.impact_preview,
            run_ffmpeg_checks=args.run_ffmpeg_checks,
            measure_audio=args.measure_audio,
            target_lufs=args.target_lufs,
            target_true_peak_db=args.target_true_peak_db,
            target_lra_lu=args.target_lra_lu,
            technical_qa_path=args.technical_qa,
            audio_verification_path=args.audio_verification,
            pcm_audio_path=args.pcm_audio,
            pcm_intervals_path=args.pcm_intervals,
            music_edit_plan_path=args.music_edit_plan,
            music_timing_qa_path=args.music_timing_qa,
            packaging_plan_path=args.packaging_plan,
            spoken_edit_plan_path=args.spoken_edit_plan,
            insurance_policy_path=args.insurance_policy,
            insurance_evidence_spec_path=args.insurance_evidence_spec,
            check_at=args.check_at,
        )
    elif args.step == "prepare-shot":
        result = project.prepare_shot(
            args.project, args.scene, args.approval, args.capability_preflight, args.work_dir, args.visual_strategy,
        )
    elif args.step == "import-shot":
        result = project.import_shot(args.project, args.scene, args.receipt)
    else:
        result = _bind_managed_delivery(args)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        staged = atomic_write_json(result, Path(staging) / "project.json")
        os.link(staged, target)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    build = actions.add_parser("snapshot", help="Bind a script, shot units and optional local candidates")
    build.add_argument("--script", type=Path, required=True)
    build.add_argument("--shot", type=Path, action="append", required=True)
    build.add_argument("--candidate", action="append", default=[], metavar="SCENE_ID=PATH")
    build.add_argument("--reference", action="append", default=[], metavar="SCENE_ID=PATH")
    build.add_argument("--output", type=Path, required=True)
    compare = actions.add_parser("compare", help="Find which local candidates need to be rebuilt")
    compare.add_argument("--before", type=Path, required=True)
    compare.add_argument("--after", type=Path, required=True)
    compare.add_argument("--output", type=Path)
    status = actions.add_parser("status", help="Inspect the locked script, scene references and local candidates")
    status.add_argument("--board", type=Path, required=True)
    export = actions.add_parser("export-pair", help="Render review variants from a clean master and reviewed SRT")
    export.add_argument("--clean-master", type=Path, required=True)
    export.add_argument("--reviewed-srt", type=Path, required=True)
    export.add_argument("--output-dir", type=Path, required=True)
    impact = actions.add_parser("impact", help="Preview modification impact across shots, audio, subtitles and QC")
    impact.add_argument("--before", type=Path)
    impact.add_argument("--after", type=Path)
    impact.add_argument("--feedback", type=Path)
    impact.add_argument("--before-srt", type=Path)
    impact.add_argument("--after-srt", type=Path)
    impact.add_argument("--before-master", type=Path)
    impact.add_argument("--after-master", type=Path)
    impact.add_argument("--before-music-plan", type=Path)
    impact.add_argument("--after-music-plan", type=Path)
    impact.add_argument("--output", type=Path)
    qc = actions.add_parser("qc", help="Run comprehensive QC on a clean master, SRT, or exported pair")
    _add_qc_arguments(qc, include_standalone_media=True)
    qc.add_argument("--output", type=Path)
    qc_val = actions.add_parser("qc-validate", help="Validate an existing comprehensive QC report JSON")
    qc_val.add_argument("--report", type=Path, required=True)
    _project_arguments(actions)
    args = parser.parse_args(argv)
    try:
        if args.action == "snapshot":
            candidates = {}
            for entry in args.candidate:
                scene_id, separator, path = entry.partition("=")
                if not separator or not scene_id or not path or scene_id in candidates:
                    raise ContractError("candidate must use a unique SCENE_ID=PATH")
                candidates[scene_id] = Path(path)
            references = {}
            for entry in args.reference:
                scene_id, separator, path = entry.partition("=")
                if not separator or not scene_id or not path:
                    raise ContractError("reference must use SCENE_ID=PATH")
                references.setdefault(scene_id, []).append(Path(path))
            result = snapshot(args.script, args.shot, candidates, references)
        elif args.action == "compare":
            result = compare_boards(read_json_object(args.before, "previous board"),
                                    read_json_object(args.after, "revised board"))
        elif args.action == "status":
            result = board_status(read_json_object(args.board, "shot board"))
        elif args.action == "export-pair":
            result = export_pair(args.clean_master, args.reviewed_srt, args.output_dir)
        elif args.action == "impact":
            result = preview_revision_impact(
                before_board_path=args.before,
                after_board_path=args.after,
                feedback_path=args.feedback,
                before_srt_path=args.before_srt,
                after_srt_path=args.after_srt,
                before_master_path=args.before_master,
                after_master_path=args.after_master,
                before_music_plan_path=args.before_music_plan,
                after_music_plan_path=args.after_music_plan,
            )
        elif args.action == "qc":
            result = run_comprehensive_qc(
                work_dir=args.work_dir,
                pair_path=args.pair,
                clean_master_path=args.clean_master,
                reviewed_srt_path=args.reviewed_srt,
                burned_media_path=args.burned_media,
                script_path=args.script,
                impact_preview_path=args.impact_preview,
                run_ffmpeg_checks=args.run_ffmpeg_checks,
                measure_audio=args.measure_audio,
                target_lufs=args.target_lufs,
                target_true_peak_db=args.target_true_peak_db,
                target_lra_lu=args.target_lra_lu,
                technical_qa_path=args.technical_qa,
                audio_verification_path=args.audio_verification,
                pcm_audio_path=args.pcm_audio,
                pcm_intervals_path=args.pcm_intervals,
                music_edit_plan_path=args.music_edit_plan,
                music_timing_qa_path=args.music_timing_qa,
                packaging_plan_path=args.packaging_plan,
                spoken_edit_plan_path=args.spoken_edit_plan,
                insurance_policy_path=args.insurance_policy,
                insurance_evidence_spec_path=args.insurance_evidence_spec,
                check_at=args.check_at,
                synthetic_only=args.synthetic_only,
            )
        elif args.action == "qc-validate":
            result = validate_comprehensive_qc_report(read_json_object(args.report, "comprehensive QC report"))
        else:
            result = _run_project(args)
        output = getattr(args, "output", None)
        if output and args.action != "project":
            if output.exists():
                raise ContractError("choose a new output file")
            atomic_write_json(result, output)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ContractError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
