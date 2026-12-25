import { type ComponentType, type ReactElement, lazy, useMemo } from "react";
import type { DiffProps } from "./index";
import type { Hunk as HunkType, SkipBlock } from "./utils";

type DiffModule = typeof import("./index");
type HunkProps = { hunk: HunkType | SkipBlock };

let diffModulePromise: Promise<DiffModule> | null = null;

const loadDiffModule = async (): Promise<DiffModule> => {
  if (!diffModulePromise) {
    diffModulePromise = import("./index").catch((error: unknown) => {
      diffModulePromise = null;
      throw error;
    });
  }
  return diffModulePromise;
};

// React.lazy caches a rejected loader forever, so a module-level singleton
// keeps failing after a transient chunk load error even when the host error
// boundary resets. These wrappers build the lazy component per mount instead,
// so a retry performs a fresh import. A stale chunk hash (404 after a deploy)
// still needs a full page reload; this only rescues transient network errors.
function createLazyComponent<TProps>(
  select: (module: DiffModule) => ComponentType<TProps>,
): ComponentType<TProps> {
  return lazy(async () => {
    const module = await loadDiffModule();
    return { default: select(module) };
  });
}

export function LazyDiff(props: DiffProps): ReactElement {
  const Diff = useMemo(
    () => createLazyComponent<DiffProps>((module) => module.Diff),
    [],
  );
  return <Diff {...props} />;
}

export function LazyHunk(props: HunkProps): ReactElement {
  const Hunk = useMemo(
    () => createLazyComponent<HunkProps>((module) => module.Hunk),
    [],
  );
  return <Hunk {...props} />;
}
