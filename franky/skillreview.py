"""Skill-mode `review-pr` (pure - no I/O, no docker).

`review-pr --skill NAME --skill-policy FILE` runs a team skill instead of Franky's own review
method. The container holds a read token, so the skill cannot post. It puts the exact payloads in
the nonce-fenced sentinel and this module validates them; `cli.py` then posts through the same
host wrapper shapes as every other review.

Everything skill-specific comes from the caller's JSON policy (`SkillPolicy`); nothing here names
a team, a repository or a skill. The ledger convention Franky reads is deliberately small: a JSON
object with `schema`, `reviewed_sha`, `state` (`clean` or `findings`), an optional integer
`round`, and `findings[]` of objects with a string `id`, a `loc` (normally `path:line`), an optional
`status` (absent means `open`; any other value counts as cleared) and the policy's blocking field.

Every refusal is a fixed `SkillError.code`; the payload text never reaches an error message.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from html import escape, unescape

from .config import redact
from .sentinel import InvalidPayload, scan_codex_review, scan_sentinel_json
from .transcript import Transcript

REVIEW_DECISIONS = frozenset({"first-pass", "delta", "second-opinion"})
TERMINAL_DECISIONS = frozenset({"done", "skip", "halt", "author-mode", "not-reviewable"})
LEDGER_STATES = frozenset({"clean", "findings"})
SIDES = frozenset({"LEFT", "RIGHT"})
SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\[bot\]$")
_LOC_RE = re.compile(r"^[^\s`<>]+:[1-9][0-9]*$")
# Any ledger loc: one short line. Only a `_LOC_RE` loc anchors a thread; others (a PR-description
# finding) are kept but never anchored.
_LEDGER_LOC_RE = re.compile(r"^[^\x00-\x1f\x7f`<>]{1,200}$")
# A repo-relative path that is inert inside a markdown code span and an HTML attribute. Route
# folders such as `[id]`, `(group)` and `$slug` must anchor; no whitespace, so `_LOC_RE` can bind it.
_PATH_RE = re.compile(r"^[^\s\x00-\x1f\x7f`<>\\\"'&/][^\s\x00-\x1f\x7f`<>\\\"'&]*$")
MAX_REASON_CHARS = 300
MAX_PATH_CHARS = 300
MAX_RESOLVE = 100
MAX_REPLIES = 50
# GitHub refuses a review body over 65,536 characters; the policy may only lower the cap.
GITHUB_BODY_LIMIT = 65000
MAX_REPLY_CHARS = 2000  # the host wrapper refuses a longer reply body


class SkillError(ValueError):
    """A refusal with a fixed machine code; nothing from the payload is in the message."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SkillPolicy:
    ledger_schema: str
    ledger_summary_marker: str
    max_body_chars: int
    max_comments: int
    max_comment_chars: int
    bot_login: str
    allow_ledger_update: bool = False
    blocking_field: str = "sev"
    blocking_values: tuple[str, ...] = ("blocking",)
    cleared_statuses: tuple[str, ...] = ("fixed", "resolved", "wontfix")
    open_statuses: tuple[str, ...] = ("open",)
    hold_field: str | None = None


def is_bot_login(login: object, policy: SkillPolicy) -> bool:
    """REST identity: the full `slug[bot]` login, case-insensitive, nothing stripped."""
    return isinstance(login, str) and login.lower() == policy.bot_login.lower()


def is_bot_user(user: object, policy: SkillPolicy) -> bool:
    """A REST `user` object: type Bot AND the exact full login."""
    return (
        isinstance(user, dict)
        and user.get("type") == "Bot"
        and is_bot_login(user.get("login"), policy)
    )


def is_bot_author(author: object, policy: SkillPolicy) -> bool:
    """A GraphQL author. GraphQL reports a bot's login without `[bot]`, so that suffix is the
    only difference allowed; the typename must be Bot."""
    if not isinstance(author, dict) or author.get("__typename") != "Bot":
        return False
    login = author.get("login")
    return isinstance(login, str) and login.lower() + "[bot]" == policy.bot_login.lower()


def _int(raw: dict, key: str, low: int, high: int) -> int:
    value = raw.get(key)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"skill policy: {key} must be an integer from {low} to {high}")
    return value


def _str(raw: dict, key: str, cap: int = 200) -> str:
    value = raw.get(key)
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > cap
    ):
        raise ValueError(f"skill policy: {key} must be a non-empty trimmed string")
    return value


_REQUIRED = (
    "ledger_schema",
    "ledger_summary_marker",
    "max_body_chars",
    "max_comments",
    "max_comment_chars",
    "bot_login",
)
_OPTIONAL = (
    "allow_ledger_update",
    "blocking_field",
    "blocking_values",
    "cleared_statuses",
    "open_statuses",
    "hold_field",
)


def parse_policy(raw: object) -> SkillPolicy:
    """Validate the caller's policy object strictly: unknown, missing or mistyped keys refuse."""
    if not isinstance(raw, dict):
        raise ValueError("skill policy must be a JSON object")
    unknown = sorted(set(raw) - set(_REQUIRED) - set(_OPTIONAL))
    if unknown:
        raise ValueError(f"skill policy: unknown key(s): {', '.join(unknown)[:200]}")
    missing = [k for k in _REQUIRED if k not in raw]
    if missing:
        raise ValueError(f"skill policy: missing key(s): {', '.join(missing)}")
    login = _str(raw, "bot_login", 60)
    if not _LOGIN_RE.match(login):
        raise ValueError("skill policy: bot_login must be a full `slug[bot]` login")
    allow = raw.get("allow_ledger_update", False)
    if not isinstance(allow, bool):
        raise ValueError("skill policy: allow_ledger_update must be a boolean")
    field_name = _str(raw, "blocking_field", 40) if "blocking_field" in raw else "sev"
    values = raw.get("blocking_values", ["blocking"])
    if (
        not isinstance(values, list)
        or not values
        or len(values) > 10
        or not all(isinstance(v, str) and v and len(v) <= 40 for v in values)
    ):
        raise ValueError("skill policy: blocking_values must be 1-10 short strings")
    sets = {}
    for key, default in (
        ("cleared_statuses", ["fixed", "resolved", "wontfix"]),
        ("open_statuses", ["open"]),
    ):
        vals = raw.get(key, default)
        if (
            not isinstance(vals, list)
            or not 1 <= len(vals) <= 10
            or not all(isinstance(v, str) and v and len(v) <= 40 for v in vals)
        ):
            raise ValueError(f"skill policy: {key} must be 1-10 short strings")
        sets[key] = tuple(vals)
    if set(sets["cleared_statuses"]) & set(sets["open_statuses"]):
        raise ValueError("skill policy: cleared_statuses and open_statuses overlap")
    return SkillPolicy(
        ledger_schema=_str(raw, "ledger_schema", 100),
        ledger_summary_marker=_str(raw, "ledger_summary_marker", 100),
        max_body_chars=_int(raw, "max_body_chars", 1000, GITHUB_BODY_LIMIT),
        max_comments=_int(raw, "max_comments", 0, 50),
        max_comment_chars=_int(raw, "max_comment_chars", 100, GITHUB_BODY_LIMIT),
        bot_login=login,
        allow_ledger_update=allow,
        blocking_field=field_name,
        blocking_values=tuple(values),
        cleared_statuses=sets["cleared_statuses"],
        open_statuses=sets["open_statuses"],
        hold_field=_str(raw, "hold_field", 40) if "hold_field" in raw else None,
    )


def parse_policy_text(text: str) -> SkillPolicy:
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ValueError("skill policy is not valid JSON") from exc
    return parse_policy(raw)


# --- ledger blocks -------------------------------------------------------------------------

_BLOCK_RE = re.compile(
    r"<details>\s*<summary>(?P<summary>[^<]*)</summary>\s*```json\s*(?P<json>.*?)\s*```\s*</details>",
    re.DOTALL,
)
_SUMMARY_RE = re.compile(r"<summary>([^<]*)</summary>")
_BODY_SUMMARY_RE = re.compile(r"<summary\b[^<>]*>([^<]*)", re.IGNORECASE)
_LEGACY_BLOCK_RE = re.compile(
    r"<details\b[^<>]*>\s*<summary\b[^<>]*>(?P<summary>[^<]*)</summary\s*>\s*"
    r"(?P<fence>`{3,}|~{3,})[ \t]*json\s*(?P<json>.*?)\s*(?P=fence)[`~]*\s*</details\s*>",
    re.IGNORECASE | re.DOTALL,
)
_DETAILS_OR_CODE_RE = re.compile(
    r"(?P<code>`+)[^`]*(?P=code)|(?P<tag></?details\b[^<>]*>)", re.IGNORECASE
)
_JSON_MARKUP = str.maketrans({c: f"\\u{ord(c):04x}" for c in "<>&`"})


def _marked(body: str, marker: str) -> int:
    return sum(marker in unescape(summary) for summary in _BODY_SUMMARY_RE.findall(body))


def ledger_block(body: str, marker: str) -> dict:
    """The one ledger object a body carries, or SkillError("skill_body_block").

    Exactly one `<summary>` may contain `marker`, and that `<details>` block must hold a json
    fence that parses to an object. Other `<details>` blocks are none of our business."""
    # Read existing reviews with the original grammar so a new body check cannot
    # hide open findings from an older review.
    summaries = _SUMMARY_RE.findall(body)
    matches = list(_BLOCK_RE.finditer(body))
    marked = sum(marker in summary for summary in summaries)
    blocks = [m for m in matches if marker in m.group("summary")]
    if not marked:
        marked = sum(marker in unescape(summary) for summary in summaries)
        blocks = [m for m in matches if marker in unescape(m.group("summary"))]
    if marked != 1 or len(blocks) != 1:
        raise SkillError("skill_body_block")
    try:
        obj = json.loads(blocks[0].group("json"))
    except (ValueError, RecursionError) as exc:
        raise SkillError("skill_body_block") from exc
    if not isinstance(obj, dict):
        raise SkillError("skill_body_block")
    return obj


def _without_legacy_ledger(body: str, policy: SkillPolicy, ledger: dict) -> str:
    """Remove at most one matching legacy block, keeping unrelated details and prose."""
    marker = policy.ledger_summary_marker
    marked = _marked(body, marker)
    candidate = None
    for block in _LEGACY_BLOCK_RE.finditer(body):
        has_marker = marker in unescape(block.group("summary"))
        try:
            obj = json.loads(block.group("json"))
        except (ValueError, RecursionError) as exc:
            if has_marker:
                raise SkillError("skill_body_block") from exc
            continue
        if not has_marker and not (
            isinstance(obj, dict) and obj.get("schema") == policy.ledger_schema
        ):
            continue
        if candidate is not None or obj != ledger:
            raise SkillError("skill_body_block")
        candidate = block
    if candidate is None:
        if marked:
            raise SkillError("skill_body_block")
        return body
    if marked != int(marker in unescape(candidate.group("summary"))):
        raise SkillError("skill_body_block")
    depth = 0
    prefix = _LEGACY_BLOCK_RE.sub("", body[: candidate.start()])
    for match in _DETAILS_OR_CODE_RE.finditer(prefix):
        if tag := match.group("tag"):
            depth = max(0, depth + (-1 if tag.startswith("</") else 1))
    if depth:
        raise SkillError("skill_body_block")
    return body[: candidate.start()] + body[candidate.end() :]


def _render_ledger(ledger: dict, marker: str, secrets: list[str]) -> str:
    # Check logical strings before JSON serialization can conceal a secret behind escapes.
    remaining = [ledger]
    while remaining:
        value = remaining.pop()
        if isinstance(value, dict):
            remaining.extend(value)
            remaining.extend(value.values())
        elif isinstance(value, list):
            remaining.extend(value)
        elif isinstance(value, str) and any(secret and secret in value for secret in secrets):
            raise SkillError("skill_body_block")
    encoded = json.dumps(ledger, separators=(",", ":"), allow_nan=False).translate(_JSON_MARKUP)
    block = f"<details><summary>{escape(marker)}</summary>\n\n```json\n{encoded}\n```\n</details>"
    if redact(block, secrets) != block or redact(marker, secrets) != marker:
        raise SkillError("skill_body_block")
    return block


def finding_state(finding: dict, policy: SkillPolicy) -> str | None:
    """ "open", "cleared", or None for a status in neither set (compared exactly, case matters).
    A missing status is open."""
    status = finding.get("status")
    if status is None or status in policy.open_statuses:
        return "open"
    return "cleared" if status in policy.cleared_statuses else None


def validate_ledger(ledger: object, policy: SkillPolicy, pinned_sha: str) -> dict:
    """Schema, pinned sha, state and state/findings consistency; returns the ledger."""
    if not isinstance(ledger, dict) or ledger.get("schema") != policy.ledger_schema:
        raise SkillError("skill_ledger_schema")
    sha = ledger.get("reviewed_sha")
    if not isinstance(sha, str) or sha.lower() != pinned_sha.lower():
        raise SkillError("skill_ledger_sha")
    if "round" in ledger and (type(ledger["round"]) is not int or ledger["round"] < 1):
        raise SkillError("skill_ledger_round")
    findings = ledger.get("findings")
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        raise SkillError("skill_ledger_findings")
    ids = [f.get("id") for f in findings]
    if not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        raise SkillError("skill_ledger_findings")
    for f in findings:
        if not isinstance(f.get("loc"), str) or not _LEDGER_LOC_RE.match(f["loc"]):
            raise SkillError("skill_ledger_findings")
        if finding_state(f, policy) is None:
            raise SkillError("skill_ledger_findings")
    if ledger.get("state") not in LEDGER_STATES:
        raise SkillError("skill_ledger_state")
    n_open = sum(finding_state(f, policy) == "open" for f in findings)
    if (ledger["state"] == "clean") != (n_open == 0):
        raise SkillError("skill_ledger_state")
    return ledger


def ledger_counts(ledger: dict, policy: SkillPolicy) -> tuple[int, int]:
    """(open, blocking) finding counts; blocking = open findings whose policy field matches."""
    live = [f for f in ledger.get("findings") or [] if finding_state(f, policy) == "open"]
    blocking = [f for f in live if f.get(policy.blocking_field) in policy.blocking_values]
    return len(live), len(blocking)


# --- sentinel payload ----------------------------------------------------------------------


@dataclass
class SkillPayload:
    kind: str  # "review" | "terminal"
    decision: str
    ledger: dict | None = None
    body: str | None = None  # the review body, final text (redacted, neutralized, footer)
    comments: list[dict] | None = None  # final text
    resolve: list[str] | None = None
    replies: list[dict] | None = None  # {comment_id, body} final text
    update: dict | None = None  # {review_id, body} final text
    reason: str = ""
    prior_review_id: int | None = None


def parse_skill_payload(output: str | Transcript, nonce: str, *, engine: str) -> dict | None:
    """None when no sentinel block is present; `skill_payload_json` when one holds bad JSON."""
    try:
        if engine == "codex":
            return scan_codex_review(output, nonce, strict=True)
        return scan_sentinel_json(output, "REVIEW", nonce, strict=True)
    except InvalidPayload:
        raise SkillError("skill_payload_json") from None


def neutralize(text: str) -> str:
    """No HTML comment may open in anything we post: a forged marker could steer a reconcile."""
    return text.replace("<!--", "&lt;!--")


def _final(text: object, secrets: Iterable[str]) -> str:
    if not isinstance(text, str):
        raise SkillError("skill_payload_shape")
    return neutralize(redact(text, list(secrets)))


def _pos(v: object) -> int | None:
    return v if type(v) is int and v >= 1 else None


def build_payload(
    raw: object,
    policy: SkillPolicy,
    pinned_sha: str,
    secrets: Iterable[str],
    footer: str = "",
) -> SkillPayload:
    """Validate the agent's payload; fail closed with a SkillError and post nothing."""
    secrets = list(secrets)
    if not isinstance(raw, dict):
        raise SkillError("skill_payload_missing")
    kind = raw.get("kind")
    decision = raw.get("decision")
    if kind == "terminal":
        if decision not in TERMINAL_DECISIONS:
            raise SkillError("skill_payload_shape")
        reason = raw.get("reason")
        prior = raw.get("prior_ledger_review_id")
        if not isinstance(reason, str) or (prior is not None and _pos(prior) is None):
            raise SkillError("skill_payload_shape")
        return SkillPayload(
            "terminal",
            decision,
            reason=redact(reason.strip(), secrets)[:MAX_REASON_CHARS],
            prior_review_id=prior,
        )
    if kind != "review" or decision not in REVIEW_DECISIONS:
        raise SkillError("skill_payload_shape")

    ledger = validate_ledger(raw.get("ledger"), policy, pinned_sha)
    review, update = raw.get("review"), raw.get("ledger_update")
    if review is not None and update is not None:
        raise SkillError("skill_update_with_review")
    if update is not None and not policy.allow_ledger_update:
        raise SkillError("skill_update_refused")

    def checked_body(text: object) -> str:
        if not isinstance(text, str):
            raise SkillError("skill_body_block")
        marker = policy.ledger_summary_marker
        prose = _final(_without_legacy_ledger(text, policy, ledger), secrets).strip()
        # Place the block first so surrounding prose cannot hide it inside a code fence.
        final = "\n\n".join(
            part for part in (_render_ledger(ledger, marker, secrets), prose, footer) if part
        )
        if _marked(final, marker) != 1 or ledger_block(final, marker) != ledger:
            raise SkillError("skill_body_block")
        if len(final) > policy.max_body_chars:
            raise SkillError("skill_body_cap")
        return final

    payload = SkillPayload("review", decision, ledger=ledger, resolve=[], replies=[])
    if review is not None:
        if not isinstance(review, dict):
            raise SkillError("skill_payload_shape")
        payload.body = checked_body(review.get("body"))
        comments = review.get("comments", [])
        if not isinstance(comments, list):
            raise SkillError("skill_payload_shape")
        if len(comments) > policy.max_comments:
            raise SkillError("skill_comment_cap")
        payload.comments = []
        for c in comments:
            if not isinstance(c, dict):
                raise SkillError("skill_payload_shape")
            path, line = c.get("path"), _pos(c.get("line"))
            side = c.get("side", "RIGHT")
            if (
                not isinstance(path, str)
                or not path
                or len(path) > MAX_PATH_CHARS
                or not _PATH_RE.match(path)
                or ".." in path.split("/")
                or redact(path, secrets) != path
            ):
                raise SkillError("skill_payload_shape")
            if line is None or side not in SIDES or not isinstance(c.get("body"), str):
                raise SkillError("skill_payload_shape")
            text = _final(c["body"], secrets)
            if not text.strip():
                raise SkillError("skill_payload_shape")
            if len(text) > policy.max_comment_chars:
                raise SkillError("skill_comment_cap")
            payload.comments.append({"path": path, "line": line, "side": side, "body": text})
    if update is not None:
        if not isinstance(update, dict) or _pos(update.get("review_id")) is None:
            raise SkillError("skill_payload_shape")
        body = checked_body(update.get("body"))
        payload.update = {"review_id": update["review_id"], "body": body}

    resolve = raw.get("resolve", [])
    if (
        not isinstance(resolve, list)
        or len(resolve) > MAX_RESOLVE
        or not all(isinstance(i, str) and i and len(i) <= 100 for i in resolve)
    ):
        raise SkillError("skill_payload_shape")
    payload.resolve = list(dict.fromkeys(resolve))
    replies = raw.get("replies", [])
    if not isinstance(replies, list) or len(replies) > MAX_REPLIES:
        raise SkillError("skill_payload_shape")
    for r in replies:
        if not isinstance(r, dict) or _pos(r.get("comment_id")) is None:
            raise SkillError("skill_payload_shape")
        payload.replies.append(
            {"comment_id": r["comment_id"], "body": _final(r.get("body"), secrets)}
        )
    return payload


def fold_comments(
    body: str, comments: list[dict], footer: str, policy: SkillPolicy, ledger: dict
) -> str:
    """Body-only fallback when GitHub rejects the inline anchors: the comments join the body,
    ahead of the footer. Raises SkillError when the result is not exactly one ledger block equal
    to `ledger`, or no longer fits its cap."""
    if footer and body.endswith(footer):
        body = body[: -len(footer)].rstrip()
    extra = "\n\n".join(
        f"- `{c['path']}:{int(c['line'])}`: " + neutralize(c["body"]).replace("<", "&lt;")
        for c in comments
    )
    final = f"{body}\n\n{extra}" + (f"\n\n{footer}" if footer else "")
    if ledger_block(final, policy.ledger_summary_marker) != ledger:
        raise SkillError("skill_body_block")
    if len(final) > policy.max_body_chars:
        raise SkillError("skill_body_cap")
    return final


# --- prior ledger, resolve and reply selection ---------------------------------------------


def _review_sort_key(r: dict) -> tuple:
    return (str(r.get("submitted_at") or ""), r.get("id") if type(r.get("id")) is int else 0)


def bot_ledger_reviews(reviews: list, policy: SkillPolicy) -> list[tuple[dict, dict]]:
    """The bot's own reviews that hold exactly one valid ledger block of the schema, oldest
    first, as (review, ledger). The author must be a REST Bot with the exact full login."""
    out = []
    for r in sorted((r for r in reviews if isinstance(r, dict)), key=_review_sort_key):
        if not is_bot_user(r.get("user"), policy):
            continue
        try:
            led = ledger_block(str(r.get("body") or ""), policy.ledger_summary_marker)
        except SkillError:
            continue
        if led.get("schema") == policy.ledger_schema:
            out.append((r, led))
    return out


def _loc(finding: dict) -> tuple[str, int] | None:
    loc = finding.get("loc")
    if not isinstance(loc, str) or not _LOC_RE.match(loc):
        return None
    path, _sep, line = loc.rpartition(":")
    return path, int(line)


def cleared_locs(
    prior: dict | None, new: dict, policy: SkillPolicy, exclude: Iterable[str] = ()
) -> set[tuple[str, int]]:
    """(path, line) anchors a thread may be resolved for.

    The anchor must be the `loc` of exactly ONE open finding of the prior ledger outside
    `exclude` (bound findings have their own thread), and that finding must be present in the
    new ledger with a cleared status. A finding the new ledger drops is not cleared. Anything
    ambiguous is absent."""
    if prior is None:
        return set()
    skip = set(exclude)
    now = {f.get("id"): f for f in new.get("findings") or [] if isinstance(f, dict)}
    seen: dict[tuple[str, int], list[bool]] = {}
    for f in prior.get("findings") or []:
        if not isinstance(f, dict) or finding_state(f, policy) != "open" or _loc(f) is None:
            continue
        if f.get("id") in skip:
            continue
        cur = now.get(f.get("id"))
        seen.setdefault(_loc(f), []).append(
            cur is not None and finding_state(cur, policy) == "cleared"
        )
    return {loc for loc, flags in seen.items() if flags == [True]}


def prior_settled(priors: list[dict], new: dict, policy: SkillPolicy) -> bool:
    """True when no finding is still open from the earlier rounds. `priors` are the bot's
    ledgers, oldest first. A finding's latest-known state is the one in the newest ledger that
    lists it, so a finding dropped by an intermediate round stays owed. Every finding whose
    latest-known state is open must be in the new ledger, by id, with a cleared status. No prior
    ledger is fine."""
    latest: dict = {}
    for led in priors:
        for f in led.get("findings") or []:
            if isinstance(f, dict):
                latest[f.get("id")] = f
    now = {f.get("id"): f for f in new.get("findings") or [] if isinstance(f, dict)}
    for fid, f in latest.items():
        if finding_state(f, policy) != "open":
            continue
        cur = now.get(fid)
        if cur is None or finding_state(cur, policy) != "cleared":
            return False
    return True


_PRIOR_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
# Stricter than _LOC_RE: the loc is quoted in a host note, so no free text rides along.
_PRIOR_LOC_RE = re.compile(r"^[A-Za-z0-9_./@+-]{1,200}:[1-9][0-9]{0,6}$")
MAX_PRIOR_OPEN = 20


def open_prior_findings(priors: list[dict], policy: SkillPolicy) -> list[tuple[str, str | None]]:
    """(id, loc) of findings whose latest-known state is open (same rule as `prior_settled`).
    Feeds the PROMPT only, never an approval decision. Malformed history is skipped, unsafe ids
    are dropped, a bad loc is None."""
    latest: dict = {}
    for led in priors:
        findings = led.get("findings") if isinstance(led, dict) else None
        for f in findings if isinstance(findings, list) else []:
            if isinstance(f, dict) and isinstance(f.get("id"), str):
                latest[f["id"]] = f
    out: list[tuple[str, str | None]] = []
    for fid, f in latest.items():
        if not _PRIOR_ID_RE.match(fid) or finding_state(f, policy) != "open":
            continue
        loc = f.get("loc")
        out.append((fid, loc if isinstance(loc, str) and _PRIOR_LOC_RE.match(loc) else None))
    return out[:MAX_PRIOR_OPEN]


def prior_round(priors: list[dict]) -> int | None:
    """The highest integer round of the bot's earlier ledgers (a ledger update keeps an older
    review's timestamp, so the newest review is not always the newest round)."""
    rounds = [
        led.get("round")
        for led in priors
        if isinstance(led, dict) and type(led.get("round")) is int and led["round"] >= 1
    ]
    return max(rounds) if rounds else None


def held(ledger: dict | None, policy: SkillPolicy) -> bool:
    """The ledger carries a non-empty `hold_field` list: the skill asks for a human review.
    Absent or `[]` is not held; any other value is held (fail closed)."""
    if policy.hold_field is None or not isinstance(ledger, dict):
        return False
    value = ledger.get(policy.hold_field, [])
    return not (isinstance(value, list) and not value)


def approval_eligible(payload: SkillPayload, priors: list[dict], policy: SkillPolicy) -> bool:
    """A clean review round may be approved: a review (not terminal) that carries a validated
    body or ledger update, a clean ledger, no open or blocking finding, no inline comment, and no
    earlier open finding left open or dropped (`prior_settled` over every prior bot ledger from a
    successful read of the PR reviews). With a policy `hold_field`, no round approves while this
    round's ledger holds a non-empty hold list. Earlier ledgers are not consulted: clearing a
    flag is the skill's job (it emits an empty list once a human has)."""
    led = payload.ledger or {}
    return (
        payload.kind == "review"
        and (payload.body is not None or payload.update is not None)
        and led.get("state") == "clean"
        and ledger_counts(led, policy) == (0, 0)
        and not payload.comments
        and prior_settled(priors, led, policy)
        and not held(led, policy)
    )


def latest_bot_decision(reviews: list, policy: SkillPolicy) -> dict | None:
    """The bot's newest deciding review (state APPROVED or CHANGES_REQUESTED), else None."""
    mine = [
        r
        for r in sorted((r for r in reviews if isinstance(r, dict)), key=_review_sort_key)
        if is_bot_user(r.get("user"), policy)
        and r.get("state") in ("APPROVED", "CHANGES_REQUESTED")
    ]
    return mine[-1] if mine else None


def add_signoff(
    body: str, text: str, footer: str, policy: SkillPolicy, ledger: dict, secrets: Iterable[str]
) -> str:
    """The sign-off paragraph joins the body ahead of the footer. Redacted and neutralized like
    every posted text; raises SkillError when the result is not exactly the one ledger block or
    no longer fits its cap."""
    if footer and body.endswith(footer):
        body = body[: -len(footer)].rstrip()
    final = f"{body}\n\n{_final(text, secrets)}" + (f"\n\n{footer}" if footer else "")
    if ledger_block(final, policy.ledger_summary_marker) != ledger:
        raise SkillError("skill_body_block")
    if len(final) > policy.max_body_chars:
        raise SkillError("skill_body_cap")
    return final


def bot_started(node: object, policy: SkillPolicy) -> bool:
    """A review thread, open or resolved, whose first comment is by the policy's bot."""
    if not isinstance(node, dict):
        return False
    comments = node.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    first = nodes[0] if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) else {}
    return is_bot_author(first.get("author"), policy)


def own_thread(node: object, policy: SkillPolicy) -> bool:
    """An open review thread whose first comment is by the policy's bot."""
    return bot_started(node, policy) and node.get("isResolved") is False


def thread_anchors(node: dict) -> set[tuple[str, int]]:
    """(path, line) anchors of a thread: its current line and its original line. A prior
    ledger's `loc` names the line the comment was posted on, which the current line leaves
    once a fix moves the code, so both count."""
    path = node.get("path")
    if not isinstance(path, str):
        return set()
    lines = (node.get("line"), node.get("originalLine"))
    return {(path, n) for n in lines if type(n) is int and n >= 1}


def ledger_summary(
    payload: SkillPayload, policy: SkillPolicy, pinned_sha: str, review_url: str | None
) -> dict:
    """The result's `ledger` object."""
    if payload.kind == "terminal":
        return {
            "kind": "terminal",
            "decision": payload.decision,
            "state": None,
            "round": None,
            "reviewed_sha": pinned_sha,
            "open": None,
            "blocking": None,
            "review_url": review_url,
            "held": False,
            "reason": payload.reason,
        }
    led = payload.ledger or {}
    n_open, n_blocking = ledger_counts(led, policy)
    rnd = led.get("round")
    return {
        "kind": "review",
        "decision": payload.decision,
        "state": led.get("state"),
        "round": rnd if type(rnd) is int else None,
        "reviewed_sha": pinned_sha,
        "open": n_open,
        "blocking": n_blocking,
        "review_url": review_url,
        "held": held(led, policy),
    }


# --- thread bindings: a prior ledger finding's `comment_url` names its thread -------------------

_DISCUSSION_RE = re.compile(r"#discussion_r([1-9][0-9]{0,19})$")
_THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_=-]{1,100}$")
MAX_PENDING_RESOLVE = 20


def _binding_pairs(ledgers: list[dict]) -> set[tuple[int, str]]:
    """(comment databaseId, finding id) from the `discussion_r<id>` of each finding's
    `comment_url`. Only the bot's PRIOR ledgers bind for a resolve; `reply_bindings` alone also
    reads the new ledger."""
    pairs = set()
    for led in ledgers:
        findings = led.get("findings") if isinstance(led, dict) else None
        for f in findings if isinstance(findings, list) else []:
            url = f.get("comment_url") if isinstance(f, dict) else None
            m = _DISCUSSION_RE.search(url) if isinstance(url, str) else None
            if m and isinstance(f.get("id"), str) and f["id"]:
                pairs.add((int(m.group(1)), f["id"]))
    return pairs


def _split_priors(priors: list[dict]) -> tuple[list[dict], set[str]]:
    """(ledgers usable for write authorization, tainted finding ids). A ledger that lists one
    finding id twice is malformed: it is dropped, and every id it lists is tainted, so no thread
    bound to such a finding is resolved or replied on (dropping the ledger alone could expose an
    older cleared state that it reopened)."""
    good: list[dict] = []
    tainted: set[str] = set()
    for led in priors:
        findings = led.get("findings") if isinstance(led, dict) else None
        ids = [
            f["id"]
            for f in (findings if isinstance(findings, list) else [])
            if isinstance(f, dict) and isinstance(f.get("id"), str)
        ]
        if len(ids) != len(set(ids)):
            tainted.update(ids)
        else:
            good.append(led)
    return good, tainted


def _unique(pairs: set[tuple[int, str]]) -> dict[int, str | None]:
    by_c: dict[int, set[str]] = {}
    by_f: dict[str, set[int]] = {}
    for cid, fid in pairs:
        by_c.setdefault(cid, set()).add(fid)
        by_f.setdefault(fid, set()).add(cid)
    out: dict[int, str | None] = {}
    for cid, fids in by_c.items():
        fid = next(iter(fids))
        out[cid] = fid if len(fids) == 1 and len(by_f[fid]) == 1 else None
    return out


def thread_bindings(priors: list[dict]) -> dict[int, str | None]:
    """Thread first-comment databaseId -> finding id. A comment named by two finding ids, or a
    finding id that names two comments, is ambiguous; a comment bound to a tainted finding (see
    `_split_priors`) or named in a malformed ledger is too. Its value is None: bound, but to
    nothing, so it never falls back to the line rule either."""
    good, tainted = _split_priors(priors)
    out = _unique(_binding_pairs(good))
    for cid, fid in _binding_pairs(priors):
        if fid in tainted:
            out[cid] = None
    return {cid: (None if fid in tainted else fid) for cid, fid in out.items()}


def reply_bindings(
    nodes: list, priors: list[dict], new: dict, policy: SkillPolicy
) -> dict[int, str | None]:
    """The bindings for unresolve and reply only, never for a resolve.

    A prior binding counts only when a usable prior ledger puts the finding's `loc` on one of the
    thread's anchors (a wrong pair the new ledger named last round is a prior binding now), and
    when the new ledger does not pair its comment or its finding with something else.

    The skill learns a thread's `comment_url` one round after it raised the finding, so with
    prior bindings alone round 2 would stay silent. A new pair counts only when no prior ledger
    names its comment or its finding, and when the finding is the one open unbound finding of the
    newest usable prior ledger on the thread's anchors and the thread is the one unbound
    bot-started thread on that finding's `loc`. Anything ambiguous or tainted adds nothing."""
    good, tainted = _split_priors(priors)
    named = _binding_pairs(priors)
    pairs = _binding_pairs([new])
    started = {_first_comment_id(n): thread_anchors(n) for n in nodes if bot_started(n, policy)}
    locs: dict[str, set[tuple[str, int]]] = {}
    for led in good:
        for f in led.get("findings") or []:
            if isinstance(f, dict) and isinstance(f.get("id"), str) and _loc(f) is not None:
                locs.setdefault(f["id"], set()).add(_loc(f))
    out: dict[int, str | None] = {}
    for cid, fid in thread_bindings(priors).items():
        conflict = any((c == cid) != (f == fid) for c, f in pairs)
        on_anchor = locs.get(fid, set()) & started.get(cid, set())
        out[cid] = fid if on_anchor and not conflict else None
    cids = {cid for cid, _fid in named}
    bound = {fid for _cid, fid in named} | tainted
    prior_loc = {
        f["id"]: _loc(f)
        for f in (good[-1].get("findings") or [] if good else [])
        if isinstance(f, dict)
        and isinstance(f.get("id"), str)
        and f["id"] not in bound
        and finding_state(f, policy) == "open"
        and _loc(f) is not None
    }
    anchors = {cid: a for cid, a in started.items() if cid not in cids | {None}}
    for cid, fid in _unique(pairs).items():
        if fid not in prior_loc or cid not in anchors:
            continue
        on_thread = [i for i, loc in prior_loc.items() if loc in anchors[cid]]
        on_loc = [c for c, a in anchors.items() if prior_loc[fid] in a]
        if on_thread == [fid] and on_loc == [cid]:
            out[cid] = fid
    return out


def unbound_open(
    nodes: list, bindings: dict[int, str | None], new: dict, policy: SkillPolicy
) -> int:
    """How many open new-ledger findings name a bot-started thread they got no binding to."""
    started = {_first_comment_id(n) for n in nodes if bot_started(n, policy)}
    still = [f for f in new.get("findings") or [] if finding_state(f, policy) == "open"]
    pairs = _binding_pairs([{"findings": still}])
    return sum(cid in started and bindings.get(cid) != fid for cid, fid in pairs)


def binding_report(priors: list[dict]) -> tuple[int, int]:
    """(ambiguous comment bindings, prior ledgers with duplicate finding ids), for notes."""
    good, _tainted = _split_priors(priors)
    ambiguous = sum(v is None for v in _unique(_binding_pairs(good)).values())
    return ambiguous, len(priors) - len(good)


def _first_comment_id(node: dict) -> int | None:
    comments = node.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    first = nodes[0] if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) else {}
    cid = first.get("databaseId")
    return cid if type(cid) is int and cid > 0 else None


def latest_findings(priors: list[dict], new: dict | None) -> dict[str, dict]:
    """Finding id -> its latest-known finding: the new ledger if it lists it, else the newest
    prior ledger that lists it. Malformed (duplicate-id) prior ledgers are skipped."""
    latest: dict[str, dict] = {}
    for led in [*_split_priors(priors)[0], new or {}]:
        findings = led.get("findings") if isinstance(led, dict) else None
        for f in findings if isinstance(findings, list) else []:
            if isinstance(f, dict) and isinstance(f.get("id"), str):
                latest[f["id"]] = f
    return latest


def resolvable_threads(
    nodes: list, priors: list[dict], new: dict | None, policy: SkillPolicy
) -> set[str]:
    """Ids of the bot's own open threads the host may resolve.

    A bound thread (its first comment is the `comment_url` of exactly one prior finding, and that
    finding names no other comment) resolves when that finding's latest state is cleared; this
    retries across rounds. A thread with no binding falls back to `cleared_locs` (newest usable
    prior ledger against the new one), counting only findings that have no binding: its anchor
    must be the loc of exactly one open prior finding, unbound, now cleared. Either way a thread
    stays open when an open new-ledger finding names it by `comment_url`, or when an open
    new-ledger finding with no binding of its own sits on the thread's anchor (the same issue
    raised again under a new id)."""
    good, tainted = _split_priors(priors)
    bindings = thread_bindings(priors)
    bound = {fid for _cid, fid in _binding_pairs(priors)} | tainted
    latest = latest_findings(priors, new)
    new_open = [
        f
        for f in ((new or {}).get("findings") or [])
        if isinstance(f, dict) and finding_state(f, policy) == "open"
    ]
    # Fail closed only (never a binding): a thread an open new-ledger finding names stays open.
    named_open = {
        cid
        for cid, fid in _binding_pairs([new or {}])
        if finding_state(latest[fid], policy) == "open"
    }
    open_locs = {_loc(f) for f in new_open if f.get("id") not in bound} - {None}
    prior = good[-1] if good else {}
    fallback = cleared_locs(prior or None, new or {}, policy, exclude=bound)
    # A thread's two anchors must name one prior finding between them, else it is ambiguous.
    prior_open = {
        _loc(f)
        for f in prior.get("findings") or []
        if isinstance(f, dict) and f.get("id") not in bound and finding_state(f, policy) == "open"
    } - {None}
    # Every unbound finding ever open at a loc, in any usable ledger: a thread whose resolve
    # failed after its finding cleared can still match the one finding it was raised for.
    history: dict[tuple[str, int], set[str]] = {}
    for led in good:
        for f in led.get("findings") or []:
            if (
                isinstance(f, dict)
                and isinstance(f.get("id"), str)
                and f["id"] not in bound
                and finding_state(f, policy) == "open"
                and _loc(f) is not None
            ):
                history.setdefault(_loc(f), set()).add(f["id"])
    out = set()
    for n in nodes:
        if not own_thread(n, policy) or not isinstance(n.get("id"), str):
            continue
        cid = _first_comment_id(n)
        anchors = thread_anchors(n)
        if cid is None or cid in named_open or anchors & open_locs:
            continue
        if cid in bindings:
            fid = bindings[cid]
            if fid is not None and finding_state(latest[fid], policy) == "cleared":
                out.add(n["id"])
        elif len(anchors & prior_open) == 1 and anchors & fallback:
            out.add(n["id"])
        else:
            fids = set().union(*(history.get(a, set()) for a in anchors))
            fid = next(iter(fids)) if len(fids) == 1 else None
            if fid in latest and finding_state(latest[fid], policy) == "cleared":
                out.add(n["id"])
    return out


def update_needs_new_review(
    target: dict | None, new: dict | None, priors: list[dict], policy: SkillPolicy
) -> bool:
    """A ledger PUT replaces the target review's ledger. It must not erase a binding: post a new
    review instead when the new ledger drops any `comment_url` the target lists, or when this
    round clears a bound finding (its resolve may still fail and need the history)."""

    def urls(led: dict | None) -> set[str]:
        findings = led.get("findings") if isinstance(led, dict) else None
        return {
            f["comment_url"]
            for f in (findings if isinstance(findings, list) else [])
            if isinstance(f, dict) and isinstance(f.get("comment_url"), str)
        }

    if urls(target) - urls(new):
        return True
    bound = {fid for fid in thread_bindings(priors).values() if fid is not None}
    return any(
        isinstance(f, dict) and f.get("id") in bound and finding_state(f, policy) == "cleared"
        for f in ((new or {}).get("findings") or [])
    )


def _last_by_person(node: dict) -> bool:
    """The thread's last comment is by a non-Bot author (a person is discussing it). Anything
    malformed counts as a person, so the host never forces or adds that resolve."""
    last = node.get("last")
    nodes = last.get("nodes") if isinstance(last, dict) else None
    tail = nodes[0] if isinstance(nodes, list) and len(nodes) == 1 else None
    author = tail.get("author") if isinstance(tail, dict) else None
    return not (isinstance(author, dict) and author.get("__typename") == "Bot")


def pending_resolves(
    nodes: list, priors: list[dict], policy: SkillPolicy, new: dict | None = None
) -> list[str]:
    """The bot's own open BOUND threads whose finding's latest state (`new` included) is cleared
    and whose last comment is not by a person. The host resolves them itself after a write, and
    while any exists before a run, the round must write. Line-fallback threads are never pending.
    Safe ids only, sorted."""
    bindings = thread_bindings(priors)
    ids = resolvable_threads(nodes, priors, new, policy)
    return sorted(
        {
            n["id"]
            for n in nodes
            if isinstance(n, dict)
            and n.get("id") in ids
            and _first_comment_id(n) in bindings
            and not _last_by_person(n)
            and _THREAD_ID_RE.match(n["id"])
        }
    )


def _ours(author: object, policy: SkillPolicy) -> bool:
    """Login compared without a `[bot]` suffix and case, plus typename Bot."""
    if not isinstance(author, dict) or author.get("__typename") != "Bot":
        return False
    login = author.get("login")
    norm = policy.bot_login.lower().removesuffix("[bot]")
    return isinstance(login, str) and login.lower().removesuffix("[bot]") == norm


def skill_reply_target(
    node: object, bindings: dict[int, str | None], new: dict, policy: SkillPolicy
) -> int | None:
    """The first-comment databaseId when a skill reply is due, else None: a thread the bot
    started, open or resolved, bound to exactly one finding the NEW ledger lists open. It is due
    every round, whoever wrote the last comment. Anything malformed fails closed."""
    if not bot_started(node, policy) or type(node.get("isResolved")) is not bool:
        return None
    cid = _first_comment_id(node)
    fid = bindings.get(cid) if cid is not None else None
    now = {f.get("id"): f for f in new.get("findings") or [] if isinstance(f, dict)}
    if fid is None or fid not in now or finding_state(now[fid], policy) != "open":
        return None
    return cid


def can_unresolve(node: dict) -> bool:
    """The thread is resolved and its node id is safe to pass on."""
    tid = node.get("id")
    return (
        node.get("isResolved") is True
        and isinstance(tid, str)
        and _THREAD_ID_RE.fullmatch(tid) is not None
    )


MAX_OWN_REPLIES = 50  # threads the bot started that get a reply per round


def postable(body: str, cap: int) -> bool:
    """The text can be sent as one `gh` argument: not blank, within `cap`, no NUL, valid UTF-8."""
    try:
        body.encode()
    except UnicodeEncodeError:
        return False
    return bool(body.strip()) and len(body) <= cap and "\0" not in body


# The id lands in a posted comment in a code span, so it can form no link or mention.
_REPLY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")


def fallback_reply(fid: object, sha: str, secrets: Iterable[str]) -> str:
    """The host's own reply for a due thread the payload left out, final text."""
    safe = isinstance(fid, str) and _REPLY_ID_RE.fullmatch(fid)
    return _final(
        f"Rechecked at {sha[:7]}: still open. Next: fix "
        + (f"finding `{fid}`" if safe else "this finding")
        + " from the latest review, or reply here with the evidence that it is wrong.",
        secrets,
    )


MAX_OTHER_REPLIES = 5  # replies per round on threads someone else started
MAX_OTHER_REPLY_CHARS = 800
_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9])")


def quiet_mentions(text: str) -> str:
    """Every `@name` (code spans too: an unbalanced backtick must not reopen a ping) gets a
    zero-width space after the `@`, so it pings no user or team."""
    return _MENTION_RE.sub("@\u200b", text)


def other_reply_target(node: object, policy: SkillPolicy) -> int | None:
    """The first-comment databaseId when the skill may reply on an open thread someone else
    started (a person or another bot), else None: the bot never resolves such a thread, it may
    only answer in it. No reply when the bot itself wrote the last comment (one reply per turn
    of the discussion). Anything malformed fails closed."""
    if not isinstance(node, dict) or node.get("isResolved") is not False:
        return None
    comments = node.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, dict) else None
    first = nodes[0] if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) else None
    if first is None or not isinstance(first.get("author"), dict):
        return None
    if is_bot_author(first.get("author"), policy):
        return None
    cid = _first_comment_id(node)
    last = node.get("last")
    tails = last.get("nodes") if isinstance(last, dict) else None
    tail = tails[0] if isinstance(tails, list) and len(tails) == 1 else None
    if cid is None or not isinstance(tail, dict) or type(tail.get("databaseId")) is not int:
        return None
    author = tail.get("author")
    if not isinstance(author, dict) or _ours(author, policy):
        return None
    return cid


def cleared_own_threads(nodes: list, priors: list[dict], policy: SkillPolicy) -> list[str]:
    """Ids of the bot's own open threads whose finding a prior ledger already cleared, whoever
    wrote the last comment. The prompt asks the skill to read each one end to end and decide;
    unlike `pending_resolves`, a thread a person answered last is listed too. Safe ids, sorted."""
    ids = resolvable_threads(nodes, priors, None, policy)
    return sorted(i for i in ids if _THREAD_ID_RE.match(i))
