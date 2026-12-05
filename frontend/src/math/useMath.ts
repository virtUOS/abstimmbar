import { useLayoutEffect, useRef } from "react";
import type { RefObject } from "react";
import { renderMath } from "./render";

/** Typeset formulas inside the returned ref after every change of `deps`. */
export function useMath<T extends HTMLElement>(deps: unknown[]): RefObject<T | null> {
  const ref = useRef<T>(null);
  useLayoutEffect(() => {
    void renderMath(ref.current);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  return ref;
}
