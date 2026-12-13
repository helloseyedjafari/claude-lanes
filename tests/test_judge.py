"""The judge: one short Haiku call that says how a run ended. It never raises."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from lanes import judge as judging
from lanes.judge import (
    JUDGE_PROMPT,
    JUDGE_PROMPT_NO_PROTOCOL,
    JUDGE_SCHEMA,
    Judgement,
    judge,
    judge_prompt,
)
from lanes.protocol import Verdict

CLAUDE = ["claude"]
CWD = Path("/tmp/lanes-state")
QUEUE = r"^Queue: started with \d+ open"


class FakeRunner:
    """A stand-in for `subprocess.run` that records its call and answers from `result`."""

    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "", raises=None):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr
        self.raises = raises
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)

    @property
    def argv(self) -> list[str]:
        return self.calls[0][0]

    @property
    def kwargs(self) -> dict:
        return self.calls[0][1]


def answer(verdict="DONE", reason="all finished", **top) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "structured_output": {"verdict": verdict, "reason": reason},
            **top,
        }
    )


def run(runner, message="built it", **kwargs) -> Judgement:
    kwargs.setdefault("claude", CLAUDE)
    kwargs.setdefault("model", "haiku")
    kwargs.setdefault("done_pattern", None)
    kwargs.setdefault("cwd", CWD)
    return judge(message, runner=runner, **kwargs)


# --- the constants --------------------------------------------------------------------------


def test_schema_is_the_exact_object():
    assert JUDGE_SCHEMA == {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["DONE", "NOTHING_TO_DO", "WAITING"]},
            "reason": {"type": "string"},
        },
        "required": ["verdict", "reason"],
    }


def test_prompt_is_the_exact_text():
    assert JUDGE_PROMPT == (
        "You judge how an unattended Claude Code run ended, from its final message. Answer DONE "
        "when the run's work is completely finished. Answer NOTHING_TO_DO when the run found there "
        "was nothing for it to do. Answer WAITING when the run needs the developer before it can go "
        "on: a question, a decision, an approval, or a failure it cannot resolve; also when it "
        "stopped part-way without finishing. The run was asked to end its final message with the "
        'line "LANES: DONE" when finished, "LANES: NOTHING TO DO" when there was nothing to do, or '
        '"LANES: WAITING" when waiting for the developer. Treat such a line as a strong hint, but '
        "judge the whole message: a message that asks the developer something and waits for the "
        "answer is WAITING whatever its last line says. Give a one-line reason."
    )
    assert "\n" not in JUDGE_PROMPT


def test_prompt_without_the_protocol_has_no_marker_request_and_no_hint_clause():
    assert JUDGE_PROMPT_NO_PROTOCOL == (
        "You judge how an unattended Claude Code run ended, from its final message. Answer DONE "
        "when the run's work is completely finished. Answer NOTHING_TO_DO when the run found there "
        "was nothing for it to do. Answer WAITING when the run needs the developer before it can go "
        "on: a question, a decision, an approval, or a failure it cannot resolve; also when it "
        "stopped part-way without finishing. Judge the whole message: a message that asks the "
        "developer something and waits for the answer is WAITING whatever its last line says. "
        "Give a one-line reason."
    )
    assert "LANES" not in JUDGE_PROMPT_NO_PROTOCOL
    assert "hint" not in JUDGE_PROMPT_NO_PROTOCOL
    assert "\n" not in JUDGE_PROMPT_NO_PROTOCOL


def test_judge_prompt_picks_the_text_by_the_protocol_flag():
    assert judge_prompt(None) == JUDGE_PROMPT  # the protocol is on by default
    assert judge_prompt(None, True) == JUDGE_PROMPT
    assert judge_prompt(None, False) == JUDGE_PROMPT_NO_PROTOCOL
    assert judge_prompt("", False) == JUDGE_PROMPT_NO_PROTOCOL


@pytest.mark.parametrize("protocol", [True, False])
def test_a_done_pattern_is_appended_in_both_prompts(protocol):
    base = JUDGE_PROMPT if protocol else JUDGE_PROMPT_NO_PROTOCOL

    assert judge_prompt(QUEUE, protocol) == (
        base
        + " In this lane, a line matching the regular expression "
        + QUEUE
        + " is the usual last line of a finished report."
    )


def test_judgement_is_a_frozen_pair():
    one = Judgement(Verdict.DONE, "x")
    assert (one.verdict, one.reason) == (Verdict.DONE, "x")
    with pytest.raises(AttributeError):
        one.verdict = Verdict.WAITING  # type: ignore[misc]


# --- the call ---------------------------------------------------------------------------------


def test_argv_is_exact_and_the_message_goes_on_stdin():
    runner = FakeRunner(answer())

    run(runner, "the final message", claude=["/opt/claude", "--verbose"], model="haiku")

    assert runner.argv == [
        "/opt/claude", "--verbose",
        "-p",
        "--model", "haiku",
        "--tools", "",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--output-format", "json",
        "--json-schema", json.dumps(JUDGE_SCHEMA),
        "--system-prompt", JUDGE_PROMPT,
    ]
    assert runner.kwargs["input"] == "the final message"
    assert runner.kwargs["cwd"] == CWD
    assert runner.kwargs["timeout"] == 60.0
    assert runner.kwargs["capture_output"] is True


def test_the_protocol_flag_defaults_to_on_and_chooses_the_system_prompt():
    on, off, default = FakeRunner(answer()), FakeRunner(answer()), FakeRunner(answer())

    run(on, protocol=True)
    run(off, protocol=False, done_pattern=QUEUE)
    run(default)

    prompt = lambda runner: runner.argv[runner.argv.index("--system-prompt") + 1]  # noqa: E731
    assert prompt(on) == JUDGE_PROMPT
    assert prompt(default) == JUDGE_PROMPT
    assert prompt(off) == judge_prompt(QUEUE, False)
    assert "LANES" not in prompt(off).replace(QUEUE, "")


def test_the_model_and_the_timeout_are_used():
    runner = FakeRunner(answer())

    run(runner, model="claude-haiku-9", timeout=7.5)

    assert runner.argv[runner.argv.index("--model") + 1] == "claude-haiku-9"
    assert runner.kwargs["timeout"] == 7.5


def test_a_done_pattern_is_appended_to_the_prompt():
    runner = FakeRunner(answer())

    run(runner, done_pattern=QUEUE)

    prompt = runner.argv[runner.argv.index("--system-prompt") + 1]
    assert prompt == (
        JUDGE_PROMPT
        + " In this lane, a line matching the regular expression "
        + QUEUE
        + " is the usual last line of a finished report."
    )


@pytest.mark.parametrize("pattern", [None, ""])
def test_no_done_pattern_leaves_the_prompt_alone(pattern):
    runner = FakeRunner(answer())

    run(runner, done_pattern=pattern)

    assert runner.argv[runner.argv.index("--system-prompt") + 1] == JUDGE_PROMPT


def test_stdin_is_cut_to_its_last_40000_characters():
    message = "a" * 10_000 + "b" * 40_000
    runner = FakeRunner(answer())

    run(runner, message)

    assert runner.kwargs["input"] == "b" * 40_000
    assert judging.MAX_MESSAGE_CHARS == 40_000


def test_a_short_message_goes_in_whole():
    runner = FakeRunner(answer())

    run(runner, "x" * 40_000)

    assert runner.kwargs["input"] == "x" * 40_000


# --- the environment --------------------------------------------------------------------------


def test_env_has_no_claude_session_or_lanes_variables():
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/tmp/dev-home",
        "CLAUDECODE": "1",
        "CLAUDE_CODE_ENTRYPOINT": "cli",
        "CLAUDE_CODE_SESSION_ID": "abc",
        "LANES_LANE": "app-impl",
        "LANES_STATE_DIR": "/tmp/state",
        "LANES_PROTOCOL": "1",
        "LANES_JUDGE": "1",
        "LANES_CLAUDE": "claude",
        "ANTHROPIC_MODEL": "kept",
    }
    runner = FakeRunner(answer())

    run(runner, environ=environ)

    assert runner.kwargs["env"] == {
        "PATH": "/usr/bin",
        "HOME": "/tmp/dev-home",
        "ANTHROPIC_MODEL": "kept",
    }


def test_env_defaults_to_the_process_environment(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("LANES_LANE", "x")
    monkeypatch.setenv("LANES_TEST_KEPT_OUT", "1")
    monkeypatch.setenv("SOME_OTHER_VARIABLE", "kept")
    runner = FakeRunner(answer())

    run(runner)

    env = runner.kwargs["env"]
    assert env["SOME_OTHER_VARIABLE"] == "kept"
    assert not any(name.startswith("LANES_") for name in env)
    assert "CLAUDECODE" not in env


# --- what comes back --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["DONE", "NOTHING_TO_DO", "WAITING"])
def test_each_verdict_comes_back_with_its_reason(name):
    result = run(FakeRunner(answer(name, "the reason")))

    assert result == Judgement(Verdict(name), "the reason")


def test_a_reason_is_one_line():
    result = run(FakeRunner(answer("DONE", "line one\n\n  line   two\n")))

    assert result == Judgement(Verdict.DONE, "line one line two")


def test_a_missing_reason_is_empty_not_a_failure():
    stdout = json.dumps({"is_error": False, "structured_output": {"verdict": "WAITING"}})

    assert run(FakeRunner(stdout)) == Judgement(Verdict.WAITING, "")


def test_a_non_string_reason_is_empty():
    assert run(FakeRunner(answer("DONE", ["not", "text"]))) == Judgement(Verdict.DONE, "")


def test_a_missing_is_error_with_a_good_answer_is_accepted():
    stdout = json.dumps({"structured_output": {"verdict": "DONE", "reason": "ok"}})

    assert run(FakeRunner(stdout)) == Judgement(Verdict.DONE, "ok")


# --- `--verbose` prints an array of events; the verdict is in its last result ---------------


def verbose_output(*events) -> str:
    return json.dumps(
        [
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "message": {"content": "..."}},
            *events,
        ]
    )


def test_an_array_ending_in_a_result_object_is_read_from_that_object():
    stdout = verbose_output(json.loads(answer("WAITING", "it asked a question")))

    assert run(FakeRunner(stdout)) == Judgement(Verdict.WAITING, "it asked a question")


def test_an_array_of_only_the_result_object_is_read_too():
    assert run(FakeRunner(f"[{answer('NOTHING_TO_DO', 'idle')}]")) == Judgement(
        Verdict.NOTHING_TO_DO, "idle"
    )


def test_an_array_whose_last_result_is_an_error_is_unjudged():
    stdout = verbose_output({"type": "result", "subtype": "error_max_turns", "is_error": True})

    assert "error_max_turns" in unjudged(run(FakeRunner(stdout)))


def test_an_array_whose_last_element_is_not_a_result_is_unjudged():
    stdout = json.dumps(
        [json.loads(answer("DONE")), {"type": "assistant", "message": {"content": "later"}}]
    )

    unjudged(run(FakeRunner(stdout)))


def test_an_array_whose_last_object_has_no_type_result_is_unjudged():
    unjudged(run(FakeRunner(json.dumps([{"structured_output": {"verdict": "DONE", "reason": "x"}}]))))


@pytest.mark.parametrize("stdout", ["[]", "[[]]", '[{"type": "result"}, 3]', "[null]"])
def test_other_arrays_are_unjudged(stdout):
    unjudged(run(FakeRunner(stdout)))


# --- every failure is UNJUDGED ---------------------------------------------------------------


def unjudged(result: Judgement) -> str:
    assert result.verdict is Verdict.UNJUDGED
    assert result.reason and "\n" not in result.reason
    return result.reason


def test_a_non_zero_exit_is_unjudged_and_the_reason_says_so():
    reason = unjudged(run(FakeRunner(answer(), returncode=1, stderr="boom\nsecond line")))

    assert "exit" in reason and "1" in reason
    assert "boom second line" in reason


def test_a_non_zero_exit_is_unjudged_even_when_stdout_has_a_verdict():
    unjudged(run(FakeRunner(answer("DONE"), returncode=2)))


def test_a_timeout_is_unjudged():
    runner = FakeRunner(raises=subprocess.TimeoutExpired(["claude"], 60))

    reason = unjudged(run(runner, timeout=60))

    assert "timed out" in reason and "60" in reason


def test_a_missing_executable_is_unjudged():
    reason = unjudged(run(FakeRunner(raises=FileNotFoundError(2, "No such file", "claude"))))

    assert "claude" in reason


def test_an_os_error_is_unjudged():
    unjudged(run(FakeRunner(raises=PermissionError(13, "Permission denied"))))


def test_an_unexpected_exception_is_unjudged_too():
    reason = unjudged(run(FakeRunner(raises=ValueError("embedded null byte"))))

    assert "embedded null byte" in reason


@pytest.mark.parametrize("stdout", ["", "not json", "{", "null", "[1, 2]", '"text"', "42"])
def test_output_that_is_not_a_json_object_is_unjudged(stdout):
    unjudged(run(FakeRunner(stdout)))


def test_missing_stdout_is_unjudged():
    class NoOutput:
        def __call__(self, argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, None, None)

    unjudged(run(NoOutput()))


def test_is_error_true_is_unjudged_even_with_a_verdict():
    stdout = json.dumps(
        {
            "is_error": True,
            "subtype": "error_during_execution",
            "structured_output": {"verdict": "DONE", "reason": "x"},
        }
    )

    reason = unjudged(run(FakeRunner(stdout)))

    assert "error_during_execution" in reason


def test_is_error_true_with_a_result_text_says_what_claude_said():
    stdout = json.dumps({"is_error": True, "result": "Invalid API key\nplease log in"})

    assert "Invalid API key please log in" in unjudged(run(FakeRunner(stdout)))


@pytest.mark.parametrize(
    "structured",
    [
        None,
        "DONE",
        [],
        {},
        {"reason": "no verdict"},
        {"verdict": "MAYBE", "reason": "x"},
        {"verdict": "done", "reason": "x"},
        {"verdict": "UNJUDGED", "reason": "x"},
        {"verdict": None, "reason": "x"},
        {"verdict": 3, "reason": "x"},
        {"verdict": ["DONE"], "reason": "x"},
        {"verdict": {"a": 1}, "reason": "x"},
    ],
)
def test_a_missing_or_unknown_verdict_is_unjudged(structured):
    stdout = json.dumps({"is_error": False, "subtype": "success", "structured_output": structured})

    unjudged(run(FakeRunner(stdout)))


def test_no_structured_output_at_all_is_unjudged():
    unjudged(run(FakeRunner(json.dumps({"is_error": False, "result": "DONE"}))))


def test_a_failure_description_is_cut_so_it_stays_a_log_line():
    reason = unjudged(run(FakeRunner("", returncode=1, stderr="x" * 5_000)))

    assert len(reason) < 400


# --- the real subprocess.run is the default ----------------------------------------------------


def test_the_default_runner_is_subprocess_run():
    import inspect

    assert inspect.signature(judge).parameters["runner"].default is subprocess.run
    assert inspect.signature(judge).parameters["timeout"].default == 60.0


def test_a_real_missing_executable_comes_back_unjudged(tmp_path):
    result = judge("x", ["/no/such/claude-binary"], "haiku", None, tmp_path)

    assert result.verdict is Verdict.UNJUDGED


def test_a_real_missing_working_directory_comes_back_unjudged(tmp_path):
    result = judge("x", ["true"], "haiku", None, tmp_path / "missing")

    assert result.verdict is Verdict.UNJUDGED
