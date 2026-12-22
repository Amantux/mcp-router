import { useRef, useState, type ChangeEvent } from "react";
import { Body1, Button, Caption1, Checkbox, makeStyles, tokens } from "@fluentui/react-components";
import { ArrowDownloadRegular } from "@fluentui/react-icons";
import { exportConfig, importConfig } from "../api/client";
import type { ImportCounts, ImportReport } from "../api/types";
import { ConfirmDialog, ErrorState, LoadingRow, PageHeader, useCommonStyles } from "../components/common";
import { useNotify } from "../components/Notifications";

/** "2 created, 0 updated, 1 skipped, 1 conflict" — what an apply did. */
const applied = (c: ImportCounts) => `created ${c.create}, updated ${c.update}, skipped ${c.skip}, conflicts ${c.conflict}`;
/** "It would create 2, update 0 and skip 1, and reports 1 conflict." — what a dry run would do. */
const plan = (c: ImportCounts) =>
  `It would create ${c.create}, update ${c.update} and skip ${c.skip}, and reports ${c.conflict} conflict${c.conflict === 1 ? "" : "s"}.`;

const useStyles = makeStyles({
  block: { display: "flex", flexDirection: "column", gap: tokens.spacingVerticalS, marginBottom: tokens.spacingVerticalXL },
  heading: { margin: "0" },
  copy: { margin: "0", maxWidth: "72ch" },
  row: { display: "flex", flexWrap: "wrap", alignItems: "center", gap: tokens.spacingHorizontalS },
  label: { fontSize: tokens.fontSizeBase300, fontWeight: tokens.fontWeightSemibold },
  preview: { display: "flex", flexDirection: "column", gap: tokens.spacingVerticalS },
  list: { margin: "0", paddingLeft: tokens.spacingHorizontalL, display: "flex", flexDirection: "column", gap: tokens.spacingVerticalXS },
});

export function BackupPage() {
  const c = useCommonStyles();
  const s = useStyles();
  const notify = useNotify();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  // The parsed document the dialog's Apply posts; null until a file reads cleanly.
  const [doc, setDoc] = useState<unknown>(null);
  // Non-null while the preview dialog is open, so Apply is reachable only from a dry run.
  const [report, setReport] = useState<ImportReport | null>(null);
  const [skipConflicts, setSkipConflicts] = useState(false);
  const [busy, setBusy] = useState<"download" | "preview" | "apply" | null>(null);
  // What failed, for ErrorState ("<what> couldn't be loaded"): Retry runs the preview again.
  const [failure, setFailure] = useState<string | null>(null);

  const download = async () => {
    setBusy("download");
    try {
      const blob = await exportConfig();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `mcp-router-config-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      notify.success("Downloaded the configuration snapshot");
    } catch (e) {
      notify.error("Download the configuration snapshot", e);
    } finally {
      setBusy(null);
    }
  };

  /** Read the file and dry-run it: nothing is written, the dialog only reports the plan. */
  const preview = async (chosen: File) => {
    setBusy("preview");
    setFailure(null);
    setReport(null);
    try {
      const parsed: unknown = JSON.parse(await chosen.text());
      setDoc(parsed);
      const dry = await importConfig(parsed, { dryRun: true });
      setReport(dry);
      setSkipConflicts(false);
    } catch (e) {
      setDoc(null);
      setFailure("The snapshot preview");
      notify.error("Preview the snapshot import", e);
    } finally {
      setBusy(null);
    }
  };

  const onFile = (e: ChangeEvent<HTMLInputElement>) => {
    const chosen = e.target.files?.[0];
    if (!chosen) return;
    setFile(chosen);
    void preview(chosen);
  };

  /** The dialog's only action: run the plan the operator just reviewed. */
  const apply = async () => {
    if (doc === null) return;
    setBusy("apply");
    setFailure(null);
    try {
      const done = await importConfig(doc, { dryRun: false, onConflict: skipConflicts ? "skip" : "abort" });
      notify.success(`Restored the configuration snapshot: ${applied(done.counts)}`);
      // Start over: the same file can be chosen again (input values are sticky).
      setReport(null);
      setDoc(null);
      setFile(null);
      setSkipConflicts(false);
      if (input.current) input.current.value = "";
    } catch (e) {
      // A 409 (a conflict under abort) or a rolled-back 500: the file stays chosen,
      // so Retry re-plans it and the operator can tick "continue" and apply again.
      setReport(null);
      setFailure("The snapshot import");
      notify.error("Apply the configuration snapshot", e);
    } finally {
      setBusy(null);
    }
  };

  /** Closing the dialog discards the chosen file; the operator picks it again to retry. */
  const cancel = () => {
    setReport(null);
    setDoc(null);
    setFile(null);
    setSkipConflicts(false);
    if (input.current) input.current.value = "";
  };

  const conflicts = report?.decisions.filter((d) => d.action === "conflict") ?? [];

  return (
    <>
      <PageHeader title="Backup & restore" />

      <section className={s.block} aria-labelledby="backup-export">
        <Body1 as="h2" id="backup-export" className={s.heading}>
          Download a snapshot
        </Body1>
        <Caption1 as="p" className={s.copy}>
          The file lists this router's servers, skill sources, policy rules and principal caps. It is not a database backup: executions, tool catalogues and
          embeddings are not in it, and it is not a replacement for <span className={c.mono}>pg_dump</span>.
        </Caption1>
        <div>
          <Button icon={<ArrowDownloadRegular />} onClick={() => void download()} disabled={busy !== null}>
            {busy === "download" ? "Preparing…" : "Download snapshot"}
          </Button>
        </div>
      </section>

      <section className={s.block} aria-labelledby="backup-import">
        <Body1 as="h2" id="backup-import" className={s.heading}>
          Restore from a snapshot
        </Body1>
        <Caption1 as="p" className={s.copy}>
          Choose a snapshot to preview it. Nothing is written until you review the dry run and apply it from the dialog, and applying never rewrites or deletes an
          object that already exists — differences are reported as conflicts.
        </Caption1>
        <div className={s.row}>
          <label htmlFor="snapshot-file" className={s.label}>
            Snapshot file
          </label>
          <input id="snapshot-file" ref={input} type="file" accept="application/json" onChange={onFile} disabled={busy !== null} />
        </div>
        {busy === "preview" && <LoadingRow label="Planning the import…" />}
        <Caption1 as="p" className={s.copy}>
          Credentials are never imported — re-enter them through the normal secure flow — and a server whose endpoint or command was redacted in the file has to be
          registered again.
        </Caption1>
        {failure && <ErrorState what={failure} onRetry={() => file && void preview(file)} />}
      </section>

      <ConfirmDialog
        open={report !== null}
        title="Preview the snapshot import"
        body={
          report && (
            <div className={s.preview}>
              <Body1 as="p">This is a dry run: nothing has been written yet. {plan(report.counts)}</Body1>
              {conflicts.length > 0 && (
                <>
                  <Body1 as="h3" className={s.heading}>
                    Conflicts
                  </Body1>
                  <Caption1 as="p">
                    Each of these already exists with different settings. With the box below unchecked the whole file is refused and nothing is written.
                  </Caption1>
                  <ul className={s.list} aria-label="Conflicts">
                    {conflicts.map((d, i) => (
                      <li key={`${d.kind}:${d.key}:${i}`}>
                        <span className={c.mono}>
                          {d.kind} {d.key}
                        </span>
                        {" — "}
                        {d.reason ?? "it already exists with different settings"}
                        {d.fields && d.fields.length > 0 ? (
                          <>
                            {" · differing in "}
                            <span className={c.mono}>{d.fields.join(", ")}</span>
                          </>
                        ) : null}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {report.credentialsMissing.length > 0 && (
                <>
                  <Body1 as="h3" className={s.heading}>
                    Credentials you must supply
                  </Body1>
                  <Caption1 as="p">The file never carries a credential, so these are imported without one. Set each value the way you did the first time.</Caption1>
                  <ul className={s.list} aria-label="Credentials missing">
                    {report.credentialsMissing.map((g) => (
                      <li key={g.server}>
                        <span className={c.mono}>{g.server}</span>
                        {" — "}
                        {g.reason}
                        {g.envNames.length > 0 ? <> · {g.envNames.join(", ")}</> : null}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              <Checkbox checked={skipConflicts} onChange={(_, d) => setSkipConflicts(d.checked === true)} label="Continue if there are conflicts" />
              <Caption1 as="p">With this off, one conflict refuses the entire file. With it on, conflicts are skipped and everything else is restored.</Caption1>
            </div>
          )
        }
        confirmLabel="Apply"
        pendingLabel="Applying…"
        pending={busy === "apply"}
        onConfirm={() => void apply()}
        onCancel={cancel}
      />
    </>
  );
}
