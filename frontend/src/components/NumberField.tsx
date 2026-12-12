// A whole-number setting: the field keeps what is typed (never clamped or snapped back under the
// cursor), passes each valid value on as it is typed, and says what it accepts when it is left
// with one it does not.

import { useEffect, useId, useState } from "react";

import { input } from "../ui";

function rangeText(min?: number, max?: number): string {
  if (min !== undefined && max !== undefined) return `A whole number from ${min} to ${max}.`;
  if (min !== undefined) return `A whole number of at least ${min}.`;
  if (max !== undefined) return `A whole number of at most ${max}.`;
  return "A whole number.";
}

export function NumberField({
  value,
  onChange,
  min,
  max,
  id,
  describedBy,
}: {
  value: number;
  onChange: (next: number) => void;
  min?: number;
  max?: number;
  id?: string;
  /** The id of the field's hint, read with it. */
  describedBy?: string;
}) {
  const errorId = useId();
  const [text, setText] = useState(String(value));
  const [error, setError] = useState<string | null>(null);

  // A value set elsewhere (a reload, Discard) replaces what the field shows.
  useEffect(() => {
    setText((cur) => (Number(cur) === value && cur.trim() !== "" ? cur : String(value)));
    setError(null);
  }, [value]);

  function valid(raw: string): number | null {
    const trimmed = raw.trim();
    if (!/^-?\d+$/.test(trimmed)) return null;
    const n = Number(trimmed);
    if ((min !== undefined && n < min) || (max !== undefined && n > max)) return null;
    return n;
  }

  return (
    <>
      <input
        id={id}
        type="number"
        inputMode="numeric"
        step={1}
        min={min}
        max={max}
        className={input}
        value={text}
        aria-invalid={error ? true : undefined}
        aria-describedby={[error ? errorId : null, describedBy].filter(Boolean).join(" ") || undefined}
        onChange={(e) => {
          setText(e.target.value);
          setError(null);
          const n = valid(e.target.value);
          if (n !== null && n !== value) onChange(n);
        }}
        onBlur={() => {
          if (valid(text) === null) setError(rangeText(min, max));
        }}
      />
      {error && (
        <span id={errorId} role="alert" className="block text-[11px] text-rose-300">
          {error} The last valid value ({value}) is kept.
        </span>
      )}
    </>
  );
}
