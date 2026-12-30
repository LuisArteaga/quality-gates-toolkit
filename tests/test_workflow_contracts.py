"""Structural contract tests for the toolkit's workflow collection.

These tests are the deterministic enforcement of the policy decisions
recorded in DECISIONS.md. A workflow edit that violates any of them fails
`uv run pytest -q` before it can ever reach a consumer:

- D-0006 hybrid architecture: micro-workflows are callable only via
  workflow_call; the composite orchestrates JOBS with relative ./ refs.
- D-0019 self-test harness: ci.yml calls the micro-workflows directly
  (never the composite) and the composite canary runs on schedule +
  workflow_dispatch only — never on pull_request.
- D-0001 gate ordering: the LLM review job runs only after every enabled
  deterministic gate is green (success OR skipped — disabled gates must
  not block the cost gate) and only on pull_request events (D-0011).
- D-0004 neutral defaults: no origin-repository fossils in the public API;
  coverage-floor is a REQUIRED policy input.
- D-0005 secrets contract: explicit forwarding only — no blanket secret
  propagation (`secrets: inherit`) anywhere; optional judge-token with
  github.token fallback, fail-fast OpenRouter validation as the judge job's
  first step (before any checkout) with the caller-side fix named (#48).
- D-0005 (#92): presence is not capability, so the same fail-fast step probes
  that the token can reach the caller repository — `gh auth status` exits 0
  even for an invalid token and therefore gates nothing — and states in its
  own output that pull-requests *write* capability is deliberately not
  pre-validated.
- D-0007 tagged execution: third-party actions SHA-pinned; coverage.json
  handed from test.yml to diff-coverage.yml as an artifact.
- D-0012 JS gates: the harness owns the environment, the project owns the
  tools — fixed npm script contracts, node-version as the only input.
- D-0013 language contract: the composite's JS gate group (enable-js-*)
  defaults OFF so existing Python callers are unaffected, and the cost gate
  spans both language groups (every enabled deterministic gate precedes the
  LLM review).
- D-0020 per-language composites: python-checks.yml / js-checks.yml restate
  the ordering policy internally, default their own language's gates ON,
  keep the judge optional (exactly-one rule across composites), and the
  polyglot composite neither grows nor references them.
- D-0024 undelivered review body: a run that ends without posting its review
  persists the exact body and uploads it as a failure-path artifact, gated so
  that only an undelivered body produces one.
- D-0025 semgrep ruleset-fetch policy: the hook and security.yml run the SAME
  wrapper (`scripts/semgrep_scan.py`) — one bounded retry policy for the
  registry fetch, never two implementations that can drift apart.
- D-0029 scanner pin lockstep: `security.yml` installs the SAME semgrep and
  pip-audit versions the pre-commit hooks install, so local and CI run one
  engine; the semgrep configuration is an input rather than hardcoded YAML.
- D-0029 workflow script injection (#89): no `run:` body interpolates
  `${{ inputs.* }}`, `${{ github.event* }}` or `${{ github.head_ref }}` —
  untrusted context reaches the shell through a step `env:` variable, and a
  class-wide sweep fails the suite when one is reintroduced.
"""

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"

MICRO_WORKFLOWS = [
    "lint.yml",
    "test.yml",
    "security.yml",
    "secret-scan.yml",
    "diff-coverage.yml",
    "llm-pr-review.yml",
    "js-test.yml",
    "js-typecheck.yml",
    "js-lint.yml",
]
LANGUAGE_COMPOSITES = ["python-checks.yml", "js-checks.yml"]
TOOLKIT_REPO = "LuisArteaga/quality-gates-toolkit"
TOOLKIT_CHECKOUT_PATH = "toolkit"
CALLER_CHECKOUT_PATH = "repo"


def _load(name: str) -> dict[str, Any]:
    path = WORKFLOWS / name
    assert path.exists(), f"missing workflow: {path}"
    with path.open() as f:
        return yaml.safe_load(f)


def _triggers(wf: dict[str, Any]) -> dict[str, Any]:
    # PyYAML parses the bare YAML key `on:` as boolean True (YAML 1.1).
    raw: dict[Any, Any] = wf
    on = raw.get("on")
    if on is None:
        on = raw.get(True)
    assert isinstance(on, dict), "workflow must define a trigger map under `on:`"
    return on


def _call_inputs(wf: dict[str, Any]) -> dict[str, Any]:
    call = _triggers(wf).get("workflow_call")
    assert isinstance(call, dict), "workflow must expose a workflow_call trigger"
    inputs = call.get("inputs")
    assert isinstance(inputs, dict), "workflow_call must declare its input contract"
    return inputs


def _jobs(wf: dict[str, Any]) -> dict[str, Any]:
    jobs = wf.get("jobs")
    assert isinstance(jobs, dict) and jobs, "workflow must define jobs"
    return jobs


# ---------------------------------------------------------------------------
# D-0006: micro-workflow surface
# ---------------------------------------------------------------------------


def test_micro_workflows_are_pure_reusable():
    for name in MICRO_WORKFLOWS:
        triggers = _triggers(_load(name))
        assert set(triggers) == {"workflow_call"}, (
            f"{name} must be callable only (triggers: {sorted(triggers)})"
        )


def test_composite_calls_micro_workflows_via_relative_refs():
    jobs = _jobs(_load("pr-checks.yml"))
    for job_id, job in jobs.items():
        uses = job.get("uses", "")
        if uses:
            assert uses.startswith("./.github/workflows/"), (
                f"composite job '{job_id}' must use a relative internal ref, got {uses}"
            )


def test_composite_declares_coverage_floor_required_without_default():
    inputs = _call_inputs(_load("pr-checks.yml"))
    floor = inputs["coverage-floor"]
    assert floor.get("required") is True, "coverage-floor is a REQUIRED policy input"
    assert "default" not in floor, "coverage-floor must ship no default"


def test_composite_ships_neutral_public_defaults():
    inputs = _call_inputs(_load("pr-checks.yml"))
    assert inputs["enable-llm-review"]["default"] is False
    assert inputs["prefetch-tree-sitter"]["default"] is False
    assert inputs["lint-paths"]["default"] == "."
    assert inputs["cov-paths"]["default"] == "."
    assert inputs["extra-pip-packages"]["default"] == "none"
    assert inputs["toolkit-ref"]["default"] == "v1.10.0"
    assert inputs["config-path"]["default"] == "config/factory.json"
    assert inputs["node-version"]["default"] == "22"


def test_composite_js_language_toggles_default_off():
    """D-0013: the JS gate group must default OFF so a Python caller
    upgrading the toolkit is unaffected (npm ci fails loudly without a
    package-lock.json), while the Python toggles keep their ON defaults —
    the backward-compatibility anchor of the language contract."""
    inputs = _call_inputs(_load("pr-checks.yml"))
    for name in ("enable-js-lint", "enable-js-test", "enable-js-typecheck"):
        toggle = inputs[name]
        assert toggle.get("type") == "boolean", name
        assert toggle.get("default") is False, (
            f"{name} must default to false (existing callers must be unaffected)"
        )
    for name in ("enable-lint", "enable-test", "enable-security", "enable-secret-scan"):
        assert inputs[name].get("default") is True, (
            f"{name} must keep its ON default (backward compatibility)"
        )


def test_composite_js_jobs_call_the_js_micro_workflows():
    jobs = _jobs(_load("pr-checks.yml"))
    expected = {
        "js-lint": ("./.github/workflows/js-lint.yml", "enable-js-lint"),
        "js-test": ("./.github/workflows/js-test.yml", "enable-js-test"),
        "js-typecheck": ("./.github/workflows/js-typecheck.yml", "enable-js-typecheck"),
    }
    for job_id, (ref, toggle) in expected.items():
        job = jobs[job_id]
        assert job["uses"] == ref, job_id
        assert job["if"] == f"inputs.{toggle}", job_id
        assert job["permissions"] == {"contents": "read"}, job_id
        assert job["with"]["node-version"] == "${{ inputs.node-version }}", job_id


def test_lint_job_installs_caller_dependencies_for_mypy():
    """lint.yml must give mypy the caller's dependency surface: under strict
    settings with no global ignore_missing_imports, a bare environment fails
    on every third-party import (first observed on a consumer on v1.0.0,
    whose lint previously ran inside a pip install -e .[dev] monolith), and a
    runtime-only install fails on tests/ imports like pytest/httpx (observed
    on the same consumer's canary at v1.0.1)."""
    raw = (WORKFLOWS / "lint.yml").read_text()
    assert "Install caller project" in raw
    # The dev-extra install and its fallback must ship together: removing the
    # plain editable fallback would break callers without a dev extra.
    assert 'pip install -e ".[dev]" || pip install -e .' in raw
    assert raw.index("Install caller project") < raw.index("Mypy typecheck")
    inputs = _call_inputs(_load("lint.yml"))
    assert inputs["extra-pip-packages"]["default"] == "none"


def test_test_job_install_is_strict_no_lint_style_fallback():
    """D-0014: test.yml installs the caller strictly via the dev extra —
    no lint-style runtime-only fallback. pytest comes from the caller's
    [dev] extra, so a fallback could not rescue the job; it would only
    move the failure site. Pins the documented lint/test asymmetry
    against accidental alignment."""
    raw = (WORKFLOWS / "test.yml").read_text()
    assert "Install dependencies" in raw
    assert "pip install -e .[dev]" in raw
    assert "|| pip install -e ." not in raw


def test_composite_forwards_extra_pip_packages_to_lint():
    jobs = _jobs(_load("pr-checks.yml"))
    assert jobs["lint"]["with"]["extra-pip-packages"] == (
        "${{ inputs.extra-pip-packages }}"
    )


def test_every_toolkit_ref_input_defaults_to_the_release_tag():
    # D-0007 (amended): the default is the concrete release tag — GitHub
    # resolves no floating major alias, so a default naming a nonexistent
    # ref would break default-consuming callers.
    for path in sorted(WORKFLOWS.glob("*.yml")):
        wf = _load(path.name)
        inputs = _triggers(wf).get("workflow_call") or {}
        inputs = inputs.get("inputs") or {}
        if "toolkit-ref" not in inputs:
            continue
        assert inputs["toolkit-ref"].get("default") == "v1.10.0", (
            f"{path.name}: toolkit-ref must default to the concrete release tag"
        )


def test_batch_budget_input_is_forwarded_to_the_judge_workflow():
    composite = _load("pr-checks.yml")
    assert "batch-budget-chars" in _call_inputs(composite), (
        "pr-checks.yml must expose the batch-budget-chars knob"
    )
    llm = _jobs(composite)["llmreview"]
    assert llm["with"]["batch-budget-chars"] == "${{ inputs.batch-budget-chars }}"
    judge = _load("llm-pr-review.yml")
    env = judge["jobs"]["llm-pr-review"]["env"]
    assert env["REVIEW_BATCH_BUDGET_CHARS"] == (
        "${{ inputs.batch-budget-chars || '200000' }}"
    )


# ---------------------------------------------------------------------------
# D-0001: gate ordering / LLM cost gate
# ---------------------------------------------------------------------------


def test_llm_review_requires_all_deterministic_gates():
    jobs = _jobs(_load("pr-checks.yml"))
    llm = jobs["llmreview"]
    assert set(llm["needs"]) == {
        "lint",
        "test",
        "security",
        "js-lint",
        "js-test",
        "js-typecheck",
        "secretscan",
        "diffcoverage",
    }


def test_llm_review_cost_gate_tolerates_only_skipped_gates():
    """The if-expression must demand success from every gate while allowing
    explicitly disabled gates (skipped) — never always()-style fallbacks.
    D-0013: the policy spans both language groups."""
    jobs = _jobs(_load("pr-checks.yml"))
    condition = jobs["llmreview"]["if"]
    gates = (
        "lint",
        "test",
        "security",
        "js-lint",
        "js-test",
        "js-typecheck",
        "secretscan",
        "diffcoverage",
    )
    for gate in gates:
        assert f"needs.{gate}.result == 'success'" in condition, gate
        assert f"needs.{gate}.result == 'skipped'" in condition, gate
    assert "inputs.enable-llm-review" in condition
    assert "!cancelled()" in condition


def test_llm_review_runs_only_on_pull_request_events():
    """Judges need a PR to review — the judge workflow fail-fasts on an
    empty PR number, so a caller triggered on other events (e.g. push)
    with enable-llm-review: true would otherwise turn permanently red
    (observed as a trap on a consumer repository)."""
    jobs = _jobs(_load("pr-checks.yml"))
    condition = jobs["llmreview"]["if"]
    assert "github.event_name == 'pull_request'" in condition


def test_diff_coverage_runs_only_after_test_success_and_on_pr_events():
    jobs = _jobs(_load("pr-checks.yml"))
    diff = jobs["diffcoverage"]
    assert diff["needs"] == ["test"]
    condition = diff["if"]
    assert "inputs.enable-diff-gate" in condition
    assert "needs.test.result == 'success'" in condition
    assert "github.event_name == 'pull_request'" in condition


# ---------------------------------------------------------------------------
# D-0005: secrets contract
# ---------------------------------------------------------------------------


def test_no_secrets_inherit_anywhere():
    for name in [
        *MICRO_WORKFLOWS,
        *LANGUAGE_COMPOSITES,
        "generic-checks.yml",
        "pr-checks.yml",
        "ci.yml",
        "composite-canary.yml",
    ]:
        raw = (WORKFLOWS / name).read_text()
        assert "secrets: inherit" not in raw, f"{name} must forward secrets explicitly"


def test_llm_review_forwards_secrets_explicitly():
    jobs = _jobs(_load("pr-checks.yml"))
    secrets = jobs["llmreview"].get("secrets")
    assert secrets == {
        "openrouter-api-key": "${{ secrets.openrouter-api-key }}",
        "judge-token": "${{ secrets.judge-token }}",
    }


def test_judge_token_is_optional_with_github_token_fallback():
    wf = _load("llm-pr-review.yml")
    secrets = _triggers(wf)["workflow_call"]["secrets"]
    assert secrets["judge-token"]["required"] is False
    assert secrets["openrouter-api-key"]["required"] is True
    raw = (WORKFLOWS / "llm-pr-review.yml").read_text()
    assert "${{ secrets.judge-token || github.token }}" in raw


def _judge_validation_step() -> dict[str, Any]:
    return _jobs(_load("llm-pr-review.yml"))["llm-pr-review"]["steps"][0]


def _run_judge_validation_step(
    *, gh_exit_code: int, gh_token: str = "a-token"
) -> tuple[int, str, str]:
    """Execute the validation step's script with a stubbed `gh`.

    The step is shell text, so matching on its wording is not evidence that it
    gates anything — run it. Returns (exit code, combined output, the
    arguments the stub received), which is what pins AC-2: a usable token
    leaves the step green.
    """
    script = _judge_validation_step()["run"]
    with tempfile.TemporaryDirectory() as tmp:
        stub = Path(tmp) / "gh"
        arguments = Path(tmp) / "arguments"
        stub.write_text(
            f'#!/bin/sh\nprintf "%s " "$@" >> "{arguments}"\nexit {gh_exit_code}\n'
        )
        stub.chmod(0o755)
        proc = subprocess.run(
            ["bash", "-c", script],
            env={
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "OPENROUTER_API_KEY": "key",
                "PR_NUMBER": "7",
                "GH_TOKEN": gh_token,
                "GITHUB_REPOSITORY": "o/r",
            },
            capture_output=True,
            text=True,
        )
        called = arguments.read_text() if arguments.exists() else ""
    return proc.returncode, proc.stdout + proc.stderr, called


def test_llm_review_validates_openrouter_key_before_use():
    """D-0005 / #48: the validation is the job's FIRST step, so a caller
    missing the secret fails in seconds — before either checkout downloads
    anything — instead of after the toolkit install."""
    step = _judge_validation_step()
    assert step["name"] == "Validate judge configuration"
    assert "openrouter-api-key secret not configured" in step["run"]


def test_llm_review_validates_the_key_before_the_checkouts():
    steps = _jobs(_load("llm-pr-review.yml"))["llm-pr-review"]["steps"]
    first_checkout = next(i for i, s in enumerate(steps) if "uses" in s)
    assert first_checkout > 0, "validation must precede every checkout"
    assert steps[0]["name"] == "Validate judge configuration"


def test_llm_review_fail_fast_message_names_the_caller_side_fix():
    """#48: the message must be self-sufficient — it prints the `secrets:`
    block to add and points at the README, so a consumer never has to read
    this workflow to wire the secret."""
    run = _judge_validation_step()["run"]
    assert "openrouter-api-key:" in run
    assert "README" in run


def test_llm_review_fail_fast_message_never_interpolates_the_key():
    """A secrets-context expression in script text is substituted before the
    shell parses it, so echoing the snippet literally would print the real
    key into the job log. The snippet is assembled at run time instead, which
    leaves the step's script free of any expression."""
    run = _judge_validation_step()["run"]
    assert "${{" not in run


def test_llm_review_probes_token_capability_instead_of_reporting_status():
    """#92: `gh auth status` only REPORTS status — it exits 0 even for an
    invalid token, so the step's "fail-fast auth check" gated nothing. The
    step now probes an endpoint that fails, and gates on it. The assertion
    pins the absence of the COMMAND, not of the phrase: the comment
    explaining why it is gone names it."""
    run = _judge_validation_step()["run"]
    lines = [line.strip() for line in run.splitlines()]
    assert not [line for line in lines if line.startswith("gh auth status")]
    assert 'if ! gh api --silent "/repos/$GITHUB_REPOSITORY"' in run


def test_llm_review_probes_the_token_after_the_presence_checks():
    """#92: a missing token and an unusable one need different fixes, so the
    presence checks keep their own messages and the probe never sees an empty
    token (an empty GH_TOKEN would otherwise fail as a read error)."""
    run = _judge_validation_step()["run"]
    assert run.index('if [ -z "$GH_TOKEN" ]') < run.index("gh api --silent")
    assert "$GITHUB_REPOSITORY" in run


def test_llm_review_token_probe_failure_names_the_caller_side_fix():
    """#92 AC-1: the red check names the fix itself — the scopes to grant, the
    tokenless escape hatch and the README — so a caller never has to read the
    toolkit's workflow sources to get unblocked."""
    rc, output, _ = _run_judge_validation_step(gh_exit_code=1)
    assert rc == 1
    assert "judge-token cannot read o/r" in output
    assert "Pull requests: Read and write" in output
    assert "public_repo" in output
    assert "github-actions[bot]" in output
    assert "README" in output


def test_llm_review_token_probe_passes_for_a_usable_token():
    """#92 AC-2: a token that can reach the caller repository — the
    installation-token default and a valid PAT alike — leaves the step green.
    The probe asks for the caller repository, which on a pull_request event is
    the PR's base repository, i.e. where the review is posted."""
    rc, output, called = _run_judge_validation_step(gh_exit_code=0)
    assert rc == 0, output
    assert called.strip() == "api --silent /repos/o/r"
    assert "Pull-requests write capability is not pre-validated" in output


def test_readme_states_the_judge_secret_requirement_at_the_entry_point():
    """#48: the requirement belongs where the caller chooses the entry point —
    the quick start and the caller prerequisites — not only in the Secrets
    reference a quick-start reader never reaches."""
    readme = (WORKFLOWS.parent.parent / "README.md").read_text()
    quick_start = readme.split("## Quick start (composite)")[1].split("## Components")[
        0
    ]
    assert "openrouter-api-key" in quick_start
    assert "enable-llm-review" in quick_start
    assert "No GitHub PAT is required" in quick_start
    assert "unconditionally" in quick_start
    prerequisites = readme.split("## Caller prerequisites")[1].split(
        "## Which entry point?"
    )[0]
    assert "openrouter-api-key" in prerequisites
    assert "No GitHub PAT is required" in prerequisites


# ---------------------------------------------------------------------------
# D-0024: an undelivered review body is handed over, never discarded
# ---------------------------------------------------------------------------


def _undelivered_body_step() -> dict[str, Any]:
    steps = _jobs(_load("llm-pr-review.yml"))["llm-pr-review"]["steps"]
    uploads = [s for s in steps if "upload-artifact" in str(s.get("uses", ""))]
    assert len(uploads) == 1, "llm-pr-review.yml must upload exactly one artifact"
    return uploads[0]


def test_undelivered_review_body_upload_is_failure_and_file_gated():
    """AC (#47): the artifact exists iff the review was NOT delivered. Both
    guards are load-bearing — `failure()` keeps a green run artifact-free,
    and the file check keeps a red run whose review WAS posted artifact-free
    too (a real FAIL verdict is red, but its verdicts are on the PR)."""
    step = _undelivered_body_step()
    condition = str(step["if"])
    assert "failure()" in condition
    assert "hashFiles(" in condition
    assert step["with"]["if-no-files-found"] == "error"


def test_undelivered_review_body_upload_matches_the_reviewer_contract():
    """The workflow path and the writer are two halves of one contract: the
    artifact must point at the file review.py actually writes (D-0024)."""
    from quality_gates_toolkit import review

    step = _undelivered_body_step()
    assert step["with"]["path"] == (
        f"{CALLER_CHECKOUT_PATH}/{review.REVIEW_BODY_FILENAME}"
    )
    assert step["with"]["name"] == "llm-pr-review-body"


# ---------------------------------------------------------------------------
# D-0007: tagged toolkit execution + artifact handoff
# ---------------------------------------------------------------------------


def test_toolkit_checkouts_are_public_repo_siblings_without_persisted_credentials():
    for name in (
        "secret-scan.yml",
        "diff-coverage.yml",
        "llm-pr-review.yml",
        "security.yml",
    ):
        # Job ids vary per workflow; scan every job's steps for the toolkit
        # checkout instead of assuming the id from the filename.
        all_steps = [
            step for job in _jobs(_load(name)).values() for step in job.get("steps", [])
        ]
        toolkit_steps = [
            s
            for s in all_steps
            if isinstance(s.get("with"), dict)
            and s["with"].get("repository") == TOOLKIT_REPO
        ]
        assert toolkit_steps, f"{name} must check out the toolkit implementation"
        for step in toolkit_steps:
            with_ = step["with"]
            assert with_["path"] == TOOLKIT_CHECKOUT_PATH
            assert with_["persist-credentials"] is False
            assert "${{ inputs.toolkit-ref }}" == with_["ref"]


def test_caller_checkouts_do_not_persist_credentials():
    for name in (*MICRO_WORKFLOWS, "lint.yml", "test.yml", "security.yml"):
        raw = (WORKFLOWS / name).read_text()
        assert "persist-credentials: false" in raw, name


def test_coverage_artifact_handoff_from_test_to_diff_coverage():
    test_steps = _jobs(_load("test.yml"))["test"]["steps"]
    uploads = [s for s in test_steps if "upload-artifact" in str(s.get("uses", ""))]
    assert uploads, "test.yml must upload coverage.json"
    artifact_name = uploads[0]["with"]["name"]
    assert artifact_name == "coverage-json"

    diff_inputs = _call_inputs(_load("diff-coverage.yml"))
    assert diff_inputs["coverage-artifact"]["default"] == artifact_name


def test_third_party_actions_are_sha_pinned():
    import re

    for name in (
        *MICRO_WORKFLOWS,
        *LANGUAGE_COMPOSITES,
        "generic-checks.yml",
        "pr-checks.yml",
        "ci.yml",
        "composite-canary.yml",
    ):
        raw = (WORKFLOWS / name).read_text()
        for match in re.finditer(r"uses:\s*(\S+)", raw):
            ref = match.group(1)
            if ref.startswith("./"):
                continue
            assert "@" in ref, f"{name}: {ref} lacks a ref"
            ref_part = ref.split("@", 1)[1]
            assert re.fullmatch(r"[0-9a-f]{40}", ref_part), (
                f"{name}: {ref} must pin a full commit SHA, got {ref_part}"
            )


# ---------------------------------------------------------------------------
# D-0012: JavaScript / TypeScript gates
# ---------------------------------------------------------------------------


JS_GATES = {
    "js-test.yml": "npm test",
    "js-typecheck.yml": "npm run typecheck",
    "js-lint.yml": "npm run lint",
}


def test_js_gates_ship_the_fixed_script_contract():
    """The harness owns the environment, the project owns the tools
    (D-0012): exactly one input (node-version) and one fixed npm script per
    gate — no command inputs that would drift the toolkit into tool
    ownership."""
    for name, script in JS_GATES.items():
        inputs = _call_inputs(_load(name))
        assert set(inputs) == {"node-version"}, (
            f"{name} must expose only node-version, got {sorted(inputs)}"
        )
        assert inputs["node-version"].get("default") == "22", (
            f"{name}: node-version must default to '22'"
        )
        steps = next(iter(_jobs(_load(name)).values()))["steps"]
        runs = [step.get("run", "") for step in steps]
        install = [run for run in runs if run.strip().startswith("npm ci")]
        assert install, f"{name} must install dependencies with npm ci"
        assert runs[-1].strip() == script, (
            f"{name} must end with the fixed script '{script}'"
        )


def test_js_gates_declare_no_toolkit_implementation_checkout():
    """The JS gates run no Python implementation checkout — the harness only
    needs Node and the caller's package.json (same as lint.yml)."""
    for name in JS_GATES:
        raw = (WORKFLOWS / name).read_text()
        assert "toolkit-ref" not in raw, f"{name} must not take a toolkit-ref input"
        assert TOOLKIT_REPO not in raw, f"{name} must not check out the toolkit"


# ---------------------------------------------------------------------------
# D-0020: per-language composites
# ---------------------------------------------------------------------------


def test_language_composites_are_callable_only():
    for name in LANGUAGE_COMPOSITES:
        triggers = _triggers(_load(name))
        assert set(triggers) == {"workflow_call"}, (
            f"{name} must be callable only (triggers: {sorted(triggers)})"
        )


def test_language_composites_call_micro_workflows_via_relative_refs():
    for name in LANGUAGE_COMPOSITES:
        jobs = _jobs(_load(name))
        for job_id, job in jobs.items():
            uses = job.get("uses", "")
            if uses:
                assert uses.startswith("./.github/workflows/"), (
                    f"{name} job '{job_id}' must use a relative internal ref, got {uses}"
                )


def test_python_checks_ships_the_python_gate_group():
    jobs = _jobs(_load("python-checks.yml"))
    assert set(jobs) == {
        "lint",
        "test",
        "security",
        "secretscan",
        "diffcoverage",
        "llmreview",
    }
    inputs = _call_inputs(_load("python-checks.yml"))
    for name in (
        "enable-lint",
        "enable-test",
        "enable-security",
        "enable-semgrep",
        "enable-pip-audit",
        "enable-secret-scan",
        "enable-diff-gate",
    ):
        assert inputs[name].get("default") is True, name
    floor = inputs["coverage-floor"]
    assert floor.get("required") is True, "coverage-floor is a REQUIRED policy input"
    assert "default" not in floor, "coverage-floor must ship no default"
    # A language composite declares only its own language's knobs.
    assert "node-version" not in inputs, "python-checks.yml has no JS jobs"
    assert jobs["diffcoverage"]["needs"] == ["test"]
    with_ = jobs["llmreview"]["with"]
    assert with_["prefetch-tree-sitter"] == "${{ inputs.prefetch-tree-sitter }}"


def test_js_checks_ships_the_js_gate_group():
    """D-0020: on the JS language composite the JS toggles default ON — the
    caller chose the JS entry point, inverting the polyglot's JS-OFF
    default (D-0013). No coverage contract: the JS harness owns the
    environment and has no coverage.json artifact handoff."""
    jobs = _jobs(_load("js-checks.yml"))
    assert set(jobs) == {
        "js-lint",
        "js-test",
        "js-typecheck",
        "secretscan",
        "llmreview",
    }
    inputs = _call_inputs(_load("js-checks.yml"))
    for name in ("enable-js-lint", "enable-js-test", "enable-js-typecheck"):
        toggle = inputs[name]
        assert toggle.get("type") == "boolean", name
        assert toggle.get("default") is True, (
            f"{name} defaults ON on the JS language composite (skip-free by construction)"
        )
    assert "coverage-floor" not in inputs, (
        "js-checks.yml has no coverage artifact contract"
    )
    assert "python-version" not in inputs, "js-checks.yml has no Python gates"
    assert "enable-diff-gate" not in inputs


def test_language_composites_default_language_agnostic_gates():
    for name in LANGUAGE_COMPOSITES:
        inputs = _call_inputs(_load(name))
        assert inputs["enable-llm-review"]["default"] is False, (
            f"{name}: the judges must stay opt-in"
        )
        assert inputs["enable-secret-scan"]["default"] is True, (
            f"{name}: secret scanning is language-agnostic and on by default"
        )


def test_language_composites_llm_review_gated_by_deterministic_gates():
    """D-0001 restated internally per language composite (the accepted
    D-0020 trade-off): the judges run only after every gate of THAT
    composite is success-or-skipped, plus the D-0011 pull_request guard."""
    expected = {
        "python-checks.yml": ("lint", "test", "security", "secretscan", "diffcoverage"),
        "js-checks.yml": ("js-lint", "js-test", "js-typecheck", "secretscan"),
    }
    for name, gates in expected.items():
        llm = _jobs(_load(name))["llmreview"]
        assert set(llm["needs"]) == set(gates), name
        condition = str(llm["if"])
        for gate in gates:
            assert f"needs.{gate}.result == 'success'" in condition, (name, gate)
            assert f"needs.{gate}.result == 'skipped'" in condition, (name, gate)
        assert "inputs.enable-llm-review" in condition, name
        assert "!cancelled()" in condition, name
        assert "github.event_name == 'pull_request'" in condition, name


def test_language_composites_forward_the_judge_contract():
    """D-0002/D-0005/D-0007 plumbing on the embedded judge job: explicit
    secret forwarding, the same-tag toolkit checkout, and the judge knobs."""
    for name in LANGUAGE_COMPOSITES:
        llm = _jobs(_load(name))["llmreview"]
        assert llm["secrets"] == {
            "openrouter-api-key": "${{ secrets.openrouter-api-key }}",
            "judge-token": "${{ secrets.judge-token }}",
        }, name
        with_ = llm["with"]
        assert with_["toolkit-ref"] == "${{ inputs.toolkit-ref }}", name
        assert with_["config-path"] == "${{ inputs.config-path }}", name
        assert with_["diff-exclude"] == "${{ inputs.diff-exclude }}", name
        assert with_["batch-budget-chars"] == "${{ inputs.batch-budget-chars }}", name


def test_language_composites_forward_toolkit_ref_to_gates_that_need_it():
    for name in LANGUAGE_COMPOSITES:
        jobs = _jobs(_load(name))
        assert (
            jobs["secretscan"]["with"]["toolkit-ref"] == "${{ inputs.toolkit-ref }}"
        ), name
        diff = jobs.get("diffcoverage")
        if diff is not None:
            assert diff["with"]["toolkit-ref"] == "${{ inputs.toolkit-ref }}", name


def test_polyglot_composite_does_not_grow_language_toggles():
    """D-0020: new languages add composite FILES — pr-checks.yml keeps its
    exact job set and gains no references to the language composites."""
    jobs = _jobs(_load("pr-checks.yml"))
    assert set(jobs) == {
        "lint",
        "test",
        "security",
        "js-lint",
        "js-test",
        "js-typecheck",
        "secretscan",
        "diffcoverage",
        "llmreview",
    }
    raw = (WORKFLOWS / "pr-checks.yml").read_text()
    assert "python-checks" not in raw, (
        "pr-checks.yml must not reference language composites"
    )
    assert "js-checks" not in raw, (
        "pr-checks.yml must not reference language composites"
    )


# ---------------------------------------------------------------------------
# Generic composite (D-0031)
# ---------------------------------------------------------------------------


def test_generic_call_contract():
    wf = _load("generic-checks.yml")
    assert set(_triggers(wf)) == {"workflow_call"}
    inputs = _call_inputs(wf)
    assert not any(item.get("required") for item in inputs.values())
    assert {k: (v["type"], v["default"]) for k, v in inputs.items()} == {
        "toolkit-ref": (
            "string",
            _call_inputs(_load("security.yml"))["toolkit-ref"]["default"],
        ),
        "scan-paths": ("string", "."),
        "enable-secret-scan": ("boolean", True),
        "enable-security": ("boolean", True),
        "enable-semgrep": ("boolean", True),
        "enable-llm-review": ("boolean", True),
        "config-path": ("string", "config/factory.json"),
        "batch-budget-chars": ("string", "200000"),
        "lint-command": ("string", ""),
    }
    secrets = _triggers(wf)["workflow_call"]["secrets"]
    assert set(secrets) == {"openrouter-api-key", "judge-token"}
    assert all(s["required"] is False for s in secrets.values())


def test_generic_gate_graph_and_cost_guard():
    jobs = _jobs(_load("generic-checks.yml"))
    assert {k: set(v.get("needs", [])) for k, v in jobs.items()} == {
        "secretscan": set(),
        "security": set(),
        "lint": {"secretscan", "security"},
        "llmreview": {"secretscan", "security", "lint"},
    }
    assert jobs["secretscan"]["if"] == "inputs.enable-secret-scan"
    assert jobs["security"]["if"] == "inputs.enable-security"
    scans = (
        "!cancelled() && "
        "(!inputs.enable-secret-scan || needs.secretscan.result == 'success') && "
        "(!inputs.enable-security || needs.security.result == 'success')"
    )
    assert " ".join(jobs["lint"]["if"].split()) == "${{ " + scans + " }}"
    assert " ".join(jobs["llmreview"]["if"].split()) == (
        "${{ inputs.enable-llm-review && "
        + scans
        + " && needs.lint.result == 'success' && github.event_name == 'pull_request' }}"
    )
    for job in jobs.values():
        assert not job.get("continue-on-error")


def test_generic_calls_and_secret_boundary():
    jobs = _jobs(_load("generic-checks.yml"))
    for key in ("secretscan", "security", "lint"):
        assert jobs[key]["permissions"] == {"contents": "read"}
        assert "secrets" not in jobs[key]
    ref = {"toolkit-ref": "${{ inputs.toolkit-ref }}"}
    assert jobs["secretscan"]["uses"] == "./.github/workflows/secret-scan.yml"
    assert jobs["secretscan"]["with"] == ref
    assert jobs["security"]["uses"] == "./.github/workflows/security.yml"
    assert jobs["security"]["with"] == {
        **ref,
        "scan-paths": "${{ inputs.scan-paths }}",
        "enable-semgrep": "${{ inputs.enable-semgrep }}",
        "enable-pip-audit": False,
    }
    judge = jobs["llmreview"]
    assert judge["uses"] == "./.github/workflows/llm-pr-review.yml"
    assert judge["with"] == {
        **ref,
        "config-path": "${{ inputs.config-path }}",
        "batch-budget-chars": "${{ inputs.batch-budget-chars }}",
    }
    assert judge["secrets"] == {
        "openrouter-api-key": "${{ secrets.openrouter-api-key }}",
        "judge-token": "${{ secrets.judge-token }}",
    }


def test_generic_lint_runs_at_root_and_propagates_failure(tmp_path):
    lint = _jobs(_load("generic-checks.yml"))["lint"]
    checkout, run = lint["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["if"] == "inputs.lint-command != ''"
    assert checkout["with"] == {"persist-credentials": False}
    assert "if" not in run and "working-directory" not in run
    assert not run.get("continue-on-error")
    assert run["env"] == {"LINT_COMMAND": "${{ inputs.lint-command }}"}
    (tmp_path / "query.sql").write_text("SELECT 1;")
    for command, expected in [
        ("", 0),
        ("[[ -s query.sql ]]", 0),
        ("exit 7", 7),
        ("false | true", 1),
    ]:
        result = subprocess.run(
            ["bash", "-c", run["run"]],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "LINT_COMMAND": command},
        )
        assert result.returncode == expected, command


def test_generic_canary_requires_real_detection(tmp_path):
    job = _jobs(_load("composite-canary.yml"))["generic"]
    assert job["uses"] == "./.github/workflows/generic-checks.yml"
    assert job["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert "secrets" not in job and "if" not in job
    inputs = job["with"]
    assert inputs == {
        "toolkit-ref": "${{ github.sha }}",
        "enable-llm-review": False,
        "scan-paths": "fixtures/generic",
        "lint-command": inputs["lint-command"],
    }
    root = WORKFLOWS.parent.parent
    (tmp_path / "fixtures").symlink_to(root / "fixtures", target_is_directory=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    scanner = scripts / "secret_scan.py"
    scanner.write_bytes((root / "scripts" / scanner.name).read_bytes())
    command = ["bash", "-c", inputs["lint-command"]]
    subprocess.run(command, cwd=tmp_path, check=True)
    # A scanner that accepts everything must fail the planted-marker control.
    scanner.write_text("raise SystemExit(0)\n")
    assert subprocess.run(command, cwd=tmp_path).returncode != 0


# ---------------------------------------------------------------------------
# Self-test harness + composite canary (D-0019)
# ---------------------------------------------------------------------------


def test_ci_self_test_runs_micro_workflows_not_the_composite():
    """ci.yml is a self-test harness against the PR commit — it must not
    call the composite: this repo is Python-only and the composite's JS
    gate group defaults OFF (D-0013), so the called composite would render
    three permanent Skipped checks on every toolkit PR."""
    raw = (WORKFLOWS / "ci.yml").read_text()
    assert "pr-checks.yml" not in raw, "ci.yml must not reference the composite"
    jobs = _jobs(_load("ci.yml"))
    expected = {
        "lint": "lint.yml",
        "test": "test.yml",
        "security": "security.yml",
        "secretscan": "secret-scan.yml",
        "llmreview": "llm-pr-review.yml",
    }
    assert set(jobs) == set(expected), f"unexpected ci.yml jobs: {sorted(jobs)}"
    for job_id, workflow in expected.items():
        assert jobs[job_id]["uses"] == f"./.github/workflows/{workflow}", job_id
    for job_id in ("lint", "test", "security", "secretscan"):
        assert "if" not in jobs[job_id], (
            f"{job_id} must run unconditionally — a disabled job renders as Skipped"
        )


def test_ci_llm_review_gated_by_deterministic_gates_and_fork_guard():
    """D-0001 cost gate + fork guard on the direct caller: the judges start
    only when every deterministic gate is green (default needs success()
    semantics — ci.yml has no gate toggles, so the composite's
    success-or-skipped clauses have nothing to tolerate) and only for
    same-repo PRs (fork PRs cannot access repository secrets)."""
    llm = _jobs(_load("ci.yml"))["llmreview"]
    assert llm["needs"] == ["lint", "test", "security", "secretscan"]
    condition = str(llm["if"])
    guard = "github.event.pull_request.head.repo.full_name == github.repository"
    assert guard in condition, "llmreview must be fork-guarded"


def test_ci_dogfoods_the_head_sha_in_implementation_checkouts():
    """D-0007 on the direct caller: secret-scan and the judges must check
    out THIS PR's implementation, not a published tag."""
    for job_id in ("secretscan", "llmreview"):
        with_ = _jobs(_load("ci.yml"))[job_id]["with"]
        assert "${{ github.event.pull_request.head.sha }}" == with_["toolkit-ref"], (
            f"ci.yml {job_id} must dogfood the PR's implementation"
        )


def test_ci_llm_review_dogfoods_the_tokenless_default():
    """D-0005: the tokenless path (github.token → comment review) is the
    documented default contract, so this repository's own PRs must run it —
    exactly one judge secret is forwarded and judge-token is deliberately
    absent. A re-added PAT would silently stop dogfooding what the docs
    promise consumers."""
    secrets = _jobs(_load("ci.yml"))["llmreview"]["secrets"]
    assert secrets == {"openrouter-api-key": "${{ secrets.OPENROUTER_API_KEY }}"}, (
        f"ci.yml must dogfood the tokenless path, got secrets {sorted(secrets)}"
    )


def test_self_check_lints_and_measures_the_judge_package():
    """D-0017: ruff/mypy/coverage run against the importable package too —
    the judge implementation left scripts/, so a scripts-only self-check
    would leave the moved code unlinted and unmeasured."""
    jobs = _jobs(_load("ci.yml"))
    for job_id, key in (("lint", "lint-paths"), ("test", "cov-paths")):
        paths = str(jobs[job_id]["with"][key]).split()
        assert "quality_gates_toolkit" in paths, f"ci.yml {key} must cover the package"
        assert "scripts" in paths, f"ci.yml {key} must keep covering scripts/"


def test_composite_canary_triggers_on_schedule_and_dispatch_only():
    """The canary must never add a check to a pull request — PR-event
    composite runs are the consumers' business; the canary exists so the
    nightly and pre-release path exercises the composite without touching
    PR checks lists (D-0019)."""
    triggers = _triggers(_load("composite-canary.yml"))
    assert set(triggers) == {"schedule", "workflow_dispatch"}, (
        f"canary triggers must be schedule+dispatch, got {sorted(triggers)}"
    )


def test_composite_canary_runs_the_composite_with_judges_disabled():
    jobs = _jobs(_load("composite-canary.yml"))
    assert set(jobs) == {"canary", "generic"}
    job = jobs["canary"]
    with_ = job["with"]
    assert job["uses"] == "./.github/workflows/pr-checks.yml"
    assert with_["enable-llm-review"] is False, (
        "an unattended canary must never spend judge tokens"
    )
    assert with_["toolkit-ref"] == "${{ github.sha }}", (
        "the canary must exercise the default-branch tip, not a published tag"
    )
    assert "coverage-floor" in with_, "coverage-floor is a REQUIRED composite input"
    permissions = job["permissions"]
    assert permissions == {"contents": "read", "pull-requests": "write"}, (
        "canary must grant pull-requests: write (static escalation validation"
        " startup-fails the call without it, even for the skipped judge job)"
    )


def test_ci_carries_the_coverage_floor_policy():
    """D-0004: coverage-floor is a REQUIRED policy input — the direct
    caller keeps stating it explicitly (migrated from the composite call)."""
    with_ = _jobs(_load("ci.yml"))["test"]["with"]
    assert "coverage-floor" in with_, "ci.yml test job must state the coverage floor"


def test_micro_workflows_use_least_privilege_permissions():
    for name in MICRO_WORKFLOWS:
        if name == "llm-pr-review.yml":
            # The only workflow allowed to write (posts PR reviews).
            continue
        permissions = _load(name).get("permissions")
        assert permissions == {"contents": "read"}, name
    # Only the review workflow may write.
    llm_permissions = _load("llm-pr-review.yml")["permissions"]
    assert llm_permissions == {"contents": "read", "pull-requests": "write"}
    # Language and generic composites: only the judges can write.
    for name in (*LANGUAGE_COMPOSITES, "generic-checks.yml"):
        assert _load(name).get("permissions") == {"contents": "read"}, name
        llm = _jobs(_load(name))["llmreview"]
        assert llm["permissions"] == {"contents": "read", "pull-requests": "write"}, (
            name
        )


# ---------------------------------------------------------------------------
# Public pre-commit hook interface (README "Pre-commit hook")
# ---------------------------------------------------------------------------


def test_pre_commit_hooks_file_declares_secret_scan():
    hooks_path = WORKFLOWS.parent.parent / ".pre-commit-hooks.yaml"
    assert hooks_path.exists(), "remote hook consumers need .pre-commit-hooks.yaml"
    with hooks_path.open() as f:
        hooks = yaml.safe_load(f)
    assert isinstance(hooks, list) and hooks, "must declare at least one hook"
    hook = next((h for h in hooks if h.get("id") == "secret-scan"), None)
    assert hook is not None, "hook id 'secret-scan' must exist (README quick start)"
    assert hook.get("entry") == "secret-scan"
    assert hook.get("language") == "python"
    assert hook.get("language_version") == "python3.12"
    assert hook.get("pass_filenames") is False
    assert hook.get("always_run") is True


def test_pre_commit_hooks_declare_js_gates():
    """D-0012: the js-* hooks run the same fixed scripts as the workflows —
    system language (consumer's npm + node_modules), full-project scope."""
    hooks_path = WORKFLOWS.parent.parent / ".pre-commit-hooks.yaml"
    with hooks_path.open() as f:
        hooks = yaml.safe_load(f)
    expected = {
        "js-typecheck": "npm run typecheck",
        "js-test": "npm test",
        "js-lint": "npm run lint",
    }
    for hook_id, entry in expected.items():
        hook = next((h for h in hooks if h.get("id") == hook_id), None)
        assert hook is not None, f"hook id '{hook_id}' must exist (D-0012)"
        assert hook.get("entry") == entry
        assert hook.get("language") == "system"
        assert hook.get("pass_filenames") is False
        assert hook.get("always_run") is True


def test_pre_commit_hooks_declare_python_tool_hooks():
    """D-0016: the Python tool hooks split by version ownership — mypy runs
    from the consumer environment (system, advisory), semgrep/pip-audit run
    in pre-commit's isolated env at toolkit-pinned versions."""
    hooks_path = WORKFLOWS.parent.parent / ".pre-commit-hooks.yaml"
    with hooks_path.open() as f:
        hooks = yaml.safe_load(f)
    mypy_hook = next((h for h in hooks if h.get("id") == "mypy"), None)
    assert mypy_hook is not None, "hook id 'mypy' must exist (D-0016)"
    assert mypy_hook.get("entry") == "mypy"
    assert mypy_hook.get("language") == "system"
    assert mypy_hook.get("pass_filenames") is False
    assert mypy_hook.get("always_run") is True
    pinned = {
        "semgrep": ("semgrep-scan", ["semgrep==1.177.0"]),
        "pip-audit": ("pip-audit", ["pip-audit==2.10.1"]),
    }
    for hook_id, (entry, deps) in pinned.items():
        hook = next((h for h in hooks if h.get("id") == hook_id), None)
        assert hook is not None, f"hook id '{hook_id}' must exist (D-0016)"
        assert hook.get("entry") == entry
        assert hook.get("language") == "python"
        assert hook.get("language_version") == "python3.12"
        assert hook.get("additional_dependencies") == deps, (
            f"{hook_id} must pin {deps[0]} exactly (bump via toolkit release)"
        )
        assert hook.get("pass_filenames") is False
        assert hook.get("always_run") is True


def test_judge_prefetch_installs_the_parser_pack_exercised_by_ci():
    import tomllib

    import tree_sitter_language_pack as pack

    with (WORKFLOWS.parent.parent / "pyproject.toml").open("rb") as f:
        dev = tomllib.load(f)["project"]["optional-dependencies"]["dev"]
    (pin,) = [dep for dep in dev if dep.startswith("tree-sitter-language-pack==")]
    (judge,) = _jobs(_load("llm-pr-review.yml")).values()
    (prefetch,) = [
        s for s in judge["steps"] if s.get("if") == "inputs.prefetch-tree-sitter"
    ]
    assert f"pip install -q {pin}" in prefetch["run"].splitlines()
    assert callable(pack.get_parser) and callable(pack.prefetch)
    assert callable(pack.downloaded_languages)


def test_pyproject_is_installable_and_exposes_secret_scan_script():
    import tomllib

    pyproject = WORKFLOWS.parent.parent / "pyproject.toml"
    assert pyproject.exists()
    with pyproject.open("rb") as f:
        data = tomllib.load(f)
    # `language: python` remote hooks are installed via pip — the package
    # must be buildable.
    assert data["build-system"]["build-backend"] == "setuptools.build_meta"
    # The hook entry point must resolve to a real console script.
    assert data["project"]["scripts"]["secret-scan"] == "scripts.secret_scan:main"
    # D-0025: the semgrep hook entry is a console script too, so the hook env
    # and security.yml run the same module.
    assert data["project"]["scripts"]["semgrep-scan"] == "scripts.semgrep_scan:main"
    assert "scripts" in data["tool"]["setuptools"]["packages"]
    # D-0017: the importable judge package ships in the same distribution.
    assert "quality_gates_toolkit" in data["tool"]["setuptools"]["packages"]
    # The version field tracks the release train (annotated tags vX.Y.Z):
    # bump it together with the toolkit-ref pin sites in the release PR.
    # Mirrors the hardcoded-tag discipline of the toolkit-ref contract test.
    assert data["project"]["version"] == "1.10.0"


# ---------------------------------------------------------------------------
# D-0025: Semgrep ruleset-fetch policy on both surfaces
# ---------------------------------------------------------------------------


def _run_steps(name: str) -> list[str]:
    return [
        step["run"]
        for job in _jobs(_load(name)).values()
        for step in job.get("steps", [])
        if step.get("run")
    ]


def test_security_gate_runs_the_semgrep_wrapper_from_the_toolkit_checkout():
    """D-0025: the CI surface of the fetch policy is the toolkit's own
    wrapper, taken from the toolkit checkout — never a second, YAML-local
    implementation of the same retry."""
    semgrep_step = next(run for run in _run_steps("security.yml") if "semgrep" in run)
    assert "../toolkit/scripts/semgrep_scan.py" in semgrep_step
    assert '--config="${SEMGREP_CONFIG:-auto}" --error' in semgrep_step
    assert "semgrep scan" not in semgrep_step, (
        "the raw semgrep invocation bypasses the retry policy"
    )


def _hook_scanner_pin(hook_id: str) -> str:
    """The exact `name==version` a language:python hook installs."""
    hooks_path = WORKFLOWS.parent.parent / ".pre-commit-hooks.yaml"
    hooks = yaml.safe_load(hooks_path.read_text())
    hook = next(h for h in hooks if h.get("id") == hook_id)
    deps = hook["additional_dependencies"]
    assert len(deps) == 1, f"{hook_id} must pin exactly one scanner, got {deps}"
    return deps[0]


def test_security_gate_pins_the_scanners_to_the_hook_versions():
    """D-0029: one engine on both surfaces. pre-commit needs literal pins and
    a workflow cannot import them, so the EQUALITY is the contract — each
    `additional_dependencies` pin in .pre-commit-hooks.yaml must equal the
    version `security.yml` installs for CI."""
    env = _jobs(_load("security.yml"))["security"]["env"]
    env_var = {"semgrep": "SEMGREP_VERSION", "pip-audit": "PIP_AUDIT_VERSION"}
    for hook_id, var in env_var.items():
        name, _, version = _hook_scanner_pin(hook_id).partition("==")
        assert name == hook_id, f"unexpected hook package: {name}"
        assert version, f"the {hook_id} hook must pin an exact version"
        assert env[var] == version, (
            f"{hook_id}: security.yml installs {env[var]}, the hook installs "
            f"{version} — bump both in one commit (D-0029)"
        )


def test_security_gate_installs_the_pinned_scanner_versions():
    """A pinned env var nobody reads pins nothing: the install steps must
    consume the job's version variables. Installing the bare package name —
    the pre-D-0029 shape — resolves whatever the index holds that day, so
    local and CI silently diverge."""
    env = _jobs(_load("security.yml"))["security"]["env"]
    semgrep_step = next(run for run in _run_steps("security.yml") if "semgrep" in run)
    pip_audit_step = next(
        run for run in _run_steps("security.yml") if "pip-audit" in run
    )
    assert 'pip install -q "semgrep==${SEMGREP_VERSION}"' in semgrep_step
    assert 'pip install -q "pip-audit==${PIP_AUDIT_VERSION}"' in pip_audit_step
    assert {"SEMGREP_VERSION", "PIP_AUDIT_VERSION"} <= set(env)


def test_security_gate_exposes_the_semgrep_config_input():
    """D-0029 AC-3: consumers align the CI ruleset with the ruleset their
    local hook runs, so the config is an input (default `auto`) rather than
    hardcoded YAML."""
    inputs = _call_inputs(_load("security.yml"))
    assert inputs["semgrep-config"]["default"] == "auto"


def test_security_gate_routes_consumer_inputs_through_the_environment():
    """Hardening the security judge asked for: a consumer-supplied value must
    never be interpolated into the `run:` script. `${{ inputs.x }}` inlined
    there is a template-injection surface — a caller mapping untrusted
    context into the input can break out of the argument and execute shell
    on the runner. The values reach the shell as env vars instead, with the
    single-valued config expanded quoted and the space-separated paths list
    expanded unquoted (word splitting is the contract; parameter expansion
    is not re-scanned for shell operators)."""
    job = _jobs(_load("security.yml"))["security"]
    step = next(s for s in job["steps"] if "semgrep" in s["name"].lower())
    assert step["env"]["SEMGREP_CONFIG"] == "${{ inputs.semgrep-config }}"
    assert step["env"]["SCAN_PATHS"] == "${{ inputs.scan-paths }}"
    assert "${{ inputs." not in step["run"], (
        "no consumer input may be inlined into a run: script"
    )
    assert '$SCAN_PATHS --config="${SEMGREP_CONFIG:-auto}"' in step["run"]


def test_composites_forward_the_semgrep_config_to_the_security_gate():
    """Both entry points forward the knob: a composite caller is the
    documented default consumer (D-0020), and the parity promise is
    unreachable for it if the composite swallows the input."""
    for name in ("python-checks.yml", "pr-checks.yml"):
        inputs = _call_inputs(_load(name))
        assert inputs["semgrep-config"]["default"] == "auto", name
        job = _jobs(_load(name))["security"]
        assert job["with"]["semgrep-config"] == "${{ inputs.semgrep-config }}", name


def test_security_gate_takes_the_wrapper_ref_as_an_input():
    """The wrapper ships with the toolkit, so security.yml needs the same
    toolkit-ref contract as the other toolkit-executing micro-workflows."""
    inputs = _call_inputs(_load("security.yml"))
    assert inputs["toolkit-ref"]["default"] == "v1.10.0"


def test_composites_forward_toolkit_ref_to_the_security_gate():
    for name in ("python-checks.yml", "pr-checks.yml"):
        job = _jobs(_load(name))["security"]
        assert job["with"]["toolkit-ref"] == "${{ inputs.toolkit-ref }}", name


def test_hook_and_security_gate_share_one_semgrep_implementation():
    """D-0025 AC ("applied identically to the hook and to security.yml"),
    pinned structurally: the hook's console script and the workflow's file
    path both resolve to scripts/semgrep_scan.py, so a change to the retry
    policy reaches both surfaces in one commit."""
    import tomllib

    hooks_path = WORKFLOWS.parent.parent / ".pre-commit-hooks.yaml"
    hooks = yaml.safe_load(hooks_path.read_text())
    hook = next(h for h in hooks if h.get("id") == "semgrep")
    with (WORKFLOWS.parent.parent / "pyproject.toml").open("rb") as f:
        console_scripts = tomllib.load(f)["project"]["scripts"]
    assert hook["entry"] in console_scripts, (
        "the hook entry must be a console script the hook env can run"
    )
    entry_point = console_scripts[hook["entry"]]
    module_file = entry_point.split(":")[0].replace(".", "/") + ".py"
    semgrep_step = next(run for run in _run_steps("security.yml") if "semgrep" in run)
    assert module_file in semgrep_step


# ---------------------------------------------------------------------------
# Workflow script injection (D-0029 / #89)
# ---------------------------------------------------------------------------

# The untrusted families, as literal prefixes. `${{ ... }}` is substituted
# into a `run:` body BEFORE the shell parses it, so an inlined value is
# arbitrary shell source at execution time: `inputs.*` (a caller may wire
# untrusted context into one), `github.event*` (the event payload) and
# `github.head_ref` (a fork's branch name). Workflow-controlled expressions —
# `github.sha`, `github.base_ref`, `github.repository`, `env.*`,
# `steps.*.outputs.*` — stay allowed: flagging them would be a false positive,
# and the first false positive is how such a sweep gets disabled.
UNTRUSTED_RUN_INTERPOLATION = re.compile(
    re.escape("${{")
    + r"[ \t]*(?:inputs[.]|github[.]event|github[.]head_ref)[^}]*"
    + re.escape("}}")
)


def test_the_injection_sweep_matches_only_the_untrusted_families():
    """A pattern that matches nothing — or one that matches everything — makes
    the sweep below vacuous in one direction. Pin the boundary: every
    untrusted family matches, and no workflow-controlled expression does."""
    guarded = [
        "${{ inputs.lint-paths }}",
        "${{inputs.coverage-floor}}",
        "${{ github.event.pull_request.base.sha }}",
        "${{ github.head_ref }}",
    ]
    allowed = [
        "${{ github.base_ref }}",
        "${{ github.sha }}",
        "${{ github.repository }}",
        "${{ env.RUFF_VERSION }}",
        "${{ steps.x.outputs.y }}",
        "${{ runner.os }}",
    ]
    for expr in guarded:
        assert UNTRUSTED_RUN_INTERPOLATION.search(expr), f"must guard {expr}"
    for expr in allowed:
        assert not UNTRUSTED_RUN_INTERPOLATION.search(expr), f"must allow {expr}"


def _step(wf_name: str, job_id: str, name_fragment: str) -> dict[str, Any]:
    steps = _jobs(_load(wf_name))[job_id]["steps"]
    return next(step for step in steps if name_fragment in step["name"])


def test_no_run_script_interpolates_untrusted_context():
    """The durable half of #89: the class is fixed once, and this fails the
    build when the next workflow edit reintroduces it. A `run:` body is shell
    source, so an untrusted expression in it means command execution on the
    runner with the job's token and secrets in scope."""
    bodies = [
        (path.name, script)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for script in _run_steps(path.name)
    ]
    assert bodies, "the sweep must actually find run: scripts"
    offenders = [
        f"{name}: {match}"
        for name, script in bodies
        for match in UNTRUSTED_RUN_INTERPOLATION.findall(script)
    ]
    assert offenders == [], (
        "untrusted context is interpolated into run: script text; route it "
        f"through a step env: variable instead (D-0029): {offenders}"
    )


def test_the_run_script_sweep_covers_every_shell_workflow():
    """A sweep that silently reads nothing passes unconditionally, so the
    coverage is pinned here — and so is its deliberate limit: `with:` / `env:`
    / `if:` hold values, not script text, and keep interpolating."""
    swept = {path.name for path in WORKFLOWS.glob("*.yml") if _run_steps(path.name)}
    assert swept >= {
        "diff-coverage.yml",
        "js-lint.yml",
        "js-test.yml",
        "js-typecheck.yml",
        "lint.yml",
        "llm-pr-review.yml",
        "secret-scan.yml",
        "security.yml",
        "test.yml",
    }, swept
    with_ = _jobs(_load("pr-checks.yml"))["lint"]["with"]
    assert with_["lint-paths"] == "${{ inputs.lint-paths }}", (
        "with: blocks are values; the guard must not be widened to them"
    )


def test_list_inputs_reach_the_shell_as_unquoted_env_expansions():
    """D-0029 point 4 applied to every site (#89). A space-separated list
    input arrives as ONE env variable expanded UNQUOTED: word splitting is
    its documented contract and shell parameter expansion is not re-scanned
    for shell operators, so the injection vector closes while the list
    semantics survive. Quoting it would collapse a multi-path value into a
    single argument."""
    # (workflow, job, step-name fragment, env variable, value, expansion)
    sites = [
        (
            "lint.yml",
            "lint",
            "Install caller project",
            "EXTRA_PIP_PACKAGES",
            "${{ inputs.extra-pip-packages }}",
            "for pkg in $EXTRA_PIP_PACKAGES; do",
        ),
        (
            "lint.yml",
            "lint",
            "Ruff lint",
            "LINT_PATHS",
            "${{ inputs.lint-paths }}",
            "ruff check $LINT_PATHS",
        ),
        (
            "lint.yml",
            "lint",
            "Ruff format check",
            "LINT_PATHS",
            "${{ inputs.lint-paths }}",
            "ruff format --check $LINT_PATHS",
        ),
        (
            "lint.yml",
            "lint",
            "Mypy typecheck",
            "LINT_PATHS",
            "${{ inputs.lint-paths }}",
            "mypy $LINT_PATHS",
        ),
        (
            "test.yml",
            "test",
            "Install dependencies",
            "EXTRA_PIP_PACKAGES",
            "${{ inputs.extra-pip-packages }}",
            "for pkg in $EXTRA_PIP_PACKAGES; do",
        ),
        (
            "test.yml",
            "test",
            "Run pytest with coverage",
            "COV_PATHS",
            "${{ inputs.cov-paths }}",
            "for path in $COV_PATHS; do",
        ),
        (
            "llm-pr-review.yml",
            "llm-pr-review",
            "Run PR review judges",
            "DIFF_EXCLUDE",
            "${{ inputs.diff-exclude }}",
            "for p in $DIFF_EXCLUDE; do",
        ),
    ]
    for wf_name, job_id, fragment, var, value, expansion in sites:
        step = _step(wf_name, job_id, fragment)
        where = f"{wf_name}: {fragment}"
        assert step["env"][var] == value, f"{where} must take {var} from env"
        assert expansion in step["run"], f"{where} must expand {var} unquoted"
        assert f"${{{var}}}" not in step["run"], (
            f"{where} must not quote the list — word splitting is its contract"
        )
    # `extra-pip-packages` carries the single token `none` to mean "no extra
    # packages"; an empty input yields zero words either way.
    for wf_name, job_id, fragment in (
        ("lint.yml", "lint", "Install caller project"),
        ("test.yml", "test", "Install dependencies"),
    ):
        script = _step(wf_name, job_id, fragment)["run"]
        assert 'if [ "$pkg" = "none" ]; then continue; fi' in script, (
            f"{wf_name}: the single-token `none` skip must survive"
        )


def test_single_values_reach_the_shell_as_quoted_env_expansions():
    """A single value is expanded quoted so an embedded space stays one
    argument (#89). `coverage-floor` is a number-typed input: env variables
    are strings and pytest parses the same token either way — the point is the
    uniform route, not a type check."""
    pytest_step = _step("test.yml", "test", "Run pytest with coverage")
    assert pytest_step["env"]["COVERAGE_FLOOR"] == "${{ inputs.coverage-floor }}"
    assert '--cov-fail-under="${COVERAGE_FLOOR}"' in pytest_step["run"]

    gate = _step("diff-coverage.yml", "diff-coverage", "Run diff coverage gate")
    assert gate["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert '--base="${BASE_SHA}"' in gate["run"]
