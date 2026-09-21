import clsx from "clsx";
import type { FreezeEnvironment } from "../types";

const FREEZE_STYLES: Record<FreezeEnvironment, { bg: string; text: string; dot: string }> = {
  prod: { bg: "bg-[#b25560]/15", text: "text-[#d99aa2]", dot: "bg-[#b25560]" },
  cert: { bg: "bg-[#8f6bb0]/15", text: "text-[#c4addb]", dot: "bg-[#8f6bb0]" },
};

export default function FreezeChip({ env }: { env: FreezeEnvironment }) {
  const c = FREEZE_STYLES[env];
  return (
    <span className={clsx("freeze-chip", c.bg, c.text)}>
      <span className={clsx("h-1.5 w-1.5 rounded-full", c.dot)} />
      🔒 {env}
    </span>
  );
}
