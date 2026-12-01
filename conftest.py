"""Repo-root pytest hooks.

Bare ``pytest`` from the repo root collects genblaze-core only (root
``testpaths``). Every connector ships its own top-level ``tests`` package and
pytest config, so they cannot share one session; ``make test`` runs each
package in turn. This hook states that scope in the run summary, so a green
root run is not mistaken for the full suite.

Package runs (``cd libs/<pkg> && pytest``) never load this file: their own
pyproject sets the rootdir.
"""

from __future__ import annotations

import pytest

ROOT_SCOPE_NOTICE = (
    "Root pytest scope: genblaze-core only; "
    "run `make test` for every package (connectors, CLI, meta, tools)"
)


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    # Only when paths came from root testpaths, not from explicit CLI paths.
    # args_source is pytest>=7.4; older pytest (floor is 7.0) prints nothing.
    args_source = getattr(pytest.Config, "ArgsSource", None)
    if args_source is not None and getattr(config, "args_source", None) is args_source.TESTPATHS:
        terminalreporter.write_sep("=", ROOT_SCOPE_NOTICE, yellow=True, bold=True)
