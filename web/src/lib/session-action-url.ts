/**
 * The `?action=…` URL contract for opening a session-creation flow in a new
 * browser tab. Producers (the chat empty state, the sessions sidebar) build
 * the link; App consumes the parameters on load and strips them from the
 * address bar. Sharing the constants makes a rename or typo a compile error
 * instead of a silently dead link.
 */

/** Query parameter carrying the requested action. */
export const SESSION_ACTION_PARAM = "action";
/** Open the create-session dialog. */
export const SESSION_ACTION_CREATE = "create";
/** Create a session directly in the work directory given by the workDir param. */
export const SESSION_ACTION_CREATE_IN_DIR = "create-in-dir";
/** Query parameter carrying the target work directory for create-in-dir. */
export const SESSION_WORK_DIR_PARAM = "workDir";
