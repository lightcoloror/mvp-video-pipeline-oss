# 用国内生图工具制作视频封面素材

MVP Video Pipeline v0.8.1 可离线规划标题封面和渲染纯排字候选。生图在仓外完成，无需配置海外模型。

| 路线 | 在仓外准备母版 |
| --- | --- |
| 豆包 Seedream | 在火山方舟用 Seedream 生成无字母版。有参考图时选账号中支持图像输入的模型。 |
| 阿里百炼通义万相 / Qwen-Image | 用百炼的图像模型生成留白底图，导出原始尺寸 PNG。 |
| 通用 OpenAI-compatible 或 ComfyUI | 用硅基流动、ModelScope、合规中转或本地 ComfyUI 工作流生成。按服务支持的协议和模型处理参考图。 |
| 即梦、豆包、可灵、通义万相网页端 | 手工下载平面 PNG。有对齐的背景和透明前景时可同时保留。此路径无需调用 API，网页端额度视账号而定。 |

## 标题规划与本地 Still

准备已有的内容视频项目计划和封面规格。规格可从 [示例](../examples/title-cover/title-cover-spec.json) 起步。在候选中填写 `cover_hypothesis.overlay_text`，在 `profile_ids` 指定横竖版规格。生成底图可与候选 ID 一起保存在本地素材清单中，记录来源与 SHA-256。

```text
video-title-cover build --project-plan run/project-plan.json --spec run/title-cover-spec.json --output run/title-cover-plan.json
video-title-cover validate --plan run/title-cover-plan.json
```

将规划文件绑定到已有 Remotion handoff spec 的 `title_cover_plan_path`，由 `build` 生成 handoff。以下使用已经准备的 packaging plan、Remotion Skills、锁定的本地 runtime、浏览器和项目依赖。许可证参数按项目实际许可选择，示例用于评估。

```text
video-remotion-skill build --skills-root path/to/skills --packaging-plan run/packaging-plan.json --spec run/remotion-handoff-spec.json --output run/remotion-handoff.json
video-remotion-skill materialize --handoff run/remotion-handoff.json --runtime-source path/to/runtime --project-dir run/remotion-project --license-basis evaluation
video-remotion-skill run-covers --manifest run/remotion-project/remotion-project-manifest.json --runtime-source path/to/runtime --browser path/to/browser
```

v0.8.1 的 Still 只注册并渲染 `cover_source.source_kind: typography_only` 候选，该候选不接收 `cover_source.path`。其输出可供确认文案、层级和字号。把该排版复用到本地编辑器，对外部 PNG 做最终合成并导出 PNG。完整工作台可承接分层和多比例交付。公开版 `run-covers` 的输入契约没有外部 PNG 背景合成入口。

1. **无字底图。** 避免模型生成文字、Logo 和边框，构图留足安全文字区。
2. **本地无损排字。** 在最终画布渲染中文，标题保持可编辑到导出前，成品保存为 PNG。
3. **单母版四比例。** 从同一底图派生 `3:4`、`9:16`、`16:9`、`4:3`，按比例裁切或延展空白并重新排版。用小尺寸预览检查脸、标题和平台遮挡。

文档记录 · 2026-12-16 17:59:01 · Codex（GPT-6.2 Sol）
