import InfoBubble, { InfoCode, InfoLine } from "./InfoBubble";

/** Hover-only help bubble next to the Runner heading. */
export default function RunnerHelp() {
  return (
    <InfoBubble label="How to use Runner" title="How Runner works">
      <InfoLine term="Register a repo">
        Paste an HTTPS clone URL. SSH URLs are not supported (they would use the server&apos;s identity, not
        yours). For private repos, add your GitHub PAT in Settings.
      </InfoLine>
      <InfoLine term="Add a script">
        Point it at a shell entry point. To run Python, Go, or Node, call it from the shell script.
      </InfoLine>
      <InfoLine term="Stages">
        Put <InfoCode># [STAGE] Build</InfoCode> on its own line and everything below it is grouped under that
        name, in the live log and in history, so you can see exactly where a run failed. Thanos always adds a{" "}
        <b className="text-thanos-text">Setup</b> stage for the clone. No markers is fine — the script just
        runs as one stage.
      </InfoLine>
      <InfoLine term="Virtualenv">
        Enable the checkbox only when your shell script runs <InfoCode>pip install</InfoCode>.
      </InfoLine>
      <InfoLine term="Sandboxed runs">
        Each run clones the repo fresh, runs your setup command, then your script. Everything is deleted
        afterwards.
      </InfoLine>
      <InfoLine term="Secrets">
        Add them in the Secrets tab, reference by name. They arrive as environment variables and are
        automatically redacted from logs. Only you can see or change your own secrets — admins cannot.
      </InfoLine>
      <InfoLine term="Schedules">
        Attach a cron schedule to any script. Scheduled runs execute as you, using your GitHub token and your
        secrets.
      </InfoLine>
      <InfoLine term="Limits">
        Runs share a concurrency budget, have a wall-clock timeout, and CPU/memory/disk ceilings. Logs are kept
        for 7 days by default.
      </InfoLine>
    </InfoBubble>
  );
}
