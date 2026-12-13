import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lanes.keepawake import Hold, KeepAwake, desired_hold, hold_argv, on_ac_power
from lanes.state import LaneState

S = LaneState

# What a lone lane in each state asks for, on AC and on battery. Every LaneState must
# have a row, so a new state cannot slip in without deciding what it holds.
LONE_LANE = {
    S.STOPPED: (Hold.NONE, Hold.NONE),
    S.PAUSED: (Hold.NONE, Hold.NONE),
    S.OUTSIDE: (Hold.NONE, Hold.NONE),  # the developer's own session is what is open
    S.STARTING: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),
    S.RUNNING: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),
    S.LIMITED: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),
    S.RETRYING: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),  # waiting to retry: its run is still on
    S.DONE: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),
    S.STOPPING: (Hold.SYSTEM_SLEEP, Hold.IDLE_SLEEP),
    S.WAITING_ON_YOU: (Hold.SYSTEM_SLEEP, Hold.NONE),
    S.NOTHING_TO_DO: (Hold.SYSTEM_SLEEP, Hold.NONE),
    S.CRASHED: (Hold.SYSTEM_SLEEP, Hold.NONE),
}


def test_lone_lane_table_covers_every_state():
    assert set(LONE_LANE) == set(LaneState)


@pytest.mark.parametrize("state", list(LONE_LANE), ids=lambda s: s.value)
@pytest.mark.parametrize("on_ac", [True, False], ids=["ac", "battery"])
def test_desired_hold_table(state, on_ac):
    on_ac_hold, on_battery_hold = LONE_LANE[state]
    expected = on_ac_hold if on_ac else on_battery_hold
    assert desired_hold([state], on_ac=on_ac, enabled=True) is expected


@pytest.mark.parametrize(
    ("states", "on_ac", "expected"),
    [
        ([], True, Hold.NONE),
        ([], False, Hold.NONE),
        ([S.PAUSED, S.STOPPED], True, Hold.NONE),
        ([S.PAUSED, S.RUNNING], True, Hold.SYSTEM_SLEEP),
        ([S.WAITING_ON_YOU, S.PAUSED], True, Hold.SYSTEM_SLEEP),
        ([S.WAITING_ON_YOU, S.PAUSED], False, Hold.NONE),
        ([S.WAITING_ON_YOU, S.RUNNING], False, Hold.IDLE_SLEEP),
        ([S.NOTHING_TO_DO, S.DONE], False, Hold.IDLE_SLEEP),
        ([S.STOPPING, S.STOPPED], False, Hold.IDLE_SLEEP),
    ],
)
def test_desired_hold_with_several_lanes(states, on_ac, expected):
    assert desired_hold(states, on_ac=on_ac, enabled=True) is expected


@pytest.mark.parametrize("on_ac", [True, False], ids=["ac", "battery"])
def test_desired_hold_is_none_when_disabled(on_ac):
    assert desired_hold([S.RUNNING, S.DONE], on_ac=on_ac, enabled=False) is Hold.NONE


def test_desired_hold_accepts_a_one_shot_iterable():
    states = (s for s in [S.PAUSED, S.RUNNING])
    assert desired_hold(states, on_ac=False, enabled=True) is Hold.IDLE_SLEEP


def _pmset(stdout="", returncode=0, calls=None):
    def runner(argv, **kwargs):
        if calls is not None:
            calls.append(argv)
        return SimpleNamespace(stdout=stdout, returncode=returncode)

    return runner


def test_on_ac_macos_parses_pmset():
    calls = []
    battery = "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t80%; discharging"
    assert on_ac_power(runner=_pmset(battery, calls=calls), platform="darwin") is False
    assert calls == [["pmset", "-g", "batt"]]

    ac = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t80%; charging"
    assert on_ac_power(runner=_pmset(ac), platform="darwin") is True


def test_on_ac_macos_errors_count_as_ac():
    def boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 10)

    def missing(argv, **kwargs):
        raise FileNotFoundError("pmset")

    assert on_ac_power(runner=boom, platform="darwin") is True
    assert on_ac_power(runner=missing, platform="darwin") is True
    failed = _pmset("Now drawing from 'Battery Power'", returncode=1)
    assert on_ac_power(runner=failed, platform="darwin") is True


def _supply(root: Path, name: str, **files: str) -> None:
    device = root / name
    device.mkdir(parents=True)
    for filename, text in files.items():
        (device / filename).write_text(text + "\n")


def test_on_ac_linux_sysfs(tmp_path):
    def check(root):
        return on_ac_power(sys_root=root, platform="linux")

    # Laptop on the charger.
    plugged = tmp_path / "plugged"
    _supply(plugged, "BAT0", type="Battery", status="Charging")
    _supply(plugged, "AC", type="Mains", online="1")
    assert check(plugged) is True

    # Laptop on battery: the charger is there but not online.
    unplugged = tmp_path / "unplugged"
    _supply(unplugged, "BAT0", type="Battery", status="Discharging")
    _supply(unplugged, "AC", type="Mains", online="0")
    assert check(unplugged) is False

    # A battery and no mains device at all: nothing says it is plugged in.
    only_battery = tmp_path / "only-battery"
    _supply(only_battery, "BAT0", type="Battery")
    assert check(only_battery) is False

    # A USB supply that is offline is not the wall.
    usb_off = tmp_path / "usb-off"
    _supply(usb_off, "BAT0", type="Battery")
    _supply(usb_off, "ucsi-source-psy-1", type="USB", online="0")
    assert check(usb_off) is False

    # A missing scope file counts as a system supply, so BAT0 above still reads as a battery.
    # A desktop: no battery at all.
    desktop = tmp_path / "desktop"
    _supply(desktop, "AC", type="Mains", online="0")
    assert check(desktop) is True
    empty = tmp_path / "empty"
    empty.mkdir()
    assert check(empty) is True


@pytest.mark.parametrize("kind", ["USB", "USB_C", "USB_PD"])
def test_on_ac_linux_usb_c_charging_counts_as_mains(tmp_path, kind):
    # Laptops charged over USB-C report the charger as a USB supply, not as Mains.
    root = tmp_path / "laptop"
    _supply(root, "BAT0", type="Battery", status="Charging")
    _supply(root, "ucsi-source-psy-USBC000:001", type=kind, online="1")

    assert on_ac_power(sys_root=root, platform="linux") is True


@pytest.mark.parametrize("kind", ["USB", "USB_C", "USB_PD"])
def test_on_ac_linux_usb_supply_that_is_offline_is_not_mains(tmp_path, kind):
    root = tmp_path / "laptop"
    _supply(root, "BAT0", type="Battery", status="Discharging")
    _supply(root, "ucsi-source-psy-USBC000:001", type=kind, online="0")

    assert on_ac_power(sys_root=root, platform="linux") is False


def test_on_ac_linux_other_supply_types_are_not_mains(tmp_path):
    root = tmp_path / "laptop"
    _supply(root, "BAT0", type="Battery", status="Discharging")
    _supply(root, "wireless", type="Wireless", online="1")
    _supply(root, "ups", type="UPS", online="1")

    assert on_ac_power(sys_root=root, platform="linux") is False


def test_on_ac_linux_a_usb_supply_on_a_device_is_not_this_machines_power(tmp_path):
    root = tmp_path / "laptop"
    _supply(root, "BAT0", type="Battery", status="Discharging")
    _supply(root, "peripheral", type="USB", online="1", scope="Device")

    assert on_ac_power(sys_root=root, platform="linux") is False


def test_on_ac_linux_a_supply_without_an_online_file_is_not_known_to_be_plugged_in(tmp_path):
    root = tmp_path / "laptop"
    _supply(root, "BAT0", type="Battery", status="Discharging")
    _supply(root, "ucsi-source-psy-USBC000:001", type="USB_C")

    assert on_ac_power(sys_root=root, platform="linux") is False


def test_on_ac_linux_ignores_device_batteries(tmp_path):
    def check(root):
        return on_ac_power(sys_root=root, platform="linux")

    mouse = {"type": "Battery", "scope": "Device", "status": "Discharging"}

    # A desktop whose only battery is a wireless mouse is still on the wall.
    desktop = tmp_path / "desktop"
    _supply(desktop, "hid-aa:bb:cc:dd:ee:ff-battery", **mouse)
    assert check(desktop) is True

    # A laptop on battery stays on battery with a mouse around.
    laptop = tmp_path / "laptop"
    _supply(laptop, "BAT0", type="Battery", scope="System", status="Discharging")
    _supply(laptop, "AC", type="Mains", online="0")
    _supply(laptop, "hid-aa:bb:cc:dd:ee:ff-battery", **mouse)
    assert check(laptop) is False

    # A laptop on the charger stays on the charger.
    _supply(laptop, "AC2", type="Mains", online="1")
    assert check(laptop) is True


def test_on_ac_linux_missing_sysfs_counts_as_ac(tmp_path):
    assert on_ac_power(sys_root=tmp_path / "nope", platform="linux") is True


def test_on_ac_unknown_platform_counts_as_ac(tmp_path):
    assert on_ac_power(sys_root=tmp_path, platform="freebsd") is True


def test_hold_argv_per_platform():
    assert hold_argv(Hold.SYSTEM_SLEEP, "darwin", 4242) == ["caffeinate", "-s", "-w", "4242"]
    assert hold_argv(Hold.IDLE_SLEEP, "darwin", 4242) == ["caffeinate", "-i", "-w", "4242"]
    assert hold_argv(Hold.SYSTEM_SLEEP, "linux", 4242) == [
        "systemd-inhibit",
        "--what=sleep:idle",
        "--who=lanes",
        "--why=lanes has work running",
        "tail",
        "--pid=4242",
        "-f",
        "/dev/null",
    ]
    assert hold_argv(Hold.IDLE_SLEEP, "linux", 4242) == [
        "systemd-inhibit",
        "--what=idle",
        "--who=lanes",
        "--why=lanes has work running",
        "tail",
        "--pid=4242",
        "-f",
        "/dev/null",
    ]
    for platform in ("darwin", "linux"):
        assert hold_argv(Hold.NONE, platform, 4242) is None
    assert hold_argv(Hold.SYSTEM_SLEEP, "freebsd", 4242) is None


class FakeChild:
    def __init__(self, argv, kwargs, log, wait_hangs=False):
        self.argv = argv
        self.kwargs = kwargs
        self.log = log
        self.wait_hangs = wait_hangs
        self.terminated = False
        self.killed = False
        self.waited = False
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.terminated = True
        self.log.append(("terminate", self.argv))

    def kill(self):
        self.killed = True
        self.log.append(("kill", self.argv))

    def wait(self, timeout=None):
        if self.wait_hangs and not self.killed:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        self.waited = True
        self.log.append(("wait", self.argv))


class FakePopen:
    """Records every child it starts, and the order of starts, terminations and waits."""

    def __init__(self, wait_hangs=False, fail=False):
        self.children: list[FakeChild] = []
        self.log: list[tuple[str, list[str]]] = []
        self.wait_hangs = wait_hangs
        self.fail = fail

    def __call__(self, argv, **kwargs):
        if self.fail:
            raise FileNotFoundError(argv[0])
        child = FakeChild(argv, kwargs, self.log, self.wait_hangs)
        self.children.append(child)
        self.log.append(("start", argv))
        return child


def test_keepawake_replaces_child_on_change_and_noop_on_same():
    popen = FakePopen()
    keep = KeepAwake(popen=popen, platform="darwin")
    pid = os.getpid()
    idle = ["caffeinate", "-i", "-w", str(pid)]
    system = ["caffeinate", "-s", "-w", str(pid)]

    keep.apply(Hold.NONE)
    assert popen.children == []

    keep.apply(Hold.IDLE_SLEEP)
    keep.apply(Hold.IDLE_SLEEP)
    assert [c.argv for c in popen.children] == [idle]

    keep.apply(Hold.SYSTEM_SLEEP)
    assert [c.argv for c in popen.children] == [idle, system]
    first, second = popen.children
    assert first.terminated and first.waited and not second.terminated
    # The old child is gone before the new one starts.
    assert popen.log == [
        ("start", idle),
        ("terminate", idle),
        ("wait", idle),
        ("start", system),
    ]

    keep.apply(Hold.SYSTEM_SLEEP)
    assert len(popen.children) == 2

    keep.apply(Hold.NONE)
    assert second.terminated and second.waited
    assert len(popen.children) == 2

    keep.apply(Hold.NONE)
    assert len(popen.children) == 2


def test_keepawake_children_run_silent():
    popen = FakePopen()
    KeepAwake(popen=popen, platform="linux").apply(Hold.SYSTEM_SLEEP)
    (child,) = popen.children
    assert child.kwargs["stdin"] == subprocess.DEVNULL
    assert child.kwargs["stdout"] == subprocess.DEVNULL
    assert child.kwargs["stderr"] == subprocess.DEVNULL
    assert child.argv[0] == "systemd-inhibit"
    assert f"--pid={os.getpid()}" in child.argv


def test_keepawake_restarts_a_child_that_exited_on_its_own():
    popen = FakePopen()
    keep = KeepAwake(popen=popen, platform="darwin")
    keep.apply(Hold.IDLE_SLEEP)
    (first,) = popen.children

    keep.apply(Hold.IDLE_SLEEP)  # still alive: nothing new
    assert len(popen.children) == 1

    first.exited = True
    keep.apply(Hold.IDLE_SLEEP)
    assert len(popen.children) == 2
    assert not first.terminated  # already gone; nothing to terminate
    second = popen.children[1]

    # A dead child under NONE starts nothing and leaves nothing behind.
    second.exited = True
    keep.apply(Hold.NONE)
    assert len(popen.children) == 2
    keep.release()
    assert not second.terminated


def test_keepawake_release_terminates_the_child_and_is_idempotent():
    popen = FakePopen()
    keep = KeepAwake(popen=popen, platform="darwin")
    keep.release()  # nothing to release

    keep.apply(Hold.IDLE_SLEEP)
    (child,) = popen.children
    keep.release()
    assert child.terminated and child.waited
    keep.release()
    assert popen.log.count(("terminate", child.argv)) == 1

    # After a release the same hold starts a fresh child.
    keep.apply(Hold.IDLE_SLEEP)
    assert len(popen.children) == 2


def test_keepawake_kills_a_child_that_ignores_terminate():
    popen = FakePopen(wait_hangs=True)
    keep = KeepAwake(popen=popen, platform="darwin")
    keep.apply(Hold.IDLE_SLEEP)
    (child,) = popen.children
    keep.release()
    assert child.terminated and child.killed and child.waited


def test_keepawake_survives_a_missing_tool_and_retries_later():
    popen = FakePopen(fail=True)
    keep = KeepAwake(popen=popen, platform="linux")
    keep.apply(Hold.SYSTEM_SLEEP)  # systemd-inhibit not installed: no exception
    assert popen.children == []

    popen.fail = False
    keep.apply(Hold.SYSTEM_SLEEP)
    assert len(popen.children) == 1


def test_keepawake_on_an_unsupported_platform_starts_nothing():
    popen = FakePopen()
    keep = KeepAwake(popen=popen, platform="freebsd")
    keep.apply(Hold.SYSTEM_SLEEP)
    keep.release()
    assert popen.children == []
