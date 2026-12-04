/**
 * Decides whether a selected session that is missing from both lists should be
 * cleared. Both lists can be incomplete: the active list may be filtered by the
 * search box or hold more pages, and the archived list loads on demand and
 * paginates separately. Absence in an incomplete list proves nothing, so the
 * active and archived guards stay symmetric.
 */
export function shouldClearMissingSelection(params: {
  sessionsLoaded: boolean;
  selectedSessionId: string;
  isExternallyOpened: boolean;
  searchQuery: string;
  hasMoreSessions: boolean;
  hasMoreArchivedSessions: boolean;
  isLoadingArchived: boolean;
  existsInActive: boolean;
  existsInArchived: boolean;
}): boolean {
  if (!(params.sessionsLoaded && params.selectedSessionId)) {
    return false;
  }
  if (params.isExternallyOpened) {
    return false;
  }
  if (params.searchQuery.trim() || params.hasMoreSessions) {
    return false;
  }
  // The archived list may still be loading or holding more pages; a session
  // missing from the loaded slice can sit on a page not yet fetched.
  if (params.isLoadingArchived || params.hasMoreArchivedSessions) {
    return false;
  }
  return !(params.existsInActive || params.existsInArchived);
}
