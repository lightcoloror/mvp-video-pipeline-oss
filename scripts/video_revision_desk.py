"""One local rehearsal window over the managed video project commands."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from tempfile import mkdtemp
from typing import NamedTuple


PIPELINE = Path(__file__).resolve().parents[1]
REVISION_SCRIPT = PIPELINE / "scripts" / "video_revision.py"
_PARENTS = PIPELINE.parents
_ENV_LAUNCHER = os.environ.get("SELF_MEDIA_MODE_B_LAUNCHER", "").strip()
LAUNCHER = (
    Path(_ENV_LAUNCHER).expanduser().resolve()
    if _ENV_LAUNCHER
    else (_PARENTS[1] / "invoke_main.py" if len(_PARENTS) > 1 else None)
)
_ENV_WATCHDOG = os.environ.get("MVP_VIDEO_WATCHDOG_SCRIPT", "").strip()
WATCHDOG = (
    Path(_ENV_WATCHDOG).expanduser().resolve()
    if _ENV_WATCHDOG
    else (_PARENTS[3] / "scripts" / "run_with_watchdog.py" if len(_PARENTS) > 3 else None)
)
LIMIT = 2 * 1024 * 1024


class Field(NamedTuple):
    flag: str
    label: str
    kind: str = "file"
    required: bool = True
    choices: tuple = ()


PROJECT = Field("project", "项目修订 JSON")
PROJECT_ID = Field("project-id", "虚构项目编号（SYN- 开头）", "text")
BOARD = Field("board", "镜头看板 JSON")
STORY = Field("story", "人工选定的故事")
REVIEW = Field("review", "人工确认单 JSON")
OPTIONS = Field("creative-options", "候选清单 JSON", required=False)
APPROVAL = Field("creative-approval", "故事与定妆确认单 JSON", required=False)
INTAKE = Field("intake", "已确认的创作问答 JSON")
SRT = Field("reviewed-srt", "已核字幕 SRT")
MASTER = Field("clean-master", "无字母版视频")
POLICY = Field("insurance-policy", "另备的虚构表达规则 JSON", required=False)
QUESTION_FIELDS = (
    Field("target_audience", "目标受众", "text"),
    Field("core_pain_point", "核心问题", "text"),
    Field("coverage_and_fact_scope", "保障和事实范围", "text"),
    Field("narrative_hook_and_story_angle", "开场和叙事角度", "text"),
    Field("visual_persona_and_safety_bounds", "画面人物和表现边界", "text"),
    Field("cta_and_compliance_boundary", "行动提示与表达边界", "text"),
)
REVISION_STEPS = {"start", "substitute-child", "revise", "reselect", "record", "export", "qc", "bind-delivery"}
STEPS = {
    "intake": ("填写创作六问", (PROJECT_ID, *QUESTION_FIELDS, Field("confirmed_by", "演练审核人代号", "text"),
                               Field("contains_children_planned", "画面计划涉及儿童", "choice", True, ("no", "yes")),
                               POLICY)),
    "options": ("整理故事与定妆候选", (PROJECT_ID, INTAKE, Field("brief", "简报"),
                                      Field("script", "剧本"), Field("story-option", "故事备选", "files"),
                                      Field("look-option", "定妆或道具备选", "files", False))),
    "start": ("开立项目", (PROJECT_ID, BOARD, STORY, REVIEW, INTAKE, OPTIONS, APPROVAL)),
    "status": ("查看进度", (PROJECT,)),
    "check-children": ("检查儿童表现", (PROJECT,)),
    "substitute-child": ("录入已审核的镜头替代", (PROJECT, Field("scene", "镜头编号", "text"),
                       Field("human-check", "替代与人工核对单 JSON"))),
    "impact": ("预览修改影响", (PROJECT, BOARD._replace(required=False), STORY._replace(required=False),
                               OPTIONS, APPROVAL, INTAKE._replace(required=False), SRT._replace(required=False),
                               Field("feedback", "已有的精修反馈 JSON", required=False))),
    "revise": ("保存新分镜版", (PROJECT, BOARD, STORY, REVIEW, OPTIONS, APPROVAL, INTAKE._replace(required=False))),
    "reselect": ("保存重选结果", (PROJECT, APPROVAL._replace(required=True), OPTIONS, STORY._replace(required=False),
                               BOARD._replace(required=False), REVIEW._replace(required=False), INTAKE._replace(required=False))),
    "record": ("登记镜头结果", (PROJECT, Field("scene", "镜头编号", "text"),
                               Field("event", "镜头动作", "choice", True, ("candidate", "retry", "failed", "skip", "rework")),
                               Field("candidate", "本机候选素材", required=False), Field("reason", "备注", "text", False))),
    "export": ("导出字幕双版候选", (PROJECT, MASTER, SRT, REVIEW._replace(label="当前母版和字幕的人工确认单"))),
    "qc": ("检查双版候选", (PROJECT, POLICY, Field("insurance-evidence-spec", "表达证据清单 JSON", required=False),
                             Field("impact-preview", "修改影响 JSON", required=False),
                             Field("measure-audio", "现场测量响度", "switch", False, ("no", "yes")))),
    "bind-delivery": ("绑定已确认的字幕版", (PROJECT,
                       Field("variant", "字幕版本", "choice", True, ("with_subtitles", "without_subtitles")),
                       Field("author-source", "作者选版确认文件"),
                       Field("delivery-input", "同项目交付预检 JSON"))),
}


def _local_path(value, workspace, *, directory=False):
    path = Path(value).absolute()
    resolved = path.resolve(strict=True)
    if path.anchor.startswith("\\\\") or resolved != path or not resolved.is_relative_to(workspace):
        raise ValueError("请选演练目录内的本机普通文件或目录。")
    if directory:
        if not resolved.is_dir():
            raise ValueError("请选择一个本机目录。")
    elif not resolved.is_file():
        raise ValueError("请选择一个普通文件。")
    return resolved


def _synthetic_identity(value):
    if not isinstance(value, str) or re.fullmatch(r"SYN-[A-Za-z0-9_-]{1,59}", value) is None:
        raise ValueError("虚构项目编号必须以 SYN- 开头。")
    return value


def _synthetic_json(path, expected_project=None):
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("演练 JSON 过大。")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("synthetic_only") is not True:
        raise ValueError("演练窗口仅载入已标记为虚构的项目及审核材料。")
    project = _synthetic_identity(data.get("project_id"))
    if expected_project and project != expected_project:
        raise ValueError("审核材料属于另一虚构项目。")
    return data


def prepare_action(workspace, step, inputs, *, confirmed=False):
    """Map typed form values to existing command arguments and fresh paths."""
    workspace = _local_path(workspace, Path(workspace).absolute().resolve(), directory=True)
    if workspace == Path(workspace.anchor):
        raise ValueError("请选择一个专用演练目录。")
    _, fields = STEPS[step]
    values = {}
    for field in fields:
        raw = inputs.get(field.flag)
        if not raw:
            if field.required:
                raise ValueError(f"请填写{field.label}。")
            continue
        if field.kind == "files":
            values[field.flag] = [_local_path(entry, workspace) for entry in raw]
        elif field.kind == "file":
            values[field.flag] = _local_path(raw, workspace)
        else:
            value = raw.strip()
            if not value or len(value) > 1000 or value.startswith("--"):
                raise ValueError(f"{field.label}的内容无效。")
            if field.choices and value not in field.choices:
                raise ValueError(f"请从给定选项选择{field.label}。")
            values[field.flag] = value
    project_id = _synthetic_identity(values["project-id"]) if "project-id" in values else None
    if "project" in values:
        project_id = _synthetic_json(values["project"]).get("project_id")
    for key in ("intake", "review"):
        if key in values and (key != "review" or step != "export"):
            _synthetic_json(values[key], project_id)
    if step not in {"status", "check-children", "options", "impact", "qc"} and confirmed is not True:
        raise ValueError("请确认本次演练操作。")
    args = ["project", step]
    out = None
    if step not in {"status", "check-children"}:
        output_root = workspace / ".video-desk"
        output_root.mkdir(exist_ok=True)
        _local_path(output_root, workspace, directory=True)
        attempt = Path(mkdtemp(prefix=f"{step}-", dir=output_root))
        out = attempt / "result.json"
        args += ["--output", str(out)]
    if step == "intake":
        answers = {field.flag: values.pop(field.flag) for field in QUESTION_FIELDS}
        packet = {
            "project_id": project_id, "synthetic_only": True,
            "contains_children_planned": values.pop("contains_children_planned") == "yes",
            "decision": "confirmed", "reviewer_kind": "human", "confirmed_by": values.pop("confirmed_by"),
            "confirmed_at": datetime.now(timezone.utc).isoformat(), "six_questions": answers,
        }
        answers_path = attempt / "answers.json"
        answers_path.write_text(json.dumps(packet, ensure_ascii=False), encoding="utf-8")
        args += ["--answers", str(answers_path)]
    elif step == "export":
        args += ["--output-dir", str(attempt / "candidates")]
    elif step == "qc":
        args += ["--work-dir", str(attempt / "qc"), "--run-ffmpeg-checks"]
    elif step == "bind-delivery":
        args += ["--delivery-output", str(attempt / "delivery.json")]
    for key, value in values.items():
        if key == "measure-audio":
            if value == "yes":
                args.append("--measure-audio")
            continue
        for entry in value if isinstance(value, list) else [value]:
            args += [f"--{key}", str(entry)]
    return args, out


def run_action(workspace, step, values, confirmed):
    args, output = prepare_action(workspace, step, values, confirmed=confirmed)
    env_launcher = os.environ.get("SELF_MEDIA_MODE_B_LAUNCHER", "").strip()
    launcher = Path(env_launcher).expanduser().resolve() if env_launcher else LAUNCHER
    if launcher is not None and launcher.is_file():
        command = [sys.executable, "-B", str(launcher), "mvp", "scripts/video_revision.py", *args]
    else:
        command = [sys.executable, "-B", str(REVISION_SCRIPT), *args]
    if os.name == "nt" and WATCHDOG is not None and WATCHDOG.is_file():
        command = [sys.executable, "-B", str(WATCHDOG), "--hard-timeout", "150", "--idle-timeout", "90",
                   "--heartbeat-sec", "20", "--", *command]
    src_dir = str(PIPELINE / "src")
    pythonpath = os.environ.get("PYTHONPATH", "")
    merged_pythonpath = f"{src_dir}{os.pathsep}{pythonpath}" if pythonpath else src_dir
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": merged_pythonpath}
    completed = subprocess.run(command, cwd=workspace, capture_output=True, text=True, encoding="utf-8",
                               env=env, timeout=180, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    payload = next((json.loads(line) for line in reversed((completed.stdout + "\n" + completed.stderr).splitlines())
                    if line.startswith("{")), None)
    if completed.returncode != 0:
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if reason == "resource_pressure_pause_required":
            reason = "本机资源检查要求暂缓视频处理。已有修订仍可打开，资源释放后可以重试。"
        raise ValueError(reason or "受管工具未完成此步骤。可检查演练材料或稍后重试。")
    if output:
        payload = json.loads(output.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("受管工具没有返回可读的结果。")
    return payload, output


def latest_revision(workspace):
    """Find the last successful saved revision in this rehearsal directory."""
    store = workspace / ".video-desk"
    if not store.is_dir() or store.resolve() != store:
        return None
    files = [
        path for path in store.glob("*/result.json")
        if path.parent.name.rsplit("-", 1)[0] in REVISION_STEPS
        and path.is_file() and path.resolve() == path
    ]
    for path in sorted(files, key=lambda file: (file.stat().st_mtime_ns, file.name), reverse=True):
        try:
            revision = _synthetic_json(path)
        except (OSError, ValueError):
            continue
        if "previous_revision" in revision and "jobs" in revision:
            return path
    return None


_NEXT = {
    "shots": "核对镜头状态并登记候选", "assembly_review": "检查母版与字幕并双版导出",
    "child_shot_substitution_required": "核对儿童镜头替代", "pre_selection_qc": "先做双版质检",
    "fix_qc_or_policy_before_selection": "检查质检报告中的未通过项", "subtitle_selection": "人工对看并选择字幕版本",
    "managed_preflight_and_human_review": "进入已有交付工具预检并审片",
}


def describe_result(step, payload, output):
    lines = [STEPS[step][0] + "已完成"]
    if action := payload.get("next_action"):
        lines.append("下一步  " + _NEXT.get(action, action))
    for shot in payload.get("shots", []):
        if isinstance(shot, dict):
            lines.append(f"{shot.get('scene_id', '镜头')}  {shot.get('status') or shot.get('substitution_status', '')}")
    if layers := payload.get("recompute_layers"):
        rework = "、".join(layers["shots_to_regenerate"]) or "无"
        reusable = "、".join(layers["reusable_shots"]) or "无"
        lines.extend((f"需重做的镜头  {rework}", f"可沿用的镜头  {reusable}"))
        if layers.get("subtitle_realign_or_rebuild_required"):
            lines.append("需要重新导出字幕双版。")
    if step == "qc" and isinstance(payload.get("qc"), dict):
        qos = payload["qc"]
        lines.append("允许进入人工选版" if qos.get("selection_eligible") else "暂缓选版，请复核质检报告")
        if report := qos.get("report"):
            lines.append(str(report.get("path", "")))
    if assembly := payload.get("assembly"):
        lines.append("字幕双版回执  " + str(assembly["pair"]["path"]))
    if delivery := payload.get("delivery"):
        lines.append("已绑定人工选版，进入交付预检与审片。")
        lines.append(str(delivery["manifest"]["path"]))
    if output:
        lines.append("已保存  " + str(output))
    return "\n".join(lines)


def display(workspace):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    workspace = _local_path(workspace, Path(workspace).absolute().resolve(), directory=True)
    window = tk.Tk()
    window.title("保险视频演练台")
    window.geometry("1010x790")
    window.minsize(760, 700)
    previous = latest_revision(workspace)
    action = tk.StringVar(window, "status" if previous else "intake")
    action_label = tk.StringVar(window, STEPS[action.get()][0])
    entries = {}
    last = {"project": str(previous)} if previous else {}
    result = queue.Queue()
    confirmed = tk.BooleanVar(window)
    busy = False
    labels = {label: step for step, (label, _) in STEPS.items()}

    container = ttk.Frame(window, padding=18)
    container.pack(fill="both", expand=True)
    ttk.Label(container, text="保险视频演练台", font=("Microsoft YaHei UI", 18)).pack(anchor="w")
    ttk.Label(container, text=str(workspace)).pack(anchor="w", pady=(3, 12))
    select = ttk.Combobox(container, textvariable=action_label, values=list(labels), state="readonly", width=34)
    select.pack(anchor="w")
    fields_frame = ttk.Frame(container)
    fields_frame.pack(fill="x", pady=10)
    fields_frame.columnconfigure(1, weight=1)
    ttk.Checkbutton(container, variable=confirmed, text="确认仅对本次虚构演练材料执行").pack(anchor="w")
    submit = ttk.Button(container, text="运行当前步骤")
    submit.pack(anchor="w", pady=8)
    log = tk.Text(container, height=10, wrap="word", state="disabled")
    log.pack(fill="both", expand=True)

    def show(message):
        log.configure(state="normal")
        log.delete("1.0", "end")
        log.insert("end", message)
        log.configure(state="disabled")

    def rebuild(_event=None):
        action.set(labels[action_label.get()])
        confirmed.set(False)
        for widget in fields_frame.winfo_children():
            widget.destroy()
        entries.clear()
        for index, field in enumerate(STEPS[action.get()][1]):
            ttk.Label(fields_frame, text=field.label + (" *" if field.required else "")).grid(row=index, column=0, sticky="w")
            value = tk.StringVar(window, last.get(field.flag, ""))
            chosen = []
            if field.kind in {"choice", "switch"}:
                value.set(field.choices[0])
                choices = ttk.Combobox(fields_frame, textvariable=value, values=field.choices, state="readonly")
                choices.grid(row=index, column=1, sticky="ew", padx=10, pady=3)
            else:
                ttk.Entry(fields_frame, textvariable=value, state="readonly" if field.kind == "files" else "normal").grid(
                    row=index, column=1, sticky="ew", padx=10, pady=3)
            if field.kind in {"file", "files"}:
                def browse(field=field, value=value, chosen=chosen):
                    opts = {"parent": window, "initialdir": workspace}
                    if field.kind == "files":
                        picks = filedialog.askopenfilenames(**opts)
                        if picks:
                            chosen[:] = picks
                            value.set(" | ".join(picks))
                    else:
                        picked = filedialog.askopenfilename(**opts)
                        if picked:
                            value.set(picked)
                ttk.Button(fields_frame, text="选择文件", command=browse).grid(row=index, column=2)
            entries[field.flag] = (chosen if field.kind == "files" else value)

    def complete():
        nonlocal busy
        try:
            step, response, output, error = result.get_nowait()
        except queue.Empty:
            window.after(120, complete)
            return
        busy = False
        submit.configure(state="normal")
        select.configure(state="readonly")
        if error:
            show(error)
            return
        if output:
            target = {"intake": "intake", "options": "creative-options", "impact": "impact-preview"}.get(step, "project")
            last[target] = str(output)
            if target in entries and isinstance(entries[target], tk.StringVar):
                entries[target].set(str(output))
        show(describe_result(step, response, output))

    def execute():
        nonlocal busy
        step = action.get()
        inputs = {key: tuple(entry) if isinstance(entry, list) else entry.get() for key, entry in entries.items()}
        last.update({key: value for key, value in inputs.items() if value and isinstance(value, str)})
        approval = confirmed.get()
        busy = True
        submit.configure(state="disabled")
        select.configure(state="disabled")
        show("正在运行受管步骤…")

        def work():
            try:
                response, output = run_action(workspace, step, inputs, approval)
                result.put((step, response, output, None))
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                result.put((step, None, None, str(exc)))
        threading.Thread(target=work, daemon=True).start()
        window.after(120, complete)

    def close():
        if busy:
            messagebox.showinfo("演练任务运行中", "请等当前本机步骤完成。", parent=window)
        else:
            window.destroy()

    select.bind("<<ComboboxSelected>>", rebuild)
    submit.configure(command=execute)
    window.protocol("WM_DELETE_WINDOW", close)
    rebuild()
    window.mainloop()
