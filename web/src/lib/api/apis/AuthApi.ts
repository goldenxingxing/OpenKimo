import { getAuthHeader } from "../../auth";
import { getApiBaseUrl } from "../../../hooks/utils";

export interface UserInfo {
  user_id: string;
  username: string;
  role: string;
  /** "local" = no-login local owner (hide sign-out); "password" = real session. */
  auth_mode?: string;
}

function apiUrl(path: string): string {
  return `${getApiBaseUrl()}${path}`;
}

export async function login(username: string, password: string): Promise<UserInfo> {
  let resp: Response;
  try {
    resp = await fetch(apiUrl("/api/auth/login"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...getAuthHeader(),
      },
      credentials: "include",
      body: JSON.stringify({ username, password }),
    });
  } catch {
    // fetch rejects with a raw browser TypeError ("Failed to fetch"); show a
    // message that tells the user what to do instead.
    throw new Error("Cannot reach the server. Check your connection and try again.");
  }

  if (!resp.ok) {
    let message = "Login failed";
    try {
      const data = await resp.json();
      if (typeof data.detail === "string") {
        message = data.detail;
      } else if (typeof data.msg === "string") {
        message = data.msg;
      }
    } catch {
      // ignore JSON parse errors
    }
    throw new Error(message);
  }

  try {
    return (await resp.json()) as UserInfo;
  } catch {
    // A 2xx with an empty or non-JSON body (a proxy or captive portal): the
    // parser message says nothing useful, so name the real problem.
    throw new Error("The server sent an unexpected response. Try again.");
  }
}

export async function logout(): Promise<void> {
  const resp = await fetch(apiUrl("/api/auth/logout"), {
    method: "POST",
    headers: {
      ...getAuthHeader(),
    },
    credentials: "include",
  });
  if (!resp.ok) {
    throw new Error(`Logout failed (${resp.status})`);
  }
}

export async function getMe(): Promise<UserInfo | null> {
  const resp = await fetch(apiUrl("/api/auth/me"), {
    method: "GET",
    headers: {
      ...getAuthHeader(),
    },
    credentials: "include",
  });

  // null means "not logged in" — and only that. Everything else is "cannot
  // tell", which has to be an error: useAuth treats null as a definitive
  // answer and clears the session, so a 502 from a restarting backend logged
  // the user out and wiped their cached user, which its own catch block was
  // written to prevent. The backend answers unauthenticated callers with 401;
  // a 404 means the route is missing (version skew, proxy misrouting), which
  // is "cannot tell", not "signed out".
  if (resp.status === 401) {
    return null;
  }

  if (!resp.ok) {
    throw new Error(`Could not verify the session: HTTP ${resp.status}`);
  }

  return resp.json() as Promise<UserInfo>;
}
