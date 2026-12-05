import type { RefObject } from "react";
import { RichText } from "@basicbar/ui";
import { useMath } from "./useMath";

/**
 * `RichText` (sanitised HTML, opaque to React) with typeset formulas.
 */
export default function MathRichText({
  html,
  className,
}: {
  html: string;
  className?: string;
}) {
  const ref = useMath<HTMLDivElement>([html]);
  return (
    <div ref={ref as RefObject<HTMLDivElement>}>
      <RichText html={html} className={className} />
    </div>
  );
}
