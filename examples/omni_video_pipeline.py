#!/usr/bin/env python3
"""Example: Gemini Omni text-to-video pipeline (Gemini API).

Generates a video with native audio and captures full provenance in a manifest.

Models:
    - gemini-omni-1.2-flash: 3-15 s clips, 360p to 4k, native audio

Omni replaces Veo on the Gemini API, where Google shut Veo down. For Veo,
use VeoProvider(project=...) on Vertex AI.

Usage:
    export GEMINI_API_KEY=...
    python examples/omni_video_pipeline.py
"""

from genblaze_core import Modality, Pipeline


def main() -> None:
    from genblaze_google import GeminiOmniVideoProvider

    provider = GeminiOmniVideoProvider(output_dir="output/video")

    run, manifest = (
        Pipeline("omni-demo", project_id="examples")
        .step(
            provider,
            model="gemini-omni-1.2-flash",
            prompt=(
                "A time-lapse of a coral reef coming to life, with colorful fish "
                "swimming through vibrant coral formations, natural ocean lighting"
            ),
            modality=Modality.VIDEO,
            aspect_ratio="16:9",
            duration=8,
            resolution="720p",
        )
        .run(timeout=900, max_retries=1)
    )

    print(f"Run ID:    {run.run_id}")
    print(f"Status:    {run.steps[0].status}")
    print(f"Hash:      {manifest.canonical_hash}")
    print(f"Verified:  {manifest.verify()}")

    if run.steps[0].assets:
        print(f"Video:     {run.steps[0].assets[0].url}")


if __name__ == "__main__":
    main()
