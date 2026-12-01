# SPDX-FileCopyrightText: 2026 Lukas Koerber
# SPDX-License-Identifier: Apache-2.0

"""The wiring of the reusable lockfiles workflow that the security model rests on.

The rules themselves live in the code and are tested there; these tests pin what only the
workflow can get wrong: which job holds the secrets, which job runs the pull request's code and
the generators, what each job's token may do, and that the job with the key never checks out or
runs anything but the bot.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "lockfiles.yml"


def _jobs() -> dict[str, Any]:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs: dict[str, Any] = document["jobs"]
    return jobs


def _text(value: object) -> str:
    return yaml.safe_dump(value, sort_keys=True)


def _steps(job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = _jobs()[job]["steps"]
    return steps


def _inputs() -> dict[str, Any]:
    document = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    # PyYAML reads the key `on` as the boolean True.
    inputs: dict[str, Any] = document[True]["workflow_call"]["inputs"]
    return inputs


def _checkouts(job: str) -> list[dict[str, Any]]:
    return [
        step for step in _steps(job) if str(step.get("uses", "")).startswith("actions/checkout@")
    ]


def test_submodules_are_opt_in() -> None:
    declared = _inputs()["submodules"]

    assert declared["type"] == "boolean"
    assert declared["default"] is False


def test_submodules_are_fetched_only_with_the_pull_request_in_the_job_without_secrets() -> None:
    head, bot = _checkouts("regenerate")

    assert head["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    # Exactly the input: `false` is the action's own default, and never `recursive`.
    assert head["with"]["submodules"] == "${{ inputs.submodules }}"
    # The step's default token (the job's, contents: read on the caller) and nothing stronger,
    # and it is not left behind for the pull request's code.
    assert head["with"]["persist-credentials"] is False
    assert not {"token", "ssh-key", "ssh-known-hosts", "repository"} & set(head["with"])
    # The bot's own checkout in that job, and every other job, never asks for submodules.
    assert "submodules" not in bot["with"]
    for job in ("source", "commit"):
        assert "submodules" not in _text(_jobs()[job])
        assert all("submodules" not in step.get("with", {}) for step in _checkouts(job))


def test_a_submodule_never_reaches_the_handover() -> None:
    collect = next(step for step in _steps("regenerate") if step.get("id") == "collect")

    # The only source of the lock files that are handed over: tracked files of the calling
    # repository, with every submodule left out of the comparison.
    assert "done < <(git diff --name-only -z --ignore-submodules=all)" in collect["run"]
    assert collect["run"].count("git diff") == 1
    assert "--recurse-submodules" not in WORKFLOW.read_text(encoding="utf-8")


def test_the_generators_tree_gets_submodules_only_when_the_caller_asked_for_them() -> None:
    steps = _steps("regenerate")
    derive = next(step for step in steps if step.get("id") == "derive")

    # The same input that makes the checkout fetch them, and nothing a pull request can set.
    assert derive["env"]["SUBMODULES"] == "${{ inputs.submodules }}"
    assert 'if [ "$SUBMODULES" = true ]; then\n  extra=(--submodules)\nfi' in derive["run"]
    assert derive["run"].count("--submodules") == 1
    assert derive["run"].rstrip().endswith('"${extra[@]}"')
    # The tree's submodules are copied from the checkout: no step fetches one a second time,
    # and no other step of any job is told about them.
    assert WORKFLOW.read_text(encoding="utf-8").count("--submodules") == 1
    for job in _jobs():
        for step in _steps(job):
            assert "git submodule" not in step.get("run", "")
            assert step.get("id") == "derive" or "SUBMODULES" not in _text(step)


def test_only_the_commit_job_references_a_secret() -> None:
    jobs = _jobs()

    assert set(jobs) == {"source", "regenerate", "commit"}
    assert "secrets." in _text(jobs["commit"])
    assert "secrets." not in _text(jobs["source"])
    assert "secrets." not in _text(jobs["regenerate"])


@pytest.mark.parametrize(
    ("job", "permissions"),
    [
        ("source", {"contents": "read", "actions": "read"}),
        ("regenerate", {"contents": "read"}),
        ("commit", {"contents": "read"}),
    ],
)
def test_every_job_has_a_read_only_token(job: str, permissions: dict[str, str]) -> None:
    assert _jobs()[job]["permissions"] == permissions


def test_the_commit_job_checks_out_the_bot_only_and_runs_only_the_bot() -> None:
    steps = _steps("commit")
    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout")]
    runs = [step["run"] for step in steps if "run" in step]

    assert len(checkouts) == 1
    assert checkouts[0]["with"]["repository"] == "${{ needs.source.outputs.repository }}"
    assert checkouts[0]["with"]["ref"] == "${{ needs.source.outputs.sha }}"
    assert checkouts[0]["with"]["persist-credentials"] is False
    assert len(runs) == 1
    assert runs[0].lstrip().startswith("lktec-bot lockfiles commit")
    assert "inputs.allowed-endpoints" not in _text(_jobs()["commit"])


def test_the_generators_run_in_the_job_without_secrets_and_cannot_fail_it() -> None:
    steps = _steps("regenerate")
    derive = next(step for step in steps if step.get("id") == "derive")
    collect = next(index for index, step in enumerate(steps) if step.get("id") == "collect")
    upload = next(
        index
        for index, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("actions/upload-artifact")
    )

    assert "lktec-bot lockfiles derive" in derive["run"]
    assert "--trusted-ref" in derive["run"]
    assert derive["env"]["TRUSTED_REF"] == "origin/${{ github.event.repository.default_branch }}"
    # After the lock files are collected, before the upload; never able to stop the lock files.
    assert collect < steps.index(derive) < upload
    for step_id in ("bot", "setup", "derive"):
        step = next(step for step in steps if step.get("id") == step_id)
        assert step["continue-on-error"] is True
    assert "lktec-bot lockfiles derive" not in _text(_jobs()["commit"])


def test_uv_pip_runs_the_workflows_uv_in_the_job_without_secrets_and_cannot_fail_it() -> None:
    steps = _steps("regenerate")
    ids = [step.get("id") for step in steps]
    uvpip = next(step for step in steps if step.get("id") == "uvpip")
    locate = next(step for step in steps if step.get("id") == "uv")
    setup_uv = next(
        index for index, step in enumerate(steps) if "setup-uv" in str(step.get("uses", ""))
    )
    bot_setup = ids.index("setup")

    assert uvpip["continue-on-error"] is True
    assert "lktec-bot lockfiles uv-pip" in uvpip["run"]
    assert uvpip["env"]["UV"] == "${{ steps.uv.outputs.path }}"
    assert '--uv "$UV"' in uvpip["run"]
    assert uvpip["env"]["TRUSTED_REF"] == "origin/${{ github.event.repository.default_branch }}"
    # The uv is located before the bot's own setup puts another uv first on PATH, and the step
    # runs before the generators so that they see the compiled files.
    assert setup_uv < steps.index(locate) < bot_setup < steps.index(uvpip) < ids.index("derive")
    assert "command -v uv" in locate["run"]
    assert "lktec-bot lockfiles uv-pip" not in _text(_jobs()["commit"])
    handover = next(step for step in steps if step.get("id") == "handover")
    assert handover["env"]["UVPIP"] == "${{ steps.uvpip.outputs.uv-pip }}"
    # The tools are installed for the policy's files too, not only when a uv.lock exists.
    uv_steps = [step for step in steps if "setup-uv" in str(step.get("uses", ""))]
    assert all("steps.wants.outputs.uvpip" in step["if"] for step in uv_steps)


def test_the_policy_check_reads_the_default_branch_before_any_pull_request_code() -> None:
    steps = _steps("regenerate")
    wants = next(index for index, step in enumerate(steps) if step.get("id") == "wants")
    first_tool = next(
        index for index, step in enumerate(steps) if "setup-dotnet" in str(step.get("uses", ""))
    )

    assert wants < first_tool
    assert "origin/$DEFAULT_BRANCH:.github/lktec-bot.yml" in steps[wants]["run"]


def test_every_job_acts_only_for_dependabot_pull_requests_of_the_repository() -> None:
    jobs = _jobs()

    for job in ("source", "regenerate"):
        condition = jobs[job]["if"]
        assert "github.event.pull_request.user.login == 'dependabot[bot]'" in condition
        assert "github.event.pull_request.head.repo.full_name == github.repository" in condition
    assert jobs["commit"]["needs"] == ["source", "regenerate"]
    assert jobs["regenerate"]["needs"] == "source"
