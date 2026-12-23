# genblaze-wanyou

WanYou ([`lxmone.xyz`](https://lxmone.xyz/docs)) image and video generation
adapter for [genblaze](https://github.com/backblaze-labs/genblaze). The
connector is strictly opt-in and supports both OpenAI-compatible image
generation/editing and asynchronous video generation with live catalog
discovery.

## Install

```bash
pip install genblaze-wanyou
export WANYOU_API_KEY="..."
```

## Usage

```python
from genblaze_core import Modality, Pipeline
from genblaze_wanyou import WanYouProvider

run, manifest = (
    Pipeline("wanyou-video")
    .step(
        WanYouProvider(),
        model="seedance-2.5-flash",
        prompt="Slow dolly shot across a sunlit coastal lighthouse at golden hour",
        modality=Modality.VIDEO,
        duration=6,
        resolution="720p",
        aspect_ratio="16:9",
    )
    .run(timeout=300)
)
print(run.steps[0].assets[0].url, manifest.canonical_hash)
```

Use `Modality.IMAGE` with models such as `gpt-image-2.6-flare` or
`seedream-5.5`. Passing chained `step.inputs` or `images` automatically routes
image steps to `POST /v1/images/edits` and video steps with `reference_images`
to `POST /v1/videos` (or `POST /v1/videos/generations` for `-hc` /
`minimax-h3-b` / `minimax-h3-c` models).

## Reliability & Discovery

- **Single-attempt submission**: `POST` submission is never retried
  automatically because an ambiguous transport failure may still represent a
  billable job. Status `GET /v1/videos/{id}` polls use bounded retries with
  backoff for transient network errors, and `unverified` outcomes fail cleanly
  without resubmitting.
- **Native catalog discovery**: `WanYouProvider` implements
  `DiscoverySupport.NATIVE` backed by the public
  `GET https://lxmone.xyz/api/v1/docs/model-catalog` endpoint.

Current live model IDs and endpoint documentation are available at the
[WanYou API docs](https://lxmone.xyz/docs).

## License

MIT
