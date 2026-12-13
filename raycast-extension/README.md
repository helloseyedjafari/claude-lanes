# Lanes: the Raycast extension

Part of [lanes](../README.md). The Raycast script commands are in [docs/raycast.md](../docs/raycast.md).

One live list of every lane and the manager, from Raycast. Each row shows the lane's name and its
note, a coloured state tag (the tooltip says what Claude Code is doing), how long it has been in
that state, its context use, and a warning for a lane that has been quiet for 15 minutes or more.
The list reads the status again every 5 seconds while it is open.

| Key | Action |
|---|---|
| Enter | Open in iTerm (or Terminal, if iTerm is not installed): a normal `tmux attach`, with full control. Closing the window never stops the lane. |
| ⌘↵ | Refresh now. Raycast makes the second action of a panel ⌘↵, so Refresh is kept second on every row: a stray ⌘↵ only refreshes, it never pauses anything. |
| ⌘⇧P | Pause the lane (not offered for the manager). Raycast reserves ⌘P, so Pause is on ⌘⇧P. |
| ⌘R | Resume the lane (not offered for the manager) |

Pause and Resume show a toast while the script runs, then its last line of output. The list
refreshes right after, so the new state shows at once.

When the daemon is stopped, the list still shows the lanes' last saved states, and its title says
`daemon stopped`. When the status can't be read at all, the list says why and where it looked.

## Load it into Raycast

The extension runs the Raycast scripts `lanes install-raycast` put in `~/.config/lanes/raycast`
(`lanes-status.sh`, `lanes-attach.sh`, `lanes-pause.sh`, `lanes-resume.sh`). They carry the PATH and
environment lanes needs, so the extension needs no setup of its own. Run `lanes install-raycast` first.

```sh
cd raycast-extension
npm install
npm run dev
```

`npm run dev` imports the extension into Raycast and opens it in development mode. It stays in
Raycast after you stop the dev server (Ctrl-C). Run `npm run dev` again after pulling a change to
`raycast-extension/` to load the new version.

If the scripts are somewhere else, set **lanes Raycast scripts folder** in Raycast's
Preferences > Extensions > Lanes. A leading `~` is your home folder.

## Develop

```sh
npm test         # the pure model (src/model.ts), with node --test; needs Node 23.6 or later
npm run build    # type-checks and bundles into dist/
npm run lint     # ray lint: eslint, prettier and the manifest checks
npm run fix-lint # the same, fixing what it can
```

`npm run lint` checks `author` in `package.json` against the Raycast Store, so it fails with
`Invalid author` unless `author` is your own Raycast Store handle. Set it to yours to get a clean
lint. `npm run dev` and `npm run build` don't check it, so loading the extension needs no account.
`npx eslint src` and `npx prettier --check src` run the code checks on their own.

`src/model.ts` reads `lanes status --json` and decides what the list shows. It imports nothing from
Raycast and uses only syntax that Node runs by stripping types, so its tests need no build step.
`src/lanes.tsx` is the view.
