import { hasMath, KATEX_OPTIONS, MATH_DELIMITERS } from "./detect";

type RenderFn = (el: HTMLElement, options: Record<string, unknown>) => void;

let loader: Promise<RenderFn> | null = null;

// KaTeX (JS + CSS + fonts) is fetched once, and only when a formula is present.
function load(): Promise<RenderFn> {
  if (!loader) {
    loader = Promise.all([
      import("katex/contrib/auto-render"),
      import("katex/dist/katex.min.css"),
    ]).then(([m]) => m.default as unknown as RenderFn);
    loader.catch(() => {
      loader = null; // allow a retry after a failed chunk load
    });
  }
  return loader;
}

const IGNORED_TAGS = ["script", "noscript", "style", "textarea", "pre", "code", "option", "input"];

/** Typeset formulas in `el`. No-op (and no KaTeX download) without formulas. */
export async function renderMath(el: HTMLElement | null): Promise<void> {
  if (!el || !hasMath(el.textContent)) return;
  try {
    const render = await load();
    if (!el.isConnected) return;
    render(el, {
      delimiters: MATH_DELIMITERS,
      ...KATEX_OPTIONS,
      ignoredTags: IGNORED_TAGS,
    });
  } catch {
    // Leave the plain source visible if KaTeX could not be loaded.
  }
}
