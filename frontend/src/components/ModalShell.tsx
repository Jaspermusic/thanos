import { useEffect, useRef, type ReactNode } from "react";

/**
 * The shared shell every modal in Thanos sits in.
 *
 * Before this existed each modal hand-rolled its own overlay, which meant
 * none of them announced themselves to assistive tech, none closed on
 * Escape (the single most-reached-for way out of a dialog), and focus
 * stayed behind on the page underneath - so tabbing wandered through the
 * calendar behind the dialog instead of through the dialog itself.
 *
 * Deliberately small: an overlay that closes on backdrop click, Escape to
 * dismiss, focus moved in on mount and handed back to whatever was focused
 * before on unmount, and Tab kept inside while it is open.
 *
 * Every instance listens on `document`, so if two are ever open at once
 * both would react to the same keystroke - one Escape would close both,
 * and the two Tab traps would fight over focus. `stopPropagation` does not
 * prevent that, because it does not stop other listeners on the *same*
 * node. No screen currently stacks modals (they are rendered as mutually
 * exclusive siblings behind a click-blocking overlay), so this is not a
 * live bug - but that is an accident of the current layout rather than
 * anything enforced. The stack below makes it structural: only the
 * top-most modal ever handles a key.
 */
const modalStack: symbol[] = [];
export default function ModalShell({
  children,
  onClose,
  labelledBy,
  label,
  panelClassName = "thanos-card w-full max-w-md p-6",
}: {
  children: ReactNode;
  onClose: () => void;
  labelledBy?: string;
  label?: string;
  panelClassName?: string;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    const previouslyFocused = document.activeElement as HTMLElement | null;
    const id = Symbol("modal");
    modalStack.push(id);

    function focusable(): HTMLElement[] {
      if (!panelRef.current) return [];
      return Array.from(
        panelRef.current.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])'
        )
      ).filter((el) => el.offsetParent !== null);
    }

    // Move focus into the dialog, but prefer a real field over the close
    // button so keyboard users land where they can start typing.
    const first = focusable();
    (first.find((el) => el.tagName === "INPUT" || el.tagName === "TEXTAREA") ?? first[0] ?? panelRef.current)?.focus();

    function onKeyDown(event: KeyboardEvent) {
      // Only the top-most modal responds; anything underneath ignores the
      // key entirely rather than closing alongside it.
      if (modalStack[modalStack.length - 1] !== id) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab") return;

      const items = focusable();
      if (items.length === 0) return;
      const firstItem = items[0];
      const lastItem = items[items.length - 1];
      const active = document.activeElement as HTMLElement | null;

      if (event.shiftKey && (active === firstItem || !panelRef.current?.contains(active))) {
        event.preventDefault();
        lastItem.focus();
      } else if (!event.shiftKey && active === lastItem) {
        event.preventDefault();
        firstItem.focus();
      }
    }

    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("keydown", onKeyDown, true);
      const index = modalStack.lastIndexOf(id);
      if (index !== -1) modalStack.splice(index, 1);
      // Returning focus matters as much as taking it: without this the
      // page loses its focus position entirely when a dialog closes.
      previouslyFocused?.focus?.();
    };
  }, []);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        aria-label={labelledBy ? undefined : label}
        tabIndex={-1}
        className={panelClassName}
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </div>
    </div>
  );
}
