Act on the user's desktop: run a batch of UI actions in one call and read the result back.

Use `steps` for a fixed sequence, `script` when the flow needs logic between actions
(a loop over rows, a branch on what the app shows).

Each step is `{tool, args}`:
- tools: `click`, `double_click`, `right_click`, `set_value`, `type_text`, `press_key`,
  `hotkey`, `scroll`, `drag`, `move_cursor`
- `args` accepts the same fields as a direct call, and may name the target with
  `role` + `name` (optionally `nth`, `app`, `window`) instead of `pid`/`window_id`/`element_token`
- add `expect: [{text|value|name|role|gone|enabled|selected|app|window, timeout_ms?}]` (max 4)
  to assert the effect — the batch stops at the first failed check
- add `wait_for` to wait for something before the step runs

Disciplines
1. One call = one batch. Do not split an observation and its action across calls and do not
   carry an `element_token` over from an earlier call: tokens are invalidated as soon as the
   window is read again. Name the element by `role` + `name` (this survives re-reads) or let the
   batch observe and act together.
2. Always assert with `expect` and keep `observe=true` so you see the result in the same turn.
   A batch that reports `effect not verified` still needs the observation to be read.
3. Keep `delivery_mode="background"` unless the app ignores background input (Electron,
   LibreOffice, some canvas apps) — then set `foreground_fallback=true` or switch the batch to
   `foreground`, which activates the window and may move the user's pointer. These two
   options apply to `steps` only: `script` runs without them.
4. Text input: `type_text` for typing, `set_value` for text fields that support it (more
   reliable), `hotkey` for shortcuts. Paste long text with `ComputerApp(action="clipboard_write")`
   plus a paste hotkey when typing is slow or lossy.
5. If a target is missing from the tree, `ComputerObserve(action="window", query=...)` first;
   fall back to pixel `x`/`y` only for canvas / WebGL / custom-drawn surfaces.

`script` runs a JavaScript body with the driver's tools (loops, conditions, reads between
actions). It returns only its result; default timeout 30 s.

Speed
- A known window plus a simple command (`scroll`, `press_key`, `hotkey`, undo / back /
  reload) needs no prior observe: one batch with the target window and an `expect` is
  enough. Observe first only when you do not know which element to hit.
- Prefer one batch over several calls: each call is a model round trip, which costs far more
  than the actions inside it.
- Re-reads are cheap when nothing moved: an identical frame comes back as text
  (`identical to #N`) with no image, and `since=<snapshot>` returns only what changed.
