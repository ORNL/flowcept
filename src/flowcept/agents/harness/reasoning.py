"""Pull model reasoning ("thinking") out of the shapes providers deliver it in.

Reasoning is the model's own account of *why* it took an action, which is the
part of the ``prompt -> turn -> tool call`` chain the other fields cannot
explain. Providers expose it differently, so every adapter funnels it through
:func:`extract_reasoning`:

=========================  ====================================================
Anthropic / Claude         content block ``{"type": "thinking", "thinking": …}``
                           (``redacted_thinking`` blocks carry no text)
OpenAI Responses API       output item ``{"type": "reasoning", "summary":
                           [{"type": "summary_text", "text": …}]}``
OpenAI-compatible chat     ``message.reasoning_content`` / ``reasoning``
(DeepSeek, vLLM, Ollama)
OTel GenAI semconv         message part ``{"type": "reasoning", "content": …}``
LangChain                  standard content block ``{"type": "reasoning",
                           "reasoning": …}`` or ``additional_kwargs``
=========================  ====================================================

Only *visible* reasoning can be recorded. Some providers return an encrypted
or redacted blob instead of text (Claude's ``redacted_thinking``, OpenAI's
``encrypted_content``, and Claude Code transcripts whose thinking was
summarized away); those are counted, not stored, so a query can still tell
"the model reasoned but we could not see it" from "the model did not reason".

Like the rest of the capture path this module is standard-library only.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

#: Block ``type`` values that carry reasoning.
_REASONING_TYPES = {"thinking", "reasoning", "reasoning_content"}
#: Block ``type`` values that say "reasoning happened, text withheld".
_REDACTED_TYPES = {"redacted_thinking", "redacted_reasoning"}
#: Keys that hold reasoning text on a message-like object.
_REASONING_KEYS = ("reasoning_content", "reasoning", "thinking", "reasoning_text")

#: Separator between reasoning segments of one turn.
SEPARATOR = "\n\n"

#: Upper bound on how much of a transcript tail is read on the hook path.
_TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _texts(value: Any) -> list[str]:
    """Text of a reasoning payload that may be a string, block, or summary list."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_texts(item))
        return out
    for key in ("text", "thinking", "reasoning", "content", "summary"):
        inner = _get(value, key)
        if inner is not None and inner is not value:
            found = _texts(inner)
            if found:
                return found
    return []


class Reasoning:
    """Accumulates reasoning segments and counts withheld ones."""

    __slots__ = ("redacted", "segments")

    def __init__(self) -> None:
        self.segments: list[str] = []
        self.redacted = 0

    def add_block(self, block: Any) -> bool:
        """Consume one content block / output item. Returns True if it was reasoning."""
        btype = _get(block, "type")
        if btype in _REDACTED_TYPES:
            self.redacted += 1
            return True
        if btype not in _REASONING_TYPES:
            return False
        found: list[str] = []
        for key in ("thinking", "reasoning", "summary", "text", "content"):
            found = _texts(_get(block, key))
            if found:
                break
        if found:
            self.segments.extend(found)
        else:
            # A thinking block with an empty body: signature or encrypted
            # content only.
            self.redacted += 1
        return True

    def add_text(self, text: Any) -> None:
        """Consume free-standing reasoning text."""
        self.segments.extend(_texts(text))

    def add_message(self, message: Any) -> None:
        """Consume a message-like object: content blocks plus reasoning keys."""
        if message is None:
            return
        content = _get(message, "content")
        if isinstance(content, (list, tuple)):
            for block in content:
                self.add_block(block)
        for key in _REASONING_KEYS:
            value = _get(message, key)
            # Only text or block lists: on request/response objects the same
            # key names a *config* dict (``reasoning={"effort": "high"}``).
            if isinstance(value, (str, list, tuple)):
                self.add_text(value)
        extra = _get(message, "additional_kwargs")
        if isinstance(extra, dict):
            for key in _REASONING_KEYS:
                self.add_text(extra.get(key))

    @property
    def text(self) -> str | None:
        """Every visible segment, in order; ``None`` when nothing was visible."""
        # Providers sometimes repeat the same segment (stream + final); keep
        # the first occurrence only.
        seen: set[str] = set()
        unique = []
        for segment in self.segments:
            if segment not in seen:
                seen.add(segment)
                unique.append(segment)
        return SEPARATOR.join(unique) if unique else None

    def __bool__(self) -> bool:
        return bool(self.segments) or self.redacted > 0


def extract_reasoning(value: Any) -> str | None:
    """Return the visible reasoning text in ``value``, or ``None``.

    See :func:`extract_reasoning_detail` for the accepted shapes.
    """
    return extract_reasoning_detail(value)[0]


def extract_reasoning_detail(value: Any) -> tuple[str | None, int]:
    """Return ``(visible reasoning text or None, redacted block count)``.

    ``value`` may be a list of content blocks / output items, a single
    message-like object, a JSON string encoding either, or plain text that is
    already reasoning (only when the caller knows it is).
    """
    if value is None:
        return None, 0
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] not in ("[", "{"):
            return None, 0
        try:
            value = json.loads(stripped)
        except ValueError:
            return None, 0
    acc = Reasoning()
    _walk(value, acc)
    return acc.text, acc.redacted


def _walk(value: Any, acc: Reasoning) -> None:
    if isinstance(value, (list, tuple)):
        for item in value:
            if not acc.add_block(item):
                # Output-message lists (OTel, Responses API) nest parts one
                # level down.
                if _get(item, "parts") is not None:
                    for part in _get(item, "parts") or []:
                        acc.add_block(part)
                elif _get(item, "content") is not None or isinstance(item, dict):
                    acc.add_message(item)
        return
    if not acc.add_block(value):
        parts = _get(value, "parts")
        if isinstance(parts, list):
            for part in parts:
                acc.add_block(part)
        acc.add_message(value)


# -- Claude Code transcripts ----------------------------------------------------


def _tail_lines(path: str) -> list[str]:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
        fh.seek(start)
        data = fh.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # first line is probably cut in half
    return lines


def _is_prompt_entry(entry: dict[str, Any]) -> bool:
    """A user entry the human typed, as opposed to a tool result or meta line."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    message = entry.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    return False


def transcript_turn_reasoning(
    path: str | None,
    *,
    subagent: bool = False,
    expect_text: str | None = None,
    wait_s: float = 0.0,
) -> tuple[str | None, int]:
    """Reasoning from the last turn of a Claude Code, Codex or Gemini CLI transcript JSONL file.

    Claude Code's hooks do not carry thinking blocks, but every hook payload
    names the session's ``transcript_path``, and the transcript stores each
    assistant message's content blocks. The current turn is everything after
    the last prompt the user typed.

    With ``subagent=True`` the file is a subagent's own transcript, whose
    entries are all sidechain entries and all belong to the one run, so the
    whole file is read. Otherwise sidechain (subagent) entries are skipped so a
    subagent's thinking is not attributed to the parent turn.

    Claude Code fires ``Stop`` *before* it has appended the turn's final
    entries to the transcript (observed on 2.1.x), so a single read can miss
    the last thinking block. When ``expect_text`` (the payload's
    ``last_assistant_message``) is given, the file is re-read for up to
    ``wait_s`` seconds until that text appears, then parsed.

    Codex rollout files (``response_item`` / ``event_msg`` entries) are
    detected automatically; there the turn starts at the last ``task_started``
    event and reasoning arrives as ``reasoning`` items with summaries. Gemini
    CLI session files (``user`` / ``gemini`` message records) are detected
    too; there reasoning is each ``gemini`` message's ``thoughts`` list.

    Returns ``(text, redacted_count)``. Never raises: a missing, unreadable or
    reformatted transcript yields ``(None, 0)``.
    """
    if not path:
        return None, 0
    path = os.path.expanduser(path)
    needle = _needle(expect_text)
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        try:
            entries = _read_entries(path)
        except OSError:
            return None, 0
        turn = _turn_entries(entries, subagent)
        if needle is None or _turn_has_text(turn, needle) or time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    acc = Reasoning()
    for entry in turn:
        content = _content_of(entry)
        if isinstance(content, list):
            for block in content:
                acc.add_block(block)
    return acc.text, acc.redacted


def _needle(text: str | None) -> str | None:
    """A short, whitespace-insensitive probe for the final assistant text."""
    if not isinstance(text, str):
        return None
    squashed = "".join(text.split())
    return squashed[:80] or None


def _content_of(entry: dict[str, Any]) -> Any:
    """Content blocks of a turn entry, in any supported transcript format."""
    if entry.get("type") == "gemini" and "message" not in entry and "payload" not in entry:
        # Gemini CLI: thoughts are {subject, description}; content is the text.
        blocks: list[dict[str, Any]] = []
        for thought in entry.get("thoughts") or []:
            if isinstance(thought, dict):
                subject = str(thought.get("subject") or "").strip()
                description = str(thought.get("description") or "").strip()
                text = f"**{subject}**\n{description}" if subject and description else (subject or description)
                blocks.append({"type": "reasoning", "text": text} if text else {"type": "redacted_reasoning"})
        content = entry.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if isinstance(content, str) and content:
            blocks.append({"type": "text", "text": content})
        return blocks
    message = entry.get("message")
    if isinstance(message, dict):
        return message.get("content")
    payload = entry.get("payload")
    if isinstance(payload, dict):
        # Codex rollout: a reasoning item *is* the block; a message has content.
        return [payload] if payload.get("type") == "reasoning" else payload.get("content")
    return None


def _turn_has_text(turn: list[dict[str, Any]], needle: str) -> bool:
    for entry in turn:
        content = _content_of(entry)
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("text", "output_text"):
                    if needle in "".join(str(block.get("text", "")).split()):
                        return True
    return False


def _read_entries(path: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in _tail_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _is_codex_rollout(entries: list[dict[str, Any]]) -> bool:
    return any(e.get("type") in ("response_item", "session_meta") and "payload" in e for e in entries[:50])


def _codex_turn_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Codex rollout: the reasoning and assistant items after the last ``task_started``."""
    start = 0
    for index in range(len(entries) - 1, -1, -1):
        payload = entries[index].get("payload")
        if entries[index].get("type") == "event_msg" and isinstance(payload, dict):
            if payload.get("type") == "task_started":
                start = index + 1
                break
    out = []
    for entry in entries[start:]:
        payload = entry.get("payload")
        if entry.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        if payload.get("type") == "reasoning" or payload.get("role") == "assistant":
            out.append(entry)
    return out


def _is_gemini_session(entries: list[dict[str, Any]]) -> bool:
    return any(e.get("type") == "gemini" and "id" in e and "message" not in e and "payload" not in e for e in entries)


def _gemini_turn_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gemini CLI session file: the ``gemini`` messages after the last ``user`` one.

    The file is append-only and a message that changes is appended again with
    the same id, so the last copy of each id wins (at its first position).
    """
    latest: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for entry in entries:
        message_id = entry.get("id")
        if not isinstance(message_id, str) or entry.get("type") not in ("user", "gemini"):
            continue
        if message_id not in latest:
            order.append(message_id)
        latest[message_id] = entry
    messages = [latest[i] for i in order]
    start = 0
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("type") == "user":
            start = index + 1
            break
    return [m for m in messages[start:] if m.get("type") == "gemini"]


def _turn_entries(entries: list[dict[str, Any]], subagent: bool) -> list[dict[str, Any]]:
    """The assistant entries of the current turn (Claude Code, Codex or Gemini CLI transcript)."""
    if _is_codex_rollout(entries):
        return _codex_turn_entries(entries)
    if _is_gemini_session(entries):
        return _gemini_turn_entries(entries)
    start = 0
    if not subagent:
        for index in range(len(entries) - 1, -1, -1):
            if _is_prompt_entry(entries[index]):
                start = index + 1
                break
    return [e for e in entries[start:] if e.get("type") == "assistant" and (subagent or not e.get("isSidechain"))]
