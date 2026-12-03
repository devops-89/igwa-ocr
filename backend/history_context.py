"""Pure helpers for conversation memory: titles, token budgeting, summaries.

Nothing here touches the database or an LLM, so it adds no latency and no cost.
Stored messages are *untrusted conversation content*: they are only ever passed
on as quoted data (chat history / earlier questions), never as system
instructions, and earlier assistant answers are never treated as legal sources.
"""

import math
import re
from typing import Any, Iterable

DEFAULT_TITLE = "New Chat"
TITLE_MAX_CHARS = 60
SUMMARY_MAX_CHARS = 1500
PER_MESSAGE_CHAR_CAP = 4000  # one huge paste must not consume the whole context budget

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_LONG_NUMBER = re.compile(r"(?<![\w/])\+?\d[\d\s-]{6,}\d(?![\w/])")  # phone / Aadhaar / account-like runs
_QUESTION_STEM = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:tell|explain|describe|give|show)\s+me\s+(?:about\s+)?|explain|describe|"
    r"what\s+(?:is|are|was|were)|how\s+(?:can|could|do|does|should|to)(?:\s+(?:i|we|the\s+io|police))?|"
    r"which|why)\s+(?:the\s+)?",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.?!।\n]")


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (no tokenizer dependency): ASCII ~4 chars/token, other scripts ~1.3."""
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return math.ceil(ascii_chars / 4 + (len(text) - ascii_chars) / 1.3)


def generate_title(first_message: str) -> str:
    """Deterministic, concise title from the first meaningful user message."""
    text = (first_message or "").strip()
    text = _URL.sub(" ", text)
    text = _EMAIL.sub(" ", text)
    text = _LONG_NUMBER.sub(" ", text)  # keep phone/ID-like numbers out of a sidebar label
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return DEFAULT_TITLE

    end = _SENTENCE_END.search(text)
    sentence = text[: end.start()] if end and end.start() > 8 else text
    stripped = _QUESTION_STEM.sub("", sentence, count=1).strip(" ,;:-\"'")
    title = stripped if len(stripped) >= 4 else sentence.strip(" ,;:-\"'")
    if not title:
        return DEFAULT_TITLE

    if len(title) > TITLE_MAX_CHARS:
        title = title[:TITLE_MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:-") or title[:TITLE_MAX_CHARS]
        title += "…"
    return title[0].upper() + title[1:]


def select_context(
    completed_newest_first: Iterable[dict[str, Any]],
    *,
    max_messages: int,
    max_tokens: int,
) -> list[dict[str, Any]]:
    """Pick the recent, answered turns that fit the message and token budgets.

    ``completed_newest_first`` must contain only *completed* messages of the
    current conversation. Returns oldest-first ``{role, content, sequence_number}``
    starting with a user turn. Questions whose answer failed or is still being
    generated are dropped, so the model never sees an unanswered dangling turn.
    """
    messages = list(completed_newest_first)[: max(1, max_messages)]
    answered = {m["sequence_number"] for m in messages if m["role"] == "assistant"}

    kept: list[dict[str, Any]] = []
    used = 0
    for message in messages:
        if message["role"] == "user" and message["sequence_number"] + 1 not in answered:
            continue
        content = (message.get("content") or "")[:PER_MESSAGE_CHAR_CAP]
        cost = estimate_tokens(content)
        if used + cost > max_tokens:
            if kept:
                break
            content, cost = content[: max_tokens * 3], max_tokens  # newest turn alone: truncate, keep
        kept.append({"role": message["role"], "content": content, "sequence_number": message["sequence_number"]})
        used += cost

    kept.reverse()
    while kept and kept[0]["role"] != "user":
        kept.pop(0)  # an answer whose question fell outside the window is meaningless alone
    return kept


def conversation_scenario(summary: str | None, history: list[dict[str, Any]]) -> str | None:
    """Retrieval context for a follow-up in a conversation that has no case record.

    The RAG pipeline retrieves on ``scenario + follow_up``. A bare follow-up such
    as "what is the punishment under this section?" would otherwise lose the
    section it refers to, so the officer's *earlier questions* are supplied.
    Earlier assistant answers are deliberately excluded: they are not sources.
    """
    parts: list[str] = []
    if summary:
        parts.append("EARLIER IN THIS CONVERSATION (officer's earlier questions, unverified):\n" + summary)
    recent = [m["content"] for m in history if m["role"] == "user"][-5:]
    if recent:
        parts.append(
            "RECENT OFFICER QUESTIONS IN THIS CONVERSATION (unverified):\n"
            + "\n".join(f"- {question[:1000]}" for question in recent)
        )
    return "\n\n".join(parts) or None


def update_summary(existing: str | None, older_user_messages: Iterable[str]) -> str:
    """Extractive, deterministic rolling summary of questions that left the context window."""
    lines = [line for line in (existing or "").splitlines() if line.strip()]
    for content in older_user_messages:
        one_line = re.sub(r"\s+", " ", content).strip()
        if one_line:
            lines.append("- " + (one_line[:150] + "…" if len(one_line) > 150 else one_line))
    summary = "\n".join(lines)
    while len(summary) > SUMMARY_MAX_CHARS and "\n" in summary:
        summary = summary.split("\n", 1)[1]  # drop the oldest line first
    return summary[:SUMMARY_MAX_CHARS]
