# Universal 7-Capability Routing (Host-Agent-First + Single-Key Reuse)

`video_creation_pipeline.universal_gateway_bridge` adds opt-in 7-capability
routing (`text`, `vision`, `asr`, `ocr`, `tts`, `embedding`, `image_gen`)
without altering existing v1 `gateway_consumer.py` contracts.

## Two Operating Modes

1. **Standalone (default, zero extra package required)**:
   - Supports 6 host presets: `antigravity`, `codex`, `claude_code`, `cursor`,
     `headless_online`, and `strict_local`.
   - Reads single-provider environment variables (`OPENAI_API_KEY`,
     `GEMINI_API_KEY`, `DASHSCOPE_API_KEY`, `ARK_API_KEY`,
     `SILICONFLOW_API_KEY`, `MINIMAX_API_KEY`, `GROQ_API_KEY`,
     `MISTRAL_API_KEY`, `ASSEMBLYAI_API_KEY`).
2. **Optional [`model-provider-gateway-oss`](https://github.com/lightcoloror/model-provider-gateway-oss) mode (`ec75a103dd595b7e1584c2584a4b3067476bbf8f`)**:
   - Enables OS keyring key reuse across capabilities, `RC=11`
     (`AWAITING_HOST_AGENT`) handoffs, local Web console (`model-provider-gateway ui`),
     and cost-capped zero-retry HTTP execution for all 7 capabilities.

## Guarantees

- `candidate_only=True`, `mutates_timeline=False`, `automatic_fallback=False`.
- `privacy_tier="sensitive"` defaults to `local`; pass `allow_cloud_override=True`
  (with `strict_local=False`, plus `authorized=True` and positive `max_cost_usd`
  for `online_api`) to explicitly opt in to cloud routing. `strict_local=True`
  always forces `local`.
- Secrets are never printed, echoed, or written to route receipts.
