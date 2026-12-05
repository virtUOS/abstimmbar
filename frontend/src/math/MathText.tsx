import { createElement } from "react";
import { useMath } from "./useMath";

const ESCAPES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ESCAPES[c]);
}

/**
 * Plain authored text (e.g. an option label) with typeset formulas. The text
 * is injected escaped, so React treats the content as opaque and KaTeX may
 * safely replace its text nodes. Never use for participant-generated text.
 */
export default function MathText({
  text,
  as = "span",
  className,
}: {
  text: string;
  as?: "span" | "div";
  className?: string;
}) {
  const ref = useMath<HTMLElement>([text]);
  return createElement(as, {
    ref,
    className,
    dangerouslySetInnerHTML: { __html: escapeHtml(text) },
  });
}
