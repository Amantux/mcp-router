import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { callsTo, mockFetch, renderWithProviders } from "../test/render";
import { BackupPage } from "./BackupPage";

/** A minimal ConfigDocument: the body the page posts is the export verbatim. */
const DOC = {
  schemaVersion: 1,
  exportedAt: "2026-12-01T00:00:00Z",
  servers: [{ name: "github", transport: "streamable-http", endpoint: "https://redacted.invalid/mcp", enabled: true }],
  skillSources: [],
  policyRules: [],
  principals: [],
};

const snapshot = () => new File([JSON.stringify(DOC)], "snapshot.json", { type: "application/json" });

/** The report both the dry run and the apply return; the same shape is the 409 body. */
const report = (dryRun: boolean, onConflict: "abort" | "skip") => ({
  schemaVersion: 1,
  dryRun,
  onConflict,
  counts: { create: 2, update: 0, skip: 1, conflict: 1 },
  decisions: [
    { kind: "server", key: "gitlab", action: "create" },
    { kind: "skillSource", key: "team-skills", action: "create" },
    { kind: "policyRule", key: "claude-desk → gitlab", action: "skip", reason: "unchanged" },
    { kind: "server", key: "github", action: "conflict", reason: "server exists with a different endpoint", fields: ["endpoint"] },
  ],
  credentialsMissing: [{ server: "gitlab", envNames: ["GITLAB_TOKEN"], reason: "the endpoint was redacted in the file" }],
});

afterEach(() => {
  Reflect.deleteProperty(URL, "createObjectURL");
  Reflect.deleteProperty(URL, "revokeObjectURL");
});

describe("BackupPage", () => {
  it("dry-runs the chosen file, shows every conflict and credential gap, then applies with conflicts skipped", async () => {
    const user = userEvent.setup();
    const { calls } = mockFetch({
      "POST /api/v1/config/import": (_body, call) => (call.query.dryRun === "true" ? { json: report(true, "abort") } : { json: report(false, "skip") }),
    });
    renderWithProviders(<BackupPage />);
    // The page says what the file can never carry (idea 351).
    expect(screen.getByText(/Credentials are never imported/)).toBeTruthy();
    expect(screen.getByText(/has to be registered again/)).toBeTruthy();

    await user.upload(screen.getByLabelText("Snapshot file"), snapshot());
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("This is a dry run: nothing has been written yet.");
    expect(dialog.textContent).toContain("It would create 2, update 0 and skip 1, and reports 1 conflict.");
    expect(dialog.textContent).toContain("server github");
    expect(dialog.textContent).toContain("server exists with a different endpoint");
    expect(dialog.textContent).toContain("differing in endpoint");
    expect(dialog.textContent).toContain("GITLAB_TOKEN");
    expect(dialog.textContent).toContain("the endpoint was redacted in the file");
    // The dry run writes nothing and needs no conflict policy.
    expect(callsTo(calls, "POST", "/api/v1/config/import")[0].query).toEqual({ dryRun: "true" });

    await user.click(within(dialog).getByRole("checkbox", { name: "Continue if there are conflicts" }));
    await user.click(within(dialog).getByRole("button", { name: "Apply" }));
    expect(await screen.findByText("Restored the configuration snapshot: created 2, updated 0, skipped 1, conflicts 1")).toBeTruthy();
    const posts = callsTo(calls, "POST", "/api/v1/config/import");
    expect(posts[posts.length - 1].query).toEqual({ dryRun: "false", onConflict: "skip" });
    expect(posts[posts.length - 1].body).toEqual(DOC);
  });

  it("keeps the file after a conflict under abort, then retries through the preview with conflicts skipped", async () => {
    const user = userEvent.setup();
    const { calls } = mockFetch({
      "POST /api/v1/config/import": (_body, call) => {
        if (call.query.onConflict === "skip") return { json: report(false, "skip") };
        return call.query.dryRun === "true" ? { json: report(true, "abort") } : { status: 409, json: report(false, "abort") };
      },
    });
    renderWithProviders(<BackupPage />);
    await user.upload(screen.getByLabelText("Snapshot file"), snapshot());
    let dialog = await screen.findByRole("dialog");
    // Unchecked "continue": the apply goes out with the abort policy and is refused.
    await user.click(within(dialog).getByRole("button", { name: "Apply" }));
    expect(await screen.findByText("Apply the configuration snapshot failed (HTTP 409)")).toBeTruthy();
    await screen.findByLabelText("The snapshot import couldn't be loaded");
    expect(callsTo(calls, "POST", "/api/v1/config/import").at(-1)!.query).toEqual({ dryRun: "false", onConflict: "abort" });

    // The page still holds the chosen file: Retry re-plans it instead of asking for it again.
    await user.click(screen.getByRole("button", { name: "Retry" }));
    dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("checkbox", { name: "Continue if there are conflicts" }));
    await user.click(within(dialog).getByRole("button", { name: "Apply" }));
    expect(await screen.findByText(/Restored the configuration snapshot: created 2/)).toBeTruthy();
  });

  it("downloads the snapshot as a dated JSON file", async () => {
    const { calls } = mockFetch({ "GET /api/v1/config/export": () => ({ text: JSON.stringify(DOC) }) });
    const create = vi.fn(() => "blob:snapshot");
    Object.assign(URL, { createObjectURL: create, revokeObjectURL: vi.fn() });
    let downloaded = "";
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      downloaded = this.download;
    });
    renderWithProviders(<BackupPage />);
    fireEvent.click(screen.getByRole("button", { name: "Download snapshot" }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    expect(create).toHaveBeenCalled();
    expect(downloaded).toMatch(/^mcp-router-config-\d{4}-\d{2}-\d{2}\.json$/);
    expect(callsTo(calls, "GET", "/api/v1/config/export")).toHaveLength(1);
    expect(await screen.findByText("Downloaded the configuration snapshot")).toBeTruthy();
  });
});
