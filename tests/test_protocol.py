import re

import pytest

from lanes.protocol import (
    BLOCK_REASON,
    DONE,
    JUDGED_BLOCK_REASON,
    NOTHING,
    PROTOCOL_NOTE,
    WAITING,
    Outcome,
    Verdict,
    classify_failure,
    classify_stop,
    command_text,
    has_marker,
    last_marker,
    outcome_of,
    reason_line,
    summary,
)

QUEUE_LINE = re.compile(r"^Queue: started with \d+ open", re.M)


def test_marker_constants_are_the_exact_lines():
    assert DONE == "LANES: DONE"
    assert NOTHING == "LANES: NOTHING TO DO"
    assert WAITING == "LANES: WAITING"


def test_protocol_note_is_the_exact_one_line_text():
    assert PROTOCOL_NOTE == (
        '(lanes: when this run is completely finished, make the last line of your final '
        'message "LANES: DONE". If there is nothing for you to do, answer with one line '
        'saying why and the last line "LANES: NOTHING TO DO".)'
    )
    assert "\n" not in PROTOCOL_NOTE


def test_block_reason_is_the_exact_text():
    assert BLOCK_REASON == (
        "lanes: you stopped without a lanes marker. If you are waiting for the developer "
        "(a question, a decision, an approval, or a failure you can't resolve), send one "
        "PushNotification saying in one line what you need, then end your message with the "
        "line LANES: WAITING. If the run is completely finished, end with the line LANES: DONE. "
        "If there was nothing to do, end with the line LANES: NOTHING TO DO."
    )


def test_judged_block_reason_is_the_exact_text():
    assert JUDGED_BLOCK_REASON == (
        "lanes: this run looks like it is waiting for the developer. If it is, send one "
        "PushNotification saying in one line what you need, then end your message with the "
        "line LANES: WAITING. If the run is completely finished, end with the line LANES: DONE. "
        "If there was nothing to do, end with the line LANES: NOTHING TO DO."
    )
    assert "\n" not in JUDGED_BLOCK_REASON


def test_verdict_members_are_named_states_and_unjudged_is_one_of_them():
    assert [v.name for v in Verdict] == ["DONE", "NOTHING_TO_DO", "WAITING", "UNJUDGED"]
    assert [v.value for v in Verdict] == ["DONE", "NOTHING_TO_DO", "WAITING", "UNJUDGED"]
    assert Verdict("UNJUDGED") is Verdict.UNJUDGED


def test_outcome_members():
    assert [o.name for o in Outcome] == ["DONE", "NOTHING_TO_DO", "WAITING", "LIMITED", "RETRY", "ERROR"]
    assert Outcome.NOTHING_TO_DO == "NOTHING_TO_DO"


def test_command_text_single_line():
    text = command_text("/next-plan", protocol=True)
    assert "\n" not in text
    assert text == "/next-plan " + PROTOCOL_NOTE
    assert text.endswith(PROTOCOL_NOTE)
    assert command_text("/next-plan", protocol=False) == "/next-plan"


@pytest.mark.parametrize(
    "message",
    [
        "LANES: DONE",
        "**LANES: DONE**",
        "`LANES: DONE`",
        "LANES: DONE.",
        "lanes: done  ",
        "built the thing\nLANES: DONE\n\n",
        "built the thing\nLANES: DONE\n   \n\n",
        "LANES: DONE\r\n",
        '"LANES: DONE"',
        "_LANES: DONE_",
        "**LANES: DONE.**",
        "  **`LANES: DONE`**  ",
        # a marker inside a fenced block, or followed by markup-only lines
        "Built it.\n```\nLANES: DONE\n```",
        "Built it.\n```\nLANES: DONE\n```\n",
        "LANES: DONE\n**\n",
        # list, quote and heading prefixes
        "- LANES: DONE",
        "> LANES: DONE",
        "## LANES: DONE",
        "# LANES: DONE",
        "> - **LANES: DONE.**",
        "Built it.\n>\n> LANES: DONE\n>",
        # internal whitespace
        "LANES:  DONE",
        "LANES:\tDONE",
        "  lanes:   done  ",
    ],
)
def test_marker_variants(message):
    assert last_marker(message) is Outcome.DONE
    assert classify_stop(message, None) is Outcome.DONE
    assert has_marker(message, None)


@pytest.mark.parametrize(
    "message",
    [
        "LANES: NOTHING TO DO",
        "**lanes: nothing to do.**",
        "No plan is ready.\n`LANES: NOTHING TO DO`\n",
        "LANES: NOTHING  TO   DO",
        "- LANES: NOTHING TO DO",
        "Nothing ready.\n```\nLANES: NOTHING TO DO\n```",
    ],
)
def test_nothing_to_do_variants(message):
    assert last_marker(message) is Outcome.NOTHING_TO_DO
    assert classify_stop(message, None) is Outcome.NOTHING_TO_DO


@pytest.mark.parametrize(
    "message",
    ["LANES: WAITING", "Which colour?\n**LANES: WAITING**\n", "Which colour?\n```\nLANES: WAITING\n```"],
)
def test_waiting_marker(message):
    assert last_marker(message) is Outcome.WAITING
    assert classify_stop(message, None) is Outcome.WAITING
    assert has_marker(message, None)


def test_marker_not_last_line_ignored():
    message = "LANES: DONE\nmore text"
    assert last_marker(message) is None
    assert classify_stop(message, None) is Outcome.WAITING
    assert not has_marker(message, None)


def test_marker_inside_a_longer_line_is_not_a_marker():
    assert last_marker("Remember to end with LANES: DONE") is None
    assert last_marker("LANES: DONE soon") is None


@pytest.mark.parametrize("message", ["", "   ", "\n\n"])
def test_empty_message_has_no_marker(message):
    assert last_marker(message) is None
    assert not has_marker(message, None)
    assert classify_stop(message, None) is Outcome.WAITING
    assert reason_line(message) == ""
    assert summary(message) == ""


def test_done_pattern_counts():
    message = "report…\nQueue: started with 3 open, closed 1, opened 0"
    assert last_marker(message) is None
    assert classify_stop(message, QUEUE_LINE) is Outcome.DONE
    assert has_marker(message, QUEUE_LINE)
    # Without the pattern the same message is just a stop.
    assert classify_stop(message, None) is Outcome.WAITING
    assert not has_marker(message, None)


def test_done_pattern_matches_any_line_not_only_the_last():
    message = "Queue: started with 3 open, closed 1, opened 0\nanything else"
    assert classify_stop(message, QUEUE_LINE) is Outcome.DONE
    assert has_marker(message, QUEUE_LINE)


def test_done_pattern_that_does_not_match_changes_nothing():
    message = "Which colour?"
    assert classify_stop(message, QUEUE_LINE) is Outcome.WAITING
    assert not has_marker(message, QUEUE_LINE)


@pytest.mark.parametrize(
    ("closing_line", "expected"),
    [
        ("LANES: WAITING", Outcome.WAITING),
        ("**LANES: WAITING**", Outcome.WAITING),
        ("LANES: NOTHING TO DO", Outcome.NOTHING_TO_DO),
        ("LANES: DONE", Outcome.DONE),
        (None, Outcome.DONE),
    ],
)
def test_explicit_last_line_marker_outranks_the_done_pattern(closing_line, expected):
    message = "Queue: started with 0 open, closed 0, opened 0"
    if closing_line is not None:
        message += "\n" + closing_line
    assert classify_stop(message, QUEUE_LINE) is expected


def test_has_marker_is_true_for_a_done_pattern_line_even_with_a_waiting_marker():
    message = "Queue: started with 2 open, closed 0, opened 0\nLANES: WAITING"
    assert has_marker(message, QUEUE_LINE)


def test_nothing_to_do_and_reason():
    message = "No plan is ready: 4.1a needs 1.6b.\nLANES: NOTHING TO DO"
    assert classify_stop(message, None) is Outcome.NOTHING_TO_DO
    assert reason_line(message) == "No plan is ready: 4.1a needs 1.6b."


def test_question_is_waiting():
    message = "Which colour should the button be?"
    assert classify_stop(message, None) is Outcome.WAITING
    assert not has_marker(message, None)


@pytest.mark.parametrize(
    "error, outcome",
    [
        ("rate_limit", Outcome.LIMITED),
        ("server_error", Outcome.RETRY),
        ("unknown", Outcome.RETRY),
        ("max_output_tokens", Outcome.RETRY),
        ("overloaded", Outcome.RETRY),
        (None, Outcome.RETRY),  # an older Claude Code, or an odd payload, names no error
        ("", Outcome.RETRY),
        ("   ", Outcome.RETRY),  # no more an error than "" is
        ("authentication_failed", Outcome.ERROR),
        ("billing_error", Outcome.ERROR),
        ("invalid_request", Outcome.ERROR),
        ("model_not_found", Outcome.ERROR),
        ("oauth_org_not_allowed", Outcome.ERROR),
        ("account_on_hold", Outcome.ERROR),
        ("cloud_credential_error", Outcome.ERROR),
        ("something new", Outcome.ERROR),
    ],
)
def test_classify_failure_classes(error, outcome):
    assert classify_failure(error) is outcome


def test_reason_line_skips_trailing_markers_and_blank_lines():
    assert reason_line("first\nsecond\n\n**LANES: WAITING**\n\n") == "second"
    assert reason_line("only a marker\nLANES: DONE") == "only a marker"
    assert reason_line("LANES: DONE") == ""


def test_reason_line_and_summary_skip_markup_only_lines():
    message = "Built it.\n```\nLANES: DONE\n```"
    assert reason_line(message) == "Built it."
    assert summary(message) == "Built it."
    assert reason_line("Built it.\n>\n**\n") == "Built it."


def test_reason_line_strips_the_line_and_cuts_to_160():
    assert reason_line("   padded   \nLANES: WAITING") == "padded"
    long = "x" * 300
    assert reason_line(f"{long}\nLANES: WAITING") == "x" * 160


@pytest.mark.parametrize(
    "message",
    ["Which colour?\nLANES: WAITING", "Which colour?\n\nLANES: WAITING", "Which colour?\n\n\n  **LANES: WAITING**  \n\n"],
)
def test_summary_drops_marker_lines(message):
    assert summary(message) == "Which colour?"


def test_summary_is_the_last_paragraph_with_whitespace_collapsed():
    message = "Earlier paragraph.\n\nThe build  failed\n   on step\t3.\nNeed a decision.\n\nLANES: WAITING"
    assert summary(message) == "The build failed on step 3. Need a decision."


def test_summary_skips_trailing_blank_paragraphs():
    assert summary("one\n\ntwo\n\n   \n\n") == "two"


def test_summary_of_marker_only_message_is_empty():
    assert summary("LANES: DONE") == ""


def test_summary_cuts_to_160_characters():
    assert summary("x" * 300 + "\nLANES: DONE") == "x" * 160


def test_cut_does_not_leave_trailing_whitespace():
    message = "word " * 100 + "\nLANES: DONE"
    cut = ("word " * 100).strip()[:160]
    assert cut.endswith(" ")  # the cut lands just after a space
    assert summary(message) == cut.rstrip()
    assert reason_line(message) == cut.rstrip()


# --- marker drift: more ways the model dresses a marker, and more markup-only lines -----------


@pytest.mark.parametrize(
    "line",
    [
        "**LANES:** DONE",
        "**LANES**: DONE",
        "LANES:DONE",
        "lanes:done",
        "+ LANES: DONE",
        "1. LANES: DONE",
        "1) LANES: DONE",
        "12. LANES: DONE",
        "* LANES: DONE",
        "* **LANES:** DONE.",
        "> 1. LANES: DONE",
        "- `LANES:DONE`",
        "```LANES: DONE```",
        "  >LANES: DONE",
    ],
)
def test_more_done_marker_drift(line):
    for message in (line, f"Built it.\n{line}", f"Built it.\n\n{line}\n\n"):
        assert last_marker(message) is Outcome.DONE
        assert classify_stop(message, None) is Outcome.DONE
        assert has_marker(message, None)
    assert reason_line(f"Built it.\n{line}") == "Built it."
    assert summary(f"Built it.\n{line}") == "Built it."


@pytest.mark.parametrize(
    "line",
    [
        "**LANES:** NOTHING TO DO",
        "LANES:NOTHING TO DO",
        "LANES: NOTHINGTODO",
        "+ LANES: NOTHING TO DO",
        "1. LANES: NOTHING TO DO",
        "1) **LANES:** NOTHING TO DO.",
    ],
)
def test_more_nothing_to_do_marker_drift(line):
    assert last_marker(f"No plan is ready.\n{line}") is Outcome.NOTHING_TO_DO
    assert reason_line(f"No plan is ready.\n{line}") == "No plan is ready."


@pytest.mark.parametrize(
    "line",
    ["**LANES:** WAITING", "LANES:WAITING", "+ LANES: WAITING", "1. LANES: WAITING", "2) LANES: WAITING"],
)
def test_more_waiting_marker_drift(line):
    assert last_marker(f"Which colour?\n{line}") is Outcome.WAITING
    assert classify_stop(f"Which colour?\n{line}", None) is Outcome.WAITING
    assert summary(f"Which colour?\n{line}") == "Which colour?"


@pytest.mark.parametrize(
    "line",
    [
        "Remember: LANES: DONE",
        "1. Remember to end with LANES: DONE",
        "- LANES: DONE soon",
        "+ LANES: DONE, then stop",
        "**LANES:** DONE means finished",
        "LANES: DONE?",
        "LANES: DONE!!",
        "LANES: DON",
        "LANES DONE",
        "LANES: WAITING for CI",
        "1. LANES: NOTHING TO DO here",
        "see LANES: DONE",
    ],
)
def test_a_sentence_that_merely_contains_a_marker_is_not_a_marker(line):
    assert last_marker(f"Built it.\n{line}") is None
    assert classify_stop(line, None) is Outcome.WAITING
    assert not has_marker(line, None)


@pytest.mark.parametrize("rule", ["---", "***", "___", "-----", "- - -", "* * *", "_ _ _", "--", "- ", "~~~"])
@pytest.mark.parametrize("position", ["after", "before"])
def test_horizontal_rules_neither_hide_a_marker_nor_pollute_the_text(rule, position):
    if position == "after":
        message = f"Built it.\nLANES: DONE\n{rule}\n"
    else:
        message = f"Built it.\n{rule}\nLANES: DONE"
    assert last_marker(message) is Outcome.DONE
    assert reason_line(message) == "Built it."
    assert summary(message) == "Built it."


@pytest.mark.parametrize("fence", ["```text", "```python", "```json  ", "~~~bash", "````md", "> ```text", "- ```text"])
def test_fence_lines_with_an_info_string_are_markup_only(fence):
    message = f"Built it.\n{fence}\nLANES: DONE\n```"
    assert last_marker(message) is Outcome.DONE
    assert reason_line(message) == "Built it."
    assert summary(message) == "Built it."
    # An opening fence at the very end does not hide the marker above it either.
    assert last_marker(f"Built it.\nLANES: DONE\n{fence}") is Outcome.DONE


def test_a_rule_or_a_fence_separates_summary_paragraphs_like_a_blank_line():
    assert summary("First part.\n---\nSecond part.\nLANES: DONE") == "Second part."
    assert summary("First part.\n```text\nSecond part.\n```\nLANES: DONE") == "Second part."
    assert summary("First part.\n***\nLANES: WAITING") == "First part."


def test_lines_that_only_look_like_rules_are_content():
    assert reason_line("-- not a rule\nLANES: DONE") == "-- not a rule"
    assert reason_line("-1 is the answer\nLANES: DONE") == "-1 is the answer"
    assert reason_line("2024. A year\nLANES: DONE") == "2024. A year"
    assert reason_line("1. Do the thing\nLANES: DONE") == "1. Do the thing"
    assert reason_line("``` is how you open a fence``\nLANES: DONE") == "``` is how you open a fence``"


# --- outcome_of: with no marker the verdict decides; against a marker it can only say WAITING ----

DONE_MSG = "built it\nLANES: DONE"
NOTHING_MSG = "nothing\nLANES: NOTHING TO DO"
WAITING_MSG = "which?\nLANES: WAITING"


@pytest.mark.parametrize(
    "verdict, expected",
    [
        (Verdict.DONE, Outcome.DONE),
        (Verdict.NOTHING_TO_DO, Outcome.NOTHING_TO_DO),
        (Verdict.WAITING, Outcome.WAITING),
    ],
)
@pytest.mark.parametrize("message", ["no marker at all", "", "Remember to end with LANES: DONE", "LANES: DONE soon"])
def test_a_judged_verdict_decides_when_the_message_has_no_marker(verdict, expected, message):
    assert outcome_of(verdict, message, None) is expected


@pytest.mark.parametrize(
    "verdict, message, expected",
    [
        # A judged WAITING wins over any marker: a question labelled DONE is still a question.
        (Verdict.WAITING, DONE_MSG, Outcome.WAITING),
        (Verdict.WAITING, NOTHING_MSG, Outcome.WAITING),
        (Verdict.WAITING, WAITING_MSG, Outcome.WAITING),
        # Any other verdict gives way to the marker the run itself wrote.
        (Verdict.DONE, WAITING_MSG, Outcome.WAITING),
        (Verdict.DONE, NOTHING_MSG, Outcome.NOTHING_TO_DO),
        (Verdict.DONE, DONE_MSG, Outcome.DONE),
        (Verdict.NOTHING_TO_DO, DONE_MSG, Outcome.DONE),
        (Verdict.NOTHING_TO_DO, WAITING_MSG, Outcome.WAITING),
        (Verdict.NOTHING_TO_DO, NOTHING_MSG, Outcome.NOTHING_TO_DO),
    ],
)
def test_against_an_explicit_marker_a_verdict_can_only_make_the_run_waiting(verdict, message, expected):
    assert outcome_of(verdict, message, None) is expected


@pytest.mark.parametrize("marker", ["**LANES: DONE**", "`LANES: DONE`", "LANES: DONE.", "lanes: done  "])
def test_a_marker_with_formatting_drift_is_still_explicit(marker):
    assert outcome_of(Verdict.NOTHING_TO_DO, f"built it\n{marker}", None) is Outcome.DONE
    assert outcome_of(Verdict.WAITING, f"built it\n{marker}", None) is Outcome.WAITING


def test_a_marker_that_is_not_the_last_line_is_not_explicit():
    message = "LANES: DONE\nactually, which database should I use?"

    assert outcome_of(Verdict.WAITING, message, None) is Outcome.WAITING
    assert outcome_of(Verdict.DONE, message, None) is Outcome.DONE  # no marker, so the verdict decides


def test_a_judged_verdict_wins_over_the_done_pattern_when_there_is_no_marker():
    message = "Queue: started with 0 open"
    assert outcome_of(Verdict.WAITING, message, QUEUE_LINE) is Outcome.WAITING
    assert outcome_of(Verdict.NOTHING_TO_DO, message, QUEUE_LINE) is Outcome.NOTHING_TO_DO
    assert outcome_of(Verdict.DONE, message, QUEUE_LINE) is Outcome.DONE


def test_a_marker_wins_over_a_non_waiting_verdict_even_with_a_done_pattern_match():
    message = "Queue: started with 0 open\nLANES: NOTHING TO DO"

    assert outcome_of(Verdict.DONE, message, QUEUE_LINE) is Outcome.NOTHING_TO_DO


@pytest.mark.parametrize(
    "message",
    [
        "built it\nLANES: DONE",
        "nothing\nLANES: NOTHING TO DO",
        "which?\nLANES: WAITING",
        "no marker at all",
        "Shipped.\nQueue: started with 0 open, closed 1",
        "Queue: started with 0 open\nbut what now?\nLANES: WAITING",
    ],
)
def test_unjudged_falls_back_to_classify_stop(message):
    assert outcome_of(Verdict.UNJUDGED, message, QUEUE_LINE) is classify_stop(message, QUEUE_LINE)
    assert outcome_of(Verdict.UNJUDGED, message, None) is classify_stop(message, None)


def test_unjudged_with_a_done_pattern_match_is_done():
    assert outcome_of(Verdict.UNJUDGED, "Shipped.\nQueue: started with 0 open", QUEUE_LINE) is Outcome.DONE
