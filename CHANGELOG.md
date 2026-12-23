# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.19] - 2026-12-23

- Fixed: a busy Docker host no longer stops a healthy task on one failed disk measurement. The run now stops after three failed samples in a row, and a sample over the budget still stops it at once.
- Changed: the Docker security options check at startup waits up to 10 seconds instead of 3. Startup still refuses when it cannot verify them.

## [0.4.18] - 2026-12-23

- Changed: with `--resolve-fixed --reply-prior`, a skill review now reopens a resolved thread the bot started while its finding is still open, and posts one reply on every such thread each round, also when the bot wrote the last comment or the head did not change. The host writes a standard reply when the skill leaves one out. A round that could not answer an open finding (a terminal `done`, or a round that writes nothing on a new head) is refused with `skill_open_unanswered`. The result gains `threads_unresolved`. A host `gh` wrapper must allow the new `UNRESOLVE_MUTATION` shape; one that refuses it gets note `unresolve_failed` and the reply is still posted. See [docs/review.md](docs/review.md#what-the-host-posts).

## [0.4.17] - 2026-12-17

- Added: opt in to forwarding `NODE_AUTH_TOKEN` and `WTM_TOKEN` to Docker reviews with `FRANKY_TASK_SECRET_VARS`.

## [0.4.16] - 2026-12-16

- Fixed: a skill review no longer refuses its whole payload (`skill_payload_shape`) when an inline comment sits on a route folder such as `pages/[id]/new.js`, `app/(group)/page.tsx` or `routes/users.$id.tsx`. A comment path may now hold any character except whitespace, control characters, backtick, `<`, `>`, `\`, `"`, `'`, `&` and a leading `/`.

## [0.4.15] - 2026-12-09

- Fixed: regular Unix-socket Docker connections no longer wait for Docker CLI plugins to read security options. Startup still refuses when it cannot verify the daemon's security options.

## [0.4.14] - 2026-12-03

- Fixed: a skill review round with nothing new to post now resolves its own fixed threads. Resolve and reply needed a review write in the same run, so a quiet round on an approved PR left them open. The bot's own ledger review at the live head now counts as that proof, for a quiet review round and a terminal `done`.
- Changed: the skill prompt asks the agent to read every open review thread end to end before it decides, and names the bot's own open threads whose finding is already cleared, also when a person commented last.
- Fixed: an unbound thread whose clearing resolve failed now resolves in a later round. It matches the one finding ever open on its anchors, across the prior ledgers.
- Added: a skill review may reply once on an open thread someone else started, to answer a question or give code evidence. It never resolves such a thread. At most 5 such replies per round, 800 characters each, and no `@name` pings anyone. A host `gh` wrapper that checks reply targets must allow a top-level review comment by any author on the same PR.

## [0.4.13] - 2026-12-03

- Fixed: a skill review now resolves a fixed thread whose code moved. A thread with no `comment_url` binding matched the prior `loc` only on its current line, which a fix moves away from, so it stayed open on an approved PR. It now matches on its original line too.

## [0.4.12] - 2026-12-01

- Fixed: `review-pr --skill` with `--resolve-fixed` now matches a bot thread to its finding by the finding's `comment_url` in an earlier ledger, so a fixed finding's thread is resolved when its line moved or its comment sits on another file, and a missed resolve is retried in a later round. The host resolves such a pending thread itself after the review write, even when the skill leaves it out. While one waits, a review round that writes nothing is refused with `skill_pending_resolve`, at most once per head; a terminal round is never refused. A ledger update that would erase a binding is posted as a new review. A prior ledger with a duplicate finding id, or an ambiguous binding, never authorizes a resolve or reply. A thread a person commented on last is not pending. With `--reply-prior`, a still-open finding's thread now gets a reply after another bot, such as the PR author's agent, posted last. See [docs/review.md](docs/review.md#what-the-host-posts).

## [0.4.11] - 2026-11-30

- Fixed: `review-pr --skill` now gets the linked JIRA ticket text that the host fetches, fenced as untrusted data, like a normal review. The skill is told to read tickets from that block, because the container has no Jira CLI. The image now also ships `jq`. See [docs/review.md](docs/review.md#skill-mode).
- Fixed: a skill review whose sentinel block holds broken JSON now fails with its own code, `skill_payload_json`, instead of `skill_payload_missing`. The skill prompt also asks the agent to validate and compact the payload with `python3` before it prints the block. See [docs/review.md](docs/review.md#skill-mode).

## [0.4.10] - 2026-11-27

- Fixed: a skill review whose PR changes more than 20 files that match a `.github/human-signoff-content` glob no longer loses its approval with the false reason that a list could not be read. The content check now reads up to 100 matching files; above that the floor has its own reason, `too_many`, and the review says so. See [docs/review.md](docs/review.md).

## [0.4.9] - 2026-11-26

- Fixed: a nested `docker pull` from Docker Hub works again. Hub now serves layer blobs from `docker-images-prod.s3.dualstack.us-east-1.amazonaws.com`, which the egress proxy refused; that one host is now in the default allowlist.

## [0.4.8] - 2026-11-26

- Added: `FRANKY_REVIEW_FOOTER` placeholders `{model}`, `{skill}` and `{version}`, so a review can name the skill, its plugin version and the model that ran. See [docs/review.md](docs/review.md).

## [0.4.7] - 2026-11-25

- Fixed: a skill `ledger_update` whose target is the bot's `DISMISSED` review (an approval that branch protection dismissed after a push, for example a stacked PR whose base moved) is posted as a new review instead of failing `skill_update_target`.
- Fixed: a `review-pr --skill` ledger finding whose `loc` is not `path:line` (for example a PR-description finding) no longer refuses the whole round with `skill_ledger_findings`. The ledger keeps it; only a `path:line` loc anchors a thread resolve.

## [0.4.6] - 2026-11-25

- Fixed: a `review-pr --skill` round no longer drops an earlier open finding. The prompt now names the bot's own earlier round and the findings still open in it, and a clean round refused only for that reason reports `prior_open:1` in `skill_notes`.

## [0.4.5] - 2026-11-24

- Changed: the skill `hold_field` is decided by the current round's ledger only. An earlier held ledger no longer blocks approval, so a PR whose flag a human cleared (the skill then emits an empty list) can be approved. A held review is still never edited.

- Added: `held` (bool) in the review result's `ledger` object.

## [0.4.4] - 2026-11-24

- Added: the skill policy key `hold_field`. A skill round never approves while its ledger, or any earlier bot ledger on the PR, holds a non-empty list under that key, and a held review is never edited by a `ledger_update`.

- Fixed: every command failed at import with a circular-import error when the installed package metadata and the source version differed (a stale editable install after a version bump).

- Task images pin each engine to an exact version (pi 1.6.0, Claude Code 2.1.331, Codex 0.172.0, OpenCode 1.19.6). A new engine version now arrives with a Franky release.

## [0.4.3] - 2026-11-24

- `franky --version` prints the installed version and exits.

## [0.4.2] - 2026-11-23

- Skill reviews now read the final Codex message after oversized command output and generate the review's ledger block on the host.

## [0.4.1] - 2026-11-05

- The image footprint check now names the architecture, the measured size and the budget when an image exceeds its budget.

## [0.4.0] - 2026-11-05

### Added

- `FRANKY_RUNTIME=host` (default `container`) runs the engine on the host, as your user, with no Docker. It is an explicit opt-in and never a fallback, and it runs on macOS only: one outer Seatbelt profile (`(deny default)`) confines both engines and everything they start, and a host that cannot sandbox refuses with exit 3. The profile reads everything except your home directory, the runs root and temp areas, writes only the run's `home`, `work` and `tmp`, allows outbound TCP only, hides other processes' environments, denies the keychain, and allows exec only from read-only system and install roots, never from the run's own directories. Claude runs inside it with no settings sources, hooks off and its own sandbox off; codex runs `--sandbox danger-full-access` because its sandbox cannot nest. Only the claude and codex engines support it. Run directories live in a dedicated `0300` root outside your home directory (`/Users/Shared/franky-host-<uid>`, `FRANKY_HOST_RUNS_DIR`) under random 128-bit names. Child environment built from scratch with git and gh pointed inside the run; same redaction, transcript, progress and watchdog (timeout exits 124; the deadline also bounds the output reader); repository setup before the engine (failure exits 78). A process belongs to a run only on the kernel's sandbox evidence for that run's profile (asked of every process, whatever its start time; an unanswerable one is never clean); one `teardown` (discover, TERM, KILL, repeat until nothing is proven) serves every caller, runs before any directory is removed and holds SIGINT and SIGTERM. A directory is removed and a session captured only after a clean teardown; an uncertain one keeps the run and its record (`host_unverified`, `job kill` reports it). The reaper in `job status` follows the same rule. Reads of everything under `/Users` are denied except the run directory. `build --no-publish` and `job resume` are refused with exit 3. `franky auth login|status|logout codex` use a host store (`codex-auth/`, 0700, beside the config file) in host mode. A run never writes the host Codex login back (a run could forge any claim in it): re-run `franky auth login codex` when the token rotates. `franky version` reports `runtimes`. See [Host runtime](docs/security.md#host-runtime).

## [0.3.32] - 2026-10-27

- `review-pr`: when the live head read fails, the `network_error` message now names the cause, `HTTP <code>`, the exception class or `bad response` (never the exception text), for example `could not read <pr>'s live head commit via the GitHub API (HTTP 502) - refusing`.

## [0.3.31] - 2026-10-27

- `review-pr --skill` now accepts `--allow-approve`. A clean skill round (clean ledger, no inline comment, every prior open finding settled in the new ledger, PR reviews readable) is posted as an `APPROVE` ending with the `bot-review` marker when no human sign-off floor applies, with the legacy reconcile rules (a confirmed refusal posts a `COMMENT`, an unknown outcome is `publish_uncertain` and never reposted). A quiet round approves with a new review instead of the PUT, and an `APPROVED` update target is replaced by a new `COMMENT` review. For such a round the floor is always computed: paths in `.github/human-signoff-paths`, a change to either sign-off file, and the new `.github/human-signoff-content` rules (`<glob> <fixed string>`, read at the PR base and head of each matching file, at most 20 files). A floor keeps the `COMMENT`, adds the "Looks good ... a human must approve it, because ..." paragraph to the body and returns `signoff` (reason `match`, `content`, `list_changed` or `unreadable`) in the result. A PR that changes `.github/human-signoff-content` now also counts as `list_changed` for the legacy `--allow-approve` floor. Under `--allow-approve`, a skill round that writes a review but does not approve first dismisses the bot's own stale APPROVE (`PUT .../reviews/<id>/dismissals`, fixed message, result `dismissed_review_id`; a failure is note `dismiss_failed`); a skill round never approves without a body or update, with an earlier finding dropped by any round, after a possibly written approval that cannot be found (`publish_uncertain`), after the PR base moved, or when a content read is a 404 on a side that must exist.

## [0.3.30] - 2026-10-26

### Added

- `review-pr --skill NAME --skill-policy FILE` runs a team skill as the review method. The container cannot post, so the skill puts its payloads in the sentinel: a `review` payload (ledger, review body and inline comments, thread ids to resolve, replies, an optional ledger update) or a `terminal` payload (`done`, `skip`, `halt`, `author-mode`, `not-reviewable`, which posts nothing and ends `review_complete`). The host validates against the policy file (ledger schema, pinned head, state, exactly one matching ledger block, caps on the final text), posts a `COMMENT` only, neutralizes every `<!--`, and reports a `ledger` object in the result. A new `PUT pulls/<N>/reviews/<id>` shape edits the bot's own ledger review. `--skill` is refused with `--allow-approve`. With `--no-publish` the result carries `review_body`, the final validated text that would be posted, and the `ledger` object. The bot is matched by `user.type` Bot and its full `slug[bot]` login, resolve and reply need a write in the same run and an exact line match to a cleared finding, and the container token must be read-only (caller duty). The container gets `GH_LOGIN` from the policy.
- A `team` setup now also ships `.py`, `.sh` and `.json` files under `skills/<name>/` and `tool/` as inert text (no execute bit, secret-scanned like every setup file). `.mcp.json`, YAML and TOML still never ship.

## [0.3.29] - 2026-10-26

- When the human sign-off floor turns a `review-pr --allow-approve` APPROVE into a COMMENT, the body now says the PR looks good and names the changed file, the matching rule in `.github/human-signoff-paths` and how many more files match. The result JSON gains an optional `signoff` object (`reason`, `path`, `rule`, `more`). The approve decision does not change.
- `review-pr` requests changes only when the same review could approve: with `--allow-approve` and no human sign-off floor. Otherwise an open blocking finding is posted as a `COMMENT`, because a change request stays on the PR until an approval or a human dismissal clears it. Behavior change: without `--allow-approve`, `review-pr` never posts `REQUEST_CHANGES`.

## [0.3.28] - 2026-10-26

- Reviews and planning passes start nested Docker only when needed, with `franky-docker-start` available for Docker-dependent reproduction. Builds keep eager startup. Concurrent startup calls share one bounded launch, and diagnostics report the last startup outcome after a retry.

## [0.3.27] - 2026-10-21

### Changed

- `review-pr --thread` now accepts a risk from a private org member. A GitHub App token shows that person's approval as `CONTRIBUTOR`, so the host reads the person's repository permission and accepts only `admin`, `maintain` or `write`. Before, the finding stayed blocking and the review requested changes again.
- `make release` and `make release-dry` fast-forward clean `main` to `origin/main` before reading release inputs, then default to the next patch version when `VERSION` is omitted.

## [0.3.26] - 2026-10-19

### Added

- `FRANKY_REVIEW_FOOTER` sets the last line of a `review-pr` body. Unset keeps `<sub>Automated review by Franky</sub>`. A value replaces it as is, up to 500 characters; a longer value fails at start with a config error. An empty value posts no footer.

### Changed

- An `APPROVE` review now ends with the marker `<!-- bot-review:ID -->` instead of `<!-- franky-review:ID -->`. The accepted-risk check still ignores approvals that carry either marker.
- Agent prompts and the persona no longer name Franky, so the agent does not copy the name into reviews, commits, or PR text.

## [0.3.25] - 2026-10-13

### Added

- A `team` setup kind: `[setups] team = "<dir>"` declares an engine-neutral team setup (`AGENTS.md`, `rules/`, `skills/<name>/SKILL.md`, `knowledge/`, `commands/pr.md`, `MANIFEST.json`). Franky maps it onto the selected engine's native locations when it packs the bundle (verified for `claude` and `codex`; `opencode` and `pi` keep a prompt pointer), merges the team rules into the one instruction file after the operator's text, and prefers the team PR-description spec. It ships Markdown and plain-text documents only, under the same deny rules, limits, and secret scan. `franky profile check` prints a `team:` line from `MANIFEST.json`.
- Repository setup: with a `team` profile, `franky-repo-setup` loads the repository's own `AGENTS.md`, `CLAUDE.md`, `.claude/{skills,rules,agents}`, `.agents/skills`, `.codex/skills`, and `agent/rules` before the engine starts, and puts an index of them in the prompt. It installs only what it reads at the default-branch head for every command, never a PR head or a PR base (an author can pick one). Skill and agent headers keep only `name`, `description` (agents also `tools`, `model`); other keys such as `hooks` and `mcpServers` are dropped and an unreadable header skips the file. Symlinks, executables, settings, hooks, MCP and env files, and non-UTF-8 files are skipped. Repository text joins the instruction file inside one fenced code block, so `@path` imports and fake headings are inert. Inside a skill directory it skips `*.yaml`, `*.yml`, `*.toml`, `*.json` and `agents/`, and it never downloads a file over 256 KiB. The prompt marker is a per-run random token swapped once, and the index is capped at 16 KiB. A fetch error fails the run before the engine starts (`agent_error`, retryable).
- `job resume` now loads the operator profile like `build`. `job replay` stays profile-less.

### Changed

- Codex subscription runs use a per-run `CODEX_HOME`. The persistent auth volume mounts beside it and only `auth.json` is linked in, so skills, rules, and session files never reach the shared volume. After the engine exits the entrypoint fails the run with a loud line if `auth.json` is no longer that link (the entrypoint now supervises such a run instead of exec-ing the engine).

## [0.3.24] - 2026-10-13

### Added

- `franky update` pre-pulls the task image of every engine this host uses: the configured one, any engine with a local released image, and those named in the new `FRANKY_PULL_ENGINES` setting (comma-separated). One failed pull no longer skips the others.
- A run whose versioned image is not pulled yet uses the newest older patch of the same minor (and engine) that is local, and pulls the missing image in the background (log: `~/.franky/image-pull.log`). With no such image it pulls as before. `FRANKY_IMAGE` and `FRANKY_PROXY_IMAGE` overrides never fall back.

### Fixed

- `franky update` on the latest release now pre-pulls images too, so it repairs a missing image.

## [0.3.23] - 2026-10-13

### Changed

- The `review-pr` headline now counts Major findings and open questions beside the blocking count (`3 findings (0 blocking, 2 major, 1 question).`), so a review with no blocking finding no longer reads as a clean pass.

## [0.3.22] - 2026-10-13

### Added

- A threaded `review-pr` re-review can mark a prior finding `accepted` with `accepted_by` (a GitHub login) when its remaining concern is a risk tradeoff that a named human accepted. Franky keeps it only when it reads that person's latest review as an `APPROVED` on the reviewed head by an `OWNER`, `MEMBER` or `COLLABORATOR` (`author_association`), submitted after the review that posted the finding, and the person is neither the PR author nor a bot. A verified accepted finding above nit adds an `Accepted risk:` line to the review body. Otherwise the finding stays `open`. A verified accepted risk no longer blocks `--allow-approve`. The handoff stores `accepted_by` and `raised_at` (the posted review's `submitted_at`) per finding. A host `gh` wrapper that allowlists argv must allow `api repos/OWNER/REPO/pulls/N/reviews?per_page=100 --paginate --slurp` (already used to reconcile an APPROVE).

## [0.3.21] - 2026-10-12

### Fixed

- An engine usage or rate limit now fails with error kind `usage_limit` (exit 7) naming the engine and model, with a hint to switch `FRANKY_MODEL`, instead of the generic `agent_error`.
- A pre-run Docker abort (`franky: ... - refusing to run`, such as unreadable security options or low free disk) now fails with error kind `docker_error` (exit 6) instead of `agent_error`.

## [0.3.20] - 2026-10-12

### Added

- `review-pr --reply-prior` (with `--thread`) replies once, `Still open at SHA7: evidence`, on the publishing bot's own review threads whose finding the re-review kept open. It never replies after a bot's reply and never fails the run. The `--json` result adds `threads_replied` when the flag ran. A host `gh` wrapper that allowlists argv must also allow `api -X POST repos/OWNER/REPO/pulls/N/comments/ID/replies -f body=TEXT`.

### Changed

- `review-pr --resolve-fixed` matches a thread by file first, then by title across the bot's open threads (the model can report a resolved finding under another file), and never resolves a thread that still has an open finding. The thread read query text changed (`THREADS_QUERY` adds `databaseId` and the last comment): a host wrapper that allowlists the query must take the new text.

## [0.3.19] - 2026-10-12

### Added

- `JIRA_CLI` (an absolute path to the host's `acli`) lets `build jira KEY`, `plan jira KEY` and `review-pr` read tickets and comments through the operator's existing `acli` login instead of `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN`. It wins when both are set, runs on the host only, and needs no `franky connect jira`. Set it with `franky config set JIRA_CLI /path/to/acli`. Older Franky versions ignore it.

## [0.3.18] - 2026-10-11

### Added

- `review-pr` gives the reviewer each linked JIRA ticket's 5 newest comments (800 characters each, no author names, restricted comments skipped) and moves the ticket's Scope, Out of Scope and Acceptance criteria sections to the top before the length cut. A comment fetch failure never drops the ticket.
- `review-pr --allow-approve` never approves a PR that changes a path listed in the reviewed repo's `.github/human-signoff-paths` (read at the PR base commit), changes that file, or whose list or file list cannot be read. It posts a `COMMENT` that says `code-clean, human sign-off required`. A missing file means no floor. This adds one GitHub read per review that would otherwise be an `APPROVE`.
- The `review-pr` method reads the `AI Review Context` block in the PR body as the scope anchor when no ticket text is present (the ticket wins when both exist). A suggestion outside that scope is rated `nit` with a `Follow-up:` title and never blocks.

## [0.3.17] - 2026-10-11

### Fixed

- `review-pr`, `plan`, and the planning pass of `build --plan-first` now tell the agent about the injected operator setup, with read-only wording (no PR to open, read-only rules stay in force). Before, the profile files were injected but the prompt never named them.

### Added

- The `--json` `started` event always carries `profile_files`: the number of profile files injected into that pass's container (0 when none).

## [0.3.16] - 2026-10-09

- `review-pr` now treats any line containing `GitHub wrapper refused:` as a refused `APPROVE` and posts a `COMMENT` instead.

### Added

- `franky build --no-publish`: the agent commits on a branch cut from the pinned default-branch tip and does not push or open a PR. Two networkless, read-only helpers that mount only the task's `/work` volume then export `base_sha..branch` as a git bundle (`bundle_path`, mode 0600), after a scan of the raw objects to be packed for the run's credential values (a guard against accidental leaks of exact values only). The result reports `branch_ready` with `branch`, `base_sha`, `head_sha`, and `bundle_path`, or `no_changes`, `export_failed`, or `export_refused`. `--thread` is refused, and `job resume` and `job replay` refuse such a run. See [Build without publishing](docs/review.md#build-without-publishing).

## [0.3.15] - 2026-10-07

### Changed

- An engine login that is expired, revoked, or refused now ends `build`, `iterate`, `review-pr`, `plan`, and `job replay` with the existing `auth_error` envelope (exit 5) and the message `engine '<engine>' login was refused (expired, revoked or invalid) before any tool call - safe to rerun`, instead of `agent_error` (exit 7). Franky emits it only when no attempt of the run made an engine tool call, so a caller can rerun the same request with another engine. This proves no engine tool call, not that operator hooks or profile MCP servers did nothing. `job resume` keeps `agent_error`, and so does the build pass of `build --plan-first`. The OpenCode missing-credential message now starts with `engine 'opencode' requires <VAR> but it is unset`.

### Added

- `franky auth login|status|logout claude`. Before, the `auth` commands accepted only `codex`. `auth login claude` runs `claude setup-token` when Claude Code is on the PATH. It then asks for the token with a hidden prompt and saves it as `CLAUDE_CODE_OAUTH_TOKEN` in the config file. `auth status claude` checks the environment and the config file. `auth logout claude` removes the token from the config file.

### Fixed

- A threaded `review-pr` re-review that leaves out an earlier finding above `nit` no longer lets it disappear. The finding stays open: it blocks `--allow-approve` for that run, and it is carried into the thread's next handoff, so the next re-review must report it again. The review body lists it as "Not re-reported, still open", and an omitted blocking finding gives `REQUEST_CHANGES`. Each reported finding accounts for one earlier finding (same file and title first, then the same title, ignoring case and end punctuation), so a repeated title cannot clear two. Before, an omitted finding left the gate and the handoff, and the following run could post an `APPROVE`.
- A failed `franky connect jira` login now shows the Atlassian error code, not "no authorization code or state mismatch". For `invalid_request`, it also says that the Atlassian org can block local redirect URLs, and names the Rovo MCP server domain settings an org admin must change.
- The thread handoff keeps questions ahead of nits under its 40-finding cap. If the cap ever cuts a finding above `nit`, the handoff records `overflow`, and that thread never auto-approves again (`franky threads purge` resets it).

## [0.3.14] - 2026-10-07

### Changed

- `review-pr --allow-approve` no longer posts an `APPROVE` while a `question` finding is open. A question names a deciding fact the reviewer could not check, so the review stays a `COMMENT` until a re-review finds the answer in the code or the PR and marks it resolved. Open nits still do not block it. This matches the rule in AGENTS.md. The cap of 2 questions now counts only open ones: before, two resolved questions could hide a third open one.

### Fixed

- The `started` event is again the first stderr line on every command. Profile and update notes print after it, which keeps job tracking by callers working on 0.3.13. Under `--json` and `--quiet` Franky prints no Atlassian prose: the event gains an optional `atlassian` field (`on`, `not_connected`, `expired`, `network`, `busy`, `not_private`) and `atlassian_warning: "broad_scope"` when the grant includes write scopes. Without those flags the Atlassian notes still print after the first line, and `build --plan-first` shows them before the plan.
- `review-pr` rated real defects as `nit` after 0.3.12: the output format told the agent to use "normal"/"nit" for anything not blocking. It now sets severity from the method's scale after it writes the impact, and a defect with a concrete trigger is never a `nit`. On the 16-case review eval, recall at the required severity rose from 7/30 to 12/30, and `nit` findings fell from 22 to 6. Clean-PR false positives rose from 1/6 to 3/6: most are test gaps on risky branches, which the method already rates `normal`.

## [0.3.13] - 2026-10-06

### Added

- `franky connect jira` connects Franky to Atlassian with a browser OAuth flow (PKCE, dynamic client registration, loopback redirect; `--no-browser` prints the URL and takes the pasted redirect on a headless host; `--status`, `--disconnect`). No Atlassian admin step. The connection stays in `~/.franky/atlassian-jira.json` (0600) on the host. Every task on a private repo then gets read-only JIRA and Confluence tools from the Atlassian MCP server (`https://mcp.atlassian.com/v2/mcp`) for the Claude and Codex engines: the host refreshes a short-lived access token and passes only `FRANKY_ATLASSIAN_MCP_HEADER` into the container, Franky requests read and search scopes only and denies write tools in the engine config (if Atlassian grants broader scopes, read-only is not enforced by Atlassian; `--status` shows the granted scopes). A missing, expired or revoked connection turns the tools off with one hint line, and a run with the tools on prints when its token expires (a very long run can outlive it). The egress allowlist gains `mcp.atlassian.com` only in that case. `JIRA_API_TOKEN` stays host-side for the ticket fetch.

## [0.3.12] - 2026-10-06

### Added

- `review-pr` findings carry `evidence` (file:line plus a concrete trigger, max 60 words), `impact` (max 40) and `fix` (max 40) instead of one `body`. A legacy finding with only `body` renders as before; a finding with a title but no content field is dropped as malformed (and blocks `APPROVE`). The `--json` finding list adds the three fields.
- New optional `verified` list (max 8 `{claim, evidence, status}`, evidence must cite file:line) records the PR-description claims the reviewer checked. It shows in the review body under "What I verified"; a malformed item is dropped silently.
- A threaded re-review links the previous review: the handoff stores the published review URL (only a github.com PR review permalink) and the next body starts with `Follows [the previous review](URL).`
- Two review method steps: check that each new or changed test would fail on the base code, and check the PR description's concrete claims against the code.

### Changed

- Inline comments render `**Label: title**` (unchanged, thread-resolve depends on it) then `**Evidence:**`, `**Why it matters:**` and `**Suggestion:**`.
- The review body shows only a headline (`Review of SHA7: N findings (B blocking). summary`); findings with no line, "Since the last review" (now "Fixed" instead of "Resolved"), "What I verified" and failed checks sit in collapsed `<details>` blocks. A list longer than 20 items ends with `- +N more` instead of cutting silently.
- `review-pr` adds a second lens (step 3b). The agent writes a candidate list for every changed condition (null, blank, boundary, ordering, duplicate, and mixed inputs) and for every new call that can fail (is it inside the try or fallback the caller relies on, and does a swallowed failure break a session or transaction). Each candidate goes through the same evidence gate. On a 16-case review eval with strict matching, recall rose from 0.27 to 0.43, false positives fell from 1/6 to 0/6, and the cost stayed at about $0.22 per review.

### Fixed

- `review-pr --at-sha` (eval mode) skipped the wrong method step after the step renumbering: it told the agent to skip step 7, which is now the description-claims check, not the duplicates step. It now names the Duplicates step.

## [0.3.11] - 2026-10-02

### Added

- `review-pr --allow-approve` lets the host post an `APPROVE` when no blocking or Major finding is left open, no finding was dropped as malformed, and no check failed. The caller must also require branch protection that dismisses stale approvals on push. Without the flag the review is never an `APPROVE`. An `APPROVE` with HTTP 422 is retried once body-only; a refused one falls back to one `COMMENT`. An uncertain one is first reconciled against the PR's reviews using a `<!-- franky-review:ID -->` marker in the `APPROVE` body, so it is never posted twice; if that cannot be settled, the run ends with the new status `publish_uncertain` (non-zero exit) and posts nothing more.
- `review-pr --resolve-fixed` (with `--thread`) resolves the publishing bot's own unambiguous review threads for findings a re-review marked `resolved`, using two fixed GraphQL calls (the read has no `-X GET`, which GitHub would ignore). Both new flags are refused with `--no-publish`.
- The `--json` result of a published `review-pr` adds `review_event` (the event actually posted) and, with `--resolve-fixed`, `threads_resolved`.

### Changed

- `review-pr` posts a nit inline or not at all: nits no longer appear in the review body, and anchored findings are cut to the inline cap by severity so a nit never displaces a Major. The "Since the last review" lines no longer list nits.
- The threaded `review-pr` prompt asks the agent to report each prior finding under its exact prior title.

## [0.3.10] - 2026-10-02

### Changed

- `review-pr` traces new PII, secret, money, and auth values to every sink with `git grep`, adds a `question` severity for risks that depend on facts outside the repository (at most 2, never blocking), and self-checks its top three risks before it answers. On the review eval, recall rose from 4/15 to 6/15 with no new false positives. The review-eval frozen mode reads intent from the PR title and commit messages only, and fix-SHA controls score only their `forbid` findings.
- `FRANKY_EFFORT` sets the Claude engine's `--effort` (`low` to `max`). It is unset by default.

### Added

- `review-pr` now gives the reviewer the linked JIRA tickets. On the host, Franky finds up to 3 JIRA keys in the PR title, head branch, and body, fetches them with the existing `JIRA_BASE_URL`, `JIRA_EMAIL`, and `JIRA_API_TOKEN`, and puts their text in the prompt as untrusted data. The credentials never enter the container. Only private repositories are fetched; tickets with a security level are skipped, redirects are refused, and a connection or auth failure stops further fetches. A JIRA failure never fails the review. The `--json` result adds `context_sources`, one `{kind, ref, status}` entry per key plus a `reason` when the ticket was not included (`unconfigured`, `public_repo`, `auth`, `not_found`, `restricted`, `config`, `network`), with no ticket text.
- `franky review-pr --no-publish` accepts `--at-sha` and `--diff-base` (both 40-hex, together) to review a PR frozen at one of its historical commits against a pinned diff base, blind to later PR state. The mode refuses publishing, `--thread`, and `--expected-head-sha`, and refuses a SHA that is not a commit of the PR. A successful `--no-publish --json` result now also carries `findings` (all of them, at most 10, shaped) and `findings_total`; a review JSON without a `findings` list is reported as `no_findings`.

## [0.3.9] - 2026-10-01

### Changed

- `franky update` now removes old franky images after the update. It keeps the images of the version before the update and of the new version. Docker refuses to remove an image that a container uses, so a running job is safe.

### Fixed

- A `--thread` run now keeps its engine session. The task container runs with `--rm`, so Docker deleted it as the engine exited, and every clean run lost its session as `copy_failed`. After a clean exit, the entrypoint now holds the container until the host copies the session out, for at most 60 seconds. If the host is gone, the cap ends the hold and `--rm` still removes the container.

## [0.3.8] - 2026-10-01

### Changed

- `review-pr` posts findings as inline comments on the diff, follows a logic-first review method, and caps findings and body length. It falls back to a body-only review if GitHub rejects the anchors. The review body, also the `--no-publish` `review_body`, lists only failed checks, and prior findings show by title only.

## [0.3.7] - 2026-09-30

### Added

- `franky update` now pre-pulls the new version's task and proxy images after a successful install, so the first run does not stall on a 1.2 GB pull. It is best effort: a failed or slow pull never fails the update.

### Changed

- A pull that hits the time cap now fails with error kind `image_pull_timeout` (still exit 6) instead of `docker_error`. The hint says nothing ran, a retry is safe, and names `docker pull <image>`.

## [0.3.6] - 2026-09-30

### Fixed

- `franky update` no longer fails with "no version of franky-agent==X" right after a release. It now bypasses the installer's cached PyPI index (`uv --refresh-package`, pip and pipx `--no-cache-dir`).

## [0.3.5] - 2026-09-30

### Fixed

- A run refuses a `FRANKY_MODEL` that the selected engine cannot take, before any container starts. `claude` needs an alias or a `claude-*` id, and `codex` needs a `gpt-*`, `o<N>` or `codex-*` id. A name like `opus-5-5` used to reach `claude --model` and fail the run later.

## [0.3.4] - 2026-09-30

### Added

- `franky job status` reports a run's `state` (`active`, `quiet`, `unknown`, `orphaned`, `finished`) and one structured `next` step with its exact command and whether a retry is safe. An uncertain check gives `unknown`, never a kill or a rerun.
- Each run writes a throttled progress file with its phase, attempt, retry reason, last output time, and last tool name (never its arguments). The run record also stores the owner pid and host.
- With `--json`, every run prints one `started` JSON line on stderr with its `job_id`, also with `--quiet`. stdout still holds only the result.
- A `review-pr` record keeps `review_url`, `reviewed_sha`, and `no_publish`, so a rerun keeps its publish guards.

### Changed

- `franky job logs` on a live run names its state and points to `franky job status`. The `job_not_found` hint explains the 12-hex job id.

## [0.3.3] - 2026-09-30

### Added

- `franky config set KEY --stdin` reads a secret from piped stdin, so a wrapper can hand over a token without a TTY. It accepts secret keys only. It refuses a TTY, a positional value, an empty or multi-line value, a non-ASCII or control character, and more than 64 KiB. Trailing newlines are stripped; no error prints the value.

## [0.3.2] - 2026-09-30

### Fixed

- An image pull that hangs no longer holds a run forever. `docker pull` now stops after 15 minutes, and the run exits with a "pull did not finish" error.

## [0.3.1] - 2026-09-28

### Added

- `review-pr --instructions-file` reads bounded, owner-only instructions without putting their text in command arguments. It requires `--no-publish --json` and refuses threads or verbose output.
- `review-pr --no-publish --json` returns the complete, bounded `review_body` for private delivery.

## [0.3.0] - 2026-09-26

### Added

- Add `review-pr --thread`: one stored review session per PR. Claude resumes it natively. Other engines, or a stale or rejected session, start a new session seeded with the stored findings. A failed resume retries once as a seeded session in the same run. The session id is saved before each run, and only the session file and its side directory are transferred.
- Add `review-pr --rubric-version` to pin a rubric label to the thread. A change starts a new session.
- Add `franky threads list`, `prune`, and `purge`. `prune` removes orphaned, idle, and (with `--closed`) merged or closed threads, and caps stored session bytes. `--repo` limits every pass to one repository and skips the disk cap.
- Add `thread` and `handoff` keys to the `review-pr --json` result, only with `--thread`, and `thread_id` to run records.
- Add an optional per-finding `status` (`new`, `open`, `resolved`) for `--thread` runs. A resolved finding never requests changes. Runs without `--thread` ignore it.
- Exit code 4 now also covers a busy thread (`thread_busy`).
- Add `make smoke-thread`, which also checks that the image's `claude` accepts `--session-id` and `--resume`.
- Add `build --thread` and `iterate --thread`: one author session per PR (role `author`). A `build --thread` session binds to the PR's author thread once the PR exists, crash-safely: the id is saved before launch, the session sidecar and PR URL are recorded before the bind, and `iterate --thread` binds a session a crashed build left behind. The bind waits at most 60 seconds for a busy thread and never overwrites a stored author session. `iterate --thread` resumes it with Claude or seeds other engines with the PR head, fenced as untrusted data. An author run retries only when the engine refuses the stored session at startup, and resumes at most 10 times in a row.
- `job resume` of a timed-out or killed `--thread` build now also restores the engine session (V2) when the engine and model match and support native resume. Every fallback to the workspace-only resume is reported with its reason, and a refused session retries once as a workspace-only resume.
- `job kill` of a `--thread` build copies its engine session out before the reap and scrubs it after, with the configuration's secrets, the profile's MCP credentials, and the environment's secret keys. Session sidecars (`<job_id>.session.tar.gz`) are scrubbed, fail-closed verified, host-only, pruned with their run record, and never exported.
- A bind happens only after the host confirms that the open PR on the build's branch is the reported PR.
- Add `threaded`, `session_id`, `model`, `session_path`, and `thread_bound` to run records, only for `--thread` runs.

### Changed

- `job kill` scrubs its workspace snapshot with the loaded configuration's secrets, the profile's MCP credentials, and the process environment's secret keys, not only the process environment.
- Workspace snapshots are packed to a temp file and renamed into place, so a failed pack never leaves a partial tar. Run-record pruning also removes stale `.tmp-` leftovers in the runs directory.
- The busy-thread error now reads `thread <id> is busy` for both roles.

## [0.2.1] - 2026-09-21

### Fixed

- Report the engine and image tag that `~/.franky/config` selects in `franky version`. It skipped the config-file merge that every run performs, so it named the default engine while builds used another one. A malformed config file still lets the command print, and now says so on stderr.

## [0.2.0] - 2026-09-07

### Changed

- Shorten and refresh the docs. Extend `franky schema` with arguments and per-command JSON contracts. Make `profile init` fail fast without a TTY.
- Select pinned seccomp policies explicitly for tasks, proxies, and helpers, including Docker Desktop with an unconfined daemon default.
- Select a named AppArmor task profile on native hosts. Keep AppArmor enabled for rootless Docker-in-Docker.
- Limit AppArmor sysctl access to nested Docker's port start and per-interface IPv6 disable flag.
- Refuse malformed Docker security options before run resources are created.
- Test active syscall filters and real nested builds. Keep keyring access blocked while supporting rootless runc startup.
- Reuse one bounded, read-only disk helper per task instead of creating a container for every disk check.
- Replace recurring proxy health probes with a bounded, fail-closed HTTPS CONNECT startup gate.
- Set the proxy display hostname explicitly to remove startup DNS discovery.
- Scan PR output once and skip impossible JSON decoding in output and usage parsers.
- Use Alpine for the Squid proxy while preserving its numeric user and default-deny policy.
- Share a stripped Node toolchain across engine images without retaining the original Node layer or build caches.
- Start Codex through a native exec launcher. Preserve its companion executable, package metadata, arguments, exit codes, and signals.
- Bound proxy diagnostic reads before host capture. Report incomplete log coverage and omit failed-read counts.
- Move workspace, HOME, temporary files, and nested Docker data from RAM-backed mounts to disposable disk volumes.
- Default to a 2 GiB task memory limit and a 128 MiB proxy limit. Configure tasks with `FRANKY_MEMORY_MB`.
- Bound Squid file-descriptor tables to prevent high startup memory use.
- Stream redacted transcripts, parser input, exports, and snapshots instead of loading whole artifacts into memory.
- Refuse oversized snapshot scans and parser events. Full redacted output remains in the run log.
- Select engine-specific release images by default. The unsuffixed image still contains all engines.
- Apply the existing 5,000-file and 20 MiB limits to each combined operator profile.
- Bound profile reads before UTF-8 decoding, secret scanning, MCP parsing, or archive creation.
- Bound glob and setup enumeration before directory entries accumulate. Normalize line endings before profile scans.

### Added

- `franky apparmor-profile` prints the named task profile for trusted system tools to install.
- `FRANKY_DISK_MB` sets a per-job disk budget, checked every five seconds. This watchdog is not a filesystem quota.
- `make smoke-memory ARGS="--jobs N"` checks 1 through 8 concurrent runners. The default is 2.
- Add an always-present, credential-free footprint check with versioned CPU, memory, image, overlap, OOM, and throughput budgets.
- Add fixed host benchmarks, five release-image variants, shared-layer reporting, and complete weekly and pre-release gates.

## [0.1.3] - 2026-09-04

### Added
- `franky review-pr <pr_url> [instructions]` gets Franky's independent opinion on an existing
  pull request in the same hardened, egress-controlled container as `build`/`iterate`: the
  agent only inspects the diff/metadata/linked issue and runs the repo's existing checks, never
  editing, committing, pushing, merging, approving, dismissing reviews, or resolving
  conversations. Franky's host process (never the agent) posts the resulting review, capped to
  `COMMENT`/`REQUEST_CHANGES` - `APPROVE` is never reachable. `--expected-head-sha` pins the PR
  head and refuses a stale publish if it moved; `--no-publish` reviews with zero GitHub writes.
- `FRANKY_CODEX_AUTH_VOLUME` overrides the name of the Codex subscription auth volume (default
  `franky-codex-auth`), so two Franky instances on one machine can each keep their own Codex
  login instead of sharing (and scrubbing) one volume.

### Fixed
- The redacted per-run transcript is now written under `FRANKY_RUNS_DIR/tasks` (with the run id
  in the file name) instead of a CWD-relative `tasks/` directory, which orphaned logs whenever
  the caller's working directory changed between runs (e.g. a redeployed release dir).
- `franky jobs --stats` now counts `review-pr` outcomes: `review_published`/`review_complete`
  as success, `no_findings`/`publish_blocked_stale_head`/`publish_failed` as failure.
- The transcript's runs dir and `tasks/` subdir are created `0700` and the transcript file
  `0600`, mirroring the job registry's records, instead of the process umask default.
- `auth login`/`auth status`/`auth logout` and the redacted transcript now resolve
  `FRANKY_CODEX_AUTH_VOLUME`/`FRANKY_RUNS_DIR` from the config file too, not just the process
  env, matching the container mount and the job registry.

## [0.1.2] - 2026-07-29

### Added
- Operator profiles accept whole agentic-coding setups by directory: `[setups] claude =
  "~/.claude"` (also `codex`, `opencode`, `pi`) instead of listing files one by one. Each
  directory is swept through a per-kind allowlist (`CLAUDE.md`/`AGENTS.md`, `skills/`,
  `commands/`, `prompts/`, `rules/`, `agents/`) so the in-container agent has the abilities it
  has locally, and a deny gate keeps out everything else: conversation transcripts
  (`projects/`, `sessions/`), plugin trees, caches, and credential-shaped files (`auth.json`,
  `settings*.json`, `*.jsonl`, `*.sqlite`). Deny is matched on the symlink-RESOLVED path, only
  UTF-8-decodable files ship (unscannable bytes are never injected blind), denied dirs are
  pruned from the walk, and swept files join the same fail-closed secret scan as an explicitly
  listed file. Bounded by file/byte guards. `franky profile init` now offers the setups it finds
  on the machine (one confirm, no typing); `franky profile check` summarizes per setup and
  reports what was skipped.
- The PR-description spec now follows the injected setup instead of being configured: Franky
  finds it by convention (a `pr` command / prompt / skill) and the prompt tells the agent to
  follow it for the PR title and body, overriding Franky's built-in what/why/test-plan shape. A
  required `Closes #N` survives the override. The same block pins three precedence rules -
  Franky's conventions win on conflict, never wait for approval or treat a plan/review gate in
  the operator's files as blocking (an autonomous run has nobody to answer and would end with no
  PR), and ignore anything naming a tool or path absent in the container.

### Changed
- The profile bundle is streamed into the container over `docker exec -i` stdin (as raw
  gzip-tar bytes, extracted into HOME by the host, entrypoint gated on a ready marker) instead
  of riding the argv as a base64 `FRANKY_PROFILE_BUNDLE` env var. A swept setup is ~400 KB
  gzipped, past Linux's 128 KB `MAX_ARG_STRLEN` for a single argument; streaming also keeps the
  content out of `ps` and is the only channel that works into a `--read-only` container (the
  same mechanism `job resume` uses). A failed inject refuses the run rather than silently
  building without the operator's setup.

### Security
- A `[setups]` sweep never auto-enables MCP. `~/.codex/config.toml` and `~/.claude/settings.json`
  are excluded outright; enabling a server would add a host to the default-deny egress proxy and
  forward a credential, so it stays an explicit `mcp_configs` + `mcp_credentials` +
  `mcp_domains` declaration. `franky profile check` reports what it noticed without acting on it.
  Hooks and `settings*.json` are likewise never injected.

## [0.1.1] - 2026-07-22

### Added
- OpenCode engine support with model-selected OpenRouter or direct Moonshot Kimi K3 credentials
  and provider egress.
- Persistent Codex subscription authentication through the isolated `franky-codex-auth` volume.
- Tier-2 operator profiles for validated MCP configuration, credential names, and endpoint hosts.

### Fixed
- Codex headless execution/auth and JSONL parsing now match the current CLI contract.
- OpenCode rejects unsupported direct Moonshot models, non-string tool names, and invalid usage
  values.

## [0.1.0] - 2026-07-06

### Added
- `franky job attach <job_id>` (#72): inject a one-shot mid-run correction into a LIVE run via
  a filesystem-mailbox channel - a host-side `docker exec ... tee -a` into a small file under the
  container's writable HOME tmpfs (no bind mount, no hardening change, no new egress path). Gated
  per-engine on a new `supports_steering` flag (true for pi/claude/codex); every build-shaped
  prompt (build/iterate/replay/resume) now tells the agent to poll the mailbox before each new
  sub-task and delete it after reading, so this is a best-effort, prompt-level channel - delivery
  is guaranteed, incorporation depends on the engine re-reading the file. `-m` is the
  unattended-safe path (never hangs); an interactive one-line prompt is TTY-only. The message is
  redacted for known Franky secrets before delivery/storage and NEVER echoed back (the `tee`
  output is captured and discarded). Run records gain a bounded `steer_notes` audit trail.
- `franky job resume <job_id>` (#71): re-enter a hung/timeout/killed run WITH its workspace so a
  fresh engine CONTINUES it instead of restarting. On timeout (and on `job kill`) Franky
  snapshots the container's `/work` before teardown; `resume` restores it into a fresh, still
  fully hardened + egress-controlled container (host-side `docker cp` to capture, the tar piped
  back in over `docker exec -i` stdin to restore, + a resume-wait entrypoint flag - no bind mount,
  no host socket, no hardening relaxation) and resumes the
  original branch. The snapshot is scrubbed FAIL-CLOSED (known cred files removed, git remote
  userinfo + credential helpers stripped, known secret values redacted) and VERIFIED (every file
  re-scanned for surviving/fresh-token values, git history decompress-scanned via `git cat-file`;
  any hit refuses the snapshot). It is host-local, mode 0600, pruned with its record (plus orphan
  sweeping), and NEVER included in `job export`. Only timeout/killed runs produce a snapshot, so
  only those are resumable. V1 LIMITATION: resume restores the filesystem, not the agent's LLM/
  session state - a fresh engine re-orients from the branch state. Run records gain
  `resumed_from`/`snapshot_path` fields; a `--json` resume result carries `resumed_from`.
- `franky job replay <job_id>` (#70): re-run a recorded `build` (or an earlier `replay`) from
  its SAVED inputs - the original task text and the exact base commit (the target repo's
  default-branch tip at the start of that run's build pass, after any --plan-first approval) -
  to reproduce a failure deterministically.
  Reproduce-only by default (no branch, no push, no PR); `--open-pr` opts into the normal build
  conventions once a fix is confirmed. Base commit is pinned in the prompt and pre-flight
  checked host-side before spending a container pass (a gone commit is refused up front, exit
  2). NONDETERMINISM CAVEAT: replay reproduces the inputs, not bit-identical output - the LLM
  is not deterministic. Run records now carry `source`/`task_full`/`base_sha`/`replay_of`
  fields (`franky schema` -> `job_record_schema`); a `--json` replay result carries a
  `replay_of` field naming the original job id.
- Capture-before-reap runtime diagnostics (#69): a best-effort `diagnostics` block, captured
  host-side just before the task/proxy containers are reaped, now lands on every run record
  (`~/.franky/runs/<id>.json`): task exit code, OOM flag, final container state, nested
  rootless-DinD readiness, a tmpfs-full heuristic, and any hosts the egress proxy denied (with
  counts, redacted). Shown in `franky job status` (plain text + `--json`, see `franky schema` ->
  `job_record_schema`), captured by `job kill` too (before it reaps a wedged run), and fed into
  `franky job diagnose` / `build --retry`'s diagnose pass as hard evidence alongside the prose
  transcript. Read-only, host-side `docker inspect`/`docker exec` only - no new secret surface,
  no container-hardening change; a capture failure never affects the run's outcome.
- Self-diagnosis + auto-retry (#64): `franky job diagnose <id>` dispatches a read-only meta-agent
  at a failed run's transcript + metadata (it clones/changes nothing) and emits a structured
  root-cause, proposed fix, and a `retryable`/`retry_hint` learning signal (`--json` object; see
  `franky schema` -> `diagnosis_result_schema`). `franky build --retry N` (bounded, N <= 5) closes
  the loop: on a retryable failure (timeout/agent-error/no-PR) it diagnoses the attempt and
  retries with the root-cause fed into the prompt, stops early when the diagnosis is not
  retryable (never a blind restart), re-checks idempotency before each retry (never a second PR),
  and records each attempt as its own job; the `--json` result then carries an `attempts` trail
  (a plain build without `--retry` is unchanged). Diagnose runs are registered as `command`
  `diagnose` runs so their cost shows in `franky jobs` / `jobs --stats`. The nonce-fenced
  structured-output scanner is now shared (`franky/sentinel.py`) between `plan` and `diagnose`.
- Job forensics on top of the run registry (#64): `franky jobs --stats` aggregates cross-run
  health over ALL recorded runs (success rate, a hang count = timeout runs + stale `running`
  orphans, median duration, total cost, broken down `by engine` / `by repo`; `--json` emits the
  object), so a rising hang rate on a repo/engine is visible at a glance. `franky job export
  <id>` writes a portable `.tar.gz` (default `./franky-job-<id>.tar.gz`, `-o` to override)
  holding `record.json` + the redacted `transcript.log` to hand a failed run to a human or agent
  for offline inspection. Both are pure over the existing registry (no docker, no build-path
  change); the bundle exposes nothing new (record is secret-free, transcript already redacted)
  and its tar members carry no host uid/username/timestamp. Unknown/corrupt id -> exit 2.
- Run registry + `franky jobs` / `franky job status|logs|kill` (#63): every `build`/`iterate`
  run is recorded under `~/.franky/runs/<job_id>.json` and prints its `job_id` at start (also a
  `job_id` field in `--json` output), so a run can be listed, inspected, its transcript read, or
  a stuck one reaped after the fact - or observed/killed from a second shell while it is still
  in flight. `job status` reports whether the container is still alive; `job kill` reaps the
  container + its proxy sidecar + internal network. Records store no secret values (names/paths/
  status/timings + a redacted task summary), the runs dir is pruned (never a `running` record),
  and job ids are validated so `job status <id>` can't traverse the filesystem. `run_id` now
  threads into `run_in_container` so container/net/proxy names derive from the job id. Deferred
  to follow-ups: `--detach`, `job shell`, `logs -f`, `job diagnose`.
- `franky gh <args>` (#62): a host-side passthrough to the real `gh` CLI using Franky's own
  GitHub token, so an agent caller (whose sandbox has no `gh`/token) can query and act on
  GitHub - confirm a PR landed, read CI checks, comment, `merge`, `api`, etc. - without a
  second credential. FULL power, bounded only by the token's scopes: no read-only gate and no
  repo allowlist on this surface (scope the token to limit it; the `build`/`iterate` allowlist
  is unaffected). The token value never leaks - it reaches `gh` via the environment (never on
  the argv) and `gh`'s output is redacted before printing. Stdout/stderr stay separated so
  `franky gh pr list --json` yields clean JSON on stdout; `gh`'s own exit code is passed
  through (missing token -> exit 5, `gh` not installed on the host -> exit 6). Non-interactive
  by design (output is captured then redacted).

### Fixed
- `franky job resume` (#71) could never restore a workspace - two daemon-level failures the
  hermetic suite (which mocks the runner) could not catch, both found via real-Docker smoke:
  1. It began with `docker cp <tar> <container>:/tmp/...`, but the resume container runs
     `--read-only`, and the daemon refuses a `cp` INTO a read-only container ("container rootfs is
     marked read-only") even when the destination is a writable tmpfs.
  2. It then untarred and chowned as in-container root (`-u 0`), but the task profile is
     `--cap-drop=ALL` (only SETUID/SETGID re-added), so root has no `CAP_DAC_OVERRIDE`/`CAP_CHOWN`
     and cannot write into - or chown - the uid-1001-owned `/work` tmpfs.
  Restore now pipes the tar to `tar --no-same-owner -xzf -` over `docker exec -i` stdin (the
  channel `job attach` already uses) extracted as the default uid 1001, which owns `/work` - no
  `docker cp` in, no root, no chown step. Capture (`docker cp` OUT) was never affected. Verified
  end-to-end against the real hardened image (`--cap-drop=ALL --read-only`, 1001-owned tmpfs).

## [0.0.5] - 2026-07-03

### Added
- Richer eval success checkers (#25): `diff_touches_files` (every declared file path was touched
  by the PR diff, using suffix-match semantics) and `change_present` (every declared substring
  appears in the PR diff). Both fetch PR artifacts via `gh pr view` / `gh pr diff` and are
  injectable for unit testing; tasks declare required data via new `files` / `contains` fields.
- `franky plan <task>` (#52): a read-only scope-assessment + decomposition command. Runs ONE
  read-only container pass that inspects the repo/issue and decides whether the task fits one
  focused PR or should be split, then emits a decomposition `{fits_one_pr, subtasks:[{title,
  summary, suggested_repo}], rationale}` (a DISTINCT `--json` envelope from build/iterate;
  errors share the `{"error":{...}}` envelope and exit-code taxonomy, with `kind: no_plan` /
  exit `7` when the agent produces no parseable plan). It accepts the same task forms as
  `build` (issue URL / JIRA key / prose / `-` stdin), the same repo allowlist gate, and the
  same `--engine` / `--profile` / `--max-duration` / `--json` / `-q` flags. It builds nothing
  (no branch, commits, or PR) - the caller orchestrates per sub-task. A per-run nonce fences
  the machine-readable block so a hostile issue body / repo file cannot plant a fixed sentinel
  to hijack the reported decomposition. `build --help` gains a static advisory pointing at it
  ("one franky run = one focused PR").
- Machine-friendly CLI for agent callers (#50). `franky build` / `iterate` gain:
  - `--json`: a single result object on stdout - `{status, pr_url, branch, reason, exit_code,
    economics{tokens_in, tokens_out, cost_usd, duration_s}, log_path, engine, repo}` - or a
    `{"error": {code, kind, message, hint}}` object on failure. Always fully redacted.
  - A stable exit-code taxonomy (SemVer contract): `0` success, `2` usage / interactive-input-
    required, `3` config, `4` task rejection, `5` auth/creds, `6` docker, `7` agent (nonzero or
    no PR), `8` network/JIRA. The process exit code always equals the failure's code.
  - `-q/--quiet` (implied by `--json`): suppresses progress output and the update hint; stdout
    stays pure (exactly the bare PR URL, or exactly one JSON object).
  - `-y/--yes`: auto-approve `--plan-first` for unattended runs.
  - `build -` reads the prose task from stdin.
  - Never-hang guarantee: every interactive prompt (`--plan-first` confirm, `config set` /
    `config init`, `build -`) fails fast with exit `2` in a non-TTY instead of blocking.
- Agent-friendly P2 additions (#50):
  - `--max-duration SECONDS` (on `build` and `iterate`): abort a runaway run. The container is
    killed and the result is `status: timeout` / exit `9` (a new, additive taxonomy code). A
    token/cost cap is out of scope (token usage is only known after the run).
  - Idempotency / retry-safety: `build` computes a deterministic branch (`franky/issue-<n>`,
    `franky/<jira-key>`, or `franky/<prose-slug>`) and pre-checks GitHub for an open Franky PR
    on it. If one exists it reports `status: already_open` with the existing `pr_url` at exit
    `0` and opens no duplicate; `--force` skips the check. Best-effort (any error proceeds with
    the build). `branch` is now populated in the result as the predicted branch.
  - `franky schema`: a read-only command that prints one JSON object describing every command +
    flags, the result/error shapes, and the exit-code table - machine introspection so an agent
    discovers the contract instead of parsing `--help`.
- `franky profile` setup commands so a profile no longer has to be hand-written:
  `profile init` (interactive wizard that scaffolds / merges `~/.franky/profile.toml`),
  `profile check` (dry-run the build's gate - expand globs + secret-scan, report what would
  inject, nonzero exit naming the offending file on a credential hit), `profile show`, and
  `profile path`. `check` reuses the exact `load_profile` + `scan_for_secrets` path the build
  runs, so a profile that passes `check` cannot fail the build's fail-closed secret gate. `franky
  config init` now also offers to set up a profile so the feature is discoverable (#49).

### Changed
- `franky build` now exits `7` (was `0`) when the agent finishes cleanly but produces no PR URL,
  so a no-PR outcome is distinguishable from success by exit code alone (#50).
- The branch the build prompt pins is now deterministic and task-distinguishing
  (`franky/issue-<n>` / `franky/<jira-key>` / `franky/<prose-slug>`, replacing the loose
  repo-name hint) so the host can predict it for the idempotency pre-check; `branch` in the
  JSON result carries that predicted value (was always null) (#50).

## [0.0.4] - 2026-06-25

### Added
- Operator profile injection: declare skill / instruction / knowledge files in
  `~/.franky/profile.toml` and Franky secret-scans them host-side, then injects the bundle into
  the task container so the in-container agent sees your curated context (skills, CLAUDE.md-style
  instructions, knowledge docs) instead of only the generic persona. New `--profile` flag,
  auto-discovery of `~/.franky/profile.toml`, and a `FRANKY_PROFILE_PATH` override. The bundle is
  base64-passed by value (no bind mount, not a credential) and the run fails closed if any
  credential pattern is detected in a listed file. Tier-1 (static prose) only; MCP servers are
  out of scope (#23).
- Live progress for `franky build` / `franky iterate`, ending the silent multi-minute run.
  Distilled milestones (`franky: editing src/foo.py`, `franky: running: make test`, ...) print to
  stderr by default; `--verbose` / `-v` (or `FRANKY_VERBOSE=1`) streams the raw engine output
  instead. Output is redacted line-by-line and stdout still carries only the PR URL (#48).

## [0.0.3] - 2026-06-24

### Fixed
- `--engine claude` no longer exits 1 with "When using --print, --output-format=stream-json
  requires --verbose". The claude CLI now requires `--verbose` alongside `-p` + `stream-json`
  (which Franky needs to parse the JSONL stream for the PR URL), so the flag is added.

## [0.0.2] - 2026-06-23

### Added
- Public distribution: Franky is published to PyPI as `franky-agent` (the command stays
  `franky`), so `uv tool install franky-agent` / `pipx` / `pip` work with no GitHub auth while
  the repo stays private. The release workflow publishes the wheel + sdist via PyPI Trusted
  Publishing (OIDC, no stored token), and the GHCR images are public.
- `FRANKY_GHCR_REPO` env/config knob to retarget the image namespace without a code change;
  the default (`ghcr.io/vietlabs-work`) and the release workflow both track the repo's owning
  org.

### Changed
- `franky update` and the build-time update hint now check the public PyPI JSON API for the
  latest version and reinstall `franky-agent==X.Y.Z`, replacing the private-repo
  `gh`/GitHub-releases fetch and the `git+ssh` install spec (no `GH_TOKEN` needed).
- `make release` no longer prints a misleading `Released vX.Y.Z` the instant the tag is pushed.
  The push only triggers the async Release workflow (wheel + GHCR images + GitHub Release,
  several minutes), so the command now says so and, by default, tails that workflow to
  completion via `gh run watch` - printing the published Release URL on success or a failure
  pointer otherwise. `--no-watch` prints the Actions + Release links instead of waiting.
  Watching is best-effort: it degrades to links (never errors) when `gh` is missing/unauthed
  or the run can't be found, and caps the wait at 20 min.

## [0.0.1] - 2026-06-23

### Added
- `franky config` subgroup with four subcommands: `path` (print config file location),
  `list [--reveal]` (show all keys, secrets masked by default), `set KEY [VALUE]` (set a
  key; secrets must be entered at a hidden prompt - positional value refused to protect shell
  history), and `init` (interactive wizard that walks engine, allowlist, GH_TOKEN, engine
  creds, and optional JIRA settings). Config is stored in `~/.franky/config` as TOML at
  mode 0600. `FRANKY_CONFIG_FILE` env var overrides the path (used by tests for hermeticity).
  The file is injected into `franky build` and `franky iterate` via `setdefault` so the
  process environment always wins. `franky version` and `franky config` are deliberately
  not affected (config must be writable even when the file is malformed).
- Tiered repo allowlist with per-segment glob patterns in `FRANKY_ALLOWED_REPOS`:
  `my-org/*` (whole org), `my-org/team-*` (prefix), exact `owner/repo`, and `*`
  (every repo the token can reach - opt-in, not the default). Matching is case-insensitive
  and segment-wise (globs cannot cross `/`). Malformed entries are rejected at load time.
- `config.example.toml`: replaces `.env.example` as the reference config template.
  Shows the `[franky]` TOML table with placeholder string values and comments.
- `franky/userconfig.py`: the persistence module backing the config subgroup. Atomic
  write (temp + `os.replace`), 0600 mode, hand-rolled TOML serializer for the constrained
  single-table schema (no extra write dependency), `SECRET_KEYS` frozenset as the single
  source of truth for which keys are masked/argv-refused.
- `tomli>=2.0; python_version<"3.11"` runtime dependency for TOML parsing on Python 3.10
  (stdlib `tomllib` was added in 3.11).
- `franky iterate <pr-url>`: a second entry point that responds to PR review comments and
  failing CI with ADDITIVE follow-up commits on the existing branch, instead of re-running
  from scratch. Runs the identical hardened + egress-controlled container as `franky build`;
  checks out the PR's branch (`gh pr checkout`), gathers feedback in-container via `gh`, runs
  tests green, then pushes. Never force-pushes, rewrites history, opens a new PR, or merges
  (all prompt-level, same trust model as build's never-merge). A prompt-level own-PR guard
  (head `franky/*` + same-repo, not a fork) keeps it off arbitrary branches; the hard bounds
  stay the repo allowlist + egress cage + PR-not-merge. The PR URL is authoritative (no
  `--repo`), and the parsing regex is anchored + canonicalized so the allowlist gate and the
  branch the agent acts on cannot diverge (#24).
- Eval harness (`scripts/eval.py` + `make eval`, opt-in/out-of-band): runs a golden task set
  (`evals/tasks.json`) through the real `franky build` flow N times and reports pass-rate, plus
  a comparison mode for the delta between two engines. Success checkers (`pr_opened`,
  `exit_zero`) are derived from the build result; the harness logic is unit-tested with an
  injected fake runner so the fast suite stays docker-free. Needs real Docker + creds + a
  sandbox repo to actually run (#25).
- Third engine `codex` (OpenAI Codex, `@openai/codex`): `franky build --engine codex` runs
  `codex exec --json --dangerously-bypass-approvals-and-sandbox` headless in the container.
  API-key auth (`CODEX_API_KEY` or `OPENAI_API_KEY`); `api.openai.com` is allowlisted only
  when a codex key is present. OAuth/file-based auth is out of scope. The `--engine` CLI
  choice is now derived from the engine registry so it can never drift. Completes #29.
- Per-run economics summary (tokens, est. cost, duration) printed at the end of
  `franky build` and appended to `tasks/<ts>.log`, redacted. Best-effort: unparseable
  usage degrades to "unknown" and never fails the run; cost is always labeled an
  estimate (#26).
- Always-on rootless Docker-in-Docker: every task container runs its own rootless Docker
  daemon, so the agent can `docker build`, `docker compose up` test infra, and run
  testcontainers inside the sandbox - building/testing repos whose suites need local infra.
  No host socket, no `--privileged`; the nested daemon's pulls + builds go through the egress
  proxy and the container registries are added to the default allowlist (#12).
- Best-effort auto-update hint on `franky build`: a tight (~1s), cached check prints a
  one-line stderr hint when a newer release exists, then proceeds - never blocks, never
  re-execs. `FRANKY_NO_UPDATE_CHECK=1` silences it; `FRANKY_AUTO_UPDATE=1` opts in to
  installing for the next run. Dev checkout / offline -> silent (#11).
- `franky update [--force]`: on-demand self-update to the latest published release via the
  detected installer (uv tool / pipx / pip). Dev checkout -> git hint; undetectable installer
  -> manual hint, nonzero exit. Latest-tag fetch via `gh` then REST (`GH_TOKEN` fallback) (#10).
- Release pipeline: `make release VERSION=x.y.z` bumps version, commits, tags, pushes; CI
  publishes wheel + both GHCR images (franky, franky-proxy) + a GitHub Release (#8).
- Default-deny egress proxy (Squid) over a Docker `--internal` network; task container
  reaches only allowlisted hosts via a creds-blind CONNECT proxy (#1).
- CI workflow: pytest across Python 3.10-3.13 + ruff check/format on every PR and push
  to main (#3).

### Changed
- Container hardening profile relaxed (minimally) to support rootless DinD, applied to every
  task: `--security-opt=no-new-privileges` dropped (incompatible with the rootless uid-map
  helpers), `+systempaths=unconfined`, `CAP_SETUID`/`CAP_SETGID` added back on `--cap-drop=ALL`,
  `+/dev/net/tun`; `--memory` 4g->8g (`--memory-swap` pinned, no swap), `--pids-limit`
  512->2048, rootless data root on a size-capped tmpfs. No host socket / no host bind mount
  still hold. See the README security section for the rationale and residual risk (#12).
- Engine abstraction decoupled from pi-specifics: each `Engine` now owns its own missing-creds
  hint (`cred_hint`), so the fail-closed refusal names the resolved engine's vars and shared
  `config.py` no longer imports `PI_PROVIDER_VARS`. Documented the per-engine guardrail-bypass
  invariant (each engine disables its own approval/sandbox because the container is the
  boundary). Part of #29 (the CodexEngine that completes it is in Added above).
