<!-- last_verified: 2026-11-17 -->
# genblaze-google

**Google provider adapters for [genblaze](https://github.com/backblaze-labs/genblaze) — [Veo](https://deepmind.google/technologies/veo/) text-to-video and Gemini (Nano Banana) text-to-image — with SHA-256 provenance manifests on every output.**

`genblaze-google` wraps Google's generative media models (Veo 3.1 on Vertex AI, Gemini-native image) as genblaze providers via the unified `google-genai` SDK. Works with both Gemini API keys and Google Cloud Vertex AI authentication. Compose Veo/Gemini-image calls into multi-step AI pipelines, persist outputs to [Backblaze B2](https://www.backblaze.com/cloud-storage?utm_source=github&utm_medium=referral&utm_campaign=ai_artifacts&utm_content=genblaze) or any S3-compatible store, and emit a tamper-evident provenance manifest for every run.

## Why genblaze-google

- **Veo 3 with synchronized audio** — text-to-video + native audio, wrapped in a provenance manifest.
- **Gemini-native image generation (Nano Banana)** — Google's image line since Imagen's shutdown, with full parameter tracking.
- **Two auth modes** — Gemini API (`GEMINI_API_KEY`) for image generation, Vertex AI for Veo and enterprise / GCP orgs.
- **Same SDK, any provider** — swap to Sora, Runway, Luma, Flux without rewriting pipeline logic.
- **Provenance by default** — SHA-256 hash + canonical manifest on every generation.
- **Durable storage** — plug `genblaze-s3` in for Backblaze B2 / AWS S3 / Cloudflare R2 / MinIO.

## Providers + models

| Provider class | Modality | Models |
|---|---|---|
| `VeoProvider` | video | `veo-3.1-generate-001` (with audio), `veo-3.1-fast-generate-001` — **Vertex AI only** |
| `GeminiImageProvider` | image | `gemini-nano-banana-2.1` (recommended), `gemini-3-pro-image`, `gemini-3.1-flash-image`, `gemini-3.1-flash-lite-image`, `gemini-2.5-flash-image` (retires 2027-03-15) |
| `ImagenProvider` | image | **Deprecated.** Google shut down every Imagen model on 2026-08-17; the class warns on construction and will be removed in the next minor release. |

Each is registered via entry points (`google-veo`, `google-gemini-image`, `google-imagen`).

> **Upstream shutdowns:** Google shut down every Veo model on the Gemini API
> (veo-2.0/3.0 on 2026-06-30, the veo-3.1 previews on 2026-10-22). `VeoProvider`
> needs Vertex AI auth and emits a `FutureWarning` when built with an API key.
> Google's Gemini API replacement is `gemini-omni-1.2-flash`.

## Install

```bash
pip install genblaze-google
```

## Quickstart — Veo 3.1 text-to-video (with audio, Vertex AI)

```bash
gcloud auth application-default login
```

```python
from genblaze_core import Modality, Pipeline
from genblaze_google import VeoProvider

run, manifest = (
    Pipeline("veo-demo")
    .step(VeoProvider(project="my-gcp-project", location="us-central1"),
          model="veo-3.1-generate-001",
          prompt="A time-lapse of a coral reef coming to life, colorful fish "
                 "swimming through vibrant coral, natural ocean lighting",
          modality=Modality.VIDEO,
          aspect_ratio="16:9", duration_seconds="8", resolution="720p",
          enhance_prompt=True)
    .run(timeout=600)
)
print(run.steps[0].assets[0].url, manifest.canonical_hash)
```

Setting `GOOGLE_GENAI_USE_VERTEXAI=true` with `GOOGLE_CLOUD_PROJECT` also
selects Vertex AI without passing `project`.

Vertex returns the video bytes inline, and `fetch_output()` writes them to a
local `file://` asset, so `ObjectStorageSink` can upload it to B2 without
Google credentials in the sink. Pass `output_dir` to control where those files
land (default: system temp).

## Quickstart — Gemini-native image generation (Nano Banana)

```python
from genblaze_google import GeminiImageProvider

run, manifest = (
    Pipeline("gemini-image-demo")
    .step(GeminiImageProvider(output_dir="output/images"),
          model="gemini-nano-banana-2.1",
          prompt="A photorealistic aerial view of a coral reef teeming with tropical fish",
          modality=Modality.IMAGE)
    .run(timeout=120)
)
```

## Persist to Backblaze B2

```python
from genblaze_core import KeyStrategy, ObjectStorageSink
from genblaze_s3 import S3StorageBackend

storage = ObjectStorageSink(
    S3StorageBackend.for_backblaze("my-bucket"),
    key_strategy=KeyStrategy.HIERARCHICAL,
)
# pass sink=storage to .run(…) to push assets + manifest to B2
```

[Backblaze B2](https://www.backblaze.com/cloud-storage?utm_source=github&utm_medium=referral&utm_campaign=ai_artifacts&utm_content=genblaze) is the recommended default sink for genblaze — cost-efficient, S3-compatible, with Object Lock for tamper-evident manifests.

## Credentials

| Auth mode | Env var / config |
|---|---|
| Gemini API (quickest) | `GEMINI_API_KEY` — https://aistudio.google.com/apikey |
| Vertex AI (required for Veo) | `VeoProvider(project=..., location=...)` + `gcloud auth application-default login` |

## Documentation

- **Main repo**: https://github.com/backblaze-labs/genblaze
- **Examples**: [`veo_video_pipeline.py`](https://github.com/backblaze-labs/genblaze/blob/main/examples/veo_video_pipeline.py) · [`gemini_image_pipeline.py`](https://github.com/backblaze-labs/genblaze/blob/main/examples/gemini_image_pipeline.py)

## Related packages

- [`genblaze-core`](https://pypi.org/project/genblaze-core/) — the pipeline SDK
- [`genblaze-s3`](https://pypi.org/project/genblaze-s3/) — durable storage on Backblaze B2 and other S3-compatible backends

## License

MIT
