Read the user's desktop through the built-in computer-use runtime.

Actions
- `window` (default): the accessibility tree of one window, plus a screenshot. This is the
  primary way to see what an app shows. Give `app` (name or bundle id), or `pid` + `window_id`.
  If the app has several windows you get the candidate list back — pick one by `window_id`.
- `desktop`: the whole screen (needs Screen Recording).
- `apps`: running and installed apps with pids.
- `windows`: window list for an app (or every window) — use it to find `window_id`.
- `status`: macOS Accessibility / Screen Recording status for OpenKimo itself.

Notes
- Screenshots are JPEG-capped at 768px on the long edge by default and are omitted when the
  current model has no image input.
- On a large window the tree is truncated; pass `query` to keep only the rows you care about,
  or `max_elements` to cap the row count.
- `since=<snapshot_id>` returns only what changed since that read — cheap for repeated polls.
- Prefer reading the tree over pixel coordinates: elements carry `role`/`name` that
  `ComputerAct` can address directly.
- Never guess window ids: `action="windows"` first, or let `window` resolve them for you.
- Every screenshot is tagged `[frame #N]`. If the frame is byte-identical to the previous
  read of the same target you get `identical to #N` and no image — reuse what you already
  saw instead of re-deciding on the same picture.
- Windows owned by OpenKimo itself are hidden from `windows` and never auto-resolved: do not
  try to drive the app's own UI.
- Password / secure-text rows are never returned.
