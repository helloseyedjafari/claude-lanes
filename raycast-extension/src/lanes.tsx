import { Action, ActionPanel, Color, Icon, List, Toast, getPreferenceValues, showHUD, showToast } from "@raycast/api";
import { execFile } from "node:child_process";
import { homedir } from "node:os";
import { useEffect, useRef, useState } from "react";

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
} from "./model";
import type { Row, Status, StateColor } from "./model";

/** How often the list reads the status again while the command is open. */
const REFRESH_MS = 5_000;
const STATUS_TIMEOUT_MS = 15_000;
/** Attach opens a window, and pause and resume wait for the daemon's reply, so they get longer. */
const ACTION_TIMEOUT_MS = 30_000;

interface LanesPreferences {
  scriptsDir?: string;
}

const COLORS: Record<StateColor, Color> = {
  green: Color.Green,
  orange: Color.Orange,
  yellow: Color.Yellow,
  blue: Color.Blue,
  red: Color.Red,
  secondary: Color.SecondaryText,
};

/** What a script did. It never throws: a failure is a value the caller shows. */
interface ScriptRun {
  succeeded: boolean;
  stdout: string;
  stderr: string;
  /** Why it failed, when the script itself said nothing. */
  reason: string;
}

/**
 * Runs one of the installed Raycast scripts with bash. They carry the PATH and the environment
 * `lanes install-raycast` wrote, so nothing of this process's environment is needed. The arguments are an
 * array, so no shell ever reads them.
 */
function runScript(dir: string, script: string, args: string[], timeoutMs: number): Promise<ScriptRun> {
  return new Promise((resolve) => {
    try {
      execFile(
        "/bin/bash",
        [`${dir}/${script}`, ...args],
        { timeout: timeoutMs, maxBuffer: 4 * 1024 * 1024 },
        (error, stdout, stderr) => {
          resolve({
            succeeded: error === null,
            stdout: String(stdout),
            stderr: String(stderr),
            reason: error === null ? "" : error.message,
          });
        },
      );
    } catch (error) {
      resolve({
        succeeded: false,
        stdout: "",
        stderr: "",
        reason: error instanceof Error ? error.message : String(error),
      });
    }
  });
}

/** Where the list is: still reading, showing a status, or unable to read one. */
type Load = { kind: "loading" } | { kind: "loaded"; status: Status; at: number } | { kind: "failed"; message: string };

async function readStatus(dir: string): Promise<Load> {
  const run = await runScript(dir, "lanes-status.sh", ["--json"], STATUS_TIMEOUT_MS);
  if (!run.succeeded) {
    return { kind: "failed", message: lastLine(run.stderr) || lastLine(run.stdout) || run.reason };
  }
  try {
    return { kind: "loaded", status: parseStatus(run.stdout), at: Date.now() / 1000 };
  } catch (error) {
    return { kind: "failed", message: error instanceof Error ? error.message : String(error) };
  }
}

function accessoriesOf(row: Row, now: number): List.Item.Accessory[] {
  const accessories: List.Item.Accessory[] = [
    {
      tag: { value: stateText(row.state) || "unknown", color: COLORS[stateColor(row.state)] },
      tooltip: row.doing || undefined,
    },
  ];
  if (row.since !== null) {
    accessories.push({ text: ageText(now - row.since), tooltip: "How long it has been in this state" });
  }
  const context = contextText(row);
  if (context !== null) {
    accessories.push({ text: context, tooltip: "How much of the context window is used" });
  }
  const quiet = quietText(row, now);
  if (quiet !== null) {
    accessories.push({
      icon: { source: Icon.Warning, tintColor: Color.Orange },
      text: { value: quiet, color: Color.Orange },
      tooltip: "Nothing has been written to its conversation for a while",
    });
  }
  return accessories;
}

interface LaneAction {
  script: string;
  /** What the toast says while the script runs, and then how it ended. */
  doing: string;
  done: string;
  failed: string;
}

const PAUSE: LaneAction = { script: "lanes-pause.sh", doing: "Pausing", done: "Paused", failed: "Could not pause" };
const RESUME: LaneAction = {
  script: "lanes-resume.sh",
  doing: "Resuming",
  done: "Resumed",
  failed: "Could not resume",
};

export default function Command() {
  const dir = resolveScriptsDir(getPreferenceValues<LanesPreferences>().scriptsDir, homedir());
  const [load, setLoad] = useState<Load>({ kind: "loading" });
  const refresh = useRef<() => Promise<void>>(() => Promise.resolve());

  useEffect(() => {
    let alive = true;
    let reading = false;
    // Set when a refresh is asked for while a read is going. That read may have started before the
    // change the person wants to see (a pause, say), so one more runs as soon as it ends.
    let again = false;
    const read = async (requested: boolean) => {
      // A read that is still going is not started twice, so a slow one never piles up.
      if (reading) {
        again = again || requested;
        return;
      }
      reading = true;
      try {
        do {
          again = false;
          const next = await readStatus(dir);
          if (alive) {
            setLoad(next);
          }
        } while (again && alive);
      } finally {
        reading = false;
      }
    };
    refresh.current = () => read(true);
    void read(false);
    const timer = setInterval(() => void read(false), REFRESH_MS);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, [dir]);

  async function open(row: Row) {
    const run = await runScript(dir, "lanes-attach.sh", [attachTarget(row)], ACTION_TIMEOUT_MS);
    if (run.succeeded) {
      await showHUD(`Opened ${row.name}`);
    } else {
      await showToast({
        style: Toast.Style.Failure,
        title: `Could not open ${row.name}`,
        message: lastLine(run.stdout) || lastLine(run.stderr) || run.reason,
      });
    }
  }

  async function laneAction(row: Row, action: LaneAction) {
    // The daemon's reply can take a moment: say so first, then put the result on that same toast.
    const toast = await showToast({ style: Toast.Style.Animated, title: `${action.doing} ${row.name}…` });
    const run = await runScript(dir, action.script, [row.id], ACTION_TIMEOUT_MS);
    toast.style = run.succeeded ? Toast.Style.Success : Toast.Style.Failure;
    toast.title = `${run.succeeded ? action.done : action.failed} ${row.name}`;
    toast.message = lastLine(run.stdout) || lastLine(run.stderr) || run.reason;
    await refresh.current();
  }

  if (load.kind === "failed") {
    return (
      <List navigationTitle="Lanes">
        <List.EmptyView
          icon={Icon.ExclamationMark}
          title="Could not read the lanes"
          description={`${load.message}\n\nScripts folder: ${dir}\nRun lanes install-raycast to put the scripts there, or set the folder in the extension's preferences.`}
          actions={
            <ActionPanel>
              <Action title="Refresh" icon={Icon.ArrowClockwise} onAction={() => refresh.current()} />
            </ActionPanel>
          }
        />
      </List>
    );
  }

  const status = load.kind === "loaded" ? load.status : null;
  const now = load.kind === "loaded" ? load.at : Date.now() / 1000;
  return (
    <List
      isLoading={load.kind === "loading"}
      navigationTitle={status === null ? "Lanes" : summary(status)}
      searchBarPlaceholder="Filter lanes"
    >
      {status === null
        ? null
        : groups(status).map((group, index) => (
            <List.Section
              key={group.title}
              title={group.title}
              subtitle={
                index === 0 && status.daemon === "stopped" ? "daemon stopped: the last saved states" : undefined
              }
            >
              {group.rows.map((row) => (
                <List.Item
                  key={row.id}
                  id={row.id}
                  icon={row.kind === "manager" ? Icon.Person : Icon.Terminal}
                  title={row.name}
                  subtitle={row.note}
                  accessories={accessoriesOf(row, now)}
                  actions={
                    <ActionPanel>
                      {/*
                        The order matters: Raycast makes the first action Enter and the second ⌘↵, and
                        hides the second one's own shortcut. Refresh is harmless there; Pause is not.
                      */}
                      <Action title="Open in iTerm" icon={Icon.Terminal} onAction={() => open(row)} />
                      <Action
                        title="Refresh"
                        icon={Icon.ArrowClockwise}
                        shortcut={{ modifiers: ["cmd", "shift"], key: "r" }}
                        onAction={() => refresh.current()}
                      />
                      {row.kind === "lane" ? (
                        <ActionPanel.Section>
                          <Action
                            title="Pause"
                            icon={Icon.Pause}
                            shortcut={{ modifiers: ["cmd", "shift"], key: "p" }}
                            onAction={() => laneAction(row, PAUSE)}
                          />
                          <Action
                            title="Resume"
                            icon={Icon.Play}
                            // The spec puts Resume on ⌘R, so Raycast's usual ⌘R for Refresh is deliberately
                            // not used for Refresh here.
                            // eslint-disable-next-line @raycast/prefer-common-shortcut
                            shortcut={{ modifiers: ["cmd"], key: "r" }}
                            onAction={() => laneAction(row, RESUME)}
                          />
                        </ActionPanel.Section>
                      ) : null}
                    </ActionPanel>
                  }
                />
              ))}
            </List.Section>
          ))}
    </List>
  );
}
