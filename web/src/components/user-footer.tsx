import type { ReactElement, ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { LogOut, ShieldCheck } from "lucide-react";
import { LanguageToggle } from "@/components/ui/language-toggle";
import { ThemeToggle } from "@/components/ui/theme-toggle";

/**
 * The sidebar footer shared by the desktop sidebar and the mobile drawer:
 * the signed-in user, the admin shortcut, sign-out, and the theme/language
 * toggles. Layout class names come from the caller because the two surfaces
 * arrange the same pieces differently, and the desktop sidebar appends its
 * collapse button as `trailingControl`.
 */
type UserFooterProps = {
  username: string;
  isAdmin: boolean;
  /** The local owner never logged in — signing out is meaningless. */
  showSignOut: boolean;
  onLogout: () => void;
  className?: string;
  userRowClassName?: string;
  controlsRowClassName?: string;
  togglesClassName?: string;
  trailingControl?: ReactNode;
};

export function UserFooter({
  username,
  isAdmin,
  showSignOut,
  onLogout,
  className,
  userRowClassName,
  controlsRowClassName,
  togglesClassName = "flex items-center gap-2",
  trailingControl,
}: UserFooterProps): ReactElement {
  const { t } = useTranslation("common");
  return (
    <div className={className}>
      {/* User info row */}
      <div className={userRowClassName}>
        <span
          className="truncate text-xs text-muted-foreground flex-1 min-w-0"
          title={username}
        >
          {username}
        </span>
        {isAdmin && (
          <a
            href="/admin"
            title={t("user.adminPanel")}
            className="inline-flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/50 hover:text-foreground shrink-0"
          >
            <ShieldCheck className="size-3.5" />
          </a>
        )}
        {showSignOut && (
          <button
            type="button"
            title={t("user.signOut")}
            aria-label={t("user.signOut")}
            className="inline-flex h-6 w-6 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary/50 hover:text-foreground shrink-0"
            onClick={onLogout}
          >
            <LogOut className="size-3.5" />
          </button>
        )}
      </div>
      {/* Theme toggle + language toggle (+ trailing control on desktop) */}
      <div className={controlsRowClassName}>
        <div className={togglesClassName}>
          <ThemeToggle />
          <LanguageToggle />
        </div>
        {trailingControl}
      </div>
    </div>
  );
}
