/** Presenter word cloud: every term with its count (#367) — the cloud shows
 *  only the 40 most frequent, this panel lists the whole tail, sortable by
 *  frequency or A–Z; terms outside the cloud are marked, and with moderation
 *  rights each row can be hidden from the beamer. On the presenter it is a
 *  view of the right-edge drawer (`embedded`: sort + list only); standalone
 *  (e.g. the results walkthrough) it is its own left-hand dialog. */
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { EyeOff, X } from "lucide-react";
import { wordId } from "./wordCloudViewport";

type Term = { text: string; count: number; keys?: string[] };

export default function WordCloudTermList({
  words,
  inCloud,
  onHide,
  onClose,
  embedded = false,
}: {
  words: Term[];
  /** `wordId` values of the terms currently drawn in the cloud. */
  inCloud: Set<string>;
  onHide?: (keys: string[]) => void;
  onClose?: () => void;
  /** Inside the presenter's drawer: no dialog frame, focus or Esc handling. */
  embedded?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const [sort, setSort] = useState<"count" | "az">("count");
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const sorted = useMemo(() => {
    const list = [...words];
    const az = (a: Term, b: Term) => a.text.localeCompare(b.text, i18n.language, { sensitivity: "base" });
    return sort === "az" ? list.sort(az) : list.sort((a, b) => b.count - a.count || az(a, b));
  }, [words, sort, i18n.language]);

  // Focus the × on open. On close, give focus back only to an opener inside a
  // word-cloud drawer: a toolbar button keeping focus would turn the next
  // clicker Enter into "re-open the list" plus "advance the presentation".
  useEffect(() => {
    if (embedded) return;
    const before = document.activeElement as HTMLElement | null;
    closeRef.current?.focus({ preventScroll: true });
    return () => {
      if (before && before.isConnected && before.closest("[data-wc-drawer]")) before.focus({ preventScroll: true });
    };
  }, [embedded]);

  // Esc closes the list only: capture phase on window runs before the
  // presenter's own listener (Esc = leave the presentation) and stops it.
  useEffect(() => {
    if (embedded) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // The help overlay, opened over the list, takes the first Esc.
      if (document.querySelector("[data-help-overlay]")) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      e.stopPropagation();
      onCloseRef.current?.();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [embedded]);

  const title = t("All terms ({{count}})", { count: words.length });
  const segment = (value: "count" | "az", label: string) => (
    <button
      type="button"
      aria-pressed={sort === value}
      onClick={() => setSort(value)}
      className={`rounded-md px-3 py-1 text-sm font-medium ${
        sort === value ? "bg-white text-slate-900 shadow-xs" : "text-slate-500 hover:text-slate-800"
      }`}
    >
      {label}
    </button>
  );

  const body = (
    <>
      <div className="border-b border-slate-100 p-3">
        <div role="group" aria-label={t("Sort terms")} className="inline-flex rounded-lg bg-slate-100 p-0.5">
          {segment("count", t("By frequency"))}
          {segment("az", t("A–Z"))}
        </div>
      </div>
      <ul className="min-h-0 flex-1 overflow-y-auto p-2">
        {sorted.map((w) => {
          const id = wordId(w);
          const shown = inCloud.has(id);
          return (
            <li
              key={id}
              data-term={w.text}
              className={`group flex items-center gap-2 rounded-md px-2 py-1 hover:bg-slate-50 ${
                shown ? "" : "text-slate-400"
              }`}
            >
              <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
                {w.text}
                {!shown && (
                  <span className="ml-2 whitespace-nowrap text-xs text-slate-400">{t("Not in the cloud")}</span>
                )}
              </span>
              <span className="shrink-0 tabular-nums text-sm text-slate-500">{w.count}</span>
              {onHide && !!w.keys?.length && (
                <button
                  type="button"
                  onClick={() => onHide(w.keys ?? [])}
                  aria-label={t("Hide {{word}}", { word: w.text })}
                  title={t("Hide {{word}}", { word: w.text })}
                  className="shrink-0 rounded-sm p-1 text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                >
                  <EyeOff className="h-4 w-4" />
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </>
  );
  if (embedded) return body;

  return (
    <div
      role="dialog"
      aria-label={title}
      // Enter/Space on a control here must not also advance the presentation.
      data-wc-drawer=""
      className="fixed inset-y-0 left-0 z-40 flex w-80 max-w-[85vw] flex-col border-r border-slate-200 bg-white text-left text-slate-800 shadow-2xl"
    >
      <div className="flex items-center justify-between border-b border-slate-100 p-3">
        <h2 className="text-base font-semibold">{title}</h2>
        <button
          ref={closeRef}
          type="button"
          onClick={onClose}
          aria-label={t("Close")}
          title={t("Close")}
          className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100 hover:text-slate-800"
        >
          <X className="h-5 w-5" />
        </button>
      </div>
      {body}
    </div>
  );
}
