#!/usr/bin/env python3
"""Example: Google Gemini-native image generation pipeline (Nano Banana).

Generates an image with full provenance.

Models:
    - gemini-nano-banana-2.1: Google's recommended default
    - gemini-3-pro-image: Highest quality
    - gemini-3.1-flash-image / gemini-3.1-flash-lite-image: Faster, lower cost

Google shut down every Imagen model on 2026-08-17; this provider replaces
ImagenProvider.

Usage:
    export GEMINI_API_KEY=...
    python examples/gemini_image_pipeline.py
"""

from genblaze_core import Modality, Pipeline


def main() -> None:
    from genblaze_google import GeminiImageProvider

    provider = GeminiImageProvider(output_dir="output/images")

    run, manifest = (
        Pipeline("gemini-image-demo", project_id="examples")
        .step(
            provider,
            model="gemini-nano-banana-2.1",
            prompt="A photorealistic aerial view of a coral reef teeming with tropical fish",
            modality=Modality.IMAGE,
        )
        .run(timeout=120, max_retries=1)
    )

    print(f"Run ID:    {run.run_id}")
    print(f"Status:    {run.steps[0].status}")
    print(f"Hash:      {manifest.canonical_hash}")
    print(f"Verified:  {manifest.verify()}")

    if run.steps[0].assets:
        print(f"Image:     {run.steps[0].assets[0].url}")


if __name__ == "__main__":
    main()
