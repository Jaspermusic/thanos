/**
 * Plain-text editing helpers for the Notes textarea.
 *
 * Every helper is a pure function returning a `TextEdit` - a described
 * replacement over a range - rather than mutating anything. The actual apply
 * step (`applyTextEdit`) deliberately goes through `execCommand("insertText")`
 * so the browser's *native* undo stack keeps working: if we assigned
 * `textarea.value` directly, Ctrl+Z would no longer undo anything the
 * shortcuts did, which is worse than not having the shortcuts at all.
 */

export interface TextEdit {
  /** Start of the region being replaced. */
  rangeStart: number;
  /** End of the region being replaced. */
  rangeEnd: number;
  /** Replacement text ("" means delete the region). */
  text: string;
  /** Where the caret/selection should land afterwards. */
  selectionStart: number;
  selectionEnd: number;
}

export const INDENT = "  ";
export const BULLET = "• ";

const BULLET_RE = /^(\s*)• (.*)$/;
const NUMBER_RE = /^(\s*)(\d+)\. (.*)$/;
const CHECKBOX_RE = /^(\s*)\[([ xX])\] (.*)$/;

interface ParsedLine {
  indent: string;
  kind: "bullet" | "number" | "checkbox" | "none";
  /** Ordinal for numbered lines, checked-state for checkboxes. */
  number: number;
  checked: boolean;
  body: string;
}

function parseLine(line: string): ParsedLine {
  const bullet = BULLET_RE.exec(line);
  if (bullet) return { indent: bullet[1], kind: "bullet", number: 0, checked: false, body: bullet[2] };

  const checkbox = CHECKBOX_RE.exec(line);
  if (checkbox) {
    return {
      indent: checkbox[1],
      kind: "checkbox",
      number: 0,
      checked: checkbox[2].toLowerCase() === "x",
      body: checkbox[3],
    };
  }

  const numbered = NUMBER_RE.exec(line);
  if (numbered) {
    return { indent: numbered[1], kind: "number", number: Number(numbered[2]), checked: false, body: numbered[3] };
  }

  const indent = /^\s*/.exec(line)?.[0] ?? "";
  return { indent, kind: "none", number: 0, checked: false, body: line.slice(indent.length) };
}

/** Expand a selection outwards to cover whole lines. */
function lineRange(value: string, start: number, end: number): { from: number; to: number } {
  const from = value.lastIndexOf("\n", start - 1) + 1;
  // A selection that ends exactly at a line start shouldn't drag in the line
  // below it - that would make shift-selecting downwards feel off by one.
  const effectiveEnd = end > start && value[end - 1] === "\n" ? end - 1 : end;
  let to = value.indexOf("\n", effectiveEnd);
  if (to === -1) to = value.length;
  return { from, to };
}

function replaceLines(
  value: string,
  start: number,
  end: number,
  transform: (lines: string[]) => string[]
): TextEdit {
  const { from, to } = lineRange(value, start, end);
  const lines = value.slice(from, to).split("\n");
  const text = transform(lines).join("\n");
  return { rangeStart: from, rangeEnd: to, text, selectionStart: from, selectionEnd: from + text.length };
}

export function indentSelection(value: string, start: number, end: number): TextEdit {
  if (start === end) {
    // No selection: a plain Tab just inserts an indent at the caret, which is
    // what people expect from a notepad.
    return {
      rangeStart: start,
      rangeEnd: end,
      text: INDENT,
      selectionStart: start + INDENT.length,
      selectionEnd: start + INDENT.length,
    };
  }
  return replaceLines(value, start, end, (lines) => lines.map((line) => (line ? INDENT + line : line)));
}

export function outdentSelection(value: string, start: number, end: number): TextEdit {
  return replaceLines(value, start, end, (lines) =>
    lines.map((line) => {
      if (line.startsWith(INDENT)) return line.slice(INDENT.length);
      if (line.startsWith("\t") || line.startsWith(" ")) return line.slice(1);
      return line;
    })
  );
}

function toggleMarker(
  value: string,
  start: number,
  end: number,
  kind: "bullet" | "number" | "checkbox"
): TextEdit {
  return replaceLines(value, start, end, (lines) => {
    const meaningful = lines.filter((line) => line.trim().length > 0);
    const parsed = (meaningful.length > 0 ? meaningful : lines).map(parseLine);
    // Toggling off only when *every* line already carries this marker keeps
    // mixed selections predictable: the first press normalises them all.
    const allMarked = parsed.length > 0 && parsed.every((p) => p.kind === kind);

    let ordinal = 0;
    return lines.map((line) => {
      const p = parseLine(line);
      if (!line.trim()) return line;
      if (allMarked) return p.indent + p.body;
      switch (kind) {
        case "bullet":
          return `${p.indent}${BULLET}${p.body}`;
        case "checkbox":
          return `${p.indent}[${p.checked ? "x" : " "}] ${p.body}`;
        case "number":
          ordinal += 1;
          return `${p.indent}${ordinal}. ${p.body}`;
      }
    });
  });
}

export function toggleBullet(value: string, start: number, end: number): TextEdit {
  return toggleMarker(value, start, end, "bullet");
}

export function toggleNumbered(value: string, start: number, end: number): TextEdit {
  return toggleMarker(value, start, end, "number");
}

export function toggleCheckbox(value: string, start: number, end: number): TextEdit {
  return toggleMarker(value, start, end, "checkbox");
}

/** Tick / untick the checkbox on the caret's line, leaving everything else alone. */
export function toggleChecked(value: string, start: number, end: number): TextEdit | null {
  const { from, to } = lineRange(value, start, end);
  const lines = value.slice(from, to).split("\n");
  if (!lines.some((line) => CHECKBOX_RE.test(line))) return null;

  const anyUnchecked = lines.some((line) => {
    const m = CHECKBOX_RE.exec(line);
    return m ? m[2].toLowerCase() !== "x" : false;
  });
  const text = lines
    .map((line) => {
      const m = CHECKBOX_RE.exec(line);
      return m ? `${m[1]}[${anyUnchecked ? "x" : " "}] ${m[3]}` : line;
    })
    .join("\n");
  return { rangeStart: from, rangeEnd: to, text, selectionStart: start, selectionEnd: end };
}

/**
 * Enter inside a list carries the marker down to the next line. Pressing Enter
 * on an empty list item ends the list instead of adding another empty bullet.
 * Returns null when the caret isn't in a list, so Enter behaves normally.
 */
export function continueList(value: string, start: number, end: number): TextEdit | null {
  if (start !== end) return null;
  const from = value.lastIndexOf("\n", start - 1) + 1;
  const lineToCaret = value.slice(from, start);
  const parsed = parseLine(lineToCaret);
  if (parsed.kind === "none") return null;

  if (!parsed.body.trim()) {
    // Empty list item: strip the marker and break out of the list.
    return { rangeStart: from, rangeEnd: start, text: "", selectionStart: from, selectionEnd: from };
  }

  let marker: string;
  switch (parsed.kind) {
    case "bullet":
      marker = BULLET;
      break;
    case "checkbox":
      marker = "[ ] ";
      break;
    case "number":
      marker = `${parsed.number + 1}. `;
      break;
  }
  const text = `\n${parsed.indent}${marker}`;
  return { rangeStart: start, rangeEnd: end, text, selectionStart: start + text.length, selectionEnd: start + text.length };
}

/**
 * Apply an edit to a live textarea while preserving native undo history.
 *
 * `execCommand` is formally deprecated but it is the only cross-browser way to
 * mutate a textarea such that Ctrl+Z still works, and every current browser
 * supports it. The direct-assignment fallback keeps things functional (minus
 * undo) if that ever stops being true.
 */
export function applyTextEdit(el: HTMLTextAreaElement, edit: TextEdit): void {
  el.focus();
  el.setSelectionRange(edit.rangeStart, edit.rangeEnd);

  let handled = false;
  try {
    handled =
      edit.text === ""
        ? edit.rangeEnd > edit.rangeStart && document.execCommand("delete")
        : document.execCommand("insertText", false, edit.text);
  } catch {
    handled = false;
  }

  if (!handled) {
    const next = el.value.slice(0, edit.rangeStart) + edit.text + el.value.slice(edit.rangeEnd);
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
    setter?.call(el, next);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }

  el.setSelectionRange(edit.selectionStart, edit.selectionEnd);
}
