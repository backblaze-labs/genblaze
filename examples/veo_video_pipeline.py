#!/usr/bin/env python3
"""Example: Google Veo video generation pipeline.

Generates a video using Google Veo on Vertex AI and captures full provenance
in a manifest.

Models (Vertex AI GA):
    - veo-3.1-generate-001: Generates video with synchronized audio
    - veo-3.1-fast-generate-001: Faster variant

Veo is served only on Vertex AI. Google shut down every Veo model on the
Gemini API (veo-2.0/3.0 on 2026-06-30, the veo-3.1 previews on 2026-10-22).

Usage:
    gcloud auth application-default login
    export GOOGLE_CLOUD_PROJECT=your-gcp-project
    python examples/veo_video_pipeline.py
"""

import os
import sys

from genblaze_core import Modality, Pipeline


def main() -> None:
    from genblaze_google import VeoProvider

    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        sys.exit("Set GOOGLE_CLOUD_PROJECT to your GCP project ID (Veo runs on Vertex AI only).")

    provider = VeoProvider(project=project, location="us-central1")

    # Generate an 8-second video at 720p, 16:9
    run, manifest = (
        Pipeline("veo-demo", project_id="examples")
        .step(
            provider,
            model="veo-3.1-generate-001",
            prompt=(
                "A time-lapse of a coral reef coming to life, with colorful fish "
                "swimming through vibrant coral formations, natural ocean lighting"
            ),
            modality=Modality.VIDEO,
            aspect_ratio="16:9",
            duration_seconds=8,
            resolution="720p",
            enhance_prompt=True,
        )
        .run(timeout=600, max_retries=1)
    )

    print(f"Run ID:    {run.run_id}")
    print(f"Status:    {run.steps[0].status}")
    print(f"Hash:      {manifest.canonical_hash}")
    print(f"Verified:  {manifest.verify()}")

    if run.steps[0].assets:
        print(f"Video:     {run.steps[0].assets[0].url}")


if __name__ == "__main__":
    main()
