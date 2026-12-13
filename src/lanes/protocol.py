"""The lanes protocol: marker lines, the note appended to commands, and the classifiers.

A run ends with the model's last message. This module decides what that message means.
The state machine and the Stop hook both consume it, and nothing here touches I/O.
"""

from __future__ import annotations

import re
from enum import StrEnum

DONE = "LANES: DONE"
NOTHING = "LANES: NOTHING TO DO"
WAITING = "LANES: WAITING"

PROTOCOL_NOTE = (
    '(lanes: when this run is completely finished, make the last line of your final '
    'message "LANES: DONE". If there is nothing for you to do, answer with one line '
    'saying why and the last line "LANES: NOTHING TO DO".)'
)

BLOCK_REASON = (
    "lanes: you stopped without a lanes marker. If you are waiting for the developer "
    "(a question, a decision, an approval, or a failure you can't resolve), send one "
    "PushNotification saying in one line what you need, then end your message with the "
    f"line {WAITING}. If the run is completely finished, end with the line {DONE}. "
    f"If there was nothing to do, end with the line {NOTHING}."
)

# What the Stop hook says when the judge thinks the run is waiting for the developer.
JUDGED_BLOCK_REASON = (
    "lanes: this run looks like it is waiting for the developer. If it is, send one "
    "PushNotification saying in one line what you need, then end your message with the "
    f"line {WAITING}. If the run is completely finished, end with the line {DONE}. "
    f"If there was nothing to do, end with the line {NOTHING}."
)

_MAX_LINE = 160
# Whitespace and the markdown emphasis, code ticks and quotes the model wraps a marker in. They are
# dropped wherever they sit in a line: `**LANES:** DONE` and `LANES:DONE` are markers too.
_WRAPPER_OR_SPACE = re.compile(r"[\s*`_\"']")
# What can open a line before the text: a quote mark, a bullet, a heading mark or a list number.
_LINE_PREFIX = re.compile(r"(?:>\s*|(?:[-+*]|#+|\d+[.)])(?:\s+|$))")
# A code fence with or without an info string (```text). The info string of a backtick fence has no
# backtick in it, which keeps "```LANES: DONE```" a marker in code ticks.
_FENCE = re.compile(r"(?:`{3,}|~{3,})[^`]*$")
_RULE = re.compile(r"-+")  # what is left of a horizontal rule (---, - - -) once spaces are gone


class Outcome(StrEnum):
    """How a run ended."""

    DONE = "DONE"
    NOTHING_TO_DO = "NOTHING_TO_DO"
    WAITING = "WAITING"
    LIMITED = "LIMITED"
    RETRY = "RETRY"
    ERROR = "ERROR"


class Verdict(StrEnum):
    """What the judge made of a stop. UNJUDGED means it was not judged: the judge is off, failed,
    timed out, or answered something unreadable. It is a state of its own, never a missing value."""

    DONE = "DONE"
    NOTHING_TO_DO = "NOTHING_TO_DO"
    WAITING = "WAITING"
    UNJUDGED = "UNJUDGED"


def _compact(text: str) -> str:
    """The text with every space and wrapper character removed, a trailing full stop dropped and
    case folded: `**LANES:** NOTHING  TO DO.` and `LANES:NOTHINGTODO` are `lanes:nothingtodo`."""
    return _WRAPPER_OR_SPACE.sub("", text).rstrip(".").casefold()


_MARKERS = {
    _compact(DONE): Outcome.DONE,
    _compact(NOTHING): Outcome.NOTHING_TO_DO,
    _compact(WAITING): Outcome.WAITING,
}


def command_text(command: str, protocol: bool) -> str:
    """The line lanes types for a command: the command, then the protocol note if enabled."""
    return f"{command} {PROTOCOL_NOTE}" if protocol else command


def _core(line: str) -> str:
    """The line without surrounding whitespace and without the bullets, quote marks, heading marks
    and list numbers that open it, repeating until nothing more changes."""
    previous = None
    while line != previous:
        previous = line
        line = line.strip()
        prefix = _LINE_PREFIX.match(line)
        if prefix:
            line = line[prefix.end():]
    return line


def _marker_of(line: str) -> Outcome | None:
    return _MARKERS.get(_compact(_core(line)))


def _is_markup(line: str) -> bool:
    """True for a line that says nothing: blank, only emphasis or quote marks, a horizontal rule
    (`---`, `***`, `___`) or a code fence, with or without an info string (```text)."""
    core = _core(line)
    compact = _compact(core)
    return not compact or _RULE.fullmatch(compact) is not None or _FENCE.match(core) is not None


def _lines(message: str) -> list[str]:
    """Every line of the message, whitespace-stripped. Blank and markup-only lines become ''.

    A marker is never markup, even when it is wrapped in ticks (```LANES: DONE```)."""
    return [
        line.strip() if _marker_of(line) is not None or not _is_markup(line) else ""
        for line in message.splitlines()
    ]


def last_marker(message: str) -> Outcome | None:
    """The marker on the last content line, or None when that line is not a marker.

    Blank lines and lines of only markup (a closing code fence, an empty quote line) are skipped.
    """
    for line in reversed(_lines(message)):
        if line:
            return _marker_of(line)
    return None


def has_marker(message: str, done_pattern: re.Pattern | None) -> bool:
    """True when the message ends in a marker, or any line matches the lane's done pattern.

    `done_pattern` is expected to be compiled with `re.MULTILINE`, so `^` and `$` mean "any line".
    """
    if last_marker(message) is not None:
        return True
    return done_pattern is not None and done_pattern.search(message) is not None


def classify_stop(message: str, done_pattern: re.Pattern | None) -> Outcome:
    """What a Stop means.

    An explicit marker on the last content line wins, whatever it is: a message that ends in
    `LANES: WAITING` is a question even if the done pattern also matches an earlier line. With no
    marker, a done-pattern match means DONE, and anything else is WAITING.

    `done_pattern` is expected to be compiled with `re.MULTILINE`, so `^` and `$` mean "any line".
    """
    marker = last_marker(message)
    if marker is not None:
        return marker
    if done_pattern is not None and done_pattern.search(message):
        return Outcome.DONE
    return Outcome.WAITING


_VERDICT_OUTCOMES = {
    Verdict.DONE: Outcome.DONE,
    Verdict.NOTHING_TO_DO: Outcome.NOTHING_TO_DO,
    Verdict.WAITING: Outcome.WAITING,
}


def outcome_of(verdict: Verdict, message: str, done_pattern: re.Pattern | None) -> Outcome:
    """How a Stop ended: what the judge said, checked against what the run itself wrote.

    - UNJUDGED: `classify_stop`, so the markers and the done pattern decide.
    - Judged, and the message has no explicit marker on its last line: the verdict's outcome.
      It also wins over the done pattern.
    - Judged, and the last line is a marker: a WAITING verdict wins (a question labelled DONE is
      still a question); any other verdict gives way to the marker. A judge's mistake must not
      turn `LANES: WAITING` into DONE (and clear a session that waits for the developer), turn
      `LANES: NOTHING TO DO` into DONE (and rerun the lane every clear delay), or turn
      `LANES: DONE` into NOTHING_TO_DO (and lose the report and the wake of the lanes after it).
    """
    judged = _VERDICT_OUTCOMES.get(verdict)
    if judged is None:
        return classify_stop(message, done_pattern)
    marker = last_marker(message)
    if marker is None:
        return judged
    return Outcome.WAITING if judged is Outcome.WAITING else marker


# StopFailure errors a retry can fix: the API or the network let the turn down, not the account.
_RETRYABLE_ERRORS = frozenset({"server_error", "unknown", "max_output_tokens", "overloaded"})


def classify_failure(error: str | None) -> Outcome:
    """What a StopFailure means: LIMITED for a usage limit, RETRY for an error a retry can fix,
    ERROR for everything else (login, billing, account, a bad request, an error not seen before).

    No error at all (an older Claude Code, an odd payload) is RETRY: lanes tries again rather than
    wait on the developer for a failure it cannot name.
    """
    if error == "rate_limit":
        return Outcome.LIMITED
    if error is None or not error.strip() or error in _RETRYABLE_ERRORS:
        return Outcome.RETRY
    return Outcome.ERROR


def reason_line(message: str) -> str:
    """The last content line that is not a marker, cut to 160 characters; empty if none."""
    for line in reversed(_lines(message)):
        if line and _marker_of(line) is None:
            return line[:_MAX_LINE].rstrip()
    return ""


def summary(message: str) -> str:
    """The last paragraph without marker lines, whitespace collapsed, cut to 160 characters.

    Blank and markup-only lines separate paragraphs.
    """
    paragraphs: list[list[str]] = [[]]
    for line in _lines(message):
        if not line:
            paragraphs.append([])
        elif _marker_of(line) is None:
            paragraphs[-1].append(line)
    for paragraph in reversed(paragraphs):
        if paragraph:
            return " ".join(" ".join(paragraph).split())[:_MAX_LINE].rstrip()
    return ""
