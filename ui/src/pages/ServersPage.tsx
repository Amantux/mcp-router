import { useEffect, useState } from "react";
import {
  Button,
  Caption1,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableHeaderCell,
  TableRow,
  Tooltip,
} from "@fluentui/react-components";
import { AddRegular, ArrowSyncRegular, ServerRegular, DeleteRegular } from "@fluentui/react-icons";
import { deleteServer, listServers, refreshServer, setServerEnabled, testServer } from "../api/client";
import type { MCPServer, ServerTestResult } from "../api/types";
import { ConfirmDialog, EmptyState, ErrorState, fmtClock, fmtInt, fmtTime, LoadingRow, PageHeader, StatusBadge, useCommonStyles } from "../components/common";
import { useNotify } from "../components/Notifications";
import { useLoader } from "../hooks/useLoader";
import { Link } from "react-router";
import { RegisterServerDialog } from "./RegisterServerDialog";

/** One spelling per transport; RegisterServerDialog's radios use the same words (HS-U-051). */
const TRANSPORT_LABEL: Record<string, string> = { stdio: "Local process (stdio)", "streamable-http": "Streamable HTTP", sse: "SSE (legacy)" };

function endpointLabel(s: MCPServer): string {
  // The backend never returns a stdio server's argv (it may carry secrets).
  if (s.transport === "stdio") return "local process";
  return s.endpoint ?? "—";
}

/** "kind: message" with either half missing, for last-error and test captions. */
function errorReason(kind: string | null | undefined, message: string | null | undefined): string {
  return [kind, message].filter(Boolean).join(": ");
}

export function ServersPage() {
  const c = useCommonStyles();
  const notify = useNotify();
  const servers = useLoader("Load servers", (sig) => listServers(sig), []);
  const [registerOpen, setRegisterOpen] = useState(false);
  const [refreshing, setRefreshing] = useState<Set<string>>(new Set());
  const [testing, setTesting] = useState<Set<string>>(new Set());
  // One inline verdict at a time; a reload or another row's test replaces it.
  const [testResult, setTestResult] = useState<{ id: string; verdict: ServerTestResult } | null>(null);
  const [toggling, setToggling] = useState<string | null>(null);
  const [confirmDisable, setConfirmDisable] = useState<MCPServer | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<MCPServer | null>(null);
  const [deleting, setDeleting] = useState(false);

  // The reloaded list is the source of truth again: drop an older test verdict.
  useEffect(() => setTestResult(null), [servers.data]);

  const doDelete = async (srv: MCPServer) => {
    setDeleting(true);
    try {
      await deleteServer(srv.id);
      notify.success(`Deleted server “${srv.name}”`);
      servers.refresh();
    } catch (e) {
      // The backend's refusal names the next step (HS-U-014); close the dialog so it is readable.
      notify.error(`Delete server “${srv.name}”`, e);
    } finally {
      setDeleting(false);
      setConfirmDelete(null);
    }
  };

  const doRefresh = async (srv: MCPServer) => {
    setRefreshing((r) => new Set(r).add(srv.id));
    try {
      const updated = await refreshServer(srv.id);
      const n = updated?.toolCount;
      notify.success(`Refreshed “${srv.name}”${n != null ? ` — ${fmtInt(n)} tools` : ""}`);
      servers.refresh();
    } catch (e) {
      notify.error(`Refresh server “${srv.name}”`, e);
    } finally {
      setRefreshing((r) => {
        const next = new Set(r);
        next.delete(srv.id);
        return next;
      });
    }
  };

  const doTest = async (srv: MCPServer) => {
    setTesting((t) => new Set(t).add(srv.id));
    setTestResult(null);
    try {
      const verdict = await testServer(srv.id);
      setTestResult({ id: srv.id, verdict });
    } catch (e) {
      // An HTTP refusal (404/409) says the test never ran; a failed verdict is 200 and inline.
      notify.error(`Test server “${srv.name}”`, e);
    } finally {
      setTesting((t) => {
        const next = new Set(t);
        next.delete(srv.id);
        return next;
      });
    }
  };

  const doToggle = async (srv: MCPServer, enabled: boolean) => {
    setToggling(srv.id);
    try {
      await setServerEnabled(srv.id, enabled);
      notify.success(`${enabled ? "Enabled" : "Disabled"} server “${srv.name}”`);
      servers.refresh();
    } catch (e) {
      notify.error(`${enabled ? "Enable" : "Disable"} server “${srv.name}”`, e);
    } finally {
      setToggling(null);
      setConfirmDisable(null);
    }
  };

  const list = servers.data ?? [];
  return (
    <>
      <PageHeader
        title="Servers"
        meta={servers.data && <Caption1 className={c.muted}>{fmtInt(list.length)} registered</Caption1>}
        actions={
          <Button appearance="primary" icon={<AddRegular />} onClick={() => setRegisterOpen(true)}>
            Register server
          </Button>
        }
      />
      {servers.loading && !servers.data ? (
        <LoadingRow label="Loading servers…" />
      ) : servers.failed && !servers.data ? (
        <ErrorState what="Servers" onRetry={servers.reload} />
      ) : list.length === 0 && !servers.failed ? (
        <EmptyState
          icon={<ServerRegular />}
          title="No MCP servers registered yet"
          body="Register a stdio command or a Streamable HTTP endpoint. The router calls tools/list on it and catalogs every tool it finds."
          action={<Button onClick={() => setRegisterOpen(true)}>Register server</Button>}
        />
      ) : (
        <Table size="small" aria-label="Servers">
          <TableHeader>
            <TableRow>
              <TableHeaderCell>Name</TableHeaderCell>
              <TableHeaderCell>Transport</TableHeaderCell>
              <TableHeaderCell>Endpoint</TableHeaderCell>
              <TableHeaderCell>Status</TableHeaderCell>
              <TableHeaderCell className={c.num}>Tools</TableHeaderCell>
              <TableHeaderCell>Last discovered</TableHeaderCell>
              <TableHeaderCell>Enabled</TableHeaderCell>
              <TableHeaderCell aria-label="Actions" />
            </TableRow>
          </TableHeader>
          <TableBody>
            {list.map((srv) => {
              const busy = refreshing.has(srv.id);
              const testBusy = testing.has(srv.id);
              const verdict = testResult?.id === srv.id ? testResult.verdict : null;
              // Only an offline server with a recorded failure explains itself; a healthy
              // row (or one that never failed) keeps the badge alone.
              const failure =
                srv.status === "offline" && srv.lastErrorKind ? errorReason(srv.lastErrorKind, srv.lastErrorMessage) : null;
              return (
                <TableRow key={srv.id}>
                  <TableCell>
                    <strong>{srv.name}</strong>
                    {srv.version && <Caption1 className={c.muted}> v{srv.version}</Caption1>}
                  </TableCell>
                  <TableCell>{TRANSPORT_LABEL[srv.transport] ?? srv.transport}</TableCell>
                  <TableCell>
                    <Tooltip content={endpointLabel(srv)} relationship="description">
                      <span className={c.mono} style={{ display: "inline-block", maxWidth: 280, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", verticalAlign: "bottom" }}>
                        {endpointLabel(srv)}
                      </span>
                    </Tooltip>
                  </TableCell>
                  <TableCell>
                    <StatusBadge status={srv.status} />
                    {failure && (
                      <Caption1 as="p" className={c.muted} style={{ margin: "2px 0 0" }}>
                        {srv.status} — {failure} ({fmtClock(srv.lastErrorAt)})
                      </Caption1>
                    )}
                    {verdict && (
                      <Caption1 as="p" className={c.muted} style={{ margin: "2px 0 0" }}>
                        {verdict.ok
                          ? `OK — ${fmtInt(verdict.toolCount)} tools (${verdict.latencyMs} ms)`
                          : `Test failed — ${errorReason(verdict.kind, verdict.message) || "unknown error"}`}
                      </Caption1>
                    )}
                  </TableCell>
                  <TableCell className={c.num}>{fmtInt(srv.toolCount)}</TableCell>
                  <TableCell>{fmtTime(srv.lastDiscoveredAt)}</TableCell>
                  <TableCell>
                    <Switch
                      aria-label={`${srv.enabled ? "Disable" : "Enable"} ${srv.name}`}
                      checked={srv.enabled}
                      disabled={toggling === srv.id}
                      onChange={(_, d) => (d.checked ? void doToggle(srv, true) : setConfirmDisable(srv))}
                    />
                  </TableCell>
                  <TableCell>
                    <span style={{ display: "flex", gap: 4 }}>
                      <Button size="small" icon={<ArrowSyncRegular />} disabled={busy} onClick={() => void doRefresh(srv)}>
                        {busy ? "Refreshing…" : "Refresh"}
                      </Button>
                      <Button size="small" disabled={testBusy} onClick={() => void doTest(srv)}>
                        {testBusy ? "Testing…" : "Test"}
                      </Button>
                      <Button size="small" appearance="subtle" icon={<DeleteRegular />} aria-label={`Delete ${srv.name}`} onClick={() => setConfirmDelete(srv)} />
                    </span>
                  </TableCell>
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      )}
      <RegisterServerDialog open={registerOpen} onClose={() => setRegisterOpen(false)} onRegistered={() => servers.refresh()} />
      <ConfirmDialog
        open={confirmDisable !== null}
        title={`Disable server “${confirmDisable?.name ?? ""}”?`}
        body={
          <>
            Its {confirmDisable?.toolCount != null ? `${fmtInt(confirmDisable.toolCount)} ` : ""}tools will stop being routed or exposed to
            agents until you re-enable it. Nothing is deleted; the catalog and history are kept.
          </>
        }
        confirmLabel="Disable server"
        pendingLabel="Disabling…"
        pending={toggling !== null}
        onConfirm={() => confirmDisable && void doToggle(confirmDisable, false)}
        onCancel={() => setConfirmDisable(null)}
      />
      <ConfirmDialog
        open={confirmDelete !== null}
        title={`Delete server “${confirmDelete?.name ?? ""}”?`}
        body={
          <>
            This removes the server, its {confirmDelete?.toolCount != null ? `${fmtInt(confirmDelete.toolCount)} ` : ""}catalogued tools, their version
            history and stored credentials. It can't be undone. The backend refuses while policy rules reference the server (delete or retarget them
            on the <Link to="/policy">Policy</Link> page first) or while it has execution history (disable it instead to keep that history).
          </>
        }
        confirmLabel="Delete server"
        pendingLabel="Deleting…"
        pending={deleting}
        onConfirm={() => confirmDelete && void doDelete(confirmDelete)}
        onCancel={() => setConfirmDelete(null)}
      />
    </>
  );
}
