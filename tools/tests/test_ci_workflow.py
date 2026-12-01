"""CI policy regressions for every pull_request-triggered workflow."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
# AGENTS.md CI policy: Dependabot PRs run no CI.
DEPENDABOT_GUARDS = (
    "github.actor != 'dependabot[bot]'",
    "github.event.pull_request.user.login != 'dependabot[bot]'",
)


def load(path):
    data = yaml.safe_load(path.read_text())
    # PyYAML's YAML 1.1 resolver treats GitHub's unquoted "on" key as True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def test_every_pull_request_job_skips_dependabot():
    checked = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        data = load(path)
        if "pull_request" not in data["on"]:
            continue
        for name, job in data["jobs"].items():
            condition = job.get("if", "")
            for guard in DEPENDABOT_GUARDS:
                assert guard in condition, f"{path.name}:{name} lacks the Dependabot guard"
            checked += 1
    assert checked, "No pull_request workflows found"


def test_ci_checks_generated_changelog_on_every_pr():
    job = load(WORKFLOWS / "ci.yml")["jobs"]["changelog"]
    assert job["permissions"] == {"contents": "read"}
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["persist-credentials"] is False
    assert [s["run"] for s in job["steps"] if "run" in s] == ["make changelog-check"]
