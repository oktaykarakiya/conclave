// App-wide feedback: a dialog shell with modal behaviour, a confirmation for actions that cannot
// be undone (`confirm` resolves to the operator's answer), and a toast channel for the outcome of
// actions that have no place of their own to show it (an error is never swallowed).

import type React from "react";
import {
  createContext,
  useCallback,
  useContext,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";

import { readableError } from "../modelProviders";
import { Button } from "../ui";
import { useModal } from "../useModal";

/** The text of an error as the operator should read it: the server's words, no "Error:". */
export function errorText(e: unknown): string {
  return readableError(e instanceof Error ? e.message : String(e));
}

/**
 * A modal dialog: role, label, Escape (unless *locked*), Tab kept inside, focus to the element
 * marked `data-autofocus` and back to the opener on close. A click on the backdrop closes it
 * only when *dismissable* (never where typed input would be lost).
 */
export function Dialog({
  title,
  description,
  onClose,
  locked = false,
  dismissable = true,
  size = "md",
  role = "dialog",
  children,
}: {
  title: React.ReactNode;
  description?: React.ReactNode;
  onClose: () => void;
  locked?: boolean;
  dismissable?: boolean;
  size?: "sm" | "md" | "lg";
  role?: "dialog" | "alertdialog";
  children?: React.ReactNode;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const uid = useId();
  useModal(ref, onClose, locked);
  const width = size === "sm" ? "max-w-sm" : size === "lg" ? "max-w-2xl" : "max-w-md";
  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/60 p-4 backdrop-blur-xs"
      onClick={() => {
        if (dismissable && !locked) onClose();
      }}
    >
      <div
        ref={ref}
        role={role}
        aria-modal="true"
        aria-labelledby={`${uid}-title`}
        aria-describedby={description ? `${uid}-body` : undefined}
        className={`max-h-[calc(100dvh-2rem)] w-full ${width} overflow-y-auto rounded-xl border border-zinc-800 bg-zinc-900 p-5 shadow-2xl`}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 id={`${uid}-title`} className="text-sm font-semibold text-zinc-100">
          {title}
        </h2>
        {description && (
          <div id={`${uid}-body`} className="mt-2 space-y-2 text-xs text-zinc-300">
            {description}
          </div>
        )}
        {children}
      </div>
    </div>
  );
}

/** A modal panel from the right edge: the same behaviour as `Dialog`, labelled by the element
 * with id *labelledBy*; a click on the backdrop closes it. */
export function Drawer({
  labelledBy,
  onClose,
  children,
}: {
  labelledBy: string;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const ref = useRef<HTMLElement | null>(null);
  useModal(ref, onClose);
  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-xs" onClick={onClose}>
      <aside
        ref={ref}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        className="flex h-full w-full max-w-3xl flex-col border-l border-zinc-800 bg-zinc-950 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </aside>
    </div>
  );
}

export type ConfirmOptions = {
  title: string;
  body?: React.ReactNode;
  confirmLabel: string;
  /** "danger" for what cannot be undone (focus starts on Cancel), else "primary". */
  tone?: "danger" | "primary";
  cancelLabel?: string;
};

type Toast = { id: number; tone: "error" | "success"; text: string };

type Feedback = {
  confirm: (options: ConfirmOptions) => Promise<boolean>;
  toast: (tone: Toast["tone"], text: string) => void;
};

const FeedbackContext = createContext<Feedback | null>(null);

const TOAST_SECONDS = 5;
const TOASTS_SHOWN = 4;

export function FeedbackProvider({ children }: { children: React.ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [asking, setAsking] = useState<(ConfirmOptions & { answer: (ok: boolean) => void }) | null>(
    null,
  );
  const nextId = useRef(1);

  const dismiss = useCallback((id: number) => {
    setToasts((list) => list.filter((t) => t.id !== id));
  }, []);

  const toast = useCallback(
    (tone: Toast["tone"], text: string) => {
      const id = nextId.current++;
      setToasts((list) => [...list.slice(-(TOASTS_SHOWN - 1)), { id, tone, text }]);
      // An error stays until it is dismissed: it may need reading twice.
      if (tone === "success") setTimeout(() => dismiss(id), TOAST_SECONDS * 1000);
    },
    [dismiss],
  );

  const confirm = useCallback(
    (options: ConfirmOptions) =>
      new Promise<boolean>((resolve) => {
        setAsking({
          ...options,
          answer: (ok) => {
            setAsking(null);
            resolve(ok);
          },
        });
      }),
    [],
  );

  const value = useMemo(() => ({ confirm, toast }), [confirm, toast]);

  return (
    <FeedbackContext.Provider value={value}>
      {children}
      {asking && (
        <Dialog
          role="alertdialog"
          size="sm"
          title={asking.title}
          description={asking.body}
          onClose={() => asking.answer(false)}
        >
          <div className="mt-4 flex flex-wrap justify-end gap-2">
            <Button
              variant="ghost"
              data-autofocus={asking.tone === "danger" ? true : undefined}
              onClick={() => asking.answer(false)}
            >
              {asking.cancelLabel ?? "Cancel"}
            </Button>
            <Button
              variant={asking.tone === "danger" ? "danger" : "primary"}
              data-autofocus={asking.tone === "danger" ? undefined : true}
              onClick={() => asking.answer(true)}
            >
              {asking.confirmLabel}
            </Button>
          </div>
        </Dialog>
      )}
      <div
        aria-live="polite"
        className="pointer-events-none fixed right-4 bottom-4 z-[70] flex w-[min(24rem,calc(100vw-2rem))] flex-col gap-2"
      >
        {toasts.map((t) => (
          <div
            key={t.id}
            role={t.tone === "error" ? "alert" : "status"}
            className={`pointer-events-auto flex items-start gap-2 rounded-lg border px-3 py-2 text-xs shadow-xl ${
              t.tone === "error"
                ? "border-rose-800/80 bg-rose-950/95 text-rose-100"
                : "border-emerald-800/80 bg-emerald-950/95 text-emerald-100"
            }`}
          >
            <span className="min-w-0 flex-1 break-words">{t.text}</span>
            <button
              type="button"
              onClick={() => dismiss(t.id)}
              aria-label="Dismiss"
              className="-m-1 flex h-6 w-6 shrink-0 items-center justify-center rounded text-current opacity-80 hover:bg-white/10 hover:opacity-100"
            >
              <svg viewBox="0 0 20 20" fill="currentColor" className="h-3.5 w-3.5" aria-hidden="true">
                <path d="M6.28 5.22a.75.75 0 0 0-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 1 0 1.06 1.06L10 11.06l3.72 3.72a.75.75 0 1 0 1.06-1.06L11.06 10l3.72-3.72a.75.75 0 0 0-1.06-1.06L10 8.94 6.28 5.22Z" />
              </svg>
            </button>
          </div>
        ))}
      </div>
    </FeedbackContext.Provider>
  );
}

/** The app's `confirm` and `toast` (inside `FeedbackProvider`). */
export function useFeedback(): Feedback {
  const value = useContext(FeedbackContext);
  if (!value) throw new Error("useFeedback outside FeedbackProvider");
  return value;
}
