"""The judge: one short Haiku call that says how a lane's run ended.

The Stop hook calls `judge()` with the run's final message. The answer is a `Judgement`: DONE,
NOTHING_TO_DO or WAITING, or UNJUDGED when the judge could not be consulted or made no sense.
The marker lines of the protocol stay as hints in the prompt and as the fallback when the verdict
is UNJUDGED. How a verdict and the markers combine is `protocol.outcome_of`'s business.

`judge()` never raises: the hook must not break a Claude session, and a run that cannot be judged
is still classified by its markers.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from lanes.protocol import DONE, NOTHING, WAITING, Verdict
from lanes.tmux import clean_env

MAX_MESSAGE_CHARS = 40_000  # the judge reads the end of a long message: that is where it ends
_MAX_FAILURE_CHARS = 200  # a failure is a log line, not a transcript

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["DONE", "NOTHING_TO_DO", "WAITING"]},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
}

_PROMPT_VERDICTS = (
    "You judge how an unattended Claude Code run ended, from its final message. Answer DONE "
    "when the run's work is completely finished. Answer NOTHING_TO_DO when the run found there "
    "was nothing for it to do. Answer WAITING when the run needs the developer before it can go "
    "on: a question, a decision, an approval, or a failure it cannot resolve; also when it "
    "stopped part-way without finishing."
)
_PROMPT_MARKERS = (
    " The run was asked to end its final message with the "
    f'line "{DONE}" when finished, "{NOTHING}" when there was nothing to do, or '
    f'"{WAITING}" when waiting for the developer.'
)
_PROMPT_WHOLE = (
    "the whole message: a message that asks the developer something and waits for the "
    "answer is WAITING whatever its last line says. Give a one-line reason."
)

# For a lane whose protocol is on: the run was asked for a marker line, and the judge is told so.
JUDGE_PROMPT = f"{_PROMPT_VERDICTS}{_PROMPT_MARKERS} Treat such a line as a strong hint, but judge {_PROMPT_WHOLE}"

# For a lane whose protocol is off: the run was never asked for a marker, so the prompt says nothing
# about one.
JUDGE_PROMPT_NO_PROTOCOL = f"{_PROMPT_VERDICTS} Judge {_PROMPT_WHOLE}"

_JUDGED = {
    verdict.value: verdict for verdict in (Verdict.DONE, Verdict.NOTHING_TO_DO, Verdict.WAITING)
}


@dataclass(frozen=True)
class Judgement:
    verdict: Verdict
    reason: str


def judge_prompt(done_pattern: str | None, protocol: bool = True) -> str:
    """The system prompt: the marker lines are mentioned only when the lane's protocol asks for
    them, and the lane's done pattern is named when it has one."""
    prompt = JUDGE_PROMPT if protocol else JUDGE_PROMPT_NO_PROTOCOL
    if not done_pattern:
        return prompt
    return (
        f"{prompt} In this lane, a line matching the regular expression {done_pattern} "
        "is the usual last line of a finished report."
    )


def _one_line(text: str, limit: int | None = None) -> str:
    line = " ".join(text.split())
    return line[:limit].rstrip() if limit is not None else line


def _unjudged(reason: str) -> Judgement:
    return Judgement(Verdict.UNJUDGED, _one_line(reason))


def judge(
    message: str,
    claude: list[str],
    model: str,
    done_pattern: str | None,
    cwd: Path,
    timeout: float = 60.0,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    environ: Mapping[str, str] | None = None,
    protocol: bool = True,
) -> Judgement:
    """Ask `model` how the run that ended with `message` ended. Never raises.

    `claude` is the claude command (it may be several words). It runs in `cwd`, which should be a
    directory without a project CLAUDE.md. The environment is `environ` (default: the process's)
    without the variables of a running Claude Code session and without any `LANES_*` variable, so
    the judge neither thinks it is nested in a session nor runs lanes' own hooks. `protocol` is
    whether the lane's runs were asked to end with a marker line; the prompt follows it.
    """
    argv = [
        *claude,
        "-p",
        "--model", model,
        "--tools", "",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--output-format", "json",
        "--json-schema", json.dumps(JUDGE_SCHEMA),
        "--system-prompt", judge_prompt(done_pattern, protocol),
    ]
    source = os.environ if environ is None else environ
    env = {name: value for name, value in clean_env(source).items() if not name.startswith("LANES_")}
    try:
        done = runner(
            argv,
            input=message[-MAX_MESSAGE_CHARS:],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return _unjudged(f"the judge timed out after {timeout:g} seconds")
    except OSError as exc:
        return _unjudged(f"could not run the judge: {exc}")
    except Exception as exc:  # the contract is "never raises"; a lost Stop would strand the lane
        return _unjudged(f"the judge call failed: {type(exc).__name__}: {exc}")
    return _read(done)


def _is_result(item: object) -> bool:
    return isinstance(item, dict) and item.get("type") == "result"


def _read(done: subprocess.CompletedProcess) -> Judgement:
    """The Judgement in a finished call's output, or UNJUDGED with what was wrong."""
    if done.returncode != 0:
        detail = _one_line(done.stderr or "", _MAX_FAILURE_CHARS)
        return _unjudged(f"the judge exited {done.returncode}" + (f": {detail}" if detail else ""))
    try:
        data = json.loads(done.stdout or "")
    except ValueError:
        return _unjudged("the judge's output is not JSON")
    if isinstance(data, list) and data and _is_result(data[-1]):
        data = data[-1]  # `--verbose` prints every event as an array; the result is the last
    if not isinstance(data, dict):
        return _unjudged("the judge's output is not a JSON object")
    if data.get("is_error"):
        parts = [data.get(key) for key in ("subtype", "result")]
        detail = _one_line(": ".join(p for p in parts if isinstance(p, str) and p), _MAX_FAILURE_CHARS)
        return _unjudged("the judge reported an error" + (f": {detail}" if detail else ""))
    structured = data.get("structured_output")
    raw = structured.get("verdict") if isinstance(structured, dict) else None
    verdict = _JUDGED.get(raw) if isinstance(raw, str) else None
    if verdict is None:
        shown = _one_line(repr(raw), _MAX_FAILURE_CHARS)
        return _unjudged(f"the judge gave no usable verdict ({shown})")
    reason = structured.get("reason")
    return Judgement(verdict, _one_line(reason) if isinstance(reason, str) else "")
