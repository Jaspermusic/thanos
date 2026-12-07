/**
 * The small 'i' next to a heading that reveals a reference card on hover.
 *
 * Hover/focus driven with no click state on purpose: this is a thing you
 * glance at, not a dialog you open and dismiss. Keeping the explanation
 * behind the icon is what lets the pages stay uncluttered - the guidance is
 * there the first time you need it and invisible every time after.
 *
 * Extracted from page-specific help popovers that had grown identical copies
 * of this markup, so the icon and card look the same everywhere.
 */
export default function InfoBubble({
  label,
  title,
  align = "left",
  width = "w-80",
  children,
}: {
  /** Accessible name, e.g. "How secrets work". */
  label: string;
  /** Bold heading inside the card. Omit for a card that is only body text. */
  title?: string;
  /** Which edge the card hangs from - use "right" near the right of the screen. */
  align?: "left" | "right";
  /** Tailwind width class; widen only when the content genuinely needs it. */
  width?: string;
  children: React.ReactNode;
}) {
  return (
    <span className="group relative inline-flex shrink-0">
      <button
        type="button"
        aria-label={label}
        className="flex h-4 w-4 items-center justify-center rounded-full border border-thanos-border text-[10px] leading-none text-thanos-text-dim transition-colors hover:border-thanos-arc hover:text-thanos-arc"
      >
        i
      </button>

      <span
        role="tooltip"
        className={`pointer-events-none absolute top-6 z-50 hidden ${width} ${align === "right" ? "right-0" : "left-0"} rounded border border-thanos-border bg-thanos-panel-light p-3 text-xs shadow-lg group-hover:block group-focus-within:block`}
      >
        {title && <span className="mb-2 block font-semibold text-thanos-text">{title}</span>}
        {children}
      </span>
    </span>
  );
}

/** One paragraph inside an InfoBubble, with a bold lead-in. */
export function InfoLine({ term, children }: { term?: string; children: React.ReactNode }) {
  return (
    <span className="mb-1.5 block leading-relaxed text-thanos-text-dim last:mb-0">
      {term && <b className="text-thanos-text">{term}</b>}
      {term && " — "}
      {children}
    </span>
  );
}

/** Inline code sample sized for the bubble. */
export function InfoCode({ children }: { children: React.ReactNode }) {
  return <code className="text-thanos-arc">{children}</code>;
}
