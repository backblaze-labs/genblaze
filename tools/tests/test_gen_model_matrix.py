"""Tests for tools/gen_model_matrix.py.

Uses an in-test provider so the rendered rows don't depend on which
connectors happen to be installed.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

from genblaze_core.models.enums import Modality
from genblaze_core.providers.base import BaseProvider
from genblaze_core.providers.family import ModelFamily
from genblaze_core.providers.model_registry import ModelRegistry
from genblaze_core.providers.spec import ModelSpec

# The tools/ dir is not on sys.path by default.
_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import gen_model_matrix as gmm  # noqa: E402

_FAMILY = ModelFamily(
    name="fake-family",
    pattern=re.compile(r"^fam-"),
    spec_template=ModelSpec(
        model_id="*",
        modality=Modality.VIDEO,
        param_allowlist=frozenset({"duration", "seed"}),
    ),
    description="Fake family for matrix tests.",
    example_slugs=("fam-1", "fam-2"),
)


class _FakeProvider(BaseProvider):
    name = "fake"

    def __init__(self, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)

    @classmethod
    def create_registry(cls) -> ModelRegistry:
        registry = ModelRegistry(provider_families=(_FAMILY,))
        registry.register(ModelSpec(model_id="pinned-1", modality=Modality.IMAGE))
        return registry

    def submit(self, step, config=None) -> Any:  # pragma: no cover - never called
        raise NotImplementedError

    def poll(self, prediction_id, config=None) -> bool:  # pragma: no cover
        raise NotImplementedError

    def fetch_output(self, prediction_id, step):  # pragma: no cover
        raise NotImplementedError


def _model_rows(block: str) -> list[str]:
    return [line for line in block.splitlines() if line.startswith("| `")]


def test_render_provider_lists_family_examples_and_registered_specs() -> None:
    # Most connectors ship family-only registries; those slugs must render
    # alongside any user-registered specs, in sorted order.
    rows = _model_rows(gmm._render_provider("fake", _FakeProvider))

    assert [row.split("|")[1].strip() for row in rows] == ["`fam-1`", "`fam-2`", "`pinned-1`"]
    assert rows[0].startswith("| `fam-1` | video |")
    assert "duration, seed" in rows[0]
    assert rows[2].startswith("| `pinned-1` | image |")


def test_main_reports_out_path_outside_repo(tmp_path: Path, monkeypatch: Any) -> None:
    # --out outside the repo used to crash on Path.relative_to after writing.
    monkeypatch.setattr(gmm, "render_full_matrix", lambda: "# matrix\n")
    out = tmp_path / "matrix.md"

    assert gmm.main(["--out", str(out)]) == 0
    assert out.read_text() == "# matrix\n"


class _PassThroughProvider(_FakeProvider):
    name = "pass-through"

    @classmethod
    def create_registry(cls) -> ModelRegistry:
        return ModelRegistry()


def test_render_provider_without_catalog_emits_note_not_empty_table() -> None:
    block = gmm._render_provider("pass-through", _PassThroughProvider)

    assert "| Model |" not in block
    assert "passed through" in block


def test_check_passes_when_matrix_is_current(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(gmm, "render_full_matrix", lambda: "# matrix\n")
    out = tmp_path / "matrix.md"
    out.write_text("# matrix\n")

    assert gmm.main(["--check", "--out", str(out)]) == 0


def test_check_reports_drift_without_writing(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setattr(gmm, "render_full_matrix", lambda: "# matrix\n")
    out = tmp_path / "matrix.md"
    out.write_text("# stale\n")

    assert gmm.main(["--check", "--out", str(out)]) == 1
    assert out.read_text() == "# stale\n"
    assert f"STALE: {out.resolve()}" in capsys.readouterr().err
