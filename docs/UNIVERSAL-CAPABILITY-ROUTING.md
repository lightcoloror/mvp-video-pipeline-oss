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
2. **Optional `model-provider-gateway` mode**:
   - Enables OS keyring key reuse across capabilities, `RC=11`
     (`AWAITING_HOST_AGENT`) handoffs, and cost-capped zero-retry HTTP
     execution for all 7 capabilities.

## Guarantees

- `candidate_only=True`, `mutates_timeline=False`, `automatic_fallback=False`.
- `strict_local=True` and `privacy_tier="sensitive"` fail closed to `local`.
- Secrets are never printed, echoed, or written to route receipts.
