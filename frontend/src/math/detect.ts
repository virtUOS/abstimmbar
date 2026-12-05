// Formula detection shared with the participant page (live/templates/), where
// MATH_RE and the delimiters are mirrored by hand. Keep this file free of
// React, KaTeX and browser imports so it stays testable in plain Node.

/** Delimiters, in the order auto-render must try them. No single `$`. */
export const MATH_DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "\\[", right: "\\]", display: true },
  { left: "\\(", right: "\\)", display: false },
];

/** Same options everywhere (editor, presenter, results, participant page). */
export const KATEX_OPTIONS = {
  throwOnError: false,
  trust: false,
  strict: "ignore",
};

/**
 * A complete, non-empty pair: $$...$$, \[...\] or \(...\). `[\s\S]` lets
 * display math span lines. Single `$` never matches ("5 $ und 10 $").
 */
export const MATH_RE = /\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)/;

export function hasMath(text: string | null | undefined): boolean {
  return !!text && MATH_RE.test(text);
}
