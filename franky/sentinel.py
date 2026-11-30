"""Bounded nonce-fenced payload scanning for JSONL and raw engine transcripts."""

import json
import warnings

from .transcript import MAX_EVENT_CHARS, Transcript, chunks, lines


class InvalidPayload(ValueError):
    """A fenced block was found, but its content is not a JSON object (only when `strict`)."""


def _string_leaves(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _string_leaves(item)


class _Fence:
    def __init__(self, label, nonce):
        self.begin = f"FRANKY_{label}_{nonce}_BEGIN"
        self.end = f"FRANKY_{label}_{nonce}_END"
        self.pending = ""
        self.active = False
        self.result = None
        self.oversized = False
        self.invalid = False

    def feed(self, text):
        self.pending += text
        while self.pending:
            if not self.active:
                start = self.pending.find(self.begin)
                if start < 0:
                    self.pending = self.pending[-len(self.begin) :]
                    return
                self.pending = self.pending[start + len(self.begin) :]
                self.active = True
            end = self.pending.find(self.end)
            if end < 0:
                if len(self.pending) > MAX_EVENT_CHARS + len(self.end):
                    self.oversized = True
                    self.active = False
                    self.pending = self.pending[-len(self.begin) :]
                return
            payload, self.pending = self.pending[:end], self.pending[end + len(self.end) :]
            self.active = False
            if len(payload) > MAX_EVENT_CHARS:
                self.oversized = True
                continue
            try:
                parsed = json.loads(payload)
            except (ValueError, TypeError, RecursionError):
                parsed = None
            if isinstance(parsed, dict):
                self.result = parsed
            else:
                self.invalid = True


def scan_sentinel_json(output, label: str, nonce: str, *, strict: bool = False) -> dict | None:
    """Keep the last valid decoded payload, with raw text as the final fallback.

    Payloads and JSON events over 1 MiB fail closed; the full transcript remains on disk.
    With `strict`, a fenced block that never decoded to an object raises `InvalidPayload`.
    """
    decoded = _Fence(label, nonce)
    for line in lines(output):
        if line is None:
            return None
        try:
            event = json.loads(line)
            for leaf in _string_leaves(event):
                decoded.feed(leaf + "\n")
        except (ValueError, TypeError, RecursionError):
            continue
    raw = _Fence(label, nonce)
    for chunk in chunks(output):
        raw.feed(chunk)
    if decoded.oversized or raw.oversized:
        warnings.warn(
            "franky: sentinel payload exceeds 1 MiB; refusing truncated result", RuntimeWarning
        )
        return None
    result = raw.result if raw.result is not None else decoded.result
    if result is None and strict and (raw.invalid or decoded.invalid):
        raise InvalidPayload
    return result


def scan_codex_review(output: str | Transcript, nonce: str, *, strict: bool = False) -> dict | None:
    """Read the last model message of a completed Codex turn without scanning tool output.

    With `strict`, a fenced final message that is not a JSON object raises `InvalidPayload`.
    """
    begin, end = f"FRANKY_REVIEW_{nonce}_BEGIN", f"FRANKY_REVIEW_{nonce}_END"
    message = None
    completed = False
    for line in lines(output):
        if line is None:
            # An oversized event may have replaced the last model message. A later message
            # can establish a new result without reading or retaining the oversized event.
            message, completed = None, False
            continue
        if not line.strip() or line.startswith(
            ("franky: economics - ", "franky: WARNING container ", "franky: WARNING egress ")
        ):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            message, completed = None, False
            continue
        if not isinstance(event, dict):
            message, completed = None, False
            continue
        event_type = event.get("type")
        if event_type in ("turn.started", "turn.failed", "error"):
            message, completed = None, False
        elif event_type == "turn.completed":
            completed = True
        elif event_type == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                message, completed = item.get("text"), False

    if not completed or not isinstance(message, str):
        return None
    message = message.strip()
    if not (message.startswith(begin) and message.endswith(end)):
        return None
    try:
        result = json.loads(message[len(begin) : -len(end)])
    except (ValueError, RecursionError):
        result = None
    if isinstance(result, dict):
        return result
    if strict:
        raise InvalidPayload
    return None
