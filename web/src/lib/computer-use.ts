/**
 * Identity of the computer-use session.
 *
 * The entry creates one session with the `computer` agent spec and shows it as
 * its own row; every other list treats it as "not a normal chat". Both rules key
 * on the same identity, so the constant lives here rather than in `App.tsx`:
 * duplicating the literal in another module means renaming the agent spec
 * silently hides those affordances instead of failing.
 */
export const COMPUTER_AGENT = "computer";

/**
 * True for sessions opened from the computer-use entry.
 *
 * The agent spec is the identity: a normal chat session that happens to live in
 * the same workspace must stay in the ordinary list.
 */
export function isComputerUseSession(session: { agentName?: string | null }): boolean {
  return session.agentName === COMPUTER_AGENT;
}
