from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import video_revision_desk as desk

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
from video_creation_pipeline.errors import ContractError
from video_creation_pipeline.generation_contracts import GENERATOR_CAPABILITIES, SHOT_GENERATION_UNIT_SCHEMA
from video_creation_pipeline.insurance_content_gate import (
    POLICY_PACK_SCHEMA,
    default_insurance_policy_path,
)
from video_creation_pipeline.music_timing_qa import (
    build_music_timing_qa_report,
    evaluate_delta_lu,
    evaluate_ducking_pump_risk,
)
from video_creation_pipeline.video_revision import export_pair, snapshot
from video_creation_pipeline import video_revision_project as project
from video_creation_pipeline.video_revision_qc import (
    preview_revision_impact,
    run_comprehensive_qc,
    validate_comprehensive_qc_report,
)

REVISION_SCRIPT = ROOT / "scripts" / "video_revision.py"


def _ffmpeg_path() -> str:
    env_bin = os.environ.get("FFMPEG_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        bin_dir = candidate.parent if candidate.is_file() else candidate
        if bin_dir.is_dir():
            env_path = os.environ.get("PATH", "")
            if str(bin_dir) not in env_path.split(os.pathsep):
                os.environ["PATH"] = str(bin_dir) + os.pathsep + env_path
    exe = shutil.which("ffmpeg")
    if not exe or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are required for synthetic video revision QC tests")
    return exe


def _ff(*args: object, cwd: Path | None = None) -> None:
    exe = _ffmpeg_path()
    proc = subprocess.run(
        [exe, "-nostdin", "-v", "error", "-y", *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr}")


def _write_synthetic_policy(path: Path, *, now: datetime) -> Path:
    base = json.loads(default_insurance_policy_path().read_text(encoding="utf-8"))
    base["policy_id"] = "synthetic-drill-insurance-policy"
    base["reviewed_at"] = (now - timedelta(days=1)).isoformat()
    base["review_due_at"] = (now + timedelta(days=30)).isoformat()
    for src in base["official_sources"]:
        src["lifecycle"] = "effective"
        src["effective_from"] = (now - timedelta(days=2)).isoformat()
    base["policy_pack_sha256"] = payload_sha256(base, "policy_pack_sha256")
    return atomic_write_json(base, path)


def _make_av_clip(path: Path, *, color: str, duration_s: float = 1.0, volume: str = "0.25", audio_duration_s: float | None = None) -> Path:
    a_dur = duration_s if audio_duration_s is None else audio_duration_s
    _ff(
        "-f", "lavfi", "-i", f"color=c={color}:s=160x240:r=10:d={duration_s}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={a_dur}",
        "-filter:a", f"volume={volume}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-threads", "1",
        path,
    )
    return path


def _make_silent_clip(path: Path, *, color: str = "steelblue", duration_s: float = 1.0) -> Path:
    _ff(
        "-f", "lavfi", "-i", f"color=c={color}:s=160x240:r=10:d={duration_s}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1",
        path,
    )
    return path


def _concat_clips(clips: list[Path], output: Path) -> Path:
    list_file = output.with_suffix(".concat.txt")
    list_file.write_text(
        "".join(f"file '{c.relative_to(output.parent).as_posix()}'\n" for c in clips),
        encoding="ascii",
    )
    _ff("-f", "concat", "-safe", "1", "-i", list_file.name, "-c", "copy", output.name, cwd=output.parent)
    return output


def _build_music_timing_qa(root: Path, source_media: Path, *, dialogue_lufs: float = -16.0, music_lufs: float = -30.0) -> Path:
    cue_plan = atomic_write_json({"synthetic_only": True, "cues": ["opening", "middle", "closing"]}, root / "cue-plan.json")
    delta = evaluate_delta_lu(
        dialogue_lufs=dialogue_lufs,
        music_lufs=music_lufs,
        profile={"target_delta_lu": {"minimum": 10.0, "maximum": 20.0}},
    )
    ducking = evaluate_ducking_pump_risk([{"duration_s": 0.4}], programme_duration_s=3.0, release_ms=600)
    qa = build_music_timing_qa_report(
        source_reference=artifact_reference(source_media, "source media"),
        cue_plan_reference=artifact_reference(cue_plan, "cue plan"),
        segment_rows=[{"segment_id": "seg-1", "delta_lu": delta}],
        ducking=ducking,
    )
    return atomic_write_json(qa, root / "music-timing-qa.json")


def _build_fictional_project(root: Path, *, project_id: str = "SYN-QC-PROJECT"):
    story = root / "story.md"
    story.write_text("虚构保险科普：说明条款责任与理赔审核流程。\n", encoding="utf-8")
    script = root / "script.md"
    script.write_text("理赔是否成立，应以合同条款、责任范围和保险公司实际审核为准。\n", encoding="utf-8")
    job = atomic_write_json({"synthetic_only": True}, root / "edit-job.json")

    def build_board(tag: str, middle_prompt: str = "original middle", include_candidates: bool = True):
        units, candidates = [], {}
        for scene, color in (("opening", "steelblue"), ("middle", "orange"), ("closing", "seagreen")):
            unit = {
                "schema": SHOT_GENERATION_UNIT_SCHEMA,
                "source_edit_job": artifact_reference(job, "job"),
                "scene_id": scene,
                "title": f"Synthetic {scene}",
                "duration_s": 1,
                "media_type": "video",
                "output": {"width": 160, "height": 240},
                "generator": "remotion",
                "required_capability": GENERATOR_CAPABILITIES["remotion"],
                "visual_prompt": middle_prompt if scene == "middle" else f"original {scene}",
                "reference_assets": [],
                "status": "candidate_only",
                "human_confirmed": False,
                "mutates_vkp_timeline": False,
            }
            unit["unit_sha256"] = payload_sha256(unit, "unit_sha256")
            units.append(atomic_write_json(unit, root / f"{tag}-{scene}.json"))
            if include_candidates:
                clip = root / f"{tag}-{scene}.mp4"
                _make_av_clip(clip, color=color, duration_s=1.0, volume="1.95")
                candidates[scene] = clip
        board = snapshot(script, units, candidates)
        board_path = atomic_write_json(board, root / f"{tag}-board.json")
        review = atomic_write_json(
            {
                "schema": project.PLAN_REVIEW_SCHEMA,
                "project_id": project_id,
                "board_sha256": board["sha256"],
                "story_sha256": file_sha256(story),
                "decision": "confirmed",
                "reviewer_kind": "human",
                "synthetic_only": True,
                "look_review": {row["scene_id"]: "synthetic color clip" for row in board["shots"]},
                "qc_profile": "insurance",
            },
            root / f"{tag}-plan-review.json",
        )
        return board_path, review, candidates

    return story, script, build_board


def test_same_fictional_project_subtitle_only_shot_rework_and_receipt_changes(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    synthetic_policy = _write_synthetic_policy(tmp_path / "synthetic-policy.json", now=now)
    story, script, build_board = _build_fictional_project(tmp_path)
    board_v1, review_v1, clips_v1 = build_board("v1")
    v1_path = atomic_write_json(project.start("SYN-QC-PROJECT", board_v1, story, review_v1), tmp_path / "v1.json")

    master_v1 = _concat_clips([clips_v1["opening"], clips_v1["middle"], clips_v1["closing"]], tmp_path / "master-v1.mp4")
    srt_v1 = tmp_path / "subtitles-v1.srt"
    srt_v1.write_text("1\n00:00:00,100 --> 00:00:01,200\n条款责任以合同约定为准。\n", encoding="utf-8")
    assembly_review_1 = atomic_write_json(
        {
            "schema": project.ASSEMBLY_REVIEW_SCHEMA,
            "project_id": "SYN-QC-PROJECT",
            "revision_sha256": read_json_object(v1_path, "v1")["sha256"],
            "reviewer_kind": "human",
            "decision": "confirmed",
            "master_sha256": file_sha256(master_v1),
            "srt_sha256": file_sha256(srt_v1),
            "included_shots": ["opening", "middle", "closing"],
        },
        tmp_path / "assembly-review-1.json",
    )
    v2_path = atomic_write_json(
        project.export(v1_path, master_v1, srt_v1, assembly_review_1, tmp_path / "pair-1"),
        tmp_path / "v2.json",
    )
    assert project.status(v2_path)["next_action"] == "pre_selection_qc"

    # Pre-selection QC is mandatory before bind-delivery.
    delivery_in = atomic_write_json(
        {"project_id": "SYN-QC-PROJECT", "edited_media": artifact_reference(master_v1, "clean master")},
        tmp_path / "delivery-in.json",
    )
    with pytest.raises(ContractError, match="run comprehensive QC"):
        project.prepare_delivery(v2_path, delivery_in)

    # Previously saved general-purpose revisions carry neither an insurance profile nor a QC result.
    prior_plan = read_json_object(review_v1, "review")
    prior_plan.pop("qc_profile")
    general_review = atomic_write_json(prior_plan, tmp_path / "legacy-review.json")
    general = project.start("SYN-QC-PROJECT", board_v1, story, general_review)
    assert general["qc_profile"] == "general"
    general_path = atomic_write_json(general, tmp_path / "general-start.json")
    general_assembly = read_json_object(assembly_review_1, "assembly")
    general_assembly["revision_sha256"] = general["sha256"]
    general_reviewed = atomic_write_json(general_assembly, tmp_path / "general-assembly.json")
    legacy = project.export(general_path, master_v1, srt_v1, general_reviewed, tmp_path / "general-pair")
    legacy.pop("qc_profile")
    legacy.pop("qc")
    legacy_path = atomic_write_json(project._seal(legacy), tmp_path / "legacy-export.json")
    assert project.status(legacy_path)["next_action"] == "subtitle_selection"
    project.prepare_delivery(legacy_path, delivery_in)

    # Expired bundled policy fails closed and never pretends compliance passed.
    v_expired_path = atomic_write_json(
        project.qc(
            v2_path,
            tmp_path / "qc-expired",
            run_ffmpeg_checks=True,
            target_lufs=-23.0,
            check_at=now.isoformat(),
        ),
        tmp_path / "v-expired-qc.json",
    )
    expired_qc = read_json_object(tmp_path / "qc-expired/qc-report.json", "expired qc")
    ins_expired = next(row for row in expired_qc["checks"] if row["id"] == "insurance_content_scan")
    assert ins_expired["status"] == "blocked"
    assert ins_expired["policy_expired"] is True
    assert ins_expired["compliance_passed"] is False
    assert expired_qc["readiness"]["selection_eligible"] is False
    assert project.status(v_expired_path)["next_action"] == "fix_qc_or_policy_before_selection"
    with pytest.raises(ContractError, match="blocked subtitle selection"):
        project.prepare_delivery(v_expired_path, delivery_in)

    # Valid synthetic policy passes machine scan while never claiming legal compliance approval.
    music_qa_1 = _build_music_timing_qa(tmp_path, master_v1)
    v3_path = atomic_write_json(
        project.qc(
            v2_path,
            tmp_path / "qc-pass-1",
            run_ffmpeg_checks=True,
            target_lufs=-16.0,
            target_lra_lu=10.0,
            music_timing_qa_path=music_qa_1,
            insurance_policy_path=synthetic_policy,
            check_at=now.isoformat(),
        ),
        tmp_path / "v3.json",
    )
    qc_1 = read_json_object(tmp_path / "qc-pass-1/qc-report.json", "qc 1")
    assert qc_1["readiness"]["overall_status"] == "passed_with_untested"
    assert "speech_word_alignment" in qc_1["readiness"]["untested_details"]
    assert qc_1["readiness"]["selection_eligible"] is True
    assert qc_1["readiness"]["compliance_passed"] is False
    assert qc_1["readiness"]["human_compliance_review_required"] is True
    assert project.status(v3_path)["next_action"] == "subtitle_selection"
    project.prepare_delivery(v3_path, delivery_in)

    # Scenario A: Subtitle-only change on the SAME fictional project -> no shot rework, clean master untouched.
    srt_v2 = tmp_path / "subtitles-v2.srt"
    srt_v2.write_text("1\n00:00:00,150 --> 00:00:01,500\n条款责任与理赔条件以合同为准。\n", encoding="utf-8")
    sub_feedback = atomic_write_json(
        {"summary": "Fix subtitle phrasing only", "changes": [{"layer": "subtitles", "reason": "clarify wording"}]},
        tmp_path / "feedback-subtitles.json",
    )
    impact_sub = project.impact(v3_path, feedback_path=sub_feedback, reviewed_srt=srt_v2)
    assert impact_sub["impact_scope"] == "local_recompute_only"
    assert impact_sub["recompute_layers"]["shot_regeneration_required"] is False
    assert impact_sub["recompute_layers"]["shots_to_regenerate"] == []
    assert impact_sub["recompute_layers"]["clean_master_rebuild_required"] is False
    assert impact_sub["recompute_layers"]["subtitle_realign_or_rebuild_required"] is True
    assert impact_sub["recompute_layers"]["qc_rerun_required"] is True

    # Re-export from v1 with unchanged clean_master + updated srt_v2, then re-run QC.
    assembly_review_2 = atomic_write_json(
        {
            "schema": project.ASSEMBLY_REVIEW_SCHEMA,
            "project_id": "SYN-QC-PROJECT",
            "revision_sha256": read_json_object(v1_path, "v1")["sha256"],
            "reviewer_kind": "human",
            "decision": "confirmed",
            "master_sha256": file_sha256(master_v1),
            "srt_sha256": file_sha256(srt_v2),
            "included_shots": ["opening", "middle", "closing"],
        },
        tmp_path / "assembly-review-2.json",
    )
    v4_path = atomic_write_json(
        project.export(v1_path, master_v1, srt_v2, assembly_review_2, tmp_path / "pair-2"),
        tmp_path / "v4.json",
    )
    impact_sub_file = atomic_write_json(impact_sub, tmp_path / "impact-sub.json")
    v5_path = atomic_write_json(
        project.qc(
            v4_path,
            tmp_path / "qc-pass-2",
            impact_preview_path=impact_sub_file,
            run_ffmpeg_checks=True,
            target_lufs=-16.0,
            target_lra_lu=10.0,
            music_timing_qa_path=music_qa_1,
            insurance_policy_path=synthetic_policy,
            check_at=now.isoformat(),
        ),
        tmp_path / "v5.json",
    )
    qc_2 = read_json_object(tmp_path / "qc-pass-2/qc-report.json", "qc 2")
    assert qc_2["inputs"]["clean_master"]["sha256"] == qc_1["inputs"]["clean_master"]["sha256"]
    assert qc_2["inputs"]["reviewed_subtitles"]["sha256"] != qc_1["inputs"]["reviewed_subtitles"]["sha256"]
    assert qc_2["inputs"]["with_subtitles"]["sha256"] != qc_1["inputs"]["with_subtitles"]["sha256"]
    assert qc_2["report_sha256"] != qc_1["report_sha256"]

    # Scenario B: Shot rework required on the SAME fictional project -> only middle shot invalidated.
    board_v2, review_v2, _ = build_board("v2", middle_prompt="revised middle", include_candidates=False)
    impact_shot = project.impact(v5_path, board_path=board_v2, story_path=story)
    assert impact_shot["impact_scope"] == "shot_regeneration_required"
    assert impact_shot["recompute_layers"]["shots_to_regenerate"] == ["middle"]
    assert impact_shot["recompute_layers"]["reusable_shots"] == ["closing", "opening"]
    assert impact_shot["recompute_layers"]["clean_master_rebuild_required"] is True

    v6_revised = project.revise(v5_path, board_v2, story, review_v2)
    assert v6_revised["qc"] is None
    assert v6_revised["jobs"]["middle"]["status"] == "needs_rework"
    assert v6_revised["jobs"]["opening"]["candidate"] == read_json_object(v5_path, "v5")["jobs"]["opening"]["candidate"]
    assert v6_revised["jobs"]["closing"]["candidate"] == read_json_object(v5_path, "v5")["jobs"]["closing"]["candidate"]
    v6_path = atomic_write_json(v6_revised, tmp_path / "v6.json")

    # Scenario C: Re-recording middle shot, rebuilding master & QC changes receipt content, and tampering fails closed.
    new_middle = _make_av_clip(tmp_path / "new-middle.mp4", color="gold", duration_s=1.0, volume="1.95")
    v7_path = atomic_write_json(
        project.record(v6_path, "middle", "candidate", candidate=new_middle),
        tmp_path / "v7.json",
    )
    master_v2 = _concat_clips([clips_v1["opening"], new_middle, clips_v1["closing"]], tmp_path / "master-v2.mp4")
    assembly_review_3 = atomic_write_json(
        {
            "schema": project.ASSEMBLY_REVIEW_SCHEMA,
            "project_id": "SYN-QC-PROJECT",
            "revision_sha256": read_json_object(v7_path, "v7")["sha256"],
            "reviewer_kind": "human",
            "decision": "confirmed",
            "master_sha256": file_sha256(master_v2),
            "srt_sha256": file_sha256(srt_v2),
            "included_shots": ["opening", "middle", "closing"],
        },
        tmp_path / "assembly-review-3.json",
    )
    v8_path = atomic_write_json(
        project.export(v7_path, master_v2, srt_v2, assembly_review_3, tmp_path / "pair-3"),
        tmp_path / "v8.json",
    )
    mq2_dir = tmp_path / "mq2"
    mq2_dir.mkdir()
    music_qa_2 = _build_music_timing_qa(mq2_dir, master_v2)
    v9_path = atomic_write_json(
        project.qc(
            v8_path,
            tmp_path / "qc-pass-3",
            run_ffmpeg_checks=True,
            target_lufs=-16.0,
            target_lra_lu=10.0,
            music_timing_qa_path=music_qa_2,
            insurance_policy_path=synthetic_policy,
            check_at=now.isoformat(),
        ),
        tmp_path / "v9.json",
    )
    qc_3 = read_json_object(tmp_path / "qc-pass-3/qc-report.json", "qc 3")
    assert qc_3["inputs"]["clean_master"]["sha256"] != qc_2["inputs"]["clean_master"]["sha256"]
    assert qc_3["report_sha256"] != qc_2["report_sha256"]

    # Tampering with reviewed subtitles after QC is caught before delivery binding.
    srt_v2.write_text("1\n00:00:00,150 --> 00:00:01,500\n被篡改的字幕。\n", encoding="utf-8")
    delivery_in_v2 = atomic_write_json(
        {"project_id": "SYN-QC-PROJECT", "edited_media": artifact_reference(master_v2, "clean master")},
        tmp_path / "delivery-in-v2.json",
    )
    with pytest.raises(ContractError, match="hash mismatch|changed"):
        project.prepare_delivery(v9_path, delivery_in_v2)


def test_untested_checks_never_reported_as_passed(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    synthetic_policy = _write_synthetic_policy(tmp_path / "synthetic-policy.json", now=now)
    silent = _make_silent_clip(tmp_path / "silent.mp4", duration_s=1.5)
    srt = tmp_path / "sub.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:01,200\n测试字幕未接配乐与响度。\n", encoding="utf-8")
    pair = export_pair(silent, srt, tmp_path / "pair")
    assert pair["status"] == "candidate_pair"

    report = run_comprehensive_qc(
        work_dir=tmp_path / "qc-untested",
        pair_path=tmp_path / "pair/variants.json",
        insurance_policy_path=synthetic_policy,
        check_at=now.isoformat(),
        synthetic_only=True,
    )
    by_id = {row["id"]: row for row in report["checks"]}
    assert by_id["visual_detector_qa"]["status"] == "untested"
    assert by_id["audio_loudness_and_peaks"]["status"] == "untested"
    assert by_id["audio_loudness_and_peaks"]["reason"] == "no_audio_stream_in_media"
    assert by_id["bgm_ducking_and_balance"]["status"] == "untested"
    assert by_id["subtitle_bounds_overlap_and_readability"]["speech_word_alignment"]["status"] == "untested"
    assert report["readiness"]["overall_status"] == "passed_with_untested"
    assert set(report["readiness"]["untested_checks"]) == {
        "visual_detector_qa",
        "audio_loudness_and_peaks",
        "bgm_ducking_and_balance",
    }
    assert report["readiness"]["compliance_passed"] is False


def test_qc_blocks_subtitle_overlap_oob_av_mismatch_insurance_and_audio_failures(tmp_path):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    synthetic_policy = _write_synthetic_policy(tmp_path / "synthetic-policy.json", now=now)
    normal_clip = _make_av_clip(tmp_path / "normal.mp4", color="steelblue", duration_s=1.5, volume="0.02")

    # 1. Overlapping SRT cues
    overlap_srt = tmp_path / "overlap.srt"
    overlap_srt.write_text(
        "1\n00:00:00,100 --> 00:00:00,900\n第一句\n\n2\n00:00:00,600 --> 00:00:01,200\n第二句重叠\n",
        encoding="utf-8",
    )
    overlap_qc = run_comprehensive_qc(
        work_dir=tmp_path / "qc-overlap",
        clean_master_path=normal_clip,
        reviewed_srt_path=overlap_srt,
        insurance_policy_path=synthetic_policy,
        check_at=now.isoformat(),
        synthetic_only=True,
    )
    assert "subtitle_bounds_overlap_and_readability" in overlap_qc["readiness"]["blocking_failures"]
    assert overlap_qc["readiness"]["selection_eligible"] is False

    # 2. Out-of-bounds SRT cue
    oob_srt = tmp_path / "oob.srt"
    oob_srt.write_text("1\n00:00:00,200 --> 00:00:04,000\n超出视频总时长\n", encoding="utf-8")
    oob_qc = run_comprehensive_qc(
        work_dir=tmp_path / "qc-oob",
        clean_master_path=normal_clip,
        reviewed_srt_path=oob_srt,
        insurance_policy_path=synthetic_policy,
        check_at=now.isoformat(),
        synthetic_only=True,
    )
    assert "subtitle_bounds_overlap_and_readability" in oob_qc["readiness"]["blocking_failures"]

    # 3. AV duration mismatch + blocked insurance phrase + too-quiet audio loudness + music_too_prominent
    av_mismatch = _make_av_clip(
        tmp_path / "av-mismatch.mp4", color="orange", duration_s=2.0, volume="0.01", audio_duration_s=1.0
    )
    risky_srt = tmp_path / "risky.srt"
    risky_srt.write_text("1\n00:00:00,100 --> 00:00:01,000\n这款产品买了就赔。\n", encoding="utf-8")
    bad_mq_dir = tmp_path / "bad-mq"
    bad_mq_dir.mkdir()
    bad_music_qa = _build_music_timing_qa(bad_mq_dir, av_mismatch, dialogue_lufs=-16.0, music_lufs=-12.0)

    bad_qc = run_comprehensive_qc(
        work_dir=tmp_path / "qc-multi-fail",
        clean_master_path=av_mismatch,
        reviewed_srt_path=risky_srt,
        run_ffmpeg_checks=True,
        target_lufs=-16.0,
        music_timing_qa_path=bad_music_qa,
        insurance_policy_path=synthetic_policy,
        check_at=now.isoformat(),
        synthetic_only=True,
    )
    failures = set(bad_qc["readiness"]["blocking_failures"])
    assert "media_streams_and_av_duration" in failures
    assert "audio_loudness_and_peaks" in failures
    assert "bgm_ducking_and_balance" in failures
    assert "insurance_content_scan" in failures
    assert bad_qc["readiness"]["selection_eligible"] is False
    assert "买了就赔" not in json.dumps(bad_qc, ensure_ascii=False)
    validate_comprehensive_qc_report(bad_qc)


def test_managed_cli_impact_and_qc_entrypoints(tmp_path, monkeypatch):
    _ffmpeg_path()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    synthetic_policy = _write_synthetic_policy(tmp_path / "synthetic-policy.json", now=now)
    story, script, build_board = _build_fictional_project(tmp_path, project_id="SYN-CLI-QC")
    board_v1, review_v1, clips = build_board("cli")
    master = _concat_clips([clips["opening"], clips["middle"], clips["closing"]], tmp_path / "cli-master.mp4")
    srt = tmp_path / "cli.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:01,200\n条款责任以保险合同为准。\n", encoding="utf-8")
    srt2 = tmp_path / "cli-v2.srt"
    srt2.write_text("1\n00:00:00,100 --> 00:00:01,400\n条款责任与等待期以合同为准。\n", encoding="utf-8")

    monkeypatch.delenv("SELF_MEDIA_MODE_B_LAUNCHER", raising=False)
    pythonpath = os.environ.get("PYTHONPATH", "")
    merged_pythonpath = f"{SRC}{os.pathsep}{pythonpath}" if pythonpath else str(SRC)
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": merged_pythonpath,
    }

    def run_cli(*args: object) -> dict:
        cmd = [
            sys.executable, "-B", str(REVISION_SCRIPT),
            *map(str, args),
        ]
        proc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", check=False)
        assert proc.returncode == 0, (args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    intake, intake_path = desk.run_action(tmp_path, "intake", {
        "project-id": "SYN-CLI-QC", "confirmed_by": "演练甲", "contains_children_planned": "no",
        "target_audience": "虚构受众为成年保险条款学习者",
        "core_pain_point": "保单条款文字较难理解",
        "coverage_and_fact_scope": "示例只介绍通用条款结构",
        "narrative_hook_and_story_angle": "用三张颜色卡梳理保障责任",
        "visual_persona_and_safety_bounds": "使用纯文字卡和桌面静物",
        "cta_and_compliance_boundary": "请先复核合同条款与责任范围",
    }, True)
    assert intake["synthetic_only"] is True and intake["external_generation_called"] is False
    start_form = {"project-id": "SYN-CLI-QC", "board": board_v1, "story": story, "review": review_v1, "intake": intake_path}
    with pytest.raises(ValueError, match="确认"):
        desk.prepare_action(tmp_path, "start", start_form)
    start, v1 = desk.run_action(tmp_path, "start", start_form, True)
    assert desk.latest_revision(tmp_path) == v1
    rev1_sha = start["sha256"]
    status, _ = desk.run_action(tmp_path, "status", {"project": v1}, False)
    assert status["next_action"] == "assembly_review"
    asm_review = atomic_write_json(
        {
            "schema": project.ASSEMBLY_REVIEW_SCHEMA,
            "project_id": "SYN-CLI-QC",
            "revision_sha256": rev1_sha,
            "reviewer_kind": "human",
            "decision": "confirmed",
            "master_sha256": file_sha256(master),
            "srt_sha256": file_sha256(srt),
            "included_shots": ["opening", "middle", "closing"],
        },
        tmp_path / "cli-asm-review.json",
    )
    exported, v2 = desk.run_action(tmp_path, "export", {
        "project": v1, "clean-master": master, "reviewed-srt": srt, "review": asm_review,
    }, True)
    pair = Path(exported["assembly"]["pair"]["path"])

    impact_res, impact_out = desk.run_action(tmp_path, "impact", {"project": v2, "reviewed-srt": srt2}, False)
    assert impact_res["impact_scope"] == "local_recompute_only"
    assert "可沿用的镜头" in desk.describe_result("impact", impact_res, impact_out)

    v3 = tmp_path / "cli-v3.json"
    qc_res = run_cli(
        "project", "qc", "--project", v2, "--work-dir", tmp_path / "cli-qc-work",
        "--run-ffmpeg-checks", "--target-lufs", "-16.0", "--target-lra-lu", "10.0",
        "--insurance-policy", synthetic_policy, "--check-at", now.isoformat(),
        "--output", v3,
    )
    assert qc_res["qc"]["selection_eligible"] is True
    assert qc_res["qc"]["compliance_passed"] is False

    val_res = run_cli("qc-validate", "--report", tmp_path / "cli-qc-work/qc-report.json")
    assert val_res["schema"] == "video_creation_pipeline.video_revision_qc_report.v1"

    delivery_in = atomic_write_json(
        {
            "project_id": "SYN-CLI-QC",
            "edited_media": read_json_object(pair, "pair")["source_clean_master"],
        },
        tmp_path / "cli-delivery-in.json",
    )
    author_src = atomic_write_json(
        {
            "role": "user",
            "text": "本次交付选择有字幕版。",
            "project_id": "SYN-CLI-QC",
            "pair_sha256": file_sha256(pair),
        },
        tmp_path / "cli-author.json",
    )
    with pytest.raises(ValueError, match="managed Mode B entry unavailable"):
        desk.run_action(tmp_path, "bind-delivery", {
            "project": v3, "variant": "with_subtitles", "author-source": author_src, "delivery-input": delivery_in,
        }, True)

    stub_launcher = tmp_path / "stub_mode_b_launcher.py"
    stub_launcher.write_text(
        "\n".join([
            "import argparse, json, subprocess, sys",
            "from pathlib import Path",
            f"SRC = {str(SRC)!r}",
            f"REVISION_SCRIPT = {str(REVISION_SCRIPT)!r}",
            "sys.path.insert(0, SRC)",
            "from video_creation_pipeline.contract_io import artifact_reference, atomic_write_json, read_json_object",
            "mode = sys.argv[1]",
            "if mode == 'mvp':",
            "    raise SystemExit(subprocess.run([sys.executable, '-B', REVISION_SCRIPT, *sys.argv[3:]], check=False).returncode)",
            "p = argparse.ArgumentParser()",
            "p.add_argument('--input', required=True)",
            "p.add_argument('--output', required=True)",
            "p.add_argument('--variant-pair', required=True)",
            "p.add_argument('--subtitle-variant', required=True)",
            "p.add_argument('--variant-author-source', required=True)",
            "args = p.parse_args(sys.argv[5:])",
            "doc = read_json_object(args.input, 'delivery input')",
            "doc['subtitle_variant_selection'] = {'variant': args.subtitle_variant, 'pair_ref': artifact_reference(args.variant_pair, 'subtitle review pair')}",
            "doc['acceptance_ref'] = None",
            "atomic_write_json(doc, args.output)",
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SELF_MEDIA_MODE_B_LAUNCHER", str(stub_launcher))
    bind_res, v4 = desk.run_action(tmp_path, "bind-delivery", {
        "project": v3, "variant": "with_subtitles", "author-source": author_src, "delivery-input": delivery_in,
    }, True)
    bound = Path(bind_res["delivery"]["manifest"]["path"])
    assert bind_res["delivery"]["variant"] == "with_subtitles"
    assert bind_res["qc"]["selection_eligible"] is True
    assert bound.is_file() and desk.latest_revision(tmp_path) == v4


def test_desktop_window_lists_creative_and_finishing_steps(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(tk, "Tk", lambda: root)
    snapshot = {}

    def check_widgets():
        def walk(widget):
            for child in widget.winfo_children():
                yield child
                yield from walk(child)

        actions = next(item for item in walk(root)
                       if isinstance(item, ttk.Combobox) and len(item.cget("values")) > 3)
        snapshot["initial"] = actions.get()
        snapshot["actions"] = tuple(actions.cget("values"))
        actions.set("预览修改影响")
        actions.event_generate("<<ComboboxSelected>>")
        snapshot["impact_fields"] = [item.cget("text") for item in walk(root) if isinstance(item, ttk.Label)]
        root.destroy()

    root.after(75, check_widgets)
    desk.display(tmp_path)
    assert snapshot["initial"] == "填写创作六问"
    assert {"预览修改影响", "导出字幕双版候选", "绑定已确认的字幕版"} <= set(snapshot["actions"])
    assert "已核字幕 SRT" in snapshot["impact_fields"]
