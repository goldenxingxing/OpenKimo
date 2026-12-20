Manage apps and windows, plus the text clipboard.

- `launch` (`app` or `bundle_id`): start an app. Wait for its window with
  `ComputerObserve(action="windows", app=...)` before acting on it.
- `kill` (`pid`): quit an app.
- `front` (`pid`, optional `window_id`): raise a window. Only needed for apps that refuse
  background input.
- `frame` (`pid`, `window_id`, `x`, `y`, `width`, `height`): move/resize a window — use it to park
  a window off to the side before a long unattended run.
- `display` (`display_action` = create | list | remove): an agent-only virtual display. Create it,
  then `frame` the window onto it, so the work does not cover the user's screen.
- `menu` (`pid`, `window_id`, `path`): invoke a menu item by path, e.g. `["File", "Save"]`.
- `clipboard_read` / `clipboard_write` (`text`): text clipboard. Writing then pasting is the
  reliable way to enter long text into Electron/web inputs.
