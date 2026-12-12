// The app's icons: one stroke style, drawn the same on every platform (glyphs and emoji are not).
// Each is decorative (aria-hidden): the control it sits in carries the name.

import type { ReactNode } from "react";

function Icon({ size = 14, className = "", children }: {
  size?: number;
  className?: string;
  children: ReactNode;
}) {
  return (
    <svg
      aria-hidden="true"
      focusable="false"
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={`inline-block shrink-0 ${className}`}
    >
      {children}
    </svg>
  );
}

type IconProps = { size?: number; className?: string };

export const CloseIcon = (p: IconProps) => (
  <Icon {...p}>
    <path d="M4 4l8 8M12 4l-8 8" />
  </Icon>
);

export const CheckIcon = (p: IconProps) => (
  <Icon {...p}>
    <path d="M3.5 8.5l3 3 6-7" />
  </Icon>
);

/** A disclosure: points right when closed, down when open. */
export const ChevronIcon = ({ open, ...p }: IconProps & { open: boolean }) => (
  <Icon {...p} className={`transition-transform ${open ? "rotate-90" : ""} ${p.className ?? ""}`}>
    <path d="M6 4l4 4-4 4" />
  </Icon>
);

export const PauseIcon = (p: IconProps) => (
  <Icon {...p}>
    <path d="M6 4v8M10 4v8" />
  </Icon>
);

/** A person: a step or connector a human approves. */
export const PersonIcon = (p: IconProps) => (
  <Icon {...p}>
    <circle cx="8" cy="5.5" r="2.5" />
    <path d="M3 13.5c.8-2.4 2.8-3.5 5-3.5s4.2 1.1 5 3.5" />
  </Icon>
);

/** Conclave's mark. */
export const LogoIcon = (p: IconProps) => (
  <Icon {...p}>
    <path d="M8 1.75L14.25 8 8 14.25 1.75 8z" />
    <path d="M8 5.5L10.5 8 8 10.5 5.5 8z" fill="currentColor" stroke="none" />
  </Icon>
);
