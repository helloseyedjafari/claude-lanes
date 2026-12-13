import assert from "node:assert/strict";
import { describe, test } from "node:test";

import {
  ageText,
  attachTarget,
  contextText,
  groups,
  lastLine,
  parseStatus,
  quietText,
  resolveScriptsDir,
  stateColor,
  stateText,
  summary,
} from "./model.ts";

// What `lanes status --json` printed before the overview fields existed.
const BEFORE_OVERVIEW = JSON.stringify({
  daemon: "running",
  lanes: [
    {
      id: "shop-planner",
      name: "shop planner",
      project: "shop",
      state: "RUNNING",
      since: 1797182465.12,
      note: "",
      next_command: null,
    },
    {
      id: "shop-writer",
      name: "shop writer",
      project: "shop",
      state: "WAITING_ON_YOU",
      since: 1797182500,
      note: "which layout?",
      next_command: null,
    },
    {
      id: "blog-writer",
      name: "blog writer",
      project: "blog",
      state: "RUNNING",
      since: 1797182600,
      note: "",
      next_command: null,
    },
  ],
  manager: { name: "session manager", state: "IDLE", since: 1797182756.99, note: "" },
});

const WITH_OVERVIEW = JSON.stringify({
  daemon: "running",
  lanes: [
    {
      id: "shop-planner",
      name: "shop planner",
      project: "shop",
      state: "RUNNING",
      since: 1000,
      note: "",
      next_command: null,
      context: 34,
      last_activity: 1500.5,
      activity: "QUIET",
      doing: "working",
    },
  ],
  manager: {
    name: "session manager",
    state: "IDLE",
    since: 900,
    note: "",
    context: 12,
    last_activity: null,
    activity: "NOT_RUNNING",
    doing: "idle",
  },
});

describe("parseStatus", () => {
  test("accepts a status from before the overview fields, and names what it never read", () => {
    const status = parseStatus(BEFORE_OVERVIEW);

    assert.equal(status.daemon, "running");
    assert.equal(status.lanes.length, 3);
    const lane = status.lanes[0];
    assert.equal(lane.kind, "lane");
    assert.equal(lane.id, "shop-planner");
    assert.equal(lane.name, "shop planner");
    assert.equal(lane.project, "shop");
    assert.equal(lane.state, "RUNNING");
    assert.equal(lane.since, 1797182465.12);
    assert.equal(lane.context, null);
    assert.equal(lane.lastActivity, null);
    assert.equal(lane.activity, "UNKNOWN");
    assert.equal(lane.doing, "");
    assert.equal(status.manager.kind, "manager");
    assert.equal(status.manager.name, "session manager");
    assert.equal(status.manager.state, "IDLE");
  });

  test("reads the overview fields", () => {
    const status = parseStatus(WITH_OVERVIEW);

    assert.equal(status.lanes[0].context, 34);
    assert.equal(status.lanes[0].lastActivity, 1500.5);
    assert.equal(status.lanes[0].activity, "QUIET");
    assert.equal(status.lanes[0].doing, "working");
    assert.equal(status.manager.context, 12);
    assert.equal(status.manager.lastActivity, null);
    assert.equal(status.manager.activity, "NOT_RUNNING");
  });

  test("an activity it does not know is UNKNOWN, never invented", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [{ id: "a", name: "a", project: null, state: "RUNNING", activity: "SNORING" }],
        manager: { name: "m", state: "IDLE" },
      }),
    );

    assert.equal(status.lanes[0].activity, "UNKNOWN");
  });

  test("a daemon value it does not know is unknown, not stopped", () => {
    const status = parseStatus(
      JSON.stringify({ lanes: [], manager: { name: "m", state: "IDLE", since: null, note: "" } }),
    );

    assert.equal(status.daemon, "unknown");
  });

  test("a lane without a project, since or note still parses", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "stopped",
        lanes: [{ id: "a", name: "a", state: "STOPPED", since: null }],
        manager: { name: "m", state: "STOPPED", since: null, note: "" },
      }),
    );

    assert.equal(status.daemon, "stopped");
    assert.equal(status.lanes[0].project, null);
    assert.equal(status.lanes[0].since, null);
    assert.equal(status.lanes[0].note, "");
  });

  test("a lane entry without a string id is skipped, and the others still show", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [
          null,
          "shop-planner",
          { name: "no id", state: "RUNNING" },
          { id: 5, name: "numeric id", state: "RUNNING" },
          { id: "shop-writer", name: "shop writer", project: "shop", state: "RUNNING" },
        ],
        manager: { name: "m", state: "IDLE" },
      }),
    );

    assert.deepEqual(
      status.lanes.map((lane) => lane.id),
      ["shop-writer"],
    );
  });

  test("a status whose every lane entry is bad shows no lanes, not an error", () => {
    const status = parseStatus(
      JSON.stringify({ daemon: "running", lanes: [{ name: "no id" }], manager: { name: "m", state: "IDLE" } }),
    );

    assert.deepEqual(status.lanes, []);
    assert.equal(status.manager.name, "m");
  });

  test("throws a readable error for text that is not a status", () => {
    assert.throws(() => parseStatus("not json"), /not json|JSON/i);
    assert.throws(() => parseStatus("[]"), /status/i);
    assert.throws(() => parseStatus(JSON.stringify({ daemon: "running" })), /lanes/i);
    assert.throws(() => parseStatus(JSON.stringify({ daemon: "running", lanes: [], manager: null })), /manager/i);
  });
});

describe("groups", () => {
  test("the manager first, then one group per project in config order, titled with a count", () => {
    const result = groups(parseStatus(BEFORE_OVERVIEW));

    assert.deepEqual(
      result.map((group) => group.title),
      ["Manager", "shop · 2 lanes", "blog · 1 lane"],
    );
    assert.deepEqual(
      result[0].rows.map((row) => row.id),
      ["manager"],
    );
    assert.deepEqual(
      result[1].rows.map((row) => row.id),
      ["shop-planner", "shop-writer"],
    );
    assert.deepEqual(
      result[2].rows.map((row) => row.id),
      ["blog-writer"],
    );
  });

  test("lanes with no project go in a group titled Other, after the projects", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [
          { id: "loose", name: "loose", project: null, state: "RUNNING", since: 1 },
          { id: "a", name: "a", project: "app", state: "RUNNING", since: 1 },
          { id: "empty", name: "empty", project: "", state: "RUNNING", since: 1 },
        ],
        manager: { name: "m", state: "IDLE", since: null, note: "" },
      }),
    );

    const result = groups(status);

    assert.deepEqual(
      result.map((group) => group.title),
      ["Manager", "app · 1 lane", "Other"],
    );
    assert.deepEqual(
      result[2].rows.map((row) => row.id),
      ["loose", "empty"],
    );
  });

  test("no lanes leaves just the manager", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [],
        manager: { name: "m", state: "IDLE", since: null, note: "" },
      }),
    );

    assert.deepEqual(
      groups(status).map((group) => group.title),
      ["Manager"],
    );
  });
});

describe("ageText", () => {
  test("seconds, minutes, hours with minutes, days with hours", () => {
    assert.equal(ageText(45), "45s");
    assert.equal(ageText(12 * 60), "12m");
    assert.equal(ageText(3 * 3600 + 5 * 60), "3h 5m");
    assert.equal(ageText(2 * 86400 + 4 * 3600), "2d 4h");
  });

  test("the edges between units", () => {
    assert.equal(ageText(0), "0s");
    assert.equal(ageText(59.9), "59s");
    assert.equal(ageText(60), "1m");
    assert.equal(ageText(3599), "59m");
    assert.equal(ageText(3600), "1h 0m");
    assert.equal(ageText(86399), "23h 59m");
    assert.equal(ageText(86400), "1d 0h");
  });

  test("a negative or non-numeric age is zero", () => {
    assert.equal(ageText(-5), "0s");
    assert.equal(ageText(Number.NaN), "0s");
  });
});

describe("stateColor", () => {
  test("each state the list colours", () => {
    assert.equal(stateColor("RUNNING"), "green");
    assert.equal(stateColor("STARTING"), "green");
    assert.equal(stateColor("WAITING_ON_YOU"), "orange");
    assert.equal(stateColor("RETRYING"), "yellow");
    assert.equal(stateColor("LIMITED"), "yellow");
    assert.equal(stateColor("STOPPING"), "yellow");
    assert.equal(stateColor("OUTSIDE"), "blue");
    assert.equal(stateColor("CRASHED"), "red");
  });

  test("anything else is secondary", () => {
    for (const state of ["STOPPED", "PAUSED", "DONE", "NOTHING_TO_DO", "IDLE", "", "WHO_KNOWS"]) {
      assert.equal(stateColor(state), "secondary", state);
    }
  });
});

describe("stateText", () => {
  test("lower case with spaces", () => {
    assert.equal(stateText("WAITING_ON_YOU"), "waiting on you");
    assert.equal(stateText("RUNNING"), "running");
  });
});

describe("summary", () => {
  test("lanes, how many run, and the manager", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [
          { id: "a", name: "a", project: "p", state: "RUNNING", since: 1 },
          { id: "b", name: "b", project: "p", state: "RUNNING", since: 1 },
          { id: "c", name: "c", project: "p", state: "PAUSED", since: 1 },
        ],
        manager: { name: "m", state: "IDLE", since: 1, note: "" },
      }),
    );

    assert.equal(summary(status), "3 lanes · 2 running · manager idle");
  });

  test("a single lane is singular; waiting and quiet lanes are counted when there are any", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [
          { id: "a", name: "a", project: "p", state: "WAITING_ON_YOU", since: 1 },
          { id: "b", name: "b", project: "p", state: "RUNNING", since: 1, activity: "QUIET" },
        ],
        manager: { name: "m", state: "RETRYING", since: 1, note: "" },
      }),
    );

    assert.equal(summary(status), "2 lanes · 1 running · 1 waiting on you · 1 quiet · manager retrying");
    const one = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [{ id: "a", name: "a", project: "p", state: "RUNNING", since: 1 }],
        manager: { name: "m", state: "IDLE", since: 1, note: "" },
      }),
    );
    assert.equal(summary(one), "1 lane · 1 running · manager idle");
  });

  test("says so when the daemon is stopped", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "stopped",
        lanes: [{ id: "a", name: "a", project: "p", state: "RUNNING", since: 1 }],
        manager: { name: "m", state: "IDLE", since: 1, note: "" },
      }),
    );

    assert.equal(summary(status), "1 lane · 1 running · manager idle · daemon stopped");
  });

  test("an unknown daemon is not called stopped", () => {
    const status = parseStatus(
      JSON.stringify({ lanes: [], manager: { name: "m", state: "IDLE", since: 1, note: "" } }),
    );

    assert.equal(summary(status), "0 lanes · 0 running · manager idle");
  });
});

describe("attachTarget", () => {
  test("a lane's id, or manager", () => {
    const status = parseStatus(BEFORE_OVERVIEW);

    assert.equal(attachTarget(status.lanes[1]), "shop-writer");
    assert.equal(attachTarget(status.manager), "manager");
  });
});

describe("contextText and quietText", () => {
  test("ctx shows only when a figure is known", () => {
    const status = parseStatus(WITH_OVERVIEW);

    assert.equal(contextText(status.lanes[0]), "ctx 34%");
    assert.equal(contextText(parseStatus(BEFORE_OVERVIEW).lanes[0]), null);
  });

  test("quiet shows only for a QUIET lane, with how long it has been quiet", () => {
    const status = parseStatus(WITH_OVERVIEW);
    const now = 1500.5 + 18 * 60;

    assert.equal(quietText(status.lanes[0], now), "quiet 18m");
    assert.equal(quietText(status.manager, now), null);
  });

  test("a quiet lane with no known last activity is just quiet", () => {
    const status = parseStatus(
      JSON.stringify({
        daemon: "running",
        lanes: [{ id: "a", name: "a", project: "p", state: "RUNNING", activity: "QUIET" }],
        manager: { name: "m", state: "IDLE" },
      }),
    );

    assert.equal(quietText(status.lanes[0], 5000), "quiet");
  });
});

describe("resolveScriptsDir", () => {
  test("expands a leading ~ to the home folder", () => {
    assert.equal(resolveScriptsDir("~/.config/lanes/raycast", "/tmp/me"), "/tmp/me/.config/lanes/raycast");
    assert.equal(resolveScriptsDir("~", "/tmp/me"), "/tmp/me");
  });

  test("leaves an absolute path, and a ~ that is not leading, alone", () => {
    assert.equal(resolveScriptsDir("/opt/lanes", "/tmp/me"), "/opt/lanes");
    assert.equal(resolveScriptsDir("/a/~/b", "/tmp/me"), "/a/~/b");
    assert.equal(resolveScriptsDir("~other/x", "/tmp/me"), "~other/x");
  });

  test("an empty or missing preference falls back to the default folder", () => {
    assert.equal(resolveScriptsDir("", "/tmp/me"), "/tmp/me/.config/lanes/raycast");
    assert.equal(resolveScriptsDir("   ", "/tmp/me"), "/tmp/me/.config/lanes/raycast");
    assert.equal(resolveScriptsDir(undefined, "/tmp/me"), "/tmp/me/.config/lanes/raycast");
  });

  test("a trailing slash is dropped", () => {
    assert.equal(resolveScriptsDir("~/scripts/", "/tmp/me"), "/tmp/me/scripts");
  });
});

describe("lastLine", () => {
  test("the last line that has something in it", () => {
    assert.equal(lastLine("warming up\npaused shop-planner\n  \n"), "paused shop-planner");
    assert.equal(lastLine(""), "");
  });
});
