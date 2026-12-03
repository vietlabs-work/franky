# Build and review

`TASK` accepts a GitHub issue URL, `jira KEY`, prose, or `-` for stdin.

```bash
printf '%s\n' 'fix the flaky retry test' | franky build - --repo you/repo
franky build "split this parser" --repo you/repo --plan-first
franky build "fix the flaky retry test" --repo you/repo --retry 2
```

`--plan-first` requests a planning pass before the build. Use `--yes` for non-interactive approval.

Before each build attempt, Franky checks for an open PR on the predicted branch. `--force` skips this idempotency check.

## Build without publishing

```bash
franky build "fix the flaky retry test" --repo you/repo --no-publish --json
```

`build --no-publish` writes nothing to GitHub. The agent clones the repository into `/work/<repo-name>`, cuts `franky/<slug>` from the default-branch tip that Franky pins at start (`base_sha`), commits its work there, and does not push or open a PR. A host caller that holds the write credential takes the commits from the result. Franky never pushes them.

- Supply a read-only `GH_TOKEN`. Franky cannot enforce this: the token is the only thing that stops the agent from pushing.
- A start that cannot resolve the default-branch tip exits `8` before any container runs. `--thread` is refused with exit `2`. The open-PR check is skipped, and a retry never looks for a PR.
- After a clean exit, two networkless, read-only helpers read the task's `/work` volume during the entrypoint's session hold. They mount only that volume, read-only, never HOME, `/tmp`, or the Codex login volume. Git runs with replace refs and every global or system config off. The first helper prints the branch tip and then the raw objects that the bundle will carry (commits with all their headers, trees, blobs). The host scans them for the run's credential values: tokens, keys, and the Basic and Atlassian forms, not the JIRA email. The second helper writes `base_sha..branch` as one git bundle to `<FRANKY_RUNS_DIR>/<job_id>.bundle` (0600), and refuses if the branch moved since the scan. The host reads only the bundle header, which must name that same tip. It never runs git on the container's checkout.
- The scan guards against accidental leaks of exact values only. An encoded or split value passes, so the caller that pushes the bundle must scan for credential patterns.
- Both helpers, their start-up, and their removal share 30 s of the 60 s hold. The bundle step is skipped, and the result is `export_failed`, when less than 10 s remain.
- Status `branch_ready` (exit `0`) returns `branch`, `base_sha`, `head_sha`, and `bundle_path`. The bundle holds exactly `refs/heads/<branch>`. `no_changes`, `export_failed`, `timeout`, and `agent_error` exit `7` or `9`. Helper output never reaches the result; it goes to the run log only. `export_refused` exits `4`. [Automation](automation.md#build---no-publish) lists every field and status.
- Franky deletes the bundle on every outcome except `branch_ready`. Run-record pruning deletes it with its record, so a caller should take it promptly.
- `job resume` and `job replay` refuse these runs, and `job status` never offers a resume.

`iterate` only targets an allowlisted PR from a same-repository `franky/*` branch. Its prompt forbids force pushes, new PRs, and merges.

The `review-pr` prompt tells the agent to inspect only. The host publishes comments or change requests after it rechecks the PR head.

Three flags let the host do more, and all are off by default. All need publishing, so `--no-publish` refuses them.

- `--allow-approve` lets the review be an `APPROVE`. The host picks it from the full finding list: no blocking, Major, or question finding is left open (resolved ones and verified accepted risks do not count, and a prior finding that a threaded re-review leaves out counts as open), no finding was dropped as malformed, and no check failed. Open nits do not block it, and the body never lists a prior nit. Otherwise the review is `COMMENT` or `REQUEST_CHANGES`. `REQUEST_CHANGES` (for an open blocking finding) needs `--allow-approve` and no human sign-off floor (below): only a later approval clears a change request, so a review that cannot approve posts its blocking findings as a `COMMENT`. An accepted risk is a prior finding that a threaded re-review reports as `accepted` with `accepted_by` (a GitHub login). The host keeps it only when that person is not the PR author or a bot, the finding matches exactly one prior handoff finding, and the person's latest review (`APPROVED`, `CHANGES_REQUESTED` or `DISMISSED`) is an `APPROVED` on the reviewed head, not by Franky, with `author_association` `OWNER`, `MEMBER` or `COLLABORATOR`. An App token sees a private org member as `CONTRIBUTOR` or `NONE`: for any such association the host reads `repos/R/collaborators/LOGIN/permission` (once per login) and accepts only `admin`, `maintain` or `write`; a failed read fails closed. That review must be submitted after the review that posted the finding (compared at full precision, strictly after). An unreadable `submitted_at` on any of the person's reviews, or a same-time tie that review ids cannot break, fails closed. If any check fails, or the review list cannot be read, the finding stays `open`. A verified accepted finding above nit adds one body line: `Accepted risk: N finding(s) above nit accepted by @login (approval on this commit).` A review that would be an `APPROVE` is posted as a `COMMENT` when the PR changes a path matched by the reviewed repo's `.github/human-signoff-paths` (read at the PR base commit), changes that file itself or `.github/human-signoff-content`, or when that file or the PR file list cannot be read. A missing file means no floor. The body then says `**Looks good: no findings above nit.** Automated approval is off for this PR. A human must approve it, because` and one of: `<path> matches <rule> in .github/human-signoff-paths` (the first matched path, the rule as written, and `(and N more files)` when others match), `it changes .github/human-signoff-paths`, or `the sign-off list or the PR file list could not be read`. The result `signoff` object carries the same facts: `reason` (`match`, `list_changed` or `unreadable`; skill mode adds `content` and `too_many`), `path`, `rule` and `more`. It is present only when the floor turned an `APPROVE` into a `COMMENT`. The same floor turns a would-be `REQUEST_CHANGES` into a `COMMENT`, with no sign-off paragraph and no `signoff` field. Globs are gitignore-style: `*`, `?`, `**`, a leading `/` anchors, a trailing `/` marks a directory, `!` negates (the last match wins) and `#` starts a comment, with no `[...]` classes. The caller must enforce branch protection, and that protection must dismiss stale approvals on push: a push can land between Franky's last head check and the POST.
- If an `APPROVE` gets HTTP 422 with inline comments, the host retries once as a body-only `APPROVE`. If an `APPROVE` is refused (a wrapper line starting `GitHub wrapper refused:` or `(HTTP 422)`), it posts a `COMMENT` instead. If the outcome is uncertain (timeout, other failure, unreadable reply), it first lists the PR's reviews (`gh api repos/OWNER/REPO/pulls/N/reviews?per_page=100 --paginate --slurp`, read twice a short time apart) for a review on the same commit with the body marker `<!-- bot-review:ID -->`, which only an `APPROVE` body carries. Found: it reports that review. Absent on both reads: it posts one `COMMENT`. If a read failed, or the head moved while an `APPROVE` may be on the PR, it posts nothing and ends with status `publish_uncertain` (non-zero exit, no `review_event`), so the caller must look at the PR before acting. The result `review_event` is the event actually posted.
- `--resolve-fixed` (needs `--thread`) resolves the review threads of findings the re-review marked `resolved`, after the review posts and only if the PR head did not move. A thread matches only if it is open, its first comment is by the publishing bot (the login in the POST response, without `[bot]`), and it starts with a `**Label: title**` heading Franky wrote (any severity label). A finding picks the matching threads on its own file first, then falls back to the bot's open threads anywhere by title, because the model can report a prior finding under another file. Zero or several matches skip the finding, and so does a new or open finding with the same file and title (same title in the fallback). A thread with any open finding is never resolved. If the publishing login is unknown, or more than 5 pages of threads exist, nothing is resolved. A failure is logged and never fails the run. The result `threads_resolved` counts the threads resolved.
- `--reply-prior` (needs `--thread`) posts one reply `Still open at SHA7: evidence` (evidence capped at 600 characters) on each matched thread whose finding is `open`, using the same match and the same single thread read as `--resolve-fixed`. It replies only when the thread has no reply yet or a human posted last, never after a bot's reply (ours or another), and never when the thread data is malformed. A failure is logged and never fails the run. The result `threads_replied` counts the replies.

Review layout. Each finding has `evidence` (file:line and a concrete trigger), `impact` and `fix`; an inline comment shows them as **Evidence**, **Why it matters** and **Suggestion** under the `**Label: title**` heading. The review body shows only a headline (`Review of SHA7: N findings (B blocking, M major, Q question).` plus the summary; a zero major or question count is left out). Everything else is collapsed: findings with no line, "Since the last review" (`Fixed` / `Still open` / `Accepted risk (by @login)`), "What I verified" and failed checks. A threaded re-review adds `Follows [the previous review](URL).`, using the review URL stored in the thread handoff. The optional `verified` list (up to 8 `{claim, evidence, status}`) records checked PR-description claims; a contradicted claim must also be a finding. A finding with only the legacy `body` still renders as before. The body ends with `<sub>Automated review by Franky</sub>`. Set `FRANKY_REVIEW_FOOTER` to post your own line instead, up to 500 characters and posted as is, or set it empty to post no footer. A longer value stops the run at start with a config error (exit 3). The value may hold the literal placeholders `{model}`, `{skill}` and `{version}`; no other `{...}` is read. `{model}` is the model the run used (`FRANKY_MODEL`, else `default`). `{skill}` is the `--skill` name, or `review` for a plain review. `{version}` is `v<n>` of the team plugin that holds the skill, read from the team setup's `MANIFEST.json` (`skills[].plugin`, `installed.<plugin>.version`), and empty when unknown; an empty value drops its separator (` · `, spaces) from the line. Each value keeps only `A-Z a-z 0-9 . _ : / @ + -`, at most 80 characters, else it is dropped. The limit of 500 characters is checked on the raw value at start and again after substitution (a config error, before the container starts).

A nit is posted inline or not at all: it never goes in the review body, and it never takes an inline slot from a Major or Blocking finding. Findings outside the diff or without a line still go to the body.

If `JIRA_CLI` or all of `JIRA_BASE_URL`, `JIRA_EMAIL`, and `JIRA_API_TOKEN` are set on the host (see [JIRA tickets](configuration.md#jira-tickets)), `review-pr` also fetches up to 3 JIRA tickets linked in the PR title, branch, or body and gives their text to the reviewer as untrusted data. The credentials never enter the container. Only private repositories are fetched, and tickets with a security level are skipped. The `--json` result lists each ticket in `context_sources` (`ref`, `status`, and a `reason` when it was not included) without its text. Each included ticket also carries its 5 newest comments (800 characters each; comments restricted to a group or role are skipped), and its Scope, Out of Scope and Acceptance criteria sections move to the top before the 4,000-character cut. The list is empty when no key was found, and in frozen `--at-sha` mode, which never fetches tickets. [Skill mode](#skill-mode) fetches and fences tickets the same way.

Scope `GH_TOKEN` permissions because they are the enforced GitHub boundary for the autonomous container.

Use `--expected-head-sha` to reject a changed PR head. Use `--no-publish` for a read-only GitHub run.
`--no-publish --json` returns a `review_body` with the complete rendered findings.
Franky refuses an unpublished body above 8,000 characters or more than 10 findings.
The caller must protect and remove Franky's run files when the review uses private context.

Use `--instructions-file PATH` to keep review instructions out of command arguments.
This mode requires `--no-publish --json` and refuses threads and verbose output.
The file must be a regular UTF-8 file owned by the caller with mode `0600`.
It can contain at most 4,000 characters. The caller must remove it after the run.
Do not combine the file with inline instructions.

## Skill mode

`review-pr --skill NAME --skill-policy FILE` runs a team skill as the review method instead of Franky's own. `NAME` is a skill directory of the profile's `team` setup (`skills/NAME/SKILL.md`). The container holds a read token, so the skill cannot post. It puts the exact payloads in the sentinel; the host validates them against the policy and posts through the same wrapper shapes as any review. Franky knows no skill by name: everything skill-specific comes from the policy file.

```bash
franky review-pr --skill NAME --skill-policy ~/policy.json --thread --expected-head-sha SHA --json -- PR_URL "focus text"
```

- **Caller duty:** in skill mode the container `GH_TOKEN` MUST be read-only. Every write goes through the caller's wrapper; Franky cannot enforce this, the token is the only thing that stops the agent from posting.
- Needs a profile with a `team` setup that holds the skill as `skills/NAME/SKILL.md` with a readable header (else exit `3`). The policy file must not sit inside a profile, setup or bundle input (a setup root or a listed profile file), else exit `3`. `--skill` and `--skill-policy` come together, and `--skill` is refused with `--at-sha`. The event is `COMMENT`, or `APPROVE` for a clean round with `--allow-approve` ([approval](#approval)). `--no-publish` validates and posts nothing. A review round then returns `review_body`: the final text a publish would post (redacted, neutralized, footer, inline comments folded into the body as for a 422 retry, and re-checked against the ledger block and caps; for a quiet round, the update body), next to the `ledger` object. A terminal round has no `review_body`. A body that no longer fits its cap is `skill_payload_invalid`. `--thread` resumes the engine session; the prompt carries no thread handoff block, because the skill reads its own state from the PR.
- The policy file is read on the host and never mounted. It must be a regular file owned by the caller, not writable by others, at most 16 KiB. A refusal names the key, never a value.
- Both `claude` and `codex` see the team setup. The skill is installed natively (`~/.claude/skills/NAME` or `~/.codex/skills/NAME`), and the prompt names the engine-neutral copy `<team dir>/skills/NAME/SKILL.md`. The team directory is HOME-relative like every setup file ([profiles](profiles.md#team-setup)). `opencode` and `pi` get the pointer only.
- The prompt has one short fixed block: the skill and its `SKILL.md` path, `SKILL_DIR`, `CLAUDE_PLUGIN_ROOT` for plugin `P` (`<team dir>/tool/P`), "scripts are data: run them with `bash` or `python3`", "GitHub writes fail here: put the exact payloads in the sentinel", "there is no Jira CLI: read tickets from the FRANKY_TICKET block", the bot login, and the payload shapes. The fenced ticket text from the host (see above) comes after the operator setup, and a run whose ticket keys gave no text says that no ticket context was provided. The container gets `GH_LOGIN` with the login from the policy (not redacted, it is not a secret).

### Approval

A skill round is approvable when all of these hold: it is a review round (not terminal) that carries a body or a `ledger_update` (a round that writes nothing never approves), its ledger is `clean` with no open or blocking finding, it has no inline comment, the PR reviews were readable, and no earlier finding is still open. Every prior ledger of the bot counts: a finding's latest-known state is the one in the newest ledger that lists it, and one that is open there must be in the new ledger (matched by `id`) with a cleared status, so a finding dropped by an intermediate round stays owed. A dropped finding, or an unreadable review list, is not approvable. No prior ledger is fine. With a policy `hold_field`, a held ledger (this round's only) is not approvable. An earlier held ledger does not count: once a human clears the flag on the PR the skill emits an empty list and the same PR can be approved.

For an approvable round the host always computes the human sign-off floor, with or without `--allow-approve`:

- **Paths:** the PR files against `.github/human-signoff-paths` at the PR base commit, as in the `--allow-approve` floor above. A PR that changes that file or `.github/human-signoff-content` is a floor (`list_changed`).
- **Content:** `.github/human-signoff-content` at the base commit holds lines `<glob> <fixed string>` (`#` comments; globs as for the paths file, no `!`). For each changed file whose path (old or new name of a rename) matches a rule glob, the host reads that file at the base and at the head (contents API, 1 MiB cap) and looks for the fixed string. A hit is a floor with reason `content`, the file as `path`, the glob as `rule` and `more` other hits. Any failed or oversized read and a malformed or unreadable rules file count as a floor (`unreadable`). More than 100 matching files is a floor with reason `too_many`, checked before any read; its paragraph says that more than 100 changed files match a rule in `.github/human-signoff-content`, too many to check. A missing file means no content rules.

With a floor the review stays a `COMMENT`, its body gains the "Looks good ... A human must approve it, because ..." paragraph before the footer (`signoff_text`), and the result carries `signoff` (`reason` `match`, `content`, `list_changed`, `too_many` or `unreadable`, `path`, `rule`, `more`). The paragraph must fit the body cap. If the full text does not, a fixed short paragraph without a path is used (`skill_notes` `signoff_text_shortened:1`): "**Looks good: no findings above nit.** A human must approve it, because of the repo's sign-off rules." If even that does not fit, the payload is refused (`skill_payload_invalid`, exit `7`) and nothing is posted. The sign-off reads happen at the PR base commit. Right before an `APPROVE` the host re-reads the live base as well as the head; a moved base is `publish_blocked_stale_head`. A content read that returns 404 on a side the file status says exists (head for added, modified or renamed; base for modified, removed or renamed) counts as `unreadable`, a floor.

With `--allow-approve`, an approvable round without a floor is posted as an `APPROVE` ending with a `<!-- bot-review:<nonce> -->` marker, through the same POST shape (`"event": "APPROVE"`, no comments). The legacy reconcile rules apply: a confirmed refusal (a wrapper refusal line, HTTP 422) posts a `COMMENT` instead (`skill_notes` `approve_refused:1`). Any other failure (timeout, unreadable reply) lists the PR reviews twice for a review of this head with the marker and reports what it finds. If it does not find one, even after two clean reads, the run ends `publish_uncertain` (exit `8`): no COMMENT and no PUT follows, unlike the legacy path, which posts a COMMENT when the review is confirmed absent. The complete body with its marker must fit `max_body_chars`; if only the marker does not fit, the round is posted as a `COMMENT` (`skill_notes` `approve_body_cap:1`).

With `--allow-approve`, every review round that writes a review but does not post an `APPROVE` (open findings, inline comments, a sign-off floor, an unreadable or dropped prior history, a cap) first dismisses the bot's own stale approval, so it cannot stand beside the new review. When the bot's newest `APPROVED` or `CHANGES_REQUESTED` review is an `APPROVED`, the host re-checks the head, then sends `gh api -X PUT repos/<repo>/pulls/<N>/reviews/<id>/dismissals --input -` with stdin `{"message": <DISMISS_MESSAGE in franky/cli.py>, "event": "DISMISS"}` (one fixed text; the caller's wrapper must allow only that exact text). It then posts the round as usual, as a `COMMENT` or the PUT. A failed dismissal (for example branch protection that restricts who may dismiss reviews) adds note `dismiss_failed` and fails closed: the round posts as `REQUEST_CHANGES` (a quiet round as a new `REQUEST_CHANGES` review), so the bot's own approval no longer counts; a later approving round or a human clears it. If the PR reviews cannot be read, the round is posted with note `approval_unverified`, and any earlier approval stays until a human dismisses it. The result carries `dismissed_review_id` when a dismissal succeeded.

Before the run, the host reads the PR reviews and tells the skill, in a host-written prompt note, its own earlier round and the findings still open in it (up to 20, by id and location), so it lists each one with a cleared or open status instead of dropping it. A clean round that still cannot approve because an earlier open finding was left open or dropped carries note `prior_open:1`. This only informs the prompt; approval stays fail closed.

A `ledger_update` may edit only the bot's newest ledger review (else `skill_update_target`). A quiet round that is approvable, has no floor and has `--allow-approve` posts a new `APPROVE` review carrying the update body instead of the PUT. When the update target is an `APPROVED` review, which cannot be edited, or a `DISMISSED` one (an approval that branch protection dismissed after a push, such as a stacked PR whose base moved), the update body is posted as a new review (`COMMENT`, or `APPROVE` under the rule above) instead of failing `skill_update_target`.

### Policy file

A JSON object. Unknown, missing or mistyped keys refuse the run (exit `2`).

| Key | Type | Meaning |
|-----|------|---------|
| `ledger_schema` | string | The ledger object's `schema` must equal it. |
| `ledger_summary_marker` | string | The single `<summary>` of the ledger `<details>` block must contain it. |
| `max_body_chars` | int, 1000 to 65000 | Cap on the final review body. |
| `max_comments` | int, 0 to 50 | Cap on inline comments. |
| `max_comment_chars` | int, 100 to 65000 | Cap on each final inline comment. |
| `bot_login` | string, must end in `[bot]` | The posting identity, the full `slug[bot]` login. The skill uses it instead of `gh api user`. The host matches REST authors (`user.type` is `Bot` and the login equals it, case-insensitive, nothing stripped) and GraphQL thread authors (`__typename` is `Bot` and the login equals it without `[bot]`, which is how GraphQL reports it). |
| `allow_ledger_update` | bool, default `false` | Allow the `ledger_update` shape below. |
| `blocking_field` | string, default `sev` | The finding field that marks a blocking finding. |
| `blocking_values` | 1 to 10 strings, default `["blocking"]` | The values of that field that count as blocking. |
| `open_statuses` | 1 to 10 strings, default `["open"]` | Finding statuses that count as open. A missing `status` is open. |
| `cleared_statuses` | 1 to 10 strings, default `["fixed","resolved","wontfix"]` | Finding statuses that count as cleared. Must not overlap `open_statuses`. |
| `hold_field` | string, optional | A ledger key that holds the round for a human. When this round's ledger has that key with a value other than an empty list, the round never approves, and a `ledger_update` of a held review is posted as a new review instead of an edit. Earlier ledgers are not consulted for approval. Residual risk: the host no longer keeps an earlier hold, so a round whose model output drops the hold list (for example steered by PR text) can approve; carrying a flag forward until a human clears it is the skill's job. Absent means no hold. |

The ledger convention Franky reads is small: an object with `schema`, `reviewed_sha`, `state` (`clean` or `findings`), an optional integer `round` (at least 1), and `findings[]` of objects with a string `id`, a `loc` (normally `path:line`) and an optional `status`. A missing `status` means open. A status in neither `open_statuses` nor `cleared_statuses` refuses the ledger (`skill_ledger_findings`). Status comparison is exact, so case matters. Finding `id` must be a non-empty unique string and `loc` one line of 1 to 200 characters with no control character, backtick, `<` or `>`, else `skill_ledger_findings`. Only a `loc` that matches `^[^\s`<>]+:[1-9][0-9]*$` (`path:line`) can anchor a resolved thread; any other `loc`, such as a PR-description finding, is kept in the ledger and never anchors one.

### Sentinel payloads

The agent ends its output with one `FRANKY_REVIEW_<nonce>_BEGIN{...}FRANKY_REVIEW_<nonce>_END` block, as for any review. One of two shapes:

```json
{"kind": "review", "decision": "first-pass|delta|second-opinion",
 "ledger": {"schema": "...", "round": 1, "reviewed_sha": "<head>", "state": "clean|findings", "findings": []},
 "review": {"body": "...", "comments": [{"path": "a.py", "line": 3, "side": "RIGHT", "body": "..."}]},
 "resolve": ["<thread node id>"],
 "replies": [{"comment_id": 123, "body": "..."}],
 "ledger_update": null}
```

```json
{"kind": "terminal", "decision": "done|skip|halt|author-mode|not-reviewable",
 "reason": "short text", "prior_ledger_review_id": null}
```

A `terminal` payload posts nothing and ends `review_complete` (exit `0`). A `review` payload may carry `review: null` when the decision has nothing new; with `ledger_update` it then edits one earlier review (a quiet round), and without it nothing is posted. `side` defaults to `RIGHT`. `review` and `ledger_update` together are refused.

### Validation

In Codex skill reviews, only the final model message of a completed turn can carry the result. An
oversized event clears any earlier candidate. A later valid model result still works.

The agent supplies review prose and a structured ledger. The host builds one marked ledger block
from that object. Older bodies may include one matching ledger block, which the host replaces.

The host refuses the whole payload and posts nothing on any miss. The result is status `skill_payload_invalid` (exit `7`) and the reason holds one fixed code, never payload text:

| Code | Refused because |
|------|-----------------|
| `skill_payload_missing` | No sentinel. |
| `skill_payload_json` | A sentinel block whose content is not a valid JSON object. |
| `skill_payload_shape` | A wrong type, decision, comment shape or id. A comment `path` must be a repo-relative name (letters, digits and `._@+=~,/-`, no leading `/`, no `..` segment) that redaction leaves unchanged. |
| `skill_ledger_schema`, `skill_ledger_sha`, `skill_ledger_round`, `skill_ledger_findings` | `schema` is not `ledger_schema`, `reviewed_sha` is not the pinned head, `round` is not an int of 1 or more, or `findings` is not a list of objects with unique ids, a valid `loc` and a known status. |
| `skill_ledger_state` | `state` is not `clean` or `findings`, or disagrees with the findings (clean means zero open findings, findings means at least one). |
| `skill_body_block` | The body contains a conflicting, duplicate or malformed ledger block, the ledger contains a known secret, or the final body fails to round-trip exactly one marked ledger. |
| `skill_body_cap`, `skill_comment_cap` | A cap is exceeded. Caps are measured on the FINAL text, after redaction, `<!--` neutralization and the footer. |
| `skill_pending_resolve` | With `--resolve-fixed`, a review round with no review and no ledger update while the bot has a pending thread and no bot ledger is at this head yet. A terminal round is never refused for this. See [what the host posts](#what-the-host-posts). |
| `skill_update_refused`, `skill_update_with_review`, `skill_update_target` | `ledger_update` is not allowed by the policy, is combined with a review, or does not name one of the bot's own ledger reviews on this PR in state `COMMENTED` with none of the approve markers in its body (an `APPROVED` or `DISMISSED` target is replaced by a new review instead). |

Every `<!--` in a body, comment, reply or update becomes `&lt;!--`, so agent text cannot forge the marker that `--allow-approve` reconciliation trusts. Text is redacted with the run's secrets.

### What the host posts

All reads use the read token. Every write goes through the caller's `gh` wrapper, so the caller allowlists these shapes byte for byte (`<repo>`, `<N>`, `<id>`, `<cid>`, `<body>` are values):

| Step | argv | stdin |
|------|------|-------|
| New review | `gh api -X POST repos/<repo>/pulls/<N>/reviews --input -` | `{"event": "COMMENT" or "APPROVE", "body": ..., "commit_id": "<head>", "comments": [...]}` (`APPROVE` only for an [approvable round](#approval) with `--allow-approve`, no comments, body ends with the marker) |
| Ledger update (new, only with `allow_ledger_update`) | `gh api -X PUT repos/<repo>/pulls/<N>/reviews/<id> --input -` | `{"body": ...}` |
| Dismiss a stale approval (`--allow-approve`) | `gh api -X PUT repos/<repo>/pulls/<N>/reviews/<id>/dismissals --input -` | `{"message": <DISMISS_MESSAGE in franky/cli.py>, "event": "DISMISS"}` |
| Resolve (`--resolve-fixed`) | `gh api graphql -f query=<RESOLVE_MUTATION> -F id=<node id>` | none |
| Reply (`--reply-prior`) | `gh api -X POST repos/<repo>/pulls/<N>/comments/<cid>/replies -f body=<body>` | none |

Reads: `repos/<repo>/pulls/<N>/reviews?per_page=100 --paginate --slurp` (existing), `repos/<repo>/pulls/<N>/files?per_page=100 --paginate --slurp` (an approvable round, as in the legacy floor), the contents API for the sign-off files and the changed files they name (host urllib, `GH_TOKEN`), and the review-thread GraphQL read with the extra thread fields `line originalLine` (`SKILL_THREADS_QUERY` in `reviewpr.py`, the existing `THREADS_QUERY` with those two fields added; allowlist it too). A reply body is at most 2,000 characters.

- The head is re-checked immediately before each review write (the POST, the 422 retry, the PUT), once before the thread batch, and every 10 thread writes. A moved head posts nothing more (`publish_blocked_stale_head`).
- After the POST the response `user` must be the bot (type `Bot`, exact login); after the PUT the response `user`, if present, must be. Otherwise resolve and reply are skipped with note `identity_mismatch`. Resolve and reply also need a successful POST or PUT in the same run, or, in a round that writes nothing (a review round with no review and no ledger update, or a terminal `done`), a bot ledger review whose `reviewed_sha` is the pinned head, read with the read token from a REST Bot with the exact login (note `threads_on_head_ledger`). In that case only posted ledgers clear a thread: this round's unposted ledger can keep a thread open, never clear one. Otherwise note `resolve_no_ledger`. A terminal `done` uses that ledger only for the host's own pending resolves: it carries no `resolve` or `replies` list.
- If GitHub rejects the inline anchors (HTTP 422), the host re-checks the head and posts once more with the comments folded into the body, if the body still fits its cap (`skill_notes` gets `anchors_folded:1`).
- `ledger_update` replaces the body of the one review named by `review_id`. That review must be by `bot_login`, on this PR, and already hold a ledger block of `ledger_schema`. The host renders the new ledger block as it does for a new review.
- `--resolve-fixed` and `--reply-prior` (both need `--thread`) act on the payload's own lists, and only when set. A resolve acts only on the bot's own open threads (first comment by the bot). A reply may also go on an open thread someone else started (a person or another bot), at most one per thread, never when the bot wrote the last comment, at most 5 per round (note `reply_over_cap`) and 800 characters each, with every `@name` defused so it pings nobody; the host never resolves such a thread.
- The prompt tells the skill to read every open review thread end to end (all comments, by anyone) before it decides. With `--resolve-fixed`, it also lists each of the bot's own open threads whose finding a prior ledger already cleared, a person's last comment included, and asks the skill to resolve each one whose fix holds and that no later comment disputes, and never to end with a terminal `done` while it lists one.
- **Binding.** A finding's `comment_url` ends in `#discussion_r<id>`. In the bot's PRIOR ledgers (the ledger reviews by the bot, read before the write), that id binds the thread whose first comment has that `databaseId` to the finding. The new ledger never creates a binding. A comment bound to two finding ids, or a finding bound to two comments, is ambiguous and binds nothing (note `binding_ambiguous`). A prior ledger that lists one finding id twice is malformed (note `ledger_duplicate_ids`): it is skipped, and no thread bound to any finding it lists is resolved or replied on.
- **Resolve.** A bound thread is resolved when its finding's latest state is a cleared status: the new ledger if it lists the finding, else the newest prior ledger that does. So the thread follows the finding when its `loc` moves or its comment sits on another file, and a missed resolve is retried in a later round. A thread with no binding falls back to the anchor rule: one of its anchors (`path` with its current `line` or its `originalLine`, so a thread whose code moved still matches) equals the `loc` of exactly one open finding of the newest prior ledger, its two anchors do not name two different open findings, that finding has no binding, and the new ledger lists it with a cleared status. When that fails (for example the clearing round's resolve failed, so the newest prior ledger already lists the finding as cleared), the thread still resolves when exactly one unbound finding was ever open on its anchors across the usable prior ledgers and that finding's latest state is cleared. Either way, a thread stays open when an open new-ledger finding names it by `comment_url`, or when an open new-ledger finding with no binding of its own sits on either of the thread's anchors (the same issue raised again under a new id). Anything else drops the id.
- **Pending resolves.** With `--resolve-fixed`, a pending thread is the bot's own open thread with exactly one binding, whose finding's latest state is cleared, that no open new-ledger finding names, and whose last comment is not by a person (a non-Bot author). A thread on the line fallback is never pending. The host lists pending threads in the prompt and, after every review write, resolves each pending thread itself (counting the new ledger, so a finding cleared in this round too), even when `resolve` leaves it out. A `ledger_update` is posted as a new review instead of the PUT while a thread was pending before the run, when the new ledger drops a `comment_url` the target review lists, or when it clears a bound finding, so a binding and its cleared state are never overwritten. While a thread is pending before the run and no bot ledger is at the current head yet, a review round with no review and no ledger update is refused with `skill_pending_resolve`, because resolve needs a write in the same run. So the write is forced at most once per head: a resolve that keeps failing (a refusing wrapper, a token or login problem) never blocks later rounds. A terminal round is never refused; it gets note `pending_resolve_skipped`. A resolve call that fails leaves the thread open, so it stays pending and a later write retries it. A thread a person commented on last is never added by the host; the agent may still list it in `resolve`, and the normal gate applies. It does force the one write per head: while any own cleared thread is open (a person's last comment included) and no bot ledger is at the current head, a quiet review round is refused with `skill_pending_resolve`.
- **Reply.** A reply is posted only on a thread bound to exactly one finding that the new ledger lists as open, and only when the thread's last comment is not by the bot (a human or another bot posted after it). One reply per thread. A malformed thread gets no reply.
- An id or reply that fails a check is dropped, not posted, and counted in the result's `skill_notes` (`resolve_not_ours`, `resolve_not_cleared`, `resolve_no_ledger`, `identity_mismatch`, `reply_not_due`, `reply_refused`, `reply_over_cap`, `threads_on_head_ledger`, `threads_unreadable`, `ledger_unreadable` for malformed prior ledgers, `ledger_duplicate_ids`, `binding_ambiguous`, `pending_resolve_skipped`).

### Result

The normal review fields appear (`status`, `reviewed_sha`, `review_url`, `review_id`, `review_event`, `threads_resolved`, `threads_replied`). `review_event` is `COMMENT`, `APPROVE` (see [approval](#approval)) or absent. `signoff` appears when the sign-off floor applied to an approvable round, and `dismissed_review_id` when a stale bot approval was dismissed. A result adds:

```json
"ledger": {"kind": "review|terminal", "decision": "delta", "state": "clean|findings|null",
           "round": 2, "reviewed_sha": "<head>", "open": 3, "blocking": 1, "review_url": "...", "held": false}
```

`held` is true when this round's ledger holds a non-empty `hold_field` list (always false without the key, and for a terminal round). `open` counts open findings and `blocking` counts open findings whose `blocking_field` is in `blocking_values`. A terminal `prior_ledger_review_id` is kept only when it names one of the bot's ledger reviews on the PR. A terminal round reports `state`, `round`, `open` and `blocking` as `null`, plus `reason`; its `review_url` is the prior ledger review it named, if any. `skill_notes` lists `code:count` strings when something was dropped. `franky schema` advertises `--skill` and `--skill-policy` on `review-pr`, so a caller can probe for support.
