import { describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes, useLocation } from "react-router";
import { callsTo, mockFetch, renderWithProviders } from "../test/render";
import { fmtTime } from "../components/common";
import type { ExecutionRecord } from "../api/types";
import { PolicyExplainDialog } from "./PolicyExplainDialog";

// The audited row: a write that was refused under the rules as they were then.
const RECORD: ExecutionRecord = {
  id: "e1",
  agentId: "billing-bot",
  toolId: "tool-123",
  serverId: "s1",
  toolName: "create_invoice",
  serverName: "billing",
  outcome: "denied",
  detail: "operation 'write' exceeds policy ceiling",
  latencyMs: 4,
  createdAt: "2026-10-08T10:00:00Z",
};

const CURRENT_STATE =
  "Computed from the rules as they are now, not from the moment of the attempt: a rule deleted since cannot appear, and an edited rule shows only its creation time.";

const LIMITS =
  "Computed from the rules as they are now, not from the moment of the attempt: a rule deleted since cannot appear, and an edited rule shows only its creation time. Rate limits and approval state are not part of this answer.";

const DENIED_NO_RULE = "no matching policy rule";

/** Four rule shapes: permitting, ceiling too low, glob near-miss, and one added after the attempt. */
const EXPLAIN = {
  agent_id: "billing-bot",
  computed_at: "2026-10-08T12:00:00Z",
  tool: { id: "tool-123", name: "create_invoice", server_id: "s1", server_name: "billing", operation: "write", effective_operation: "write" },
  decision: { allow: true, requires_approval: false, reason: "allowed by a matching rule", rule_id: "r-allow" },
  notes: [CURRENT_STATE],
  rules: [
    {
      id: "r-allow",
      resource_kind: "tool",
      server_id: "s1",
      tool_name: "create_*",
      max_operation: "write",
      requires_approval: false,
      created_at: "2026-09-01T00:00:00Z",
      match: { kind: true, agent: true, server: true, tool: true },
      ceiling_covers: true,
      verdict: { allow: true, requires_approval: false, reason: "allowed by a matching rule" },
    },
    {
      id: "r-read-ceiling",
      resource_kind: "tool",
      server_id: "s1",
      tool_name: null,
      max_operation: "read",
      requires_approval: false,
      created_at: "2026-09-02T00:00:00Z",
      match: { kind: true, agent: true, server: true, tool: true },
      ceiling_covers: false,
      verdict: { allow: false, requires_approval: false, reason: "operation 'write' exceeds policy ceiling" },
    },
    {
      id: "r-glob",
      resource_kind: "tool",
      server_id: "s1",
      tool_name: "list_*",
      max_operation: "read",
      requires_approval: false,
      created_at: "2026-09-03T00:00:00Z",
      match: { kind: true, agent: true, server: true, tool: false },
      ceiling_covers: false,
      verdict: { allow: false, requires_approval: false, reason: DENIED_NO_RULE },
    },
    {
      id: "r-added-since",
      resource_kind: "tool",
      server_id: "s2",
      tool_name: null,
      max_operation: "write",
      requires_approval: true,
      created_at: "2026-10-08T11:30:00Z", // 90 minutes after the attempt
      match: { kind: true, agent: true, server: false, tool: true },
      ceiling_covers: true,
      verdict: { allow: false, requires_approval: false, reason: DENIED_NO_RULE },
    },
  ],
};

function mockExplain(payload: unknown = EXPLAIN) {
  return mockFetch({
    "GET /api/v1/policy/explain": () => ({ json: payload }),
  });
}

/** Stands in for PolicyPage so a navigation's router state can be read back. */
function PolicyDestination() {
  const location = useLocation();
  return <pre data-testid="policy-destination">{JSON.stringify({ path: location.pathname, state: location.state })}</pre>;
}

function renderDialog(onClose = () => {}) {
  return renderWithProviders(
    <Routes>
      <Route path="/executions" element={<PolicyExplainDialog record={RECORD} onClose={onClose} />} />
      <Route path="/policy" element={<PolicyDestination />} />
    </Routes>,
    { route: "/executions" },
  );
}

function destination() {
  return JSON.parse(screen.getByTestId("policy-destination").textContent ?? "{}");
}

describe("PolicyExplainDialog", () => {
  it("shows the recorded row beside the current per-rule walk, each rule worded by what it decides alone", async () => {
    const { calls } = mockExplain();
    renderDialog();
    const table = await screen.findByRole("table", { name: "Rule-by-rule" });
    const dialog = within(screen.getByRole("dialog"));

    // Loaded for this row's agent and tool.
    expect(callsTo(calls, "GET", "/api/v1/policy/explain").at(-1)?.query).toEqual({ agentId: "billing-bot", toolId: "tool-123" });

    // Recorded then: taken from the row only.
    const recorded = within(screen.getByRole("region", { name: "Recorded then" }));
    expect(recorded.getByText("denied")).toBeTruthy();
    expect(recorded.getByText("operation 'write' exceeds policy ceiling")).toBeTruthy();
    expect(recorded.getByText(fmtTime(RECORD.createdAt))).toBeTruthy();
    expect(recorded.getByText("The audited row - not recomputed.")).toBeTruthy();

    // As of now: the authoritative verdict and the tool it is about.
    const now = within(screen.getByRole("region", { name: "As of now" }));
    expect(now.getByText("allowed")).toBeTruthy();
    expect(now.getByText("create_invoice on billing")).toBeTruthy();
    expect(now.getByText(fmtTime(EXPLAIN.computed_at))).toBeTruthy();
    expect(now.getByText(CURRENT_STATE)).toBeTruthy();

    // The three verdict wordings, and the fourth rule's "does not match server".
    expect(within(table).getByText("would allow")).toBeTruthy();
    expect(within(table).getByText("matches but ceiling is read")).toBeTruthy();
    expect(within(table).getByText("does not match tool glob")).toBeTruthy();
    expect(within(table).getByText("does not match server")).toBeTruthy();

    // Marks name themselves, so a tick/cross never relies on colour.
    const globRow = within(table).getByText("list_*").closest("tr") as HTMLElement;
    expect(within(globRow).getByRole("img", { name: "Tool: does not match" })).toBeTruthy();
    expect(within(globRow).getByRole("img", { name: "Server: matches" })).toBeTruthy();

    // The rule that decided it, and the one that appeared after the attempt.
    expect(within(table).getByText("decided it")).toBeTruthy();
    expect(within(table).getByText("added since this attempt")).toBeTruthy();
    const addedRow = within(table).getByText("added since this attempt").closest("tr") as HTMLElement;
    expect(within(addedRow).getByText(fmtTime("2026-10-08T11:30:00Z"))).toBeTruthy();

    expect(dialog.getByText(LIMITS)).toBeTruthy();
  });

  it("serves a 404 as the curated message plus a Retry, never a crash", async () => {
    const { calls } = mockFetch({
      "GET /api/v1/policy/explain": () => ({ status: 404, json: { detail: "Tool not found." } }),
    });
    renderDialog();
    const dialog = within(await screen.findByRole("dialog"));
    expect(await dialog.findByText("The explanation couldn't be loaded (HTTP 404).")).toBeTruthy();
    expect(dialog.getByText("The item no longer exists, or this backend doesn't provide the endpoint yet. Refresh and retry.")).toBeTruthy();
    // The failure is shown, not swallowed: the title still names the row, and Retry re-asks.
    expect(dialog.getByText(/Why “create_invoice” was denied/)).toBeTruthy();
    await userEvent.click(dialog.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(callsTo(calls, "GET", "/api/v1/policy/explain")).toHaveLength(2));
  });

  it("carries the agent, server and tool into Add a rule..., and closes itself", async () => {
    mockExplain();
    const onClose = vi.fn();
    renderDialog(onClose);
    await screen.findByRole("table", { name: "Rule-by-rule" });
    await userEvent.click(screen.getByRole("button", { name: "Add a rule..." }));
    expect(destination()).toEqual({
      path: "/policy",
      state: { prefill: { agentId: "billing-bot", serverId: "s1", toolName: "create_invoice" } },
    });
    expect(onClose).toHaveBeenCalled();
  });

  it("carries a rule's id into the policy page for editing", async () => {
    mockExplain();
    renderDialog();
    const table = await screen.findByRole("table", { name: "Rule-by-rule" });
    await userEvent.click(within(table).getByRole("button", { name: "Edit the rule for billing create_*" }));
    expect(destination()).toEqual({ path: "/policy", state: { editRuleId: "r-allow" } });
  });

  it("renders nothing, and asks nothing, for a row with no tool", () => {
    const { calls } = mockExplain();
    renderWithProviders(<PolicyExplainDialog record={{ ...RECORD, toolId: null }} onClose={() => {}} />, { route: "/executions" });
    expect(document.body.querySelector('[role="dialog"], [role="alertdialog"]')).toBeNull();
    expect(callsTo(calls, "GET", "/api/v1/policy/explain")).toHaveLength(0);
  });
});
