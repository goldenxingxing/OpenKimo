Drive a browser through the driver's CDP channel — far more reliable than clicking pixels
when the target is a web app or an Electron app (Lark, DingTalk, Chrome).

Each call binds the endpoint itself, so `target_id`/`tab_id` are optional. The driver prefers
its own isolated browser instance (`allow_launch=true`, the default); pass `pid`/`window_id` to
attach to an already-running browser window instead.

- `read`: page state (DOM snapshot + optional screenshot) — start here, like a window tree.
- `navigate` (`url`)
- `click` (`ref` from a read, or `x`/`y`)
- `type` (`ref`, `text`)
- `select` (`ref`, `value` or `label`)
- `pointer` (`pointer_action`, plus `delta_x`/`delta_y` or `x`/`y`)
- `page` (`page_action`, `css_selector`): page-level queries such as text or html

If the browser refuses with `browser_requires_setup`, the endpoint is not attached: retry with
`allow_launch=true`, or read the tree and fall back to `ComputerAct`.
