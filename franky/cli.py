"""Franky CLI: wire config -> task -> prompt -> container -> PR-URL.

The primary caller is an LLM/agent, so the machine contract is load-bearing: `build` and
`iterate` raise typed FrankyError subclasses (config/task/jira/docker), each carrying a stable
exit code, and a single outer handler emits either a `--json` error object (stdout) or a prose
line (stderr) and exits with that code. Successful runs emit a `--json` result object or a bare
PR URL. Autonomous run output and stored transcripts are redacted before release. Explicit
operator commands can reveal local configuration. Interactive prompts fail fast in a non-TTY.
"""

from __future__ import annotations

import json
import io
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path

import click

from . import baseref, franky_version, skillreview
from .transcript import Transcript, Redactor, chunks, open_secure
from ._install import detect_install
from .config import (
    GH_LOGIN_VAR,
    GH_TOKEN_VAR,
    REDACT_TOKEN,
    RUNTIME_VAR,
    RUNTIMES,
    TASK_SECRET_NAMES,
    TASK_SECRET_VARS_VAR,
    Config,
    RepoSetup,
    load_config,
    parse_task_secret_names,
    redact,
    repo_allowed,
    resolve_runtime,
)
from .decompose import build_plan_result, parse_decomposition
from .diagnosis import build_diagnosis_result, parse_diagnosis
from .economics import Usage, format_economics, parse_usage
from .container import (
    CONTAINER_TIMEOUT_CODE,
    FALLBACK_TIMEOUT_SECS,
    codex_auth_login,
    codex_auth_logout,
    codex_auth_status,
    FRANKY_IMAGE_VAR,
    FRANKY_PROXY_IMAGE_VAR,
    DEFAULT_GHCR_REPO,
    GHCR_REPO_VAR,
    PULL_TIMEOUT_SECS,
    REPO_SETUP_BIN,
    capture_diagnostics,
    ensure_image_available,
    fallback_image,
    list_local_images,
    local_engines,
    pull_in_background,
    resolve_image,
    run_in_container,
)
from . import hostrun, jobs, snapshot, threads
from .container import container_running, container_state, deliver_steer, reap_run, run_names
from .engine import (
    CLAUDE_TOKEN_VAR,
    CODEX_SUBSCRIPTION_VAR,
    ENGINES,
    PI_PROVIDER_VARS,
    codex_auth_volume,
    opencode_provider,
    resolve_engine,
    tool_name,
)
from . import atlassian
from .github import run_gh
from .idempotency import (
    CONTENT_FILE_MAX_BYTES,
    fetch_pr_head_sha,
    fetch_repo_file,
    fetch_signoff_content_rules,
    fetch_signoff_globs,
    find_open_pr,
    repo_is_private,
)
from .jira import (
    extract_jira_keys,
    fetch_jira_comments,
    fetch_jira_issue,
    jira_cli,
    jira_configured,
    jira_secret_strings,
)
from . import setups
from .profile import (
    PROFILE_CATEGORIES,
    PROFILE_FILE_CATEGORIES,
    build_bundle,
    claude_mcp_config_path,
    container_path,
    codex_mcp_overrides,
    load_profile,
    new_repo_marker,
    profile_file_path,
    profile_path,
    read_profile_raw,
    read_setups_raw,
    resolve_mcp_credentials,
    scan_profile_files,
    validate_mcp_engine,
    write_profile,
)
from .prompt import (
    ATLASSIAN_TOOLS_BLOCK,
    build_decompose_prompt,
    build_diagnose_prompt,
    build_iterate_prompt,
    build_plan_prompt,
    build_prompt,
    build_replay_prompt,
    build_resume_prompt,
    build_review_pr_prompt,
    build_skill_review_prompt,
    build_setup_block,
    task_slug,
    workspace_clone_dir,
)
from .reviewpr import (
    APPROVE_MARKER,
    MAX_REPLY_CHARS,
    MAX_THREAD_PAGES,
    RESOLVE_MUTATION,
    UNRESOLVE_MUTATION,
    _APPROVE_MARKERS,
    SKILL_THREADS_QUERY,
    THREADS_QUERY,
    build_body_only_payload,
    build_review_findings,
    build_review_payload,
    commentable_lines,
    content_signoff,
    human_signoff_required,
    match_prior_threads,
    parse_review_findings,
    render_review_body,
    reply_body,
    review_event,
    footer_version,
    review_footer,
    signoff_reason,
    signoff_text,
    thread_reply_target,
    verify_accepted,
)
from .result import (
    EXIT_AGENT,
    EXIT_CONFIG,
    EXIT_NETWORK,
    EXIT_SUCCESS,
    EXIT_TASK_REJECTED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    AuthError,
    ConfigError,
    DockerError,
    FrankyError,
    ImagePullTimeout,
    UsageLimit,
    NetworkError,
    TaskRejected,
    build_error,
    build_result,
)
from .security import TASK_APPARMOR
from .schema import build_schema
from .task import (
    GH_PR_RE,
    PROSE_MAX_CHARS,
    TaskSpec,
    parse_pr_task,
    parse_review_pr_task,
    parse_task,
)
from .update_check import force_update, maybe_auto_update
from .userconfig import (
    SECRET_KEYS,
    SETTABLE_KEYS,
    config_file_path,
    load_config_file,
    mask_value,
    read_config_file,
    set_value,
    unset_value,
    write_config_file,
)

# Shape for `review-pr --expected-head-sha` - a bare git SHA, 7-40 hex chars (mirrors the
# bridge's own `_SHA_RE` shape check, which Franky re-validates independently since
# this CLI is also reachable directly, not only via the bridge).
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_RESULT_FINDING_KEYS = (
    "title",
    "body",
    "evidence",
    "impact",
    "fix",
    "severity",
    "file",
    "line",
    "start_line",
)
# `review-pr --at-sha/--diff-base`: a full lowercase 40-hex commit (never an abbreviation).
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

FRANKY_VERBOSE_VAR = "FRANKY_VERBOSE"
# `franky gh` subprocess watchdog. A default cap honors the never-hang guarantee for the
# autonomous agent caller (a stalled `gh api` or a `gh run watch` must not wedge the caller
# forever); FRANKY_GH_TIMEOUT overrides it and 0 disables the cap for deliberately long-lived
# commands. This is a safety watchdog, not a capability limit - full gh power is unchanged.
FRANKY_GH_TIMEOUT_VAR = "FRANKY_GH_TIMEOUT"
_GH_DEFAULT_TIMEOUT = 120.0
# Cap on the redacted task summary stored in a run record (issue #63) - a handle for `jobs`,
# not the full prompt. Redact runs on the FULL string before this truncation.
_JOB_TASK_SUMMARY_MAX = 200

# Build statuses a `--retry` build may retry (issue #64 #5). pr_opened is success; config/auth/
# docker/task failures raise a FrankyError BEFORE the attempt loop, so they never reach here.
_RETRYABLE_STATUSES = frozenset({"timeout", "agent_error", "no_pr", "no_changes"})

# Default time budget for a `job diagnose` pass (seconds). Diagnosis is a read-only summarization
# of an existing transcript, not agentic work, and `--retry` fires it automatically, so it caps
# far below build's 1800s default. `--max-duration` overrides it on the standalone command.
_DIAGNOSE_DEFAULT_TIMEOUT = 300

# Bound on the audit trail (issue #72): a run that gets steered many times should not grow its
# record file unbounded - the last _STEER_NOTES_MAX corrections are plenty for a post-hoc look.
_STEER_NOTES_MAX = 20

# Run commands whose prompt carries the steer convention (see prompt.py's _STEER_CONVENTION), so
# the agent actually polls the mailbox. A diagnose/plan run never polls it, so `job attach` refuses
# those up front rather than reporting a misleading "delivered" success (issue #72).
_STEERABLE_COMMANDS = frozenset({"build", "replay", "resume", "iterate"})


def _stdin_is_interactive() -> bool:
    """True when stdin is a TTY (a human can answer a prompt).

    Wrapped in a module function so tests can monkeypatch it without touching sys.stdin.
    Every blocking prompt guards on this. This includes plan approval, config/profile wizards,
    secret input, job steering, and `build -` stdin. A non-TTY run fails fast with exit 2.
    """
    return sys.stdin.isatty()


def _read_task_input(task_input: tuple[str, ...]) -> str:
    """Resolve the positional task argument, handling the `-` stdin convention.

    `<cmd> - --repo ...` reads the prose task from stdin. A TTY on `-` would block forever,
    so fail fast (never-hang, exit 2) rather than hang. Shared by `build` and `plan` so the
    stdin contract is identical across both.
    """
    if task_input == ("-",):
        if _stdin_is_interactive():
            raise FrankyError(
                "this command reads the task from stdin, but stdin is a TTY - pipe the task "
                "in or pass it as an argument",
                code=EXIT_USAGE,
                kind="interactive_input_required",
                hint="pipe a task into stdin or pass it as an argument",
            )
        return sys.stdin.read().strip()
    return " ".join(task_input)


def _resolve_task_spec(
    task_input_str: str,
    repo: str | None,
    engine: str | None,
    env: dict,
) -> tuple[Config, TaskSpec, str, list[str]]:
    """Run the shared config + task-parse + JIRA-fetch preamble; return (cfg, spec, branch, secrets).

    Factors out the body `build` and `plan` share so the allowlist gate, fail-closed config,
    JIRA fetch, and host-predicted branch are identical across both commands. Each underlying
    call already raises the right typed FrankyError (ConfigError/AuthError/TaskRejected/
    NetworkError); those re-raise untouched and only a residual plain ValueError is wrapped.

    The branch is computed BEFORE the JIRA fetch mutates spec.text on purpose: for a jira
    spec the slug keys on the bare KEY (stable), not the fetched body, so the host-predicted
    branch matches what build_prompt pins and what the idempotency pre-check looks up. `plan`
    ignores the branch (it builds nothing).
    """
    # Inject user config file values into env via setdefault (process env wins). A malformed
    # file -> ConfigError (exit 3) so --json gets the right code + JSON error.
    try:
        load_config_file(env)
    except FrankyError:
        raise
    except ValueError as exc:
        raise ConfigError(f"config file error: {exc}") from exc

    try:
        cfg = load_config(engine, env)
        secrets = cfg.secret_values()
        spec = parse_task(task_input_str, repo, cfg.allowed_repos)
        branch = f"franky/{task_slug(spec)}"
        if spec.source == "jira":
            # Fetch the JIRA issue host-side (the container has no JIRA creds or egress).
            body = fetch_jira_issue(spec.text, env)
            spec = dc_replace(spec, text=body[:PROSE_MAX_CHARS].strip())
    except FrankyError:
        raise
    except ValueError as exc:
        raise NetworkError(redact(str(exc), cfg_secrets_safe())) from exc
    return cfg, spec, branch, secrets


def _emit_error(exc: FrankyError, as_json: bool, secrets: list[str]) -> None:
    """Render a typed error: a JSON error object on stdout (--json) or prose on stderr.

    Redacts the message (and, under --json, the whole serialized object) so a secret VALUE
    can never reach the terminal even if a future error message interpolates env. The
    host-side JIRA token/email never reach `cfg.secret_values()`, so union in
    cfg_secrets_safe() too - defense-in-depth for the typed JIRA error path.
    """
    _flush_notes()
    all_secrets = secrets + cfg_secrets_safe()
    if as_json:
        payload = build_error(exc.code, exc.kind, str(exc), exc.hint)
        click.echo(redact(json.dumps(payload), all_secrets))
    else:
        click.echo("franky: " + redact(str(exc), all_secrets), err=True)


def _emit_result(
    result: dict,
    as_json: bool,
    secrets: list[str],
    *,
    pr_url: str | None,
    status: str,
    quiet: bool,
) -> None:
    """Emit the result: one JSON object on stdout (--json) or the existing prose.

    --json: redact the serialized object and print it to stdout (the only stdout line).
    Non-json: keep stdout pure - the bare PR URL on stdout for a build pr_opened, the
    "no PR URL"/iterate-completion lines to stderr, never a secret value.
    """
    _flush_notes()  # a run that never announced (already_open) still shows its notes first
    if as_json:
        click.echo(redact(json.dumps(result), secrets))
        return
    # already_open echoes the EXISTING PR URL on stdout (it IS a PR URL, like pr_opened) so an
    # agent scraping stdout for the URL still gets one on an idempotent short-circuit.
    if status in ("pr_opened", "already_open") and pr_url:
        click.echo(pr_url)
    elif status == "no_pr":
        click.echo(
            "franky: no PR URL found in agent output - see the redacted log "
            f"({result.get('log_path')})",
            err=True,
        )
    elif status == "branch_ready" and result.get("bundle_path"):
        click.echo(result["bundle_path"])
    elif status in ("no_changes", "export_failed", "export_refused"):
        click.echo(f"franky: {result.get('reason')}", err=True)
    elif status == "iterate_complete" and not quiet:
        # iterate opens no new PR; report a labeled completion line (never a bare success URL)
        # on stderr so stdout stays pure. Suppressed under --quiet.
        click.echo(
            f"franky: iterate pass complete for {pr_url} - review the PR for the new commits",
            err=True,
        )
    elif status == "review_published" and pr_url:
        # The published review's URL, on stdout (mirrors pr_opened) - a caller scraping stdout
        # (or a log tail) for a result gets exactly this URL.
        click.echo(pr_url)
    elif status == "review_complete" and not quiet:
        # publish=False: nothing was written to GitHub; the findings live in the --json result
        # or the redacted log. Labeled completion line on stderr, stdout stays pure.
        click.echo(
            f"franky: review complete for {pr_url} (publish=False - nothing written to GitHub)",
            err=True,
        )


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    # Resolved on use, not at import: franky_version() can import this module to warn on skew.
    if value and not ctx.resilient_parsing:
        click.echo(f"franky {franky_version()}")
        ctx.exit()


@click.group()
@click.option(
    "--version",
    is_flag=True,
    expose_value=False,
    is_eager=True,
    callback=_print_version,
    help="Show the version and exit.",
)
def main() -> None:
    """Franky - a lean personal coding agent that builds in a container and opens a PR."""


@main.command("pull-images", hidden=True)
def pull_images() -> None:
    """Pull the task image of every engine this host uses, and the proxy image (run by
    `franky update`)."""
    # Resolve the engine and image the way a real run does, config file included, on a
    # copy so a pull never changes this process's environment.
    env = dict(os.environ)
    try:
        load_config_file(env)
        engines = [resolve_engine(None, env).name]
        extra = [e.strip() for e in env.get("FRANKY_PULL_ENGINES", "").split(",") if e.strip()]
        for name in extra:
            resolve_engine(name, env)  # unknown name -> ValueError, even with an override
        if not env.get(FRANKY_IMAGE_VAR):  # an override names one image: pull only that
            prefix = (env.get(GHCR_REPO_VAR) or DEFAULT_GHCR_REPO).rstrip("/")
            # Old images of other engines show which ones this host runs; prune runs after.
            used = sorted(local_engines(list_local_images(), prefix))
            engines += [e for e in [*extra, *used] if e not in engines]
    except ValueError as exc:
        click.echo(f"franky: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    click.echo("franky: pulling images ...", err=True)
    # Each image is pulled on its own: one failure (a task image or the proxy) skips nothing.
    images = [_image_spec(env, "franky", engine) for engine in engines]
    images.append(_image_spec(env, "franky-proxy"))
    failed = 0
    for spec in images:
        try:
            img = _ensure_image(env, *spec, allow_fallback=False)
        except FrankyError as exc:
            hint = f" ({exc.hint})" if exc.hint else ""
            click.echo(f"franky: image pull failed: {exc}{hint}", err=True)
            failed = failed or exc.code
            continue
        click.echo(f"franky: image ready: {img}", err=True)
    if failed:
        sys.exit(failed)


@main.command("apparmor-profile")
def apparmor_profile() -> None:
    """Print the named task policy for installation by trusted system tools."""
    click.echo(TASK_APPARMOR.read_text(encoding="utf-8"), nl=False)


@main.command()
@click.argument("task_input", nargs=-1, required=True)
@click.option(
    "--repo", "repo", default=None, help="Target repo owner/repo (required for prose/jira tasks)."
)
@click.option(
    "--engine",
    "engine",
    default=None,
    # Derived from the registry so a new engine never has to be added in two places (the
    # --help listing comes out alphabetical, not resolution order - cosmetic, behaviour is
    # identical to the old hardcoded list).
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "--plan-first",
    "plan_first",
    is_flag=True,
    help="Run a read-only planning pass first, show the plan, and execute only after approval.",
)
@click.option(
    "--profile",
    "profile_path_opt",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to a profile.toml to inject operator files/MCP config into the container. "
    "Auto-discovered from ~/.franky/profile.toml if present.",
)
@click.option(
    "-v",
    "--verbose",
    "verbose",
    is_flag=True,
    default=False,
    help="Stream raw agent output to stderr during the run (also: FRANKY_VERBOSE=1).",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit a single JSON result/error object on stdout."
)
@click.option(
    "-q",
    "--quiet",
    "quiet",
    is_flag=True,
    help="Suppress progress + the update hint (implied by --json).",
)
@click.option(
    "-y", "--yes", "yes", is_flag=True, help="Auto-approve --plan-first (non-interactive)."
)
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the run after N seconds (default 1800).",
)
@click.option(
    "--force",
    "force",
    is_flag=True,
    help="Skip the idempotency pre-check and build even if a Franky PR is already open.",
)
@click.option(
    "--retry",
    "retry",
    type=click.IntRange(min=0, max=5),
    default=0,
    help="On a retryable failure (timeout/agent-error/no-PR), diagnose it and retry up to N "
    "times, feeding the root-cause back in (issue #64). Default 0 = no retry.",
)
@click.option(
    "--thread",
    "use_thread",
    is_flag=True,
    default=False,
    help="Hand this run's engine session to the PR's author thread once the PR exists, so "
    "`iterate --thread` continues it (see `franky threads`).",
)
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Commit locally and export the new commits as a git bundle; push nothing, open no PR. "
    "Needs a resolvable default-branch tip. Refused with --thread.",
)
@click.pass_context
def build(
    ctx: click.Context,
    task_input: tuple[str, ...],
    repo: str | None,
    engine: str | None,
    plan_first: bool,
    profile_path_opt: str | None,
    verbose: bool,
    as_json: bool,
    quiet: bool,
    yes: bool,
    max_duration: int | None,
    force: bool,
    retry: int,
    use_thread: bool,
    no_publish: bool,
) -> None:
    """Build TASK_INPUT (a GitHub issue URL, a JIRA key, or a prose request) and open a PR.

    Big task? Run `franky plan <task>` first to split it into PR-sized sub-tasks - one franky
    run is meant to be one focused PR.

    Examples:
      franky build https://github.com/you/repo/issues/42
      franky build jira FOO-123 --repo you/repo
      franky build "add a --json flag" --repo you/repo
      franky build - --repo you/repo          (read the prose task from stdin)

    With --plan-first, Franky first asks the engine for a plan. The host starts no build pass
    until you confirm. --yes auto-approves. A non-interactive run without --yes exits 2.

    --thread keeps the build's engine session: once the PR exists it becomes the PR's author
    thread (repo + PR number, role author), which `franky iterate --thread` resumes. A timed-out
    or killed --thread build keeps its session for `franky job resume`.

    --no-publish writes nothing to GitHub: the agent commits on a branch cut from the
    default-branch tip, and a networkless read-only helper exports those commits as a git bundle
    (`bundle_path`, status `branch_ready`) for a caller that holds the write credential. Franky
    never pushes it. Use a read-only GH_TOKEN; Franky cannot enforce that.

    --json emits one machine-readable result/error object on stdout; exit codes follow the
    documented taxonomy (0 ok, 2 usage, 3 config, 4 task, 5 auth, 6 docker, 7 agent, 8 net,
    9 timeout).
    """
    # --json implies --quiet: the JSON object is the only thing stdout/stderr should carry.
    quiet = quiet or as_json
    # Best-effort secret list for any error raised before cfg exists.
    secrets = cfg_secrets_safe()
    process_env = dict(os.environ)
    try:
        if no_publish and use_thread:
            raise FrankyError(
                "--thread needs a PR to bind the session to and cannot be combined with "
                "--no-publish",
                code=EXIT_USAGE,
                kind="usage_error",
            )
        # stdin task input: `build - --repo ...`. A TTY on `-` would block forever, so fail
        # fast (never-hang); otherwise read the prose task from stdin.
        task_input_str = _read_task_input(task_input)

        # Best-effort, hint-only update check (never blocks/raises; ~1s budget, cached). Skip
        # under --quiet/--json so stderr stays clean. Silenced too by FRANKY_NO_UPDATE_CHECK=1.
        if not quiet:
            maybe_auto_update(out=_note)

        # Shared config + task-parse + JIRA-fetch preamble (also computes the host-predicted
        # branch before the JIRA fetch mutates spec.text - see _resolve_task_spec).
        cfg, spec, branch, secrets = _resolve_task_spec(task_input_str, repo, engine, os.environ)
        if no_publish:
            _refuse_host(cfg, "build --no-publish")

        # Idempotency pre-check (issue #50): if a Franky PR is already open on the predicted
        # branch, a retry must NOT open a second one. Report the existing PR and stop without
        # launching the container. Best-effort - find_open_pr returns None on any error, so a
        # flaky check never blocks a build. --force skips the check entirely. --no-publish opens
        # no PR, so there is nothing to find.
        if not force and not no_publish:
            existing = find_open_pr(spec.repo, branch, os.environ)
            if existing:
                result = build_result(
                    status="already_open",
                    pr_url=existing,
                    reason="a Franky PR is already open for this task",
                    exit_code=EXIT_SUCCESS,
                    usage=Usage(),
                    duration=0.0,
                    log_path="",
                    engine=cfg.engine.name,
                    repo=spec.repo,
                    branch=branch,
                )
                _emit_result(
                    result, as_json, secrets, pr_url=existing, status="already_open", quiet=quiet
                )
                ctx.exit(EXIT_SUCCESS)

        # --no-publish pins the branch to the default-branch tip, so an unresolved tip stops the
        # run here, before any image pull or container. Other builds resolve it later (below).
        base_sha = clone_dir = None
        if no_publish:
            try:
                clone_dir = workspace_clone_dir(spec.repo)
            except ValueError as exc:
                raise TaskRejected(str(exc)) from exc
            base_sha = baseref.resolve_base_sha(spec.repo, os.environ)
            if not (base_sha and _FULL_SHA_RE.match(base_sha)):
                raise NetworkError(
                    "could not resolve the default-branch commit - refusing --no-publish "
                    "without a pinned base",
                    hint="check GH_TOKEN and network access to api.github.com, then retry",
                )

        # After the idempotency short-circuit: an already-open run makes no GitHub or token call.
        _enable_atlassian(cfg, spec.repo, secrets, prose=not (quiet or as_json))
        franky_img, proxy_img = _ensure_runtime(cfg)

        # Build the profile bundle (optional). Auto-discovers ~/.franky/profile.toml unless
        # overridden by --profile or FRANKY_PROFILE_PATH. Fails closed on detected credentials.
        def _setup_base() -> tuple[str, str | None]:
            # The repository setup and the run record share ONE pin of the default-branch tip,
            # so a plan-first pass and the build read the same commit.
            nonlocal base_sha
            if base_sha is None:
                base_sha = baseref.resolve_base_sha(spec.repo, os.environ)
            return spec.repo, base_sha

        bundle, setup_block, plan_setup = _load_profile_bundle(
            profile_path_opt, process_env, secrets, cfg, _setup_base
        )

        # Verbose mode: raw passthrough of agent output to stderr. Quiet (or --json) -> no
        # progress callback at all. Else distilled milestones (the default).
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)

        if plan_first:
            # Never-hang: an unattended run that cannot answer the approval gate must fail
            # fast BEFORE the planning container even starts (exit 2), not run-then-abort.
            if not yes and not _stdin_is_interactive():
                raise FrankyError(
                    "--plan-first needs interactive approval - pass --yes (or run in a TTY)",
                    code=EXIT_USAGE,
                    kind="interactive_input_required",
                    hint="pass --yes to auto-approve",
                )
            # The operator must see the Atlassian write-scope notes before approving a plan.
            _flush_notes()
            # PHASE 1: planning pass. Show the plan (to stderr - stdout stays pure), then gate.
            # A plan that errored is not a plan to approve. No economics on this pass.
            code, output, _plan_dur = _run_pass(
                cfg,
                build_plan_prompt(
                    spec,
                    operator_setup=plan_setup,
                ),
                franky_img,
                proxy_img,
                bundle,
                progress=progress,
                timeout=max_duration,
                docker_start="deferred",
            )
            plan_log_path = _write_log(output, secrets, env=os.environ)
            if not quiet:
                click.echo("franky: --- plan (read-only, nothing written yet) ---", err=True)
                for chunk in chunks(output):
                    click.echo(chunk, err=True, nl=False)
                click.echo(err=True)
            # A timed-out planning pass returns the 124 sentinel; map it to the dedicated
            # timeout contract (exit 9) rather than the generic agent_error, same as PHASE 2.
            if code == CONTAINER_TIMEOUT_CODE:
                raise FrankyError(
                    "planning pass exceeded max-duration",
                    code=EXIT_TIMEOUT,
                    kind="timeout",
                )
            if code != 0:
                raise _engine_error(cfg, code, output) or FrankyError(
                    f"planning pass exited non-zero ({code}) - see the redacted log "
                    f"({plan_log_path})",
                    code=EXIT_AGENT,
                    kind="agent_error",
                )
            # --yes auto-approves; else gate on the interactive confirm (fail-closed default).
            # Prompt to stderr (err=True) so stdout stays pure under --json even in a TTY.
            if not yes and not click.confirm(
                "franky: proceed to execute this plan?", default=False, err=True
            ):
                if not quiet:
                    click.echo(
                        "franky: plan-first aborted - nothing was built or opened.", err=True
                    )
                ctx.exit(EXIT_SUCCESS)

        # Capture the replay pin ONCE, before the attempt loop (issue #70): the base commit is
        # "the target repo's default-branch tip at build start", so every attempt of THIS build
        # (including retries) records the SAME base_sha - a retry re-diagnosing the same task is
        # still reproducing the same starting state, not a moving target. Best-effort: one extra
        # GitHub GET alongside the existing idempotency check; None (unresolved) just means a
        # later `job replay` of this run cannot pin a commit, never a build failure.
        if not no_publish and base_sha is None:
            base_sha = baseref.resolve_base_sha(spec.repo, os.environ)
        task_full = redact(spec.text, secrets)[:PROSE_MAX_CHARS]

        # PHASE 2 (or the only phase without --plan-first): build it and open the PR, with up to
        # `retry` diagnose-and-retry rounds (issue #64 #5). Each attempt is its own registered run
        # (issue #63); `--retry 0` runs the loop body exactly once, identical to before.
        prior_failures: list[str] = []
        attempts: list[dict] = []
        final: dict | None = None
        total_attempts = 1 + retry
        for attempt_no in range(1, total_attempts + 1):
            # Per-retry idempotency re-check (issue #50 + #64 review): an attempt classified as
            # failed may actually have opened a PR (e.g. a timeout AFTER `gh pr create`, or a
            # no_pr from truncated output). Re-check before spending another attempt so a retry
            # never opens a SECOND PR. --force skips it, matching the pre-loop pre-check.
            if attempt_no > 1 and not force and not no_publish:
                existing = find_open_pr(spec.repo, branch, os.environ)
                if existing:
                    final = {
                        "job_id": attempts[-1]["job_id"],
                        "status": "already_open",
                        "reason": "a Franky PR is already open (opened by an earlier attempt)",
                        "exit_code": EXIT_SUCCESS,
                        "pr_url": existing,
                        "usage": Usage(),
                        "duration": 0.0,
                        "log_path": "",
                    }
                    break

            final = _build_once(
                cfg,
                spec,
                branch=branch,
                franky_img=franky_img,
                proxy_img=proxy_img,
                bundle=bundle,
                setup_block=setup_block,
                progress=progress,
                timeout=max_duration,
                secrets=secrets,
                as_json=as_json,
                quiet=quiet,
                prior_failures=prior_failures,
                env=os.environ,
                source=spec.source,
                task_full=task_full,
                base_sha=base_sha,
                thread=use_thread,
                no_publish=no_publish,
                clone_dir=clone_dir,
                # A --plan-first plan pass already ran in this invocation: not the first pass.
                first_attempt=attempt_no == 1 and not plan_first,
            )
            attempts.append(
                {"job_id": final["job_id"], "status": final["status"], "retry_hint": ""}
            )
            if final["status"] in ("pr_opened", "branch_ready"):
                break
            if attempt_no >= total_attempts or final["status"] not in _RETRYABLE_STATUSES:
                break

            # Interstitial diagnosis: analyze THIS failure and feed the hint into the next
            # attempt. A diagnose that fails, times out, or reports retryable=false STOPS the
            # loop - never a blind restart (issue #64 review).
            attempt_record = {
                "command": "build",
                "repo": spec.repo,
                "engine": cfg.engine.name,
                "status": final["status"],
                "exit_code": final["exit_code"],
                "task": redact(spec.text, secrets)[:_JOB_TASK_SUMMARY_MAX],
                # Runtime signals from THIS failed attempt (issue #69) so the diagnose pass
                # reasons over hard facts (exit code, OOM, egress denials) alongside the prose
                # transcript, not just the prose.
                "diagnostics": final.get("diagnostics"),
            }
            diagnosis, _diag_code = _diagnose(
                cfg,
                diagnosed_job_id=final["job_id"],
                repo=spec.repo,
                record=attempt_record,
                transcript=final["output"],
                franky_img=franky_img,
                proxy_img=proxy_img,
                progress=progress,
                secrets=secrets,
                as_json=as_json,
                quiet=quiet,
                timeout=_DIAGNOSE_DEFAULT_TIMEOUT,
                env=os.environ,
            )
            if diagnosis is None or not diagnosis.get("retryable"):
                break
            hint = (
                diagnosis.get("retry_hint")
                or diagnosis.get("root_cause")
                or "the previous attempt failed"
            )
            attempts[-1]["retry_hint"] = hint
            prior_failures.append(hint)

        # `attempts` is included ONLY when retries were requested, so a plain `build` (--retry 0)
        # emits the exact same keys as before (the review's byte-identical concern).
        result = build_result(
            status=final["status"],
            pr_url=final["pr_url"],
            reason=final["reason"],
            exit_code=final["exit_code"],
            usage=final["usage"],
            duration=final["duration"],
            log_path=str(final["log_path"]),
            engine=cfg.engine.name,
            repo=spec.repo,
            branch=branch,
            job_id=final["job_id"],
            attempts=attempts if retry > 0 else None,
            thread=final.get("thread"),
            handoff=final.get("handoff"),
            base_sha=final.get("base_sha"),
            head_sha=final.get("head_sha"),
            bundle_path=final.get("bundle_path"),
        )
        _emit_result(
            result, as_json, secrets, pr_url=final["pr_url"], status=final["status"], quiet=quiet
        )
        ctx.exit(final["exit_code"])
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


@main.command()
@click.argument("pr_url")
@click.option(
    "--engine",
    "engine",
    default=None,
    # Same registry-derived choice as `build` (see that command's note).
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "-v",
    "--verbose",
    "verbose",
    is_flag=True,
    default=False,
    help="Stream raw agent output to stderr during the run (also: FRANKY_VERBOSE=1).",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit a single JSON result/error object on stdout."
)
@click.option(
    "-q",
    "--quiet",
    "quiet",
    is_flag=True,
    help="Suppress progress + the update hint (implied by --json).",
)
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the run after N seconds (default 1800).",
)
@click.option(
    "--thread",
    "use_thread",
    is_flag=True,
    default=False,
    help="Continue the PR's author session (see `build --thread` and `franky threads`).",
)
@click.pass_context
def iterate(
    ctx: click.Context,
    pr_url: str,
    engine: str | None,
    verbose: bool,
    as_json: bool,
    quiet: bool,
    max_duration: int | None,
    use_thread: bool,
) -> None:
    """Address review feedback / failing CI on an existing Franky PR with follow-up commits.

    Example:
      franky iterate https://github.com/you/repo/pull/42

    Runs the SAME hardened, egress-controlled container as `franky build`, but instead of
    starting fresh it checks out the PR's existing branch, reads review comments and failing
    checks, and pushes additive commits. The prompt forbids force pushes, merges, and new PRs.
    The PR URL is authoritative, so there is no --repo flag.

    --thread continues the PR's author thread (repo + PR number, role author): it resumes the
    stored session natively when the engine supports it (claude), otherwise starts a new session
    seeded with the stored context. A resumed session that the engine refuses at startup retries
    once seeded; any other failure never re-runs the pass. A busy thread exits 4 (`thread_busy`).

    --json emits one machine-readable result/error object on stdout (status iterate_complete
    on exit 0; the input PR URL is echoed back as pr_url). Exit codes follow the documented
    taxonomy (0 ok, 2 usage, 3 config, 4 task, 5 auth, 6 docker, 7 agent, 8 net, 9 timeout).
    """
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    process_env = dict(os.environ)
    try:
        if not quiet:
            maybe_auto_update(out=_note)

        # Same config-file injection as `build` (see that command's WHY comment).
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc

        try:
            cfg = load_config(engine, os.environ)
            secrets = cfg.secret_values()
            spec = parse_pr_task(pr_url, cfg.allowed_repos)
            _enable_atlassian(cfg, spec.repo, secrets, prose=not (quiet or as_json))
        except FrankyError:
            raise
        except ValueError as exc:
            raise NetworkError(redact(str(exc), cfg_secrets_safe())) from exc

        thread = None
        pr_number = int(spec.text.rsplit("/", 1)[1])
        if use_thread:
            thread = _open_thread(spec.repo, pr_number, "author")
            ctx.call_on_close(thread.close)

        franky_img, proxy_img = _ensure_runtime(cfg)

        bundle, setup_block, _ro = _load_profile_bundle(
            None,
            process_env,
            secrets,
            cfg,
            # The default-branch head: a PR author controls the PR head and can pick its base.
            lambda: (spec.repo, baseref.resolve_base_sha(spec.repo, os.environ)),
        )
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)
        # Register the run before it starts (issue #63), same as build - iterate has no
        # host-predicted branch, so branch is None in the record.
        job_id = jobs.new_job_id()
        _record_run_start(
            job_id,
            command="iterate",
            cfg=cfg,
            repo=spec.repo,
            summary=spec.text,
            branch=None,
            thread_id=thread.id if thread else None,
        )
        _announce_start(job_id, "iterate", as_json, quiet, profile_files=_profile_files(bundle))

        # Author thread plan. No record yet may mean a `build --thread` crashed between its job
        # record write and the end of its bind (no record, or one that never got a handoff):
        # recover that session first. A resumed or seeded session gets the fenced prior-author
        # block.
        record = prior_sha = prior = None
        mode = plan_reason = nonce = ""
        now = datetime.now(timezone.utc)
        if thread is not None:
            record = threads.read_record(thread.path)
            if record is None or not record.get("handoff"):
                record = (
                    _recover_author_bind(
                        thread,
                        record,
                        pr_url=spec.text,
                        repo=spec.repo,
                        pr=pr_number,
                        secrets=secrets,
                        env=os.environ,
                    )
                    or record
                )
            prior_sha = (record or {}).get("last_sha")
            mode, plan_reason = threads.plan_run(
                record,
                engine=cfg.engine.name,
                native=bool(cfg.engine.session_dir),
                model=cfg.model,
                rubric="",
                session_bytes=threads.session_bytes(thread),
                now=now,
                role="author",
            )
            if mode != "fresh":
                prior = (record or {}).get("handoff") or {}
            nonce = _make_nonce()
        # Populated (best-effort) by run_in_container just before container teardown (issue #69).
        diagnostics: dict = {}
        work_sink: dict = {"clean": True}
        code, output, duration, record, mode, plan_reason, run_kwargs, incoming = _thread_pass(
            cfg,
            build_iterate_prompt(spec, operator_setup=setup_block, prior=prior, nonce=nonce),
            franky_img,
            proxy_img,
            bundle,
            thread=thread,
            record=record,
            mode=mode,
            reason=plan_reason,
            role="author",
            repo=spec.repo,
            pr=pr_number,
            rubric="",
            job_id=job_id,
            now=now,
            sha=None,
            secrets=secrets,
            quiet=quiet,
            progress=progress,
            timeout=max_duration,
            diagnostics=diagnostics,
            work_sink=work_sink,
        )

        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        log_path = _write_log(output, secrets, footer=econ, run_id=job_id, env=os.environ)

        # iterate produces NO new PR; the existing PR gains commits. The PR URL is reported as
        # the input PR (not a fresh success artifact) - exit 0 means the pass ran, not that a
        # push necessarily landed (the agent pushes nothing on red tests or a failed own-PR
        # check). status is iterate_complete on a clean exit, agent_error otherwise.
        # Timeout first (124 is nonzero) -> dedicated timeout status, before generic agent_error.
        if code == CONTAINER_TIMEOUT_CODE:
            status, reason, exit_code = "timeout", "exceeded max-duration", EXIT_TIMEOUT
        elif code != 0:
            status, reason, exit_code = "agent_error", f"agent exited {code}", EXIT_AGENT
        else:
            status, reason, exit_code = "iterate_complete", "iterate pass complete", EXIT_SUCCESS

        thread_result = handoff = None
        if thread is not None:
            sink = run_kwargs.get("session_sink") or {}
            record, override = threads.finish_run(
                thread,
                record,
                mode=mode,
                code=code,
                shaped=dict(_AUTHOR_SHAPED) if code == 0 else None,
                # An unreadable head keeps the previous one rather than recording null.
                sha=(fetch_pr_head_sha(spec.repo, pr_number, os.environ) or record.get("last_sha"))
                if code == 0
                else None,
                tail=_output_tail(output),
                incoming=incoming,
                copy_status=sink.get("status"),
                secrets=secrets,
                now=datetime.now(timezone.utc),
            )
            handoff = record.get("handoff")
            thread_result = _author_thread_result(
                cfg,
                thread.id,
                record.get("session_id"),
                mode,
                override or plan_reason,
                prior_sha,
            )

        _record_run_end(
            job_id,
            status=status,
            pr_url=spec.text,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            diagnostics=diagnostics,
        )
        if auth_error := _engine_error(cfg, code, output, clean=work_sink["clean"]):
            raise auth_error
        result = build_result(
            status=status,
            pr_url=spec.text,
            reason=reason,
            exit_code=exit_code,
            usage=usage,
            duration=duration,
            log_path=str(log_path),
            engine=cfg.engine.name,
            repo=spec.repo,
            job_id=job_id,
            thread=thread_result,
            handoff=handoff,
        )
        _emit_result(result, as_json, secrets, pr_url=spec.text, status=status, quiet=quiet)
        ctx.exit(exit_code)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


def _read_review_instructions_file(path: Path) -> str:
    """Read bounded private instructions without following a file symlink."""
    error = (
        "--instructions-file must be an owner-only regular UTF-8 file "
        f"of at most {PROSE_MAX_CHARS} characters"
    )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise ValueError(error)
            raw = source.read(PROSE_MAX_CHARS * 4 + 1)
        text = raw.decode("utf-8").strip()
        if len(raw) > PROSE_MAX_CHARS * 4 or len(text) > PROSE_MAX_CHARS:
            raise ValueError(error)
        return text
    except (OSError, UnicodeError, ValueError) as exc:
        raise FrankyError(error, code=EXIT_USAGE, kind="usage_error") from exc


_WRAPPER_REFUSED = "GitHub wrapper refused:"
_HTTP_422 = re.compile(r"\(HTTP 422\)")
RECONCILE_DELAY_S = 2.0  # wait before the second reconcile read (eventual consistency)


def _sleep(seconds: float) -> None:  # injectable: tests replace it
    time.sleep(seconds)


def _is_422(err: str) -> bool:
    return bool(_HTTP_422.search(err))


def _review_confirmed_unwritten(code: int, err: str) -> bool:
    """True when a failed APPROVE POST certainly wrote nothing: a wrapper refusal or HTTP 422."""
    return code > 0 and (_WRAPPER_REFUSED in err or _is_422(err))


def _paged_list(out: str) -> list | None:
    """Flatten `gh api --paginate --slurp` output; None when it is not a list of pages."""
    try:
        pages = json.loads(out)
    except (ValueError, TypeError):
        return None
    if not isinstance(pages, list):
        return None
    items: list = []
    for page in pages:
        items.extend(page if isinstance(page, list) else [page])
    return items


def _read_pr_reviews(repo: str, pr_number: int, secrets: list[str]) -> list | None:
    """Every review of the PR, or None when the read failed (already logged).

    The exact `gh api` shape is what the host wrapper allows: do not add flags."""
    try:
        code, out, err = run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100",
                "--paginate",
                "--slurp",
            ],
            os.environ,
            timeout=_resolve_gh_timeout(os.environ),
        )
        reviews = _paged_list(out) if code == 0 else None
        if reviews is None:
            raise ValueError(err.strip() or "unparsable reviews")
    except (FrankyError, DockerError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        click.echo(
            f"franky: could not read PR reviews: {redact(str(exc), secrets)[:200]}", err=True
        )
        return None
    return reviews


def _read_repo_permission(repo: str, login: str, secrets: list[str]) -> str | None:
    """`login`'s permission on `repo` (admin, write, read or none), or None when the read failed
    (already logged). An App token sees a private org member's review as CONTRIBUTOR, so an
    accepted risk asks GitHub for the permission instead.

    The exact `gh api` shape is what the host wrapper allows: do not add flags."""
    try:
        code, out, err = run_gh(
            ["api", f"repos/{repo}/collaborators/{login}/permission"],
            os.environ,
            timeout=_resolve_gh_timeout(os.environ),
        )
        data = json.loads(out) if code == 0 else None
        if not isinstance(data, dict):
            raise ValueError(err.strip() or "unparsable permission")
    except (FrankyError, DockerError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        click.echo(
            f"franky: could not read a repository permission: {redact(str(exc), secrets)[:200]}",
            err=True,
        )
        return None
    permission = data.get("permission")
    return permission if isinstance(permission, str) else None


def _find_marked_review(gh, repo: str, pr_number: int, sha: str, marker: str):
    """Reconcile an uncertain APPROVE POST. Returns ("found", review), ("absent", None) or
    ("unknown", None). Absent needs two clean reads, a short sleep apart; any failed, refused,
    timed-out or unparsable read is unknown, never absent."""
    for attempt in range(2):
        try:
            code, out, _err = gh(
                [
                    "api",
                    f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100",
                    "--paginate",
                    "--slurp",
                ]
            )
        except (FrankyError, DockerError):
            return "unknown", None
        reviews = _paged_list(out) if code == 0 else None
        if reviews is None:
            return "unknown", None
        for r in reviews:
            if (
                isinstance(r, dict)
                and str(r.get("commit_id", "")).lower() == sha.lower()
                and marker in str(r.get("body") or "")
            ):
                return "found", r
        if attempt == 0:
            _sleep(RECONCILE_DELAY_S)
    return "absent", None


def _send_review(gh, post: list[str], p: dict):
    """POST a review payload. An APPROVE that timed out may or may not have landed: reported as
    a failed write (-1) so the caller reconciles instead of raising."""
    try:
        return gh(post, input=json.dumps(p))
    except FrankyError as exc:
        if p["event"] != "APPROVE" or exc.kind != "timeout":
            raise
        return -1, "", "timed out"


def _approve_review(
    gh,
    repo: str,
    pr_number: int,
    sha: str,
    post: list[str],
    p: dict,
    marker: str,
    absent_is_unwritten: bool = True,
):
    """POST an APPROVE payload that ends with `marker`. Returns (kind, out, event, maybe_written):
    kind "ok" (out is the review JSON, event what is on the PR), "unwritten" (a confirmed
    refusal, or with `absent_is_unwritten` an absent review after two clean reads: out is the
    error) or "unknown" (never repost). `maybe_written` is True once a failed POST may have
    landed. The skill path passes `absent_is_unwritten=False`: an unconfirmed write is never
    followed by another write."""
    gcode, gout, gerr = _send_review(gh, post, p)
    if gcode == 0 and _json_dict(gout).get("id") is not None:
        return "ok", gout, "APPROVE", False
    if _review_confirmed_unwritten(gcode, gerr):
        return "unwritten", gerr, None, False
    kind, review = _find_marked_review(gh, repo, pr_number, sha, marker)
    if kind == "found":
        event = {"APPROVED": "APPROVE", "CHANGES_REQUESTED": "REQUEST_CHANGES"}.get(
            str(review.get("state")), "COMMENT"
        )
        return "ok", json.dumps(review), event, True
    unwritten = kind == "absent" and absent_is_unwritten
    return ("unwritten" if unwritten else "unknown"), gerr, None, True


def _json_dict(out: str) -> dict:
    try:
        resp = json.loads(out)
    except (ValueError, TypeError):
        return {}
    return resp if isinstance(resp, dict) else {}


def _read_review_threads(
    gh, repo: str, pr_number: int, secrets: list[str], query: str = THREADS_QUERY
) -> list | None:
    """Every review thread node of the PR, or None when the read failed (already logged)."""
    owner, name = repo.split("/", 1)
    base = [
        "api", "graphql", "-f", f"query={query}",
        "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={pr_number}",
    ]  # fmt: skip
    nodes: list = []
    cursor = None
    try:
        for page in range(MAX_THREAD_PAGES):
            code, out, err = gh(base + ([] if cursor is None else ["-F", f"after={cursor}"]))
            if code != 0:
                raise ValueError(err)
            threads = json.loads(out)["data"]["repository"]["pullRequest"]["reviewThreads"]
            nodes.extend(threads["nodes"])
            if not threads["pageInfo"]["hasNextPage"]:
                break
            cursor = threads["pageInfo"]["endCursor"]
        else:
            raise ValueError("more review threads than the page limit; uniqueness unknown")
    except (FrankyError, DockerError, ValueError, TypeError, KeyError) as exc:
        click.echo(
            f"franky: could not read review threads: {redact(str(exc), secrets)[:200]}", err=True
        )
        return None
    return nodes


def _update_prior_threads(
    gh,
    repo: str,
    pr_number: int,
    shaped: dict,
    login: str | None,
    sha: str,
    secrets: list[str],
    stale,
    *,
    reply: bool,
    resolve: bool,
) -> tuple[int | None, int | None]:
    """Reply on the bot's still-open threads and resolve its fixed ones: (replied, resolved).

    A pass that is off gives None. Best effort: any read, parse, reply or mutation failure is
    logged (redacted) and skipped. Nothing happens when the poster login is unknown or the
    thread list could not be read in full. `stale()` is checked before every write; a moved head
    stops all further writes.
    """
    replied = 0 if reply else None
    resolved = 0 if resolve else None
    if not login:
        return replied, resolved
    nodes = _read_review_threads(gh, repo, pr_number, secrets)
    if nodes is None:
        return replied, resolved
    for decision, node, _findings, reply_finding in match_prior_threads(shaped, nodes, login):
        if decision == "open" and reply and reply_finding is not None:
            cid = thread_reply_target(node)
            if cid is None:
                continue
            finding = reply_finding
            argv = [
                "api", "-X", "POST", f"repos/{repo}/pulls/{pr_number}/comments/{cid}/replies",
                "-f", f"body={reply_body(finding, sha, secrets)}",
            ]  # fmt: skip
            what = "reply to"
        elif decision == "resolve" and resolve:
            argv = ["api", "graphql", "-f", f"query={RESOLVE_MUTATION}", "-F", f"id={node['id']}"]
            what = "resolve"
        else:
            continue
        if stale():
            break
        try:
            code, _out, err = gh(argv)
        except (FrankyError, DockerError) as exc:
            code, err = 1, str(exc)
        if code == 0:
            if what == "resolve":
                resolved += 1
            else:
                replied += 1
        else:
            click.echo(
                f"franky: could not {what} a thread: {redact(err.strip(), secrets)[:200]}",
                err=True,
            )
    return replied, resolved


def _poster_login(resp: dict) -> str | None:
    """The publishing account's login from a review response, without a trailing `[bot]`."""
    user = resp.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or not login.strip():
        return None
    login = login.strip()
    return login[: -len("[bot]")] if login.lower().endswith("[bot]") else login


def _host_gh(pr_url: str):
    """The host-side `gh` runner of a publishing pass: timeouts and a missing binary become
    Franky errors."""
    timeout = _resolve_gh_timeout(os.environ)

    def gh(args: list[str], **kw):
        try:
            return run_gh(args, os.environ, timeout=timeout, **kw)
        except subprocess.TimeoutExpired as exc:
            raise FrankyError(
                f"publishing the review to {pr_url} exceeded {int(exc.timeout)}s",
                code=EXIT_TIMEOUT,
                kind="timeout",
            ) from exc
        except OSError as exc:
            raise DockerError(
                "the `gh` CLI is not installed or not executable on the host - "
                "review-pr publishes via gh"
            ) from exc

    return gh


def _finish_skill_review(
    output: str | Transcript,
    nonce: str,
    policy: skillreview.SkillPolicy,
    *,
    engine: str,
    repo: str,
    pr_number: int,
    pr_url: str,
    pinned_sha: str,
    secrets: list[str],
    log_path,
    job_id: str,
    no_publish: bool,
    resolve: bool,
    reply: bool,
    allow_approve: bool = False,
    base_sha: str | None = None,
    footer: str = "",
    pending_resolve: bool = False,
    force_write: bool = False,
    owes_reply: bool = False,
    head_ledger: bool = False,
):
    """Validate a skill run's payload and post it. Returns (status, reason, exit code, review
    url, review id, event, threads resolved, threads replied, threads unresolved, ledger, notes,
    review text, sign-off, dismissed review id, payload_ok).

    `pending_resolve`: own threads bound to an already-cleared finding wait for a resolve; after
    any review write the host resolves each one itself (`skillreview.pending_resolves`). A
    terminal round is never refused for them (note `pending_resolve_skipped`). `force_write`
    (pending, and no bot ledger is at this head yet) refuses a review round that writes nothing
    with `skill_pending_resolve`, so the write is forced at most once per head.

    `owes_reply`: an earlier finding is still open and its thread gets a reply every round. A
    terminal `done`, or a review round that writes nothing while no bot ledger is at this head
    (`head_ledger`), could not post it and is refused with `skill_open_unanswered`."""
    try:
        payload = skillreview.build_payload(
            skillreview.parse_skill_payload(output, nonce, engine=engine),
            policy,
            pinned_sha,
            secrets,
            footer,
        )
    except skillreview.SkillError as exc:
        reason = f"skill review payload refused ({exc.code}) - see the redacted log ({log_path})"
        return ("skill_payload_invalid", reason, EXIT_AGENT, *([None] * 11), False)
    except Exception:
        reason = f"skill review payload unreadable - see the redacted log ({log_path})"
        return ("skill_payload_invalid", reason, EXIT_AGENT, *([None] * 11), False)
    quiet = (
        payload.decision == "done"
        if payload.kind == "terminal"
        else not (payload.body is not None or payload.update is not None)
    )
    if force_write and quiet and payload.kind == "review":
        reason = "skill review payload refused (skill_pending_resolve)"
        return ("skill_payload_invalid", reason, EXIT_AGENT, *([None] * 11), False)
    if owes_reply and quiet and (payload.kind == "terminal" or not head_ledger):
        reason = "skill review payload refused (skill_open_unanswered)"
        return ("skill_payload_invalid", reason, EXIT_AGENT, *([None] * 11), False)

    def done(
        status, reason, code, url=None, rid=None, event=None, resolved=None, replied=None,
        unresolved=None, notes=None, link=None, text=None, signoff=None, dismissed=None,
    ):  # fmt: skip
        summary = skillreview.ledger_summary(payload, policy, pinned_sha, link or url)
        return (
            status, reason, code, url, rid, event, resolved, replied, unresolved, summary, notes,
            text, signoff, dismissed, True,
        )  # fmt: skip

    if payload.kind == "terminal":
        resolved = None
        thread_notes = None
        if payload.decision == "done" and resolve and not no_publish:
            # Nothing new to post, but the bot's own ledger at this head may have cleared
            # threads it opened: resolve them now instead of waiting for a later write.
            _liveness(job_id, phase="publish")
            try:
                r = _publish_skill_review(
                    repo, pr_number, pr_url, pinned_sha, payload, policy, secrets, footer,
                    resolve=resolve, reply=False, pending=pending_resolve,
                )  # fmt: skip
            except (FrankyError, DockerError):
                r = {"status": "threads_failed"}  # a read hiccup never fails a quiet round
            if r["status"] == "review_complete":
                resolved, thread_notes = r["resolved"], r["notes"]
        prior = payload.prior_review_id
        if prior:
            # Keep the link only when it names one of the bot's own ledger reviews here.
            reviews = _read_pr_reviews(repo, pr_number, secrets)
            known = skillreview.bot_ledger_reviews(reviews or [], policy)
            prior = prior if any(r.get("id") == prior for r, _l in known) else None
        return done(
            "review_complete",
            f"skill round ended without a review ({payload.decision})",
            EXIT_SUCCESS,
            resolved=resolved,
            # A terminal round is never refused: pending resolves wait for a later write.
            notes=(thread_notes or [])
            + (["pending_resolve_skipped:1"] if pending_resolve and not resolved else [])
            or None,
            link=f"{pr_url}#pullrequestreview-{prior}" if prior else None,
        )
    if no_publish:
        # The final text a publish would post, comments folded in and re-validated.
        text = payload.body if payload.body is not None else (payload.update or {}).get("body")
        try:
            if payload.body is not None and payload.comments:
                text = skillreview.fold_comments(
                    payload.body, payload.comments, footer, policy, payload.ledger or {}
                )
        except skillreview.SkillError as exc:
            reason = (
                f"skill review payload refused ({exc.code}) - see the redacted log ({log_path})"
            )
            return ("skill_payload_invalid", reason, EXIT_AGENT, *([None] * 11), False)
        return done(
            "review_complete",
            "skill review validated (publish=False, nothing written to GitHub)",
            EXIT_SUCCESS,
            text=text,
        )
    # Re-check the LIVE head immediately before publishing, as every review does.
    _liveness(job_id, phase="publish")
    r = _publish_skill_review(
        repo, pr_number, pr_url, pinned_sha, payload, policy, secrets, footer,
        resolve=resolve, reply=reply, allow_approve=allow_approve, base_sha=base_sha,
        pending=pending_resolve,
    )  # fmt: skip
    return done(
        r["status"], r["reason"], r["exit_code"], r["review_url"], r["review_id"], r["event"],
        r["resolved"], r["replied"], r["unresolved"], r["notes"], signoff=r["signoff"],
        dismissed=r["dismissed"],
    )  # fmt: skip


def _read_skill_policy_file(path: Path) -> skillreview.SkillPolicy:
    """Read the caller's skill policy from a bounded, caller-owned regular file (never a link)."""
    error = (
        "--skill-policy must be a regular JSON file owned by the caller, not writable by "
        "others, of at most 16 KiB"
    )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o022
            ):
                raise ValueError(error)
            raw = source.read(16 * 1024 + 1)
        if len(raw) > 16 * 1024:
            raise ValueError(error)
        return skillreview.parse_policy_text(raw.decode("utf-8"))
    except (OSError, UnicodeError) as exc:
        raise FrankyError(error, code=EXIT_USAGE, kind="usage_error") from exc
    except ValueError as exc:
        # A policy refusal names the key, never a value.
        raise FrankyError(str(exc)[:300], code=EXIT_USAGE, kind="usage_error") from exc


# The host wrapper accepts only this exact dismissal text.
DISMISS_MESSAGE = "Withdrawn: a later automated review round could not approve this PR."
_SIGNOFF_FIXED_TEXT = (
    "**Looks good: no findings above nit.** A human must approve it, because of the repo's "
    "sign-off rules."
)


def _skill_signoff(gh, repo: str, pr_number: int, head_sha: str, base_sha: str | None):
    """The human sign-off floor for an approvable skill round, or None when no floor applies.

    Paths (`.github/human-signoff-paths`), a change to either sign-off file, then content rules
    (`.github/human-signoff-content`, read at the PR base): see `reviewpr.signoff_reason` and
    `reviewpr.content_signoff`. Every unreadable input is a floor (reason `unreadable`)."""
    unreadable = {"reason": "unreadable", "path": None, "rule": None, "more": 0}
    try:
        fcode, fout, _ferr = gh(
            ["api", f"repos/{repo}/pulls/{pr_number}/files?per_page=100", "--paginate", "--slurp"]
        )
    except (FrankyError, DockerError):
        return unreadable
    files = _paged_list(fout) if fcode == 0 else None
    globs: list = []

    def read_globs():
        if not globs:
            globs.append(fetch_signoff_globs(repo, base_sha or "", os.environ))
        return globs[0]

    reason = signoff_reason(files, read_globs)
    if reason is not None or not files:
        return reason
    rules = fetch_signoff_content_rules(repo, base_sha or "", os.environ)
    if rules is None:
        return unreadable
    if not rules:
        return None

    def read_file(path: str, side: str):
        return fetch_repo_file(
            repo, path, base_sha if side == "base" else head_sha, os.environ,
            max_bytes=CONTENT_FILE_MAX_BYTES, absent=None,  # a side that must exist is missing
        )  # fmt: skip

    return content_signoff(files, rules, read_file)


def _publish_skill_review(
    repo: str,
    pr_number: int,
    pr_url: str,
    pinned_sha: str,
    payload: skillreview.SkillPayload,
    policy: skillreview.SkillPolicy,
    secrets: list[str],
    footer: str,
    *,
    resolve: bool,
    reply: bool,
    allow_approve: bool = False,
    base_sha: str | None = None,
    pending: bool = False,
) -> dict:
    """Post a validated skill payload through the host wrapper shapes; returns result fields.

    Keys: status, reason, exit_code, review_url, review_id, event, resolved, replied,
    unresolved, notes, signoff, dismissed. At most one review write: a COMMENT or APPROVE review
    (POST) or a ledger update (PUT). Threads are written only after it, with the head unmoved.
    Only the bot's own open threads are resolved. Every thread the bot started whose finding
    this round's ledger lists open is reopened when resolved, then gets one reply, every round:
    the payload's, else `skillreview.fallback_reply`. Nothing is posted when the head moved.

    An approvable round is a clean one (`skillreview.approval_eligible`: no open finding, no
    inline comment, no prior open finding left open or dropped, PR reviews readable). For such a
    round the human sign-off floor is always computed (`_skill_signoff`); when it applies the body
    gains the sign-off paragraph and the result `signoff`. Without a floor and with
    `allow_approve` the review is an APPROVE ending with the `bot-review` marker, reconciled like
    the legacy path (`_approve_review`): a confirmed refusal posts a COMMENT instead, an unknown
    outcome (including an absent review after a possibly written POST) is `publish_uncertain`, with
    no further write. A quiet round (ledger update) approves with a new review instead of the PUT;
    an APPROVED update target is replaced by a new COMMENT review. Under `allow_approve`, a round
    that does not post an APPROVE first dismisses the bot's newest APPROVED review (when it is the
    bot's latest deciding one) with the fixed `DISMISS_MESSAGE`, head re-checked before; a failed
    dismissal is note `dismiss_failed` and the round posts as REQUEST_CHANGES instead (a quiet round
    as a new REQUEST_CHANGES review), so the bot's own stale approval never stands. A PUT may edit
    only the newest ledger review of the bot.
    """
    gh = _host_gh(pr_url)
    notes: dict[str, int] = {}

    def note(code: str) -> None:
        notes[code] = notes.get(code, 0) + 1

    def stale(check_base: bool = False) -> bool:
        meta: dict = {}
        live = fetch_pr_head_sha(repo, pr_number, os.environ, meta_sink=meta)
        if live is None or live.lower() != pinned_sha.lower():
            return True
        # The sign-off floor was read at the base commit: a moved base voids it.
        return check_base and (meta.get("base_sha") or "").lower() != (base_sha or "").lower()

    signoff = None
    dismissed = None
    unresolved = None

    def result(status, reason, code, url=None, rid=None, event=None, resolved=None, replied=None):
        return {
            "signoff": signoff,
            "dismissed": dismissed,
            "status": status,
            "reason": reason,
            "exit_code": code,
            "review_url": url,
            "review_id": rid,
            "event": event,
            "resolved": resolved,
            "replied": replied,
            "unresolved": unresolved,
            "notes": [f"{k}:{v}" for k, v in sorted(notes.items())],
        }

    stale_result = result(
        "publish_blocked_stale_head",
        f"{pr_url}'s head changed since the review started (reviewed {pinned_sha}) - "
        "refusing to publish a stale review",
        EXIT_AGENT,
    )

    def uncertain_result():
        return result(
            "publish_uncertain",
            f"an APPROVE review on {pr_url} may or may not have been posted - check the PR "
            "before acting; nothing was reposted",
            EXIT_NETWORK,
        )

    if stale():
        return stale_result

    writes = payload.kind == "review" and (payload.body is not None or payload.update is not None)
    # After any review write the host also resolves the pending threads itself (bound, finding
    # cleared, no person last), even when the payload does not list them. A round with nothing to
    # post does the same on the bot's own ledger at this head (see `head_ledger` below).
    want_resolve = bool(resolve)
    # An open finding owes a reply on its thread even when the payload lists none.
    has_open = payload.kind == "review" and skillreview.ledger_counts(payload.ledger, policy)[0] > 0
    want_reply = bool(reply and (payload.replies or has_open))
    # A clean round with no inline comment may be approved (when nothing on the PR contradicts it).
    clean_round = payload.kind == "review" and skillreview.approval_eligible(payload, [], policy)
    # Under --allow-approve a round that cannot approve must not leave a stale bot approval
    # standing, so the reviews are read for every review round that writes.
    check_approval = allow_approve and writes
    # Read before any write, so the prior ledger can never be the review this run posts.
    reviews = None
    if payload.update or want_resolve or want_reply or clean_round or check_approval:
        reviews = _read_pr_reviews(repo, pr_number, secrets)
    ledgers = skillreview.bot_ledger_reviews(reviews or [], policy)
    priors = [led for _r, led in ledgers]
    eligible = (
        clean_round
        and reviews is not None
        and skillreview.approval_eligible(payload, priors, policy)
    )
    if (
        allow_approve
        and clean_round
        and reviews is not None
        and not eligible
        and not skillreview.prior_settled(priors, payload.ledger or {}, policy)
    ):
        note("prior_open")  # an earlier open finding was left open or dropped
    stale_approval = None
    if check_approval:
        if reviews is None:
            note("approval_unverified")  # cannot tell whether an approval stands
        else:
            latest = skillreview.latest_bot_decision(reviews, policy)
            if latest is not None and latest.get("state") == "APPROVED":
                stale_approval = latest.get("id")

    parsed = _json_dict

    target = approved_target = None
    if payload.update:
        target = payload.update["review_id"]
        if reviews is None:
            return result("publish_failed", "could not read the PR reviews", EXIT_NETWORK)
        # Only the newest ledger review of the bot may be edited.
        latest = ledgers[-1][0] if ledgers else None
        row = latest if latest is not None and latest.get("id") == target else None
        # An approval, or one branch protection dismissed after a push, is not edited:
        # its body goes out as a new review instead.
        approved_target = row is not None and row.get("state") in ("APPROVED", "DISMISSED")
        if row is None or not (
            approved_target
            or (
                row.get("state") == "COMMENTED"
                and not any(m in str(row.get("body") or "") for m in _APPROVE_MARKERS)
            )
        ):
            return result(
                "skill_payload_invalid",
                "skill review payload refused (skill_update_target)",
                EXIT_AGENT,
            )
        # A held review is never edited either: its hold must stay visible on the PR.
        # While a resolve is pending, a PUT could erase the ledger that holds the cleared
        # state (and so the retry): the update body goes out as a new review instead.
        # So does an update that would drop a `comment_url` the target lists, or that clears a
        # bound finding: the binding must survive a failed resolve.
        approved_target = (
            approved_target
            or skillreview.held(ledgers[-1][1], policy)
            or (resolve and pending)
            or skillreview.update_needs_new_review(ledgers[-1][1], payload.ledger, priors, policy)
        )
    if eligible:
        signoff = _skill_signoff(gh, repo, pr_number, pinned_sha, base_sha)
        if stale():
            return stale_result
    approve = eligible and allow_approve and signoff is None
    text = payload.body if payload.body is not None else (payload.update or {}).get("body")
    if text is not None and signoff is not None:
        # The reason never silently disappears: the full paragraph, else a fixed short one.
        for para in (signoff_text(signoff), _SIGNOFF_FIXED_TEXT):
            try:
                text = skillreview.add_signoff(
                    text, para, footer, policy, payload.ledger or {}, secrets
                )
                break
            except skillreview.SkillError:
                note("signoff_text_shortened")
        else:
            return result(
                "skill_payload_invalid",
                "skill review payload refused (skill_body_cap)",
                EXIT_AGENT,
            )

    url = rid = event = None
    wrote = identity_ok = False
    reason = "no review was needed; nothing was posted"
    status = "review_complete"
    post = ["api", "-X", "POST", f"repos/{repo}/pulls/{pr_number}/reviews", "--input", "-"]
    posted = False
    if approve:
        marker = f"<!-- {APPROVE_MARKER}:{uuid.uuid4().hex} -->"
        body = {
            "event": "APPROVE",
            "body": f"{text}\n\n{marker}",
            "commit_id": pinned_sha,
            "comments": [],
        }
        if len(body["body"]) > policy.max_body_chars:
            note("approve_body_cap")  # the marker does not fit: post the body as a COMMENT
            kind = "skipped"
        else:
            if stale(check_base=True):
                return stale_result
            kind, gout, aevent, maybe_written = _approve_review(
                gh, repo, pr_number, pinned_sha, post, body, marker, absent_is_unwritten=False
            )
        if kind == "unknown":
            return uncertain_result()
        if kind == "ok":
            resp = parsed(gout)
            url, rid, event = resp.get("html_url"), resp.get("id"), aevent
            status, reason = "review_published", f"published a {event} review"
            wrote, identity_ok, posted = (
                True,
                skillreview.is_bot_user(resp.get("user"), policy),
                True,
            )
        elif kind == "unwritten":  # a confirmed refusal: nothing was written
            if stale():
                return stale_result
            note("approve_refused")  # a refused approval is posted as a COMMENT below
    block = False
    if not posted and stale_approval is not None:
        # This round does not approve: the bot's own older approval must not stand.
        if stale():
            return stale_result
        try:
            dcode, dout, _derr = gh(
                [
                    "api",
                    "-X",
                    "PUT",
                    f"repos/{repo}/pulls/{pr_number}/reviews/{stale_approval}/dismissals",
                    "--input",
                    "-",
                ],
                input=json.dumps({"message": DISMISS_MESSAGE, "event": "DISMISS"}),
            )
        except (FrankyError, DockerError):
            dcode = 1
        if dcode == 0:
            dismissed = stale_approval
        else:
            # Fail closed: the bot's newer REQUEST_CHANGES overrides its own stale APPROVE.
            note("dismiss_failed")
            block = True
    if posted:
        pass
    elif payload.body is not None or (payload.update and (approved_target or block)):
        body = {
            "event": "REQUEST_CHANGES" if block else "COMMENT",
            "body": text,
            "commit_id": pinned_sha,
            "comments": payload.comments or [],
        }
        if stale():
            return stale_result
        gcode, gout, gerr = gh(post, input=json.dumps(body))
        if gcode != 0 and body["comments"] and _is_422(gerr):
            # The anchors were rejected: nothing was written. Re-check the head, then post once
            # more with the comments folded into the body.
            if stale():
                return stale_result
            try:
                body = {
                    **body,
                    "body": skillreview.fold_comments(
                        payload.body, body["comments"], footer, policy, payload.ledger or {}
                    ),
                    "comments": [],
                }
            except skillreview.SkillError as exc:
                return result(
                    "skill_payload_invalid",
                    f"skill review payload refused ({exc.code})",
                    EXIT_AGENT,
                )
            note("anchors_folded")
            gcode, gout, gerr = gh(post, input=json.dumps(body))
        if gcode != 0:
            return result(
                "publish_failed",
                f"posting the GitHub review failed: {redact(gerr.strip(), secrets)[:500]}",
                EXIT_NETWORK,
            )
        resp = parsed(gout)
        url, rid, event = resp.get("html_url"), resp.get("id"), body["event"]
        status, reason = "review_published", f"published a {event} review"
        wrote, identity_ok = True, skillreview.is_bot_user(resp.get("user"), policy)
    elif payload.update:
        put = [
            "api",
            "-X",
            "PUT",
            f"repos/{repo}/pulls/{pr_number}/reviews/{target}",
            "--input",
            "-",
        ]
        if stale():
            return stale_result
        gcode, gout, gerr = gh(put, input=json.dumps({"body": text}))
        if gcode != 0:
            return result(
                "publish_failed",
                f"updating the GitHub review failed: {redact(gerr.strip(), secrets)[:500]}",
                EXIT_NETWORK,
            )
        resp = parsed(gout)
        rid, event = target, "COMMENT"
        url = resp.get("html_url") or f"{pr_url}#pullrequestreview-{target}"
        status, reason = "review_published", "updated the ledger of an existing review"
        wrote = True
        identity_ok = "user" not in resp or skillreview.is_bot_user(resp.get("user"), policy)

    resolved = 0 if resolve else None
    replied = 0 if reply else None
    unresolved = 0 if resolve and reply else None
    wrote_now = wrote  # a review write in this run, before the head-ledger proof below
    if (want_resolve or want_reply) and not wrote and reviews is not None:
        # Nothing was written this round: the bot's own ledger review at this exact head (read
        # with the read token, author a REST Bot with the exact login) is the identity proof.
        head_ledger = any(
            str(led.get("reviewed_sha") or "").lower() == pinned_sha.lower() for _r, led in ledgers
        )
        if head_ledger:
            wrote = identity_ok = True
            note("threads_on_head_ledger")
    if want_resolve or want_reply:
        if not wrote:
            if payload.resolve or want_reply:
                note("resolve_no_ledger")
        elif not identity_ok:
            note("identity_mismatch")
    if (want_resolve or want_reply) and wrote and identity_ok and not stale():
        nodes = _read_review_threads(gh, repo, pr_number, secrets, SKILL_THREADS_QUERY)
        if nodes is None:
            note("threads_unreadable")
            nodes = []
        own = [n for n in nodes if skillreview.own_thread(n, policy)]
        try:
            ambiguous, malformed = skillreview.binding_report(priors)
            for code, n in (("binding_ambiguous", ambiguous), ("ledger_duplicate_ids", malformed)):
                if n:
                    notes[code] = notes.get(code, 0) + n
            # A ledger this run did not post never clears a thread: with no write, only the
            # posted ledgers clear, and this round's ledger may still keep a thread open.
            new = payload.ledger if wrote_now else None
            ok_ids = skillreview.resolvable_threads(own, priors, new, policy)
            host_ids = skillreview.pending_resolves(own, priors, policy, new)
            if not wrote_now:
                ok_ids &= skillreview.resolvable_threads(own, priors, payload.ledger, policy)
                host_ids = [i for i in host_ids if i in ok_ids]
            bindings = {}
            if reviews is None:
                # Not the same as an empty history: no thread of the bot's own is due.
                if reply and has_open:
                    note("history_unreadable")
            elif want_reply:
                led = payload.ledger or {}
                bindings = skillreview.reply_bindings(nodes, priors, led, policy)
                unbound = skillreview.unbound_open(nodes, bindings, led, policy)
                if unbound:
                    notes["reply_unbound"] = unbound
        except (TypeError, AttributeError, KeyError, ValueError):
            # Malformed history after the write: no write on the bot's own threads.
            note("ledger_unreadable")
            ok_ids, bindings, host_ids = set(), {}, []
        by_id = {n["id"]: n for n in own if isinstance(n.get("id"), str)}
        writes: list[list[tuple[str, list[str]]]] = []  # a reopen and its reply stay together
        if want_resolve:
            queued: list[str] = []
            for tid in payload.resolve or []:
                node = by_id.get(tid)
                if node is None:
                    note("resolve_not_ours")
                elif tid not in ok_ids:
                    note("resolve_not_cleared")
                elif tid not in queued:
                    queued.append(tid)
            # Pending threads the payload left out: the host resolves them itself.
            queued += [tid for tid in host_ids if tid not in queued]
            for tid in queued:
                argv = ["api", "graphql", "-f", f"query={RESOLVE_MUTATION}", "-F", f"id={tid}"]
                writes.append([("resolve", argv)])
        if want_reply:
            due, others = {}, set()
            for n in nodes:
                if skillreview.bot_started(n, policy):
                    cid = skillreview.skill_reply_target(n, bindings, payload.ledger or {}, policy)
                else:
                    cid = skillreview.other_reply_target(n, policy)
                    others.add(cid)
                if cid is not None:
                    due[cid] = n

            own_sent = other_sent = 0

            def add_reply(cid: int, body: str) -> None:
                nonlocal own_sent
                node = due.pop(cid)  # one reply per thread
                if cid not in others:
                    if own_sent >= skillreview.MAX_OWN_REPLIES:
                        note("reply_over_cap")
                        return
                    own_sent += 1
                group = []
                if resolve and cid not in others and skillreview.can_unresolve(node):
                    argv = [
                        "api", "graphql", "-f", f"query={UNRESOLVE_MUTATION}",
                        "-F", f"id={node['id']}",
                    ]  # fmt: skip
                    group.append(("unresolve", argv))
                argv = [
                    "api", "-X", "POST",
                    f"repos/{repo}/pulls/{pr_number}/comments/{cid}/replies",
                    "-f", f"body={body}",
                ]  # fmt: skip
                writes.append([*group, ("reply", argv)])

            for r in payload.replies or []:
                other = r["comment_id"] in others
                cap = skillreview.MAX_OTHER_REPLY_CHARS if other else MAX_REPLY_CHARS
                if r["comment_id"] not in due:
                    note("reply_not_due")
                elif not skillreview.postable(r["body"], cap):
                    note("reply_refused")
                elif other and other_sent >= skillreview.MAX_OTHER_REPLIES:
                    note("reply_over_cap")
                else:
                    body = r["body"]
                    if other:
                        other_sent += 1
                        # No mention ping in a thread someone else started.
                        body = skillreview.quiet_mentions(body)
                    add_reply(r["comment_id"], body)
            for cid in [c for c in due if c not in others]:
                body = skillreview.fallback_reply(bindings[cid], pinned_sha, secrets)
                if skillreview.postable(body, MAX_REPLY_CHARS):
                    add_reply(cid, body)
                else:
                    note("reply_refused")
        # The head was checked just above; re-check before a group would pass 10 thread writes.
        # Three failures in a row skip the rest of that kind only: resolve and reply can use
        # different tokens. A refused reopen does not count: an older wrapper refuses that shape.
        since = 0
        failed = {"resolve": 0, "reply": 0}
        for group in writes:
            if failed[group[-1][0]] >= 3:
                note("thread_writes_stopped")
                continue
            if since + len(group) > 10:
                if stale():
                    break
                since = 0
            since += len(group)
            for what, argv in group:
                try:
                    gcode, _gout, gerr = gh(argv)
                except (FrankyError, DockerError, ValueError) as exc:
                    gcode, gerr = 1, str(exc)
                if what in failed:
                    failed[what] = failed[what] + 1 if gcode else 0
                if gcode == 0:
                    if what == "resolve":
                        resolved += 1
                    elif what == "unresolve":
                        unresolved += 1
                    else:
                        replied += 1
                else:
                    if what == "unresolve":
                        note("unresolve_failed")
                    err = redact(gerr.strip(), secrets)[:200]
                    click.echo(f"franky: could not {what} a thread: {err}", err=True)
    return result(status, reason, EXIT_SUCCESS, url, rid, event, resolved, replied)


def _publish_review(
    repo: str,
    pr_number: int,
    pr_url: str,
    pinned_sha: str,
    shaped: dict,
    secrets: list[str],
    allow_approve: bool = False,
    resolve_fixed: bool = False,
    reply_prior: bool = False,
    prior_url: str | None = None,
    base_sha: str | None = None,
    footer: str | None = None,
) -> tuple[str, str, int, str | None, int | None, str | None, int | None, int | None]:
    """Post the review as inline comments on the pinned commit; returns the result fields
    (status, reason, exit code, review url, review id, event posted, threads resolved,
    threads replied).

    Fetches the PR files to learn which lines are commentable, re-checks the head, then POSTs.
    If GitHub rejects the anchors (422), retries ONCE with every finding in the body.

    With `allow_approve` the event may be APPROVE; the payload then ends with a unique
    `<!-- bot-review:<nonce> -->` marker. If that POST does not succeed:
    - HTTP 422 with inline comments: retry once as a body-only APPROVE after a head check;
    - a confirmed refusal (wrapper refusal line, or HTTP 422) wrote nothing: re-check the head and
      post COMMENT instead;
    - anything else (timeout, other failure, unparsable reply) is reconciled first: list the PR's
      reviews (two reads) for one on this commit that carries the marker. Found: report it as
      published with its own state. Absent: nothing was written, post COMMENT. Unknown (a read
      failed), or the head moved while an APPROVE may be on the PR: never repost, end with status
      `publish_uncertain` so the caller looks at the PR before acting.
    With `allow_approve`, an APPROVE also needs no human sign-off floor: when a changed path is
    listed in the repo's `.github/human-signoff-paths` (read at `base_sha`, the PR base commit),
    the PR changes that file, or the file or the PR file list cannot be read, the event is COMMENT.
    With `resolve_fixed`, after a successful post and an unmoved head, resolve the publishing
    bot's matching threads for findings marked resolved (login from the POST response). With
    `reply_prior`, the same pass replies once on its threads whose finding is still open.
    """
    gh = _host_gh(pr_url)

    def stale() -> bool:
        live = fetch_pr_head_sha(repo, pr_number, os.environ)
        return live is None or live.lower() != pinned_sha.lower()

    def fail(status: str, reason: str, code: int):
        return (status, reason, code, None, None, None, None, None, None)

    stale_result = fail(
        "publish_blocked_stale_head",
        f"{pr_url}'s head changed since the review started (reviewed {pinned_sha}) - "
        "refusing to publish a stale review",
        EXIT_AGENT,
    )
    uncertain_result = fail(
        "publish_uncertain",
        f"an APPROVE review on {pr_url} may or may not have been posted - check the PR "
        "before acting; nothing was reposted",
        EXIT_NETWORK,
    )
    if stale():
        return stale_result
    files: list | None = None
    fcode, fout, _ferr = gh(
        ["api", f"repos/{repo}/pulls/{pr_number}/files?per_page=100", "--paginate", "--slurp"]
    )
    if fcode == 0:
        files = _paged_list(fout)
    if stale():
        return stale_result

    notes: list[str] = []
    caller_shaped = shaped
    signoff = None
    globs_cache: list = []  # one read of the globs file, shared by the decision and the reason

    def read_globs():
        if not globs_cache:
            globs_cache.append(fetch_signoff_globs(repo, base_sha or "", os.environ))
        return globs_cache[0]

    # The floor also turns REQUEST_CHANGES into COMMENT: a block the bot can never clear
    # with an approval would stay on the PR until a human dismissed it.
    would_be = review_event(shaped, True)
    if (
        allow_approve
        and would_be in ("APPROVE", "REQUEST_CHANGES")
        and human_signoff_required(files, read_globs)
    ):
        allow_approve = False
        notes.append(" (human sign-off required)")
        if would_be == "APPROVE":
            signoff = signoff_reason(files, read_globs)
            shaped = {**shaped, "signoff": signoff}

    commentable = commentable_lines(files or [])
    post = ["api", "-X", "POST", f"repos/{repo}/pulls/{pr_number}/reviews", "--input", "-"]
    marker = f"<!-- {APPROVE_MARKER}:{uuid.uuid4().hex} -->"

    def build(allow: bool, body_only: bool = False) -> dict:
        if body_only:
            p = build_body_only_payload(shaped, pinned_sha, secrets, allow, prior_url, footer)
        else:
            p = build_review_payload(
                shaped, commentable, pinned_sha, secrets, allow, prior_url, footer
            )
        if p["event"] == "APPROVE":
            p["body"] += f"\n\n{marker}"
        return p

    def send(p: dict):
        return _send_review(gh, post, p)

    parsed = _json_dict
    maybe_written = False

    def approve(p: dict):
        """POST an APPROVE payload: ("ok", gout, event), ("unwritten", err, None) or
        ("unknown", err, None)."""
        nonlocal maybe_written
        kind, out, event, written = _approve_review(
            gh, repo, pr_number, pinned_sha, post, p, marker
        )
        maybe_written = maybe_written or written
        return kind, out, event

    payload = build(allow_approve)
    if payload["event"] == "APPROVE":
        kind, gout, event = approve(payload)
        if kind == "unwritten" and payload["comments"] and _is_422(gout):
            if stale():
                return uncertain_result if maybe_written else stale_result
            payload = build(True, body_only=True)
            notes.append(" (inline anchors rejected, posted body-only)")
            kind, gout, event = approve(payload)
        if kind == "unknown":
            return uncertain_result
        if kind == "unwritten":
            if stale():
                return uncertain_result if maybe_written else stale_result
            allow_approve = False
            notes = [" (APPROVE not accepted, posted COMMENT)"]
            payload = build(False)
            gcode, gout, gerr = send(payload)
        else:
            gcode, gerr = 0, ""
            payload["event"] = event
    else:
        gcode, gout, gerr = send(payload)
    if files is None:
        notes.insert(0, " (could not read the PR files, posted body-only)")
    if gcode != 0 and payload["comments"] and _is_422(gerr):
        # Re-check before the second write: the author may have pushed during the first POST.
        if stale():
            return stale_result
        payload = build(allow_approve, body_only=True)
        gcode, gout, gerr = send(payload)
        notes.append(" (inline anchors rejected, posted body-only)")
    if gcode != 0:
        return fail(
            "publish_failed",
            f"posting the GitHub review failed: {redact(gerr.strip(), secrets)[:500]}",
            EXIT_NETWORK,
        )
    resp = parsed(gout)
    event = payload["event"]
    posted_at = resp.get("submitted_at")
    # The posted review's own timestamp is when its findings were raised (see build_handoff).
    shaped["posted_at"] = posted_at if isinstance(posted_at, str) else None
    if caller_shaped is not shaped:  # the sign-off copy must not hide the stamp from the handoff
        caller_shaped["posted_at"] = shaped["posted_at"]
    replied = resolved = None
    if (
        (resolve_fixed and any(f["status"] == "resolved" for f in shaped["findings"]))
        or (reply_prior and any(f["status"] == "open" for f in shaped["findings"]))
    ) and not stale():
        replied, resolved = _update_prior_threads(
            gh, repo, pr_number, shaped, _poster_login(resp), pinned_sha, secrets, stale,
            reply=reply_prior, resolve=resolve_fixed,
        )  # fmt: skip
    return (
        "review_published",
        f"published a {event} review" + "".join(notes),
        EXIT_SUCCESS,
        resp.get("html_url"),
        resp.get("id"),
        event,
        resolved,
        replied,
        signoff,
    )


def _require_commit_in_pr(repo: str, number: int, sha: str, pr_url: str) -> None:
    """Refuse (fail closed) unless `sha` is one of the PR's commits. Read-only; never a POST."""

    def refuse(why: str) -> FrankyError:
        return FrankyError(
            f"cannot confirm --at-sha {sha} is a commit of {pr_url}: {why}",
            code=EXIT_USAGE,
            kind="usage_error",
        )

    try:
        code, out, _err = run_gh(
            [
                "api",
                f"repos/{repo}/pulls/{number}/commits?per_page=100",
                "--paginate",
                "--slurp",
            ],
            os.environ,
            timeout=_resolve_gh_timeout(os.environ),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise refuse(f"gh failed ({type(exc).__name__})") from exc
    if code != 0:
        raise refuse(f"gh exited {code}")
    try:
        pages = json.loads(out)
    except ValueError as exc:
        raise refuse("unparseable response") from exc
    if not isinstance(pages, list):
        raise refuse("unexpected response shape")
    commits = [c for page in pages for c in (page if isinstance(page, list) else [page])]
    if not any(isinstance(c, dict) and str(c.get("sha", "")).lower() == sha for c in commits):
        raise refuse("commit not in the PR")


# Seconds per JIRA request in `review-pr`: a slow JIRA must not stall a review.
_REVIEW_JIRA_TIMEOUT = 5.0


def _review_ticket_context(
    pr_meta: dict, env: Mapping[str, str], secrets: list[str]
) -> tuple[list[str], list[dict]]:
    """Fetch the JIRA tickets a PR links, host-side, for the review prompt.

    Returns (redacted ticket texts, `context_sources` entries). A JIRA problem never fails the
    review: every error degrades to status "unavailable" with a machine `reason` (never ticket
    text). Only private repos are fetched (a public PR must not pull internal ticket text into
    its public review). Restricted (security-level) tickets are refused by `fetch_jira_issue`.
    After a connection or auth failure the remaining keys are not fetched.
    """
    keys = extract_jira_keys(
        pr_meta.get("title", ""), pr_meta.get("head_ref", ""), pr_meta.get("body", "")
    )
    configured = jira_configured(env)
    private = pr_meta.get("private") is True
    tickets: list[str] = []
    sources: list[dict] = []
    stopped = ""
    for key in keys:
        reason = ""
        if not configured:
            status, reason = "unconfigured", "unconfigured"
        elif not private:
            status, reason = "unavailable", "public_repo"
        elif stopped:
            status, reason = "unavailable", stopped
        else:
            try:
                text = redact(
                    fetch_jira_issue(
                        key,
                        env,
                        refuse_restricted=True,
                        scope_first=True,
                        timeout=_REVIEW_JIRA_TIMEOUT,
                    ),
                    secrets,
                ).strip()
            except Exception as exc:
                status = "unavailable"
                reason = getattr(exc, "reason", "network")
                if getattr(exc, "stop", False):
                    stopped = reason
            else:
                status = "included"
                if len(text) > PROSE_MAX_CHARS:
                    text, status = text[:PROSE_MAX_CHARS] + "\n[truncated]", "partial"
                # Comments are extra context: a failure here never changes the ticket's status.
                try:
                    notes = redact(
                        fetch_jira_comments(key, env, timeout=_REVIEW_JIRA_TIMEOUT), secrets
                    ).strip()
                except Exception:
                    notes = "(ticket comments unavailable)"
                if notes:
                    text = f"{text}\n\n{notes}"
                tickets.append(text)
        sources.append(
            {"kind": "jira", "ref": key, "status": status, **({"reason": reason} if reason else {})}
        )
    return tickets, sources


@main.command("review-pr")
@click.argument("pr_url")
@click.argument("instructions", required=False, default="")
@click.option(
    "--instructions-file",
    type=click.Path(path_type=Path),
    default=None,
    help="Read review instructions from an owner-only UTF-8 file instead of an argument.",
)
@click.option(
    "--expected-head-sha",
    "expected_head_sha",
    default=None,
    help="Refuse unless the PR's LIVE head SHA matches this (7-40 hex chars).",
)
@click.option(
    "--at-sha",
    "at_sha",
    default=None,
    help="Eval mode: review the PR frozen at this commit (40 hex; must be a commit of the PR). "
    "Requires --diff-base and --no-publish.",
)
@click.option(
    "--diff-base",
    "diff_base",
    default=None,
    help="Eval mode: diff the reviewed commit against this base commit (40 hex). "
    "Requires --at-sha.",
)
@click.option(
    "--no-publish",
    "no_publish",
    is_flag=True,
    default=False,
    help="Review but write nothing to GitHub; report findings only (default: publish a review).",
)
@click.option(
    "--allow-approve",
    "allow_approve",
    is_flag=True,
    default=False,
    help="Let the review be an APPROVE when no finding above nit (blocking, Major, or question) "
    "is left open and "
    "nothing was dropped as malformed. The caller must gate this (e.g. branch protection). "
    "Refused with --no-publish.",
)
@click.option(
    "--resolve-fixed",
    "resolve_fixed",
    is_flag=True,
    default=False,
    help="After publishing, resolve this bot's own review threads for findings the re-review "
    "marked resolved (unambiguous matches only). Requires --thread; refused with --no-publish.",
)
@click.option(
    "--reply-prior",
    "reply_prior",
    is_flag=True,
    default=False,
    help="After publishing, reply once on this bot's own review threads whose finding the "
    "re-review kept open (never twice in a row; every round with --skill). Requires --thread; "
    "refused with --no-publish.",
)
@click.option(
    "--skill",
    "skill",
    default=None,
    help="Run this team skill (from the `team` setup) as the review method instead of Franky's "
    "own. Needs --skill-policy; the host validates and posts what the skill prepares, as a "
    "COMMENT, or as an APPROVE for a clean round with --allow-approve and no human sign-off "
    "floor. Refused with the --at-sha eval mode.",
)
@click.option(
    "--skill-policy",
    "skill_policy_path",
    type=click.Path(path_type=Path),
    default=None,
    help="JSON policy file for --skill (ledger schema, caps, bot login). Read on the host.",
)
@click.option(
    "--thread",
    "use_thread",
    is_flag=True,
    default=False,
    help="Keep one stored review session per PR and continue it on the next run "
    "(see `franky threads`).",
)
@click.option(
    "--rubric-version",
    "rubric_version",
    default="",
    help="Rubric label pinned to the --thread session; a different value starts a new session.",
)
@click.option(
    "--engine",
    "engine",
    default=None,
    # Same registry-derived choice as `build` (see that command's note).
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "-v",
    "--verbose",
    "verbose",
    is_flag=True,
    default=False,
    help="Stream raw agent output to stderr during the run (also: FRANKY_VERBOSE=1).",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit a single JSON result/error object on stdout."
)
@click.option(
    "-q",
    "--quiet",
    "quiet",
    is_flag=True,
    help="Suppress progress + the update hint (implied by --json).",
)
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the run after N seconds (default 1800).",
)
@click.pass_context
def review_pr(
    ctx: click.Context,
    pr_url: str,
    instructions: str,
    instructions_file: Path | None,
    expected_head_sha: str | None,
    at_sha: str | None,
    diff_base: str | None,
    no_publish: bool,
    allow_approve: bool,
    resolve_fixed: bool,
    reply_prior: bool,
    skill: str | None,
    skill_policy_path: Path | None,
    use_thread: bool,
    rubric_version: str,
    engine: str | None,
    verbose: bool,
    as_json: bool,
    quiet: bool,
    max_duration: int | None,
) -> None:
    """Independently REVIEW an existing pull request - read-only, never merges.

    Example:
      franky review-pr https://github.com/you/repo/pull/42
      franky review-pr --no-publish -- https://github.com/you/repo/pull/42 "focus on error handling"
      franky review-pr --no-publish --instructions-file /private/path -- https://github.com/you/repo/pull/42

    Runs the SAME hardened, egress-controlled container as `build`/`iterate`. The prompt directs
    the agent to inspect the PR and run existing checks without changing GitHub or the checkout.
    The host publishes the result as COMMENT or REQUEST_CHANGES. Only --allow-approve can make it
    an APPROVE (no blocking, Major, or question finding left open, nothing dropped as malformed); if GitHub or
    a wrapper refuses it, the host posts a COMMENT instead and reports `review_event`.
    --resolve-fixed (needs --thread) then resolves the bot's own threads for fixed findings and
    reports `threads_resolved`. Nits are posted inline or not at all. Token permissions remain
    the enforced GitHub boundary for the autonomous container.

    --expected-head-sha pins the PR head you last observed; a live head that disagrees (checked
    BEFORE the pass starts, and again immediately BEFORE publishing) refuses rather than
    reviewing or publishing stale state. --no-publish reviews without writing anything to
    GitHub - read the findings from the --json result or the redacted log instead.
    --instructions-file reads an owner-only UTF-8 file instead of inline instructions.

    --thread keeps one review session per PR (repo + PR number, role reviewer) under
    ~/.franky/threads. A later run resumes it natively when the engine supports it (claude),
    otherwise starts a new session seeded with the stored findings, and never blocks the review.
    A run that finds the thread held by another process exits 4 (`thread_busy`).

    --json emits one machine-readable result/error object on stdout (status review_published or
    review_complete on success, including reviewed_sha/findings_summary/checks and, once
    published, review_url/review_id). Exit codes follow the documented taxonomy (0 ok, 2 usage,
    3 config, 4 task, 5 auth, 6 docker, 7 agent, 8 net, 9 timeout).
    A successful unpublished result also includes a bounded `review_body` and the shaped
    `findings` (all of them, at most 10 by the private result limit) with `findings_total`.

    --skill NAME --skill-policy FILE runs the team skill NAME (shipped by the profile's `team`
    setup) as the review method. The skill cannot post; the host validates the payload it
    prepares against the policy file and posts it as a COMMENT. --resolve-fixed and --reply-prior
    then act on the skill's own lists; together they also reopen each resolved thread the bot
    started whose finding is still open, and reply on it every round. A round with nothing to post
    ends `review_complete`. The result gains a `ledger` object. See docs/review.md.

    --at-sha/--diff-base (eval mode) freeze the review at a historical commit of the PR and diff
    it against a pinned base, blind to later PR state. They require --no-publish and refuse
    --thread and --expected-head-sha, so this mode can never write to GitHub or a thread.
    """
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    process_env = dict(os.environ)
    try:
        if not quiet:
            maybe_auto_update(out=_note)

        frozen = at_sha is not None or diff_base is not None
        if frozen:
            if at_sha is None or diff_base is None:
                raise FrankyError(
                    "--at-sha and --diff-base must be given together",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            at_sha, diff_base = at_sha.strip(), diff_base.strip()
            for flag, value in (("--at-sha", at_sha), ("--diff-base", diff_base)):
                if not _FULL_SHA_RE.match(value):
                    raise FrankyError(
                        f"{flag} {value!r} is not a full lowercase 40-hex commit SHA",
                        code=EXIT_USAGE,
                        kind="usage_error",
                    )
            if not no_publish or use_thread or expected_head_sha:
                raise FrankyError(
                    "--at-sha/--diff-base require --no-publish and cannot be combined with "
                    "--thread or --expected-head-sha",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )

        if (allow_approve or resolve_fixed or reply_prior) and no_publish:
            raise FrankyError(
                "--allow-approve/--resolve-fixed/--reply-prior publish to GitHub and cannot be combined "
                "with --no-publish",
                code=EXIT_USAGE,
                kind="usage_error",
            )
        if (resolve_fixed or reply_prior) and not use_thread:
            raise FrankyError(
                "--resolve-fixed/--reply-prior require --thread (they need the prior findings)",
                code=EXIT_USAGE,
                kind="usage_error",
            )

        skill_policy = None
        if skill is not None or skill_policy_path is not None:
            if skill is None or skill_policy_path is None:
                raise FrankyError(
                    "--skill and --skill-policy must be given together",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            if not skillreview.SKILL_NAME_RE.match(skill):
                raise FrankyError(
                    "--skill must be a skill directory name (letters, digits, `.`, `_`, `-`)",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            if frozen:
                raise FrankyError(
                    "--skill cannot be combined with --at-sha/--diff-base",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            skill_policy = _read_skill_policy_file(skill_policy_path)

        expected_head_sha = (expected_head_sha or "").strip().lower()
        if expected_head_sha and not _SHA_RE.match(expected_head_sha):
            raise FrankyError(
                f"--expected-head-sha {expected_head_sha!r} is not a valid git SHA "
                "(7-40 hex chars)",
                code=EXIT_USAGE,
                kind="usage_error",
            )
        if instructions_file is not None:
            if instructions:
                raise FrankyError(
                    "--instructions-file and inline instructions are mutually exclusive",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            if (
                not no_publish
                or use_thread
                or verbose
                or not as_json
                or os.environ.get(FRANKY_VERBOSE_VAR)
            ):
                raise FrankyError(
                    "--instructions-file requires --no-publish --json without --thread or --verbose",
                    code=EXIT_USAGE,
                    kind="usage_error",
                )
            instructions = _read_review_instructions_file(instructions_file)
        else:
            instructions = (instructions or "").strip()[:PROSE_MAX_CHARS].strip()

        # Same config-file injection as `build`/`iterate` (see build's WHY comment).
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc
        try:
            review_footer()
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

        try:
            cfg = load_config(engine, os.environ, review_pr=True)
            # The host-side JIRA token/email are not in cfg.secret_values(); the ticket text
            # fetched below is the one place they could echo back, so redact them too.
            secrets = cfg.secret_values() + cfg_secrets_safe()
            repo, canonical_pr_url, pr_number = parse_review_pr_task(pr_url, cfg.allowed_repos)
        except FrankyError:
            raise
        except ValueError as exc:
            raise NetworkError(redact(str(exc), cfg_secrets_safe())) from exc
        if skill_policy is not None:
            # The posting login for the skill: a name, passed to the container as `-e GH_LOGIN`.
            cfg.passthrough_env[GH_LOGIN_VAR] = skill_policy.bot_login

        # Lock the thread BEFORE the head pin, so two runs for one PR can never interleave.
        thread = None
        if use_thread:
            thread = _open_thread(repo, pr_number, "reviewer")
            ctx.call_on_close(thread.close)

        pr_meta: dict = {}
        tickets: list[str] = []
        context_sources: list[dict] = []
        if frozen:
            # Fail closed: the pinned commit must belong to THIS PR. One read-only GET (no POST),
            # after every gate above. Nothing publishes in this mode, so no live-head pin.
            _require_commit_in_pr(repo, pr_number, at_sha, canonical_pr_url)
            pinned_sha = at_sha
        else:
            # Pin the LIVE head SHA before anything else runs - the review is grounded against
            # exactly this commit. A caller-supplied --expected-head-sha must agree with it now, or
            # we refuse rather than reviewing state the caller no longer expects (issue: review-pr
            # MVP). Unlike find_open_pr's best-effort idempotency check, an unreachable/unparseable
            # fetch here is fail-closed (NetworkError), not silently skipped.
            why: dict = {}
            live_sha = fetch_pr_head_sha(
                repo, pr_number, os.environ, meta_sink=pr_meta, error_sink=why
            )
            if live_sha is None:
                raise NetworkError(
                    f"could not read {canonical_pr_url}'s live head commit via the GitHub API "
                    f"({why.get('reason', 'unknown')}) - refusing"
                )
            if expected_head_sha and expected_head_sha != live_sha.lower():
                raise TaskRejected(
                    f"expected head sha {expected_head_sha!r} does not match "
                    f"{canonical_pr_url}'s current head {live_sha!r} - refusing (head changed)",
                    kind="head_changed",
                )
            if not re.fullmatch(r"[0-9a-fA-F]{40}", live_sha):
                raise NetworkError(
                    f"{canonical_pr_url}'s head commit is not a valid SHA - refusing"
                )
            pinned_sha = live_sha

        # Frozen (eval) runs stay hermetic: no tools. Otherwise reuse the PR fetch's `private`.
        if not frozen:
            _enable_atlassian(
                cfg,
                repo,
                secrets,
                private=pr_meta.get("private") is True,
                prose=not (quiet or as_json),
            )
        franky_img, proxy_img = _ensure_runtime(cfg)
        team_sink: dict = {}
        bundle, _setup_block, review_setup = _load_profile_bundle(
            None,
            process_env,
            secrets,
            cfg,
            # Frozen (eval) runs stay hermetic: the team files ship, no repository is fetched.
            None if frozen else (lambda: (repo, baseref.resolve_base_sha(repo, os.environ))),
            team_sink=team_sink,
        )
        if skill_policy_path is not None:
            where = skill_policy_path.resolve()
            if where in team_sink.get("files", ()) or any(
                where.is_relative_to(r) for r in team_sink.get("roots", ())
            ):
                raise ConfigError(
                    "--skill-policy must not sit inside a profile, setup or bundle input"
                )
        if skill is not None and skill not in team_sink.get("skills", ()):
            raise ConfigError(
                f"--skill {skill!r} is not in the profile's team setup "
                "(needs [setups] team with skills/<name>/SKILL.md)"
            )
        try:
            footer = review_footer(
                model=cfg.model,
                skill=skill or "review",
                version=_skill_version(team_sink.get("root"), skill),
            )
        except ValueError as exc:  # too long once the placeholders are filled in
            raise ConfigError(str(exc)) from exc
        if not frozen:
            # After the profile bundle: MCP env values are in `secrets` before ticket text is
            # redacted. Frozen (eval) mode never fetches tickets.
            tickets, context_sources = _review_ticket_context(pr_meta, os.environ, secrets)
        tickets_missing = bool(context_sources) and not any(
            src["status"] in ("included", "partial") for src in context_sources
        )
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)

        # Per-run nonce fenced into the prompt + parser, same anti-injection register as `plan`
        # (a hostile PR body/diff cannot plant a fixed sentinel to hijack the findings reported).
        nonce = _make_nonce()
        job_id = jobs.new_job_id()
        _record_run_start(
            job_id,
            command="review-pr",
            cfg=cfg,
            repo=repo,
            summary=canonical_pr_url,
            branch=None,
            thread_id=thread.id if thread else None,
        )
        _announce_start(job_id, "review-pr", as_json, quiet, profile_files=_profile_files(bundle))

        # Thread plan: the session id is written to record.json before the container starts.
        record = prior_sha = prior_handoff = incoming = None
        mode = plan_reason = ""
        run_kwargs: dict = {}
        now = datetime.now(timezone.utc)
        if thread is not None:
            record = threads.read_record(thread.path)
            prior_sha = (record or {}).get("last_sha")
            prior_handoff = (record or {}).get("handoff")
            mode, plan_reason = threads.plan_run(
                record,
                engine=cfg.engine.name,
                native=bool(cfg.engine.session_dir),
                model=cfg.model,
                rubric=rubric_version,
                session_bytes=threads.session_bytes(thread),
                now=now,
            )
        pending_resolve: list[str] = []
        cleared_threads: list[str] = []
        force_write = owes_reply = head_ledger = False
        if skill_policy is not None:
            # The skill must know its own earlier open findings and round: a read failure just
            # leaves the prompt as before.
            try:
                prior_leds = [
                    led
                    for _r, led in skillreview.bot_ledger_reviews(
                        _read_pr_reviews(repo, pr_number, secrets) or [], skill_policy
                    )
                ]
                prior_open = skillreview.open_prior_findings(prior_leds, skill_policy)
                prior_round = skillreview.prior_round(prior_leds)
                head_ledger = any(
                    str(led.get("reviewed_sha") or "").lower() == pinned_sha.lower()
                    for led in prior_leds
                )
                owes_reply = bool(prior_open and resolve_fixed and reply_prior)
                if resolve_fixed and prior_leds:
                    # Own threads bound to an already-cleared finding: this round must write.
                    nodes = _read_review_threads(
                        _host_gh(canonical_pr_url), repo, pr_number, secrets, SKILL_THREADS_QUERY
                    )
                    pending_resolve = skillreview.pending_resolves(
                        nodes or [], prior_leds, skill_policy
                    )[: skillreview.MAX_PENDING_RESOLVE]
                    # Every cleared own thread, a person's last word included: the skill reads
                    # each one end to end and decides whether to resolve it.
                    cleared_threads = skillreview.cleared_own_threads(
                        nodes or [], prior_leds, skill_policy
                    )[: skillreview.MAX_PENDING_RESOLVE]
                    # Force a write at most once per head: a resolve that always fails (a
                    # refusing wrapper, a token or login problem) must not block every round.
                    force_write = bool(pending_resolve or cleared_threads) and not head_ledger
            except (TypeError, AttributeError, KeyError, ValueError):
                # Malformed history: prompt as before, and nothing is owed.
                prior_open, prior_round, owes_reply = [], None, False
            prompt = build_skill_review_prompt(
                repo,
                canonical_pr_url,
                instructions,
                nonce,
                skill=skill,
                where=team_sink["where"],
                policy=skill_policy,
                head_sha=pinned_sha,
                operator_setup=review_setup,
                prior_open=prior_open,
                prior_round=prior_round,
                pending_resolve=pending_resolve if force_write else None,
                cleared_threads=cleared_threads,
                must_write=force_write,
                tickets=tickets,
                tickets_missing=tickets_missing,
            )
        else:
            prompt = build_review_pr_prompt(
                repo,
                canonical_pr_url,
                instructions,
                nonce,
                handoff=prior_handoff,
                last_sha=prior_sha,
                head_sha=pinned_sha,
                diff_base=diff_base,
                frozen=frozen,
                tickets=tickets,
                tickets_missing=tickets_missing,
                jira_tools=cfg.atlassian_tools,
                operator_setup="" if frozen else review_setup,
            )

        diagnostics: dict = {}
        # A failed resumed attempt never blocks the review: _thread_pass drops that session and
        # retries once in this run as a seeded session (new id, prior findings in the prompt).
        work_sink: dict = {"clean": True}
        code, output, duration, record, mode, plan_reason, run_kwargs, incoming = _thread_pass(
            cfg,
            prompt,
            franky_img,
            proxy_img,
            bundle,
            thread=thread,
            record=record,
            mode=mode,
            reason=plan_reason,
            role="reviewer",
            repo=repo,
            pr=pr_number,
            rubric=rubric_version,
            job_id=job_id,
            now=now,
            sha=pinned_sha,
            secrets=secrets,
            quiet=quiet,
            progress=progress,
            timeout=max_duration,
            diagnostics=diagnostics,
            work_sink=work_sink,
            private_prompt=instructions_file is not None,
            extra_secrets=cfg_secrets_safe(),
        )

        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        log_path = _write_log(output, secrets, footer=econ, run_id=job_id, env=os.environ)

        review_url: str | None = None
        review_id: int | None = None
        review_event_out: str | None = None
        signoff_out: dict | None = None
        dismissed_out: int | None = None
        threads_resolved: int | None = None
        threads_replied: int | None = None
        threads_unresolved: int | None = None
        findings_summary: str | None = None
        review_body: str | None = None
        checks: list | None = None
        findings_out: list | None = None
        findings_total: int | None = None
        shaped: dict | None = None
        ledger_out: dict | None = None
        skill_notes: list | None = None

        # Timeout first (124 is nonzero) -> dedicated timeout contract, before generic agent_error.
        if code == CONTAINER_TIMEOUT_CODE:
            status, reason, exit_code = "timeout", "exceeded max-duration", EXIT_TIMEOUT
        elif code != 0:
            status, reason, exit_code = "agent_error", f"agent exited {code}", EXIT_AGENT
        elif skill_policy is not None:
            (
                status,
                reason,
                exit_code,
                review_url,
                review_id,
                review_event_out,
                threads_resolved,
                threads_replied,
                threads_unresolved,
                ledger_out,
                skill_notes,
                review_body,
                signoff_out,
                dismissed_out,
                skill_ok,
            ) = _finish_skill_review(
                output,
                nonce,
                skill_policy,
                engine=cfg.engine.name,
                repo=repo,
                pr_number=pr_number,
                pr_url=canonical_pr_url,
                pinned_sha=pinned_sha,
                secrets=secrets,
                log_path=log_path,
                job_id=job_id,
                no_publish=no_publish,
                resolve=resolve_fixed,
                reply=reply_prior,
                allow_approve=allow_approve,
                base_sha=pr_meta.get("base_sha"),
                footer=footer,
                pending_resolve=bool(pending_resolve),
                force_write=force_write,
                owes_reply=owes_reply,
                head_ledger=head_ledger,
            )
            if skill_ok:
                # A minimal shape so a threaded run still commits its session; the skill reads
                # its own state from the PR, so the stored handoff carries no findings.
                shaped = {"findings": [], "summary": f"skill {skill} review", "checks": []}
        else:
            try:
                parsed = parse_review_findings(output, nonce)
            except Exception:
                parsed = None
            if parsed is None:
                status = "no_findings"
                reason = (
                    f"agent produced no parseable review findings - see the redacted log "
                    f"({log_path})"
                )
                exit_code = EXIT_AGENT
            elif not isinstance(parsed.get("findings"), list):
                # A review with no `findings` list is malformed, not a clean review: never report
                # it as complete with zero findings.
                status = "no_findings"
                reason = (
                    "agent review JSON has no `findings` list - treating as malformed, see the "
                    f"redacted log ({log_path})"
                )
                exit_code = EXIT_AGENT
            else:
                shaped = build_review_findings(parsed, threaded=thread is not None)
                if thread is not None:
                    if any(f["status"] == "accepted" for f in shaped["findings"]):
                        verify_accepted(
                            shaped,
                            _read_pr_reviews(repo, pr_number, secrets),
                            pinned_sha,
                            pr_meta.get("author"),
                            (prior_handoff or {}).get("findings"),
                            lambda login: _read_repo_permission(repo, login, secrets),
                        )
                    shaped["omitted_prior"] = threads.omitted_prior(shaped, prior_handoff, secrets)
                    shaped["prior_overflow"] = bool((prior_handoff or {}).get("overflow"))
                findings_summary = shaped["summary"]
                checks = shaped["checks"]
                if no_publish:
                    review_body = render_review_body(
                        shaped, pinned_sha, (prior_handoff or {}).get("review_url"), footer
                    )
                    if (
                        len(review_body) > 8000
                        or len(shaped["findings"]) > 10
                        or len(shaped["checks"]) > 20
                    ):
                        review_body = None
                        status = "agent_error"
                        reason = "unpublished review exceeds the private result limit"
                        exit_code = EXIT_AGENT
                    else:
                        status = "review_complete"
                        reason = "review pass complete (publish=False, nothing written to GitHub)"
                        exit_code = EXIT_SUCCESS
                        findings_total = len(shaped["findings"])
                        findings_out = [
                            {k: f[k] for k in _RESULT_FINDING_KEYS} for f in shaped["findings"]
                        ]
                else:
                    # Re-check the LIVE head immediately before publishing - never post a review
                    # over a PR that moved on mid-run (same register as --expected-head-sha above).
                    _liveness(job_id, phase="publish")
                    recheck_sha = fetch_pr_head_sha(repo, pr_number, os.environ)
                    if recheck_sha is None or recheck_sha.lower() != pinned_sha.lower():
                        status = "publish_blocked_stale_head"
                        reason = (
                            f"{canonical_pr_url}'s head changed since the review started "
                            f"(reviewed {pinned_sha}) - refusing to publish a stale review"
                        )
                        exit_code = EXIT_AGENT
                    else:
                        (
                            status,
                            reason,
                            exit_code,
                            review_url,
                            review_id,
                            review_event_out,
                            threads_resolved,
                            threads_replied,
                            signoff_out,
                        ) = _publish_review(
                            repo,
                            pr_number,
                            canonical_pr_url,
                            pinned_sha,
                            shaped,
                            secrets,
                            allow_approve=allow_approve,
                            resolve_fixed=resolve_fixed,
                            reply_prior=reply_prior,
                            prior_url=(prior_handoff or {}).get("review_url"),
                            base_sha=pr_meta.get("base_sha"),
                            footer=footer,
                        )

        thread_result = handoff = None
        if thread is not None:
            sink = run_kwargs.get("session_sink") or {}
            record, override = threads.finish_run(
                thread,
                record,
                mode=mode,
                code=code,
                shaped=shaped,
                sha=pinned_sha,
                tail=_output_tail(output),
                incoming=incoming,
                copy_status=sink.get("status"),
                secrets=secrets,
                now=datetime.now(timezone.utc),
                review_url=review_url,
            )
            handoff = record.get("handoff")
            thread_result = {
                "id": thread.id,
                "role": "reviewer",
                "engine": cfg.engine.name,
                "model": cfg.model,
                "rubric_version": rubric_version,
                "session_id": record.get("session_id"),
                "session": mode,
                "session_reason": override or plan_reason,
                "last_sha_before": prior_sha,
            }

        _record_run_end(
            job_id,
            status=status,
            pr_url=review_url or canonical_pr_url,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            diagnostics=diagnostics,
            extra={
                "review_url": review_url,
                "reviewed_sha": pinned_sha,
                "no_publish": True if no_publish else None,
            },
        )
        # Reached only when the agent failed (code != 0), so _publish_review never ran.
        if auth_error := _engine_error(cfg, code, output, clean=work_sink["clean"]):
            raise auth_error
        result = build_result(
            status=status,
            pr_url=canonical_pr_url,
            reason=reason,
            exit_code=exit_code,
            usage=usage,
            duration=duration,
            log_path=str(log_path),
            engine=cfg.engine.name,
            repo=repo,
            job_id=job_id,
            reviewed_sha=pinned_sha,
            findings_summary=findings_summary,
            review_body=review_body,
            findings=findings_out,
            findings_total=findings_total,
            checks=checks,
            review_url=review_url,
            review_id=review_id,
            review_event=review_event_out,
            signoff=signoff_out,
            dismissed_review_id=dismissed_out,
            threads_resolved=threads_resolved,
            threads_replied=threads_replied,
            threads_unresolved=threads_unresolved,
            thread=thread_result,
            handoff=handoff,
            context_sources=context_sources,
            ledger=ledger_out,
            skill_notes=skill_notes,
        )
        _emit_result(
            result,
            as_json,
            secrets,
            pr_url=(review_url or canonical_pr_url),
            status=status,
            quiet=quiet,
        )
        ctx.exit(exit_code)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


@main.command()
@click.argument("task_input", nargs=-1, required=True)
@click.option(
    "--repo", "repo", default=None, help="Target repo owner/repo (required for prose/jira tasks)."
)
@click.option(
    "--engine",
    "engine",
    default=None,
    # Same registry-derived choice as `build` (see that command's note).
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "--profile",
    "profile_path_opt",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to a profile.toml to inject operator files/MCP config into the container. "
    "Auto-discovered from ~/.franky/profile.toml if present.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit a single JSON result/error object on stdout."
)
@click.option(
    "-q",
    "--quiet",
    "quiet",
    is_flag=True,
    help="Suppress progress + the update hint (implied by --json).",
)
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the run after N seconds (default 1800).",
)
@click.pass_context
def plan(
    ctx: click.Context,
    task_input: tuple[str, ...],
    repo: str | None,
    engine: str | None,
    profile_path_opt: str | None,
    as_json: bool,
    quiet: bool,
    max_duration: int | None,
) -> None:
    """Request a read-only scope assessment and PR-sized sub-tasks without a build pass.

    Accepts the SAME task forms as `build` (a GitHub issue URL, a JIRA key, or a prose
    request, plus `plan - --repo ...` to read prose from stdin). The prompt asks one container
    pass to inspect the task and emit a decomposition without repository changes. The caller
    decides what to do with the sub-tasks.

    --json emits one machine-readable object on stdout: a decomposition
    `{fits_one_pr, subtasks:[{title, summary, suggested_repo}], rationale, engine, repo,
    exit_code}` on success (a DISTINCT envelope from build/iterate), or the shared
    `{"error":{...}}` object on failure. Exit codes follow the documented taxonomy (0 ok,
    2 usage, 3 config, 4 task, 5 auth, 6 docker, 7 agent/no-plan, 8 net, 9 timeout).
    """
    # --json implies --quiet: the JSON object is the only thing stdout/stderr should carry.
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    process_env = dict(os.environ)
    try:
        # stdin task input mirrors `build -` (never-hang on a TTY).
        task_input_str = _read_task_input(task_input)

        if not quiet:
            maybe_auto_update(out=_note)

        # Shared config + task-parse + JIRA-fetch preamble (branch is unused - plan builds
        # nothing).
        cfg, spec, _branch, secrets = _resolve_task_spec(task_input_str, repo, engine, os.environ)
        _enable_atlassian(cfg, spec.repo, secrets, prose=not (quiet or as_json))

        franky_img, proxy_img = _ensure_runtime(cfg)
        bundle, _setup_block, setup_block = _load_profile_bundle(
            profile_path_opt,
            process_env,
            secrets,
            cfg,
            lambda: (spec.repo, baseref.resolve_base_sha(spec.repo, os.environ)),
        )
        _flush_notes()  # plan announces no job, so its notes may print now
        progress = None if quiet else _make_progress(cfg.engine, False)

        # Per-run nonce fenced into the prompt + parser: a hostile issue body / repo file
        # cannot plant a fixed sentinel to hijack the decomposition Franky reports (same
        # spirit as the repo-scoped PR-URL guard). Threaded into BOTH halves. Generated via
        # the module-level `secrets` (not the local secret-list var, which shadows it here).
        nonce = _make_nonce()
        code, output, duration = _run_pass(
            cfg,
            build_decompose_prompt(spec, nonce, operator_setup=setup_block),
            franky_img,
            proxy_img,
            bundle,
            progress=progress,
            timeout=max_duration,
            docker_start="deferred",
        )

        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        decompose_log_path = _write_log(output, secrets, footer=econ, env=os.environ)

        # Timeout first (124 is nonzero) -> dedicated timeout contract, before generic agent.
        if code == CONTAINER_TIMEOUT_CODE:
            raise FrankyError(
                "plan pass exceeded max-duration",
                code=EXIT_TIMEOUT,
                kind="timeout",
            )
        if code != 0:
            raise _engine_error(cfg, code, output) or FrankyError(
                f"plan pass exited {code} - see the redacted log ({decompose_log_path})",
                code=EXIT_AGENT,
                kind="agent_error",
            )

        # parse_decomposition is best-effort; guard the call so ANY unexpected raise (e.g. a
        # RecursionError on a pathologically nested transcript) degrades to "no parseable plan"
        # and the shared error envelope, never a traceback that bypasses the --json contract.
        try:
            parsed = parse_decomposition(output, nonce)
        except Exception:
            parsed = None
        if parsed is None:
            # No partial object - route through the shared error envelope (exit 7).
            raise FrankyError(
                f"agent produced no parseable plan - see the redacted log ({decompose_log_path})",
                code=EXIT_AGENT,
                kind="no_plan",
            )

        result = build_plan_result(parsed, engine=cfg.engine.name, repo=spec.repo)
        if as_json:
            # The ONLY stdout line under --json.
            click.echo(redact(json.dumps(result), secrets))
        else:
            for line in _format_plan_summary(result):
                click.echo(redact(line, secrets))
        ctx.exit(EXIT_SUCCESS)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


def _make_nonce() -> str:
    """A per-run hex nonce for the `plan` sentinel fence.

    Wrapped so it reads `secrets.token_hex` off the MODULE (the `plan` body rebinds `secrets`
    to a secret-VALUE list, which would shadow the module), and so tests can monkeypatch
    `cli.secrets.token_hex` to a fixed value for a deterministic sentinel.
    """
    return secrets.token_hex(8)


def _format_plan_summary(result: dict) -> list[str]:
    """Render the human-readable (non-json) plan summary lines for stdout.

    Returns a list of lines the caller redacts and echoes: the fits-one-PR verdict, the
    numbered sub-tasks (`N. <title> [suggested_repo]` + their summaries), and the rationale.
    """
    lines: list[str] = []
    if result["fits_one_pr"]:
        lines.append("This task fits ONE focused PR.")
    else:
        lines.append("This task should be split into PR-sized sub-tasks.")
    subtasks = result["subtasks"]
    if subtasks:
        lines.append("")
        lines.append("Sub-tasks:")
        for i, st in enumerate(subtasks, start=1):
            lines.append(f"{i}. {st['title']} [{st['suggested_repo']}]")
            if st["summary"]:
                lines.append(f"   {st['summary']}")
    if result["rationale"]:
        lines.append("")
        lines.append(f"Rationale: {result['rationale']}")
    return lines


def _image_spec(env: Mapping[str, str], label: str, engine: str | None = None) -> tuple:
    """(label, image ref, dev build command, override var) for the task or proxy image."""
    if label == "franky":
        img = resolve_image(env, FRANKY_IMAGE_VAR, "franky", engine=engine)
        return label, img, "docker build -t franky .", FRANKY_IMAGE_VAR
    img = resolve_image(env, FRANKY_PROXY_IMAGE_VAR, "franky-proxy")
    return label, img, "docker build -t franky-proxy proxy/", FRANKY_PROXY_IMAGE_VAR


def _ensure_runtime(cfg: Config) -> tuple[str, str]:
    """The image pair for the container runtime; the host runtime has none (it checks that the
    engine can be sandboxed instead, and refuses with exit 3 when it cannot)."""
    if cfg.runtime == "host":
        hostrun.preflight(cfg)
        return "", ""
    return _ensure_images(os.environ, cfg.engine.name)


def _refuse_host(cfg: Config, what: str) -> None:
    if cfg.runtime == "host":
        raise ConfigError(
            f"{what} is not supported with FRANKY_RUNTIME=host (it needs a container filesystem)",
            hint="use the container runtime for this command",
        )


def _ensure_images(
    env: Mapping[str, str], engine: str, *, allow_fallback: bool = True
) -> tuple[str, str]:
    """Resolve + ensure the franky and franky-proxy images are available locally.

    Returns (franky_image, proxy_image). Raises DockerError (exit 6, a clean message, no
    traceback) for the operator-facing failure modes: docker absent, auth needed, or pull
    failed - typed so the outer FrankyError handler emits the right code + JSON error too.
    Shared by every command that runs an engine container.
    """
    franky_img = _ensure_image(
        env, *_image_spec(env, "franky", engine), allow_fallback=allow_fallback
    )
    proxy_img = _ensure_image(env, *_image_spec(env, "franky-proxy"), allow_fallback=allow_fallback)
    return franky_img, proxy_img


def _ensure_image(
    env: Mapping[str, str],
    label: str,
    img: str,
    dev_build: str,
    dev_var: str,
    *,
    allow_fallback: bool = True,
) -> str:
    """Ensure one image is local and return the ref to run.

    A missing versioned image falls back to the newest older patch of the same minor (and
    engine) when one is local, and the missing one is pulled in the background. Overrides
    (FRANKY_IMAGE / FRANKY_PROXY_IMAGE) and `allow_fallback=False` always pull.
    """
    old = fallback_image(img) if allow_fallback and not env.get(dev_var) else None
    if old:
        click.echo(
            f"franky: {label} image '{img}' is not pulled yet - using '{old}' "
            f"and pulling '{img}' in the background",
            err=True,
        )
        pull_in_background(img)
        return old
    ok, reason = ensure_image_available(img)
    if ok:
        return img
    if reason == "no-docker":
        raise DockerError("docker is not available - is the daemon running and `docker` on PATH?")
    if reason == "auth":
        raise DockerError(
            f"{label} image '{img}' needs auth to pull - run `docker login ghcr.io` "
            f"(a PAT with read:packages), or for local dev `{dev_build}` "
            f"and set {dev_var}=<local-tag>."
        )
    if reason == "pull-timeout":
        raise ImagePullTimeout(
            f"{label} image '{img}' pull did not finish in {PULL_TIMEOUT_SECS}s - "
            f"nothing ran, so retrying is safe. Pre-pull with `docker pull {img}`.",
            hint=(
                f"Nothing ran, so retrying is safe. Pre-pull with `docker pull {img}`, "
                "then run the command again."
            ),
        )
    raise DockerError(
        f"{label} image '{img}' not found locally and could not be pulled. "
        f"For local dev: `{dev_build}` and set {dev_var}=<local-tag>."
    )


_TAIL_CHARS = 65536


def _output_tail(output) -> str:
    """The last 64 KiB of a pass's output, for engine error detection."""
    return output.tail(_TAIL_CHARS) if isinstance(output, Transcript) else output[-_TAIL_CHARS:]


def _startup_rejected(output) -> bool:
    """threads.startup_rejected over a pass's output tail, which is cut from a longer output
    when it fills the whole tail window."""
    tail = _output_tail(output)
    return threads.startup_rejected(tail, truncated=len(tail) >= _TAIL_CHARS)


def _engine_auth_error(cfg, code, output, *, clean=True) -> AuthError | None:
    """An AuthError when the engine's own login was refused before any tool call, else None.

    Safe-to-rerun contract (C1): only a short output (the whole run fits the tail window) whose
    engine-specific reading shows an auth refusal and no tool call, and only when `clean` (no
    earlier attempt of this invocation did work). Callers raise it AFTER the run record is
    written, so the job stays agent_error. Proves no engine tool call, not that operator hooks
    or profile MCP servers did nothing."""
    if not clean or code in (0, CONTAINER_TIMEOUT_CODE):
        return None
    tail = _output_tail(output)
    if len(tail) >= _TAIL_CHARS or not cfg.engine.auth_refused(tail):
        return None
    return AuthError(
        f"engine '{cfg.engine.name}' login was refused (expired, revoked or invalid) "
        "before any tool call - safe to rerun",
        hint=f"renew the engine login: {cfg.engine.cred_hint()}",
    )


def _engine_usage_limit(cfg, code, output) -> UsageLimit | None:
    """A UsageLimit when the engine's own error events report a usage or rate limit, else None.

    No short-output or clean-attempt condition: a limit can hit after tool calls, and the run
    record is already written when callers raise it."""
    if code in (0, CONTAINER_TIMEOUT_CODE) or not cfg.engine.usage_limited(_output_tail(output)):
        return None
    model = getattr(cfg, "model", None)
    return UsageLimit(
        f"engine '{cfg.engine.name}'{f' model {model!r}' if model else ''} hit its usage or "
        "rate limit - switch the model or wait for the limit to reset",
        hint="set another model: franky config set FRANKY_MODEL <model>",
    )


def _docker_abort_error(code, output) -> DockerError | None:
    """A DockerError when the whole output is container.py's single pre-run abort line."""
    if code in (0, CONTAINER_TIMEOUT_CODE):
        return None
    tail = _output_tail(output).strip()
    first = tail.splitlines()[0] if tail else ""
    if first.startswith("franky: ") and "refusing to run" in first and "{" not in tail:
        return DockerError(first.removeprefix("franky: "), hint="fix the Docker host, then rerun")
    return None


def _engine_error(cfg, code, output, *, clean=True) -> FrankyError | None:
    """The host-fixable engine failure for a finished pass, else None: auth first, then usage
    limit, then a pre-run Docker abort. Callers raise it AFTER the run record is written."""
    return (
        _engine_auth_error(cfg, code, output, clean=clean)
        or _engine_usage_limit(cfg, code, output)
        or _docker_abort_error(code, output)
    )


def _attempt_clean(cfg, code, output) -> bool:
    """True when one finished attempt provably did no work: the engine refused the session at
    startup, or refused its login before any tool call."""
    if _startup_rejected(output):
        return True
    tail = _output_tail(output)
    return len(tail) < _TAIL_CHARS and cfg.engine.auth_refused(tail)


def _open_thread(repo: str, pr: int, role: str):
    """Open and lock one thread, mapping store errors onto the CLI contract (exit 4 when busy
    or invalid, exit 3 when the store is not writable)."""
    try:
        return threads.open_thread(repo, pr, role)
    except FrankyError:
        raise
    except ValueError as exc:
        raise TaskRejected(str(exc)) from exc
    except OSError as exc:
        raise ConfigError(f"thread store is not writable: {exc}") from exc


def _thread_launch(thread, record, cfg, *, mode, reason, repo, pr, role, rubric, job_id, now):
    """Pin one `--thread` attempt's session (review-pr reviewer, iterate author) before launch.

    Returns (record, mode, reason, run_kwargs for _run_pass, copy-out dir or None). A resumed
    session that cannot be packed downgrades to a seeded one; a record that cannot be written
    runs with no session flags at all, so a known id is never missing from record.json."""
    tar = None
    if mode == "resumed":
        tar = threads.session_tar(
            thread, threads.session_paths(cfg.engine.name, record["session_id"])
        )
        if tar is None:
            mode, reason = threads.seed_mode(record), "session_pack_failed"
    record, written = threads.begin_run(
        thread,
        record,
        repo=repo,
        pr=pr,
        role=role,
        engine=cfg.engine.name,
        native=bool(cfg.engine.session_dir),
        model=cfg.model,
        rubric=rubric,
        mode=mode,
        job_id=job_id,
        now=now,
    )
    paths = threads.session_paths(cfg.engine.name, record["session_id"])
    if not written or not paths:
        if tar is not None:
            tar.unlink(missing_ok=True)
        return record, mode, (reason if written else "record_write_failed"), {}, None
    incoming = threads.new_incoming(thread)
    run_kwargs = {
        "session": (record["session_id"], mode == "resumed"),
        "session_tar": str(tar) if tar else None,
        "session_sink": {
            "paths": paths,
            "dest": str(incoming),
            "max_bytes": threads.MAX_SESSION_BYTES,
        },
    }
    return record, mode, reason, run_kwargs, incoming


def _thread_retry(
    thread, record, *, role, mode, code, output, retried, incoming, sha, secrets, job_id, quiet
):
    """After one attempt: settle a failed resumed attempt and allow ONE seeded retry. Returns
    (record, mode, reason) for the retry, or None to keep this attempt's result.

    reviewer: any failure but a timeout retries (a review is read-only). author: only an engine
    startup rejection (threads.startup_rejected: the stored session is unknown or the flags are
    unsupported) retries - the engine never ran, so nothing was pushed. Any other failure of an
    author (write) pass is never re-run."""
    if thread is None or mode != "resumed" or retried or code in (0, CONTAINER_TIMEOUT_CODE):
        return None
    tail = _output_tail(output)
    if role == "author" and not _startup_rejected(output):
        return None
    record, _label = threads.finish_run(
        thread,
        record,
        mode=mode,
        code=code,
        shaped=None,
        sha=sha,
        tail=tail,
        incoming=incoming,
        copy_status=None,
        secrets=secrets,
        now=datetime.now(timezone.utc),
    )
    failed_log = _write_log(output, secrets, run_id=f"{job_id}-resume-failed", env=os.environ)
    if not quiet:
        click.echo(
            f"franky: resumed {'review' if role == 'reviewer' else 'author'} session failed "
            f"(log: {failed_log}) - retrying once with a seeded session",
            err=True,
        )
    return record, threads.seed_mode(record), "resume_failed"


def _thread_pass(
    cfg,
    prompt,
    franky_img,
    proxy_img,
    bundle,
    *,
    thread,
    record,
    mode,
    reason,
    role,
    repo,
    pr,
    rubric,
    job_id,
    now,
    sha,
    secrets,
    quiet,
    progress,
    timeout,
    diagnostics,
    private_prompt=False,
    extra_secrets=(),
    work_sink=None,
):
    """Run a `review-pr` or `iterate` pass: one attempt, plus the one seeded retry
    `_thread_retry` allows on a thread. Without a thread it is exactly one plain `_run_pass`.

    `work_sink["clean"]` is set False when an attempt that was then retried may have done work.

    Returns (code, output, duration, record, mode, reason, run_kwargs, copy-out dir or None)."""
    duration = 0.0
    retried = False
    run_kwargs: dict = {}
    incoming = None
    while True:
        if thread is not None:
            record, mode, reason, run_kwargs, incoming = _thread_launch(
                thread,
                record,
                cfg,
                mode=mode,
                reason=reason,
                repo=repo,
                pr=pr,
                role=role,
                rubric=rubric,
                job_id=job_id,
                now=now,
            )
        try:
            code, output, attempt_duration = _run_pass(
                cfg,
                prompt,
                franky_img,
                proxy_img,
                bundle,
                progress=progress,
                timeout=timeout,
                run_id=job_id,
                diagnostics_sink=diagnostics,
                private_prompt=private_prompt,
                extra_secrets=extra_secrets,
                docker_start="deferred" if role == "reviewer" else "eager",
                **run_kwargs,
            )
        finally:
            if run_kwargs.get("session_tar"):
                Path(run_kwargs["session_tar"]).unlink(missing_ok=True)
        duration += attempt_duration
        retry = _thread_retry(
            thread,
            record,
            role=role,
            mode=mode,
            code=code,
            output=output,
            retried=retried,
            incoming=incoming,
            sha=sha,
            secrets=secrets,
            job_id=job_id,
            quiet=quiet,
        )
        if retry is None:
            return code, output, duration, record, mode, reason, run_kwargs, incoming
        if work_sink is not None and not _attempt_clean(cfg, code, output):
            work_sink["clean"] = False
        record, mode, reason = retry
        retried = True
        _liveness(job_id, phase="setup", attempt=2, retry_reason=reason)


# `build --thread` / `job resume`: how long a bind waits for a busy author thread before it is
# left pending for `iterate --thread` to recover, and the shaped result an author pass commits
# (an author run has no structured output; its handoff is the PR head).
_BIND_WAIT_SECS = 60
_AUTHOR_SHAPED = {"summary": "", "findings": []}
# Temp session dirs and tars live in the runs dir under this prefix; jobs.prune sweeps leftovers.
_SESSION_TMP_PREFIX = ".tmp-session-"


def _valid_session_id(value) -> bool:
    """A session id read back from a run record is used in paths and argv: only a canonical
    UUID (what Franky mints) is accepted."""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _session_tmpdir(env) -> Path:
    """A 0700 temp dir for session bytes, inside the runs dir (host-only, swept by prune)."""
    root = jobs.runs_dir(env)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=_SESSION_TMP_PREFIX, dir=root))


def _session_capture(cfg, session_id: str, *, resume: bool, env) -> dict:
    """_run_pass kwargs for an author session that is copied out on a clean exit AND on a
    timeout (a timed-out `--thread` build stays resumable with its session)."""
    return {
        "session": (session_id, resume),
        "session_sink": {
            "paths": threads.session_paths(cfg.engine.name, session_id),
            "dest": str(_session_tmpdir(env)),
            "max_bytes": threads.MAX_SESSION_BYTES,
            "on_timeout": True,
        },
    }


def _profile_secrets(env) -> list[str] | None:
    """The operator profile's MCP credential values, resolved like _load_profile_bundle, so a
    session scrub outside a normal run knows them too. [] without a profile; None when the
    profile cannot be loaded (the caller then fails closed)."""
    try:
        ppath = profile_path(dict(env))
        if ppath is None:
            return []
        return [v for v in resolve_mcp_credentials(load_profile(ppath), dict(env)).values() if v]
    except Exception:
        return None


def _pr_key(url):
    """(lowercase owner/repo, number) of a GitHub PR URL, or None."""
    match = GH_PR_RE.match((url or "").strip())
    if not match:
        return None
    return f"{match.group('owner')}/{match.group('repo')}".lower(), int(match.group("number"))


def _pr_verified(repo, branch, pr_url, env) -> bool:
    """Host-side check before a bind: the open PR on the run's recorded branch is the PR the
    agent reported, so agent output alone can never pick the thread a session lands in."""
    key = _pr_key(pr_url)
    return bool(branch) and key is not None and _pr_key(find_open_pr(repo, branch, env)) == key


def _author_thread_result(cfg, tid, session_id, session, reason, last_sha_before=None) -> dict:
    """The `thread` result object for an author run (build, iterate, job resume)."""
    return {
        "id": tid,
        "role": "author",
        "engine": cfg.engine.name,
        "model": cfg.model,
        "rubric_version": "",
        "session_id": session_id,
        "session": session,
        "session_reason": reason,
        "last_sha_before": last_sha_before,
    }


def _adopt_author(
    thread,
    record,
    *,
    engine,
    model,
    session_id,
    sidecar,
    repo,
    pr,
    job_id,
    secrets,
    env,
    strict=False,
) -> str:
    """Bind one `build --thread` session to a LOCKED author thread and mark its job bound.

    Pins it first (begin_run with the build's own id), extracts only its session file and side
    dir from the sidecar (regular files only, size-capped), then commits it through finish_run's
    sanitize, scrub and fail-closed verify, with the PR head as the handoff. Never a copytree.
    Returns "" when the session was stored, else why not. A bind whose session is not stored
    still binds (the next run seeds) and deletes a sidecar `job resume` cannot use. `strict`
    (recovery) instead restores the previous thread record and leaves the job untouched, so a
    failed adopt leaves no session-less author record behind."""
    prior = record
    now = datetime.now(timezone.utc)
    record, written = threads.begin_run(
        thread,
        record,
        repo=repo,
        pr=pr,
        role="author",
        engine=engine,
        native=session_id is not None,
        model=model,
        rubric="",
        mode="fresh",
        job_id=job_id,
        now=now,
        session_id=session_id,
    )
    if not written:
        return "record_write_failed"
    paths = threads.session_paths(engine, session_id)
    incoming = status = None
    if sidecar is not None and paths:
        incoming = threads.new_incoming(thread)
        status = "ok" if threads.extract_session(sidecar, incoming, paths) else "failed"
    record, _label = threads.finish_run(
        thread,
        record,
        mode="fresh",
        code=0,
        shaped=dict(_AUTHOR_SHAPED),
        sha=fetch_pr_head_sha(repo, pr, env) or record.get("last_sha"),
        tail="",
        incoming=incoming,
        copy_status=status,
        secrets=secrets,
        now=now,
    )
    reason = ""
    if status == "failed":
        reason = "session_corrupt"
    elif incoming is not None and not record.get("session_ok"):
        reason = "verify_failed"
    if strict and reason:
        if prior is None:
            (thread.path / "record.json").unlink(missing_ok=True)
        else:
            threads.write_record(thread, prior)
        return reason
    patch = {"thread_bound": True, "thread_id": thread.id}
    if sidecar is not None and (
        record.get("session_ok") or not snapshot.snapshot_path_for(job_id, env).exists()
    ):
        # Stored in the thread, or unusable by `job resume` (no workspace snapshot beside it).
        Path(sidecar).unlink(missing_ok=True)
        patch["session_path"] = None
    jobs.update_record(job_id, patch, env)
    return reason


# A separate function (not inlined in _settle_author_session) so tests can crash a run between
# its checked record write and its bind, the window `iterate --thread` recovery covers.
def _bind_author(cfg, *, repo, pr, job_id, session_id, sidecar, secrets, env):
    """Hand a finished `build --thread` (or resumed) session to the PR's author thread.

    Waits at most _BIND_WAIT_SECS for a busy thread, then leaves the bind pending (the job
    record keeps session_path + pr_url for `iterate --thread` to recover). Never overwrites a
    stored author session. Returns (thread id or None, session_reason, thread record or None)."""
    deadline = time.monotonic() + _BIND_WAIT_SECS
    while True:
        try:
            thread = threads.open_thread(repo, pr, "author", env)
            break
        except TaskRejected:
            if time.monotonic() >= deadline:
                click.echo(
                    f"franky: author thread for {repo}#{pr} stayed busy - bind left pending "
                    "(`franky iterate --thread` binds it later)",
                    err=True,
                )
                return None, "bind_pending", None
            time.sleep(1)
        except (OSError, ValueError):
            click.echo(f"franky: author thread for {repo}#{pr} is unavailable", err=True)
            return None, "bind_pending", None
    try:
        record = threads.read_record(thread.path)
        if record is not None and threads.session_bytes(thread):
            kept = sidecar is None or snapshot.snapshot_path_for(job_id, env).exists()
            if not kept:
                Path(sidecar).unlink(missing_ok=True)
                jobs.update_record(job_id, {"session_path": None}, env)
            click.echo(
                f"franky: author thread {thread.id} already holds a session - not overwritten"
                + (
                    " (this run's session sidecar stays for `franky job resume`)"
                    if sidecar is not None and kept
                    else " (this run's session is discarded)"
                ),
                err=True,
            )
            return None, "thread_exists", None
        reason = _adopt_author(
            thread,
            record,
            engine=cfg.engine.name,
            model=cfg.model,
            session_id=session_id,
            sidecar=sidecar,
            repo=repo,
            pr=pr,
            job_id=job_id,
            secrets=secrets,
            env=env,
        )
        if reason == "record_write_failed":
            return None, "bind_pending", None
        return thread.id, reason or "new_thread", threads.read_record(thread.path)
    finally:
        thread.close()


def _settle_author_session(
    cfg, *, job_id, repo, branch, session_id, sink, code, pr_url, status, secrets, env
):
    """After a `build --thread` (or resumed) pass: finalize the copied session into the job's
    sidecar (scrub, fail-closed verify, 0600) when it is still useful - a PR to bind or a timeout
    to resume - and record session_path + pr_url with a checked write BEFORE binding, so a crash
    mid-bind leaves a recoverable record. A failed write, or a PR the host cannot confirm as the
    open PR on the run's branch, leaves the bind pending. Returns (thread, handoff)."""
    sidecar, captured = None, ""
    if sink:
        tmp = Path(sink["dest"])
        if pr_url or code == CONTAINER_TIMEOUT_CODE:
            if sink.get("status") == "ok":
                path = snapshot.finalize_snapshot(
                    tmp, snapshot.session_path_for(job_id, env), secrets
                )
                sidecar = Path(path) if path else None
                captured = "" if path else "verify_failed"
            else:
                captured = "too_large" if sink.get("status") == "too_large" else "copy_failed"
        snapshot._rmtree(tmp)
    recorded = sidecar is None or jobs.update_record(
        job_id, {"session_path": str(sidecar), "pr_url": pr_url}, env
    )
    if not recorded:
        click.echo(
            f"franky: job {job_id}: session sidecar not recorded - bind left pending", err=True
        )
    tid = record = None
    if status == "pr_opened":
        try:
            _repo, _url, pr = parse_review_pr_task(pr_url, cfg.allowed_repos)
        except TaskRejected:
            pr = None
        if pr is None or not recorded:
            reason = "bind_pending"
        elif not _pr_verified(repo, branch, pr_url, env):
            click.echo(
                f"franky: job {job_id}: {pr_url} is not the open PR on branch {branch} - "
                "bind left pending",
                err=True,
            )
            reason = "bind_pending"
        else:
            tid, reason, record = _bind_author(
                cfg,
                repo=repo,
                pr=pr,
                job_id=job_id,
                session_id=session_id,
                sidecar=sidecar,
                secrets=secrets,
                env=env,
            )
            if tid is not None:
                reason = captured or reason
    elif code == CONTAINER_TIMEOUT_CODE:
        reason = captured or "bind_pending"
    else:
        reason = "no_pr"
    thread = _author_thread_result(cfg, tid, session_id, "fresh", reason)
    return thread, (record or {}).get("handoff") if tid else None


def _recover_author_bind(thread, record, *, pr_url, repo, pr, secrets, env):
    """`iterate --thread` on a PR whose author thread was never finished (no record, or no
    handoff): bind the newest unbound `build --thread` (or resume) session for that PR whose
    sidecar still exists and whose recorded branch the host confirms is that PR's head - a crash
    between the build's record write and the end of its bind. A candidate that fails to adopt
    is skipped for the next one. Returns the new thread record, or None."""
    for rec in jobs.list_records(env):
        if (
            rec.get("command") not in ("build", "resume")
            or rec.get("thread_bound")
            or not rec.get("session_path")
            or not _valid_session_id(rec.get("session_id"))
            or _pr_key(rec.get("pr_url")) != _pr_key(pr_url)
        ):
            continue
        try:
            sidecar = snapshot.session_path_for(rec.get("job_id", ""), env)
        except ValueError:
            continue
        if not sidecar.is_file() or not _pr_verified(repo, rec.get("branch"), pr_url, env):
            continue
        reason = _adopt_author(
            thread,
            record,
            engine=rec.get("engine"),
            model=rec.get("model"),
            session_id=rec["session_id"],
            sidecar=sidecar,
            repo=repo,
            pr=pr,
            job_id=rec["job_id"],
            secrets=secrets,
            env=env,
            strict=True,
        )
        if not reason:
            return threads.read_record(thread.path)
    return None


def _resume_session(record, job_id, cfg, secrets):
    """The `job resume` V2 gate. Returns (host tar of the session to stream in, "") or (None,
    V1 fallback reason). The sidecar is re-extracted through the regular-file-only filter and
    re-scrubbed + verified (with the profile's MCP credentials too) into a fresh temp tar, so
    exactly what was checked is streamed. A profile that cannot load fails closed."""
    sid = record.get("session_id")
    if record.get("engine") != cfg.engine.name:
        return None, "engine_changed"
    if record.get("model") != cfg.model:
        return None, "model_changed"
    if not cfg.engine.session_dir:
        return None, "no_native_resume"
    sidecar = snapshot.session_path_for(job_id, os.environ)
    if not _valid_session_id(sid) or not sidecar.is_file():
        return None, "session_missing"
    extra = _profile_secrets(os.environ)
    if extra is None:
        return None, "verify_failed"
    tmp = _session_tmpdir(os.environ)
    if not threads.extract_session(sidecar, tmp, threads.session_paths(cfg.engine.name, sid)):
        snapshot._rmtree(tmp)
        return None, "session_corrupt"
    fd, name = tempfile.mkstemp(prefix=_SESSION_TMP_PREFIX, suffix=".tar.gz", dir=tmp.parent)
    os.close(fd)
    path = snapshot.finalize_snapshot(tmp, Path(name), [*secrets, *extra])
    if path is None:
        Path(name).unlink(missing_ok=True)
        return None, "verify_failed"
    return path, ""


def _kill_secrets(engine):
    """The secrets a `job kill` capture scrubs with: the loaded configuration's values (config
    file merged, cfg.secret_values()), the profile's MCP credentials, and every SECRET_KEYS value
    in the process env. Returns (secrets, complete); `complete` is False when the config or the
    profile cannot load, and the caller then skips the session capture."""
    loaded: list[str] = []
    try:
        load_config_file(os.environ)
        loaded = load_config(engine, os.environ).secret_values()
        ok = True
    except Exception:
        ok = False
    extra = _profile_secrets(os.environ)
    values = [os.environ[k] for k in SECRET_KEYS if os.environ.get(k)]
    # The JIRA forms and the stored Atlassian connection are scrubbed whether or not tools are on.
    held = [*jira_secret_strings(os.environ), *atlassian.stored_secrets(os.environ)]
    return list(dict.fromkeys([*values, *loaded, *held, *(extra or [])])), ok and extra is not None


def _run_pass(
    cfg,
    prompt: str,
    franky_img: str,
    proxy_img: str,
    profile_bundle: bytes | None = None,
    progress=None,
    timeout: int | None = None,
    run_id: str | None = None,
    diagnostics_sink: dict | None = None,
    snapshot_sink: dict | None = None,
    resume_workspace: str | None = None,
    session: tuple[str, bool] | None = None,
    session_tar: str | None = None,
    session_sink: dict | None = None,
    workspace_sink: dict | None = None,
    private_prompt: bool = False,
    extra_secrets: Sequence[str] = (),
    docker_start: str = "eager",
) -> tuple[int, str, float]:
    """Run one container pass for `prompt` and return (exit_code, output, duration_secs).

    Duration is measured with time.monotonic() around run_in_container only. Logging and the
    economics summary are the CALLER's responsibility (the planning pass logs without an
    economics footer; the build and iterate passes attach one). Shared by build, iterate, and plan.

    `timeout` is the --max-duration budget in seconds; None preserves run_in_container's own
    default (FALLBACK_TIMEOUT_SECS), so the kwarg is only forwarded when explicitly set.
    `run_id` pins the container/net/proxy names to a job handle so the run registry can record
    them and `job status`/`kill` can target the SAME containers (issue #63); None -> a fresh id.
    `diagnostics_sink` (issue #69) is forwarded to run_in_container unchanged - see its
    docstring; None (the default) means no capture, byte-identical to pre-#69 behavior.
    `snapshot_sink`/`resume_workspace` (issue #71) are likewise forwarded unchanged - a
    snapshot-on-timeout sink and a workspace-to-restore path respectively; both None by default.
    `session` = (session_id, resume) reaches the engine argv; `session_tar`/`session_sink` are
    forwarded to run_in_container (`review-pr --thread`). Each is passed on only when set, so a
    run without them is unchanged. `workspace_sink` (`build --no-publish`) is forwarded the same
    way. `extra_secrets` (host-only values such as the JIRA token) are
    redacted from the streamed output and heartbeat; never added to the container env.
    """
    session_kwargs = {} if session is None else {"session_id": session[0], "resume": session[1]}
    if cfg.runtime == "host":
        prompt += (
            "\nThis run executes on the host, in a sandbox, without Docker or nested "
            "containers. Do not try to start Docker. If a step needs it, say so in your "
            "report and never claim it passed.\n"
        )
    elif docker_start == "deferred":
        prompt += (
            "\nDocker startup is deferred for this read-only pass. Before Docker-dependent "
            "reproduction, run `franky-docker-start`. If startup or tests fail, report the "
            "failure; never claim they passed.\n"
        )
    if cfg.atlassian_tools:
        prompt += ATLASSIAN_TOOLS_BLOCK
    inner_argv = cfg.engine.inner_argv(
        "__FRANKY_PRIVATE_PROMPT__" if private_prompt else prompt,
        model=cfg.model,
        **session_kwargs,
    )
    for override in cfg.codex_mcp_overrides:
        inner_argv += ["-c", override]
    claude_configs = [cfg.claude_mcp_config_path] if cfg.claude_mcp_config_path else []
    if cfg.atlassian_tools and cfg.engine.name == "codex":
        inner_argv += ["-c", atlassian.codex_override()]
    elif cfg.atlassian_tools and cfg.engine.name == "claude":
        claude_configs.append(atlassian.claude_mcp_json())
    if claude_configs:
        inner_argv += ["--mcp-config", *claude_configs, "--strict-mcp-config"]
    if cfg.atlassian_tools and cfg.engine.name == "claude":
        inner_argv += ["--disallowedTools", atlassian.claude_disallowed()]
    if cfg.effort:
        inner_argv += ["--effort", cfg.effort]
    extra = {} if timeout is None else {"timeout": timeout}
    if docker_start != "eager":
        extra["docker_start"] = docker_start
    if cfg.repo_setup is not None:
        # The mapper loads the repository setup before the engine starts and then swaps the
        # index marker in the prompt; it runs inside the private-prompt wrapper below.
        inner_argv = [REPO_SETUP_BIN, "exec", "--marker", cfg.repo_setup.marker, "--", *inner_argv]
        extra["repo_setup"] = {
            "repo": cfg.repo_setup.repo,
            "ref": cfg.repo_setup.ref,
            "engine": cfg.engine.name,
        }
    if private_prompt:
        prompt_bytes = prompt.encode("utf-8")
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            entry = tarfile.TarInfo("franky-private-prompt")
            entry.mode = 0o600
            entry.size = len(prompt_bytes)
            archive.addfile(entry, io.BytesIO(prompt_bytes))
        extra["private_prompt_tar"] = buffer.getvalue()
        inner_argv = [
            "python3",
            "-c",
            "import os,sys; path,marker,*argv=sys.argv[1:]; "
            "prompt=open(path,encoding='utf-8').read(); os.unlink(path); "
            "os.execvp(argv[0],[prompt if arg==marker else arg for arg in argv])",
            "/tmp/franky-private-prompt",
            "__FRANKY_PRIVATE_PROMPT__",
            *inner_argv,
        ]
    if session_tar is not None:
        extra["session_tar"] = session_tar
    if session_sink is not None:
        extra["session_sink"] = session_sink
    if workspace_sink is not None:
        extra["workspace_sink"] = workspace_sink
    if extra_secrets:
        extra["extra_secrets"] = list(extra_secrets)
    hb = _HEARTBEATS.get(run_id) if run_id else None
    if hb is not None:
        progress = _liveness_progress(hb, progress, [*cfg.secret_values(), *extra_secrets])
    t0 = time.monotonic()
    if cfg.runtime == "host":
        # Same funnel, different runtime: never reached by a container run. The sinks a host
        # run has no filesystem for (workspace export, resume) were refused up front.
        host_extra = {k: v for k, v in extra.items() if k not in ("docker_start", "timeout")}
        if snapshot_sink is not None or diagnostics_sink is not None:
            # Said, not silent: a host run keeps no workspace snapshot (so no `job resume`) and
            # no container diagnostics.
            _note(
                "franky: host runtime - no workspace snapshot or container diagnostics "
                "are kept for this run"
            )
        code, output = hostrun.run_on_host(
            cfg,
            inner_argv,
            timeout=extra.get("timeout", FALLBACK_TIMEOUT_SECS),
            profile_bundle=profile_bundle,
            progress=progress,
            run_id=run_id,
            resume_workspace=resume_workspace,
            **host_extra,
        )
        return code, output, time.monotonic() - t0
    code, output = run_in_container(
        cfg,
        inner_argv,
        image=franky_img,
        proxy_image=proxy_img,
        profile_bundle=profile_bundle,
        progress=progress,
        run_id=run_id,
        diagnostics_sink=diagnostics_sink,
        snapshot_sink=snapshot_sink,
        resume_workspace=resume_workspace,
        **extra,
    )
    duration = time.monotonic() - t0
    return code, output, duration


def _load_profile_bundle(
    profile_path_opt: str | None,
    credential_env: dict,
    secrets: list[str],
    cfg: Config,
    repo_setup_ref: Callable[[], tuple[str, str | None]] | None = None,
    team_sink: dict | None = None,
) -> tuple[bytes | None, str, str]:
    """Load, scan, and pack the operator profile; return (bundle_bytes, prompt_setup_block).

    Resolution order: --profile flag path > FRANKY_PROFILE_PATH env var > auto-discovered
    ~/.franky/profile.toml.  Fails closed (ConfigError, exit 3) on a detected credential or a
    malformed profile, so the failure stays inside the machine contract (right exit code + a
    JSON error object under --json) instead of a bare exit-1 ClickException.
    An absent or empty profile is not an error; the caller treats (None, "", "") as "no bundle".

    The second element is the operator-setup prompt block (empty unless the profile declares
    `[setups]`): the bundle puts the files in the container, and that block is what tells the
    agent they are there, where its PR-description spec is, and which rules win on conflict.
    Both come from the SAME resolved spec, so what the prompt names is always what shipped.
    The third element is the read-only variant for the passes that open no PR (review-pr, plan,
    the plan-first pass).

    `repo_setup_ref` returns (repo, commit) for the repository setup of a profile that declares a
    `team` setup: always the default-branch head (a PR author controls the PR head and can pick
    its base, so neither is trusted). It sets `cfg.repo_setup`, so the container loads the repository's own skills and rules
    at that commit before the engine starts. An unresolvable commit fails closed and retryable.

    `team_sink`, when given, receives the team setup's container path (`where`) and the names of
    the team skills that ship a SKILL.md (`skills`), for `review-pr --skill`.
    """
    from pathlib import Path

    if profile_path_opt:
        ppath = Path(profile_path_opt)
    else:
        ppath = profile_path(dict(os.environ))

    if ppath is None:
        return None, "", ""

    try:
        spec = load_profile(ppath)
        validate_mcp_engine(spec, cfg.engine.name)
        mcp_env = resolve_mcp_credentials(spec, credential_env)
    except ValueError as exc:
        raise ConfigError(redact(str(exc), secrets)) from exc

    cfg.passthrough_env.update(mcp_env)
    secrets.extend(mcp_env.values())
    cfg.extra_allowed_domains.extend(
        domain for domain in spec.mcp_domains if domain not in cfg.extra_allowed_domains
    )
    if cfg.engine.name == "codex":
        try:
            cfg.codex_mcp_overrides = codex_mcp_overrides(spec)
        except ValueError as exc:
            raise ConfigError(redact(str(exc), secrets)) from exc
    elif cfg.engine.name == "claude":
        cfg.claude_mcp_config_path = claude_mcp_config_path(spec)

    # A declared setup that sweeps to nothing is almost always a mistake (wrong directory, or a
    # layout the manifest does not know). Say so: the operator asked for their setup to be in the
    # container, and silently injecting nothing is the one failure they would not notice.
    for kind, scan in spec.setup_scans.items():
        if not scan.files:
            _note(
                f"franky: WARNING setup {kind!r} at {scan.root} matched no files - nothing from "
                "it will be injected. Run `franky profile check` to see what it expanded to."
            )

    engine = cfg.engine.name
    with_repo = False
    team = getattr(spec, "team_scan", None)
    if team is not None and team_sink is not None:
        team_sink["where"] = container_path(team.root)
        team_sink["skills"] = _team_skill_names(team)
        team_sink["root"] = team.root
        team_sink["roots"] = [r.resolve() for r in spec.setup_roots().values()]
        team_sink["files"] = {Path(f).resolve() for f in spec.all_files() if isinstance(f, Path)}
    if getattr(spec, "team_scan", None) is not None and repo_setup_ref is not None:
        repo, ref = repo_setup_ref()
        if not (ref and _FULL_SHA_RE.match(ref)):
            raise NetworkError(
                "could not resolve the repository base commit for the team setup - refusing "
                "to start without it",
                hint="check GH_TOKEN and network access to api.github.com, then retry",
            )
        cfg.repo_setup = RepoSetup(repo, ref.lower(), marker=new_repo_marker())
        with_repo = True
    marker = cfg.repo_setup.marker if cfg.repo_setup else None
    # Declaring `team` turns repository setup on even when the team dir itself holds no files.
    if not spec.all_files() and not with_repo:
        return None, "", ""
    pre = _pre_start()
    if pre is not None:
        pre.profile_files = len(spec.all_files())
    try:
        return (
            build_bundle(spec, engine=engine) if spec.all_files() else None,
            build_setup_block(spec, engine=engine, repo_setup=with_repo, repo_marker=marker),
            build_setup_block(
                spec, read_only=True, engine=engine, repo_setup=with_repo, repo_marker=marker
            ),
        )
    except ValueError as exc:
        raise ConfigError(redact(str(exc), secrets)) from exc


def _skill_version(root: Path | None, skill: str | None) -> str:
    """`v<version>` of the team plugin that holds `skill`, from the setup's MANIFEST.json
    (`skills[].plugin`, `installed.<plugin>.version`); empty when unknown. Never raises."""
    if root is None or skill is None:
        return ""
    try:
        manifest = setups.read_team_manifest(root) or {}
        plugin = next(
            (s.get("plugin") for s in manifest.get("skills", []) if s.get("name") == skill), None
        )
        version = ((manifest.get("installed") or {}).get(plugin) or {}).get("version")
    except (ValueError, AttributeError, TypeError):
        return ""
    return footer_version(version if isinstance(version, str) else "")


def _team_skill_names(team) -> set[str]:
    """Skills a team setup ships as `skills/<name>/SKILL.md` exactly, whose header is readable."""
    root = team.root.resolve()
    names = set()
    for p in team.files:
        try:
            rel = p.resolve().relative_to(root).parts
            text = p.read_text(encoding="utf-8")
        except (ValueError, OSError, UnicodeError):
            continue
        if (
            len(rel) == 3
            and rel[0] == "skills"
            and rel[2] == "SKILL.md"
            and setups.sanitize_frontmatter(text, setups.SKILL_FRONTMATTER_KEYS) is not None
        ):
            names.add(rel[1])
    return names


def _make_progress(engine, verbose: bool):
    """Return the per-line progress callback for a container pass.

    verbose=True  -> Phase 1: raw passthrough; every redacted line is echoed to stderr as-is.
    verbose=False -> Phase 2: distilled view; only engine-parsed milestones reach stderr.

    In both cases stderr is the output channel so stdout remains PR-URL-only.
    """
    if verbose:

        def raw_cb(line: str) -> None:
            click.echo(line, err=True, nl=False)

        return raw_cb
    else:

        def distilled_cb(line: str) -> None:
            msg = engine.distill_line(line)
            if msg:
                click.echo(msg, err=True)

        return distilled_cb


def _parse_usage_safe(output: str) -> Usage:
    """parse_usage(output), degrading to an all-unknown Usage on any error.

    Parsed ONCE per pass; both the prose economics line (non-json) and the JSON economics
    block are derived from this single Usage so they can never disagree.
    """
    try:
        return parse_usage(output)
    except Exception:
        return Usage()


def _economics_line(usage: Usage, duration: float, secrets: list[str]) -> str:
    """The redacted one-line economics summary for a pass. Degrades to all-unknown on any
    format error so economics can never fail a run. Shared by build and iterate."""
    try:
        return redact(format_economics(usage, duration), secrets)
    except Exception:
        return redact(format_economics(Usage(), duration), secrets)


class _PreStart:
    """Stderr notes that would print before the `started` event, held for one command invocation.

    Callers that track jobs read the job id from the first stderr line, so `started` must come first.
    Lives in the click context meta (never a module global), so invocations cannot leak into
    each other. `flush` opens it: later notes print at once."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.atlassian: str | None = None
        self.atlassian_warning: str | None = None
        # Set by _load_profile_bundle: the number of profile files injected this invocation.
        self.profile_files = 0
        self.open = False

    def flush(self) -> None:
        self.open = True
        lines, self.lines = self.lines, []
        for line in lines:
            click.echo(line, err=True)


def _pre_start() -> _PreStart | None:
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return None
    pre = ctx.meta.get("franky.pre_start")
    if pre is None:
        pre = ctx.meta["franky.pre_start"] = _PreStart()
        # Safety net for every exit that never announces (plan, already_open, errors, early
        # returns): the notes still print, once.
        ctx.find_root().call_on_close(pre.flush)
    return pre


def _note(msg: str) -> None:
    """A stderr line that must not precede the `started` event."""
    pre = _pre_start()
    if pre is None or pre.open:
        click.echo(msg, err=True)
    else:
        pre.lines.append(msg)


def _flush_notes() -> None:
    pre = _pre_start()
    if pre is not None:
        pre.flush()


def _enable_atlassian(
    cfg: Config, repo: str | None, secrets: list[str], *, private=None, prose: bool = True
) -> None:
    """Turn on the in-container Atlassian tools when a `franky connect jira` connection exists AND
    `repo` is private AND the engine is claude or codex.

    Every container-running command calls this once the repo is known. Fail closed: no repo, an
    engine without Atlassian wiring, no connection, a non-private repo, or a failed privacy or
    token lookup leaves the tools off (one stderr note) and the task continues. The engine is
    checked first so pi/opencode never trigger a GitHub lookup or a token refresh. `private` lets
    review-pr reuse the answer it already has from the PR fetch. `prose=False` (--json, --quiet)
    prints no note at all: the `started` event carries the verdict and the broad-scope warning.
    """
    if not repo or cfg.engine.name not in ("claude", "codex"):
        return
    pre = _pre_start()

    def verdict(v: str) -> None:
        if pre is not None:
            pre.atlassian = v

    def say(msg: str) -> None:
        if prose:
            _note(msg)

    if not atlassian.stored_secrets(os.environ):
        verdict("not_connected")
        if jira_configured(os.environ) and not jira_cli(os.environ):
            say("franky: Atlassian tools off - run `franky connect jira`")
        return
    if private is None:
        private = repo_is_private(repo, os.environ)
    if not private:
        verdict("not_private")
        say("franky: Atlassian tools off (repo is not confirmed private)")
        return
    got = atlassian.access_token(os.environ, echo=say)
    if got.warning:
        say(got.warning)
    if got.broad and pre is not None:
        pre.atlassian_warning = "broad_scope"
    if got.token is None:
        verdict(
            {"missing": "not_connected", "expired": "expired", "busy": "busy"}.get(
                got.reason or "", "network"
            )
        )
        say(f"franky: {got.hint or atlassian.HINT_REJECTED}")
        return
    cfg.enable_atlassian(got.token)
    verdict("on")
    if got.expires_at is not None:
        until = time.strftime("%H:%M", time.gmtime(got.expires_at))
        say(f"franky: Atlassian tools on (token valid until {until} UTC)")
    secrets.extend(v for v in cfg.secret_values() if v not in secrets)


def cfg_secrets_safe() -> list[str]:
    """Best-effort secret list for redacting an error raised before cfg fully exists.

    Reads the JIRA token (and email) directly from os.environ so they are available even
    when load_config raised before cfg was assigned, and on the host-side JIRA fetch path
    which never reaches passthrough_env. Falls back gracefully (empty list) when the vars
    are absent - load_config/parse_task/fetch_jira_issue messages are already value-free,
    so this is a defensive backstop. One carve-out: a `codex_auth_volume` refusal message
    names the invalid FRANKY_CODEX_AUTH_VOLUME value verbatim - that value is a volume NAME
    (policy, like an allowlist entry), never a credential, so it is deliberately not redacted.
    """
    return [
        *jira_secret_strings(os.environ),
        *atlassian.stored_secrets(os.environ),
        *(value for name in TASK_SECRET_NAMES if (value := os.environ.get(name))),
    ]


# Heartbeats of the runs this process owns, keyed by job id (see jobs.Heartbeat). Populated by
# _record_run_start, fed by _run_pass, flushed and dropped by _record_run_end.
_HEARTBEATS: dict[str, jobs.Heartbeat] = {}


def _profile_files(bundle) -> int:
    """Profile files injected into THIS pass's container: 0 without a bundle."""
    pre = _pre_start()
    return pre.profile_files if (bundle and pre is not None) else 0


def _announce_start(job_id, command, as_json, quiet, suffix="", profile_files=0) -> None:
    """Tell the caller the job id the moment it exists.

    --json: ALWAYS one machine-readable line on stderr (stdout stays exactly one result object),
    even with --quiet, so a bot learns the handle to poll. Otherwise the prose line, unless quiet.
    """
    pre = _pre_start()
    if as_json:
        event = {
            "event": "started",
            "job_id": job_id,
            "command": command,
            "status_command": f"franky job status {job_id} --json",
            "profile_files": profile_files,
        }
        if pre is not None and pre.atlassian:
            event["atlassian"] = pre.atlassian
        if pre is not None and pre.atlassian_warning:
            event["atlassian_warning"] = pre.atlassian_warning
        click.echo(json.dumps(event), err=True)
    elif not quiet:
        click.echo(f"franky: job {job_id} started{suffix}", err=True)
    if pre is not None:
        pre.flush()


def _liveness(job_id, **fields) -> None:
    """Update this run's heartbeat (phase/attempt/retry_reason). No-op for an unknown run."""
    hb = _HEARTBEATS.get(job_id)
    if hb is not None:
        hb.set(**fields)


def _liveness_progress(hb, progress, secrets):
    """Wrap the progress callback so the heartbeat sees every line even when progress is None
    (--quiet/--json). Stores the redacted tool NAME only, never its arguments."""

    def cb(line: str) -> None:
        name = tool_name(line)
        hb.output(redact(name, secrets)[:64] if name else None)
        if progress is not None:
            progress(line)

    return cb


def _record_run_start(
    job_id,
    *,
    command,
    cfg,
    repo,
    summary,
    branch=None,
    source=None,
    task_full=None,
    base_sha=None,
    replay_of=None,
    resumed_from=None,
    thread_id=None,
    session_id=None,
    threaded=False,
    no_publish=False,
    env=None,
) -> None:
    """Write a status=running registry record before the container pass (issues #63, #64).

    Best-effort: any failure is swallowed so a registry hiccup can never block a run (mirrors
    economics' "never raises into a run"). `summary` is REDACTED first, THEN truncated - redacting
    the full string first so a secret can't be sliced in half and dodge the pattern. Takes `repo`
    + `summary` directly (not a TaskSpec) so build/iterate AND the specless `diagnose` pass can
    all register through this one helper.

    `source`/`task_full`/`base_sha`/`replay_of` (issue #70) are the replay-support fields; all
    default to None so a caller that never passes them is byte-identical to before. `task_full`
    MUST already be redacted by the caller (build passes `redact(spec.text, secrets)
    [:PROSE_MAX_CHARS]`) - unlike `summary`, this helper does not re-redact it, since the caller
    controls truncation length independently of `_JOB_TASK_SUMMARY_MAX`.
    """
    env = os.environ if env is None else env
    try:
        net, proxy, task = run_names(job_id)
        redacted = redact(summary, cfg.secret_values())[:_JOB_TASK_SUMMARY_MAX]
        record = jobs.new_record(
            job_id=job_id,
            command=command,
            repo=repo,
            engine=cfg.engine.name,
            task=redacted,
            container=task,
            network=net,
            proxy=proxy,
            branch=branch,
            started_at=jobs.now_iso(),
            source=source,
            task_full=task_full,
            base_sha=base_sha,
            replay_of=replay_of,
            resumed_from=resumed_from,
            thread_id=thread_id,
            session_id=session_id,
            model=cfg.model if session_id else None,
            threaded=threaded,
            no_publish=no_publish,
        )
        jobs.write_record(record, env)
        jobs.prune(env)  # only on the write path; never a side effect of a read
        hb = _HEARTBEATS[job_id] = jobs.Heartbeat(job_id, env)
        hb.flush()
    except Exception:
        pass


def _record_run_end(
    job_id,
    *,
    status,
    pr_url,
    usage,
    duration,
    exit_code,
    log_path,
    diagnostics=None,
    snapshot_path=None,
    extra=None,
    env=None,
) -> None:
    """Update the run record once the pass finishes. Best-effort - never raises into a build.

    `extra` holds optional result keys (review-pr's review_url/reviewed_sha), stored only when
    set. The heartbeat gets a final flush so its last phase survives for `job status`.

    `diagnostics` (issue #69) is the best-effort runtime-signal dict populated (or left empty)
    by a `diagnostics_sink` passed through `_run_pass`; an empty dict is normalized to None so
    the on-disk record matches `jobs.new_record`'s "null until populated" contract.

    `snapshot_path` (issue #71) is the host-local workspace snapshot path a timed-out run left
    behind (populated by a `snapshot_sink`), or None. It threads into the record so `franky job
    resume` and `prune` can find/reap the sidecar.
    """
    env = os.environ if env is None else env
    try:
        economics = {
            "tokens_in": usage.input_tokens,
            "tokens_out": usage.output_tokens,
            "cost_usd": usage.cost_usd,
            "duration_s": round(duration, 3),
        }
        jobs.update_record(
            job_id,
            {
                "status": status,
                "ended_at": jobs.now_iso(),
                "pr_url": pr_url,
                "economics": economics,
                "exit_code": exit_code,
                "log_path": str(log_path),
                "diagnostics": diagnostics or None,
                "snapshot_path": snapshot_path or None,
                **{k: v for k, v in (extra or {}).items() if v is not None},
            },
            env,
        )
        hb = _HEARTBEATS.pop(job_id, None)
        if hb is not None:
            hb.flush()
    except Exception:
        pass


def _classify_export(sink: dict, branch: str, bundle: Path) -> tuple[str, str, int, str | None]:
    """Turn a `--no-publish` export sink into (status, reason, exit_code, head_sha).

    Only `ok` with a bundle whose header names exactly `refs/heads/<branch>` at the very tip the
    scan resolved is `branch_ready`. A missing status means the hold line never came (nothing was
    exported) and is a failure. Reasons are fixed phrases; helper output never reaches them."""
    export = sink.get("status")
    if export == "no_changes":
        return "no_changes", "the agent made no commits beyond the base", EXIT_AGENT, None
    if export == "refused":
        return (
            "export_refused",
            "a run secret value was found in the new commits; nothing was exported",
            EXIT_TASK_REJECTED,
            None,
        )
    if export == "ok":
        try:
            head = snapshot.parse_bundle_header(bundle, branch)
        except ValueError:
            return "export_failed", "the exported bundle failed verification", EXIT_AGENT, None
        if head != sink.get("tip"):
            return (
                "export_failed",
                "the exported branch is not the tip that was scanned",
                EXIT_AGENT,
                None,
            )
        return "branch_ready", "branch exported", EXIT_SUCCESS, head
    reason = sink.get("detail") or "the workspace was not exported"
    return "export_failed", f"export failed: {reason}"[:300], EXIT_AGENT, None


def _build_once(
    cfg,
    spec,
    *,
    branch,
    franky_img,
    proxy_img,
    bundle,
    progress,
    timeout,
    secrets,
    as_json,
    quiet,
    prior_failures,
    env,
    source=None,
    task_full=None,
    base_sha=None,
    setup_block="",
    thread=False,
    no_publish=False,
    clone_dir=None,
    first_attempt=False,
) -> dict:
    """Run ONE build attempt end to end and return its outcome (issue #64 #5).

    Registers a fresh run (issue #63), runs the container pass with the branch pinned and any
    `prior_failures` learning-signal injected, writes the redacted log, classifies the result,
    and finalizes the record. Returns a dict the `build` retry loop consumes:
    {job_id, status, reason, exit_code, pr_url, output, log_path, usage, duration}. The
    classification (timeout > nonzero > pr_opened > no_pr) is identical to the pre-retry code.

    `source`/`task_full`/`base_sha` (issue #70) are threaded straight into `_record_run_start`
    so every build attempt's record carries the saved inputs a later `job replay` needs; all
    default to None (a caller that omits them records byte-identical to before).

    `thread` (`build --thread`): on an engine with native resume a session id is pinned in the
    job record BEFORE launch and copied out on a clean exit or a timeout; `_settle_author_session`
    then stores it as the job's sidecar and binds it to the PR's author thread. The outcome gains
    `thread`/`handoff` only then.

    `no_publish` (`build --no-publish`, needs `base_sha`): the agent only commits; the host
    exports `base_sha..branch` as a bundle at `<runs_dir>/<job_id>.bundle`. Classification is
    timeout, then non-zero exit, then the export result (`branch_ready` | `no_changes` |
    `export_refused` | `export_failed`); the agent's output is never searched for a PR URL. The
    bundle is deleted on every outcome except `branch_ready`. The outcome gains
    `base_sha`/`head_sha`/`bundle_path`.
    """
    job_id = jobs.new_job_id()
    session_id = str(uuid.uuid4()) if thread and cfg.engine.session_dir else None
    _record_run_start(
        job_id,
        command="build",
        cfg=cfg,
        repo=spec.repo,
        summary=spec.text,
        branch=branch,
        source=source,
        task_full=task_full,
        base_sha=base_sha,
        session_id=session_id,
        threaded=thread,
        no_publish=no_publish,
        env=env,
    )
    _announce_start(job_id, "build", as_json, quiet, profile_files=_profile_files(bundle))
    # Populated (best-effort) by run_in_container just before container teardown (issue #69).
    diagnostics: dict = {}
    # A timed-out build leaves a resumable workspace snapshot (issue #71) keyed to this job id.
    # A --no-publish run is never resumed, so it keeps no workspace snapshot either.
    snapshot_sink: dict = {"dest": str(snapshot.snapshot_path_for(job_id, env))}
    run_kwargs = _session_capture(cfg, session_id, resume=False, env=env) if session_id else {}
    bundle_dest = None
    if no_publish:
        bundle_dest = (jobs.runs_dir(env) / f"{job_id}.bundle").resolve()
        run_kwargs["workspace_sink"] = {
            "dest": str(bundle_dest),
            "branch": branch,
            "base": base_sha,
            "clone_dir": clone_dir,
        }
    # Container-made bytes stay on the host only when they are the deliverable: every other
    # outcome, and any error from here on, deletes the bundle.
    keep_bundle = False
    try:
        code, output, duration = _run_pass(
            cfg,
            build_prompt(
                spec,
                branch=branch,
                prior_failures=prior_failures,
                operator_setup=setup_block,
                publish=not no_publish,
                base_sha=base_sha,
            ),
            franky_img,
            proxy_img,
            bundle,
            progress=progress,
            timeout=timeout,
            run_id=job_id,
            diagnostics_sink=diagnostics,
            snapshot_sink=None if no_publish else snapshot_sink,
            **run_kwargs,
        )

        # Parse usage ONCE; both the prose econ line and the JSON economics block come from it.
        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        log_path = _write_log(output, secrets, footer=econ, run_id=job_id, env=env)

        # Scope PR-URL detection to the task's own repo so a hostile issue body cannot make Franky
        # report a PR URL for some other (attacker) repo. Timeout is checked FIRST: a timed-out run
        # returns the CONTAINER_TIMEOUT_CODE sentinel (124, nonzero), so it must be distinguished
        # before the generic agent_error branch and mapped to the dedicated timeout status.
        pr_url = None if no_publish else cfg.engine.parse_pr_url(output, repo=spec.repo)
        head_sha = bundle_path = None
        if code == CONTAINER_TIMEOUT_CODE:
            status, reason, exit_code = "timeout", "exceeded max-duration", EXIT_TIMEOUT
        elif code != 0:
            status, reason, exit_code = "agent_error", f"agent exited {code}", EXIT_AGENT
        elif no_publish:
            sink = run_kwargs["workspace_sink"]
            status, reason, exit_code, head_sha = _classify_export(sink, branch, bundle_dest)
            if status == "branch_ready":
                bundle_path = str(bundle_dest)
        elif pr_url:
            status, reason, exit_code = "pr_opened", "PR opened", EXIT_SUCCESS
        else:
            status, reason, exit_code = "no_pr", "agent produced no PR URL", EXIT_AGENT
        _record_run_end(
            job_id,
            status=status,
            pr_url=pr_url,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            diagnostics=diagnostics,
            snapshot_path=snapshot_sink.get("snapshot_path"),
            extra={"head_sha": head_sha, "bundle_path": bundle_path},
            env=env,
        )
        outcome = {
            "job_id": job_id,
            "status": status,
            "reason": reason,
            "exit_code": exit_code,
            "pr_url": pr_url,
            "output": output,
            "log_path": log_path,
            "usage": usage,
            "duration": duration,
            "diagnostics": diagnostics,
        }
        if no_publish:
            outcome["base_sha"] = base_sha
            if head_sha:
                outcome["head_sha"], outcome["bundle_path"] = head_sha, bundle_path
        if thread:
            outcome["thread"], outcome["handoff"] = _settle_author_session(
                cfg,
                job_id=job_id,
                repo=spec.repo,
                branch=branch,
                session_id=session_id,
                sink=run_kwargs.get("session_sink"),
                code=code,
                pr_url=pr_url,
                status=status,
                secrets=secrets,
                env=env,
            )
        # Only the FIRST attempt: an earlier attempt of a --retry loop may already have pushed.
        if auth_error := _engine_error(cfg, code, output, clean=first_attempt):
            raise auth_error
        keep_bundle = status == "branch_ready"  # fully established only now
        return outcome
    finally:
        if no_publish and not keep_bundle:
            try:
                bundle_dest.unlink(missing_ok=True)
            except OSError:
                pass


def _diagnose(
    cfg,
    *,
    diagnosed_job_id,
    repo,
    record,
    transcript,
    franky_img,
    proxy_img,
    progress,
    secrets,
    as_json,
    quiet,
    timeout,
    env,
) -> tuple[dict | None, int]:
    """Run ONE read-only diagnose pass over a failed run's transcript (issue #64 #4).

    Returns (diagnosis, exit_code): the build_diagnosis_result dict + EXIT_SUCCESS on success, or
    (None, EXIT_TIMEOUT / EXIT_AGENT) on a timeout / nonzero-or-unparseable pass. Registers its
    own run (command="diagnose") so its cost shows in `franky jobs` / `jobs --stats`; the diagnose
    statuses (`diagnosed` / `diagnose_failed`) are outside compute_stats' success/failed sets, so
    they never skew build pass-rate. Shared by the standalone `job diagnose` command and the
    `build --retry` loop; never raises into either caller.
    """
    job_id = jobs.new_job_id()
    _record_run_start(
        job_id,
        command="diagnose",
        cfg=cfg,
        repo=repo,
        summary=f"diagnose {diagnosed_job_id}",
        branch=None,
        env=env,
    )
    if as_json:
        _announce_start(job_id, "diagnose", as_json, quiet)
    elif not quiet:
        click.echo(f"franky: diagnosing job {diagnosed_job_id} (job {job_id})", err=True)
        _flush_notes()

    nonce = _make_nonce()
    code, output, duration = _run_pass(
        cfg,
        build_diagnose_prompt(record, transcript, nonce),
        franky_img,
        proxy_img,
        None,
        progress=progress,
        timeout=timeout,
        run_id=job_id,
    )
    usage = _parse_usage_safe(output)
    econ = _economics_line(usage, duration, secrets)
    if not as_json:
        click.echo(econ, err=True)
    log_path = _write_log(output, secrets, footer=econ, run_id=job_id, env=env)

    def _finish(status: str, exit_code: int) -> None:
        _record_run_end(
            job_id,
            status=status,
            pr_url=None,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            env=env,
        )

    if code == CONTAINER_TIMEOUT_CODE:
        _finish("diagnose_failed", EXIT_TIMEOUT)
        return None, EXIT_TIMEOUT
    if code != 0:
        _finish("diagnose_failed", EXIT_AGENT)
        return None, EXIT_AGENT
    try:
        parsed = parse_diagnosis(output, nonce)
    except Exception:
        parsed = None
    if parsed is None:
        _finish("diagnose_failed", EXIT_AGENT)
        return None, EXIT_AGENT
    _finish("diagnosed", EXIT_SUCCESS)
    return build_diagnosis_result(
        parsed, job_id=diagnosed_job_id, engine=cfg.engine.name
    ), EXIT_SUCCESS


def _format_diagnosis(d: dict) -> list[str]:
    """Render the human-readable (non-json) `job diagnose` report lines for stdout."""
    lines = [
        f"diagnosis for job {d['job_id']} (confidence: {d['confidence']})",
        f"category:     {d['category']}",
        f"retryable:    {d['retryable']}",
        "",
        f"root cause:   {d['root_cause']}",
        f"proposed fix: {d['proposed_fix']}",
    ]
    if d.get("retry_hint"):
        lines.append(f"retry hint:   {d['retry_hint']}")
    if d.get("evidence"):
        lines.append("")
        lines.append("evidence:")
        lines.extend(f"  - {item}" for item in d["evidence"])
    return lines


def _tasks_dir(env: Mapping[str, str] | None = None) -> Path:
    """Redacted-transcript directory, under the same overridable root as the job registry
    (FRANKY_RUNS_DIR) - so a redeployed/CWD-swapped caller (e.g. two Franky instances on one
    machine) never orphans its logs the way a CWD-relative tasks/ dir would."""
    return jobs.runs_dir(env) / "tasks"


def _write_log(
    output: str,
    secrets: list[str],
    footer: str | None = None,
    *,
    run_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Write the REDACTED agent output under `_tasks_dir(env)` and return its absolute Path.

    The file name is `<timestamp>-<suffix>.log`: `suffix` is the caller's run id when it has
    one (ties the transcript to its job record), else the current microsecond, so two logs
    started in the same second never clobber each other. When `footer` is given, it is
    appended after the transcript (also redacted) separated by a newline so the economics
    summary lands in the same file. The returned Path is surfaced as `log_path` in the JSON
    result and stored (absolute) in the run record.

    The runs dir and the `tasks` subdir are created 0700, and the transcript file 0600 -
    mirroring `jobs.write_record` - because the transcript can carry redacted-but-still
    task-shaped content. An unwritable runs dir surfaces as a clean ConfigError naming the
    path, not a raw traceback.
    """
    directory = _tasks_dir(env)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    suffix = run_id or now.strftime("%f")
    suffix_text = "\n" + (redact(footer, secrets) + "\n" if footer is not None else "")
    path = (directory / f"{stamp}-{suffix}.log").resolve()
    try:
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700, exist_ok=True)
        if isinstance(output, Transcript):
            output.persist(path, suffix_text)
        else:
            with open_secure(path) as target:
                stream = Redactor(secrets)
                for chunk in chunks(output):
                    target.write(stream.feed(chunk))
                target.write(stream.feed("", final=True) + suffix_text)
    except OSError as exc:
        if isinstance(output, Transcript):
            output.close()
        raise ConfigError(f"could not write the run transcript under {directory}") from exc
    return path


def _engine_binary_version(
    name: str,
    runner=subprocess.run,
    timeout: float = 0.5,
) -> str | None:
    """Best-effort: return the first non-empty line of `name --version` output, or None.

    The engine binary runs INSIDE the container, so the host binary may be absent or a
    different version from the image's copy. This is informational only. All exceptions
    (FileNotFoundError, TimeoutExpired, OSError, etc.) are caught and return None.

    Args:
        name: The binary name (e.g. "pi" or "claude").
        runner: Injectable subprocess.run-compatible callable for tests.
        timeout: Seconds before giving up (default 0.5 - this should be instant).
    """
    try:
        proc = runner(
            [name, "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        combined = (proc.stdout or "") + (proc.stderr or "")
        for line in combined.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return None
    except Exception:
        return None


def _version_info(
    env: Mapping[str, str],
    executable: str | None = None,
    runner=subprocess.run,
) -> dict:
    """Build the version-info dict.

    Pinned keys:
    - "franky": franky_version() string.
    - "provenance": {"kind": str, "path": str} from detect_install.
    - "engine": {"name": str, "resolved": bool, "host_binary_version": str | None}.
    - "image": the resolved task image ref (FRANKY_IMAGE override or versioned GHCR ref).
    - "runtimes": the runtimes this build supports (`container`, `host`; see FRANKY_RUNTIME).

    A bad FRANKY_ENGINE value must NOT crash this function - resolved will be False and
    host_binary_version will be None in that case.

    Args:
        env: Environment mapping (callers pass os.environ).
        executable: Python interpreter path for detect_install (default: sys.executable).
        runner: Injectable subprocess.run-compatible callable for _engine_binary_version.
    """
    install = detect_install(executable=executable)

    try:
        eng = resolve_engine(None, env)
        engine_name = eng.name
        resolved = True
        host_binary_version = _engine_binary_version(eng.name, runner)
    except ValueError:
        engine_name = env.get("FRANKY_ENGINE") or "<unknown>"
        resolved = False
        host_binary_version = None

    image = resolve_image(env, engine=engine_name if resolved else None)

    return {
        "franky": franky_version(),
        "provenance": {"kind": install.kind, "path": install.path},
        "engine": {
            "name": engine_name,
            "resolved": resolved,
            "host_binary_version": host_binary_version,
        },
        "image": image,
        "runtimes": list(RUNTIMES),
    }


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Emit version info as a single JSON object.")
def version(as_json: bool) -> None:
    """Print Franky version, install provenance, resolved engine, and task image."""
    # Merge ~/.franky/config into a COPY of the environment (never os.environ itself -
    # `version` is a read-only report and must not change what a later call resolves).
    # Without the merge this command reports the DEFAULT engine and its image tag while
    # `build`/`iterate`/`review-pr` - which all merge the file - really run the engine the
    # file names. An operator who keeps FRANKY_ENGINE only in the config file then reads a
    # version banner that disagrees with every actual run.
    # A malformed or unreadable file must still let `version` print: it is the command an
    # operator reaches for when something is already wrong, so a broken config degrades to
    # the pre-merge answer rather than a traceback. It says so out loud on stderr - a silent
    # skip would report a plausible engine that no real run resolves, which is the very
    # confusion this merge exists to remove. Stderr keeps --json's stdout a single JSON
    # value. Repairing the file means editing it: `config set` reads it first and fails too.
    env = dict(os.environ)
    try:
        load_config_file(env)
    except (ValueError, OSError, RuntimeError) as exc:
        click.echo(f"franky: ignoring the config file ({exc})", err=True)
    info = _version_info(env)
    if as_json:
        click.echo(json.dumps(info))
        return
    prov = info["provenance"]
    eng = info["engine"]
    img = info["image"]
    click.echo(f"franky {info['franky']}")
    click.echo(f"  provenance: {prov['kind']} ({prov['path']})")
    if not eng["resolved"]:
        click.echo(f"  engine:     {eng['name']} (unresolved - check FRANKY_ENGINE)")
    elif eng["host_binary_version"] is not None:
        click.echo(f"  engine:     {eng['name']} (host binary: {eng['host_binary_version']})")
    else:
        click.echo(f"  engine:     {eng['name']}")
    click.echo(f"  image:      {img}")
    click.echo(f"  runtimes:   {','.join(info['runtimes'])}")


@main.command()
def schema() -> None:
    """Emit a machine-readable JSON description of Franky's commands, arguments, flags,
    result/error shapes, and exit-code taxonomy (the agent-facing capability contract).

    Always JSON - no --json flag - and the single JSON object is the only thing on stdout.
    """
    click.echo(json.dumps(build_schema(main)))


def _resolve_gh_timeout(env: Mapping[str, str]) -> float | None:
    """Seconds for the `franky gh` subprocess, from FRANKY_GH_TIMEOUT (default 120).

    A value of 0 (or negative) means no cap - for deliberately long-lived commands like
    `gh run watch`. An unset or unparseable value falls back to the default so a typo never
    silently removes the watchdog.
    """
    raw = env.get(FRANKY_GH_TIMEOUT_VAR)
    if not raw:
        return _GH_DEFAULT_TIMEOUT
    try:
        val = float(raw)
    except ValueError:
        return _GH_DEFAULT_TIMEOUT
    return val if val > 0 else None


@main.command(
    "gh",
    # Pass EVERYTHING through to gh: unknown flags are not Franky's, and no Franky --help is
    # added (so `franky gh --help` shows gh's own help - this command is a pure passthrough).
    context_settings={"ignore_unknown_options": True},
    add_help_option=False,
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def gh(ctx: click.Context, args: tuple[str, ...]) -> None:
    """Run `gh ARGS...` with Franky's GitHub token (full gh surface, non-interactive).

    Franky's caller usually has no gh CLI or token; Franky does. `franky gh` lends Franky's
    GH_TOKEN to the real gh CLI so the caller can query and act on GitHub (pr status/checks,
    comment, merge, api, ...) without its own credential. FULL power: bounded only by the
    token's scopes, not by Franky - there is no read-only gate and no repo allowlist on this
    surface (scope the token to limit it). The token value is never leaked - it reaches gh via
    the environment (never on argv) and gh's output is redacted. gh's own exit code is passed
    through; a missing token -> exit 5, gh not installed on the host -> exit 6.

    Non-interactive by design: output is captured then redacted, so pass gh's own flags rather
    than relying on its interactive prompts. `franky gh --help` shows gh's help. A watchdog caps
    the run at FRANKY_GH_TIMEOUT seconds (default 120, exit 9 on hit); set it to 0 for no cap
    (e.g. a long-lived `gh run watch`).

    Examples:
      franky gh pr list --repo you/repo
      franky gh pr checks 62 --repo you/repo
      franky gh api /repos/you/repo/pulls
    """
    env = dict(os.environ)
    # A gh error message could echo a token from the env; redact every known secret value.
    secrets = [env[k] for k in SECRET_KEYS if env.get(k)]
    try:
        # Merge ~/.franky/config into env (process env wins) so a token stored there works,
        # exactly like build. A malformed file -> ConfigError (exit 3).
        try:
            load_config_file(env)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc
        # Re-read after the merge so a config-file token is included in the redaction set.
        secrets = [env[k] for k in SECRET_KEYS if env.get(k)]

        if not env.get(GH_TOKEN_VAR):
            raise AuthError(
                f"{GH_TOKEN_VAR} is unset or empty - refusing (franky gh lends Franky's "
                "GitHub token to gh)",
                hint=f"set {GH_TOKEN_VAR} in the env or via `franky config set {GH_TOKEN_VAR}`",
            )

        try:
            code, out, err = run_gh(args, env, timeout=_resolve_gh_timeout(env))
        except subprocess.TimeoutExpired as exc:
            # Never-hang: a stalled or long-lived gh command hit the watchdog. Distinct exit 9
            # (timeout), same as a build that exceeds --max-duration.
            raise FrankyError(
                f"gh command exceeded {int(exc.timeout)}s ({FRANKY_GH_TIMEOUT_VAR}) - set "
                f"{FRANKY_GH_TIMEOUT_VAR}=0 for no cap (e.g. long-lived `gh run watch`)",
                code=EXIT_TIMEOUT,
                kind="timeout",
                hint=f"raise or unset {FRANKY_GH_TIMEOUT_VAR} (0 = no cap)",
            ) from exc
        except OSError as exc:
            # gh missing (FileNotFoundError) or present-but-not-executable (PermissionError) -
            # both are OSError; surface a clean operator error, not a traceback.
            raise DockerError(
                "the `gh` CLI is not installed or not executable on the host - `franky gh` "
                "runs gh host-side",
                hint="install the GitHub CLI: https://cli.github.com",
            ) from exc

        # Preserve stdout purity: gh's stdout -> our stdout, gh's stderr -> our stderr, each
        # redacted. nl=False keeps gh's own trailing newline (no doubled newline). Then pass
        # gh's exit code through as our own.
        if out:
            click.echo(redact(out, secrets), nl=False)
        if err:
            click.echo(redact(err, secrets), nl=False, err=True)
        ctx.exit(code)
    except FrankyError as exc:
        # Raw passthrough (not a --json command): prose to stderr + the typed exit code.
        click.echo("franky: " + redact(str(exc), secrets), err=True)
        ctx.exit(exc.code)


@main.command()
@click.option("--force", is_flag=True, help="Reinstall even when already on the latest release.")
@click.pass_context
def update(ctx: click.Context, force: bool) -> None:
    """Install the latest published release via the detected installer (uv tool/pipx/pip).

    Dev checkout -> git hint, no-op. Undetectable installer -> manual hint, nonzero exit.
    """
    ctx.exit(force_update(force=force, out=click.echo))


# ---------------------------------------------------------------------------
# `franky jobs` (list) + `franky job` subgroup (status / logs / kill) - issue #63
# ---------------------------------------------------------------------------
# The run registry (~/.franky/runs) records every build/iterate run so a second shell can see
# and control an in-flight (or hung) run: `franky jobs` lists, `job status` shows live state,
# `job logs` prints the transcript, `job kill` reaps a stuck container + its proxy/network.


def _job_age(started_at: str | None) -> str:
    """Compact age from an ISO started_at (e.g. `45s`, `12m`, `3h`, `2d`); `?` if unparseable."""
    if not started_at:
        return "?"
    try:
        start = datetime.fromisoformat(started_at)
    except ValueError:
        return "?"
    secs = max(0, int((datetime.now(start.tzinfo) - start).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _require_record(job_id: str) -> dict:
    """Read a run record or raise a clean job_not_found error (exit 2) - never a traceback.

    A missing OR malformed/unreadable record both surface here as "no run found" (fail-closed),
    so a corrupt registry file is reported cleanly rather than crashing.
    """
    record = jobs.read_record(job_id, os.environ)
    if record is None:
        raise FrankyError(
            f"no run found for job id {job_id!r} (see `franky jobs`)",
            code=EXIT_USAGE,
            kind="job_not_found",
            hint="job ids are 12 hex characters from the `started` event or result `job_id`; "
            "list them with `franky jobs --json`",
        )
    return record


def _format_stats(stats: dict) -> list[str]:
    """Render the compact human-readable `jobs --stats` report (issue #64).

    A percentage/duration/cost that is None (no terminal runs / no economics) prints as `n/a`
    so the report never crashes on a sparse registry. The by-engine / by-repo blocks are
    omitted when empty (a zero-run registry shows only the `runs: 0` line).
    """

    def _pct(rate: float | None) -> str:
        return f"{rate * 100:.0f}%" if rate is not None else "n/a"

    def _dur(secs: float | None) -> str:
        return f"{secs:.0f}s" if secs is not None else "n/a"

    def _usd(cost: float | None) -> str:
        return f"${cost:.2f}" if cost is not None else "n/a"

    lines = [f"runs:          {stats['total']}"]
    if stats["total"] == 0:
        return lines
    lines += [
        f"success:       {stats['success']}  ({_pct(stats['success_rate'])})",
        f"failed:        {stats['failed']}",
        f"running:       {stats['running_fresh']}",
        f"hangs:         {stats['hangs']}  (timeout + stale-running)",
        f"median dur:    {_dur(stats['median_duration_s'])}",
        f"total cost:    {_usd(stats['total_cost_usd'])}",
    ]
    for title, key in (("engine", "by_engine"), ("repo", "by_repo")):
        groups = stats[key]
        if not groups:
            continue
        lines.append("")
        lines.append(f"by {title}:")
        for name, g in groups.items():
            lines.append(
                f"  {name:<24} n={g['n']:<3} ok={_pct(g['success_rate']):<5} "
                f"dur={_dur(g['median_duration_s']):<6} {_usd(g['total_cost_usd'])}"
            )
    return lines


@main.command("jobs")
@click.option(
    "--stats",
    "as_stats",
    is_flag=True,
    help="Show cross-run aggregate stats (success/hang rate, median duration & cost, by "
    "engine/repo) instead of the list. Covers ALL recorded runs; ignores -n.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit as JSON: the run-list array, or the stats object with --stats.",
)
@click.option(
    "-n", "--limit", type=click.IntRange(min=1), default=20, help="Max runs to show (default 20)."
)
def jobs_list(as_stats: bool, as_json: bool, limit: int) -> None:
    """List recent Franky runs (newest first): id, command, status, age, repo.

    Reads the run registry (~/.franky/runs) - a pure read, never mutates. Use `franky job
    status <id>` for one run's live state, `job logs <id>` for its transcript, `job kill <id>`
    to reap a stuck run, and `job export <id>` to bundle one for offline forensics. With
    --stats, prints cross-run aggregate health (over ALL runs, not just the -n most recent).
    """
    records = jobs.list_records(os.environ)
    if as_stats:
        stats = jobs.compute_stats(records)
        if as_json:
            click.echo(json.dumps(stats))
        else:
            for line in _format_stats(stats):
                click.echo(line)
        return
    records = records[:limit]
    if as_json:
        click.echo(json.dumps(records))
        return
    if not records:
        click.echo("franky: no runs recorded yet", err=True)
        return
    for record in records:
        click.echo(
            f"{record.get('job_id', '?'):<12}  {record.get('command', '?'):<7}  "
            f"{record.get('status', '?'):<15}  {_job_age(record.get('started_at')):>4}  "
            f"{record.get('repo', '?')}"
        )


@main.group("job")
def job_group() -> None:
    """Inspect and control a single Franky run by its job id (see `franky jobs`)."""


def _run_alive(record: dict) -> bool:
    """Is the run's container (or, for a host run, a process proven to be its own) running?"""
    if record.get("runtime") == "host":
        return hostrun.run_state(record) is True
    return container_running(record.get("container", ""))


def _job_liveness(record: dict) -> tuple[dict, bool | None]:
    """Probe a run (owner pid, docker, snapshot) and derive its state + next step."""
    if record.get("runtime") == "host":
        # A host run has no container: kernel sandbox evidence is the liveness probe.
        container = hostrun.run_state(record)
        if (
            record.get("status") == "running"
            and container is not None
            and jobs.pid_alive(record) is False
        ):
            # Its owner process is gone, so nothing will finish it: stop whatever is proven to be
            # its own, and only when that is confirmed clean drop its directory and say so. An
            # unconfirmed stop keeps the directory and the record, and the state stays unknown.
            if hostrun.teardown_record(record) == hostrun.CLEAN:
                hostrun.remove_run_dir(record)
                jobs.update_record(
                    record.get("job_id", ""),
                    {"status": "killed", "ended_at": jobs.now_iso()},
                    os.environ,
                )
                record = {**record, "status": "killed"}
                container = False
            else:
                container = None
    else:
        container = container_state(record.get("container", ""))
    snap = record.get("snapshot_path")
    live = jobs.derive_liveness(
        record,
        jobs.read_progress(record.get("job_id", ""), os.environ),
        now=datetime.now(timezone.utc),
        alive=jobs.pid_alive(record),
        container=container,
        snapshot_exists=bool(snap) and Path(snap).exists(),
    )
    return live, container


@job_group.command("status")
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True, help="Emit the run record as a JSON object.")
@click.pass_context
def job_status(ctx: click.Context, job_id: str, as_json: bool) -> None:
    """Show one run's state, the single next step to take, and its record.

    `state` is finished | orphaned | unknown | active | quiet (see `franky schema`); `next` is one
    structured action (wait, check, kill, resume, rerun, inspect, done) with its command and
    whether a retry is safe. `container_running` is a live `docker inspect` on the recorded
    container name.
    """
    try:
        record = _require_record(job_id)
        live, container = _job_liveness(record)
        alive = container is True
        if as_json:
            click.echo(json.dumps({**record, "container_running": alive, **live}))
        else:
            nxt = live["next"]
            click.echo(f"state:      {live['state']}")
            click.echo(f"next:       {nxt['action']} {nxt['command'] or ''}".rstrip())
            click.echo(f"why:        {nxt['why']}")
            click.echo(
                f"progress:   phase={live['phase']} attempt={live['attempt']} "
                f"elapsed={live['elapsed_secs']}s idle={live['idle_secs']}s "
                f"last_tool={live['last_tool']}"
            )
            host_run = record.get("runtime") == "host"
            where = (
                "running"
                if alive
                else "not running (host process gone)"
                if host_run
                else "not running (container gone)"
            )
            click.echo(f"job:        {record.get('job_id')}")
            click.echo(f"command:    {record.get('command')}")
            click.echo(f"repo:       {record.get('repo')}")
            click.echo(f"engine:     {record.get('engine')}")
            click.echo(f"status:     {record.get('status')}")
            if host_run:
                click.echo(f"runtime:    host (process group {record.get('pgid')}, {where})")
            else:
                click.echo(f"container:  {record.get('container')} ({where})")
            click.echo(f"started:    {record.get('started_at')}")
            click.echo(f"ended:      {record.get('ended_at')}")
            click.echo(f"pr_url:     {record.get('pr_url')}")
            click.echo(f"log_path:   {record.get('log_path')}")
            diag = record.get("diagnostics")
            if diag:
                click.echo("diagnostics:")
                for k in (
                    "task_exit_code",
                    "task_state",
                    "oom_killed",
                    "dind_ready",
                    "tmpfs_full",
                    "proxy_denied_count",
                    "proxy_log_truncated",
                ):
                    if k in diag:
                        click.echo(f"  {k}: {diag[k]}")
                denied = diag.get("egress_denied") or []
                for entry in denied:
                    click.echo(f"  egress_denied: {entry.get('host')} (x{entry.get('count')})")
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


@job_group.command("logs")
@click.argument("job_id")
@click.pass_context
def job_logs(ctx: click.Context, job_id: str) -> None:
    """Print a run's redacted transcript (the FRANKY_RUNS_DIR/tasks/<ts>-<run_id>.log written
    when the pass finishes).

    The transcript is written at the END of a run, so a still-running job has no log yet - that
    is reported cleanly, not as a file-not-found trace. For a live view use `franky build -v`.
    """
    try:
        record = _require_record(job_id)
        log_path = record.get("log_path") or ""
        if not log_path or not Path(log_path).exists():
            live, _container = _job_liveness(record)
            status_cmd = f"franky job status {job_id} --json"
            raise FrankyError(
                f"no log available yet for job {job_id} (state={live['state']}, "
                f"last_tool={live['last_tool']}) - the transcript is written when the pass "
                f"finishes; run `{status_cmd}` for the next step",
                code=EXIT_USAGE,
                kind="log_unavailable",
                hint=f"run `{status_cmd}`",
            )
        # The on-disk log was written via _write_log and is ALREADY redacted; print verbatim.
        for chunk in Transcript(Path(log_path)).chunks():
            click.echo(chunk, nl=False)
    except FrankyError as exc:
        _emit_error(exc, False, [])
        ctx.exit(exc.code)


def _host_kill_capture(record: dict, job_id: str) -> str | None:
    """`job kill` of a host run: keep a `--thread` engine session, like the container path does,
    as a scrubbed, verified sidecar. Call it after the run's processes are stopped. Best-effort."""
    sid = record.get("session_id")
    kill_secrets, complete = _kill_secrets(record.get("engine"))
    base = hostrun.host_dir_of(record)
    if base is None or not (
        complete and _valid_session_id(sid) and record.get("command") in ("build", "resume")
    ):
        return None
    try:
        tmp = _session_tmpdir(os.environ)
        status = hostrun.copy_session(
            base,
            threads.session_paths(record.get("engine"), sid),
            tmp,
            hostrun.work_slug(base / "work"),
            max_bytes=threads.MAX_SESSION_BYTES,
        )
        if status != "ok":
            snapshot._rmtree(tmp)
            return None
        return snapshot.finalize_snapshot(
            tmp, snapshot.session_path_for(job_id, os.environ), kill_secrets
        )
    except Exception:
        return None


@job_group.command("kill")
@click.argument("job_id")
@click.option("--json", "as_json", is_flag=True, help="Emit the kill result as a JSON object.")
@click.pass_context
def job_kill(ctx: click.Context, job_id: str, as_json: bool) -> None:
    """Force-remove a run's container and reap its proxy sidecar + network (stop a stuck run).

    Reaps in the same task -> proxy -> net order as a normal teardown. The record is marked
    `killed` only if the run was still running or a container was actually reaped, so killing an
    already-finished job never rewrites its real outcome.

    `job kill` is a SEPARATE process from the (likely wedged) `franky build` that started this
    run, so it is the primary place a stuck run's diagnostics (issue #69) get captured at all -
    the in-process capture in run_in_container never fires for a process that never returns.
    Capture happens BEFORE reap_run so the containers still exist to inspect; best-effort, same
    as everywhere else this dict is built. A `--thread` run's engine session is captured the
    same way, as a scrubbed, verified `<job_id>.session.tar.gz` sidecar for `job resume`.
    """
    try:
        record = _require_record(job_id)
        # Only a still-running record has live containers to inspect - a finished run's task/proxy
        # are already reaped, so capturing there is wasted work (and the patch guard below skips
        # relabelling it anyway). Called via the module-level name so tests can monkeypatch
        # franky.cli.capture_diagnostics. LIMITATION: on the kill path there is no live transcript
        # to read (we pass ""), so dind_ready/tmpfs_full are NOT populated here - only the
        # docker-inspect (exit/OOM/state) + squid-log (egress) signals are.
        diag: dict = {}
        snapshot_path = session_path = session_tmp = None
        host_run = record.get("runtime") == "host"
        if host_run:
            # One teardown for every caller. Only "clean" lets the session be captured and the
            # directory removed; anything else keeps the run and its record.
            if hostrun.teardown_record(record) != hostrun.CLEAN:
                raise FrankyError(
                    f"run {job_id} is still running or cannot be verified stopped - "
                    "its directory and record are kept",
                    code=EXIT_USAGE,
                    kind="kill_unverified",
                    hint=f"see `franky job status {job_id}`",
                )
        if record.get("status") == "running" and host_run:
            pass  # stopped above; the session is captured below
        elif record.get("status") == "running":
            # Scrub with the same effective secrets as a normal run (config file included).
            kill_secrets, config_loaded = _kill_secrets(record.get("engine"))
            try:
                diag = capture_diagnostics(
                    record.get("container", ""),
                    record.get("proxy", ""),
                    "",
                    subprocess.run,
                    task_launched=True,
                    proxy_launched=True,
                    secrets=kill_secrets,
                    timeout=3.0,
                )
            except Exception:
                diag = {}
            # Snapshot /work BEFORE reap_run (issue #71): the container is still alive here, so a
            # killed run stays resumable. Only build/replay/resume runs carry resumable inputs -
            # an iterate/diagnose run has no workspace worth continuing, so snapshotting it would
            # just waste work and orphan a tar. Best-effort - a failure never changes the kill.
            if record.get("command") in ("build", "replay", "resume"):
                try:
                    snapshot_path = snapshot.snapshot_workspace(
                        record.get("container", ""),
                        snapshot.snapshot_path_for(job_id, os.environ),
                        kill_secrets,
                        subprocess.run,
                    )
                except Exception:
                    snapshot_path = None
            # A `--thread` build (or resume of one) keeps its engine session too: copied out
            # before the reap (the only step that needs the container), then scrubbed,
            # fail-closed verified and packed after it, like run_in_container. Skipped when the
            # config or profile cannot load, since the full secret set is then unknown.
            sid = record.get("session_id")
            if (
                config_loaded
                and _valid_session_id(sid)
                and record.get("command") in ("build", "resume")
            ):
                try:
                    session_tmp = _session_tmpdir(os.environ)
                    session_status = snapshot.copy_session(
                        record.get("container", ""),
                        threads.session_paths(record.get("engine"), sid),
                        session_tmp,
                        max_bytes=threads.MAX_SESSION_BYTES,
                    )
                except Exception:
                    session_status = None
        reaped = True if host_run else reap_run(job_id)
        if host_run:
            if record.get("status") == "running":
                session_path = _host_kill_capture(record, job_id)
            hostrun.remove_run_dir(record)
        if session_tmp is not None and not host_run:
            if session_status == "ok":
                session_path = snapshot.finalize_snapshot(
                    session_tmp, snapshot.session_path_for(job_id, os.environ), kill_secrets
                )
            else:
                snapshot._rmtree(session_tmp)
        if record.get("status") == "running" or reaped:
            patch = {"status": "killed", "ended_at": jobs.now_iso()}
            if diag:
                patch["diagnostics"] = diag
            if snapshot_path:
                patch["snapshot_path"] = snapshot_path
            if session_path:
                patch["session_path"] = session_path
            jobs.update_record(job_id, patch, os.environ)
        if as_json:
            click.echo(
                json.dumps({"job_id": job_id, "status": "killed", "container_reaped": reaped})
            )
        elif reaped:
            click.echo(f"franky: killed job {job_id} (container reaped)")
        else:
            click.echo(f"franky: job {job_id} had no running container to reap", err=True)
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


@job_group.command("export")
@click.argument("job_id")
@click.option(
    "-o",
    "--output",
    "output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Write the bundle here (default ./franky-job-<id>.tar.gz).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit the export result as a JSON object.")
@click.pass_context
def job_export(ctx: click.Context, job_id: str, output: str | None, as_json: bool) -> None:
    """Bundle a run's record + redacted transcript into a portable .tar.gz for offline forensics.

    The archive holds `record.json` (the secret-free run record) and, when the transcript still
    exists, `transcript.log` (the already-redacted task log). Hand it to a human or another agent
    to inspect a failed or stuck run without access to this machine - both members are secret-free
    by construction, so nothing new is exposed. Unknown/corrupt job id -> exit 2.
    """
    try:
        record = _require_record(job_id)
        dest = Path(output) if output else Path.cwd() / f"franky-job-{job_id}.tar.gz"
        try:
            summary = jobs.export_bundle(record, dest)
        except OSError as exc:
            # No dedicated filesystem exit code in the taxonomy; reuse EXIT_USAGE (2), the same
            # code job_logs uses for its log_unavailable state error, with a clean typed message.
            raise FrankyError(
                f"could not write export bundle to {dest}: {exc}",
                code=EXIT_USAGE,
                kind="export_failed",
                hint="pass a writable path with --output",
            ) from exc
        if as_json:
            click.echo(json.dumps({"job_id": job_id, **summary}))
        else:
            click.echo(
                f"franky: exported job {job_id} -> {summary['output_path']} "
                f"({len(summary['included'])} files, {summary['bytes']} bytes)"
            )
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


@job_group.command("diagnose")
@click.argument("job_id")
@click.option(
    "--engine",
    "engine",
    default=None,
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit the diagnosis as a single JSON object.")
@click.option(
    "-v", "--verbose", "verbose", is_flag=True, default=False, help="Stream raw agent output."
)
@click.option("-q", "--quiet", "quiet", is_flag=True, help="Suppress progress (implied by --json).")
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the diagnose pass after N seconds (default 300).",
)
@click.pass_context
def job_diagnose(
    ctx: click.Context,
    job_id: str,
    engine: str | None,
    as_json: bool,
    verbose: bool,
    quiet: bool,
    max_duration: int | None,
) -> None:
    """Diagnose WHY a recorded run failed from its saved transcript and metadata (issue #64).

    The prompt asks the engine to analyze the saved data without changes. It emits a root cause,
    proposed fix, and `retryable`/`retry_hint` signal for `build --retry`. Unknown or corrupt id
    exits 2. Missing transcript exits 2. Timeout exits 9. An invalid diagnosis exits 7.

    --json emits one machine-readable diagnosis object (a DISTINCT envelope from build/iterate);
    see `franky schema` -> diagnosis_result_schema.
    """
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    try:
        record = _require_record(job_id)
        log_path = record.get("log_path") or ""
        if not log_path or not Path(log_path).exists():
            raise FrankyError(
                f"cannot diagnose job {job_id} - it has no transcript yet (still running?)",
                code=EXIT_USAGE,
                kind="log_unavailable",
                hint="the transcript is written when the pass finishes; see `franky job status`",
            )
        transcript = Transcript(Path(log_path))

        # Same config-file merge as build (a config-file token/engine must work here too).
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc
        cfg = load_config(engine, os.environ)
        secrets = cfg.secret_values()
        diag_repo = record.get("repo")
        if diag_repo and repo_allowed(diag_repo, cfg.allowed_repos):
            _enable_atlassian(cfg, diag_repo, secrets, prose=not (quiet or as_json))

        franky_img, proxy_img = _ensure_runtime(cfg)
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)
        timeout = max_duration if max_duration is not None else _DIAGNOSE_DEFAULT_TIMEOUT

        diagnosis, code = _diagnose(
            cfg,
            diagnosed_job_id=job_id,
            repo=record.get("repo") or "?",
            record=record,
            transcript=transcript,
            franky_img=franky_img,
            proxy_img=proxy_img,
            progress=progress,
            secrets=secrets,
            as_json=as_json,
            quiet=quiet,
            timeout=timeout,
            env=os.environ,
        )
        if diagnosis is None:
            if code == EXIT_TIMEOUT:
                raise FrankyError(
                    "diagnose pass exceeded its time budget", code=EXIT_TIMEOUT, kind="timeout"
                )
            raise FrankyError(
                "agent produced no parseable diagnosis - see the redacted log (log_path)",
                code=EXIT_AGENT,
                kind="no_diagnosis",
            )

        if as_json:
            click.echo(redact(json.dumps(diagnosis), secrets))
        else:
            for line in _format_diagnosis(diagnosis):
                click.echo(redact(line, secrets))
        ctx.exit(EXIT_SUCCESS)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


@job_group.command("replay")
@click.argument("job_id")
@click.option(
    "--engine",
    "engine",
    default=None,
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit the replay result as a single JSON object."
)
@click.option(
    "-v", "--verbose", "verbose", is_flag=True, default=False, help="Stream raw agent output."
)
@click.option("-q", "--quiet", "quiet", is_flag=True, help="Suppress progress (implied by --json).")
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the replay pass after N seconds (default 1800).",
)
@click.option(
    "--open-pr",
    "open_pr",
    is_flag=True,
    default=False,
    help="Opt into opening a real PR (branch + gh pr create) instead of the default "
    "reproduce-only pass.",
)
@click.pass_context
def job_replay(
    ctx: click.Context,
    job_id: str,
    engine: str | None,
    as_json: bool,
    verbose: bool,
    quiet: bool,
    max_duration: int | None,
    open_pr: bool,
) -> None:
    """Re-run a recorded build/replay from its SAVED inputs to reproduce a failure (issue #70).

    Reconstructs the original task (its source + REDACTED full text, saved at the time of the
    original run) and re-runs it in the SAME hardened, egress-controlled container `build`
    uses, pinned to the EXACT base commit the original run started from (the target repo's
    default-branch tip at that run's build start - see `franky/baseref.py`). REPRODUCE-ONLY by
    default: the container makes the change and reports what happened, but creates no branch,
    pushes nothing, and opens no PR - a replay is always safe to run without risking a
    duplicate PR. Pass --open-pr to opt into the normal build conventions (a `franky/<slug>`
    branch, tests-green-before-PR, `gh pr create`) once a fix is confirmed.

    NONDETERMINISM CAVEAT: replay reproduces the INPUTS (the task text + the base commit), NOT
    bit-identical output - the underlying LLM is not deterministic, so a replay's transcript can
    still diverge from the original even with identical inputs.

    SOURCE-FIDELITY NOTE: a jira- or prose-sourced replay uses the FROZEN task text recorded at
    the original run (jira: the fetched issue body as it was then; prose: the prose itself) - it
    reflects that run's inputs exactly. An ISSUE-sourced replay instead re-fetches the live issue
    via `gh issue view` inside the container (identical to a normal `build` on an issue URL), so
    it reflects the issue's CURRENT content, not necessarily its state at the original run.

    Only `build`/`replay` runs have saved, reproducible inputs (`iterate`/`diagnose` runs do
    not) - replaying anything else is exit 2. A run recorded before replay support was added has
    no saved inputs either and cannot be replayed (exit 2), and a base commit that no longer
    exists on the repo (force-pushed or garbage-collected) is refused up front (exit 2) rather
    than started and left to fail deep inside the container.

    --json emits one machine-readable result object on stdout (the SAME envelope as `build`,
    with a `replay_of` field naming the original job id); exit codes follow the documented
    taxonomy (0 ok, 2 usage, 3 config, 4 task, 7 agent, 9 timeout).
    """
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    try:
        record = _require_record(job_id)
        if record.get("command") not in ("build", "replay"):
            raise FrankyError(
                f"cannot replay a {record.get('command')!r} run - only build/replay runs have "
                "reproducible inputs",
                code=EXIT_USAGE,
                kind="not_replayable",
                hint="see `franky jobs` for build runs",
            )
        # A replay would run the normal build prompt, which pushes and opens a PR.
        if record.get("no_publish"):
            raise TaskRejected(
                "cannot replay a --no-publish build - replay can open a PR",
                hint="run `franky build --no-publish` again",
            )

        # Reconstruct the original TaskSpec from the saved inputs. A record written before
        # replay support was added has none of these - refuse cleanly rather than replay junk.
        source = record.get("source")
        text = record.get("task_full")
        repo = record.get("repo")
        if not source or not text or not repo:
            raise FrankyError(
                "this run predates replay support (no saved task inputs) - cannot replay",
                code=EXIT_USAGE,
                kind="replay_inputs_missing",
            )

        # Same config-file merge as build/diagnose (a config-file token/engine must work here too).
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc
        cfg = load_config(engine, os.environ)
        secrets = cfg.secret_values()

        # Re-validate the allowlist: the repo may have been dropped from it since the original
        # run - a saved record must never bypass the fail-closed gate a fresh build goes through.
        if not repo_allowed(repo, cfg.allowed_repos):
            raise TaskRejected(f"repo {repo!r} is no longer in the allowlist - refusing to replay")

        base_sha = record.get("base_sha")
        if not base_sha:
            raise FrankyError(
                "no base commit was recorded for this run - cannot replay deterministically",
                code=EXIT_USAGE,
                kind="base_sha_unavailable",
                hint="only runs recorded after replay support was added carry a base commit",
            )
        # Shape-validate BEFORE it reaches the prompt (or commit_exists' None-on-uncertain path):
        # a corrupt/hand-edited record could carry a junk base_sha that is truthy but not a real
        # sha; refuse it rather than interpolate it into the replay prompt's checkout instruction.
        if not baseref.is_valid_sha(base_sha):
            raise FrankyError(
                "recorded base commit is malformed - cannot replay",
                code=EXIT_USAGE,
                kind="base_sha_unavailable",
            )

        # Pre-flight, host-side: fail fast (no container spent) if the commit is PROVABLY gone.
        # None (uncertain - a flaky check or a genuinely ambiguous response) proceeds anyway; the
        # in-container checkout fails cleanly if the commit truly no longer exists.
        exists = baseref.commit_exists(repo, base_sha, os.environ)
        if exists is False:
            raise FrankyError(
                f"base commit {base_sha} no longer exists on {repo} (force-pushed or "
                "garbage-collected) - cannot replay",
                code=EXIT_USAGE,
                kind="base_commit_gone",
            )

        spec = TaskSpec(repo=repo, text=text, source=source)
        # Prefer the ORIGINAL run's actual branch (if recorded) so an --open-pr replay targets
        # the same head the idempotency check already knows about; fall back to a freshly
        # predicted slug for very old records with no branch saved (iterate/diagnose have none,
        # but those are already rejected above).
        branch = record.get("branch") or f"franky/{task_slug(spec)}"

        franky_img, proxy_img = _ensure_runtime(cfg)
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)

        # --open-pr replay reuses build's idempotency guard: retrying a replay must not open a
        # second PR for the same branch.
        if open_pr:
            existing = find_open_pr(spec.repo, branch, os.environ)
            if existing:
                result = build_result(
                    status="already_open",
                    pr_url=existing,
                    reason="a Franky PR is already open for this task",
                    exit_code=EXIT_SUCCESS,
                    usage=Usage(),
                    duration=0.0,
                    log_path="",
                    engine=cfg.engine.name,
                    repo=spec.repo,
                    branch=branch,
                    replay_of=job_id,
                )
                _emit_result(
                    result, as_json, secrets, pr_url=existing, status="already_open", quiet=quiet
                )
                ctx.exit(EXIT_SUCCESS)

        # After the idempotency short-circuit: an already-open run makes no GitHub or token call.
        _enable_atlassian(cfg, repo, secrets, prose=not (quiet or as_json))

        new_id = jobs.new_job_id()
        _record_run_start(
            new_id,
            command="replay",
            cfg=cfg,
            repo=spec.repo,
            summary=f"replay of {job_id}",
            branch=branch,
            source=source,
            task_full=text,
            base_sha=base_sha,
            replay_of=job_id,
            env=os.environ,
        )
        _announce_start(new_id, "replay", as_json, quiet, f" (replay of {job_id})")

        # Populated (best-effort) by run_in_container just before container teardown (issue #69).
        # Replay is the debugging command, so capturing runtime signals matters MORE here, not
        # less - same three-line sink pattern as _build_once/iterate.
        diagnostics: dict = {}
        # A timed-out replay is itself resumable (issue #71) - same snapshot-on-timeout sink.
        snapshot_sink: dict = {"dest": str(snapshot.snapshot_path_for(new_id, os.environ))}
        # No profile bundle for replay - keep it simple; the original run's own profile (if any)
        # already shaped how it worked, and replay is a debugging tool, not a full build re-run.
        code, output, duration = _run_pass(
            cfg,
            build_replay_prompt(spec, branch=branch, base_sha=base_sha, open_pr=open_pr),
            franky_img,
            proxy_img,
            profile_bundle=None,
            progress=progress,
            timeout=max_duration,
            run_id=new_id,
            diagnostics_sink=diagnostics,
            snapshot_sink=snapshot_sink,
        )

        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        log_path = _write_log(output, secrets, footer=econ, run_id=new_id, env=os.environ)

        pr_url = None
        if code == CONTAINER_TIMEOUT_CODE:
            status, reason, exit_code = "timeout", "exceeded max-duration", EXIT_TIMEOUT
        elif code != 0:
            status, reason, exit_code = "agent_error", f"agent exited {code}", EXIT_AGENT
        elif open_pr:
            pr_url = cfg.engine.parse_pr_url(output, repo=spec.repo)
            if pr_url:
                status, reason, exit_code = "pr_opened", "PR opened", EXIT_SUCCESS
            else:
                status, reason, exit_code = "no_pr", "agent produced no PR URL", EXIT_AGENT
        else:
            # Reproduce-only clean exit: neither a build success nor failure (see jobs.py's
            # _SUCCESS_STATUSES/_FAILURE_STATUSES comment) - the pass ran and reported, that's it.
            status = "replay_complete"
            reason = "reproduce-only replay pass complete"
            exit_code = EXIT_SUCCESS

        _record_run_end(
            new_id,
            status=status,
            pr_url=pr_url,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            diagnostics=diagnostics,
            snapshot_path=snapshot_sink.get("snapshot_path"),
            env=os.environ,
        )

        if auth_error := _engine_error(cfg, code, output):
            raise auth_error
        result = build_result(
            status=status,
            pr_url=pr_url,
            reason=reason,
            exit_code=exit_code,
            usage=usage,
            duration=duration,
            log_path=str(log_path),
            engine=cfg.engine.name,
            repo=spec.repo,
            branch=branch,
            job_id=new_id,
            replay_of=job_id,
        )
        # Non-JSON output mirrors build's discipline: a real PR URL on stdout, a labeled
        # completion line (stderr) ONLY for a clean reproduce-only pass, a "no PR URL" note for
        # an --open-pr pass that produced none, and NOTHING extra for timeout/agent_error (the
        # exit code + the redacted log already carry the failure - never print "complete" for it).
        if as_json:
            click.echo(redact(json.dumps(result), secrets))
        elif status in ("pr_opened", "already_open") and pr_url:
            click.echo(pr_url)
        elif status == "replay_complete" and not quiet:
            click.echo(
                f"franky: replay of {job_id} complete (job {new_id}) - see `franky job logs {new_id}`",
                err=True,
            )
        elif status == "no_pr":
            click.echo(
                f"franky: no PR URL found in agent output - see the redacted log ({log_path})",
                err=True,
            )
        ctx.exit(exit_code)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


@job_group.command("resume")
@click.argument("job_id")
@click.option(
    "--engine",
    "engine",
    default=None,
    type=click.Choice(sorted(ENGINES)),
    help="Engine override; else FRANKY_ENGINE, else pi.",
)
@click.option(
    "--json", "as_json", is_flag=True, help="Emit the resume result as a single JSON object."
)
@click.option(
    "-v", "--verbose", "verbose", is_flag=True, default=False, help="Stream raw agent output."
)
@click.option("-q", "--quiet", "quiet", is_flag=True, help="Suppress progress (implied by --json).")
@click.option(
    "--max-duration",
    "max_duration",
    type=click.IntRange(min=1),
    default=None,
    help="Abort the resume pass after N seconds (default 1800).",
)
@click.option(
    "--force",
    "force",
    is_flag=True,
    help="Skip the idempotency pre-check and resume even if a Franky PR is already open.",
)
@click.pass_context
def job_resume(
    ctx: click.Context,
    job_id: str,
    engine: str | None,
    as_json: bool,
    verbose: bool,
    quiet: bool,
    max_duration: int | None,
    force: bool,
) -> None:
    """Re-enter a hung/timed-out/killed run WITH its saved /work workspace so it CONTINUES (#71).

    A timed-out or killed run leaves behind a scrubbed, fail-closed-verified, host-local snapshot
    of its container's `/work` (the repo clone + branch state). `resume` launches a fresh
    (still fully hardened, egress-controlled) container, restores that workspace into it, and runs
    a fresh engine that picks the task up from where it left off - instead of restarting from a
    clean clone.

    Only build/replay runs are resumable (a fresh engine continues from the restored `/work`
    branch state); iterate/diagnose runs have no such workspace to carry forward.

    V1 (the default) restores the FILESYSTEM, NOT the agent's LLM/session state: a fresh engine
    re-orients from the branch state on disk and continues. V2: when the run was a `build
    --thread` whose engine session was captured (a `<job_id>.session.tar.gz` sidecar), the same
    engine and model with native resume (claude) also get that session back and continue it.
    Every fallback to V1 is reported (stderr line; thread.session fresh plus the reason) and
    never blocks. A V2 session the engine refuses at startup retries once as V1 in a new
    container with a new session id; any other failure never re-runs. Only timeout/killed runs
    produce a snapshot, so only those are resumable.
    (Git push still works after resume: the tokenized remote URL is stripped from the snapshot's
    `.git/config`, but the container re-authenticates from GH_TOKEN, so a bare remote is fine.)

    `--force` skips the idempotency pre-check (bypass, exactly like `build`): resume PUSHES to the
    branch and opens a PR, so it must not open a second one when a Franky PR is already open -
    hence the guard, and hence the bypass flag. (`replay` has no `--force` because its default
    reproduce-only mode pushes nothing; only its `--open-pr` mode gets build's idempotency guard.)

    --json emits the SAME envelope as `build`, with a `resumed_from` field naming the original
    job id; exit codes follow the documented taxonomy (0 ok, 2 usage, 3 config, 4 task, 7 agent,
    9 timeout).
    """
    quiet = quiet or as_json
    secrets = cfg_secrets_safe()
    try:
        record = _require_record(job_id)

        # Scope gate FIRST so the clearest error wins: a non-resumable command must say
        # not_resumable, not no_snapshot (an iterate/diagnose run never had resumable inputs).
        if record.get("command") not in ("build", "replay", "resume"):
            raise FrankyError(
                f"cannot resume a {record.get('command')!r} run - resume is only for "
                "build/replay runs",
                code=EXIT_USAGE,
                kind="not_resumable",
                hint="see `franky jobs`",
            )

        # Resume would push and open a PR, which a --no-publish run never does.
        if record.get("no_publish"):
            raise TaskRejected(
                "cannot resume a --no-publish build - resume pushes and opens a PR",
                hint="run `franky build --no-publish` again",
            )

        # A snapshot only exists for a hung/timed-out/killed run - guard on it up front so a run
        # that was never captured fails cleanly instead of launching an empty resume.
        snap = snapshot.snapshot_path_for(job_id, os.environ)
        if not snap.exists():
            raise FrankyError(
                "no workspace snapshot for this run - resume is only available for a "
                "hung/timed-out/killed run whose /work was captured",
                code=EXIT_USAGE,
                kind="no_snapshot",
                hint="see `franky jobs`; only timeout/killed runs produce a snapshot",
            )
        # A corrupt/truncated snapshot tar cannot be restored - refuse before spending a container.
        try:
            with tarfile.open(snap, "r:gz"):
                pass
        except Exception as exc:
            raise FrankyError(
                f"workspace snapshot for {job_id} is corrupt or unreadable - cannot resume",
                code=EXIT_USAGE,
                kind="snapshot_corrupt",
            ) from exc

        # Reconstruct the original TaskSpec from the saved inputs (identical to job_replay).
        source = record.get("source")
        text = record.get("task_full")
        repo = record.get("repo")
        if not source or not text or not repo:
            raise FrankyError(
                "this run predates replay/resume support (no saved task inputs) - cannot resume",
                code=EXIT_USAGE,
                kind="replay_inputs_missing",
            )

        # Same config-file merge as build/replay (a config-file token/engine must work here too).
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc
        cfg = load_config(engine, os.environ)
        secrets = cfg.secret_values()

        # Re-validate the allowlist: the repo may have been dropped since the original run - a
        # saved record must never bypass the fail-closed gate a fresh build goes through.
        if not repo_allowed(repo, cfg.allowed_repos):
            raise TaskRejected(f"repo {repo!r} is no longer in the allowlist - refusing to resume")

        spec = TaskSpec(repo=repo, text=text, source=source)
        # Prefer the original run's actual branch so the continued work lands on the same head the
        # idempotency check knows about; fall back to a freshly predicted slug for old records.
        branch = record.get("branch") or f"franky/{task_slug(spec)}"

        _refuse_host(cfg, "job resume")
        franky_img, proxy_img = _ensure_runtime(cfg)
        verbose = verbose or bool(os.environ.get(FRANKY_VERBOSE_VAR))
        progress = None if (quiet and not verbose) else _make_progress(cfg.engine, verbose)

        # Idempotency guard (like build): resuming must not open a SECOND PR for the same branch.
        if not force:
            existing = find_open_pr(spec.repo, branch, os.environ)
            if existing:
                result = build_result(
                    status="already_open",
                    pr_url=existing,
                    reason="a Franky PR is already open for this task",
                    exit_code=EXIT_SUCCESS,
                    usage=Usage(),
                    duration=0.0,
                    log_path="",
                    engine=cfg.engine.name,
                    repo=spec.repo,
                    branch=branch,
                    resumed_from=job_id,
                )
                _emit_result(
                    result, as_json, secrets, pr_url=existing, status="already_open", quiet=quiet
                )
                ctx.exit(EXIT_SUCCESS)

        # After the idempotency short-circuit: an already-open run makes no GitHub or token call.
        _enable_atlassian(cfg, repo, secrets, prose=not (quiet or as_json))

        # V2 gate: a `--thread` run's record carries its session id. Without one this is V1,
        # byte-identical to before. A native engine gets a session either way (resumed in V2, a
        # new id in V1) so a PR this run opens can still be bound.
        threaded = bool(record.get("threaded") or record.get("session_id"))
        session_tar, fallback = (None, "")
        session_id = None
        if threaded:
            session_tar, fallback = _resume_session(record, job_id, cfg, secrets)
            if session_tar:
                session_id = record["session_id"]
            elif cfg.engine.session_dir:
                session_id = str(uuid.uuid4())
            if fallback and not quiet:
                _note(
                    f"franky: resuming {job_id} without its engine session "
                    f"(reason={fallback}) - workspace-only (V1) resume"
                )

        # The team setup and operator profile load as in `build`; the repository setup is read at
        # the original run's pinned base commit (a fresh default-branch head for an old record).
        resume_base = record.get("base_sha")
        bundle, setup_block, _ro = _load_profile_bundle(
            None,
            dict(os.environ),
            secrets,
            cfg,
            lambda: (
                repo,
                resume_base
                if baseref.is_valid_sha(resume_base) and _FULL_SHA_RE.match(resume_base)
                else baseref.resolve_base_sha(repo, os.environ),
            ),
        )

        new_id = jobs.new_job_id()
        _record_run_start(
            new_id,
            command="resume",
            cfg=cfg,
            repo=spec.repo,
            summary=f"resume of {job_id}",
            branch=branch,
            source=source,
            task_full=text,
            base_sha=record.get("base_sha"),
            resumed_from=job_id,
            session_id=session_id,
            threaded=threaded,
            env=os.environ,
        )
        _announce_start(new_id, "resume", as_json, quiet, f" (resume of {job_id})")

        # Populated (best-effort) by run_in_container just before container teardown (issue #69).
        diagnostics: dict = {}
        # A timed-out resume is itself resumable (issue #71) - same snapshot-on-timeout sink.
        snapshot_sink: dict = {"dest": str(snapshot.snapshot_path_for(new_id, os.environ))}
        run_kwargs = (
            _session_capture(cfg, session_id, resume=session_tar is not None, env=os.environ)
            if session_id
            else {}
        )
        if session_tar:
            run_kwargs["session_tar"] = session_tar

        def launch(kwargs):
            return _run_pass(
                cfg,
                build_resume_prompt(spec, branch=branch, operator_setup=setup_block),
                franky_img,
                proxy_img,
                bundle,
                progress=progress,
                timeout=max_duration,
                run_id=new_id,
                diagnostics_sink=diagnostics,
                snapshot_sink=snapshot_sink,
                resume_workspace=str(snap),
                **kwargs,
            )

        try:
            code, output, duration = launch(run_kwargs)
        finally:
            if session_tar:
                Path(session_tar).unlink(missing_ok=True)
        # The engine refused the restored session at startup (nothing ran, nothing pushed):
        # exactly one V1 retry in a new container, /work restored again, a new session id
        # recorded BEFORE launch. Any other failure is a write pass and never re-runs.
        if session_tar and code not in (0, CONTAINER_TIMEOUT_CODE) and _startup_rejected(output):
            failed_log = _write_log(
                output, secrets, run_id=f"{new_id}-resume-failed", env=os.environ
            )
            if not quiet:
                click.echo(
                    f"franky: resumed engine session was refused (log: {failed_log}) - "
                    "retrying once as a workspace-only (V1) resume",
                    err=True,
                )
            snapshot._rmtree(Path(run_kwargs["session_sink"]["dest"]))
            session_tar, fallback, session_id = None, "resume_failed", str(uuid.uuid4())
            jobs.update_record(new_id, {"session_id": session_id}, os.environ)
            run_kwargs = _session_capture(cfg, session_id, resume=False, env=os.environ)
            code, output, retry_duration = launch(run_kwargs)
            duration += retry_duration

        usage = _parse_usage_safe(output)
        econ = _economics_line(usage, duration, secrets)
        if not as_json:
            click.echo(econ, err=True)
        log_path = _write_log(output, secrets, footer=econ, run_id=new_id, env=os.environ)

        # Classify (reusing build statuses). Timeout first (124 is nonzero); then nonzero as
        # agent_error - note the entrypoint's exit 75 on a FAILED restore surfaces here as
        # agent_error, which is correct; then parse the PR URL.
        pr_url = None
        if code == CONTAINER_TIMEOUT_CODE:
            status, reason, exit_code = "timeout", "exceeded max-duration", EXIT_TIMEOUT
        elif code != 0:
            status, reason, exit_code = "agent_error", f"agent exited {code}", EXIT_AGENT
        else:
            pr_url = cfg.engine.parse_pr_url(output, repo=spec.repo)
            if pr_url:
                status, reason, exit_code = "pr_opened", "PR opened", EXIT_SUCCESS
            else:
                status, reason, exit_code = "no_pr", "agent produced no PR URL", EXIT_AGENT

        _record_run_end(
            new_id,
            status=status,
            pr_url=pr_url,
            usage=usage,
            duration=duration,
            exit_code=exit_code,
            log_path=log_path,
            diagnostics=diagnostics,
            snapshot_path=snapshot_sink.get("snapshot_path"),
            env=os.environ,
        )
        thread_result = handoff = None
        if threaded:
            thread_result, handoff = _settle_author_session(
                cfg,
                job_id=new_id,
                repo=spec.repo,
                branch=branch,
                session_id=session_id,
                sink=run_kwargs.get("session_sink"),
                code=code,
                pr_url=pr_url,
                status=status,
                secrets=secrets,
                env=os.environ,
            )
            thread_result["session"] = "resumed" if session_tar else "fresh"
            thread_result["session_reason"] = fallback or thread_result["session_reason"]

        result = build_result(
            status=status,
            pr_url=pr_url,
            reason=reason,
            exit_code=exit_code,
            usage=usage,
            duration=duration,
            log_path=str(log_path),
            engine=cfg.engine.name,
            repo=spec.repo,
            branch=branch,
            job_id=new_id,
            resumed_from=job_id,
            thread=thread_result,
            handoff=handoff,
        )
        # Non-JSON output mirrors build's discipline: a real PR URL on stdout, a "no PR URL" note
        # for a clean pass that produced none, and NOTHING extra for timeout/agent_error.
        if as_json:
            click.echo(redact(json.dumps(result), secrets))
        elif status in ("pr_opened", "already_open") and pr_url:
            click.echo(pr_url)
        elif status == "no_pr":
            click.echo(
                f"franky: no PR URL found in agent output - see the redacted log ({log_path})",
                err=True,
            )
        ctx.exit(exit_code)
    except FrankyError as exc:
        _emit_error(exc, as_json, secrets)
        ctx.exit(exc.code)


# Cap on a single stored steer-note message. A correction is short operator prose; truncating
# keeps one runaway paste from bloating the record file.
_STEER_NOTE_MSG_MAX = 500


def _append_steer_note(job_id: str, record: dict, safe_msg: str, *, delivered: bool) -> None:
    """Best-effort audit-trail append for `job attach` (issue #72).

    NOT concurrency-safe by design: the notes list is built from the STALE in-memory `record`
    snapshot job_attach captured before delivery, not re-read at append time, so two near-
    concurrent `job attach` calls on the same run can lose a note. That is an accepted trade-off
    for a single-operator CLI whose steer_notes are an informational audit trail, not a
    transactional log. Truncates each message to `_STEER_NOTE_MSG_MAX` and caps the list to the
    last `_STEER_NOTES_MAX` entries so the record file stays bounded. A registry hiccup here must
    never turn a delivered correction into a reported failure - wrap and swallow.
    """
    try:
        notes = list(record.get("steer_notes") or [])
        notes.append({"message": safe_msg[:_STEER_NOTE_MSG_MAX], "delivered": delivered})
        notes = notes[-_STEER_NOTES_MAX:]
        jobs.update_record(job_id, {"steer_notes": notes}, os.environ)
    except Exception:
        pass


@job_group.command("attach")
@click.argument("job_id")
@click.option(
    "-m",
    "--message",
    "message",
    default=None,
    help="The correction to inject (one-shot, unattended-safe). Omit for an interactive "
    "one-line prompt (TTY only).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit a JSON ack object.")
@click.pass_context
def job_attach(ctx: click.Context, job_id: str, message: str | None, as_json: bool) -> None:
    """Inject a mid-run correction into a running Franky job.

    Delivers a one-shot correction to a job that is still running, so you can redirect an agent
    that has gone off course without killing and restarting it. This is a best-effort,
    PROMPT-LEVEL channel: delivery into the container is guaranteed, but whether the agent
    actually incorporates the correction depends on it re-reading the message at its next major
    step - it may not react instantly. Only build/replay/resume/iterate runs can be steered.

    `-m` is the unattended-safe path (never hangs). Omit it for a single interactive prompt -
    but ONLY when stdin is a TTY; in a non-TTY it fails fast (exit 2) rather than hang.

    NOTE: never pass a secret via `-m` - chat history, shell history, and process argv are all
    unsafe places for a credential. The message IS redacted for any Franky-known secret value
    before it is delivered or recorded, but that is a safety net, not a reason to rely on it.

    Live output streaming (watching the run react in real time) is NOT part of this v1 - only
    one-shot injection is supported; see `franky job status`/`job logs` to check in afterward.
    """
    try:
        record = _require_record(job_id)

        # Steerability gate FIRST so the clearest error wins: only build-shaped runs carry the
        # steer convention in their prompt (see _STEERABLE_COMMANDS), so a diagnose/plan run never
        # polls the mailbox and attaching to it would report a misleading "delivered" success.
        command = record.get("command")
        if command not in _STEERABLE_COMMANDS:
            raise FrankyError(
                f"cannot steer a {command!r} run - only build/replay/resume/iterate runs poll "
                "for corrections",
                code=EXIT_USAGE,
                kind="not_steerable",
                hint="see `franky jobs`",
            )

        # Resolve the engine from the RECORD, not a fresh load_config - attach invokes no engine
        # and needs no creds, so it must work even if the operator's current env lacks them.
        engine_name = record.get("engine")
        engine_cls = ENGINES.get(engine_name)
        if engine_cls is None:
            raise FrankyError(
                f"unknown engine {engine_name!r} on this run - cannot steer",
                code=EXIT_USAGE,
                kind="unknown_engine",
                hint="see `franky jobs`",
            )
        engine = engine_cls()
        if not engine.supports_steering:
            raise FrankyError(
                f"engine {engine_name!r} does not support live steering",
                code=EXIT_USAGE,
                kind="steering_unsupported",
            )

        if not _run_alive(record):
            raise FrankyError(
                f"run {job_id} is not running - nothing to steer",
                code=EXIT_USAGE,
                kind="run_not_alive",
                hint="see `franky job status`",
            )

        if message is None:
            if _stdin_is_interactive():
                message = click.prompt("correction", err=True)
            else:
                raise FrankyError(
                    'attach needs a correction - pass -m "..." (stdin is not a TTY for an '
                    "interactive prompt)",
                    code=EXIT_USAGE,
                    kind="interactive_input_required",
                    hint="pass -m",
                )
        if not message.strip():
            raise FrankyError(
                "the correction is empty - nothing to inject",
                code=EXIT_USAGE,
                kind="empty_message",
                hint="pass a non-empty -m",
            )

        # Merge the user config file into env (setdefault, so process env still wins) BEFORE
        # building the secret list: an operator may keep creds only in ~/.franky/config, not env,
        # and a mistakenly-pasted secret must be redacted regardless of where the cred lives.
        try:
            load_config_file(os.environ)
        except FrankyError:
            raise
        except ValueError as exc:
            raise ConfigError(f"config file error: {exc}") from exc

        # Defense-in-depth: an operator could paste a secret into the correction by mistake. This
        # scrubs any known Franky secret VALUE, but is a safety net, not a reason to rely on it -
        # the docstring/README warn against passing one via -m in the first place.
        env_secrets = [os.environ[k] for k in SECRET_KEYS if os.environ.get(k)]
        safe_msg = redact(message, env_secrets)
        # Frame the delivered payload with a banner so the agent can tell an operator correction
        # apart from its own scratch content. The audit note stores the bare safe_msg, not this.
        framed = f"\n----- operator correction -----\n{safe_msg}\n"

        if record.get("runtime") == "host":
            delivered = hostrun.deliver_steer(record, framed)
        else:
            delivered = deliver_steer(record.get("container", ""), framed)
        if not delivered:
            # Best-effort audit even on a failed delivery - a post-hoc look at `job status`
            # should show the attempt, not silently drop it.
            _append_steer_note(job_id, record, safe_msg, delivered=False)
            if not _run_alive(record):
                # The run finished in the gap between our alive check and the exec - report the
                # race as run_not_alive rather than a confusing delivery failure.
                raise FrankyError(
                    f"run {job_id} is not running - nothing to steer",
                    code=EXIT_USAGE,
                    kind="run_not_alive",
                    hint="see `franky job status`",
                )
            raise FrankyError(
                "failed to deliver the correction to the running container",
                code=EXIT_USAGE,
                kind="steer_delivery_failed",
            )

        _append_steer_note(job_id, record, safe_msg, delivered=True)

        if as_json:
            click.echo(
                redact(
                    json.dumps(
                        {
                            "job_id": job_id,
                            "delivered": True,
                            "engine": engine_name,
                            "kind": "steered",
                        }
                    ),
                    env_secrets,
                )
            )
        else:
            click.echo(
                f"franky: correction delivered to job {job_id} - the agent will pick it up at "
                "its next step",
                err=False,
            )
        ctx.exit(EXIT_SUCCESS)
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


# ---------------------------------------------------------------------------
# `franky auth` subgroup
# ---------------------------------------------------------------------------


def _codex_auth_image() -> str:
    image = resolve_image(dict(os.environ), engine="codex")
    ok, reason = ensure_image_available(image)
    if not ok:
        raise click.ClickException(f"Codex auth image unavailable ({reason})")
    return image


def _codex_auth_marker_enabled() -> bool:
    env_value = os.environ.get(CODEX_SUBSCRIPTION_VAR)
    if env_value is not None:
        return env_value == "1"
    path = config_file_path(dict(os.environ))
    try:
        return read_config_file(path).get(CODEX_SUBSCRIPTION_VAR) == "1"
    except ValueError as exc:
        raise click.ClickException(f"config file error: {exc}") from exc


def _clear_codex_auth_marker() -> None:
    path = config_file_path(dict(os.environ))
    try:
        unset_value(path, CODEX_SUBSCRIPTION_VAR)
    except ValueError as exc:
        raise click.ClickException(f"could not update config: {exc}") from exc


@main.group("threads")
def threads_group() -> None:
    """List, prune, and purge stored threads (`review-pr --thread`, `build --thread`,
    `iterate --thread`)."""


def _parse_amount(text: str, units: dict[str, int], flag: str) -> int:
    """Parse `<N><unit>` (e.g. 30d, 2G) into N * units[unit]; the empty unit is the base."""
    match = re.fullmatch(r"(\d+)([A-Za-z]?)", (text or "").strip())
    if not match or match[2].lower() not in units:
        raise FrankyError(
            f"{flag} {text!r} is not valid (expected e.g. {'30d' if 'd' in units else '2G'})",
            code=EXIT_USAGE,
            kind="usage_error",
        )
    return int(match[1]) * units[match[2].lower()]


@threads_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit the thread records as a JSON array.")
def threads_list(as_json: bool) -> None:
    """List stored threads with their pinned engine, last head, and session size."""
    records = threads.list_threads()
    if as_json:
        click.echo(json.dumps(records))
        return
    for record in records:
        click.echo(
            f"{record['thread']}  {record.get('engine')}  "
            f"session={'ok' if record.get('session_ok') else 'none'}  "
            f"last_sha={(record.get('last_sha') or '-')[:12]}  "
            f"updated={record.get('updated_at')}  bytes={record['session_bytes']}"
        )


@threads_group.command("prune")
@click.option(
    "--closed",
    is_flag=True,
    help="Also purge threads whose PR is merged or closed (read-only GitHub query).",
)
@click.option(
    "--older-than",
    "older_than",
    default="30d",
    show_default=True,
    help="Purge threads with no successful review for this many days.",
)
@click.option(
    "--max-bytes",
    "max_bytes",
    default="2G",
    show_default=True,
    help="Drop stored sessions, oldest first, while their total exceeds this (K, M, G).",
)
@click.option(
    "--repo",
    "repo",
    default=None,
    help="Consider only this owner/repo's threads in every pass; skips the disk cap.",
)
@click.option("--json", "as_json", is_flag=True, help="Emit the prune result as a JSON object.")
@click.pass_context
def threads_prune(
    ctx: click.Context,
    closed: bool,
    older_than: str,
    max_bytes: str,
    repo: str | None,
    as_json: bool,
) -> None:
    """Bound the thread store: orphans, closed PRs (--closed), idle threads, then the disk cap.

    A thread held by a running review or author run is skipped. The disk cap deletes session
    files only and keeps each record and handoff. Each deletion prints one stderr line, never
    content.

    --repo limits every pass to one repository, so a token scoped to that repository covers
    --closed. The disk cap is global, so it is skipped with --repo (`disk_skipped` in --json).
    """
    try:
        days = _parse_amount(older_than, {"": 1, "d": 1}, "--older-than")
        cap = _parse_amount(
            max_bytes, {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}, "--max-bytes"
        )
        if repo is not None:
            try:
                threads.thread_id(repo, 1, threads.ROLES[0])
            except ValueError as exc:
                raise FrankyError(str(exc), code=EXIT_USAGE, kind="usage_error") from exc
        if closed:
            # Same token source as review publishing: the host GH_TOKEN after the config merge.
            try:
                load_config_file(os.environ)
            except FrankyError:
                raise
            except ValueError as exc:
                raise ConfigError(f"config file error: {exc}") from exc
            if not os.environ.get(GH_TOKEN_VAR):
                click.echo(
                    "franky: threads prune: GH_TOKEN is not set - skipping the --closed pass",
                    err=True,
                )
                closed = False
        result = threads.prune(
            closed=closed,
            older_than_days=days,
            max_bytes=cap,
            repo=repo,
            warn=lambda message: click.echo(message, err=True),
        )
        for entry in result["purged"]:
            click.echo(
                f"franky: threads prune: purged {entry['thread']} reason={entry['reason']} "
                f"bytes={entry['bytes']}",
                err=True,
            )
        if as_json:
            click.echo(json.dumps(result))
        else:
            skipped = " (disk cap skipped: --repo)" if result["disk_skipped"] else ""
            click.echo(
                f"franky: threads prune: kept {result['kept']} thread(s), "
                f"{result['bytes']} session bytes{skipped}",
                err=True,
            )
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


@threads_group.command("purge")
@click.argument("ref", required=False)
@click.option(
    "--role",
    type=click.Choice(threads.ROLES),
    default=None,
    help="Purge only this role's thread (default: both).",
)
@click.option("--all", "purge_all", is_flag=True, help="Purge every stored thread.")
@click.option("--json", "as_json", is_flag=True, help="Emit the purge result as a JSON object.")
@click.pass_context
def threads_purge(
    ctx: click.Context, ref: str | None, role: str | None, purge_all: bool, as_json: bool
) -> None:
    """Delete the stored threads of one PR (OWNER/REPO#N) or, with --all, every thread.

    Example:
      franky threads purge you/repo#42
    """
    try:
        if bool(ref) == purge_all or (purge_all and role):
            raise FrankyError(
                "pass exactly one of OWNER/REPO#N or --all (--role needs OWNER/REPO#N)",
                code=EXIT_USAGE,
                kind="usage_error",
            )
        try:
            result = threads.purge(ref=ref, role=role)
        except FrankyError:
            raise
        except ValueError as exc:
            raise FrankyError(str(exc), code=EXIT_USAGE, kind="usage_error") from exc
        for entry in result["purged"]:
            click.echo(
                f"franky: threads purge: purged {entry['thread']} bytes={entry['bytes']}",
                err=True,
            )
        for tid in result["busy"]:
            click.echo(f"franky: threads purge: skipped {tid} (busy)", err=True)
        if as_json:
            click.echo(json.dumps(result))
    except FrankyError as exc:
        _emit_error(exc, as_json, [])
        ctx.exit(exc.code)


@main.group("connect")
def connect_group() -> None:
    """Connect Franky to external services."""


@connect_group.command("jira")
@click.option(
    "--no-browser",
    is_flag=True,
    help="Print the login URL and take the pasted redirect URL (headless host).",
)
@click.option("--status", "show_status", is_flag=True, help="Show the connection, no network.")
@click.option("--disconnect", "do_disconnect", is_flag=True, help="Revoke and delete the login.")
@click.pass_context
def connect_jira(ctx: click.Context, no_browser: bool, show_status: bool, do_disconnect: bool):
    """Give tasks on private repos read-only JIRA and Confluence tools (browser login).

    No Atlassian admin step: a PKCE OAuth login that requests read scopes only (write tools are denied
    in the engine config; `--status` shows what Atlassian granted). The login stays in
    ~/.franky/atlassian-jira.json (0600) on this host; only a short-lived access token ever
    enters a task container.
    """
    try:
        if show_status:
            click.echo(atlassian.status(os.environ))
        elif do_disconnect:
            gone = atlassian.disconnect(os.environ)
            click.echo("Atlassian disconnected." if gone else "Atlassian was not connected.")
        else:
            atlassian.connect(os.environ, no_browser=no_browser)
            click.echo("Atlassian connected. " + atlassian.status(os.environ))
    except FrankyError as exc:
        _emit_error(exc, False, [])
        ctx.exit(exc.code)


@main.group("auth")
def auth_group() -> None:
    """Manage persistent engine subscription authentication."""


def _auth_runtime() -> str:
    """The runtime `auth` commands act on. Container mode never loads or validates the config:
    only a FRANKY_RUNTIME value (process environment, else that one key of the config file) is
    looked at, and only a set value is validated."""
    value = os.environ.get(RUNTIME_VAR)
    if value is None:
        try:
            value = read_config_file(config_file_path(dict(os.environ))).get(RUNTIME_VAR)
        except ValueError:
            value = None
    if not value:
        return "container"
    try:
        return resolve_runtime({RUNTIME_VAR: value})
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def _resolve_codex_auth_volume() -> str:
    """Resolve FRANKY_CODEX_AUTH_VOLUME from the same env the run paths use (process env,
    then the config file) so `auth login/status/logout` honour a config-file override the
    same way the container mount does."""
    try:
        env = dict(os.environ)
        load_config_file(env)
        return codex_auth_volume(env)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _claude_auth_login() -> None:
    # A hidden prompt would block forever with no TTY - fail fast instead (never-hang).
    if not _stdin_is_interactive():
        raise click.UsageError(
            "`franky auth login claude` needs a terminal for the token prompt. "
            f"Pipe the token in with `franky config set {CLAUDE_TOKEN_VAR} --stdin` instead."
        )
    if shutil.which("claude"):
        subprocess.run(["claude", "setup-token"], check=False)
    else:
        click.echo("Run `claude setup-token` where Claude Code is installed, then paste the token.")
    token = click.prompt(CLAUDE_TOKEN_VAR, hide_input=True).strip()
    if not token:
        raise click.ClickException(f"no {CLAUDE_TOKEN_VAR} entered")
    try:
        set_value(config_file_path(dict(os.environ)), CLAUDE_TOKEN_VAR, token)
    except ValueError as exc:
        raise click.ClickException(f"could not update config: {exc}") from exc
    click.echo("Claude subscription token saved.")


def _claude_token_set() -> bool:
    """The token from the same env a run uses: process env first, then the config file."""
    env = dict(os.environ)
    try:
        load_config_file(env)
    except ValueError as exc:
        raise click.ClickException(f"config file error: {exc}") from exc
    return bool(env.get(CLAUDE_TOKEN_VAR, "").strip())


@auth_group.command("login")
@click.argument("engine", type=click.Choice(["claude", "codex"]))
def auth_login(engine: str) -> None:
    """Log in once: codex from a browserless container, claude by saving a setup token."""
    if engine == "claude":
        _claude_auth_login()
        return
    host = _auth_runtime() == "host"
    if host:
        _clear_codex_auth_marker()
        ok = hostrun.codex_auth_login()
    else:
        image = _codex_auth_image()
        auth_volume = _resolve_codex_auth_volume()
        _clear_codex_auth_marker()
        ok = codex_auth_login(image, auth_volume=auth_volume)
    if not ok:
        raise click.ClickException("Codex subscription login failed")
    path = config_file_path(dict(os.environ))
    try:
        set_value(path, CODEX_SUBSCRIPTION_VAR, "1")
    except ValueError as exc:
        raise click.ClickException(f"login succeeded but config update failed: {exc}") from exc
    click.echo("Codex subscription login ready.")


@auth_group.command("status")
@click.argument("engine", type=click.Choice(["claude", "codex"]))
def auth_status(engine: str) -> None:
    """Check that the engine's subscription credential is present."""
    if engine == "claude":
        if not _claude_token_set():
            raise click.ClickException(
                f"{CLAUDE_TOKEN_VAR} is not set - run `franky auth login claude`"
            )
        click.echo("Claude subscription token is set.")
        return
    if not _codex_auth_marker_enabled():
        raise click.ClickException("Codex subscription login is not enabled")
    if _auth_runtime() == "host":
        ready = hostrun.codex_auth_ready()
    else:
        auth_volume = _resolve_codex_auth_volume()
        ready = codex_auth_status(_codex_auth_image(), auth_volume=auth_volume)
    if not ready:
        raise click.ClickException("Codex subscription login is not ready")
    click.echo("Codex subscription login is ready.")


@auth_group.command("logout")
@click.argument("engine", type=click.Choice(["claude", "codex"]))
def auth_logout(engine: str) -> None:
    """Remove the engine's stored subscription credential."""
    if engine == "claude":
        try:
            unset_value(config_file_path(dict(os.environ)), CLAUDE_TOKEN_VAR)
        except ValueError as exc:
            raise click.ClickException(f"could not update config: {exc}") from exc
        click.echo("Claude subscription token removed from the config file.")
        if os.environ.get(CLAUDE_TOKEN_VAR):
            click.echo(f"{CLAUDE_TOKEN_VAR} is still exported in this shell.", err=True)
        return
    if _auth_runtime() == "host":
        _clear_codex_auth_marker()
        removed = hostrun.codex_auth_logout()
    else:
        auth_volume = _resolve_codex_auth_volume()
        _clear_codex_auth_marker()
        removed = codex_auth_logout(auth_volume=auth_volume)
    if not removed:
        raise click.ClickException(
            "Codex subscription disabled, but the credential volume could not be removed"
        )
    click.echo("Codex subscription login removed.")


# ---------------------------------------------------------------------------
# `franky config` subgroup
# ---------------------------------------------------------------------------
# WHY a separate group (not just more top-level commands):
#   - Groups in Click produce a clean `franky config --help` with the sub-commands
#     listed, and `franky --help` shows the group as a single line.
#   - Config subcommands MUST be usable even when the config file is malformed
#     (the user needs `config set` to fix it).  Loading the file in the group
#     callback would block that - so we do NOT call load_config_file here.
#   - Config commands write nothing to tasks/*.log (they are not build passes).


@main.group("config")
def config_group() -> None:
    """Read and write the Franky user config file (~/.franky/config)."""


@config_group.command("path")
def config_path() -> None:
    """Print the path of the config file (whether or not it exists)."""
    click.echo(config_file_path(dict(os.environ)))


@config_group.command("list")
@click.option(
    "--reveal",
    is_flag=True,
    default=False,
    help="Show secret values in plain text instead of masking them.",
)
def config_list(reveal: bool) -> None:
    """List all keys in the config file.  Secrets are masked unless --reveal is given."""
    path = config_file_path(dict(os.environ))
    if not path.exists():
        click.echo(f"config file not found: {path}", err=True)
        return
    try:
        data = read_config_file(path)
    except ValueError as exc:
        raise click.ClickException(f"config file error: {exc}") from exc
    if not data:
        click.echo("(config file is empty)")
        return
    for key in sorted(data):
        value = data[key]
        display = value if reveal else mask_value(key, value)
        if key == TASK_SECRET_VARS_VAR:
            try:
                parse_task_secret_names(value)
            except ConfigError:
                display = REDACT_TOKEN
        click.echo(f"{key} = {display}")


_STDIN_SECRET_MAX = 64 * 1024


def _read_secret_from_stdin(key: str, value: str | None) -> str:
    """Validate and read `config set --stdin`. Errors never include the value."""
    if key not in SECRET_KEYS:
        raise click.UsageError(f"--stdin is only for secret keys; {key} is not one")
    if value is not None:
        raise click.UsageError("--stdin cannot be combined with a positional VALUE")
    if _stdin_is_interactive():
        raise click.UsageError(
            f"--stdin reads a piped value, but stdin is a TTY. Run `franky config set {key}` "
            "for the hidden prompt, or pipe the value in."
        )
    # Bytes, not the text stream: universal newlines would hide a CR, and a strict decode
    # error must not surface as a traceback that quotes the offending byte.
    data = sys.stdin.buffer.read(_STDIN_SECRET_MAX + 1)
    if len(data) > _STDIN_SECRET_MAX:
        raise click.UsageError(f"stdin value for {key} is longer than {_STDIN_SECRET_MAX} bytes")
    try:
        raw = data.decode("ascii")
    except UnicodeDecodeError:
        raise click.UsageError(f"stdin value for {key} must be ASCII") from None
    raw = raw.rstrip("\r\n")
    if not raw:
        raise click.UsageError(f"stdin value for {key} is empty")
    if "\n" in raw or "\r" in raw:
        raise click.UsageError(f"stdin for {key} must be exactly one line")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise click.UsageError(f"stdin value for {key} contains a control character")
    return raw


@config_group.command("set")
@click.argument("key")
@click.argument("value", required=False, default=None)
@click.option(
    "--stdin",
    "from_stdin",
    is_flag=True,
    help="Read a secret value from piped stdin (secret keys only; never a TTY).",
)
def config_set(key: str, value: str | None, from_stdin: bool) -> None:
    """Set a config key.

    Secrets (GH_TOKEN, API keys, etc.) must be entered at the prompt, or piped
    in with --stdin; passing them as a positional VALUE leaks into shell history.
    """
    if key not in SETTABLE_KEYS:
        sorted_keys = ", ".join(sorted(SETTABLE_KEYS))
        raise click.ClickException(f"unknown config key {key!r}. Valid keys: {sorted_keys}")

    if from_stdin:
        value = _read_secret_from_stdin(key, value)
    elif key in SECRET_KEYS:
        if value is not None:
            # Refuse early: a secret value on argv is visible in `ps` and shell history.
            raise click.ClickException(
                f"{key} is a secret; run `franky config set {key}` and enter it at "
                "the prompt - a value on the command line leaks into shell history"
            )
        # A hidden prompt would block forever with no TTY - fail fast instead (never-hang).
        if not _stdin_is_interactive():
            raise click.UsageError(
                f"{key} is a secret and needs an interactive prompt, but stdin is not a TTY. "
                f"Run `franky config set {key}` in a terminal, pipe it in with "
                f"`franky config set {key} --stdin`, or edit the config file directly."
            )
        # Hidden prompt - value never echoed to the terminal.
        value = click.prompt(key, hide_input=True)
    else:
        if value is None:
            if not _stdin_is_interactive():
                raise click.UsageError(
                    f"no value given for {key} and stdin is not a TTY. "
                    f"Pass it as `franky config set {key} <value>` or run in a terminal."
                )
            value = click.prompt(key, hide_input=key == TASK_SECRET_VARS_VAR)

    path = config_file_path(dict(os.environ))
    try:
        if key == TASK_SECRET_VARS_VAR:
            parse_task_secret_names(value)
        set_value(path, key, value)
    except ValueError as exc:
        raise click.ClickException(f"could not write config: {exc}") from exc
    click.echo(f"wrote {key} to {path}", err=True)


@config_group.command("init")
def config_init() -> None:
    """Interactive wizard to create or update the config file.

    Walks through engine selection, repo allowlist, GitHub token,
    engine creds, and optional JIRA settings.
    """
    # The wizard is entirely interactive prompts; with no TTY it would block forever, so
    # fail fast (never-hang) before printing anything.
    if not _stdin_is_interactive():
        raise click.UsageError(
            "config init is interactive; with no TTY use `franky config set <KEY> <VALUE>` "
            "or edit the config file directly."
        )
    path = config_file_path(dict(os.environ))
    click.echo(f"franky config init - writing to {path}")
    click.echo(
        "Press Enter to skip optional fields. "
        "Existing values are overwritten only for keys you fill in."
    )
    click.echo()

    data: dict[str, str] = {}

    # Engine selection
    engine_choice = click.prompt(
        "Engine",
        type=click.Choice(sorted(ENGINES)),
        default="pi",
        show_default=True,
    )
    data["FRANKY_ENGINE"] = engine_choice

    # Repo allowlist - required for build to work
    click.echo()
    click.echo("FRANKY_ALLOWED_REPOS: comma-separated owner/repo entries Franky may act on.")
    click.echo("  Examples: my-org/my-repo  OR  my-org/*  (whole org)  OR  * (all repos).")
    click.echo("  WARNING: '*' trusts every repo the GH_TOKEN can reach - its FULL scope.")
    repos = click.prompt(
        "FRANKY_ALLOWED_REPOS (e.g. my-org/* ; leave empty to skip)", default="", show_default=False
    ).strip()
    if repos:
        data["FRANKY_ALLOWED_REPOS"] = repos

    # GitHub token
    click.echo()
    gh = click.prompt("GH_TOKEN", hide_input=True).strip()
    if gh:
        data["GH_TOKEN"] = gh

    # Engine-specific creds
    click.echo()
    if engine_choice == "pi":
        click.echo("pi engine: set one provider key (BYOK). Common choices:")
        click.echo("  OPENROUTER_API_KEY, ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY")
        provider_choice = click.prompt(
            "Provider key name",
            type=click.Choice(list(PI_PROVIDER_VARS)),
            default="OPENROUTER_API_KEY",
            show_default=True,
        )
        provider_val = click.prompt(f"{provider_choice}", hide_input=True).strip()
        if provider_val:
            data[provider_choice] = provider_val
    elif engine_choice == "claude":
        val = click.prompt("CLAUDE_CODE_OAUTH_TOKEN", hide_input=True).strip()
        if val:
            data["CLAUDE_CODE_OAUTH_TOKEN"] = val
    elif engine_choice == "codex":
        click.echo("Leave CODEX_API_KEY empty to use `franky auth login codex` after init.")
        val = click.prompt("CODEX_API_KEY", hide_input=True, default="").strip()
        if val:
            data["CODEX_API_KEY"] = val
    elif engine_choice == "opencode":
        model = click.prompt("FRANKY_MODEL (provider/model)").strip()
        if model:
            data["FRANKY_MODEL"] = model
        provider = opencode_provider(model)
        if provider:
            credential = provider[0]
            val = click.prompt(credential, hide_input=True).strip()
            if val:
                data[credential] = val

    # Optional JIRA
    click.echo()
    if click.confirm("Configure JIRA (for `franky build jira <KEY>`)?", default=False):
        click.echo("  For read-only JIRA/Confluence tools inside tasks, run: franky connect jira")
        base = click.prompt("JIRA_BASE_URL (e.g. https://your-org.atlassian.net)").strip()
        if base:
            data["JIRA_BASE_URL"] = base
        email = click.prompt("JIRA_EMAIL").strip()
        if email:
            data["JIRA_EMAIL"] = email
        token = click.prompt("JIRA_API_TOKEN", hide_input=True).strip()
        if token:
            data["JIRA_API_TOKEN"] = token

    # Write (non-empty values only)
    data = {k: v for k, v in data.items() if v}
    try:
        # Merge with existing file so we only overwrite keys the user filled in.
        existing: dict[str, str] = {}
        if path.exists():
            try:
                existing = read_config_file(path)
            except ValueError:
                existing = {}
        existing.update(data)
        write_config_file(path, existing)
    except ValueError as exc:
        raise click.ClickException(f"could not write config: {exc}") from exc

    click.echo()
    click.echo(f"wrote config to {path}")

    # Surface the operator-profile feature during onboarding (issue #49). Opt-in, so a
    # plain `config init` is unchanged for users who do not want a profile.
    click.echo()
    if click.confirm("Set up an operator profile now?", default=False):
        _profile_init_wizard(dict(os.environ))


# ---------------------------------------------------------------------------
# `franky profile` subgroup (issue #49)
# ---------------------------------------------------------------------------
# Mirrors the `config` subgroup: thin CLI wrappers over franky/profile.py. Like
# `config`, the group callback does NOT load the profile, so the subcommands stay
# usable even when ~/.franky/profile.toml is malformed (so `profile init` can fix it).


def _profile_init_wizard(env: dict[str, str]) -> None:
    """Interactive wizard: scaffold/merge ~/.franky/profile.toml.

    Shared by `franky profile init` and the `config init` profile prompt. Offers the agentic
    setups it can actually find on this machine (one confirm, no typing), then asks for any
    extra explicit skills / instructions / knowledge globs, then merge-not-clobbers an existing
    file (union per category, existing setup dirs kept unless re-confirmed). Honors
    FRANKY_PROFILE_PATH.
    """
    path = profile_file_path(env)
    click.echo(f"franky profile init - writing to {path}", err=True)
    click.echo(
        "Enter comma-separated paths or globs per category (~ and *, ? globs allowed). "
        "Defaults are globs that may match nothing on your machine - run `franky profile "
        "check` afterwards to see what would actually inject.",
        err=True,
    )

    def _prompt_list(label: str, default: str) -> list[str]:
        raw = click.prompt(label, default=default, show_default=True)
        return [item.strip() for item in raw.split(",") if item.strip()]

    # Whole-setup injection first: it is the high-value, zero-typing path. Only kinds whose
    # default dir actually exists on this machine are offered, so the prompt names real paths
    # instead of asking the operator to recall them.
    detected = {
        kind: manifest.default_root
        for kind, manifest in setups.SETUP_MANIFESTS.items()
        if Path(manifest.default_root).expanduser().is_dir()
    }
    chosen_setups: dict[str, str] = {}
    if detected:
        listed = ", ".join(f"{kind} ({root})" for kind, root in detected.items())
        click.echo(f"Detected agentic setups: {listed}", err=True)
        if click.confirm(
            "Inject these setups (instructions, skills, commands, agent definitions)?",
            default=True,
            err=True,
        ):
            chosen_setups = dict(detected)

    new_table: dict[str, list[str]] = {
        "skills": _prompt_list("Extra skills (beyond the setups above)", ""),
        "instructions": _prompt_list("Extra instructions", ""),
        "knowledge": _prompt_list("Knowledge", ""),
    }

    # Merge with the existing file so we never clobber entries the user already curated.
    # A malformed existing file is treated as empty so the wizard can repair it.
    existing: dict[str, list[str]] = {}
    existing_setups: dict[str, str] = {}
    if path.exists():
        try:
            existing = read_profile_raw(path)
        except ValueError:
            existing = {}
        try:
            existing_setups = read_setups_raw(path)
        except ValueError:
            existing_setups = {}
    merged_setups = {**existing_setups, **chosen_setups}

    merged: dict[str, list[str]] = {}
    for category in PROFILE_CATEGORIES:
        seen: list[str] = []
        for entry in existing.get(category, []) + new_table.get(category, []):
            if entry not in seen:
                seen.append(entry)
        if seen:
            merged[category] = seen

    if not merged and not merged_setups:
        click.echo("franky: no setups or paths entered - nothing written.", err=True)
        return

    try:
        write_profile(path, merged, merged_setups)
    except ValueError as exc:
        raise click.ClickException(f"could not write profile: {exc}") from exc
    click.echo(f"wrote profile to {path}", err=True)


@main.group("profile")
def profile_group() -> None:
    """Set up and inspect the operator profile (~/.franky/profile.toml)."""


@profile_group.command("path")
def profile_path_cmd() -> None:
    """Print the resolved profile path (whether or not it exists)."""
    click.echo(profile_file_path(dict(os.environ)))


@profile_group.command("show")
def profile_show() -> None:
    """Print the profile.toml and the glob-expanded file list it would inject.

    Lenient introspection: a load error (bad TOML / a listed file that does not exist yet)
    is reported as a warning, not a hard failure - use `profile check` for the strict gate.
    """
    path = profile_file_path(dict(os.environ))
    if not path.exists():
        click.echo(f"profile not found: {path}", err=True)
        return

    # The raw TOML is the operator's own declared path list (never file contents), so
    # echoing it cannot leak a fetched secret.
    click.echo(f"# {path}")
    click.echo(path.read_text(encoding="utf-8").rstrip("\n"))

    try:
        spec = load_profile(path)
    except ValueError as exc:
        click.echo(f"\nfranky: could not expand profile: {exc}", err=True)
        return

    click.echo("\nexpanded files:", err=True)
    files = spec.all_files()
    if not files:
        click.echo("  (none)", err=True)
        return
    for category in PROFILE_FILE_CATEGORIES:
        for fp in getattr(spec, category):
            click.echo(f"  [{category}] {fp} ({fp.stat().st_size} bytes)", err=True)
    # Swept setups are summarized, not enumerated: a real sweep is ~100 files, and the point of
    # declaring a directory is not having to read the file list. `profile check` shows the same
    # summary plus what was skipped.
    for kind, scan in spec.setup_scans.items():
        click.echo(
            f"  [setups] {kind}: {scan.root} -> {len(scan.files)} file(s), "
            f"{scan.total_bytes // 1024} KB",
            err=True,
        )
    pr_spec = spec.pr_spec()
    if pr_spec is not None:
        click.echo(f"  [setups] PR-description spec: {pr_spec}", err=True)


def _team_summary(team) -> str:
    """`source@commit, N plugin(s), M skill(s)` from the team MANIFEST.json, or the file count."""
    manifest = setups.read_team_manifest(team.root)
    if manifest is None:
        return f"{team.root} (no MANIFEST.json), {len(team.files)} file(s)"
    commit = str(manifest.get("commit", ""))[:12] or "unknown"
    return (
        f"{manifest['source']}@{commit}, {len(manifest.get('plugins', []))} plugin(s), "
        f"{len(manifest.get('skills', []))} skill(s)"
    )


@profile_group.command("check")
def profile_check() -> None:
    """Dry-run the build's profile gate: expand globs + secret-scan, report what would inject.

    Uses the SAME load_profile + scan_for_secrets path as the real build, so a profile that
    passes here cannot fail the build's fail-closed secret gate. Exit code is a contract:
    a credential hit (or unreadable file) exits nonzero and names the offending file; a clean
    profile exits 0 with the inject manifest. Absent profile -> exit 0 (build treats it as no bundle).
    """
    path = profile_file_path(dict(os.environ))
    if not path.exists():
        click.echo(f"no profile configured at {path} - nothing would be injected", err=True)
        return

    try:
        spec = load_profile(path)
        resolve_mcp_credentials(spec, dict(os.environ))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # Setup summary FIRST: a swept setup can be ~100 files, so per-file lines below would bury
    # the thing the operator actually wants to see (what each declaration expanded to, which PR
    # spec was found, and what was deliberately left out).
    setup_files = set(spec.setup_files)
    for kind, scan in spec.setup_scans.items():
        click.echo(
            f"  setup  {kind}: {scan.root} -> {len(scan.files)} file(s), "
            f"{scan.total_bytes // 1024} KB",
            err=True,
        )
        if scan.skipped_binary:
            click.echo(
                f"           skipped {len(scan.skipped_binary)} non-text file(s) "
                "(unscannable, never injected)",
                err=True,
            )
        for hint in scan.mcp_hints:
            click.echo(
                f"           {hint} declares MCP servers - NOT injected. Enabling MCP stays "
                "explicit (mcp_configs + mcp_credentials + mcp_domains): each server adds an "
                "egress host and forwards a credential.",
                err=True,
            )
    team = spec.team_scan
    if team is not None:
        click.echo(f"  team: {_team_summary(team)}", err=True)
        if team.skipped_policy:
            click.echo(
                f"           skipped {len(team.skipped_policy)} non-document file(s) "
                "(a team setup ships Markdown and plain text only)",
                err=True,
            )
    pr_spec = spec.pr_spec()
    if spec.setup_scans:
        click.echo(
            f"  pr spec: {pr_spec if pr_spec else 'none found - Franky keeps its own PR shape'}",
            err=True,
        )

    results = scan_profile_files(spec)
    if not results:
        # load_profile succeeded but every glob matched nothing (a valid but usually
        # unintended state). Echo the declared patterns so the operator knows what to fix.
        declared = read_profile_raw(path)
        click.echo("profile has no files to inject - declared patterns matched nothing:", err=True)
        for category in PROFILE_FILE_CATEGORIES:
            for pattern in declared.get(category, []):
                click.echo(f"  [{category}] {pattern}", err=True)
        return

    total = 0
    problems: list[str] = []
    for r in results:
        if r.error is not None:
            click.echo(f"  ERROR  {r.path}: {r.error}", err=True)
            problems.append(f"{r.path} (unreadable)")
            continue
        total += r.size
        if r.findings:
            click.echo(f"  SECRET {r.path}: {', '.join(r.findings)}", err=True)
            problems.append(f"{r.path} ({r.findings[0]})")
        elif r.path not in setup_files:
            # Explicitly listed files are named one by one; clean setup-swept files are already
            # accounted for in the per-setup summary above. Problems are ALWAYS named, whichever
            # they came from.
            click.echo(f"  ok     {r.path} ({r.size} bytes)", err=True)

    if problems:
        raise click.ClickException(
            f"profile check failed - {len(problems)} file(s) cannot be injected: "
            + "; ".join(problems)
        )
    click.echo(f"OK: {len(results)} file(s), {total} bytes would be injected", err=True)


@profile_group.command("init")
def profile_init() -> None:
    """Interactive wizard to create or extend ~/.franky/profile.toml (merge-not-clobber)."""
    if not _stdin_is_interactive():
        raise click.UsageError(
            "profile init is interactive; with no TTY edit the profile file directly."
        )
    _profile_init_wizard(dict(os.environ))


if __name__ == "__main__":
    main()
