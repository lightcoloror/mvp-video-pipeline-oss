# Video creation pipeline: public source edition

The existing Apache-2.0 first-party MVP package, with its original planning,
single FFmpeg outlet, subtitles, audio, visual routing, technical QA and manual
review interfaces. This is the reviewed first-party public package; media outputs remain candidates.
No second renderer, ASR system, database or router is introduced.

## Install and inspect

Use Python 3.11+ and a fresh virtual environment. Install this repository with
`python -m pip install .`. FFmpeg and ffprobe are separately supplied programs.
No models, external source checkouts, media, browser runtime or binaries are
bundled. Optional routes need their explicitly declared external dependencies.

```text
python scripts/owner_manifest_doctor.py --tool-id mvp-video-pipeline --format json
video-content-brief doctor
```

The no-write doctor separates contract/runtime readiness from actual synthetic
execution, real-media readiness and permission. A passing test or schema is not
author approval, asset rights, a real media result or permission to publish.

## Existing canonical synthetic chain

See [Using mainland China image providers for video covers](docs/cn-image-providers-quickstart.md).

```text
video-canonical-demo --brief tests/fixtures/content-video-brief-v1/upstream-canonical/content-video-brief.v1.json --schema tests/fixtures/content-video-brief-v1/upstream-canonical/content-video-brief.v1.schema.json --research-output tests/fixtures/content-video-brief-v1/upstream-canonical/research-output.v1.json --research-schema tests/fixtures/content-video-brief-v1/upstream-canonical/research-output.v1.schema.json --output-root <new-empty-output-directory>
```

This invokes the existing canonical plan/synthetic media/subtitle/QA chain.
Outputs remain candidate-only; the command is shown for deliberate local use,
not executed by installation or discovery. Existing resource preflights remain
active. Real or personal media, provider calls, TTS/voice cloning, NLE writes,
uploads and publishing require their applicable explicit authorization.

## Scope and licenses

Source-only review: first-party package, CLI scripts, schemas/policies, test code
and reviewed synthetic/template fixtures. Historical task receipts, private
runtime reports, BGM catalog/audio, customer/personal material, model weights,
fonts, third-party source and binaries are excluded. Examples containing
`completed`, `allowed`, authorization policies or measured durations are inert
templates/simulated states, not actual provider receipts, consent, measurements
or asset grants. Replace every placeholder and supply real scoped evidence.

See THIRD_PARTY_NOTICES.md and MODEL_ASSET_LICENSES.md. First-party Apache-2.0
does not relicense optional external AGPL/GPL components, unlicensed source,
model weights or media. The separately approved [local-rough-cut P1 source](https://github.com/lightcoloror/local-rough-cut/tree/fd91474e3e5368fd71aaf2bbba80785efc425adc)
is available from its own repository. MVP does not bundle the P1 implementation.

766 synthetic source tests passed with 11 optional integration skips. The installed
package passed 34 CLI help checks and generated a 45.034667-second H.264 1280×720
synthetic MP4, one SRT cue and a 42-artifact pinned archive with verified digests.
These are technical synthetic results; author review and publication are separate.
See ACCEPTANCE.md and PUBLIC-PROVENANCE.json for evidence and excluded scope.

Portable metadata refs point to codex-local-governance-oss v0.1.1; exact bundle
commit/digest and the optional native review limitation are in provenance.
This does not distribute those optional native Owners or prove their runtime.

## Universal 7-capability routing

See [docs/UNIVERSAL-CAPABILITY-ROUTING.md](docs/UNIVERSAL-CAPABILITY-ROUTING.md).
Works standalone with host-agent presets and env vars, or optionally with
[`model-provider-gateway-oss`](https://github.com/lightcoloror/model-provider-gateway-oss)
(`ec75a103dd595b7e1584c2584a4b3067476bbf8f`, AGPL-3.0-only). Sensitive inputs
default to local and accept explicit `allow_cloud_override=True` opt-in
(`strict_local=True` always forces local).


## Zero local model capabilities

These routes work without locally installed inference weights. Media execution
requires FFmpeg and ffprobe. Install any separately documented runtime required
by the route you choose.

- Build and validate briefs, edit plans, visual routes, and execution receipts
  from supplied inputs or synthetic fixtures.
- Trim, concatenate, crop, resize, and composite media from an explicit edit
  plan. Mix supplied audio and render supplied subtitles.
- Plan reframing from supplied observations or explicit subject hints, and
  render an approved crop candidate.
- Inspect media metadata, run technical QA, and package candidate artifacts for
  manual review. The canonical synthetic chain above exercises these stages with
  fixture inputs.
- Route selected evidence, audio, text, and image tasks through the universal
  gateway when a configured provider and the corresponding authorization are
  available. See [Universal 7-capability routing](docs/UNIVERSAL-CAPABILITY-ROUTING.md).

### Optional local vision components

| Component | Requires | When skipped |
| --- | --- | --- |
| RVM background matting | Pinned external source, RVM weights, and its PyTorch runtime | No background plan or processed candidate is produced. |
| MediaPipe face detection | A local face model and the MediaPipe and OpenCV runtimes | No face evidence is produced. Evidence-driven reframing can still use supplied observations. |
| SentryBlur face and plate redaction | SentryBlur, its pinned detector weights, and its ONNX runtime. Face detection uses InsightFace. | An explicitly optional redaction attempt produces no redacted output or success receipt. |

Pass `optional_local_fallback=True` in Python to skip known missing local
weights or dependencies. Use `--optional-local-fallback` for background
`build-plan` and `execute`, reframe `detect-faces`, and privacy `redact-preview`
and `redact-run`. For privacy `redact-plan` set `"optional_local_fallback": true`
in the JSON spec. Redaction is strict by default. Opt in separately at each
redaction stage that may be skipped.

Set `MVP_SKIP_OPTIONAL_LOCAL_MODELS=1` to disable RVM, MediaPipe, and explicitly
optional SentryBlur calls even when their runtimes are available. A skipped call
returns `{"status":"skipped","component":"rvm","reason":"disabled_by_environment"}`
or the corresponding component and reason. Callers should branch on `status`
before consuming a plan, evidence artifact, or receipt.

For required privacy redaction, set `fail_closed=True` in Python,
`"fail_closed": true` in the plan spec, or `--fail-closed` on preview or run.
A plan's explicit requirement is hash-bound and takes precedence over all
fallback settings. If automatic redaction is disabled or unavailable, the
required operation raises an error. Treat every skip as unredacted media. Existing
rescan, adoption, and review gates still apply to redaction candidates.

## About the Author

I’m [Bingcan (Lucas) Huang](https://tuyujia.com.cn/acan/), an insurance broker with a background in Chinese medicine who builds software with AI in his spare time.

You can also browse [my other tools](https://tuyujia.com.cn/acan/tools.html) or read [how I got here](https://tuyujia.com.cn/acan/cv/index.html).
