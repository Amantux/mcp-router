import { describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { callsTo, mockFetch, renderWithProviders } from "../test/render";
import { PolicyPage } from "./PolicyPage";

const API = "/api/v1";
const PRINCIPAL = { id: "p1", agent_id: "billing-bot", enabled: true, max_tools: 8, max_servers: null, max_skills: 3, created_at: "2026-10-01T00:00:00Z" };
const TOOL_RULE = { id: "r1", agent_id: "billing-bot", resource_kind: "tool", server_id: "srv1", tool_name: "list_*", max_operation: "read", requires_approval: false, created_at: "2026-10-01T00:00:00Z" };
const SKILL_RULE = { id: "r2", agent_id: "billing-bot", resource_kind: "skill", server_id: "src1", tool_name: null, max_operation: "read", requires_approval: true, created_at: "2026-10-01T00:00:00Z" };

/** Wire-shaped preview agent; camelized by the client like every response. */
const previewAgent = (over: Record<string, unknown> = {}) => ({
  agent_id: "billing-bot",
  name: "billing-bot",
  enabled: true,
  current: 1,
  added: 0,
  removed: 0,
  added_sample: [],
  removed_sample: [],
  approval_added: 0,
  approval_removed: 0,
  leaves_empty: false,
  ...over,
});
const previewBody = (agent: Record<string, unknown> = previewAgent()) => ({ supported: true, note: null, truncated: false, agent });

function routes(extra: Parameters<typeof mockFetch>[0] = {}) {
  return mockFetch({
    "GET /api/v1/principals": () => ({ json: [PRINCIPAL] }),
    "GET /api/v1/policy-rules": () => ({ json: [TOOL_RULE, SKILL_RULE] }),
    "GET /api/v1/servers": () => ({ json: [{ id: "srv1", name: "github" }] }),
    "GET /api/v1/skill-sources": () => ({ json: [{ id: "src1", name: "team-skills" }] }),
    // Every add/edit/delete flow previews first; zeros keep existing saves one-click.
    "POST /api/v1/policy-rules/preview": () => ({ json: previewBody() }),
    ...extra,
  });
}

describe("PolicyPage", () => {
  it("renders rule kinds with the server or skill-source name, and principal limits", async () => {
    routes();
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    const rules = await screen.findByRole("table", { name: "Rules" });
    await waitFor(() => expect(within(rules).getByText("team-skills")).toBeTruthy());
    const [, toolRow, skillRow] = within(rules).getAllByRole("row");
    expect(within(toolRow).getByText("tool")).toBeTruthy();
    expect(within(toolRow).getByText("github")).toBeTruthy();
    expect(within(skillRow).getByText("skill")).toBeTruthy();
    expect(within(skillRow).getByText("team-skills")).toBeTruthy();
    const principals = screen.getByRole("table", { name: "Agents" });
    const row = within(principals).getAllByRole("row")[1];
    expect(within(row).getByText("no limit")).toBeTruthy(); // maxServers null
    expect(within(row).getByText("3")).toBeTruthy(); // maxSkills
  });

  it("adds a skill rule against a skill source", async () => {
    const user = userEvent.setup();
    const { calls } = routes({ "POST /api/v1/policy-rules": (b) => ({ json: { ...SKILL_RULE, ...(b as object), id: "r3" } }) });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    const form = await screen.findByRole("form", { name: "Add rule" });
    await within(form).findByRole("option", { name: "billing-bot" });
    await user.selectOptions(within(form).getByRole("combobox", { name: /Agent/ }), "billing-bot");
    await user.selectOptions(within(form).getByRole("combobox", { name: "Kind" }), "skill");
    await within(form).findByRole("option", { name: "team-skills" });
    await user.selectOptions(within(form).getByRole("combobox", { name: "Skill source" }), "src1");
    await user.click(within(form).getByRole("button", { name: "Add rule" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      agentId: "billing-bot",
      resourceKind: "skill",
      serverId: "src1",
      toolName: null,
      maxOperation: "read",
      requiresApproval: false,
    }));
  });

  it("creates a principal with skill and server caps", async () => {
    const user = userEvent.setup();
    const { calls } = routes({ "POST /api/v1/principals": (b) => ({ json: { ...PRINCIPAL, ...(b as object), id: "p2", api_key: "key-once" } }) });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await screen.findByRole("table", { name: "Agents" });
    await user.click(screen.getAllByRole("button", { name: "Create agent" })[0]);
    const dlg = await screen.findByRole("dialog");
    await user.type(within(dlg).getByRole("textbox", { name: /Agent id/ }), "triage-bot");
    await user.type(within(dlg).getByRole("spinbutton", { name: /Max distinct servers/ }), "2");
    await user.click(within(dlg).getByRole("button", { name: "Create agent" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ agentId: "triage-bot", maxTools: 8, maxServers: 2, maxSkills: 3 }));
    expect(await screen.findByRole("alertdialog")).toBeTruthy(); // the one-time key reveal
  });

  it("first run: empty principals explain deny-by-default; Add rule refuses without an agent", async () => {
    const user = userEvent.setup();
    const { calls } = mockFetch({
      "GET /api/v1/principals": () => ({ json: [] }),
      "GET /api/v1/policy-rules": () => ({ json: [] }),
      "GET /api/v1/servers": () => ({ json: [] }),
      "GET /api/v1/skill-sources": () => ({ json: [] }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    expect(await screen.findByText("No agents yet")).toBeTruthy();
    expect(screen.getByText(/No allow rules — every agent is currently denied all tools and skills. Add a rule above/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Add rule" }));
    expect(await screen.findByText("Choose the agent this rule allows.")).toBeTruthy();
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("reveals the new key once, copies it, and forgets it on close", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    routes({ "POST /api/v1/principals": (b) => ({ json: { ...PRINCIPAL, ...(b as object), id: "p2", api_key: "key-once" } }) });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await screen.findByRole("table", { name: "Agents" });
    await user.click(screen.getAllByRole("button", { name: "Create agent" })[0]);
    const dlg = await screen.findByRole("dialog");
    await user.type(within(dlg).getByRole("textbox", { name: /Agent id/ }), "triage-bot{Enter}");
    const reveal = await screen.findByRole("alertdialog");
    expect(within(reveal).getByText("API key for “triage-bot”")).toBeTruthy();
    expect((within(reveal).getByRole("textbox", { name: "API key" }) as HTMLInputElement).value).toBe("key-once");
    await user.click(within(reveal).getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith("key-once");
    expect(await within(reveal).findByRole("button", { name: "Copied" })).toBeTruthy();
    await user.click(within(reveal).getByRole("button", { name: "I've stored the key" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(screen.queryByDisplayValue("key-once")).toBeNull();
  });

  it("add: previews the new rule and needs an explicit second click when tools are removed", async () => {
    const user = userEvent.setup();
    const { calls } = routes({
      "POST /api/v1/policy-rules": (b) => ({ json: { ...TOOL_RULE, ...(b as object), id: "r3" } }),
      "POST /api/v1/policy-rules/preview": () => ({ json: previewBody(previewAgent({ added: 1, removed: 1 })) }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    const form = await screen.findByRole("form", { name: "Add rule" });
    await within(form).findByRole("option", { name: "billing-bot" });
    await user.selectOptions(within(form).getByRole("combobox", { name: /Agent/ }), "billing-bot");
    await waitFor(() => expect(document.body.textContent).toContain("billing-bot: +1 −1"));
    expect(callsTo(calls, "POST", `${API}/policy-rules/preview`)[0]?.body).toEqual({
      mode: "create",
      rule: { agentId: "billing-bot", resourceKind: "tool", serverId: null, toolName: null, maxOperation: "read", requiresApproval: false },
    });
    await user.click(within(form).getByRole("button", { name: "Add rule" }));
    expect(callsTo(calls, "POST", `${API}/policy-rules`)).toHaveLength(0);
    await user.click(within(form).getByRole("button", { name: "Add rule anyway (removes 1)" }));
    await waitFor(() => expect(callsTo(calls, "POST", `${API}/policy-rules`)).toHaveLength(1));
  });

  it("edit: renders the impact line and requires a second click when tools are removed", async () => {
    const user = userEvent.setup();
    const { calls } = routes({
      "PATCH /api/v1/policy-rules/r1": (b) => ({ json: { ...TOOL_RULE, ...(b as object) } }),
      "POST /api/v1/policy-rules/preview": () => ({
        json: previewBody(
          previewAgent({ added: 2, removed: 1, added_sample: ["github.list_issues", "github.get_issue"], removed_sample: ["github.delete_repo"] }),
        ),
      }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await user.click(await screen.findByRole("button", { name: "Edit rule billing-bot · tool · github · list_*" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("billing-bot: +2 −1"));
    expect(dialog.textContent).toContain("added github.list_issues, github.get_issue");
    expect(dialog.textContent).toContain("removed github.delete_repo");
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    expect(callsTo(calls, "PATCH", `${API}/policy-rules/r1`)).toHaveLength(0);
    await user.click(within(dialog).getByRole("button", { name: "Save anyway (removes 1)" }));
    await waitFor(() =>
      expect(callsTo(calls, "PATCH", `${API}/policy-rules/r1`)[0]?.body).toEqual({ toolName: "list_*", maxOperation: "read", requiresApproval: false }),
    );
  });

  it("edit: saves in one click when nothing is removed, with today's PATCH body", async () => {
    const user = userEvent.setup();
    const { calls } = routes({ "PATCH /api/v1/policy-rules/r1": (b) => ({ json: { ...TOOL_RULE, ...(b as object) } }) });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await user.click(await screen.findByRole("button", { name: "Edit rule billing-bot · tool · github · list_*" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("billing-bot: no change"));
    expect(within(dialog).queryByRole("button", { name: /Save anyway/ })).toBeNull();
    await user.clear(within(dialog).getByRole("textbox", { name: /Tool name/ }));
    await user.selectOptions(within(dialog).getByRole("combobox", { name: /Operation ceiling/ }), "write");
    await user.click(within(dialog).getByRole("switch", { name: "Requires approval" }));
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    await waitFor(() =>
      expect(callsTo(calls, "PATCH", `${API}/policy-rules/r1`)[0]?.body).toEqual({ toolName: null, maxOperation: "write", requiresApproval: true }),
    );
  });

  it("edit: a skill rule shows the preview note and still saves in one click", async () => {
    const user = userEvent.setup();
    const { calls } = routes({
      "PATCH /api/v1/policy-rules/r2": (b) => ({ json: { ...SKILL_RULE, ...(b as object) } }),
      "POST /api/v1/policy-rules/preview": () => ({ json: { supported: false, note: "skill rules are not previewed yet", truncated: false, agent: null } }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await user.click(await screen.findByRole("button", { name: "Edit rule billing-bot · skill · team-skills · any" }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("skill rules are not previewed yet")).toBeTruthy();
    await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
    await waitFor(() =>
      expect(callsTo(calls, "PATCH", `${API}/policy-rules/r2`)[0]?.body).toEqual({ toolName: null, maxOperation: "read", requiresApproval: true }),
    );
  });

  it("delete: previews the impact and warns when the agent loses its last tool", async () => {
    const user = userEvent.setup();
    const { calls } = routes({
      "DELETE /api/v1/policy-rules/r1": () => ({ status: 204 }),
      "POST /api/v1/policy-rules/preview": () => ({
        json: previewBody(previewAgent({ removed: 1, removed_sample: ["github.list_issues"], leaves_empty: true })),
      }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await user.click(await screen.findByRole("button", { name: "Delete rule billing-bot · tool · github · list_*" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("loses its last 1 permitted tool"));
    expect(dialog.textContent).toContain("loses whatever this rule allowed");
    await user.click(within(dialog).getByRole("button", { name: "Delete rule" }));
    await waitFor(() => expect(callsTo(calls, "DELETE", `${API}/policy-rules/r1`)).toHaveLength(1));
  });

  it("edit: an approval-only change says so instead of no change", async () => {
    const user = userEvent.setup();
    routes({
      "POST /api/v1/policy-rules/preview": () => ({ json: previewBody(previewAgent({ approval_added: 1 })) }),
    });
    renderWithProviders(<PolicyPage />, { route: "/policy" });
    await user.click(await screen.findByRole("button", { name: "Edit rule billing-bot · tool · github · list_*" }));
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog.textContent).toContain("1 now requires approval"));
    expect(dialog.textContent).not.toContain("no change");
  });
});

