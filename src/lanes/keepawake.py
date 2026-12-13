"""Keep the machine awake while lanes work: pick a hold, and run the OS tool that provides it."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path

from lanes.state import LaneState

# OUTSIDE is idle: the lane has no session, and the developer's own session is what is open.
_IDLE = frozenset({LaneState.PAUSED, LaneState.STOPPED, LaneState.OUTSIDE})
# Lanes with a run in flight or about to be started; on battery these are worth the charge.
_BATTERY_HOLD = frozenset(
    {
        LaneState.RUNNING,
        LaneState.STARTING,
        LaneState.LIMITED,
        LaneState.RETRYING,
        LaneState.DONE,
        LaneState.STOPPING,
    }
)

# sysfs power supply types that mean the machine is plugged in. Laptops charged over USB-C report
# the charger as `USB`, `USB_C` or `USB_PD`, not as `Mains`.
_MAINS_TYPES = frozenset({"Mains", "USB", "USB_C", "USB_PD"})

_CHILD_EXIT_SECONDS = 5.0
_PMSET_TIMEOUT_SECONDS = 10.0


class Hold(StrEnum):
    NONE = "NONE"
    IDLE_SLEEP = "IDLE_SLEEP"  # stay awake, but the lid or the user may still sleep the machine
    SYSTEM_SLEEP = "SYSTEM_SLEEP"  # also block system sleep


def desired_hold(states: Iterable[LaneState], on_ac: bool, enabled: bool) -> Hold:
    if not enabled:
        return Hold.NONE
    present = set(states)
    if on_ac:
        return Hold.SYSTEM_SLEEP if present - _IDLE else Hold.NONE
    return Hold.IDLE_SLEEP if present & _BATTERY_HOLD else Hold.NONE


def on_ac_power(
    runner=subprocess.run,
    sys_root: Path = Path("/sys/class/power_supply"),
    platform: str = sys.platform,
) -> bool:
    """True on mains power. Anything unreadable or unknown counts as mains."""
    try:
        if platform == "darwin":
            done = runner(
                ["pmset", "-g", "batt"],
                capture_output=True,
                text=True,
                timeout=_PMSET_TIMEOUT_SECONDS,
            )
            if done.returncode != 0:
                return True
            return "AC Power" in done.stdout
        if platform.startswith("linux"):
            return _linux_on_ac(sys_root)
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def _linux_on_ac(sys_root: Path) -> bool:
    has_battery = False
    for supply in sys_root.iterdir():
        if _scope(supply) == "Device":
            continue  # a wireless mouse or keyboard, not this machine
        kind = (supply / "type").read_text().strip()
        if kind == "Battery":
            has_battery = True
        elif kind in _MAINS_TYPES and _online(supply):
            return True
    return not has_battery


def _online(supply: Path) -> bool:
    try:
        return (supply / "online").read_text().strip() == "1"
    except FileNotFoundError:
        return False  # a supply that does not say it is online is not known to be plugged in


def _scope(supply: Path) -> str:
    try:
        return (supply / "scope").read_text().strip()
    except FileNotFoundError:
        return "System"  # kernels and drivers that do not report a scope


def hold_argv(hold: Hold, platform: str, pid: int) -> list[str] | None:
    """The command that provides `hold`, or None when nothing is needed or possible."""
    if hold is Hold.NONE:
        return None
    if platform == "darwin":
        # -w ties the child's life to the daemon's, so a crashed daemon cannot leak a hold.
        return ["caffeinate", "-s" if hold is Hold.SYSTEM_SLEEP else "-i", "-w", str(pid)]
    if platform.startswith("linux"):
        what = "sleep:idle" if hold is Hold.SYSTEM_SLEEP else "idle"
        # Like caffeinate -w: `tail --pid` ends when the daemon does, so a crashed daemon
        # cannot leak a hold. (`sleep infinity` would outlive it.)
        return [
            "systemd-inhibit",
            f"--what={what}",
            "--who=lanes",
            "--why=lanes has work running",
            "tail",
            f"--pid={pid}",
            "-f",
            "/dev/null",
        ]
    return None


class KeepAwake:
    """Runs at most one hold child, matching the hold most recently applied."""

    def __init__(self, popen=subprocess.Popen, platform: str = sys.platform) -> None:
        self._popen = popen
        self._platform = platform
        self._hold = Hold.NONE
        self._child = None

    def apply(self, hold: Hold) -> None:
        if self._child is not None and self._child.poll() is not None:
            # The hold child exited on its own (poll() has reaped it): nothing is held now.
            self._child = None
            self._hold = Hold.NONE
        if hold == self._hold:
            return
        self.release()
        argv = hold_argv(hold, self._platform, os.getpid())
        if argv is None:
            return
        try:
            self._child = self._popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            # The tool is missing. Stay unheld, so the next apply tries again.
            return
        self._hold = hold

    def release(self) -> None:
        child, self._child = self._child, None
        self._hold = Hold.NONE
        if child is None:
            return
        child.terminate()
        try:
            child.wait(timeout=_CHILD_EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
