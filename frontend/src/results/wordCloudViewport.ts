/** Pure viewport math for the presenter word cloud (#368): the words keep
 * their layout coordinates (centred on 0,0) inside a "world" that is drawn as
 * `translate(x px, y px) scale(s)` with origin 0 0. Same feel as the mind
 * map's zoom (MindMap.tsx), copied rather than shared — that file stays
 * untouched on the maintenance line. */

export type View = { s: number; x: number; y: number };

export const MIN_ZOOM = 0.3;
export const MAX_ZOOM = 4;
export const ZOOM_STEP = 1.25;

type Bounds = { minX: number; maxX: number; minY: number; maxY: number };

/** Bounding box of the laid-out words, with the same size estimates the
 * layout uses (bold glyphs ~0.6 em wide, line box 1.15 em). */
export function cloudBounds(words: { text: string; size: number; x: number; y: number }[]): Bounds {
  if (words.length === 0) return { minX: 0, maxX: 0, minY: 0, maxY: 0 };
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const w of words) {
    const halfW = (w.text.length * w.size * 0.6) / 2;
    const halfH = (w.size * 1.15) / 2;
    minX = Math.min(minX, w.x - halfW);
    maxX = Math.max(maxX, w.x + halfW);
    minY = Math.min(minY, w.y - halfH);
    maxY = Math.max(maxY, w.y + halfH);
  }
  return { minX, maxX, minY, maxY };
}

/** Scale (never above `maxScale`) and offset that centre the bounds in a
 * vw × vh box with `pad` px clear on every side. */
export function fitView(b: Bounds, vw: number, vh: number, pad = 16, maxScale = 1): View {
  const bw = Math.max(1, b.maxX - b.minX);
  const bh = Math.max(1, b.maxY - b.minY);
  const s = Math.max(
    0.01,
    Math.min(maxScale, (vw - 2 * pad) / bw, (vh - 2 * pad) / bh),
  );
  return {
    s,
    x: vw / 2 - s * ((b.minX + b.maxX) / 2),
    y: vh / 2 - s * ((b.minY + b.maxY) / 2),
  };
}

/** Zoom by `factor` (clamped to [MIN_ZOOM, MAX_ZOOM]) keeping the point
 * (px, py) — in viewport pixels — fixed under the cursor. */
export function zoomAround(v: View, factor: number, px: number, py: number): View {
  const s = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, v.s * factor));
  return { s, x: px - ((px - v.x) * s) / v.s, y: py - ((py - v.y) * s) / v.s };
}

/** True while the presenter types in a text field (drawer inputs, the AI
 *  grouping textarea, …): beamer shortcuts must not fire then. Shared by the
 *  presenter's key handler and the word-cloud zoom keys. */
const TEXT_INPUT_TYPES = new Set(["text", "search", "email", "url", "number", "password", "tel"]);
export function isTextField(target: EventTarget | null): target is HTMLElement {
  const el = target as HTMLElement | null;
  if (!el || typeof el.tagName !== "string") return false;
  if (el.tagName === "INPUT") {
    // `.type` reports "text" for a missing/unknown type attribute.
    return TEXT_INPUT_TYPES.has((el as HTMLInputElement).type);
  }
  return el.tagName === "TEXTAREA" || el.tagName === "SELECT" || el.isContentEditable;
}

/** Stable id of a word-cloud term: its moderation keys, else its text. */
export const wordId = (w: { text: string; keys?: string[] }) =>
  w.keys?.length ? w.keys.join("|") : w.text;
