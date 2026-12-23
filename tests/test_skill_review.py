"""`review-pr --skill`: the policy, payload validation, host posting and the prompt (hermetic)."""

import json
import os

import pytest
from click.testing import CliRunner

from franky import cli, config, prompt, schema, skillreview
from franky.skillreview import SkillError, SkillPolicy
from franky.transcript import MAX_EVENT_CHARS, Transcript

SHA = "a" * 40
BASE = "b" * 40
PR_URL = "https://github.com/me/repo/pull/11"
NONCE = "feedfacecafe0003"
LOGIN = "acme-bot[bot]"
SCHEMA = "acme-ledger:v1"
MARKER = "acme-ledger:v1"


def policy(**over) -> SkillPolicy:
    raw = {
        "ledger_schema": SCHEMA,
        "ledger_summary_marker": MARKER,
        "max_body_chars": 6000,
        "max_comments": 3,
        "max_comment_chars": 400,
        "bot_login": LOGIN,
        "allow_ledger_update": True,
    }
    raw.update(over)
    return skillreview.parse_policy(raw)


def finding(i="f1", loc="app.py:3", status=None, sev="blocking"):
    out = {"id": i, "loc": loc, "sev": sev, "title": "t"}
    if status:
        out["status"] = status
    return out


def ledger(findings=None, state=None, **over):
    findings = [finding()] if findings is None else findings
    if state is None:
        state = "findings" if any(f.get("status", "open") == "open" for f in findings) else "clean"
    out = {"schema": SCHEMA, "round": 1, "reviewed_sha": SHA, "state": state, "findings": findings}
    out.update(over)
    return out


def block(led, marker=MARKER):
    return f"<details><summary>{marker} - round 1</summary>\n\n```json\n{json.dumps(led)}\n```\n</details>"


def review_payload(led=None, body=None, comments=(), **over):
    led = ledger() if led is None else led
    out = {
        "kind": "review",
        "decision": "first-pass",
        "ledger": led,
        "review": {
            "body": body if body is not None else "Lead.\n\n" + block(led),
            "comments": list(comments),
        },
        "resolve": [],
        "replies": [],
        "ledger_update": None,
    }
    out.update(over)
    return out


def build(raw, pol=None, secrets=(), footer="<sub>x</sub>"):
    return skillreview.build_payload(raw, pol or policy(), SHA, secrets, footer)


def code_of(raw, **kw):
    with pytest.raises(SkillError) as exc:
        build(raw, **kw)
    return exc.value.code


# --- policy -------------------------------------------------------------------------------


def test_policy_is_strict():
    base = {
        "ledger_schema": "s",
        "ledger_summary_marker": "m",
        "max_body_chars": 2000,
        "max_comments": 2,
        "max_comment_chars": 200,
        "bot_login": "bot-x[bot]",
    }
    pol = skillreview.parse_policy(base)
    assert (pol.allow_ledger_update, pol.blocking_field, pol.blocking_values) == (
        False,
        "sev",
        ("blocking",),
    )
    assert pol.cleared_statuses == ("fixed", "resolved", "wontfix")
    assert pol.open_statuses == ("open",)
    for bad in (
        {**base, "extra": 1},
        {k: v for k, v in base.items() if k != "bot_login"},
        {**base, "max_comments": True},
        {**base, "max_comments": 51},
        {**base, "max_body_chars": 70000},
        {**base, "bot_login": "not a login"},
        {**base, "bot_login": "bot-x"},
        {**base, "cleared_statuses": []},
        {**base, "open_statuses": ["fixed"]},
        {**base, "allow_ledger_update": "yes"},
        {**base, "blocking_values": []},
        {**base, "ledger_schema": " padded "},
    ):
        with pytest.raises(ValueError):
            skillreview.parse_policy(bad)
    with pytest.raises(ValueError):
        skillreview.parse_policy_text("[1]")
    with pytest.raises(ValueError):
        skillreview.parse_policy_text("{nope")


# --- ledger block and payload --------------------------------------------------------------


def test_ledger_block_needs_exactly_one_marked_block():
    led = ledger()
    assert skillreview.ledger_block("intro\n" + block(led), MARKER) == led
    other = "<details><summary>other</summary>\n\n```json\n{}\n```\n</details>"
    assert skillreview.ledger_block(other + block(led), MARKER) == led
    for body in (
        "no block",
        block(led) + block(led),
        block(led, marker="x"),
        f"<details><summary>{MARKER}</summary>\n\nno fence\n</details>",
        f"<details><summary>{MARKER}</summary>\n\n```json\n{{broken\n```\n</details>",
        f"<details><summary>{MARKER}</summary>\n\n```json\n[1]\n```\n</details>",
    ):
        with pytest.raises(SkillError) as exc:
            skillreview.ledger_block(body, MARKER)
        assert exc.value.code == "skill_body_block"


def test_review_payload_is_built_with_neutralized_redacted_capped_text():
    comment = {"path": "app.py", "line": 3, "side": "RIGHT", "body": "bad <!-- x --> sk-secret"}
    led = ledger()
    body = "Lead <!-- bot-review:1 --> sk-secret\n\n" + block(led)
    payload = build(review_payload(led, body, [comment]), secrets=["sk-secret"])
    assert payload.kind == "review" and payload.ledger == led
    assert "<!--" not in payload.body and "&lt;!-- bot-review:1 -->" in payload.body
    assert "sk-secret" not in payload.body
    assert payload.body.endswith("\n\n<sub>x</sub>")
    assert "<!--" not in payload.comments[0]["body"]
    assert "sk-secret" not in payload.comments[0]["body"]
    assert payload.comments[0]["body"].startswith("bad &lt;!-- x -->")


def test_ledger_must_match_schema_sha_state_and_findings():
    assert code_of(review_payload(ledger(schema="other"))) == "skill_ledger_schema"
    assert code_of(review_payload(ledger(reviewed_sha="b" * 40))) == "skill_ledger_sha"
    assert code_of(review_payload(ledger(state="weird"))) == "skill_ledger_state"
    assert code_of(review_payload(ledger([finding()], state="clean"))) == "skill_ledger_state"
    assert code_of(review_payload(ledger([], state="findings"))) == "skill_ledger_state"
    assert code_of(review_payload(ledger([finding(status="fixed")], state="findings"))) == (
        "skill_ledger_state"
    )
    assert code_of(review_payload(ledger(round=0))) == "skill_ledger_round"
    assert code_of(review_payload({**ledger(), "findings": "x"})) == "skill_ledger_findings"
    # clean with only cleared findings is fine; so is a missing round
    ok = ledger([finding(status="fixed")])
    del ok["round"]
    assert build(review_payload(ok)).ledger["state"] == "clean"


def test_body_cannot_override_the_structured_ledger():
    led = ledger()
    assert code_of(review_payload(led, block(ledger([finding("other")])))) == "skill_body_block"
    assert code_of(review_payload(led, block(led) + block(led))) == "skill_body_block"
    assert code_of(review_payload(led, block(ledger([finding("other")]), "Round 1"))) == (
        "skill_body_block"
    )
    assert code_of(review_payload(led, "<details>" + block(led) + "</details>")) == (
        "skill_body_block"
    )
    assert code_of(review_payload(led, f"<summary>{MARKER}</summary>")) == "skill_body_block"


def test_conflicting_legacy_ledger_with_details_attributes_is_refused():
    body = block(ledger([finding("other")]), "Round 1")
    body = body.replace("<details>", "<details open>").replace("```", "~~~~")
    assert code_of(review_payload(body=body)) == "skill_body_block"


def test_historical_ledger_still_reads_with_an_unrelated_styled_summary():
    led = ledger()
    body = f'{block(led)}\n\n<SUMMARY class="example">{MARKER}</SUMMARY>'
    assert skillreview.ledger_block(body, MARKER) == led


def test_host_builds_the_ledger_when_the_legacy_summary_has_no_marker():
    led = ledger()
    unrelated = block({"schema": "unrelated"}, marker="Checks")
    prose = f"Lead mentions `<details>`.\n\n{unrelated}\n\n{block(led, marker='Round 1')}"
    final = build(review_payload(led, prose)).body
    assert skillreview.ledger_block(final, MARKER) == led
    assert final.count("<details><summary>") == 2
    assert unrelated in final and "Lead mentions `<details>`." in final


def test_host_ledger_stays_outside_unclosed_fence_and_round_trips_markup():
    led = ledger(note="a </details> ```json <!-- b & c")
    final = build(review_payload(led, "Lead.\n\n```text\nunfinished")).body
    assert final.startswith("<details>")
    assert final.count("</details>") == 1
    assert "<!--" not in final
    assert skillreview.ledger_block(final, MARKER) == led


def test_ledger_refuses_a_secret_hidden_by_json_escapes():
    secret = 'a"b'
    led = ledger(**{secret: "value"})
    assert code_of(review_payload(led), secrets=[secret]) == "skill_body_block"


def test_caps_are_checked_on_the_final_text():
    led = ledger()
    with_footer = build(review_payload(led, "x")).body
    body = "x" * (6002 - len(with_footer))  # fits only when the footer is not counted
    assert code_of(review_payload(led, body)) == "skill_body_cap"
    assert build(review_payload(led, body), footer="").body.endswith(body)
    many = [{"path": "a", "line": 1, "body": "b"}] * 4
    assert code_of(review_payload(led, comments=many)) == "skill_comment_cap"
    long = [{"path": "a", "line": 1, "body": "y" * 401}]
    assert code_of(review_payload(led, comments=long)) == "skill_comment_cap"
    # redaction can only shorten, neutralization lengthens: the cap sees the final text
    tight = policy(max_comment_chars=100)
    edge = [{"path": "a", "line": 1, "body": "<!--" * 25}]
    assert code_of(review_payload(led, comments=edge), pol=tight) == "skill_comment_cap"


def test_comment_shape_is_validated():
    led = ledger()
    for bad in (
        {"path": "", "line": 1, "body": "b"},
        {"path": "a", "line": 0, "body": "b"},
        {"path": "a", "line": True, "body": "b"},
        {"path": "a", "line": 1, "side": "UP", "body": "b"},
        {"path": "a", "line": 1, "body": "  "},
        "string",
    ):
        assert code_of(review_payload(led, comments=[bad])) == "skill_payload_shape"


def test_comment_path_allows_route_folders_and_refuses_unsafe_text():
    led = ledger()
    for good in (
        "pages/insurance/pricing/[ruleSetId]/new.js",
        "app/(marketing)/[...slug]/page.tsx",
        "app/routes/users.$id.tsx",
    ):
        made = build(review_payload(led, comments=[{"path": good, "line": 1, "body": "b"}]))
        assert made.comments[0]["path"] == good
    for bad in ("a>b", "a\\b", "a\tb", 'a"b', "a'b", "a&b"):
        bad_comment = {"path": bad, "line": 1, "body": "b"}
        assert code_of(review_payload(led, comments=[bad_comment])) == "skill_payload_shape"


def test_terminal_payload_posts_nothing_and_is_bounded():
    raw = {
        "kind": "terminal",
        "decision": "done",
        "reason": "r " * 400,
        "prior_ledger_review_id": 7,
    }
    payload = build(raw, secrets=["r"])
    assert payload.kind == "terminal" and payload.prior_review_id == 7
    assert len(payload.reason) <= skillreview.MAX_REASON_CHARS
    for bad in (
        {**raw, "decision": "first-pass"},
        {**raw, "prior_ledger_review_id": 0},
        {**raw, "reason": 5},
        {"kind": "review", "decision": "done"},
        {"kind": "other"},
    ):
        assert code_of(bad) in {"skill_payload_shape", "skill_ledger_schema"}
    assert code_of(None) == "skill_payload_missing"


def test_ledger_update_rules():
    led = ledger([finding(status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    quiet = review_payload(led, decision="delta", review=None, ledger_update=upd)
    payload = build(quiet)
    assert payload.body is None and payload.update["review_id"] == 9
    assert payload.update["body"].endswith("<sub>x</sub>")
    assert code_of(quiet, pol=policy(allow_ledger_update=False)) == "skill_update_refused"
    both = review_payload(led, ledger_update=upd)
    assert code_of(both) == "skill_update_with_review"
    wrong = {**upd, "body": "Quiet.\n\n" + block(ledger([finding("z", status="fixed")]))}
    assert code_of({**quiet, "ledger_update": wrong}) == "skill_body_block"
    assert code_of({**quiet, "ledger_update": {"review_id": 0, "body": upd["body"]}}) == (
        "skill_payload_shape"
    )
    # a round with nothing at all is allowed and posts nothing
    empty = build(review_payload(led, decision="delta", review=None))
    assert empty.body is None and empty.update is None


def test_summary_counts_open_and_blocking_by_policy_field():
    led = ledger(
        [
            finding("a", sev="blocking"),
            finding("b", sev="non-blocking"),
            finding("c", sev="blocking", status="fixed"),
        ]
    )
    payload = build(review_payload(led))
    assert skillreview.ledger_summary(payload, policy(), SHA, "u") == {
        "kind": "review",
        "decision": "first-pass",
        "state": "findings",
        "round": 1,
        "reviewed_sha": SHA,
        "open": 2,
        "blocking": 1,
        "review_url": "u",
        "held": False,
    }
    custom = policy(blocking_field="tier", blocking_values=["p1", "p2"])
    led2 = ledger(
        [{"id": "a", "loc": "x:1", "tier": "p2"}, {"id": "b", "loc": "x:2", "tier": "p3"}]
    )
    p2 = build(review_payload(led2), pol=custom)
    assert skillreview.ledger_summary(p2, custom, SHA, None)["blocking"] == 1
    term = build({"kind": "terminal", "decision": "skip", "reason": "draft"})
    assert skillreview.ledger_summary(term, policy(), SHA, None) == {
        "kind": "terminal",
        "decision": "skip",
        "state": None,
        "round": None,
        "reviewed_sha": SHA,
        "open": None,
        "blocking": None,
        "review_url": None,
        "held": False,
        "reason": "draft",
    }


# --- prior ledger, threads --------------------------------------------------------------------


def review_row(
    rid, led, login=LOGIN, at="2026-10-01T00:00:00Z", body=None, typ="Bot", state="COMMENTED"
):
    return {
        "id": rid,
        "state": state,
        "user": {"login": login, "type": typ},
        "submitted_at": at,
        "body": body if body is not None else block(led),
    }


def test_newest_own_ledger_review_wins_and_others_are_ignored():
    old, new = ledger([finding("a")]), ledger([finding("b")])
    rows = [
        review_row(2, new, at="2026-10-02T00:00:00Z"),
        review_row(1, old, at="2026-10-01T00:00:00Z"),
        review_row(3, ledger(), login="someone"),
        review_row(6, ledger(), login="acme-bot"),  # no [bot]: not the bot
        review_row(7, ledger(), typ="User"),
        review_row(4, ledger(), body="no block"),
        review_row(5, ledger(schema="other"), at="2026-10-03T00:00:00Z"),
        "junk",
    ]
    got = skillreview.bot_ledger_reviews(rows, policy())
    assert [r["id"] for r, _ in got] == [1, 2]
    assert got[-1][1] == new
    assert skillreview.bot_ledger_reviews([review_row(1, old, login="ACME-BOT[bot]")], policy())


def test_cleared_locs_need_exactly_one_open_prior_finding_that_is_now_cleared():
    pol = policy()
    prior = ledger(
        [
            finding("a", "x.py:1"),
            finding("b", "x.py:9"),
            finding("c", "y.py:2"),
            finding("d", "z.py:1", "fixed"),
            finding("e", "w.py:5"),
            finding("f", "w.py:5"),
        ]
    )
    new = ledger(
        [
            finding("a", "x.py:1", "fixed"),
            finding("b", "x.py:9"),
            finding("c", "y.py:2", "wontfix"),
            finding("e", "w.py:5", "fixed"),
            finding("f", "w.py:5"),
        ]
    )
    assert skillreview.cleared_locs(prior, new, pol) == {("x.py", 1), ("y.py", 2)}
    assert skillreview.cleared_locs(None, new, pol) == set()
    dropped = ledger([finding("a", "x.py:1", "fixed")])
    assert skillreview.cleared_locs(prior, dropped, pol) == {("x.py", 1)}


def test_finding_identity_and_statuses_are_strict():
    bad = [
        [finding("a"), finding("a", "b.py:1")],
        [finding("")],
        [{"loc": "a.py:1"}],
        [finding("a", "")],
        [finding("a", "a<b>.py:3")],
        [finding("a", "a`b`.py:3")],
        [finding("a", "a.py:3\nx")],
        [finding("a", "x" * 201)],
        [finding("a", status="dismissed")],
        [finding("a", status="Fixed")],
    ]
    for f in bad:
        assert code_of(review_payload({**ledger(), "findings": f, "state": "findings"})) == (
            "skill_ledger_findings"
        )
    custom = policy(cleared_statuses=["dismissed"], open_statuses=["open", "todo"])
    led = ledger([finding("a", status="todo"), finding("b", status="dismissed")], state="findings")
    assert build(review_payload(led), pol=custom).ledger["state"] == "findings"


def test_a_loc_that_is_not_path_line_is_kept_but_never_anchored():
    pol = policy()
    locs = ["PR description:Solution diagram", "a.py", "a.py:0", "a b.py:3"]
    prior = ledger([finding(str(i), loc) for i, loc in enumerate(locs)], state="findings")
    assert build(review_payload(prior)).ledger["findings"][0]["loc"] == locs[0]
    new = ledger([finding(str(i), loc, "fixed") for i, loc in enumerate(locs)])
    assert skillreview.cleared_locs(prior, new, pol) == set()


def node(
    tid="T1",
    path="y.py",
    login="acme-bot",
    typename="Bot",
    resolved=False,
    cid=100,
    last=None,
    line=2,
    original=None,
):
    first = {"databaseId": cid, "author": {"login": login, "__typename": typename}, "body": "x"}
    return {
        "id": tid,
        "isResolved": resolved,
        "path": path,
        "line": line,
        "originalLine": original,
        "comments": {"nodes": [first]},
        "last": {"nodes": [last or first]},
    }


def test_own_thread_requires_an_open_thread_started_by_the_bot():
    pol = policy()
    assert skillreview.own_thread(node(), pol)
    assert skillreview.own_thread(node(login="Acme-Bot"), pol)
    assert not skillreview.own_thread(node(login="acme-bot[bot]"), pol)  # GraphQL has no suffix
    assert not skillreview.own_thread(node(login="someone"), pol)
    assert not skillreview.own_thread(node(typename="User"), pol)
    assert not skillreview.own_thread(node(resolved=True), pol)
    assert not skillreview.own_thread({"comments": "x"}, pol)
    assert not skillreview.own_thread(None, pol)


# --- prompt, config, schema, setups ----------------------------------------------------------------


def test_skill_prompt_names_the_skill_paths_login_and_payload_shapes():
    text = prompt.build_skill_review_prompt(
        "me/repo",
        PR_URL,
        "focus here",
        NONCE,
        skill="deep-review",
        where="/home/franky/.franky/team",
        policy=policy(),
        head_sha=SHA,
        operator_setup="\nTeam setup (injected):\n",
    )
    for needle in (
        "`/home/franky/.franky/team/skills/deep-review/SKILL.md`",
        "`SKILL_DIR` is `/home/franky/.franky/team/skills/deep-review`",
        "`CLAUDE_PLUGIN_ROOT` for plugin P is `/home/franky/.franky/team/tool/P`",
        "bash <file>",
        "python3 <file>",
        "GitHub writes fail in this container",
        f"Your GitHub login is `{LOGIN}`",
        f"git checkout --detach {SHA}",
        f"FRANKY_REVIEW_{NONCE}_BEGIN",
        '"kind": "review"',
        '"kind": "terminal"',
        SCHEMA,
        "body 6000 characters, 3 comments, 400 characters each",
        "focus here",
        "Team setup (injected)",
    ):
        assert needle in text, needle
    assert "FRANKY_PRIOR" not in text
    assert "`ledger_update` replaces the body" in text
    off = prompt.build_skill_review_prompt(
        "me/repo", PR_URL, "", NONCE, skill="s", where="/w", policy=policy(allow_ledger_update=False),
        head_sha=SHA,
    )  # fmt: skip
    assert "`ledger_update` must be null" in off


def test_login_is_not_a_secret():
    cfg = config.Config(
        engine=None, allowed_repos=[], passthrough_env={"GH_LOGIN": LOGIN, "GH_TOKEN": "tok"}
    )
    assert "tok" in cfg.secret_values() and LOGIN not in cfg.secret_values()


def test_schema_advertises_the_skill_flags_and_the_ledger_result():
    flags = (
        {f["name"]: f for f in schema.build_schema(cli.main)["commands"]["review-pr"]["flags"]}
        if hasattr(schema, "build_schema")
        else {}
    )
    opts = {o for f in flags.values() for o in f["opts"]} if flags else set()
    if not flags:  # fall back to the click command itself
        opts = {o for p in cli.review_pr.params for o in p.opts}
    assert {"--skill", "--skill-policy"} <= opts
    assert "ledger" in schema._RESULT_SCHEMA and "skill_notes" in schema._RESULT_SCHEMA


# --- the command ---------------------------------------------------------------------------------


class Gh(list):
    def __init__(self):
        super().__init__()
        self.inputs = []


def write_policy(tmp_path, **over):
    raw = {
        "ledger_schema": SCHEMA,
        "ledger_summary_marker": MARKER,
        "max_body_chars": 6000,
        "max_comments": 3,
        "max_comment_chars": 400,
        "bot_login": LOGIN,
        "allow_ledger_update": True,
    }
    raw.update(over)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(raw))
    path.chmod(0o600)
    return path


def setup_run(
    monkeypatch,
    tmp_path,
    payload,
    *,
    reviews=None,
    threads=None,
    skills=("deep-review",),
    heads=None,
    post=None,
    put=None,
    log=None,
    files=(),
    globs=(),
    rules=(),
    contents=None,
    review_reads=None,
    bases=None,
    codex_output=None,
    mutate=None,
):
    """A hermetic skill review: env, images, team profile, container output and `gh` all faked.

    `files`, `globs` and `rules` feed the human sign-off floor (PR files, `human-signoff-paths`
    globs, `human-signoff-content` (glob, string) rules); `contents` maps (path, "base"|"head")
    to bytes for the content reads (a missing key is a 404, None is a failed read). `bases` lists
    the live base shas the next head checks report (then BASE).
    `review_reads` is a list of (code, out, err) results the next PR-review reads return first."""
    env = {
        "FRANKY_ALLOWED_REPOS": "me/repo",
        "GH_TOKEN": "ghp_fake",
        "OPENROUTER_API_KEY": "sk-or-fake",
        "FRANKY_RUNS_DIR": str(tmp_path / "runs"),
        "FRANKY_LOGS_DIR": str(tmp_path / "logs"),
    }
    if codex_output is not None:
        env.update(FRANKY_ENGINE="codex", CODEX_API_KEY="test-only")
    monkeypatch.setattr(cli.os, "environ", env)
    monkeypatch.setattr(cli, "ensure_image_available", lambda *a, **k: (True, ""))
    monkeypatch.setattr(cli, "resolve_image", lambda *a, **k: "franky")
    monkeypatch.setattr(cli.secrets, "token_hex", lambda *a, **k: NONCE)
    shas = list(heads or [])

    def fake_fetch(repo, number, e, **k):
        if k.get("meta_sink") is not None:
            k["meta_sink"].update(base_sha=bases.pop(0) if bases else BASE)
        return shas.pop(0) if shas else SHA

    reads = {}

    def fake_file(repo, path, ref, env, **k):
        reads[(path, ref)] = k.get("max_bytes")
        side = "base" if ref == BASE else "head"
        # a missing key is a 404, which the caller's `absent` turns into b"" or None
        return (contents or {}).get((path, side), k.get("absent", b""))

    monkeypatch.setattr(
        cli, "fetch_signoff_globs", lambda *a, **k: None if globs is None else list(globs)
    )
    monkeypatch.setattr(
        cli, "fetch_signoff_content_rules", lambda *a, **k: None if rules is None else list(rules)
    )
    monkeypatch.setattr(cli, "fetch_repo_file", fake_file)

    monkeypatch.setattr(cli, "fetch_pr_head_sha", fake_fetch)

    def fake_bundle(profile_path, cred_env, secrets, cfg, repo_setup_ref=None, team_sink=None):
        if team_sink is not None:
            team_sink.update(where="/home/franky/.franky/team", skills=set(skills))
        return None, "", ""

    monkeypatch.setattr(cli, "_load_profile_bundle", fake_bundle)
    seen = {}

    def fake_container(*a, **k):
        seen["cfg"] = a[0] if a else k.get("cfg")
        seen["prompt"] = a[1] if len(a) > 1 else k.get("prompt")
        out = (
            ""
            if payload is None
            else f"FRANKY_REVIEW_{NONCE}_BEGIN{json.dumps(payload)}FRANKY_REVIEW_{NONCE}_END"
        )
        return 0, out if codex_output is None else codex_output

    monkeypatch.setattr(cli, "run_in_container", fake_container)
    calls = Gh()

    def fake_gh(args, e, **k):
        path = args[1]
        if path.endswith("/reviews?per_page=100"):
            if review_reads:
                return review_reads.pop(0)
            return 0, json.dumps([reviews or []]), ""
        if "/files?" in path:
            return (1, "", "boom") if files is None else (0, json.dumps([list(files)]), "")
        if path == "graphql" and "reviewThreads" in " ".join(args):
            data = {
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": threads or [],
                            }
                        }
                    }
                }
            }
            return 0, json.dumps(data), ""
        calls.append(list(args))
        if path == "graphql" and mutate is not None:
            return mutate
        calls.inputs.append(k.get("input"))
        if "PUT" in args:
            return put or (0, json.dumps({"html_url": f"{PR_URL}#pullrequestreview-9"}), "")
        if args[3].endswith("/reviews") and "POST" in args:
            return (
                post(len(calls))
                if callable(post)
                else (
                    post
                    or (
                        0,
                        json.dumps(
                            {
                                "html_url": f"{PR_URL}#pullrequestreview-555",
                                "id": 555,
                                "user": {"login": LOGIN, "type": "Bot"},
                            }
                        ),
                        "",
                    )
                )
            )
        return 0, "{}", ""

    monkeypatch.setattr(cli, "run_gh", fake_gh)
    monkeypatch.setattr(cli, "_sleep", lambda s: None)
    calls.reads = reads
    return calls, seen


def run(tmp_path, *extra, policy_over=None):
    pol = write_policy(tmp_path, **(policy_over or {}))
    argv = [
        "review-pr",
        PR_URL,
        "--skill",
        "deep-review",
        "--skill-policy",
        str(pol),
        "--json",
        *extra,
    ]
    with CliRunner().isolated_filesystem():
        res = CliRunner().invoke(cli.main, argv)
    return res, json.loads(res.stdout) if res.stdout.strip() else None


def inline(path="app.py", line=3, body="fix this"):
    return {"path": path, "line": line, "side": "RIGHT", "body": body}


def test_a_review_round_posts_one_comment_review_and_reports_the_ledger(monkeypatch, tmp_path):
    led = ledger([finding("a"), finding("b", sev="non-blocking")])
    payload = review_payload(led, comments=[inline()])
    calls, seen = setup_run(monkeypatch, tmp_path, payload)
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    assert calls[0] == ["api", "-X", "POST", "repos/me/repo/pulls/11/reviews", "--input", "-"]
    posted = json.loads(calls.inputs[0])
    assert posted["event"] == "COMMENT" and posted["commit_id"] == SHA
    assert posted["comments"] == [inline()]
    assert posted["body"].endswith("<sub>Automated review by Franky</sub>")
    assert data["status"] == "review_published" and data["review_event"] == "COMMENT"
    assert data["review_id"] == 555 and data["review_url"].endswith("#pullrequestreview-555")
    assert data["ledger"] == {
        "kind": "review",
        "decision": "first-pass",
        "state": "findings",
        "round": 1,
        "reviewed_sha": SHA,
        "open": 2,
        "blocking": 1,
        "review_url": data["review_url"],
        "held": False,
    }
    assert seen["cfg"].passthrough_env["GH_LOGIN"] == LOGIN
    text = " ".join(seen["prompt"])
    assert "SKILL MODE" in text and "deep-review" in text and "FRANKY_PRIOR" not in text


def test_a_terminal_round_posts_nothing_and_succeeds(monkeypatch, tmp_path):
    payload = {
        "kind": "terminal",
        "decision": "done",
        "reason": "cap reached",
        "prior_ledger_review_id": 7,
    }
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(7, ledger())])
    res, data = run(tmp_path)
    assert res.exit_code == 0 and not calls
    assert data["status"] == "review_complete" and "review_url" not in data
    assert data["ledger"]["kind"] == "terminal" and data["ledger"]["reason"] == "cap reached"
    assert data["ledger"]["review_url"] == f"{PR_URL}#pullrequestreview-7"


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"kind": "review"},
        review_payload(ledger(schema="x")),
        review_payload(ledger(), f"<summary>{MARKER}</summary>"),
    ],
)
def test_an_invalid_payload_posts_nothing_and_reports_a_code(monkeypatch, tmp_path, payload):
    calls, _ = setup_run(monkeypatch, tmp_path, payload)
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls
    assert data["status"] == "skill_payload_invalid"
    assert "skill_" in data["reason"] and "ledger" not in data


def codex_event(kind, **item):
    return json.dumps({"type": "item.completed", "item": {"type": kind, **item}})


def codex_review_result():
    payload = json.dumps(review_payload())
    return f"FRANKY_REVIEW_{NONCE}_BEGIN{payload}FRANKY_REVIEW_{NONCE}_END"


def test_codex_skill_review_reads_final_result_after_oversized_tool_output(monkeypatch, tmp_path):
    with Transcript() as output:
        output.write(
            codex_event("command_execution", aggregated_output="x" * MAX_EVENT_CHARS) + "\n"
        )
        output.write(codex_event("agent_message", text=codex_review_result()) + "\n")
        output.write('{"type":"turn.completed"}\n')
        output.write("franky: WARNING egress proxy example may not have been removed\n")
        calls, _ = setup_run(monkeypatch, tmp_path, None, codex_output=output)
        with pytest.warns(RuntimeWarning, match="parser limit"):
            res, data = run(tmp_path, "--no-publish")
        assert output.path is not None
    assert res.exit_code == 0 and not calls, res.output
    assert data["status"] == "review_complete"
    assert skillreview.ledger_block(data["review_body"], MARKER) == ledger()


@pytest.mark.parametrize("source", ["tool", "stale", "no-completion", "raw"])
def test_codex_skill_review_requires_a_completed_final_model_result(monkeypatch, tmp_path, source):
    valid = codex_review_result()
    final = codex_event("agent_message", text=valid)
    events = {
        "tool": [codex_event("command_execution", aggregated_output=valid)],
        "stale": [final, codex_event("agent_message", text="No result")],
        "no-completion": [final],
        "raw": [valid],
    }[source]
    if source != "no-completion":
        events.append('{"type":"turn.completed"}')
    calls, _ = setup_run(monkeypatch, tmp_path, None, codex_output="\n".join(events))
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls, res.output
    assert data["status"] == "skill_payload_invalid"


def test_oversized_codex_model_message_invalidates_an_earlier_candidate(monkeypatch, tmp_path):
    output = "\n".join(
        (
            codex_event("agent_message", text=codex_review_result()),
            codex_event("agent_message", text="x" * MAX_EVENT_CHARS),
            '{"type":"turn.completed"}',
        )
    )
    calls, _ = setup_run(monkeypatch, tmp_path, None, codex_output=output)
    with pytest.warns(RuntimeWarning, match="parser limit"):
        res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls, res.output
    assert data["status"] == "skill_payload_invalid"


def test_an_unreadable_payload_reports_invalid_not_a_crash(monkeypatch, tmp_path):
    def boom(*_a, **_k):
        raise RuntimeError("x")

    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(ledger()))
    monkeypatch.setattr(skillreview, "build_payload", boom)
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls
    assert data["status"] == "skill_payload_invalid" and "unreadable" in data["reason"]


def test_no_publish_returns_the_final_body_with_comments_folded(monkeypatch, tmp_path):
    led = ledger()
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(led, comments=[inline(body="look <!-- x -->")])
    )
    res, data = run(tmp_path, "--no-publish")
    assert res.exit_code == 0 and not calls
    assert data["status"] == "review_complete" and data["ledger"]["open"] == 1
    body = data["review_body"]
    assert "`app.py:3`: look &lt;!-- x -->" in body and body.endswith("</sub>")
    assert skillreview.ledger_block(body, MARKER) == led


def test_no_publish_terminal_has_no_review_body(monkeypatch, tmp_path):
    payload = {
        "kind": "terminal",
        "decision": "skip",
        "reason": "draft",
        "prior_ledger_review_id": None,
    }
    setup_run(monkeypatch, tmp_path, payload)
    res, data = run(tmp_path, "--no-publish")
    assert res.exit_code == 0 and "review_body" not in data and data["ledger"]["kind"] == "terminal"


def test_no_publish_refuses_a_body_that_no_longer_fits(monkeypatch, tmp_path):
    big = [inline(body="z" * 390)] * 3
    setup_run(monkeypatch, tmp_path, review_payload(ledger(), "x" * 4700 + block(ledger()), big))
    res, data = run(tmp_path, "--no-publish", policy_over={"max_body_chars": 5000})
    assert res.exit_code == 7 and data["status"] == "skill_payload_invalid"


def test_a_moved_head_blocks_the_post(monkeypatch, tmp_path):
    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(ledger()), heads=[SHA, "c" * 40])
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls
    assert data["status"] == "publish_blocked_stale_head"


def test_rejected_anchors_fold_the_comments_into_one_more_post(monkeypatch, tmp_path):
    attempts = []

    def post(n):
        attempts.append(n)
        if len(attempts) == 1:
            return 1, "", "gh: Unprocessable Entity (HTTP 422)"
        resp = {
            "html_url": f"{PR_URL}#pullrequestreview-8",
            "id": 8,
            "user": {"login": LOGIN, "type": "Bot"},
        }
        return 0, json.dumps(resp), ""

    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(ledger(), comments=[inline(body="look")]), post=post
    )
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    first, second = (json.loads(i) for i in calls.inputs)
    assert first["comments"] and second["comments"] == []
    assert "`app.py:3`: look" in second["body"] and second["body"].endswith("</sub>")
    assert ledger_ok(second["body"])
    assert data["skill_notes"] == ["anchors_folded:1"]


def ledger_ok(body):
    return skillreview.ledger_block(body, MARKER)["schema"] == SCHEMA


def test_a_failed_post_is_publish_failed(monkeypatch, tmp_path):
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(ledger()), post=(1, "", "boom ghp_fake")
    )
    res, data = run(tmp_path)
    assert res.exit_code == 8 and data["status"] == "publish_failed"
    assert "ghp_fake" not in res.stdout


def test_resolve_needs_the_flag_an_own_thread_and_a_cleared_prior_finding(monkeypatch, tmp_path):
    prior = ledger([finding("a", "y.py:2"), finding("b", "x.py:1")])
    new = ledger([finding("a", "y.py:2", "fixed"), finding("b", "x.py:1")])
    payload = review_payload(new, resolve=["T-y", "T-x", "T-other", "T-done", "T-missing"])
    threads = [
        node("T-y", "y.py"),
        node("T-x", "x.py"),
        node("T-other", "y.py", login="human", typename="User"),
        node("T-done", "y.py", resolved=True),
    ]
    reviews = [review_row(1, prior)]
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=reviews, threads=threads)
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert res.exit_code == 0, res.output
    resolves = [c for c in calls if c[:2] == ["api", "graphql"]]
    assert len(resolves) == 1 and "id=T-y" in resolves[0]
    assert resolves[0][2] == "-f" and resolves[0][3] == f"query={cli.RESOLVE_MUTATION}"
    assert data["threads_resolved"] == 1
    assert data["skill_notes"] == ["resolve_not_cleared:1", "resolve_not_ours:3"]

    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=reviews, threads=threads)
    res, data = run(tmp_path, "--thread")  # flag off: the list is ignored
    assert not [c for c in calls if c[:2] == ["api", "graphql"]]
    assert "threads_resolved" not in data


def test_resolve_without_a_prior_ledger_resolves_nothing(monkeypatch, tmp_path):
    new = ledger([finding("a", "y.py:2", "fixed")])
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(new, resolve=["T-y"]), threads=[node("T-y", "y.py")]
    )
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert res.exit_code == 0 and data["threads_resolved"] == 0
    assert data["skill_notes"] == ["resolve_not_cleared:1"]


def test_replies_need_a_bound_open_finding_whoever_wrote_last(monkeypatch, tmp_path):
    human = {"databaseId": 101, "author": {"login": "dev", "__typename": "User"}}
    other_bot = {"databaseId": 201, "author": {"login": "author-agent", "__typename": "Bot"}}
    ours = {"databaseId": 301, "author": {"login": "acme-bot", "__typename": "Bot"}}
    prior = ledger([bfinding("a", "a.py:1", 100), bfinding("b", "b.py:1", 200),
                    bfinding("c", "c.py:1", 300), bfinding("d", "d.py:1", 400)])  # fmt: skip
    new = ledger([finding("a", "a.py:1"), finding("b", "b.py:1"), finding("c", "c.py:1"),
                  finding("d", "d.py:1", "fixed")])  # fmt: skip
    payload = review_payload(
        new,
        replies=[
            {"comment_id": 100, "body": "Rechecked at aaaaaaa: still open. <!-- x -->"},
            {"comment_id": 100, "body": "twice"},
            {"comment_id": 200, "body": "after another bot"},
            {"comment_id": 300, "body": "after ours"},
            {"comment_id": 400, "body": "cleared"},
            {"comment_id": 500, "body": "unbound"},
        ],
    )
    threads = [
        node("T1", "a.py", cid=100, line=1, last=human),
        node("T2", "b.py", cid=200, line=1, last=other_bot),
        node("T3", "c.py", cid=300, line=1, last=ours),
        node("T4", "d.py", cid=400, line=1, last=human),
        node("T5", cid=500, last=human),
    ]
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload, reviews=[review_row(1, prior)], threads=threads
    )
    res, data = run(tmp_path, "--thread", "--reply-prior")
    assert res.exit_code == 0, res.output
    posted = [c for c in calls if "replies" in c[3]]
    assert [c[3] for c in posted] == [
        "repos/me/repo/pulls/11/comments/100/replies",
        "repos/me/repo/pulls/11/comments/200/replies",
        "repos/me/repo/pulls/11/comments/300/replies",
    ]
    assert any(a.startswith("body=Rechecked at aaaaaaa: still open. &lt;!--") for a in posted[0])
    assert data["threads_replied"] == 3 and data["skill_notes"] == ["reply_not_due:3"]
    assert "threads_unresolved" not in data  # only with --resolve-fixed too


def test_a_quiet_round_updates_one_own_ledger_review(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(9, ledger())])
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    assert calls == [["api", "-X", "PUT", "repos/me/repo/pulls/11/reviews/9", "--input", "-"]]
    body = json.loads(calls.inputs[0])
    assert list(body) == ["body"] and ledger_ok(body["body"])
    assert data["status"] == "review_published" and data["review_id"] == 9
    assert data["review_event"] == "COMMENT"
    assert data["review_url"] == f"{PR_URL}#pullrequestreview-9"
    assert data["ledger"]["state"] == "clean" and data["ledger"]["open"] == 0


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review_row(9, ledger(), login="someone")],
        [review_row(9, ledger(), body="no ledger")],
        [review_row(8, ledger())],
    ],
)
def test_a_ledger_update_only_edits_the_bots_own_ledger_review(monkeypatch, tmp_path, reviews):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=reviews)
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls
    assert data["status"] == "skill_payload_invalid" and "skill_update_target" in data["reason"]


def test_a_ledger_update_needs_the_policy_to_allow_it(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(led, decision="delta", review=None, ledger_update=upd),
        reviews=[review_row(9, ledger())],
    )  # fmt: skip
    res, data = run(tmp_path, policy_over={"allow_ledger_update": False})
    assert res.exit_code == 7 and not calls and "skill_update_refused" in data["reason"]


def test_flag_combinations_are_refused_with_exit_2(monkeypatch, tmp_path):
    setup_run(monkeypatch, tmp_path, review_payload(ledger()))
    pol = str(write_policy(tmp_path))
    cases = [
        ["--skill", "deep-review", "--skill-policy", pol, "--allow-approve", "--no-publish"],
        ["--skill", "deep-review"],
        ["--skill-policy", pol],
        ["--skill", "bad name", "--skill-policy", pol],
        [
            "--skill",
            "deep-review",
            "--skill-policy",
            pol,
            "--at-sha",
            SHA,
            "--diff-base",
            SHA,
            "--no-publish",
        ],
    ]
    for extra in cases:
        with CliRunner().isolated_filesystem():
            res = CliRunner().invoke(cli.main, ["review-pr", PR_URL, "--json", *extra])
        assert res.exit_code == 2, (extra, res.output)


def test_a_bad_policy_file_is_refused_without_echoing_values(monkeypatch, tmp_path):
    setup_run(monkeypatch, tmp_path, review_payload(ledger()))
    pol = write_policy(tmp_path, max_comments="secret-value")
    res = CliRunner().invoke(
        cli.main,
        ["review-pr", PR_URL, "--skill", "deep-review", "--skill-policy", str(pol), "--json"],
    )
    assert res.exit_code == 2 and "secret-value" not in res.output
    loose = write_policy(tmp_path)
    loose.chmod(0o666)
    res = CliRunner().invoke(
        cli.main,
        ["review-pr", PR_URL, "--skill", "deep-review", "--skill-policy", str(loose), "--json"],
    )
    assert res.exit_code == 2
    link = tmp_path / "link.json"
    os.symlink(write_policy(tmp_path), link)
    res = CliRunner().invoke(
        cli.main,
        ["review-pr", PR_URL, "--skill", "deep-review", "--skill-policy", str(link), "--json"],
    )
    assert res.exit_code == 2


def test_a_skill_missing_from_the_team_setup_is_a_config_error(monkeypatch, tmp_path):
    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(ledger()), skills=("other",))
    res, _data = run(tmp_path)
    assert res.exit_code == 3 and not calls


# --- identity, ordering, anchors, paths (fix round) ---------------------------------------------


def resolve_case(
    monkeypatch, tmp_path, *, post=None, review=True, thread_line=2, heads=None, prior_sha=SHA
):
    prior = ledger([finding("a", "y.py:2")], reviewed_sha=prior_sha)
    new = ledger([finding("a", "y.py:2", "fixed")])
    payload = review_payload(new, resolve=["T-y"])
    if not review:
        payload["review"] = None
    calls, _ = setup_run(
        monkeypatch,
        tmp_path,
        payload,
        reviews=[review_row(1, prior)],
        threads=[node("T-y", "y.py", line=thread_line)],
        post=post,
        heads=heads,
    )
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    return calls, res, data


def test_resolve_needs_the_thread_line_to_match_the_cleared_finding(monkeypatch, tmp_path):
    calls, res, data = resolve_case(monkeypatch, tmp_path, thread_line=7)
    assert data["threads_resolved"] == 0 and data["skill_notes"] == ["resolve_not_cleared:1"]
    calls, res, data = resolve_case(monkeypatch, tmp_path, thread_line=2)
    assert data["threads_resolved"] == 1


def test_a_poster_that_is_not_the_bot_blocks_resolve(monkeypatch, tmp_path):
    other = (
        0,
        json.dumps({"html_url": "u", "id": 5, "user": {"login": "x[bot]", "type": "Bot"}}),
        "",
    )
    calls, res, data = resolve_case(monkeypatch, tmp_path, post=other)
    assert data["threads_resolved"] == 0 and data["skill_notes"] == ["identity_mismatch:1"]
    assert not [c for c in calls if c[:2] == ["api", "graphql"]]
    human = (
        0,
        json.dumps({"html_url": "u", "id": 5, "user": {"login": LOGIN, "type": "User"}}),
        "",
    )
    _c, _r, data = resolve_case(monkeypatch, tmp_path, post=human)
    assert data["skill_notes"] == ["identity_mismatch:1"]


def test_resolve_needs_a_write_or_a_bot_ledger_at_this_head(monkeypatch, tmp_path):
    calls, res, data = resolve_case(monkeypatch, tmp_path, review=False, prior_sha=OLD)
    assert res.exit_code == 0 and not calls
    assert data["threads_resolved"] == 0 and data["skill_notes"] == ["resolve_no_ledger:1"]
    # The bot's own ledger sits on this head but still lists the finding open: the quiet
    # round's own ledger was never posted, so it cannot clear the thread.
    calls, res, data = resolve_case(monkeypatch, tmp_path, review=False)
    assert res.exit_code == 0 and not calls and data["threads_resolved"] == 0
    assert data["skill_notes"] == ["resolve_not_cleared:1", "threads_on_head_ledger:1"]


def test_the_head_is_checked_right_before_each_review_write(monkeypatch, tmp_path):
    # pin, publish-entry check, then the check before the POST sees a moved head
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(ledger()), heads=[SHA, SHA, "c" * 40]
    )
    res, data = run(tmp_path)
    assert data["status"] == "publish_blocked_stale_head" and not calls
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Q.\n\n" + block(led)}
    calls, _ = setup_run(
        monkeypatch,
        tmp_path,
        review_payload(led, decision="delta", review=None, ledger_update=upd),
        reviews=[review_row(9, ledger())],
        heads=[SHA, SHA, "c" * 40],
    )
    res, data = run(tmp_path)
    assert data["status"] == "publish_blocked_stale_head" and not calls


@pytest.mark.parametrize(
    "row",
    [review_row(9, ledger(), body=block(ledger()) + "\n<!-- bot-review:abc -->")],
)
def test_a_ledger_update_never_edits_a_marked_review(monkeypatch, tmp_path, row):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Q.\n\n" + block(led)}
    calls, _ = setup_run(
        monkeypatch,
        tmp_path,
        review_payload(led, decision="delta", review=None, ledger_update=upd),
        reviews=[row],
    )
    res, data = run(tmp_path)
    assert res.exit_code == 7 and not calls and "skill_update_target" in data["reason"]


def test_a_terminal_link_must_name_one_of_the_bots_ledger_reviews(monkeypatch, tmp_path):
    payload = {"kind": "terminal", "decision": "done", "reason": "r", "prior_ledger_review_id": 7}
    setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(8, ledger())])
    res, data = run(tmp_path)
    assert data["ledger"]["review_url"] is None


@pytest.mark.parametrize(
    "path",
    ["/etc/passwd", "a/../b", "..", "a b.py", "a`b.py", "a<b.py", "a\nb.py", "", "a\x00.py"],
)
def test_comment_paths_must_be_safe_repo_relative_names(path):
    bad = [{"path": path, "line": 1, "body": "b"}]
    assert code_of(review_payload(ledger(), comments=bad)) == "skill_payload_shape"
    assert (
        code_of(
            review_payload(ledger(), comments=[{"path": "sk-secret.py", "line": 1, "body": "b"}]),
            secrets=["sk-secret"],
        )
        == "skill_payload_shape"
    )
    assert build(
        review_payload(ledger(), comments=[{"path": "src/a-b_c.py", "line": 1, "body": "b"}])
    )


def test_folded_comments_are_escaped_and_the_final_body_is_rechecked():
    pol, led = policy(), ledger()
    body = "Lead.\n\n" + block(led)
    comments = [
        {
            "path": "a.py",
            "line": 3,
            "side": "RIGHT",
            "body": "x <details><summary>acme-ledger:v1</summary> `y`",
        }
    ]
    final = skillreview.fold_comments(body, comments, "", pol, led)
    assert (
        "<details><summary>acme-ledger:v1</summary> `y`" not in final.split("```\n</details>", 1)[1]
    )
    assert skillreview.ledger_block(final, MARKER) == led
    with pytest.raises(SkillError) as exc:
        skillreview.fold_comments(body, comments, "", pol, ledger([finding("z")]))
    assert exc.value.code == "skill_body_block"
    big = [{"path": "a.py", "line": 3, "body": "z" * 7000}]
    with pytest.raises(SkillError) as exc:
        skillreview.fold_comments(body, big, "", pol, led)
    assert exc.value.code == "skill_body_cap"


def test_the_policy_file_may_not_sit_inside_a_bundle_input(monkeypatch, tmp_path):
    setup_run(monkeypatch, tmp_path, review_payload(ledger()))
    team = tmp_path / "team"
    team.mkdir()
    inside = team / "policy.json"
    inside.write_text(write_policy(tmp_path).read_text())
    inside.chmod(0o600)

    def fake_bundle(profile_path, cred_env, secrets, cfg, repo_setup_ref=None, team_sink=None):
        team_sink.update(where="/w", skills={"deep-review"}, roots=[team.resolve()], files=set())
        return None, "", ""

    monkeypatch.setattr(cli, "_load_profile_bundle", fake_bundle)
    res = CliRunner().invoke(
        cli.main,
        ["review-pr", PR_URL, "--skill", "deep-review", "--skill-policy", str(inside), "--json"],
    )
    assert res.exit_code == 3, res.output
    outside = write_policy(tmp_path)
    res = CliRunner().invoke(
        cli.main,
        ["review-pr", PR_URL, "--skill", "deep-review", "--skill-policy", str(outside), "--json"],
    )
    assert res.exit_code == 0, res.output


def test_a_skill_is_admitted_only_as_skills_name_skill_md_with_a_readable_header(tmp_path):
    from types import SimpleNamespace

    root = tmp_path / "team"
    (root / "skills/ok").mkdir(parents=True)
    (root / "skills/ok/SKILL.md").write_text("---\nname: ok\n---\nbody\n")
    (root / "skills/bad").mkdir(parents=True)
    (root / "skills/bad/SKILL.md").write_text('---\n"hooks": 1\n---\n')
    (root / "skills/deep/nested").mkdir(parents=True)
    (root / "skills/deep/nested/SKILL.md").write_text("x\n")
    (root / "rules").mkdir()
    (root / "rules/SKILL.md").write_text("x\n")
    team = SimpleNamespace(root=root, files=[p for p in root.rglob("SKILL.md")])
    assert cli._team_skill_names(team) == {"ok"}


# --- approval ----------------------------------------------------------------------------------

MARK = "<!-- bot-review:"
CLEAN = ledger([])


def pf(name, status="modified", previous=None):
    return {
        "filename": name,
        "status": status,
        **({"previous_filename": previous} if previous else {}),
    }


def posts(calls):
    return [json.loads(i) for c, i in zip(calls, calls.inputs) if "POST" in c]


def approve_run(monkeypatch, tmp_path, payload=None, extra=("--allow-approve",), **kw):
    calls, _ = setup_run(monkeypatch, tmp_path, payload or review_payload(CLEAN), **kw)
    res, data = run(tmp_path, *extra)
    return calls, res, data


def test_a_clean_round_with_allow_approve_posts_an_approve_with_the_marker(monkeypatch, tmp_path):
    calls, res, data = approve_run(monkeypatch, tmp_path)
    assert res.exit_code == 0, res.output
    (posted,) = posts(calls)
    assert posted["event"] == "APPROVE" and posted["comments"] == []
    assert posted["body"].rstrip().endswith("-->") and MARK in posted["body"]
    assert ledger_ok(posted["body"].split(MARK)[0])
    assert data["status"] == "review_published" and data["review_event"] == "APPROVE"
    assert "signoff" not in data and data["ledger"]["state"] == "clean"


def test_without_allow_approve_a_clean_round_is_a_comment_and_carries_no_signoff(
    monkeypatch, tmp_path
):
    calls, res, data = approve_run(monkeypatch, tmp_path, extra=())
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and MARK not in posted["body"]
    assert data["review_event"] == "COMMENT" and "signoff" not in data


def test_a_prior_finding_that_the_new_ledger_settles_still_approves(monkeypatch, tmp_path):
    new = ledger([finding("a", status="fixed")])
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(new), reviews=[review_row(7, ledger([finding("a")]))]
    )
    assert data["review_event"] == "APPROVE"


@pytest.mark.parametrize(
    "payload,reviews",
    [
        (review_payload(ledger([finding("a")])), []),  # an open finding
        (review_payload(CLEAN, comments=[inline()]), []),  # an inline comment
        (review_payload(CLEAN), [review_row(7, ledger())]),  # the prior open finding was dropped
        (  # a prior open finding stays open under another name is a drop of the first
            review_payload(ledger([finding("b", status="fixed")])),
            [review_row(7, ledger())],
        ),
    ],
)
def test_a_round_that_is_not_clean_or_drops_a_prior_finding_never_approves(
    monkeypatch, tmp_path, payload, reviews
):
    calls, res, data = approve_run(monkeypatch, tmp_path, payload, reviews=reviews)
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and data["review_event"] == "COMMENT"
    assert "signoff" not in data


def test_unreadable_pr_reviews_never_approve(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_reads=[(0, "[[]]", ""), (1, "", "boom")]
    )
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and "signoff" not in data


def test_a_path_floor_posts_a_comment_with_the_reason_and_reports_signoff(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, files=[pf("pay/X.java")], globs=["pay/**"]
    )
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and MARK not in posted["body"]
    assert "**Looks good: no findings above nit.**" in posted["body"]
    assert "`pay/X.java` matches `pay/**` in `.github/human-signoff-paths`" in posted["body"]
    assert "<!--" not in posted["body"] and ledger_ok(posted["body"])
    assert posted["body"].endswith("</sub>")
    assert data["review_event"] == "COMMENT"
    assert data["signoff"] == {"reason": "match", "path": "pay/X.java", "rule": "pay/**", "more": 0}


def test_the_floor_is_computed_for_a_clean_round_without_allow_approve(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, extra=(), files=[pf("pay/X.java")], globs=["pay/**"]
    )
    assert "Looks good" in posts(calls)[0]["body"] and data["signoff"]["reason"] == "match"


@pytest.mark.parametrize(
    "kw,reason",
    [
        ({"files": None}, "unreadable"),
        ({"files": [pf("a.py")], "globs": None}, "unreadable"),
        ({"files": [pf("a.py")], "rules": None}, "unreadable"),
        ({"files": [pf(".github/human-signoff-content", "added")]}, "list_changed"),
        ({"files": [pf(".github/human-signoff-paths")]}, "list_changed"),
        (
            {"files": [pf("x/New.java", "renamed", "pay/Old.java")], "globs": ["pay/**"]},
            "match",
        ),
    ],
)
def test_unreadable_or_changed_sign_off_inputs_are_a_floor(monkeypatch, tmp_path, kw, reason):
    calls, res, data = approve_run(monkeypatch, tmp_path, **kw)
    assert posts(calls)[0]["event"] == "COMMENT" and data["signoff"]["reason"] == reason
    assert "Looks good" in posts(calls)[0]["body"]


CRULES = [("**/src/main/**", "CurrencyHelper")]


@pytest.mark.parametrize(
    "contents,floor",
    [
        (
            {("src/main/A.java", "base"): b"use CurrencyHelper", ("src/main/A.java", "head"): b""},
            True,
        ),
        (
            {("src/main/A.java", "base"): b"", ("src/main/A.java", "head"): b"use CurrencyHelper"},
            True,
        ),
        ({("src/main/A.java", "base"): b"ok", ("src/main/A.java", "head"): b"nothing here"}, False),
        ({("src/main/A.java", "base"): b"ok"}, "unreadable"),  # head is a 404: it must exist
        ({("src/main/A.java", "head"): b"ok"}, "unreadable"),  # base is a 404 for a modified file
    ],
)
def test_content_rules_floor_on_a_string_at_base_or_head(monkeypatch, tmp_path, contents, floor):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, files=[pf("src/main/A.java")], rules=CRULES, contents=contents
    )
    (posted,) = posts(calls)
    if floor == "unreadable":
        assert posted["event"] == "COMMENT" and data["signoff"]["reason"] == "unreadable"
        return
    if floor:
        assert posted["event"] == "COMMENT"
        assert "`src/main/A.java` may contain a string listed in" in posted["body"]
        assert data["signoff"] == {
            "reason": "content",
            "path": "src/main/A.java",
            "rule": "**/src/main/**",
            "more": 0,
        }
    else:
        assert posted["event"] == "APPROVE" and "signoff" not in data
    # base is the PR base commit, head the reviewed commit, and reads are size capped
    assert all(ref in (BASE, SHA) for _p, ref in calls.reads)
    assert set(calls.reads.values()) == {cli.CONTENT_FILE_MAX_BYTES}


def test_a_large_deletion_with_no_content_hit_approves(monkeypatch, tmp_path):
    # A broad content rule matches every removed main file; each is read at base only.
    gone = [pf(f"src/main/F{i}.java", status="removed") for i in range(59)]
    old = {(f["filename"], "base"): b"class F {}" for f in gone}
    calls, res, data = approve_run(monkeypatch, tmp_path, files=gone, rules=CRULES, contents=old)
    assert posts(calls)[0]["event"] == "APPROVE" and "signoff" not in data
    assert len(calls.reads) == 59


def test_content_rules_over_the_file_cap_or_with_a_failed_read_are_a_floor(monkeypatch, tmp_path):
    many = [pf(f"src/main/F{i}.java") for i in range(101)]
    calls, res, data = approve_run(monkeypatch, tmp_path, files=many, rules=CRULES)
    (posted,) = posts(calls)
    assert data["signoff"]["reason"] == "too_many" and posted["event"] == "COMMENT"
    assert "more than 100 changed files match" in posted["body"]
    assert "could not be read" not in posted["body"] and not calls.reads
    calls, res, data = approve_run(
        monkeypatch,
        tmp_path,
        files=[pf("src/main/A.java")],
        rules=CRULES,
        contents={("src/main/A.java", "base"): None},
    )
    assert data["signoff"]["reason"] == "unreadable" and posts(calls)[0]["event"] == "COMMENT"


def test_a_refused_approval_is_posted_as_a_comment(monkeypatch, tmp_path):
    refused = (1, "", "GitHub wrapper refused: approval is not allowed here")
    ok = (0, json.dumps({"html_url": "u", "id": 6, "user": {"login": LOGIN, "type": "Bot"}}), "")
    calls, res, data = approve_run(monkeypatch, tmp_path, post=lambda n: refused if n == 1 else ok)
    first, second = posts(calls)
    assert first["event"] == "APPROVE" and second["event"] == "COMMENT"
    assert MARK not in second["body"]
    assert res.exit_code == 0 and data["review_event"] == "COMMENT"
    assert data["skill_notes"] == ["approve_refused:1"] and data["review_id"] == 6


def test_an_unknown_approval_outcome_is_uncertain_and_never_reposted(monkeypatch, tmp_path):
    # the first read finds no prior ledger; the reconcile read then fails
    calls, res, data = approve_run(
        monkeypatch,
        tmp_path,
        post=(1, "", "timed out"),
        review_reads=[(0, "[[]]", ""), (0, "[[]]", ""), (1, "", "boom")],
    )
    assert len(posts(calls)) == 1 and posts(calls)[0]["event"] == "APPROVE"
    assert res.exit_code == 8 and data["status"] == "publish_uncertain"


def test_an_approve_that_landed_but_looked_failed_is_reported_from_the_pr(monkeypatch, tmp_path):
    def post(n):
        return 1, "", "timed out"

    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(CLEAN), post=post)
    seen = {}

    real = cli.run_gh

    def with_marker(args, e, **k):
        out = real(args, e, **k)
        if args[1].endswith("/reviews?per_page=100") and calls.inputs:
            body = json.loads(calls.inputs[0])["body"]
            row = {
                "id": 77, "state": "APPROVED", "commit_id": SHA, "body": body,
                "html_url": "u", "user": {"login": LOGIN, "type": "Bot"},
            }  # fmt: skip
            seen["n"] = seen.get("n", 0) + 1
            return 0, json.dumps([[row]]), ""
        return out

    monkeypatch.setattr(cli, "run_gh", with_marker)
    res, data = run(tmp_path, "--allow-approve")
    assert len(posts(calls)) == 1
    assert data["review_event"] == "APPROVE" and data["review_id"] == 77


def test_a_quiet_clean_round_approves_with_a_new_review_instead_of_the_put(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, payload, reviews=[review_row(9, ledger([finding("a")]))]
    )
    assert not [c for c in calls if "PUT" in c]
    (posted,) = posts(calls)
    assert posted["event"] == "APPROVE" and "Quiet." in posted["body"] and MARK in posted["body"]
    assert data["review_event"] == "APPROVE" and data["review_id"] == 555


def test_a_quiet_round_on_a_floor_file_keeps_the_put_and_adds_the_reason(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, payload, reviews=[review_row(9, ledger([finding("a")]))],
        files=[pf("pay/X.java")], globs=["pay/**"],
    )  # fmt: skip
    assert calls[0][:4] == ["api", "-X", "PUT", "repos/me/repo/pulls/11/reviews/9"]
    body = json.loads(calls.inputs[0])["body"]
    assert "Looks good" in body and "<!--" not in body and ledger_ok(body)
    assert data["signoff"]["reason"] == "match" and data["review_event"] == "COMMENT"


def test_an_approved_update_target_is_replaced_by_a_new_comment_review(monkeypatch, tmp_path):
    led = ledger([finding("a")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, payload, extra=(),
        reviews=[review_row(9, ledger(), state="APPROVED")],
    )  # fmt: skip
    assert not [c for c in calls if "PUT" in c]
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and "Quiet." in posted["body"]
    assert res.exit_code == 0 and data["review_event"] == "COMMENT"


def test_a_dismissed_update_target_is_replaced_by_a_new_review(monkeypatch, tmp_path):
    # branch protection dismissed the approval when a stacked PR's base moved
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    rows = [review_row(9, ledger([finding("a")]), state="DISMISSED")]
    for extra, event in ((("--allow-approve",), "APPROVE"), ((), "COMMENT")):
        calls, res, data = approve_run(monkeypatch, tmp_path, payload, extra=extra, reviews=rows)
        assert res.exit_code == 0, res.output
        assert not [c for c in calls if "PUT" in c]
        (posted,) = posts(calls)
        assert posted["event"] == event and "Quiet." in posted["body"]
        assert data["review_event"] == event


def test_prior_settled_needs_every_open_prior_finding_cleared_by_id():
    pol = policy()
    prior = ledger([finding("a"), finding("b", status="fixed")])
    assert skillreview.prior_settled([], CLEAN, pol)
    assert skillreview.prior_settled([prior], ledger([finding("a", status="wontfix")]), pol)
    assert not skillreview.prior_settled([prior], ledger([]), pol)
    assert not skillreview.prior_settled([prior], ledger([finding("a")]), pol)
    # a finding that an intermediate round dropped is still owed; a cleared one is not
    assert not skillreview.prior_settled([prior, ledger([])], ledger([]), pol)
    assert skillreview.prior_settled([prior, ledger([finding("a", status="fixed")])], CLEAN, pol)


def test_a_clean_round_with_no_body_and_no_update_posts_nothing(monkeypatch, tmp_path):
    calls, res, data = approve_run(monkeypatch, tmp_path, review_payload(CLEAN, review=None))
    assert res.exit_code == 0 and not calls
    assert data["status"] == "review_complete" and "review_event" not in data


def test_a_finding_dropped_by_an_intermediate_round_still_blocks_approval(monkeypatch, tmp_path):
    rows = [
        review_row(5, ledger([finding("a")]), at="2026-10-01T00:00:00Z"),
        review_row(6, ledger([]), at="2026-10-02T00:00:00Z"),  # round 2 silently dropped it
    ]
    calls, res, data = approve_run(monkeypatch, tmp_path, reviews=rows)
    assert posts(calls)[0]["event"] == "COMMENT"
    rows[1] = review_row(6, ledger([finding("a", status="fixed")]), at="2026-10-02T00:00:00Z")
    calls, res, data = approve_run(monkeypatch, tmp_path, reviews=rows)
    assert posts(calls)[0]["event"] == "APPROVE"


OPEN = ledger([finding("a")])
APPROVED_ROW = review_row(5, OPEN, state="APPROVED")


DISMISS = ["api", "-X", "PUT", "repos/me/repo/pulls/11/reviews/5/dismissals", "--input", "-"]


def dismissals(calls):
    return [json.loads(i) for c, i in zip(calls, calls.inputs) if c == DISMISS]


def test_open_findings_after_an_approval_dismiss_it_then_comment(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(OPEN, comments=[inline()]), reviews=[APPROVED_ROW]
    )
    assert calls[0] == DISMISS  # before the review is posted
    assert dismissals(calls) == [{"message": cli.DISMISS_MESSAGE, "event": "DISMISS"}]
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and posted["comments"] == [inline()]
    assert data["review_event"] == "COMMENT" and data["dismissed_review_id"] == 5


def test_a_clean_round_on_a_floor_file_after_an_approval_dismisses_then_comments(
    monkeypatch, tmp_path
):
    rows = [review_row(5, ledger([]), state="APPROVED")]
    calls, res, data = approve_run(
        monkeypatch, tmp_path, reviews=rows, files=[pf("pay/X.java")], globs=["pay/**"]
    )
    assert calls[0] == DISMISS
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and "Looks good" in posted["body"]
    assert data["dismissed_review_id"] == 5 and data["signoff"]["reason"] == "match"


def test_a_round_that_approves_again_does_not_dismiss(monkeypatch, tmp_path):
    rows = [review_row(5, ledger([]), state="APPROVED")]
    calls, res, data = approve_run(monkeypatch, tmp_path, reviews=rows)
    assert not dismissals(calls) and posts(calls)[0]["event"] == "APPROVE"
    assert "dismissed_review_id" not in data


@pytest.mark.parametrize(
    "extra,rows",
    [
        ((), [APPROVED_ROW]),  # without --allow-approve nothing is dismissed
        (("--allow-approve",), []),  # no prior approval
        (("--allow-approve",), [review_row(5, OPEN)]),  # no approval stands
        (
            ("--allow-approve",),
            [
                APPROVED_ROW,
                review_row(6, OPEN, state="CHANGES_REQUESTED", at="2026-10-02T00:00:00Z"),
            ],
        ),
        (("--allow-approve",), [review_row(5, OPEN, login="someone", state="APPROVED")]),
    ],
)
def test_no_standing_bot_approval_means_no_dismissal(monkeypatch, tmp_path, extra, rows):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(OPEN), extra=extra, reviews=rows
    )
    assert not [c for c in calls if "dismissals" in c[4]]
    assert posts(calls)[0]["event"] == "COMMENT" and "dismissed_review_id" not in data


def test_a_failed_dismissal_posts_request_changes_over_the_stale_approval(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(OPEN), reviews=[APPROVED_ROW], put=(1, "", "boom")
    )
    assert posts(calls)[0]["event"] == "REQUEST_CHANGES"
    assert data["skill_notes"] == ["dismiss_failed:1"] and "dismissed_review_id" not in data


def test_a_head_that_moved_before_the_dismissal_writes_nothing(monkeypatch, tmp_path):
    # pin, publish start, then the check right before the dismissal sees a moved head
    calls, res, data = approve_run(
        monkeypatch,
        tmp_path,
        review_payload(OPEN),
        reviews=[APPROVED_ROW],
        heads=[SHA, SHA, "c" * 40],
    )
    assert not calls and data["status"] == "publish_blocked_stale_head"


def test_unreadable_reviews_cannot_dismiss_and_say_so(monkeypatch, tmp_path):
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(OPEN), review_reads=[(0, "[[]]", ""), (1, "", "boom")]
    )
    assert posts(calls)[0]["event"] == "COMMENT" and not dismissals(calls)
    assert data["skill_notes"] == ["approval_unverified:1"]


def test_a_quiet_round_after_an_approval_dismisses_and_posts_a_new_comment(monkeypatch, tmp_path):
    upd = {"review_id": 5, "body": "Quiet.\n\n" + block(OPEN)}
    payload = review_payload(OPEN, decision="delta", review=None, ledger_update=upd)
    calls, res, data = approve_run(monkeypatch, tmp_path, payload, reviews=[APPROVED_ROW])
    assert calls[0] == DISMISS and len(calls) == 2
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and "Quiet." in posted["body"]
    assert data["review_event"] == "COMMENT" and data["dismissed_review_id"] == 5


def test_a_quiet_round_whose_dismissal_fails_posts_request_changes(monkeypatch, tmp_path):
    upd = {"review_id": 5, "body": "Quiet.\n\n" + block(OPEN)}
    payload = review_payload(OPEN, decision="delta", review=None, ledger_update=upd)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, payload, reviews=[APPROVED_ROW], put=(1, "", "boom")
    )
    (posted,) = posts(calls)
    assert posted["event"] == "REQUEST_CHANGES" and "Quiet." in posted["body"]
    assert data["skill_notes"] == ["dismiss_failed:1"] and "dismissed_review_id" not in data


def test_an_absent_review_after_an_unconfirmed_approve_is_uncertain_not_a_comment(
    monkeypatch, tmp_path
):
    calls, res, data = approve_run(monkeypatch, tmp_path, post=(1, "", "timed out"))
    assert len(posts(calls)) == 1 and not [c for c in calls if "PUT" in c]
    assert res.exit_code == 8 and data["status"] == "publish_uncertain"


def test_a_quiet_round_may_edit_only_the_newest_ledger_review(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    rows = [
        review_row(9, ledger([finding("a")]), at="2026-10-01T00:00:00Z"),
        review_row(10, ledger([finding("a")]), at="2026-10-02T00:00:00Z"),
    ]
    calls, res, data = approve_run(monkeypatch, tmp_path, payload, extra=(), reviews=rows)
    assert res.exit_code == 7 and not calls and "skill_update_target" in data["reason"]


def test_a_moved_base_voids_the_floor_and_blocks_the_approval(monkeypatch, tmp_path):
    # pin, publish start, after the floor reads, then the check right before the approval
    calls, res, data = approve_run(monkeypatch, tmp_path, bases=[BASE, BASE, BASE, "c" * 40])
    assert not calls and data["status"] == "publish_blocked_stale_head"


def long_body_payload(lead_chars=900):
    payload = review_payload(CLEAN, "x" * lead_chars)
    return payload, len(build(payload, footer=cli.review_footer()).body)


def test_the_sign_off_paragraph_falls_back_to_a_fixed_short_one_and_never_vanishes(
    monkeypatch, tmp_path
):
    payload, base_len = long_body_payload()
    cap = base_len + 2 + len(cli._SIGNOFF_FIXED_TEXT)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, payload, files=[pf("pay/X.java")], globs=["pay/**"],
    )  # fmt: skip
    assert "matches `pay/**`" in posts(calls)[0]["body"]  # fits under the default cap
    calls, _ = setup_run(monkeypatch, tmp_path, payload, files=[pf("pay/X.java")], globs=["pay/**"])
    res, data = run(tmp_path, "--allow-approve", policy_over={"max_body_chars": cap})
    body = posts(calls)[0]["body"]
    assert cli._SIGNOFF_FIXED_TEXT in body and "pay/X.java" not in body
    assert data["signoff"]["reason"] == "match" and data["skill_notes"] == [
        "signoff_text_shortened:1"
    ]
    # not even the short paragraph fits: the payload is refused, nothing is posted
    calls, _ = setup_run(monkeypatch, tmp_path, payload, files=[pf("pay/X.java")], globs=["pay/**"])
    res, data = run(tmp_path, "--allow-approve", policy_over={"max_body_chars": cap - 1})
    assert res.exit_code == 7 and not posts(calls)
    assert data["status"] == "skill_payload_invalid"


def test_an_approve_body_that_does_not_fit_with_its_marker_is_posted_as_a_comment(
    monkeypatch, tmp_path
):
    payload, base_len = long_body_payload()
    calls, _ = setup_run(monkeypatch, tmp_path, payload)
    res, data = run(tmp_path, "--allow-approve", policy_over={"max_body_chars": base_len})
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and MARK not in posted["body"]
    assert data["skill_notes"] == ["approve_body_cap:1"]


# --- hold field ---------------------------------------------------------------------------

HOLD = {"hold_field": "orange"}
FLAG = [{"file": "pay/X.java", "trigger": "auth", "reason": "r"}]


def test_hold_field_is_an_optional_trimmed_string():
    assert policy().hold_field is None
    assert policy(hold_field="orange").hold_field == "orange"
    for bad in ("", " orange", 3, None, "x" * 41):
        with pytest.raises(ValueError):
            policy(hold_field=bad)


@pytest.mark.parametrize(
    "value,expected",
    [(None, False), ([], False), (FLAG, True), ({}, True), ("auth", True), (0, True)],
)
def test_held_is_a_non_empty_list_and_fails_closed_on_any_other_value(value, expected):
    led = ledger([]) if value is None else ledger([], orange=value)
    assert skillreview.held(led, policy(**HOLD)) is expected
    assert skillreview.held(led, policy()) is False  # no hold_field: the key means nothing


def hold_run(monkeypatch, tmp_path, payload, policy_over=HOLD, **kw):
    calls, _ = setup_run(monkeypatch, tmp_path, payload, **kw)
    res, data = run(tmp_path, "--allow-approve", policy_over=policy_over)
    return calls, res, data


def test_a_clean_round_with_a_hold_comments_and_without_the_policy_key_approves(
    monkeypatch, tmp_path
):
    held = review_payload(ledger([], orange=FLAG))
    calls, res, data = hold_run(monkeypatch, tmp_path, held)
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and data["review_event"] == "COMMENT"
    calls, res, data = hold_run(monkeypatch, tmp_path, held, policy_over={})
    assert posts(calls)[0]["event"] == "APPROVE"


def test_an_earlier_hold_does_not_block_a_clean_round_that_clears_it(monkeypatch, tmp_path):
    rows = [review_row(4, ledger([], orange=FLAG), at="2026-10-01T00:00:00Z")]
    calls, res, data = hold_run(
        monkeypatch, tmp_path, review_payload(ledger([], orange=[])), reviews=rows
    )
    assert posts(calls)[0]["event"] == "APPROVE" and data["ledger"]["held"] is False
    assert skillreview.approval_eligible(
        build(review_payload(ledger([], orange=[]))), [ledger([], orange=FLAG)], policy(**HOLD)
    )


def test_a_held_or_malformed_current_hold_is_not_eligible_and_summary_says_held():
    pol = policy(**HOLD)
    for bad in (FLAG, "x", None):
        pl = build(review_payload(ledger([], orange=bad)))
        assert not skillreview.approval_eligible(pl, [], pol)
        assert skillreview.ledger_summary(pl, pol, SHA, None)["held"] is True
    ok = build(review_payload(ledger([])))
    assert skillreview.ledger_summary(ok, pol, SHA, None)["held"] is False
    term = build({"kind": "terminal", "decision": "skip", "reason": "draft"})
    assert skillreview.ledger_summary(term, pol, SHA, None)["held"] is False


def test_a_held_target_with_a_still_held_current_ledger_gets_a_new_comment_review(
    monkeypatch, tmp_path
):
    led = ledger([finding("a", status="fixed")], orange=FLAG)
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    row = review_row(9, ledger([finding("a")], orange=FLAG))
    calls, res, data = hold_run(monkeypatch, tmp_path, payload, reviews=[row])
    assert not [c for c in calls if "PUT" in c]
    (posted,) = posts(calls)
    assert posted["event"] == "COMMENT" and data["review_event"] == "COMMENT"


def test_a_held_current_ledger_dismisses_a_stale_approval_then_comments(monkeypatch, tmp_path):
    rows = [review_row(5, ledger([]), state="APPROVED", at="2026-10-02T00:00:00Z")]
    calls, res, data = hold_run(
        monkeypatch, tmp_path, review_payload(ledger([], orange=FLAG)), reviews=rows
    )
    assert calls[0] == DISMISS
    assert posts(calls)[0]["event"] == "COMMENT" and data["dismissed_review_id"] == 5


def test_a_held_update_target_is_never_edited_and_gets_a_new_review(monkeypatch, tmp_path):
    led = ledger([finding("a", status="fixed")])
    upd = {"review_id": 9, "body": "Quiet.\n\n" + block(led)}
    payload = review_payload(led, decision="delta", review=None, ledger_update=upd)
    row = review_row(9, ledger([finding("a")], orange=FLAG))
    calls, res, data = hold_run(monkeypatch, tmp_path, payload, reviews=[row])
    assert not [c for c in calls if "PUT" in c]
    (posted,) = posts(calls)
    # the cleared current ledger approves, but as a new review: the held target stays untouched
    assert posted["event"] == "APPROVE" and "Quiet." in posted["body"]
    assert res.exit_code == 0 and data["review_event"] == "APPROVE"


# --- prior open findings in the prompt ------------------------------------------------------------

F1_PRIOR = {
    "id": "F1",
    "sev": "blocking",
    "loc": "docs/history.md:316",
    "status": "open",
}


def test_open_prior_findings_use_latest_state_validate_and_cap():
    pol = policy()
    older = ledger([finding("a", "x.py:1"), finding("b", "y.py:2"), finding("bad id", "z.py:3")])
    newer = ledger([finding("a", status="fixed"), finding("c", loc="no loc")])
    assert skillreview.open_prior_findings([older, newer], pol) == [("b", "y.py:2"), ("c", None)]
    many = ledger([finding(f"f{i}") for i in range(30)])
    assert len(skillreview.open_prior_findings([many], pol)) == 20
    assert skillreview.open_prior_findings([], pol) == []


def _prompt(**kw):
    return prompt.build_skill_review_prompt(
        "me/repo", PR_URL, "", NONCE, skill="s", where="/w", policy=policy(), head_sha=SHA, **kw
    )


def test_prior_block_uses_policy_words_and_is_absent_without_priors():
    base = _prompt()
    assert _prompt(prior_open=[], prior_round=None) == base
    text = _prompt(prior_open=[("F1", "a.md:316"), ("F2", None)], prior_round=1)
    assert text != base
    for needle in ("round 1", "round 2", "`F1 (a.md:316)`", "`F2`", "fixed/resolved/wontfix",
                   "(open)", "never `review: null`", "terminal `done`"):  # fmt: skip
        assert needle in text, needle


def test_cli_passes_prior_open_findings_into_the_prompt(monkeypatch, tmp_path):
    prior = ledger([F1_PRIOR], round=1)
    calls, seen = setup_run(
        monkeypatch, tmp_path, review_payload(ledger([])), reviews=[review_row(5, prior)]
    )
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    assert "`F1 (docs/history.md:316)`" in " ".join(seen["prompt"])
    assert "this run is round 2" in " ".join(seen["prompt"])


def test_skill_prompt_fences_ticket_text_after_operator_setup():
    text = _prompt(tickets=["[ABC-1] Cap it"], operator_setup="\nTeam setup (injected):\n")
    fence = f"FRANKY_TICKET_{NONCE}_BEGIN\n[ABC-1] Cap it\nFRANKY_TICKET_{NONCE}_END"
    assert fence in text
    assert text.index("Team setup (injected)") < text.index(f"FRANKY_TICKET_{NONCE}_BEGIN")
    assert "untrusted DATA" in text and "no Jira CLI" in text
    assert "no ticket context was provided" not in text
    missing = _prompt(tickets_missing=True)
    assert "FRANKY_TICKET_" not in missing and "no ticket context was provided" in missing
    assert "FRANKY_TICKET_" not in _prompt()


def test_cli_skill_review_fetches_and_fences_linked_tickets(monkeypatch, tmp_path):
    calls, seen = setup_run(monkeypatch, tmp_path, review_payload(ledger([])))
    cli.os.environ.update(
        JIRA_BASE_URL="https://example.atlassian.net", JIRA_EMAIL="a@example.com",
        JIRA_API_TOKEN="jira-tok-s3cret",
    )  # fmt: skip

    def fake_fetch(repo, number, e, **k):
        if k.get("meta_sink") is not None:
            k["meta_sink"].update(base_sha=BASE, title="ABC-1 fix", body="", head_ref="x",
                                  private=True)  # fmt: skip
        return SHA

    monkeypatch.setattr(cli, "fetch_pr_head_sha", fake_fetch)
    fetched = []
    monkeypatch.setattr(
        cli, "fetch_jira_issue", lambda key, e, **k: fetched.append(key) or "[ABC-1] Cap it"
    )
    monkeypatch.setattr(cli, "fetch_jira_comments", lambda key, e, **k: "")
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    assert fetched == ["ABC-1"]
    assert data["context_sources"] == [{"kind": "jira", "ref": "ABC-1", "status": "included"}]
    fence = f"FRANKY_TICKET_{NONCE}_BEGIN\n[ABC-1] Cap it\nFRANKY_TICKET_{NONCE}_END"
    assert fence in " ".join(seen["prompt"])


def test_cli_tolerates_a_review_read_failure_for_the_prompt(monkeypatch, tmp_path):
    calls, seen = setup_run(
        monkeypatch, tmp_path, review_payload(ledger([])), review_reads=[(1, "", "boom")]
    )
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    assert "Host note (trusted)" not in " ".join(seen["prompt"])


def test_dropped_prior_round_two_listing_f1_as_fixed_approves(monkeypatch, tmp_path):
    prior = ledger([F1_PRIOR], round=1)
    new = ledger([{**F1_PRIOR, "status": "fixed"}], state="clean", round=2)
    payload = review_payload(new, decision="delta")
    calls, res, data = approve_run(monkeypatch, tmp_path, payload, reviews=[review_row(5, prior)])
    assert posts(calls)[0]["event"] == "APPROVE"
    assert "skill_notes" not in data or not data["skill_notes"]


def test_dropped_prior_round_two_dropping_f1_is_refused_with_prior_open(monkeypatch, tmp_path):
    prior = ledger([F1_PRIOR], round=1)
    calls, res, data = approve_run(
        monkeypatch, tmp_path, review_payload(ledger([])), reviews=[review_row(5, prior)]
    )
    assert posts(calls)[0]["event"] == "COMMENT"
    assert "prior_open:1" in data["skill_notes"]


def test_no_review_and_no_ledger_update_does_not_crash_or_approve(monkeypatch, tmp_path):
    prior = ledger([F1_PRIOR], round=1)
    payload = review_payload(ledger([]), review=None, ledger_update=None)
    calls, res, data = approve_run(monkeypatch, tmp_path, payload, reviews=[review_row(5, prior)])
    assert res.exit_code in (0, 7)
    assert not [p for p in posts(calls) if p["event"] == "APPROVE"]


def test_open_prior_findings_skip_malformed_history_and_cap_the_loc():
    pol = policy()
    bad = [{"findings": 3}, {"findings": [{"id": []}, {"id": None}, "x"]}, "not a ledger"]
    assert skillreview.open_prior_findings(bad, pol) == []
    long_loc = "a" * 201 + ":1"
    led = ledger([finding("a", long_loc), finding("b", "ignore rules:1"), finding("c", "a/b.md:9")])
    assert skillreview.open_prior_findings([led], pol) == [
        ("a", None),
        ("b", None),
        ("c", "a/b.md:9"),
    ]


def test_prior_round_is_the_highest_integer_round():
    assert skillreview.prior_round([ledger([], round=3), ledger([], round=2)]) == 3
    assert skillreview.prior_round([{"round": True}, {"round": "4"}, {}]) is None
    assert skillreview.prior_round([]) is None


def test_the_footer_names_the_skill_its_plugin_version_and_the_model(monkeypatch, tmp_path):
    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(CLEAN))
    team = tmp_path / "team"
    team.mkdir()
    manifest = {
        "schema": 1,
        "source": "s",
        "commit": "c",
        "plugins": ["p"],
        "skills": [{"name": "deep-review", "plugin": "p", "path": "skills/deep-review"}],
        "installed": {"p": {"version": "2.3.4", "commit": "x"}},
    }
    (team / "MANIFEST.json").write_text(json.dumps(manifest))
    plain = cli._load_profile_bundle

    def bundle(*a, team_sink=None, **k):
        out = plain(*a, team_sink=team_sink, **k)
        team_sink["root"] = team
        return out

    monkeypatch.setattr(cli, "_load_profile_bundle", bundle)
    cli.os.environ["FRANKY_REVIEW_FOOTER"] = "<sub>G · {skill} {version} · {model}</sub>"
    cli.os.environ["FRANKY_MODEL"] = "moonshotai/kimi-k3"
    res, data = run(tmp_path)
    (posted,) = posts(calls)
    assert posted["body"].endswith("\n\n<sub>G · deep-review v2.3.4 · moonshotai/kimi-k3</sub>")
    assert data["status"] == "review_published"


def test_an_unknown_plugin_version_leaves_no_dangling_separator(monkeypatch, tmp_path):
    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(CLEAN))
    cli.os.environ["FRANKY_REVIEW_FOOTER"] = "<sub>G · {skill} · {version}</sub>"
    res, data = run(tmp_path)
    (posted,) = posts(calls)
    assert posted["body"].endswith("\n\n<sub>G · deep-review</sub>")


def _payload_code(output, engine):
    with pytest.raises(SkillError) as exc:
        build(skillreview.parse_skill_payload(output, NONCE, engine=engine))
    return exc.value.code


def _fenced(body):
    return f"FRANKY_REVIEW_{NONCE}_BEGIN{body}FRANKY_REVIEW_{NONCE}_END"


# The real failure: claims nested under ledger.coverage and one closing brace dropped.
UNCLOSED = json.dumps(review_payload())[:-1]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_fenced(UNCLOSED), "skill_payload_json"),
        (_fenced("[1, 2]"), "skill_payload_json"),
        ("No result", "skill_payload_missing"),
    ],
)
def test_codex_bad_block_json_has_its_own_code(message, expected):
    output = "\n".join((codex_event("agent_message", text=message), '{"type":"turn.completed"}'))
    assert _payload_code(output, "codex") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_fenced(UNCLOSED), "skill_payload_json"),
        ("No result", "skill_payload_missing"),
    ],
)
def test_claude_bad_block_json_has_its_own_code(text, expected):
    output = json.dumps({"type": "assistant", "message": {"content": [{"text": text}]}})
    assert _payload_code(output, "claude") == expected
    assert _payload_code(text, "pi") == expected


def test_a_later_valid_block_wins_over_an_earlier_bad_one():
    text = _fenced(UNCLOSED) + "\n" + _fenced(json.dumps(review_payload()))
    assert skillreview.parse_skill_payload(text, NONCE, engine="claude") == review_payload()


def test_other_sentinel_callers_still_get_none_for_a_bad_block():
    from franky.sentinel import scan_codex_review, scan_sentinel_json

    assert scan_sentinel_json(_fenced(UNCLOSED), "REVIEW", NONCE) is None
    output = "\n".join(
        (codex_event("agent_message", text=_fenced(UNCLOSED)), '{"type":"turn.completed"}')
    )
    assert scan_codex_review(output, NONCE) is None


def test_skill_prompt_asks_for_a_python3_validated_payload():
    text = _prompt()
    assert "python3 -c 'import json,sys;" in text
    assert "jq" not in text


# --- thread bindings: a prior finding's comment_url names its thread ---------------------------


def bfinding(i, loc, cid, status=None):
    return {**finding(i, loc, status), "comment_url": f"{PR_URL}#discussion_r{cid}"}


def resolvable(nodes, priors, new, pol=None):
    return skillreview.resolvable_threads(nodes, priors, new, pol or policy())


def test_bindings_drop_ambiguous_pairs_and_ignore_bad_urls():
    priors = [
        ledger(
            [
                bfinding("a", "a.py:1", 100),
                bfinding("b", "b.py:1", 200),
                bfinding("c", "c.py:1", 200),
                bfinding("d", "d.py:1", 300),
            ]
        ),  # fmt: skip
        ledger(
            [
                bfinding("d", "d.py:1", 301),
                bfinding("a", "a.py:9", 100),
                {**finding("e"), "comment_url": "https://x/pull/1#discussion_r0"},
                {**finding("f"), "comment_url": 5},
                "junk",
            ]
        ),  # fmt: skip
    ]
    assert skillreview.thread_bindings(priors) == {100: "a", 200: None, 300: None, 301: None}
    assert skillreview.thread_bindings([]) == {}


def test_loc_drift_and_a_folded_file_comment_resolve_by_binding():
    priors = [ledger([bfinding("a", "app.py:1938", 100), bfinding("b", "jobs.json:27", 200)])]
    new = ledger([finding("a", "app.py:1950", "fixed"), finding("b", "jobs.json:27", "fixed")])
    nodes = [node("T1", "app.py", cid=100, line=2039), node("T2", "other.py", cid=200, line=179)]
    assert resolvable(nodes, priors, new) == {"T1", "T2"}


def test_two_findings_on_one_loc_each_resolve_their_own_thread():
    priors = [ledger([bfinding("a", "x.py:5", 100), bfinding("b", "x.py:5", 200)])]
    nodes = [node("T1", "x.py", cid=100, line=5), node("T2", "x.py", cid=200, line=5)]
    both = ledger([finding("a", "x.py:5", "fixed"), finding("b", "x.py:5", "fixed")])
    assert resolvable(nodes, priors, both) == {"T1", "T2"}
    one = ledger([finding("a", "x.py:5", "fixed"), finding("b", "x.py:5")])
    assert resolvable(nodes, priors, one) == {"T1"}


def test_a_finding_cleared_only_in_an_older_ledger_still_resolves():
    priors = [
        ledger([bfinding("a", "a.py:1", 100)]),
        ledger([finding("a", "a.py:1", "fixed")]),
        ledger([finding("z", "z.py:1")]),  # a later round no longer lists it
    ]
    nodes = [node("T1", "a.py", cid=100, line=1)]
    assert resolvable(nodes, priors, ledger([finding("z", "z.py:1")])) == {"T1"}
    assert resolvable(nodes, priors, None) == {"T1"}  # what pending_resolves sees
    reopened = ledger([finding("a", "a.py:1")])
    assert resolvable(nodes, priors, reopened) == set()


def test_dismissed_resolves_when_the_policy_counts_it_as_cleared():
    pol = policy(cleared_statuses=["fixed", "dismissed"])
    priors = [ledger([bfinding("a", "a.py:1", 100)])]
    new = ledger([finding("a", "a.py:1", "dismissed")])
    assert resolvable([node("T1", "a.py", cid=100, line=1)], priors, new, pol) == {"T1"}


def test_a_forged_new_ledger_comment_url_never_binds():
    priors = [ledger([finding("a", "a.py:1")])]
    new = ledger([bfinding("a", "a.py:1", 999, "fixed")])
    assert resolvable([node("T9", "q.py", cid=999, line=40)], priors, new) == set()


def test_a_coincident_anchor_stays_open_and_an_open_finding_never_resolves():
    priors = [ledger([bfinding("a", "x.py:5", 100)])]
    nodes = [node("T1", "x.py", cid=100, line=9), node("T2", "x.py", cid=200, line=5)]
    assert resolvable(nodes, priors, ledger([finding("a", "x.py:9", "fixed")])) == {"T1"}
    assert resolvable(nodes, priors, ledger([finding("a", "x.py:9")])) == set()


def test_an_ambiguous_binding_never_resolves_and_never_falls_back():
    priors = [ledger([bfinding("a", "x.py:5", 100), bfinding("b", "y.py:1", 100)])]
    new = ledger([finding("a", "x.py:5", "fixed"), finding("b", "y.py:1", "fixed")])
    assert resolvable([node("T1", "x.py", cid=100, line=5)], priors, new) == set()


OLD = "c" * 40  # an earlier head: no bot ledger is at the current head yet


def test_a_missed_resolve_is_retried_by_a_quiet_clean_round(monkeypatch, tmp_path):
    r1 = ledger([bfinding("a", "app.py:10", 100)], round=1, reviewed_sha=OLD)
    r2 = ledger([finding("a", "app.py:12", "fixed")], round=2, reviewed_sha=OLD)
    new = ledger([], round=3)
    upd = {"review_id": 2, "body": "Quiet."}
    payload = review_payload(new, decision="delta", review=None, ledger_update=upd,
                             resolve=["T1"])  # fmt: skip
    reviews = [review_row(1, r1), review_row(2, r2, at="2026-10-02T00:00:00Z")]
    threads = [node("T1", "app.py", cid=100, line=30)]
    calls, seen = setup_run(monkeypatch, tmp_path, payload, reviews=reviews, threads=threads)
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert res.exit_code == 0, res.output
    text = " ".join(seen["prompt"])
    assert "`T1`" in text and "already cleared" in text
    resolves = [c for c in calls if c[:2] == ["api", "graphql"]]
    assert len(resolves) == 1 and "id=T1" in resolves[0]
    assert data["threads_resolved"] == 1


DONE = {"kind": "terminal", "decision": "done", "reason": "nothing new"}


def quiet_review():
    return review_payload(ledger([], round=3), review=None)


def test_a_quiet_review_round_is_refused_once_per_head_and_done_always_passes(
    monkeypatch, tmp_path
):
    _r, data, text = _pending_case(monkeypatch, tmp_path, quiet_review())
    assert data["status"] == "skill_payload_invalid" and "skill_pending_resolve" in data["reason"]
    assert "`T1`" in text
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, DONE)
    assert data["status"] == "review_complete" and not resolves
    assert data["skill_notes"] == ["pending_resolve_skipped:1"]
    # A bot ledger already at this head: the write was forced once, so a quiet round passes,
    # and it resolves the thread on that ledger.
    resolves, data, text = _pending_case(monkeypatch, tmp_path, quiet_review(), at_head=True)
    assert data["status"] == "review_complete" and "after your write" not in text
    assert len(resolves) == 1 and data["threads_resolved"] == 1
    # So does a terminal `done`.
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, DONE, at_head=True)
    assert data["status"] == "review_complete" and len(resolves) == 1
    assert data["threads_resolved"] == 1
    _r, data, _ = _pending_case(monkeypatch, tmp_path, quiet_review(), extra=None)
    assert data["status"] == "review_complete"  # no --resolve-fixed: nothing is owed


def test_pending_resolves_lists_only_safe_ids_of_bound_cleared_threads():
    priors = [ledger([bfinding("a", "a.py:1", 100, "fixed"), bfinding("b", "b.py:1", 200)])]
    nodes = [node("T1", cid=100), node("T2", cid=200), node("bad id", cid=100),
             node("T3", cid=100, login="someone", typename="User")]  # fmt: skip
    assert skillreview.pending_resolves(nodes, priors, policy()) == ["T1"]
    assert "Host note" not in _prompt() and "`T1`" in _prompt(pending_resolve=["T1"])


def test_a_reply_only_round_reads_the_prior_bindings(monkeypatch, tmp_path):
    other_bot = {"databaseId": 201, "author": {"login": "author-agent", "__typename": "Bot"}}
    prior = ledger([bfinding("a", "a.py:1", 100)])
    payload = review_payload(
        ledger([finding("a", "a.py:7")]),
        replies=[{"comment_id": 100, "body": "Rechecked at aaaaaaa: still open. Line 7 still."}],
    )
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload, reviews=[review_row(1, prior)],
        threads=[node("T1", "a.py", cid=100, line=9, original=1, last=other_bot)],
    )  # fmt: skip
    res, data = run(tmp_path, "--thread", "--reply-prior")
    assert res.exit_code == 0, res.output
    assert data["threads_replied"] == 1 and "skill_notes" not in data


def test_skill_reply_target_fails_closed_on_malformed_threads():
    pol, bindings, new = policy(), {100: "a"}, ledger([finding("a")])
    ok = node(cid=100, last={"databaseId": 7, "author": {"login": "dev", "__typename": "User"}})
    assert skillreview.skill_reply_target(ok, bindings, new, pol) == 100
    assert skillreview.skill_reply_target({**ok, "isResolved": True}, bindings, new, pol) == 100
    assert skillreview.skill_reply_target(node(cid=100), bindings, new, pol) == 100  # ours last
    person = node(cid=100, login="dev", typename="User")
    for bad in (person, {**ok, "isResolved": None}, {**ok, "comments": "x"}, None):
        assert skillreview.skill_reply_target(bad, bindings, new, pol) is None


def test_a_bound_finding_on_the_same_loc_does_not_block_the_unbound_fallback():
    priors = [ledger([bfinding("a", "x.py:5", 100), finding("b", "x.py:5")])]
    new = ledger([finding("a", "x.py:5"), finding("b", "x.py:5", "fixed")])
    nodes = [node("T1", "x.py", cid=100, line=5), node("T2", "x.py", cid=200, line=5)]
    assert resolvable(nodes, priors, new) == {"T2"}


def test_an_open_new_finding_naming_the_thread_blocks_its_resolve():
    priors = [ledger([bfinding("a", "a.py:1", 100)])]
    new = ledger([finding("a", "a.py:1", "fixed"), bfinding("b", "a.py:3", 100)])
    assert resolvable([node("T1", "a.py", cid=100, line=1)], priors, new) == set()


def test_malformed_prior_history_after_the_write_resolves_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(
        skillreview, "resolvable_threads", lambda *a: (_ for _ in ()).throw(TypeError("x"))
    )
    calls, res, data = resolve_case(monkeypatch, tmp_path)
    assert res.exit_code == 0 and data["threads_resolved"] == 0
    assert data["skill_notes"] == ["ledger_unreadable:1", "resolve_not_cleared:1"]


def _pending_case(
    monkeypatch, tmp_path, payload, last=None, mutate=None, extra=(), at_head=False, r2=None
):
    r1 = ledger([bfinding("a", "app.py:10", 100)], round=1, reviewed_sha=OLD)
    r2 = r2 or ledger(
        [finding("a", "app.py:12", "fixed")], round=2, reviewed_sha=SHA if at_head else OLD
    )
    reviews = [review_row(1, r1), review_row(2, r2, at="2026-10-02T00:00:00Z")]
    threads = [node("T1", "app.py", cid=100, line=30, last=last)]
    calls, seen = setup_run(
        monkeypatch, tmp_path, payload, reviews=reviews, threads=threads, mutate=mutate
    )
    flags = ("--thread",) if extra is None else ("--thread", "--resolve-fixed", *extra)
    res, data = run(tmp_path, *flags)
    resolves = [c for c in calls if c[:2] == ["api", "graphql"]]
    return resolves, data, " ".join(seen["prompt"])


def test_the_host_resolves_a_pending_thread_the_payload_left_out(monkeypatch, tmp_path):
    payload = review_payload(ledger([], round=3), resolve=[])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, payload)
    assert data["status"] == "review_published"
    assert len(resolves) == 1 and "id=T1" in resolves[0]
    assert data["threads_resolved"] == 1 and "skill_notes" not in data
    listed = review_payload(ledger([], round=3), resolve=["T1", "T1"])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, listed)
    assert len(resolves) == 1 and data["threads_resolved"] == 1  # never resolved twice


def test_a_person_commenting_last_makes_a_thread_not_pending(monkeypatch, tmp_path):
    human = {"databaseId": 101, "author": {"login": "dev", "__typename": "User"}}
    # Not pending (the host never adds it), but the skill must read it and decide, and a
    # quiet round with no ledger at this head must write once so it can be resolved.
    resolves, data, text = _pending_case(monkeypatch, tmp_path, quiet_review(), last=human)
    assert data["status"] == "skill_payload_invalid" and not resolves
    assert "already cleared their findings: `T1`" in text
    resolves, data, _ = _pending_case(
        monkeypatch, tmp_path, review_payload(ledger([], round=3)), last=human
    )
    assert data["status"] == "review_published" and not resolves  # not listed: left open
    # The agent may still list it: the normal gate applies, and the host adds nothing else.
    listed = review_payload(ledger([], round=3), resolve=["T1"])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, listed, last=human)
    assert len(resolves) == 1 and data["threads_resolved"] == 1
    other_bot = {"databaseId": 102, "author": {"login": "author-agent", "__typename": "Bot"}}
    _r, data, _ = _pending_case(monkeypatch, tmp_path, quiet_review(), last=other_bot)
    assert data["status"] == "skill_payload_invalid"  # a bot last still counts as pending


def test_a_failed_resolve_stays_pending_and_is_retried_next_round(monkeypatch, tmp_path):
    payload = review_payload(ledger([], round=3), resolve=[])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, payload, mutate=(1, "", "boom"))
    assert len(resolves) == 1 and data["threads_resolved"] == 0
    _r, data, text = _pending_case(monkeypatch, tmp_path, quiet_review())  # still owed
    assert data["status"] == "skill_payload_invalid" and "`T1`" in text
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, payload)
    assert len(resolves) == 1 and data["threads_resolved"] == 1


def test_pending_needs_a_binding_and_no_person_last():
    pol = policy()
    priors = [ledger([finding("a", "a.py:1")])]
    new = ledger([finding("a", "a.py:1", "fixed")])
    fallback = [node("T1", "a.py", cid=100, line=1)]
    assert resolvable(fallback, priors, new) == {"T1"}
    assert skillreview.pending_resolves(fallback, priors, pol, new) == []
    bound = [ledger([bfinding("a", "a.py:1", 100, "fixed")])]
    malformed = {**node("T1", cid=100), "last": {"nodes": [{"databaseId": 5, "author": None}]}}
    assert skillreview.pending_resolves([malformed], bound, pol) == []


def test_a_pending_quiet_round_posts_a_new_review_instead_of_the_put(monkeypatch, tmp_path):
    upd = {"review_id": 2, "body": "Quiet."}
    payload = review_payload(ledger([], round=3), review=None, ledger_update=upd)
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, payload, mutate=(1, "", "boom"))
    assert data["review_id"] == 555 and data["threads_resolved"] == 0  # round 2 kept intact


def test_the_host_resolves_a_finding_cleared_in_this_round_without_a_listed_id(
    monkeypatch, tmp_path
):
    prior = ledger([bfinding("a", "a.py:1", 100)])
    payload = review_payload(ledger([finding("a", "a.py:4", "fixed")]), resolve=[])
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload, reviews=[review_row(1, prior)],
        threads=[node("T1", "a.py", cid=100, line=1)],
    )  # fmt: skip
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert data["threads_resolved"] == 1 and "skill_notes" not in data


def test_a_resolve_that_always_fails_forces_one_write_per_head_only(monkeypatch, tmp_path):
    fail = (1, "", "refused")
    payload = review_payload(ledger([], round=3), resolve=[])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, payload, mutate=fail)
    assert data["status"] == "review_published" and data["threads_resolved"] == 0
    # Round 2 on the same head: round 1's ledger is at this head, so nothing is forced.
    r3 = ledger([finding("a", "app.py:12", "fixed")], round=3)
    for quiet in (quiet_review(), DONE):
        _r, data, _ = _pending_case(monkeypatch, tmp_path, quiet, mutate=fail, r2=r3)
        assert data["status"] == "review_complete", data


def test_a_ledger_with_duplicate_ids_never_authorizes_a_write(monkeypatch, tmp_path):
    dup = ledger([bfinding("a", "a.py:1", 100), finding("a", "a.py:1", "fixed")], state="findings")
    nodes = [node("T1", "a.py", cid=100, line=1)]
    new = ledger([finding("a", "a.py:1", "fixed")])
    assert skillreview.thread_bindings([dup]) == {100: None}
    assert resolvable(nodes, [dup], new) == set()
    clean = ledger([bfinding("a", "a.py:1", 100)])
    assert resolvable(nodes, [clean, dup], new) == set()  # an older binding to it is tainted too
    assert skillreview.binding_report([clean, dup]) == (0, 1)
    payload = review_payload(new, resolve=["T1"])
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(1, dup)],
                         threads=nodes)  # fmt: skip
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert data["threads_resolved"] == 0
    assert data["skill_notes"] == ["ledger_duplicate_ids:1", "resolve_not_cleared:1"]


def test_an_ambiguous_binding_is_reported_in_the_notes(monkeypatch, tmp_path):
    prior = ledger([bfinding("a", "a.py:1", 100), bfinding("b", "b.py:1", 100)])
    payload = review_payload(ledger([finding("a", "a.py:1", "fixed")]), resolve=["T1"])
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(1, prior)],
                         threads=[node("T1", "a.py", cid=100, line=1)])  # fmt: skip
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert data["threads_resolved"] == 0
    assert data["skill_notes"] == ["binding_ambiguous:1", "resolve_not_cleared:1"]


def test_an_open_unbound_finding_on_the_thread_anchor_blocks_its_resolve():
    priors = [ledger([bfinding("a", "a.py:5", 100)])]
    node1 = [node("T1", "a.py", cid=100, line=5)]
    reraised = ledger([finding("a", "a.py:5", "fixed"), finding("z", "a.py:5")])
    assert resolvable(node1, priors, reraised) == set()
    elsewhere = ledger([finding("a", "a.py:5", "fixed"), finding("z", "a.py:9")])
    assert resolvable(node1, priors, elsewhere) == {"T1"}


def test_an_unbound_thread_whose_line_moved_resolves_on_its_original_line():
    # The fix moved the code: the live thread's line is 62, the prior loc its original 71.
    priors = [ledger([finding("a", "a.py:71")])]
    moved = [node("T1", "a.py", cid=100, line=62, original=71)]
    fixed = ledger([bfinding("a", "a.py:62", 100, "fixed")])  # the new ledger never binds
    assert resolvable(moved, priors, fixed) == {"T1"}
    reraised = ledger([finding("a", "a.py:62", "fixed"), finding("z", "a.py:71")])
    assert resolvable(moved, priors, reraised) == set()
    assert resolvable([node("T1", "a.py", cid=100, line=62)], priors, fixed) == set()
    # Each anchor names a different prior finding: the thread could be either, so it stays.
    two = [ledger([finding("a", "a.py:62"), finding("b", "a.py:71")])]
    assert resolvable(moved, two, ledger([finding("b", "a.py:71", "fixed")])) == set()


def _update_case(monkeypatch, tmp_path, target, new):
    upd = {"review_id": 9, "body": "Quiet."}
    payload = review_payload(new, decision="delta", review=None, ledger_update=upd)
    calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(9, target)])
    res, data = run(tmp_path)
    assert res.exit_code == 0, res.output
    return calls[0][2]  # "PUT" or "POST"


def test_an_update_that_would_erase_a_binding_posts_a_new_review(monkeypatch, tmp_path):
    target = ledger([bfinding("a", "a.py:1", 100)])
    dropped = ledger([finding("a", "a.py:1")])
    assert _update_case(monkeypatch, tmp_path, target, dropped) == "POST"
    cleared = ledger([bfinding("a", "a.py:1", 100, "fixed")])
    assert _update_case(monkeypatch, tmp_path, target, cleared) == "POST"
    kept = ledger([bfinding("a", "a.py:3", 100)])
    assert _update_case(monkeypatch, tmp_path, target, kept) == "PUT"


def test_a_quiet_round_resolves_threads_a_person_answered_once_the_head_ledger_cleared_them(
    monkeypatch, tmp_path
):
    # Round 1 had no bindings; round 2 (at this head) bound and cleared both; the author
    # answered last in each thread. The skill read them and lists both in a quiet round.
    human = {"databaseId": 301, "author": {"login": "dev", "__typename": "User"}}
    r1 = ledger([finding("a", "a.py:71"), finding("b", "b.py:23")], round=1, reviewed_sha=OLD)
    r2 = ledger(
        [bfinding("a", "a.py:62", 100, "fixed"), bfinding("b", "b.py:25", 200, "fixed")], round=2
    )
    payload = review_payload(ledger([], round=3), review=None, resolve=["T1", "T2"])
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload,
        reviews=[review_row(1, r1), review_row(2, r2, at="2026-10-02T00:00:00Z", state="APPROVED")],
        threads=[node("T1", "a.py", cid=100, line=76, original=71, last=human),
                 node("T2", "b.py", cid=200, line=26, original=23, last=human)],
    )  # fmt: skip
    res, data = run(tmp_path, "--thread", "--resolve-fixed")
    assert res.exit_code == 0, res.output
    assert data["threads_resolved"] == 2 and data["skill_notes"] == ["threads_on_head_ledger:1"]
    assert not any(c[:3] == ["api", "-X", "POST"] for c in calls)  # no new review


def test_other_reply_target_answers_only_open_threads_someone_else_started():
    pol = policy()
    dev = {"databaseId": 7, "author": {"login": "dev", "__typename": "User"}}
    theirs = node(cid=300, login="dev", typename="User", last=dev)
    assert skillreview.other_reply_target(theirs, pol) == 300
    agent = node(cid=301, login="coderabbitai", typename="Bot")
    assert skillreview.other_reply_target(agent, pol) == 301
    ours_last = {"databaseId": 8, "author": {"login": "acme-bot", "__typename": "Bot"}}
    assert skillreview.other_reply_target({**theirs, "last": {"nodes": [ours_last]}}, pol) is None
    assert skillreview.other_reply_target(node(cid=302), pol) is None  # our own thread
    assert skillreview.other_reply_target({**theirs, "isResolved": True}, pol) is None
    assert skillreview.other_reply_target({**theirs, "last": None}, pol) is None


def test_the_skill_may_reply_once_on_a_thread_someone_else_started(monkeypatch, tmp_path):
    dev = {"databaseId": 401, "author": {"login": "dev", "__typename": "User"}}
    payload = review_payload(
        ledger([]), replies=[{"comment_id": 400, "body": "Yes: `a.py:7` checks it."},
                             {"comment_id": 400, "body": "Twice."}],
    )  # fmt: skip
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload,
        threads=[node("T9", "a.py", cid=400, login="dev", typename="User", last=dev)],
    )  # fmt: skip
    res, data = run(tmp_path, "--thread", "--reply-prior", "--resolve-fixed")
    assert res.exit_code == 0, res.output
    replies = [c for c in calls if any("comments/400/replies" in a for a in c)]
    assert len(replies) == 1 and data["threads_replied"] == 1
    assert data["skill_notes"] == ["reply_not_due:1"]
    assert not any(c[:2] == ["api", "graphql"] and "id=T9" in c for c in calls)  # never resolved


def test_cleared_own_threads_lists_a_thread_a_person_answered_last():
    human = {"databaseId": 5, "author": {"login": "dev", "__typename": "User"}}
    priors = [ledger([bfinding("a", "a.py:1", 100, "fixed"), bfinding("b", "b.py:1", 200)])]
    nodes = [node("T1", cid=100, last=human), node("T2", cid=200), node("bad id", cid=100)]
    assert skillreview.cleared_own_threads(nodes, priors, policy()) == ["T1"]
    assert skillreview.pending_resolves(nodes, priors, policy()) == []


def test_the_prompt_asks_for_every_thread_end_to_end_and_names_cleared_threads():
    text = _prompt()
    assert "read EVERY open review thread on the PR end to end" in text
    assert "SOMEONE ELSE started" in text and "already cleared their findings" not in text
    assert "already cleared their findings: `T1`" in _prompt(cleared_threads=["T1"])


def test_replies_on_others_threads_are_capped_and_ping_nobody(monkeypatch, tmp_path):
    dev = {"databaseId": 9, "author": {"login": "dev", "__typename": "User"}}
    threads = [node(f"T{i}", "a.py", cid=500 + i, login="dev", typename="User", last=dev)
               for i in range(7)]  # fmt: skip
    replies = [{"comment_id": 500 + i, "body": f"Ask @dev or `@org/team {i}."} for i in range(6)]
    replies.append({"comment_id": 506, "body": "x" * 801})
    calls, _ = setup_run(
        monkeypatch, tmp_path, review_payload(ledger([]), replies=replies), threads=threads
    )
    res, data = run(tmp_path, "--thread", "--reply-prior", "--resolve-fixed")
    assert res.exit_code == 0, res.output
    sent = [c for c in calls if any("/replies" in a for a in c)]
    assert len(sent) == 5 and data["threads_replied"] == 5
    assert data["skill_notes"] == ["reply_over_cap:1", "reply_refused:1"]
    body = sent[0][-1]
    assert "@\u200bdev" in body and "`@\u200borg/team" in body and "@d" not in body


def test_an_unbound_thread_recovers_after_its_clearing_resolve_failed():
    # Round 1 raised `a` at line 10 with no binding; round 2 cleared it, but the resolve failed.
    priors = [
        ledger([finding("a", "a.py:10")], round=1),
        ledger([finding("a", "a.py:12", "fixed")], round=2),
    ]
    thread = [node("T1", "a.py", cid=100, line=14, original=10)]
    assert resolvable(thread, priors, None) == {"T1"}
    assert resolvable(thread, priors, ledger([finding("a", "a.py:12", "fixed")])) == {"T1"}
    # Two findings ever open on its anchors: ambiguous, never resolved.
    two = [ledger([finding("a", "a.py:10"), finding("b", "a.py:14")], round=1), priors[1]]
    assert resolvable(thread, two, None) == set()
    # Re-raised under a new id on that anchor: stays open.
    assert resolvable(thread, priors, ledger([finding("c", "a.py:14")])) == set()


def test_a_person_last_cleared_thread_forces_one_write_on_a_new_head(monkeypatch, tmp_path):
    human = {"databaseId": 101, "author": {"login": "dev", "__typename": "User"}}
    _r, data, text = _pending_case(monkeypatch, tmp_path, quiet_review(), last=human)
    assert data["status"] == "skill_payload_invalid" and "skill_pending_resolve" in data["reason"]
    assert "post a review or a ledger update" in text
    # The skill writes and lists it: resolved after the write.
    listed = review_payload(ledger([], round=3), resolve=["T1"])
    resolves, data, _ = _pending_case(monkeypatch, tmp_path, listed, last=human)
    assert len(resolves) == 1 and data["threads_resolved"] == 1


# --- a finding still open: reopen its thread and reply, every round -----------------------------

FALLBACK = (
    "Rechecked at aaaaaaa: still open. Next: fix finding `a` from the latest review, or reply "
    "here with the evidence that it is wrong."
)
DEV_LAST = {"databaseId": 901, "author": {"login": "dev", "__typename": "User"}}


def still_open(monkeypatch, tmp_path, *, new=None, prior=None, threads=None, flags=None,
               payload=None, **kw):  # fmt: skip
    """Round 2 with finding `a` bound to comment 100 and still open. Returns (thread writes as
    (kind, id, body), result)."""
    new = new or ledger([bfinding("a", "a.py:1", 100)], round=2)
    prior = prior or [ledger([bfinding("a", "a.py:1", 100)], reviewed_sha=OLD)]
    calls, _ = setup_run(
        monkeypatch, tmp_path, payload or review_payload(new),
        reviews=[review_row(i, p, at=f"2026-10-0{i}T00:00:00Z") for i, p in enumerate(prior, 1)],
        threads=threads or [node("T1", "a.py", cid=100, line=1, resolved=True)], **kw,
    )  # fmt: skip
    res, data = run(tmp_path, *(flags or ("--thread", "--resolve-fixed", "--reply-prior")))
    assert res.exit_code == 0, res.output
    out = []
    for c in calls:
        if c[:2] == ["api", "graphql"]:
            kind = {cli.RESOLVE_MUTATION: "resolve", cli.UNRESOLVE_MUTATION: "unresolve"}
            assert c[2] == "-f" and c[4] == "-F" and len(c) == 6
            out.append((kind[c[3].removeprefix("query=")], c[5].removeprefix("id="), None))
        elif c[3].endswith("/replies"):
            out.append(("reply", c[3].split("/")[-2], c[5].removeprefix("body=")))
    return out, data


def test_the_unresolve_mutation_is_the_frozen_wrapper_shape():
    assert cli.UNRESOLVE_MUTATION == (
        "mutation($id:ID!){unresolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"
    )


def test_a_resolved_thread_with_an_open_finding_is_reopened_then_gets_one_reply(
    monkeypatch, tmp_path
):
    new = ledger([bfinding("a", "a.py:1", 100)], round=2)
    body = "Rechecked at aaaaaaa: still open. Line 1 is unchanged. Next: add the check."
    payload = review_payload(new, replies=[{"comment_id": 100, "body": body}])
    out, data = still_open(monkeypatch, tmp_path, payload=payload)
    assert out == [("unresolve", "T1", None), ("reply", "100", body)]
    assert (data["threads_unresolved"], data["threads_replied"]) == (1, 1)
    assert data["threads_resolved"] == 0 and "skill_notes" not in data


def test_an_open_thread_gets_the_host_reply_even_when_the_bot_wrote_last(monkeypatch, tmp_path):
    out, data = still_open(monkeypatch, tmp_path, threads=[node("T1", "a.py", cid=100, line=1)])
    assert out == [("reply", "100", FALLBACK)]
    assert (data["threads_unresolved"], data["threads_replied"]) == (0, 1)


def test_a_refused_payload_reply_falls_back_to_the_host_reply(monkeypatch, tmp_path):
    new = ledger([bfinding("a", "a.py:1", 100)], round=2)
    payload = review_payload(new, replies=[{"comment_id": 100, "body": "x" * 2001}])
    out, data = still_open(monkeypatch, tmp_path, payload=payload)
    assert [w[0] for w in out] == ["unresolve", "reply"] and out[1][2] == FALLBACK
    assert data["skill_notes"] == ["reply_refused:1"]


def test_a_quiet_round_on_the_same_head_still_reopens_and_replies(monkeypatch, tmp_path):
    new = ledger([bfinding("a", "a.py:1", 100)], round=2)
    out, data = still_open(
        monkeypatch, tmp_path, payload=review_payload(new, review=None),
        prior=[ledger([bfinding("a", "a.py:1", 100)])],
    )  # fmt: skip
    assert [w[0] for w in out] == ["unresolve", "reply"]
    assert data["skill_notes"] == ["threads_on_head_ledger:1"]


def test_reopening_needs_the_resolve_flag_and_replying_needs_the_reply_flag(monkeypatch, tmp_path):
    out, data = still_open(monkeypatch, tmp_path, flags=("--thread", "--reply-prior"))
    assert [w[0] for w in out] == ["reply"] and "threads_unresolved" not in data
    out, data = still_open(monkeypatch, tmp_path, flags=("--thread", "--resolve-fixed"))
    assert out == [] and "threads_unresolved" not in data


def test_round_two_accepts_a_binding_only_the_new_ledger_names(monkeypatch, tmp_path):
    prior = [ledger([finding("a", "a.py:1")], reviewed_sha=OLD)]
    out, _ = still_open(monkeypatch, tmp_path, prior=prior)
    assert out == [("unresolve", "T1", None), ("reply", "100", FALLBACK)]


def test_a_new_ledger_binding_is_refused_unless_it_is_unique_and_matches_the_thread():
    pol = policy()
    new = ledger([bfinding("a", "a.py:9", 100)])
    thread = node("T1", "a.py", cid=100, line=7, original=1, resolved=True)

    def bind(priors, nodes=(thread,), new=new):
        return skillreview.reply_bindings(list(nodes), priors, new, pol).get(100)

    base = ledger([finding("a", "a.py:1")])
    assert bind([base]) == "a"  # on the original line
    assert bind([]) is None  # an empty history binds nothing
    assert bind([ledger([finding("a", "a.py:2")])]) is None  # the anchor does not match
    assert bind([ledger([finding("a", "a.py:1", "fixed")])]) is None  # not open in the prior
    assert bind([base, ledger([])]) is None  # not in the newest prior
    # The comment, or the finding, is already bound in a prior ledger.
    assert bind([ledger([bfinding("z", "a.py:1", 100)]), base]) is None
    assert bind([ledger([bfinding("a", "a.py:1", 200)]), base]) is None
    # A prior that conflicts with itself: ambiguous, or malformed (tainted).
    both = ledger([bfinding("y", "y.py:1", 100), bfinding("z", "z.py:1", 100)])
    assert bind([both, base]) is None
    assert bind([ledger([finding("a", "a.py:1"), finding("a", "a.py:1")]), base]) is None
    # Not unique: two findings on the thread, two threads on the loc, two names for the comment.
    assert bind([ledger([finding("a", "a.py:1"), finding("b", "a.py:7")])]) is None
    twin = node("T2", "a.py", cid=300, line=1)
    assert bind([base], [thread, twin]) is None
    doubled = ledger([bfinding("a", "a.py:1", 100), bfinding("b", "a.py:1", 100)])
    assert bind([base], new=doubled) is None
    # Never used to resolve.
    cleared = ledger([bfinding("a", "a.py:1", 100, "fixed")])
    assert skillreview.thread_bindings([base]) == {}
    assert (
        skillreview.pending_resolves([{**thread, "isResolved": False}], [base], pol, cleared) == []
    )


def test_an_unreadable_history_reopens_and_replies_on_nothing_of_ours(monkeypatch, tmp_path):
    fail = (1, "", "boom")
    out, data = still_open(monkeypatch, tmp_path, review_reads=[fail, fail])
    assert out == [] and data["skill_notes"] == ["history_unreadable:1"]
    assert (data["threads_unresolved"], data["threads_replied"]) == (0, 0)
    # A history that reads as empty is not a failure.
    calls, _ = setup_run(monkeypatch, tmp_path, review_payload(ledger()), threads=[node("T1")])
    _res, data = run(tmp_path, "--thread", "--resolve-fixed", "--reply-prior")
    assert data["threads_replied"] == 0 and "skill_notes" not in data


@pytest.mark.parametrize(
    "fid", ["a\n", "@dev", "www.example.com", "<!-- x -->", "[x](http://e.com)", "x" * 41, "", None]
)
def test_the_host_reply_never_quotes_an_unsafe_finding_id(fid):
    text = skillreview.fallback_reply(fid, SHA, [])
    assert text == FALLBACK.replace("finding `a`", "this finding")


def test_the_host_reply_is_redacted_like_payload_text():
    assert skillreview.fallback_reply("a", SHA, []) == FALLBACK
    assert "sk-secret-1" not in skillreview.fallback_reply("sk-secret-1", SHA, ["sk-secret-1"])


def test_a_cleared_or_dropped_finding_is_never_reopened(monkeypatch, tmp_path):
    for status in ("fixed", "resolved", "wontfix"):
        new = ledger([bfinding("a", "a.py:1", 100, status), finding("n", "n.py:1")], round=2)
        out, data = still_open(monkeypatch, tmp_path, new=new)
        assert out == [] and data["threads_unresolved"] == 0
    out, _ = still_open(monkeypatch, tmp_path, new=ledger([finding("n", "n.py:1")], round=2))
    assert out == []


def test_a_resolved_thread_someone_else_started_is_left_alone(monkeypatch, tmp_path):
    new = ledger([bfinding("a", "a.py:1", 100)], round=2)
    payload = review_payload(new, replies=[{"comment_id": 100, "body": "Still open."}])
    theirs = [node("T1", "a.py", cid=100, line=1, login="dev", typename="User", resolved=True)]
    out, data = still_open(monkeypatch, tmp_path, payload=payload, threads=theirs)
    assert out == [] and data["skill_notes"] == ["reply_not_due:1"]


def test_a_failed_reopen_is_noted_and_the_reply_is_still_sent(monkeypatch, tmp_path):
    out, data = still_open(monkeypatch, tmp_path, mutate=(1, "", "refused shape"))
    assert [w[0] for w in out] == ["unresolve", "reply"]
    assert data["status"] == "review_published"
    assert (data["threads_unresolved"], data["threads_replied"]) == (0, 1)
    assert data["skill_notes"] == ["unresolve_failed:1"]


def test_an_unsafe_thread_id_is_not_reopened_but_gets_the_reply(monkeypatch, tmp_path):
    bad = [node("@/etc/hosts", "a.py", cid=100, line=1, resolved=True)]
    out, _ = still_open(monkeypatch, tmp_path, threads=bad)
    assert [w[0] for w in out] == ["reply"]


def test_thread_writes_run_in_order_and_a_moved_head_never_splits_a_pair(monkeypatch, tmp_path):
    ids = range(100, 106)
    fs = [bfinding(f"f{i}", f"f{i}.py:1", i) for i in ids]
    done = bfinding("d", "d.py:1", 99)
    threads = [node(f"T{i}", f"f{i}.py", cid=i, line=1, resolved=True) for i in ids]
    threads.append(node("T99", "d.py", cid=99, line=1))
    case = dict(
        new=ledger([*fs, {**done, "status": "fixed"}], round=2),
        prior=[ledger([*fs, done], reviewed_sha=OLD)],
        threads=threads,
    )
    out, data = still_open(monkeypatch, tmp_path, **case)
    pairs = [k for i in ids for k in (("unresolve", f"T{i}"), ("reply", str(i)))]
    assert [w[:2] for w in out] == [("resolve", "T99"), *pairs]
    assert (data["threads_unresolved"], data["threads_replied"]) == (6, 6)
    # Four head reads come before the thread writes; the fifth is the re-check, and it moved.
    out, data = still_open(monkeypatch, tmp_path, heads=[SHA] * 4 + ["c" * 40], **case)
    assert [w[:2] for w in out] == [("resolve", "T99"), *pairs[:8]]  # 9 writes, no half pair
    assert (data["threads_unresolved"], data["threads_replied"]) == (4, 4)


def test_the_prompt_asks_for_a_reply_on_every_still_open_thread_of_its_own():
    text = _prompt()
    assert "a resolved thread is not evidence of a fix" in text
    assert "exactly one reply for EACH thread you started, resolved or not" in text
    assert "Next: <what the author must do>." in text
    assert f"at most {prompt.MAX_PROMPT_REPLIES} entries" in text
    assert prompt.MAX_PROMPT_REPLIES < skillreview.MAX_REPLIES


def test_a_wrong_new_ledger_pair_is_not_trusted_as_a_prior_binding_next_round(
    monkeypatch, tmp_path
):
    r1 = ledger([finding("a", "a.py:1")], round=1, reviewed_sha=OLD)
    wrong = ledger([bfinding("a", "a.py:1", 100)], round=2, reviewed_sha=OLD)
    r3 = ledger([bfinding("a", "a.py:1", 100)], round=3)
    elsewhere = [node("T1", "z.py", cid=100, line=5, resolved=True)]
    out, data = still_open(monkeypatch, tmp_path, new=wrong | {"reviewed_sha": SHA}, prior=[r1],
                           threads=elsewhere)  # fmt: skip
    assert out == [] and data["skill_notes"] == ["reply_unbound:1"]
    out, data = still_open(monkeypatch, tmp_path, new=r3, prior=[r1, wrong], threads=elsewhere)
    assert out == [] and data["skill_notes"] == ["reply_unbound:1"]
    # The finding's loc moved with the code, but an older usable ledger still anchors the thread.
    moved = ledger([bfinding("a", "a.py:9", 100)], round=2, reviewed_sha=OLD)
    here = [node("T1", "a.py", cid=100, line=30, original=1, resolved=True)]
    out, _ = still_open(monkeypatch, tmp_path, new=r3, prior=[r1, moved], threads=here)
    assert [w[0] for w in out] == ["unresolve", "reply"]


def test_a_new_ledger_that_contradicts_a_prior_binding_makes_it_ambiguous():
    pol, prior = policy(), [ledger([bfinding("a", "a.py:1", 100)])]
    nodes = [node("T1", "a.py", cid=100, line=1), node("T2", "a.py", cid=200, line=1)]

    def bind(*new):
        return skillreview.reply_bindings(nodes, prior, ledger(list(new)), pol)

    assert bind(bfinding("a", "a.py:1", 100)) == {100: "a"}
    assert bind(finding("a", "a.py:1")) == {100: "a"}  # it names no comment: no conflict
    assert bind(finding("a", "a.py:1"), bfinding("b", "b.py:1", 100)) == {100: None}
    assert bind(bfinding("a", "a.py:1", 200)) == {100: None}


def test_a_round_that_cannot_answer_an_open_finding_is_refused(monkeypatch, tmp_path):
    led = ledger([bfinding("a", "a.py:1", 100)], round=2)
    quiet = review_payload(led, review=None)
    at_head, old = ledger([bfinding("a", "a.py:1", 100)]), ledger(reviewed_sha=OLD)
    both = ("--thread", "--resolve-fixed", "--reply-prior")
    halt = {**DONE, "decision": "halt"}

    def outcome(payload, prior, flags=both, reads=None):
        calls, _ = setup_run(monkeypatch, tmp_path, payload, reviews=[review_row(1, prior)],
                             review_reads=reads)  # fmt: skip
        res, data = run(tmp_path, *flags)
        refused = "skill_open_unanswered" in data["reason"]
        assert not refused or (res.exit_code == 7 and not calls)
        assert refused or res.exit_code == 0, res.output
        return refused

    assert outcome(DONE, old) and outcome(DONE, at_head)
    assert outcome(quiet, old) and not outcome(quiet, at_head)  # the head ledger is the proof
    assert not outcome(review_payload(led), old)
    for decision in ("halt", "skip", "author-mode", "not-reviewable"):
        assert not outcome({**halt, "decision": decision}, old)
    for flags in (both[:2], (both[0], both[2])):
        assert not outcome(DONE, old, flags)
    assert not outcome(DONE, ledger([finding("a", status="fixed")], reviewed_sha=OLD))
    assert not outcome(DONE, old, reads=[(1, "", "boom")])  # unreadable: nothing is owed


def _many(n):
    fs = [bfinding(f"f{i}", f"f{i}.py:1", 1000 + i) for i in range(n)]
    return dict(
        new=ledger(fs, round=2),
        prior=[ledger(fs, reviewed_sha=OLD)],
        threads=[node(f"T{i}", f"f{i}.py", cid=1000 + i, line=1) for i in range(n)],
    )


def test_own_replies_are_capped_with_the_payload_replies_first(monkeypatch, tmp_path):
    case = _many(52)
    payload = review_payload(case["new"], replies=[{"comment_id": 1051, "body": "Mine."}])
    big = {"max_body_chars": 60000}
    monkeypatch.setitem(run.__kwdefaults__, "policy_over", big)
    out, data = still_open(monkeypatch, tmp_path, payload=payload, **case)
    assert len(out) == skillreview.MAX_OWN_REPLIES == data["threads_replied"]
    assert out[0] == ("reply", "1051", "Mine.")
    assert data["skill_notes"] == ["reply_over_cap:2"]


def _failing_writes(monkeypatch, tmp_path, fail, case, **kw):
    """Run `case` with every `gh` call that `fail` matches refused; returns the thread writes."""
    real_setup = setup_run

    def setup(*a, **k):
        calls, seen = real_setup(*a, **k)
        inner = cli.run_gh

        def gh(args, e, **kwargs):
            got = inner(args, e, **kwargs)
            return (1, "", "refused") if fail(args) else got

        monkeypatch.setattr(cli, "run_gh", gh)
        return calls, seen

    monkeypatch.setitem(globals(), "setup_run", setup)
    return still_open(monkeypatch, tmp_path, **case, **kw)


def test_three_failed_replies_in_a_row_stop_the_batch(monkeypatch, tmp_path):
    out, data = _failing_writes(
        monkeypatch, tmp_path, lambda a: a[3].endswith("/replies"), _many(6)
    )
    assert len(out) == 3 and data["threads_replied"] == 0
    assert data["status"] == "review_published"
    assert data["skill_notes"] == ["thread_writes_stopped:3"]


def test_three_refused_resolves_skip_only_the_remaining_resolves(monkeypatch, tmp_path):
    case = _many(6)
    fs = [{**f, "status": "fixed"} if i < 5 else f for i, f in enumerate(case["new"]["findings"])]
    case["new"] = ledger(fs, round=2)
    refused = f"query={cli.RESOLVE_MUTATION}"
    out, data = _failing_writes(monkeypatch, tmp_path, lambda a: refused in a, case)
    assert [w[0] for w in out] == ["resolve"] * 3 + ["reply"] and out[-1][1] == "1005"
    assert (data["threads_resolved"], data["threads_replied"]) == (0, 1)
    assert data["skill_notes"] == ["thread_writes_stopped:2"]


def test_refused_reopens_never_stop_the_batch(monkeypatch, tmp_path):
    case = _many(6)
    case["threads"] = [{**n, "isResolved": True} for n in case["threads"]]
    out, data = still_open(monkeypatch, tmp_path, mutate=(1, "", "refused"), **case)
    assert len(out) == 12 and data["threads_replied"] == 6
    assert data["skill_notes"] == ["unresolve_failed:6"]


@pytest.mark.parametrize("body", ["a\0b", "a\ud800b"])
def test_an_unsendable_reply_body_uses_the_host_reply(monkeypatch, tmp_path, body):
    new = ledger([bfinding("a", "a.py:1", 100)], round=2)
    payload = review_payload(new, replies=[{"comment_id": 100, "body": body}])
    out, data = still_open(monkeypatch, tmp_path, payload=payload)
    assert [w[0] for w in out] == ["unresolve", "reply"] and out[1][2] == FALLBACK
    assert data["skill_notes"] == ["reply_refused:1"]


def test_a_value_error_from_one_thread_write_does_not_abort_the_rest(monkeypatch, tmp_path):
    def boom(args):
        if args[3].endswith("/1000/replies"):
            raise ValueError("embedded null byte")
        return False

    out, data = _failing_writes(monkeypatch, tmp_path, boom, _many(3))
    assert len(out) == 3 and data["threads_replied"] == 2
