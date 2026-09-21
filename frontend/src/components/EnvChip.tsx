import { useEnvironmentTags } from "../api/hooks";
import { environmentChipStyle, environmentDotStyle, resolveEnvironmentTag } from "../utils/environmentTags";

/**
 * Split in two on purpose. A calendar month renders dozens of these, and
 * every instance that calls `useEnvironmentTags()` subscribes to that query
 * - so one tag edit re-rendered every chip on screen, and each chip paid
 * the hook cost on every render for a lookup it did not even use when the
 * caller already passed a `color`.
 */
function ResolvedEnvChip({ env }: { env: string }) {
  const { data: environmentTags } = useEnvironmentTags();
  return <StaticEnvChip env={env} color={resolveEnvironmentTag(env, environmentTags).color} />;
}

function StaticEnvChip({ env, color }: { env: string; color: string }) {
  return (
    <span className="env-chip" style={environmentChipStyle(color)}>
      <span className="h-1.5 w-1.5 rounded-full" style={environmentDotStyle(color)} />
      {env}
    </span>
  );
}

export default function EnvChip({ env, color }: { env: string; color?: string }) {
  if (color) return <StaticEnvChip env={env} color={color} />;
  return <ResolvedEnvChip env={env} />;
}
