import time

import pytest

from lanes.reports import list_reports, save_report

NOW = 1_800_000_000  # 2027-01-15 08:00:00 UTC


@pytest.fixture(autouse=True)
def _local_time_is_utc_plus_two(monkeypatch):
    """File names use local time; pin the zone so the expected names are fixed."""
    monkeypatch.setenv("TZ", "XXX-2")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_report_paths_and_order_and_collision(tmp_path):
    first = save_report(tmp_path, "app-implementer", "all done\nLANES: DONE", "done", NOW)
    assert first == tmp_path / "reports" / "app-implementer" / "20270115-100000-done.md"
    assert first.read_text() == "all done\nLANES: DONE"

    later = save_report(tmp_path, "app-implementer", "nothing", "nothing-to-do", NOW + 61)
    assert later.name == "20270115-100101-nothing-to-do.md"

    # Same second, same tag: the name gets -2, then -3, and nothing is overwritten.
    second = save_report(tmp_path, "app-implementer", "second", "done", NOW)
    third = save_report(tmp_path, "app-implementer", "third", "done", NOW)
    assert second.name == "20270115-100000-done-2.md"
    assert third.name == "20270115-100000-done-3.md"
    assert first.read_text() == "all done\nLANES: DONE"
    assert second.read_text() == "second"
    assert third.read_text() == "third"

    # Newest first; within one second, the later write comes first.
    assert list_reports(tmp_path, "app-implementer") == [later, third, second, first]


def test_reports_are_kept_per_lane(tmp_path):
    a = save_report(tmp_path, "lane-a", "a", "done", NOW)
    b = save_report(tmp_path, "lane-b", "b", "done", NOW)
    assert a.parent.name == "lane-a"
    assert b.parent.name == "lane-b"
    assert a.name == b.name  # no collision across lanes
    assert list_reports(tmp_path, "lane-a") == [a]
    assert list_reports(tmp_path, "lane-b") == [b]


def test_list_reports_is_empty_for_a_lane_with_none(tmp_path):
    assert list_reports(tmp_path, "ghost") == []
    save_report(tmp_path, "other", "x", "done", NOW)
    assert list_reports(tmp_path, "ghost") == []


def test_list_reports_ignores_files_that_are_not_reports(tmp_path):
    report = save_report(tmp_path, "lane", "x", "done", NOW)
    (report.parent / "notes.txt").write_text("not a report")
    assert list_reports(tmp_path, "lane") == [report]


def test_report_text_round_trips_unicode(tmp_path):
    text = "résumé — done ✓\nLANES: DONE"
    path = save_report(tmp_path, "lane", text, "done", NOW)
    assert path.read_text(encoding="utf-8") == text
