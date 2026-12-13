// The pure part of the Lanes extension: reading `lanes status --json` and turning it into what
// the list shows. It imports nothing from Raycast, and uses only syntax Node can run by stripping
// types (no enums, no namespaces), so `npm test` runs it with plain `node --test`.

/** Whether a lane is moving, from `lanes status --json`; a lanes from before it existed says nothing. */
export type Activity = "ACTIVE" | "QUIET" | "UNREAD" | "NOT_RUNNING" | "UNKNOWN";

/** `unknown` is a status that did not say, which is not the same as the daemon being stopped. */
export type Daemon = "running" | "stopped" | "unknown";

export type RowKind = "lane" | "manager";

export type StateColor = "green" | "orange" | "yellow" | "blue" | "red" | "secondary";

/** One line of the list: a lane, or the manager. */
export interface Row {
  kind: RowKind;
  /** The lane's id, or "manager". */
  id: string;
  name: string;
  /** The project the lane belongs to; null for the manager and for a lane with none. */
  project: string | null;
  state: string;
  /** Epoch seconds the lane entered its state; null when it has never run. */
  since: number | null;
  note: string;
  /** Claude Code's own context figure, in percent; null when none is known. */
  context: number | null;
  /** Epoch seconds of the newest write to the conversation; null when unknown. */
  lastActivity: number | null;
  activity: Activity;
  /** What Claude Code says the session is doing; empty when unknown. */
  doing: string;
}

export interface Status {
  daemon: Daemon;
  lanes: Row[];
  manager: Row;
}

export interface Group {
  title: string;
  rows: Row[];
}

/** Where `lanes install-raycast` puts the Raycast scripts. */
export const DEFAULT_SCRIPTS_DIR = "~/.config/lanes/raycast";

const ACTIVITIES: readonly Activity[] = ["ACTIVE", "QUIET", "UNREAD", "NOT_RUNNING"];

type Json = Record<string, unknown>;

function isObject(value: unknown): value is Json {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function text(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/**
 * An activity the status did not report (an older lanes), or one this code does not know, is
 * UNKNOWN: UNREAD means something specific (a running lane whose transcript lanes cannot find).
 */
function activityOf(value: unknown): Activity {
  return ACTIVITIES.find((known) => known === value) ?? "UNKNOWN";
}

function daemonOf(value: unknown): Daemon {
  return value === "running" || value === "stopped" ? value : "unknown";
}

/** Every overview field may be missing: a lanes from before they existed does not print them. */
function rowOf(raw: Json, kind: RowKind, id: string, project: string | null): Row {
  const context = finiteNumber(raw.context);
  return {
    kind,
    id,
    name: text(raw.name, id),
    project,
    state: text(raw.state),
    since: finiteNumber(raw.since),
    note: text(raw.note),
    context: context === null ? null : Math.round(context),
    lastActivity: finiteNumber(raw.last_activity),
    activity: activityOf(raw.activity),
    doing: text(raw.doing),
  };
}

/** Reads the text `lanes status --json` printed; throws an Error that says what was wrong with it. */
export function parseStatus(input: string): Status {
  let raw: unknown;
  try {
    raw = JSON.parse(input);
  } catch {
    const shown = input.trim().slice(0, 200);
    throw new Error(`lanes status did not print JSON${shown ? `: ${shown}` : ""}`);
  }
  if (!isObject(raw)) {
    throw new Error("lanes status did not print a status object");
  }
  if (!Array.isArray(raw.lanes)) {
    throw new Error("the status has no list of lanes");
  }
  if (!isObject(raw.manager)) {
    throw new Error("the status has no manager");
  }
  // One entry that is not a lane (no string id) is left out: it has nothing to open or pause, and it
  // must not blank the list of the lanes that are fine.
  const lanes: Row[] = [];
  for (const lane of raw.lanes) {
    if (isObject(lane) && typeof lane.id === "string") {
      const project = typeof lane.project === "string" && lane.project !== "" ? lane.project : null;
      lanes.push(rowOf(lane, "lane", lane.id, project));
    }
  }
  return {
    daemon: daemonOf(raw.daemon),
    lanes,
    manager: rowOf(raw.manager, "manager", "manager", null),
  };
}

function plural(count: number, word: string): string {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

/**
 * The manager first, then one group per project in the order the lanes come (config order), and
 * the lanes that belong to no project last, as "Other".
 */
export function groups(status: Status): Group[] {
  const byProject = new Map<string, Row[]>();
  const other: Row[] = [];
  for (const lane of status.lanes) {
    if (lane.project === null) {
      other.push(lane);
      continue;
    }
    const rows = byProject.get(lane.project) ?? [];
    rows.push(lane);
    byProject.set(lane.project, rows);
  }
  const result: Group[] = [{ title: "Manager", rows: [status.manager] }];
  for (const [project, rows] of byProject) {
    result.push({ title: `${project} · ${plural(rows.length, "lane")}`, rows });
  }
  if (other.length > 0) {
    result.push({ title: "Other", rows: other });
  }
  return result;
}

/** How long, in two units where one would hide too much: 45s, 12m, 3h 5m, 2d 4h. */
export function ageText(seconds: number): string {
  const whole = Number.isFinite(seconds) ? Math.max(0, Math.floor(seconds)) : 0;
  if (whole < 60) {
    return `${whole}s`;
  }
  const minutes = Math.floor(whole / 60);
  if (minutes < 60) {
    return `${minutes}m`;
  }
  const hours = Math.floor(minutes / 60);
  if (hours < 24) {
    return `${hours}h ${minutes % 60}m`;
  }
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

export function stateColor(state: string): StateColor {
  switch (state) {
    case "RUNNING":
    case "STARTING":
      return "green";
    case "WAITING_ON_YOU":
      return "orange";
    case "RETRYING":
    case "LIMITED":
    case "STOPPING":
      return "yellow";
    case "OUTSIDE":
      return "blue";
    case "CRASHED":
      return "red";
    default:
      return "secondary";
  }
}

/** A state as a person says it: WAITING_ON_YOU is "waiting on you". */
export function stateText(state: string): string {
  return state.toLowerCase().replaceAll("_", " ");
}

/** The navigation title: how many lanes, how many run, what needs a look, the manager, the daemon. */
export function summary(status: Status): string {
  const count = (matches: (row: Row) => boolean) => status.lanes.filter(matches).length;
  const waiting = count((row) => row.state === "WAITING_ON_YOU");
  const quiet = count((row) => row.activity === "QUIET");
  const parts = [plural(status.lanes.length, "lane"), `${count((row) => row.state === "RUNNING")} running`];
  if (waiting > 0) {
    parts.push(`${waiting} waiting on you`);
  }
  if (quiet > 0) {
    parts.push(`${quiet} quiet`);
  }
  parts.push(`manager ${stateText(status.manager.state)}`);
  if (status.daemon === "stopped") {
    parts.push("daemon stopped");
  }
  return parts.join(" · ");
}

/** What `lanes attach` takes: the lane's id, or "manager". */
export function attachTarget(row: Row): string {
  return row.kind === "manager" ? "manager" : row.id;
}

/** "ctx 34%", or null while no figure is known. */
export function contextText(row: Row): string | null {
  return row.context === null ? null : `ctx ${row.context}%`;
}

/** "quiet 18m" for a lane flagged QUIET; null for any other. */
export function quietText(row: Row, now: number): string | null {
  if (row.activity !== "QUIET") {
    return null;
  }
  return row.lastActivity === null ? "quiet" : `quiet ${ageText(now - row.lastActivity)}`;
}

/** The scripts folder from the preference: a leading ~ is the home folder; empty means the default. */
export function resolveScriptsDir(preference: string | undefined, home: string): string {
  const chosen = (preference ?? "").trim() || DEFAULT_SCRIPTS_DIR;
  let dir = chosen;
  if (chosen === "~") {
    dir = home;
  } else if (chosen.startsWith("~/")) {
    dir = home + chosen.slice(1);
  }
  return dir.replace(/\/+$/, "") || "/";
}

/** The last line with something in it: what a script says last is what it came to. */
export function lastLine(output: string): string {
  const lines = output
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
  return lines.at(-1) ?? "";
}
