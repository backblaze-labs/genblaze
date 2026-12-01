"""Package-list parity: every hand-maintained list of publishable Python packages
must match ``prepare_release.discover_packages``.

Lists hardcoded today:

* ``.github/workflows/release.yml``: the publish jobs (core, cli, meta, and
  the ``publish-connectors`` matrix). A package missing here is never
  published.
* ``tools/check_pin_parity.PACKAGES``: a package missing here skips the
  drift guard.
* The Makefile ``install-dev`` and ``test`` targets: a package missing here
  is never tested locally. ``make test`` is the full suite because bare root
  ``pytest`` collects core only (see the root ``conftest.py``).

Lists are compared by repo-relative directory (``libs/core``,
``libs/connectors/fal``, ...), the key both lists use.
"""

from __future__ import annotations

import copy
import importlib.util
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import yaml

_TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import check_pin_parity  # noqa: E402
import prepare_release  # noqa: E402

_REPO_ROOT = _TOOLS_DIR.parent
_RELEASE_YML = _REPO_ROOT / ".github/workflows/release.yml"
_MAKEFILE = _REPO_ROOT / "Makefile"
_PYPI_PUBLISH_ACTION = "pypa/gh-action-pypi-publish@"
_MATRIX_REF = re.compile(r"\$\{\{\s*matrix\.(\w+)\s*\}\}")


def _discovered_dirs() -> set[str]:
    packages = prepare_release.discover_packages(_REPO_ROOT).values()
    return {p.rel_dir for p in packages if p.kind == "pyproject"}


def _load_release_workflow() -> dict:
    return yaml.safe_load(_RELEASE_YML.read_text(encoding="utf-8"))


def published_dirs(workflow: dict) -> set[str]:
    """Package dirs uploaded by every PyPI publish step in ``workflow``.

    Reads each ``pypa/gh-action-pypi-publish`` step's ``packages-dir`` (e.g.
    ``libs/core/dist/``) and expands a ``${{ matrix.<key> }}`` reference
    against that job's matrix, so this follows what actually uploads rather
    than job names.
    """
    dirs: set[str] = set()
    for job in workflow["jobs"].values():
        matrix = job.get("strategy", {}).get("matrix", {})
        for step in job.get("steps", []):
            if not step.get("uses", "").startswith(_PYPI_PUBLISH_ACTION):
                continue
            pkg_dir = step["with"]["packages-dir"].rstrip("/").removesuffix("/dist")
            ref = _MATRIX_REF.search(pkg_dir)
            if ref is None:
                dirs.add(pkg_dir)
                continue
            for value in matrix[ref.group(1)]:
                dirs.add(_MATRIX_REF.sub(str(value), pkg_dir))
    return dirs


def makefile_target_dirs(makefile: str, target: str, dir_pattern: str) -> set[str]:
    """Package dirs named in ``target``'s recipe, one capture of ``dir_pattern``
    per line (e.g. ``cd (\\S+) &&`` for ``test``)."""
    recipe = re.search(rf"^{re.escape(target)}:.*\n((?:\t.*\n)*)", makefile, re.MULTILINE)
    assert recipe is not None, f"Makefile has no `{target}` target"
    line_re = re.compile(dir_pattern)
    return {m.group(1) for line in recipe.group(1).splitlines() if (m := line_re.search(line))}


def make_test_dirs(makefile: str) -> set[str]:
    return makefile_target_dirs(makefile, "test", r"cd (\S+) && pytest")


def make_install_dev_dirs(makefile: str) -> set[str]:
    return makefile_target_dirs(makefile, "install-dev", r'pip install -e "([^"\[]+)\[dev\]"')


def mismatch_report(
    list_name: str, listed: set[str], fix_hint: str, exempt: Mapping[str, str] | None = None
) -> str | None:
    """Describe how ``listed`` differs from discovered packages, or None if equal.

    ``exempt`` maps a package dir to the reason it must stay off this list;
    listing it anyway is reported too.
    """
    exempt = exempt or {}
    discovered = _discovered_dirs()
    missing = sorted(discovered - listed - exempt.keys())
    extra = sorted(listed - discovered)
    listed_exempt = sorted(listed & exempt.keys())
    if not missing and not extra and not listed_exempt:
        return None
    lines = [f"{list_name} is out of sync with the packages on disk."]
    if missing:
        lines.append(f"  Missing from {list_name}: {', '.join(missing)}")
        lines.append(f"  Fix: {fix_hint}")
    if extra:
        lines.append(f"  Listed in {list_name} but no pyproject.toml found: {', '.join(extra)}")
    for pkg in listed_exempt:
        lines.append(f"  Listed in {list_name} but exempt: {pkg} ({exempt[pkg]})")
    return "\n".join(lines)


_RELEASE_HINT = (
    "add each libs/connectors/<name> as `- <name>` under "
    "jobs.publish-connectors.strategy.matrix.connector in .github/workflows/release.yml "
    "(core, cli and meta have their own publish-* jobs)."
)
_PIN_PARITY_HINT = "add the directory to PACKAGES in tools/check_pin_parity.py."
_MAKE_TEST_HINT = "add `cd <dir> && pytest -v` to the Makefile `test` target."
_MAKE_INSTALL_DEV_HINT = 'add `pip install -e "<dir>[dev]"` to the Makefile `install-dev` target.'
# Packages `install-dev` must not install. CI's deptry job runs `install-dev`,
# so an uninstallable dependency here breaks CI as well as contributor setups.
# Their tests stub the SDK and still run in `make test` from source.
_INSTALL_DEV_EXEMPT = {"libs/connectors/hume": "upstream SDK fully yanked on PyPI"}


# ---------------------------------------------------------------------------
# Parity against the real lists
# ---------------------------------------------------------------------------


def test_release_workflow_publishes_every_discovered_package():
    report = mismatch_report(
        "release.yml publish jobs", published_dirs(_load_release_workflow()), _RELEASE_HINT
    )
    assert report is None, report


def test_pin_parity_checks_every_discovered_package():
    report = mismatch_report(
        "check_pin_parity.PACKAGES", set(check_pin_parity.PACKAGES), _PIN_PARITY_HINT
    )
    assert report is None, report


def test_make_test_runs_every_discovered_package():
    report = mismatch_report(
        "Makefile `test`", make_test_dirs(_MAKEFILE.read_text()), _MAKE_TEST_HINT
    )
    assert report is None, report


def test_make_install_dev_installs_every_discovered_package():
    report = mismatch_report(
        "Makefile `install-dev`",
        make_install_dev_dirs(_MAKEFILE.read_text()),
        _MAKE_INSTALL_DEV_HINT,
        _INSTALL_DEV_EXEMPT,
    )
    assert report is None, report


# ---------------------------------------------------------------------------
# Root pytest scope (#32): bare `pytest` at the root is core-only, and says so
# ---------------------------------------------------------------------------


def _root_pytest_collect(*args: str) -> subprocess.CompletedProcess[str]:
    # Callers point testpaths at tools/tests/fixtures (data files, no test
    # modules) so the run is fast and doesn't import any package, while args
    # still come from testpaths. PYTEST_ADDOPTS is cleared so the caller's
    # own options can't leak in.
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTEST_ADDOPTS": ""},
        capture_output=True,
        text=True,
        check=False,
    )


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def _load_root_conftest():
    # Loaded by path: `conftest` as a module name is ambiguous in this repo.
    spec = importlib.util.spec_from_file_location("_root_conftest", _REPO_ROOT / "conftest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_root_testpaths_is_core_only():
    config = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    # Widening this needs per-package rootdirs (see #66), not a longer list.
    assert config["tool"]["pytest"]["ini_options"]["testpaths"] == ["libs/core/tests"]


_SCOPE_NOTICE = "Root pytest scope: genblaze-core only"


def test_bare_root_pytest_announces_core_only_scope():
    result = _root_pytest_collect("-o", "testpaths=tools/tests/fixtures")
    # 5 = no tests collected: the fixtures dir holds data files only.
    assert result.returncode == 5, _output(result)
    assert _SCOPE_NOTICE in result.stdout, _output(result)
    assert "`make test`" in result.stdout, _output(result)


def test_explicit_paths_skip_scope_notice():
    result = _root_pytest_collect("tools/tests/fixtures")
    # Same clean exit as above, so a crash can't pass this vacuously.
    assert result.returncode == 5, _output(result)
    assert _SCOPE_NOTICE not in result.stdout, _output(result)


def test_scope_notice_is_silent_on_pytest_without_args_source():
    # pytest < 7.4 has no Config.args_source; the dev floor is pytest>=7.0.
    written: list[str] = []
    reporter = SimpleNamespace(write_sep=lambda *a, **k: written.append(a[1]))
    _load_root_conftest().pytest_terminal_summary(reporter, 0, SimpleNamespace())
    assert written == []


# ---------------------------------------------------------------------------
# The parity check catches drift (lists mutated in memory, files untouched)
# ---------------------------------------------------------------------------


def test_published_dirs_covers_fixed_jobs_and_matrix():
    dirs = published_dirs(_load_release_workflow())
    assert {"libs/core", "cli", "libs/meta", "libs/connectors/fal"} <= dirs


def test_connector_dropped_from_release_matrix_is_named():
    workflow = copy.deepcopy(_load_release_workflow())
    workflow["jobs"]["publish-connectors"]["strategy"]["matrix"]["connector"].remove("fal")
    report = mismatch_report("release.yml publish jobs", published_dirs(workflow), _RELEASE_HINT)
    assert report is not None
    assert "Missing from release.yml publish jobs: libs/connectors/fal" in report
    assert "publish-connectors" in report


def test_dropped_publish_job_is_named():
    workflow = copy.deepcopy(_load_release_workflow())
    del workflow["jobs"]["publish-cli"]
    report = mismatch_report("release.yml publish jobs", published_dirs(workflow), _RELEASE_HINT)
    assert report is not None and "Missing from release.yml publish jobs: cli" in report


def test_package_dropped_from_pin_parity_is_named():
    listed = set(check_pin_parity.PACKAGES) - {"libs/connectors/atlascloud"}
    report = mismatch_report("check_pin_parity.PACKAGES", listed, _PIN_PARITY_HINT)
    assert report is not None
    assert "Missing from check_pin_parity.PACKAGES: libs/connectors/atlascloud" in report
    assert "tools/check_pin_parity.py" in report


def test_stale_entry_without_pyproject_is_named():
    listed = set(check_pin_parity.PACKAGES) | {"libs/connectors/removed"}
    report = mismatch_report("check_pin_parity.PACKAGES", listed, _PIN_PARITY_HINT)
    assert report is not None
    assert "no pyproject.toml found: libs/connectors/removed" in report


def test_package_dropped_from_make_test_is_named():
    makefile = _MAKEFILE.read_text().replace("\tcd libs/connectors/hume && pytest -v\n", "")
    report = mismatch_report("Makefile `test`", make_test_dirs(makefile), _MAKE_TEST_HINT)
    assert report is not None
    assert "Missing from Makefile `test`: libs/connectors/hume" in report


def test_package_dropped_from_make_install_dev_is_named():
    makefile = _MAKEFILE.read_text().replace('\tpip install -e "cli[dev]"\n', "")
    report = mismatch_report(
        "Makefile `install-dev`", make_install_dev_dirs(makefile), _MAKE_INSTALL_DEV_HINT
    )
    assert report is not None and "Missing from Makefile `install-dev`: cli" in report


def test_exempt_package_listed_in_install_dev_is_named():
    listed = make_install_dev_dirs(_MAKEFILE.read_text()) | {"libs/connectors/hume"}
    report = mismatch_report(
        "Makefile `install-dev`", listed, _MAKE_INSTALL_DEV_HINT, _INSTALL_DEV_EXEMPT
    )
    assert report is not None
    assert "exempt: libs/connectors/hume (upstream SDK fully yanked on PyPI)" in report
