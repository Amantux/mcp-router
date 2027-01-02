import { useState } from "react";
import {
  Badge,
  Body1,
  Button,
  Caption1,
  Dialog,
  DialogActions,
  DialogBody,
  DialogContent,
  DialogSurface,
  DialogTitle,
  makeStyles,
  Subtitle2,
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
  tokens,
} from "@fluentui/react-components";
import { useNavigate } from "react-router";
import { describeError, explainAccess, isAbort } from "../api/client";
import type { ExecutionRecord, ExplainRule, ExplainVerdict, PolicyExplain } from "../api/types";
import { fmtTime, LoadingRow, OUTCOME_LABEL, OutcomeBadge, useCommonStyles } from "../components/common";
import { useLoader } from "../hooks/useLoader";

const useStyles = makeStyles({
  surface: { maxWidth: "min(96vw, 1080px)" },
  columns: {
    display: "grid",
    gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)",
    alignItems: "start",
    gap: tokens.spacingHorizontalXL,
    marginBottom: tokens.spacingVerticalL,
  },
  pane: { display: "flex", flexDirection: "column", gap: tokens.spacingVerticalXS, minWidth: 0 },
  notes: { margin: 0, paddingLeft: tokens.spacingHorizontalL },
  marks: { display: "flex", flexWrap: "wrap", gap: tokens.spacingHorizontalXS },
  mark: { whiteSpace: "nowrap" },
  scroll: { overflowX: "auto" },
  cell: { display: "flex", flexDirection: "column", gap: tokens.spacingVerticalXXS, alignItems: "flex-start" },
});

/**
 * The limits of this answer, shown unconditionally: it is derived from current state,
 * so it cannot speak for the moment the attempt was recorded.
 */
const LIMITS =
  "Computed from the rules as they are now, not from the moment of the attempt: a rule deleted since cannot appear, and an edited rule shows only its creation time. Rate limits and approval state are not part of this answer.";

/** The order a rule is read in, and the words for each dimension when it misses. */
const DIMENSIONS: { key: keyof ExplainRule["match"]; label: string }[] = [
  { key: "kind", label: "kind" },
  { key: "agent", label: "agent" },
  { key: "server", label: "server" },
  { key: "tool", label: "tool glob" },
];

/** What this rule ALONE would decide, in words. */
function ruleVerdict(rule: ExplainRule): string {
  if (rule.verdict.allow) return rule.verdict.requiresApproval ? "would allow, approval required" : "would allow";
  const miss = DIMENSIONS.find((d) => !rule.match[d.key]);
  return miss ? `does not match ${miss.label}` : `matches but ceiling is ${rule.maxOperation}`;
}

/** The authoritative verdict, in words: a denial keeps the engine's curated reason. */
function decisionWords(decision: ExplainVerdict): string {
  if (!decision.allow) return decision.reason;
  return decision.requiresApproval ? "allowed, approval required" : "allowed";
}

/** One match dimension: a tick or cross that names itself, so it never relies on colour. */
function MatchMark({ label, ok }: { label: string; ok: boolean }) {
  const s = useStyles();
  return (
    <span role="img" aria-label={`${label}: ${ok ? "matches" : "does not match"}`} className={s.mark}>
      {ok ? "✓" : "✗"} {label}
    </span>
  );
}

function RuleRow({
  rule,
  decided,
  tool,
  attemptedAt,
  onEdit,
}: {
  rule: ExplainRule;
  decided: boolean;
  tool: PolicyExplain["tool"];
  attemptedAt: string;
  onEdit: () => void;
}) {
  const s = useStyles();
  const c = useCommonStyles();
  // The rule's server name is only in the payload when the rule targets this tool's server.
  const serverName = rule.serverId !== null && rule.serverId === tool.serverId ? tool.serverName : null;
  const serverText = rule.serverId === null ? "any server" : (serverName ?? rule.serverId.slice(0, 8));
  const toolText = rule.toolName ?? "any tool";
  const addedSince = new Date(rule.createdAt).getTime() > new Date(attemptedAt).getTime();
  return (
    <TableRow>
      <TableCell>
        <div className={s.cell}>
          {serverName === null && rule.serverId !== null ? <span className={c.mono}>{serverText}</span> : serverText}
          <Caption1 className={c.mono}>{toolText}</Caption1>
        </div>
      </TableCell>
      <TableCell>{rule.maxOperation}</TableCell>
      <TableCell>{rule.requiresApproval ? <Badge appearance="tint" color="warning">required</Badge> : "—"}</TableCell>
      <TableCell>
        <span className={s.marks}>
          <MatchMark label="Kind" ok={rule.match.kind} />
          <MatchMark label="Agent" ok={rule.match.agent} />
          <MatchMark label="Server" ok={rule.match.server} />
          <MatchMark label="Tool" ok={rule.match.tool} />
        </span>
      </TableCell>
      <TableCell>
        <div className={s.cell}>
          <Caption1>{ruleVerdict(rule)}</Caption1>
          {decided && (
            <Badge appearance="tint" color="important" size="small">
              decided it
            </Badge>
          )}
        </div>
      </TableCell>
      <TableCell>
        <div className={s.cell}>
          {fmtTime(rule.createdAt)}
          {addedSince && (
            <Badge appearance="tint" color="informative" size="small">
              added since this attempt
            </Badge>
          )}
        </div>
      </TableCell>
      <TableCell>
        <Button size="small" appearance="subtle" aria-label={`Edit the rule for ${serverText} ${toolText}`} onClick={onEdit}>
          Edit
        </Button>
      </TableCell>
    </TableRow>
  );
}

function ExplainDialogBody({ record, toolId, onClose }: { record: ExecutionRecord; toolId: string; onClose: () => void }) {
  const s = useStyles();
  const c = useCommonStyles();
  const navigate = useNavigate();
  const [error, setError] = useState<unknown>(null);
  const explain = useLoader(
    "Load the policy explanation",
    async (sig) => {
      try {
        return await explainAccess(record.agentId, toolId, sig);
      } catch (e) {
        if (!isAbort(e)) setError(e);
        throw e;
      }
    },
    [record.agentId, toolId],
  );
  const data = explain.data;
  const failure = describeError(error);
  const toPolicy = (state: Record<string, unknown>) => {
    navigate("/policy", { state });
    onClose();
  };
  return (
    <Dialog open onOpenChange={(_, d) => !d.open && onClose()}>
      <DialogSurface className={s.surface}>
        <DialogBody>
          <DialogTitle>
            Why “{record.toolName ?? toolId}” was {OUTCOME_LABEL[record.outcome]}
          </DialogTitle>
          <DialogContent>
            {data ? (
              <>
                <div className={s.columns}>
                  <section className={s.pane} aria-label="Recorded then">
                    <Subtitle2 as="h3">Recorded then</Subtitle2>
                    <div>
                      <OutcomeBadge outcome={record.outcome} />
                    </div>
                    <Caption1>{record.detail || "—"}</Caption1>
                    <Caption1 className={c.muted}>{fmtTime(record.createdAt)}</Caption1>
                    <Caption1 className={c.muted}>The audited row - not recomputed.</Caption1>
                  </section>
                  <section className={s.pane} aria-label="As of now">
                    <Subtitle2 as="h3">As of now</Subtitle2>
                    <Body1 as="p">{decisionWords(data.decision)}</Body1>
                    <Caption1>
                      {data.tool.name} on {data.tool.serverName}
                    </Caption1>
                    {data.tool.operation !== data.tool.effectiveOperation && (
                      <Caption1>
                        Operation stored as “{data.tool.operation}”, treated as “{data.tool.effectiveOperation}”.
                      </Caption1>
                    )}
                    <Caption1 className={c.muted}>{fmtTime(data.computedAt)}</Caption1>
                    <ul className={s.notes}>
                      {data.notes.map((note) => (
                        <li key={note}>
                          <Caption1>{note}</Caption1>
                        </li>
                      ))}
                    </ul>
                  </section>
                </div>
                <Subtitle2 as="h3">Rule by rule</Subtitle2>
                {data.rules.length === 0 ? (
                  <Caption1>No tool rule for this agent - deny by default.</Caption1>
                ) : (
                  <div className={s.scroll}>
                    <Table size="small" aria-label="Rule-by-rule">
                      <TableHeader>
                        <TableRow>
                          <TableHeaderCell>Rule</TableHeaderCell>
                          <TableHeaderCell>Ceiling</TableHeaderCell>
                          <TableHeaderCell>Approval</TableHeaderCell>
                          <TableHeaderCell>Match</TableHeaderCell>
                          <TableHeaderCell>Verdict</TableHeaderCell>
                          <TableHeaderCell>Created</TableHeaderCell>
                          <TableHeaderCell aria-label="Actions" />
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {data.rules.map((rule) => (
                          <RuleRow
                            key={rule.id}
                            rule={rule}
                            decided={rule.id === data.decision.ruleId}
                            tool={data.tool}
                            attemptedAt={record.createdAt}
                            onEdit={() => toPolicy({ editRuleId: rule.id })}
                          />
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </>
            ) : explain.failed ? (
              // Kept in place through a retry: swapping it for a spinner would drop focus.
              <div className={s.pane} role="alert">
                <Body1 as="p">{`The explanation couldn't be loaded${failure.status ? ` (${failure.status})` : ""}.`}</Body1>
                <Caption1>{failure.advice}</Caption1>
                <div>
                  <Button onClick={explain.reload}>Retry</Button>
                </div>
              </div>
            ) : explain.loading ? (
              <LoadingRow label="Loading the explanation…" />
            ) : null}
            <Caption1 as="p" className={c.muted}>
              {LIMITS}
            </Caption1>
          </DialogContent>
          <DialogActions>
            <Button appearance="secondary" onClick={onClose}>
              Close
            </Button>
            <Button
              appearance="primary"
              disabled={!data}
              onClick={() =>
                data &&
                toPolicy({ prefill: { agentId: record.agentId, serverId: data.tool.serverId, toolName: data.tool.name } })
              }
            >
              Add a rule...
            </Button>
          </DialogActions>
        </DialogBody>
      </DialogSurface>
    </Dialog>
  );
}

/**
 * Why an audited execution ended the way it did: the row as recorded, beside the
 * verdict the current rules would give — computed server-side, never here.
 */
export function PolicyExplainDialog({ record, onClose }: { record: ExecutionRecord; onClose: () => void }) {
  // A row with no tool (a skill activation) has no tool rule to explain.
  if (!record.toolId) return null;
  return <ExplainDialogBody record={record} toolId={record.toolId} onClose={onClose} />;
}
