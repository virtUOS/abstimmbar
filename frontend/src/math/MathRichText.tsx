import type { RefObject } from "react";
import { RichText } from "@basicbar/ui";
import { useMath } from "./useMath";

/**
 * `RichText` (sanitised HTML, opaque to React) with typeset formulas.
 * `onRendered` fires after typesetting, e.g. to re-fit the text to its box.
 */
export default function MathRichText({
  html,
  className,
  onRendered,
}: {
  html: string;
  className?: string;
  onRendered?: () => void;
}) {
  const ref = useMath<HTMLDivElement>([html], onRendered);
  return (
    <div ref={ref as RefObject<HTMLDivElement>}>
      <RichText html={html} className={className} />
    </div>
  );
}
