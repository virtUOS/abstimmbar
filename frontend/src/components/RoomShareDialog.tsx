// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 Universität Osnabrück (virtUOS)

import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Check, Copy, Download } from "lucide-react";
import { live } from "../api";
import { Button } from "./ui";

/** #352: participant link + QR code of a room, available ahead of any run
 *  (e.g. for slides). Same shell as ConfirmDialog (backdrop, Esc, backdrop
 *  click); focus moves into the dialog, the parent restores it in onClose. */
export default function RoomShareDialog({
  code,
  onClose,
}: {
  code: string;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const titleId = useId();
  const url = live.participantUrl(code);
  // "host/p/" shown before the highlighted code (no scheme, no trailing slash).
  const linkPrefix = url.replace(/^https?:\/\//, "").replace(/\/$/, "").slice(0, -code.length);
  const panelRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const timerRef = useRef<number | undefined>(undefined);
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  // Latest onClose without re-running the mount effect (which would move
  // focus again) when the parent passes a fresh callback.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  // Esc closes; focus goes into the dialog. Returning focus is the parent's
  // job (via onClose): Safari does not focus a clicked button, so
  // document.activeElement would be <body> here.
  useEffect(() => {
    panelRef.current?.focus();
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onCloseRef.current();
    }
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.clearTimeout(timerRef.current);
    };
  }, []);

  async function copy() {
    window.clearTimeout(timerRef.current);
    try {
      // Inside the try: navigator.clipboard is undefined in insecure contexts.
      await navigator.clipboard.writeText(url);
      setCopyState("copied");
      timerRef.current = window.setTimeout(() => setCopyState("idle"), 2000);
    } catch {
      setCopyState("failed");
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/40 p-4 sm:p-6"
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      onClick={onClose}
    >
      <div
        ref={panelRef}
        tabIndex={-1}
        className="max-h-full w-full max-w-md overflow-y-auto rounded-2xl border border-slate-200 bg-white p-5 shadow-xl outline-none dark:border-slate-700 dark:bg-slate-900"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id={titleId} className="text-lg font-semibold text-slate-900 dark:text-slate-100">
          {t("Share room")}
        </h2>

        {/* White card (also in dark mode, so the QR stays scannable): wordmark,
            QR code and the short link with the room code highlighted — reads
            like the beamer join panel. */}
        <div
          data-testid="share-card"
          className="mx-auto mt-4 w-full max-w-72 rounded-xl bg-white px-3 pb-3 pt-2 text-center ring-1 ring-slate-200 dark:ring-slate-700"
        >
          <p className="text-xl font-extrabold tracking-tight text-slate-900">
            abstimm<span className="text-brand-700">BAR</span>
          </p>
          <img
            src={live.qrUrl(code)}
            alt={t("QR code for {{url}}", { url })}
            className="mx-auto mt-1 block aspect-square w-full max-w-64"
          />
          <p className="mt-1 break-words text-sm text-slate-600">
            {linkPrefix}
            <wbr />
            <span className="font-extrabold tracking-wide text-brand-700">{code}</span>
          </p>
        </div>

        {/* Stacked on phones so the link field gets the full width. */}
        <div className="mt-4 flex flex-col gap-2 sm:flex-row">
          <input
            ref={inputRef}
            type="text"
            readOnly
            value={url}
            aria-label={t("Participant link")}
            onFocus={(event) => event.currentTarget.select()}
            className="min-w-0 flex-1 rounded-lg border border-slate-300 bg-slate-50 px-3 py-1.5 font-mono text-sm text-slate-800 dark:border-slate-700 dark:bg-slate-950 dark:text-slate-200"
          />
          <Button onClick={() => void copy()} className="inline-flex shrink-0 items-center gap-1.5 self-start sm:self-auto">
            {copyState === "copied" ? (
              <Check aria-hidden className="h-4 w-4" />
            ) : (
              <Copy aria-hidden className="h-4 w-4" />
            )}
            {copyState === "copied" ? t("Copied") : t("Copy")}
          </Button>
        </div>
        <p role="status" className="mt-1 min-h-5 text-sm text-slate-600 dark:text-slate-400">
          {copyState === "failed"
            ? t("Please copy the link manually.")
            : copyState === "copied"
              ? t("Copied")
              : ""}
        </p>

        <div className="mt-2 flex flex-wrap gap-2">
          {(["png", "svg"] as const).map((fmt) => (
            <a
              key={fmt}
              href={live.qrDownloadUrl(code, fmt)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3 py-1.5 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-600 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-900/60"
            >
              <Download aria-hidden className="h-4 w-4" />
              {fmt === "png" ? t("Download PNG") : t("Download SVG")}
            </a>
          ))}
        </div>

        <p className="mt-4 text-sm text-slate-600 dark:text-slate-400">
          {t("The link works even when no vote is running.")}
        </p>

        <div className="mt-4 flex justify-end">
          <Button variant="ghost" onClick={onClose}>
            {t("Close")}
          </Button>
        </div>
      </div>
    </div>
  );
}
