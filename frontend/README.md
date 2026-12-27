# SugarAgent UI (Vite)

The main chat UI lives in `frontend/` and is built by Vite into `app/templates/dist/`.

## Source of Truth

Edit the chat UI in `frontend/src/`. The chat bundle also imports
`app/templates/static/myagent_path_picker.js` and
`app/templates/static/settings/resource_cache.js`. Settings pages load these
files directly. Rebuild the chat bundle whenever either shared file changes.

When changing UI behavior or styles:

1. Edit the source files or shared scripts.
2. Run `npm run build` from `frontend/`.
3. Verify the app using the newly generated `app/templates/dist/` assets.

Stage the edited source files and the entire generated output together. From
the repository root, use `git add -A -- app/templates/dist` to include new
hash-named assets and remove obsolete ones. The next build replaces any manual
changes under `app/templates/dist/`.

## Daily Workflow

Production build:

```bash
cd frontend
npm install
npm run build
```

Development mode:

```bash
cd app
python -m uvicorn webui:fastapi_app --reload --port 8000

cd frontend
npm run dev
```

## Structure

```text
frontend/
|-- index.html              # Page shell
|-- src/
|   |-- main.js             # CSS + path picker + UI entry
|   |-- styles/             # Bundled CSS
|   `-- app/
|       |-- index.js        # UI bootstrapper
|       |-- modules/        # Feature-split UI modules
|       `-- config.js       # Runtime config helpers
`-- vite.config.js          # build -> app/templates/dist/
```

## Notes

UI logic is split by feature under `src/app/modules/*`. The bootstrapper currently preserves the old execution order so shared UI state keeps working while the modules are gradually moved toward explicit `import`/`export`.

The backend serves `app/templates/dist/index.html`. If it is missing, the app shows a build prompt instead of falling back to an old template.

## Closing the UI

The main chat page reports tab close to the backend with `sendBeacon` in its
`pagehide` handler. The backend waits a short grace period (default 3s) and then
asks the native notification layer to show "SugarAgent is still running in the
background" as a Windows system notification (Action Center toast), with a
native message box fallback. Refreshing or opening another UI tab
inside the grace window cancels the notification. Set
`MYAGENT_UI_CLOSED_NOTIFY=0` in `app/.env` to disable this behavior.

The same native notifications are also shown when a conversation finishes
(completed/failed/interrupted) and when new tool approvals or `ask_user`
questions are waiting, as long as no WebUI tab is visible **and** focused. The
page reports visibility/focus changes to `/api/ui-presence`, so switching to
another application or tab cancels the "in use" state and lets the toast fire;
focusing any WebUI tab again cancels a pending toast.

Clicking a toast activates the WebUI through the registered `sugaragent://`
URL protocol. On Windows the protocol runs the windowless tray activation
entrypoint, which reuses and foregrounds a live WebUI page; it opens the default
browser only when no reusable page is present.
