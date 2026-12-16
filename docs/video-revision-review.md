# 视频返工与字幕候选交付

从仓库脚本入口调用视频工作流。

```powershell
python scripts/video_revision.py --help
```

## 对比分镜

用 `snapshot` 将 `--script` 和每个 `--shot`（已有 shot-generation-unit JSON）写成一份工作版本。可重复传 `--reference 场景ID=本地参考文件` 和每镜一个 `--candidate 场景ID=本地候选文件`，用 `--output` 指定新 JSON。给原版、新版分别保留快照与源文件。随后执行 `compare --before 原版.json --after 新版.json`。状态分别标明需要返工、可复用候选、缺候选、新增和移除。剧本或镜头顺序改变时，按版复核总装和台词。

`status --board 工作版本.json` 复核剧本与参考资料哈希，按镜头显示参考资产、已有候选和缺失项。从这个入口可以查看剧本、定妆参考和逐镜候选，变更时沿用 `compare`，完成总装与字幕检查后用 `export-pair`。

## 从故事和分镜续办同一个项目

在单独的虚构项目目录中，可从一个本机窗口做创作六问、故事和定妆文件核对、镜头处理、修改影响、字幕双版质检和人工作出的选版绑定。已有看板、复核单及素材仍使用同一套受管工具校验。窗口将本次输出存到所选目录的 `.video-desk`，并为每次操作保留独立修订。开立、调整、导出和选版等操作需要在窗口逐次确认。

```powershell
python scripts/video_revision.py project desk --workspace <虚构项目目录>
```

用于本机演练的项目编号以 `SYN-` 开头，项目和创作审核材料声明 `synthetic_only: true`。请将同一项目所需文件集中在此目录下。窗口中的表达检查可选独立虚构规则，最终视频与字幕仍由作者复看。

以下操作均接在 `python scripts/video_revision.py` 后面。已有编辑任务可用原来的 `video-creative-contracts build-shot-unit` 产出分镜单；`snapshot` 把已确认的剧本和各镜引用的本地人物、道具、场景参考锁定到看板。

| 日常操作 | 项目步骤 |
|---|---|
| 确认故事、剧本和定妆 | `project start --project-id ID --board board.json --story story.md --review plan-review.json --output v1.json` |
| 查看哪一镜缺素材、失败、跳过、返工或可进入审核 | `project status --project v1.json` |
| 保留失败和重试原因 | `project record --project v1.json --scene SCENE --event failed --reason "素材无有效画面" --output v2.json`，之后从 `v2.json` 使用 `--event retry`。同一入口的 `skip` 记录有理由的跳过，`rework` 重新打开已收件的镜头。 |
| 附上当镜本地候选 | `project record --project v3.json --scene SCENE --event candidate --candidate shot.mp4 --output v4.json` |
| 替换改稿后的分镜 | `project revise --project v4.json --board new-board.json --story story.md --review plan-review-v2.json --output v5.json`。复核新版后，只将变化镜头列为待返工；其余候选及处理记录继续沿用。 |
| 预览修改影响范围 | `project impact --project v5.json [--feedback feedback.json] [--board new-board.json --story story.md] [--reviewed-srt new.srt] --output impact.json`。区分仅需本地重算字幕/配乐/混音与需要重做特定镜头，不修改项目记录。 |
| 核对总装和字幕，导出两版 | `project export --project v5.json --clean-master master.mp4 --reviewed-srt reviewed.srt --review assembly-review.json --output-dir pair --output v6.json` |
| 保险视频选版前综合质检 | `project qc --project v6.json --work-dir qc-run --output v7.json [--run-ffmpeg-checks] [--music-timing-qa ...] [--insurance-policy ...]`。同时核对双版与音画时长、字幕越界与重叠、可读性、画面异常、响度、配乐和保险表达。规则过期或存在阻断项时须重新复核。 |
| 把作者选版送入正式交付预检 | `project bind-delivery --project v7.json --variant with_subtitles --author-source author-message.json --delivery-input delivery.json --delivery-output selected.json --output v8.json`。保险项目须先完成当前版本的质检，再绑定作者选择，保留人工审片。 |

分镜复核 JSON 用 `schema: "video_creation_pipeline.shot_plan_review.v1"`。填 `project_id`、看板的 `board_sha256`（看板内 `sha256`）、故事文件的 `story_sha256`、`decision: "confirmed"`、`reviewer_kind: "human"` 和 `synthetic_only`。在 `look_review` 中为每个场景 ID 写一条参考审核说明；抽象镜头可以注明为何无需人物或定妆参考。

制作保险视频时，在已核分镜计划中填 `"qc_profile": "insurance"`。历史通用视频沿用其原有选版入口。对已有项目主动运行 `project qc` 后，该版本和后续修订也启用保险质检。字幕是否落在口播成片时长内与每个字词是否对齐分别记录；缺少逐词测量时，质检摘要列为待测。

总装复核 JSON 用 `schema: "video_creation_pipeline.shot_assembly_review.v1"`。填 `project_id`、当前项目记录的 `revision_sha256`（记录内 `sha256`）、按看板顺序实际纳入的 `included_shots`、`master_sha256`、`srt_sha256`、`decision: "confirmed"`、`reviewer_kind: "human"`。总装仍使用现有工具完成，项目记录验证复核了哪一版材料，内容是否与各镜实际对应由复核人确认。

每步写入新记录并引用上一版。原文件丢失时，`status` 会报缺失，可对该镜提交 `rework` 后重新收件。本入口接收已有素材或候选文件，分镜待办只记录本地状态。字幕选版需要含 `subtitle-variant-bind` 的 Mode B 版本。隔离演练用 `--mode-b-state-root`、`--mode-b-releases-root` 和 `--require-release` 指定已验证的候选。选版使用现有作者原话记录与项目回执，成片照常走正式预检和人工审核。

## 先过保险创作六问，再选/重选故事与定妆，最后做儿童镜头替代核验

1. **保险创作六问（`project intake`）：** 准备包含 `target_audience`、`core_pain_point`、`coverage_and_fact_scope`、`narrative_hook_and_story_angle`、`visual_persona_and_safety_bounds`、`cta_and_compliance_boundary`、布尔值 `contains_children_planned` / `synthetic_only` 及人工确认字段的 JSON，执行 `project intake --project-id ID --answers intake-answers.json --output intake.json`。缺项、占位符或未明确人工确认直接阻断，可选接 `--insurance-policy` 复扫文案；不调用外部生成。
2. **选项锁定与首轮确认（`project options` / `start`）：** 需求简报、经现有流程核对的剧本、备选故事和视觉参考都用现有本地文件。运行 `project options --project-id ID --brief brief.md --script script.md --story-option story-a.md --story-option story-b.md --look-option look-a.png --look-option look-b.png [--intake intake.json] --output options.json`。再用 `video-creative-contracts approve --target storyboard --artifact options.json` 记录作者确认，并经 `project start --creative-options options.json --creative-approval approval.json [--intake intake.json]` 接入项目。
3. **重选故事或定妆（`project reselect`）：** 若需切换故事或更换某些镜头的定妆参考，签发新的 `approval-v2.json` 后运行 `project reselect --project v1.json --creative-approval approval-v2.json [--creative-options new-options.json] [--review new-plan-review.json] --output v2.json`（改选前可用 `project impact` 预览范围）。只换某镜定妆时，仅该镜标为 `needs_rework` 并清掉旧任务，其余未改镜保留候选；若更换故事，已出候选与旧任务需重核。
4. **包含儿童的镜头检查与文本/非人物替代（`check-children` / `substitute-child`）：** 运行 `project check-children --project v2.json` 只读排查含儿童/未成年人描写或引用的镜头。若命中，必须运行 `project substitute-child --project v2.json --scene SCENE --human-check child-review.json [--mode text_only|non_person] [--replacement-prompt "..."] [--replacement-look prop-look.png] --output v3.json`，明确记录人工检查与去人物/纯文字替代方案（替代文案与参考不得再含儿童或人物肖像），随后才允许 `project prepare-shot` 和 `project export`。若后续修改镜头、故事、定妆或六问，旧人工检查自动失效，须重新核验。
5. **交接逐镜任务与本地回件（`prepare-shot` / `import-shot`）：** `project prepare-shot --project v3.json --scene SCENE --approval shot-approval.json --capability-preflight capability.json --work-dir task-SCENE --output v4.json` 复用现有逐镜任务合同和分镜确认；对已替代的儿童镜头写入去人物/纯文字提示词并清除原人物参考，仍保持 `external_execution_submitted: false`、不调用生成。真实外部提交、账户权限、素材传输及付费取回仍走各自的授权入口。
6. `project import-shot --project v4.json --scene SCENE --receipt returned.json --output v5.json` 核对原任务 ID、任务哈希及镜头版本，再本地探测分辨率和时长。合成演练回执带 `synthetic_only: true`。回件只进入候选审核，失败/取消保留回执与原因，随后显式重试。改版后尚未完成的旧任务回包不会自动并入；已收件且未变化的镜头继续保留。通过此入口只验证本地回件与任务相符，**外部服务身份尚未验证**。

## 导出一对字幕候选

```powershell
python scripts/video_revision.py export-pair --clean-master master.mp4 --reviewed-srt reviewed.srt --output-dir candidate-v1
```

输入为同版、已经核对过时间轴的无烧录字幕 MP4 和 SRT。输出目录须为新目录。有字版只重编码画面，无字版复制画面和音轨，渲染走现有 FFmpeg 出口。两版的轨道、尺寸与时长通过检查后生成 `variants.json`，其中包含候选和渲染回执的哈希引用。出现故障时以缺少此清单识别未通过的目录，修正原因后使用新的目录。发布仍从现有 `video-delivery` 检查和人工审片进入。
