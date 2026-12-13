"""Asking the developer what to do with their own open sessions: the wording, the three ways of
asking, and what the answers become."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lanes import asking
from lanes.asking import Choice
from lanes.config import load_config
from lanes.outside import OpenSession
from lanes.state import OutsideHold, OutsidePlan, SessionKind
from support import write_config

STARTED = "Sat Dec 5 09:23:37 2026"

PROMPT = "Take it over [t], start new alongside [n], or wait for me [w]? [T/n/w] "


@pytest.fixture
def cfg(tmp_path):
    project = tmp_path / "shop-app"
    project.mkdir()
    (tmp_path / "mgr").mkdir()
    write_config(
        tmp_path / "config.toml",
        project_path=project,
        manager_cwd=tmp_path / "mgr",
        lanes=[
            {"id": "p-plan", "name": "Shop Planner"},
            {"id": "p-impl", "name": "Shop Builder"},
        ],
    )
    return load_config(tmp_path / "config.toml")


def session(
    pid: int,
    name: str,
    status: str = "idle",
    cwd: Path = Path("/work/shop"),
    kind: SessionKind = SessionKind.INTERACTIVE,
    job_id: str = "",
) -> OpenSession:
    return OpenSession(
        pid=pid,
        proc_start=STARTED,
        session_id=f"sid-{pid}",
        cwd=cwd,
        name=name,
        status=status,
        started_at=1796462618.0 + pid,
        kind=kind,
        job_id=job_id,
    )


class Typed:
    """Stands in for the terminal: answers each prompt in turn and keeps what lanes said."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.said: list[str] = []

    def read(self, prompt: str) -> str:
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, type) and issubclass(answer, BaseException):
            raise answer()
        return answer

    def write(self, text: str) -> None:
        self.said.append(text)


# --- what a session is called ---


def test_display_name_is_the_session_name_or_its_pid():
    assert asking.display_name(session(7, "Shop Planner")) == "Shop Planner"
    assert asking.display_name(session(4021, "")) == "session 4021"


# --- the question ---


def test_question_wording(cfg):
    lane = cfg.lane("p-plan")
    project = cfg.project("p")

    text = asking.question(lane, project.path, session(7, "plan the shop", status="shell"))

    assert text == (
        'Your session "plan the shop" is open in shop-app '
        '(running a background command). What should the lane "Shop Planner" do?'
    )


def test_question_names_a_background_session(cfg):
    background = session(
        7, "blog basket implementer", status="busy", kind=SessionKind.BACKGROUND, job_id="90d1e6e9"
    )

    text = asking.question(cfg.lane("p-plan"), cfg.project("p").path, background)

    assert text == (
        'Your background session "blog basket implementer" is open in shop-app '
        '(working). What should the lane "Shop Planner" do?'
    )
    assert "background session" not in asking.question(
        cfg.lane("p-plan"), cfg.project("p").path, session(7, "x")
    )


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ("busy", "(working)"),
        ("shell", "(running a background command)"),
        ("waiting", "(asking you something)"),
        ("idle", "(idle)"),
        ("sleeping", "(sleeping)"),
    ],
)
def test_question_says_what_the_session_is_doing(cfg, status, said):
    text = asking.question(cfg.lane("p-plan"), cfg.project("p").path, session(7, "x", status=status))

    assert said in text


def test_question_without_a_status_says_nothing_of_one(cfg):
    text = asking.question(cfg.lane("p-plan"), cfg.project("p").path, session(7, "x", status=""))

    assert "(" not in text


def test_question_names_a_session_without_a_name_by_its_pid(cfg):
    text = asking.question(cfg.lane("p-plan"), cfg.project("p").path, session(4021, ""))

    assert 'Your session "session 4021" is open' in text


# --- in the terminal ---


def test_tty_defaults_to_take_over(cfg):
    typed = Typed("")

    chosen = asking.ask_tty({"p-plan": session(7, "plan")}, cfg, typed.read, typed.write)

    assert chosen == {"p-plan": Choice.TAKE_OVER}
    assert typed.prompts == [PROMPT]
    assert typed.said == [
        'Your session "plan" is open in shop-app (idle). '
        'What should the lane "Shop Planner" do?'
    ]


@pytest.mark.parametrize(
    ("typed", "chosen"),
    [
        ("t", Choice.TAKE_OVER),
        ("T", Choice.TAKE_OVER),
        ("n", Choice.ALONGSIDE),
        ("N", Choice.ALONGSIDE),
        (" w ", Choice.WAIT),
        ("W", Choice.WAIT),
    ],
)
def test_tty_letters(cfg, typed, chosen):
    answers = Typed(typed)

    assert asking.ask_tty({"p-plan": session(7, "plan")}, cfg, answers.read, answers.write) == {
        "p-plan": chosen
    }


def test_tty_reprompts_on_anything_else_and_asks_once_per_lane(cfg):
    answers = Typed("what?", "y", "tt", "n", "w")
    pairs = {"p-plan": session(7, "plan"), "p-impl": session(8, "build")}

    chosen = asking.ask_tty(pairs, cfg, answers.read, answers.write)

    assert chosen == {"p-plan": Choice.ALONGSIDE, "p-impl": Choice.WAIT}
    assert answers.prompts == [PROMPT] * 5
    # The question is put once per lane, not once per try.
    assert [line for line in answers.said if line.startswith("Your session")] == [
        'Your session "plan" is open in shop-app (idle). '
        'What should the lane "Shop Planner" do?',
        'Your session "build" is open in shop-app (idle). '
        'What should the lane "Shop Builder" do?',
    ]


def test_tty_asks_in_the_order_of_the_config_not_of_the_pairs(cfg):
    answers = Typed("n", "w")
    pairs = {"p-impl": session(8, "build"), "p-plan": session(7, "plan")}

    chosen = asking.ask_tty(pairs, cfg, answers.read, answers.write)

    assert chosen == {"p-plan": Choice.ALONGSIDE, "p-impl": Choice.WAIT}


def test_tty_eof_waits(cfg):
    answers = Typed(EOFError, EOFError)
    pairs = {"p-plan": session(7, "plan"), "p-impl": session(8, "build")}

    chosen = asking.ask_tty(pairs, cfg, answers.read, answers.write)

    assert chosen == {"p-plan": Choice.WAIT, "p-impl": Choice.WAIT}


def test_tty_with_nothing_to_ask_asks_nothing(cfg):
    answers = Typed()

    assert asking.ask_tty({}, cfg, answers.read, answers.write) == {}
    assert answers.prompts == [] and answers.said == []


# --- in a dialog ---


class Dialog:
    """Stands in for `osascript`: answers each run in turn and keeps the command lines."""

    def __init__(self, *outputs: str | None) -> None:
        self.outputs = list(outputs)
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str]) -> str | None:
        self.argvs.append(argv)
        return self.outputs.pop(0)


def answered(button: str, gave_up: str = "false") -> str:
    """What `osascript` prints for a dialog answered with `button`."""
    return f"button returned:{button}, gave up:{gave_up}\n"


@pytest.mark.parametrize(
    ("output", "chosen"),
    [
        (answered("Take it over"), Choice.TAKE_OVER),
        (answered("Start new"), Choice.ALONGSIDE),
        (answered("Wait for me"), Choice.WAIT),
        (answered("", "true"), Choice.WAIT),
        (answered("Take it over", "true"), Choice.WAIT),  # giving up beats whatever else it says
        (answered("Something else"), Choice.WAIT),
        ("no idea what this is\n", Choice.WAIT),
        ("", Choice.WAIT),
        (None, Choice.WAIT),
    ],
)
def test_dialog_buttons(cfg, output, chosen):
    run = Dialog(output)

    got = asking.ask_dialog({"p-plan": session(7, "plan")}, cfg, run, lambda text: None)

    assert got == {"p-plan": chosen}


def test_dialog_passes_the_text_as_an_argument_not_inside_the_script(cfg):
    run = Dialog(answered("Take it over"))
    lane = cfg.lane("p-plan")
    # Quotes and a backslash are what would break a script that had the text pasted into it.
    tricky = session(7, 'say "hi" \\ and `ls`; $(rm -rf x)')

    asking.ask_dialog({"p-plan": tricky}, cfg, run, lambda text: None)

    [argv] = run.argvs
    expected = (
        asking.question(lane, cfg.project("p").path, tricky)
        + "\n\n"
        + "Take it over: lanes closes it as soon as its turn ends and carries on the same "
        "conversation.\n"
        "Start new: lanes starts its own session alongside yours (two agents in one repo).\n"
        "Wait for me: lanes starts this lane after you close yours."
    )
    assert argv[0] == "osascript"
    assert argv[-1] == expected
    scripts = [argv[i + 1] for i, word in enumerate(argv[:-1]) if word == "-e"]
    assert scripts and not any("rm -rf" in s or "shop-app" in s or "Shop Planner" in s for s in scripts)
    script = "\n".join(scripts)
    assert script.startswith("on run argv") and script.endswith("end run")
    assert "item 1 of argv" in script
    assert 'buttons {"Wait for me", "Start new", "Take it over"}' in script
    assert 'default button "Take it over"' in script
    assert 'with title "lanes"' in script
    assert "giving up after 600" in script


def test_dialog_asks_each_lane_in_config_order(cfg):
    run = Dialog(answered("Start new"), answered("Wait for me"))
    pairs = {"p-impl": session(8, "build"), "p-plan": session(7, "plan")}

    got = asking.ask_dialog(pairs, cfg, run, lambda text: None)

    assert got == {"p-plan": Choice.ALONGSIDE, "p-impl": Choice.WAIT}
    assert 'the lane "Shop Planner"' in run.argvs[0][-1]
    assert 'the lane "Shop Builder"' in run.argvs[1][-1]


def test_dialog_says_which_lane_it_could_not_ask_about(cfg):
    run = Dialog(None, answered("", "true"))
    pairs = {"p-plan": session(7, "plan"), "p-impl": session(8, "build")}
    said: list[str] = []

    asking.ask_dialog(pairs, cfg, run, said.append)

    assert said == [
        'Shop Planner: the dialog failed; lanes waits for you to close "plan"',
        'Shop Builder: no answer in 10 minutes; lanes waits for you to close "build"',
    ]


def test_dialog_that_was_answered_says_nothing(cfg):
    run = Dialog(answered("Start new"))
    said: list[str] = []

    asking.ask_dialog({"p-plan": session(7, "plan")}, cfg, run, said.append)

    assert said == []


# --- the real osascript runner ---


class Ran:
    def __init__(self, result=None, error: BaseException | None = None) -> None:
        self.result, self.error = result, error
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.error is not None:
            raise self.error
        return self.result


def completed(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr="")


def test_the_osascript_runner_gives_its_output_and_waits_for_the_dialog_to_give_up(monkeypatch):
    ran = Ran(completed("button returned:Start new, gave up:false\n"))
    monkeypatch.setattr(subprocess, "run", ran)

    out = asking.run_osascript(["osascript", "-e", "x", "text"])

    assert out == "button returned:Start new, gave up:false\n"
    [(argv, kwargs)] = ran.calls
    assert argv == ["osascript", "-e", "x", "text"]
    assert kwargs["timeout"] > asking.DIALOG_TIMEOUT_SECONDS  # the dialog gives up first
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["capture_output"] is True


@pytest.mark.parametrize(
    "ran",
    [
        Ran(completed("", code=1)),  # an error in the script, or a dialog that cannot show
        Ran(error=FileNotFoundError("osascript")),  # not a Mac
        Ran(error=subprocess.TimeoutExpired("osascript", 1)),
    ],
)
def test_the_osascript_runner_gives_none_when_it_cannot_ask(monkeypatch, ran):
    monkeypatch.setattr(subprocess, "run", ran)

    assert asking.run_osascript(["osascript"]) is None


def test_the_default_dialog_runner_is_the_osascript_runner():
    import inspect

    assert inspect.signature(asking.ask_dialog).parameters["run"].default is asking.run_osascript


# --- what the answers become ---


def test_holds_for_skips_alongside(cfg):
    pairs = {
        "p-plan": session(7, "plan"),
        "p-impl": session(8, ""),
    }

    holds = asking.holds_for(pairs, {"p-plan": Choice.TAKE_OVER, "p-impl": Choice.WAIT})

    assert holds == {
        "p-plan": OutsideHold(
            plan=OutsidePlan.TAKE_OVER,
            pid=7,
            proc_start=STARTED,
            session_id="sid-7",
            name="plan",
            started_at=1796462625.0,
        ),
        "p-impl": OutsideHold(
            plan=OutsidePlan.WAIT,
            pid=8,
            proc_start=STARTED,
            session_id="sid-8",
            name="session 8",
            started_at=1796462626.0,
        ),
    }
    assert asking.holds_for(pairs, {"p-plan": Choice.ALONGSIDE, "p-impl": Choice.ALONGSIDE}) == {}


def test_holds_for_carries_kind_and_job_id(cfg):
    pairs = {
        "p-plan": session(7, "plan", kind=SessionKind.BACKGROUND, job_id="90d1e6e9"),
        "p-impl": session(8, "build"),
    }

    holds = asking.holds_for(pairs, {"p-plan": Choice.TAKE_OVER, "p-impl": Choice.WAIT})

    assert (holds["p-plan"].kind, holds["p-plan"].job_id) == (SessionKind.BACKGROUND, "90d1e6e9")
    assert (holds["p-impl"].kind, holds["p-impl"].job_id) == (SessionKind.INTERACTIVE, "")


def test_holds_for_a_lane_with_no_answer_waits(cfg):
    holds = asking.holds_for({"p-plan": session(7, "plan")}, {})

    assert holds["p-plan"].plan is OutsidePlan.WAIT


# --- what lanes says it will do ---


def test_summary_lines(cfg):
    pairs = {
        "p-impl": session(8, "build"),
        "p-plan": session(7, "plan"),
    }
    choices = {"p-impl": Choice.WAIT, "p-plan": Choice.TAKE_OVER}
    unpaired = [session(9, "scratch", cwd=Path("/work/shop-app"))]

    lines = asking.summary(cfg, pairs, choices, unpaired)

    assert lines == [
        'Shop Planner: taking over your session "plan" as soon as its turn ends',
        'Shop Builder: waiting for you to close "build"',
        'also open in shop-app: "scratch"; lanes leaves it alone',
    ]


def test_summary_for_starting_alongside(cfg):
    lines = asking.summary(
        cfg, {"p-plan": session(7, "plan")}, {"p-plan": Choice.ALONGSIDE}, []
    )

    assert lines == ['Shop Planner: starting alongside your session "plan"']


def test_summary_names_a_session_without_a_name_by_its_pid(cfg):
    lines = asking.summary(
        cfg,
        {"p-plan": session(7, "")},
        {"p-plan": Choice.TAKE_OVER},
        [session(9, "", cwd=Path("/work/other"))],
    )

    assert lines == [
        'Shop Planner: taking over your session "session 7" as soon as its turn ends',
        'also open in other: "session 9"; lanes leaves it alone',
    ]


def test_summary_of_nothing_is_nothing(cfg):
    assert asking.summary(cfg, {}, {}, []) == []
