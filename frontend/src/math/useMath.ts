import { useLayoutEffect, useRef } from "react";
import type { RefObject } from "react";
import { renderMath } from "./render";

/**
 * Typeset formulas inside the returned ref after every change of `deps`.
 * `onRendered` runs after typesetting (e.g. to re-fit text to its box).
 */
export function useMath<T extends HTMLElement>(
  deps: unknown[],
  onRendered?: () => void,
): RefObject<T | null> {
  const ref = useRef<T>(null);
  const cb = useRef(onRendered);
  cb.current = onRendered;
  useLayoutEffect(() => {
    let cancelled = false;
    void renderMath(ref.current).then(() => {
      if (!cancelled) cb.current?.();
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return ref;
}
