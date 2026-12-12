import { describe, expect, it } from "vitest";

import {
  type Credential,
  NO_GRANTS,
  configErrorText,
  credentialBody,
  emptyMcpForm,
  grantsEntry,
  grantsOf,
  grantsProblem,
  grantsSummary,
  mcpBody,
  mcpFormOf,
  toggled,
} from "./grants";

const cred = (name: string, env_var: string): Credential => ({
  name,
  env_var,
  description: "",
  has_value: true,
  created_at: "",
  updated_at: "",
});

describe("grantsOf / grantsEntry", () => {
  it("reads nothing from an entry without grants", () => {
    expect(grantsOf({ model: "x" })).toEqual(NO_GRANTS);
    expect(grantsOf(undefined)).toEqual(NO_GRANTS);
  });
  it("round-trips a full entry, dropping malformed parts", () => {
    const entry = {
      grants: {
        credentials: ["gh", 3],
        mcp_servers: ["fs"],
        folders: [{ path: "/data", writable: true }, { nope: 1 }],
        network: "host",
      },
    };
    const value = grantsOf(entry);
    expect(value).toEqual({
      credentials: ["gh"],
      mcp_servers: ["fs"],
      folders: [{ path: "/data", writable: true }],
      network: "host",
    });
    expect(grantsEntry(value)).toEqual({
      credentials: ["gh"],
      mcp_servers: ["fs"],
      folders: [{ path: "/data", writable: true }],
      network: "host",
    });
  });
  it("stores nothing for no grants, and drops blank folder rows", () => {
    expect(grantsEntry(NO_GRANTS)).toBeUndefined();
    expect(grantsEntry({ ...NO_GRANTS, folders: [{ path: "  ", writable: false }] })).toBeUndefined();
  });
  it("summarises", () => {
    expect(grantsSummary(NO_GRANTS)).toBe("Nothing granted");
    expect(
      grantsSummary({ credentials: ["a"], mcp_servers: ["b", "c"], folders: [], network: "host" }),
    ).toBe("1 credential · 2 MCP servers · host network");
  });
  it("refuses a relative or empty folder", () => {
    expect(grantsProblem({ ...NO_GRANTS, folders: [{ path: "data", writable: false }] })).toMatch(
      /absolute/,
    );
    expect(grantsProblem({ ...NO_GRANTS, folders: [{ path: "", writable: false }] })).toMatch(
      /path/,
    );
    expect(grantsProblem({ ...NO_GRANTS, folders: [{ path: "~/x", writable: false }] })).toBeNull();
  });
  it("names a refused folder by its row", () => {
    expect(
      configErrorText(
        "agent_overrides.developer.grants.folders.1.path: Value error, granted folder '/x/.ssh' is refused",
      ),
    ).toBe("Folder 2: granted folder '/x/.ssh' is refused");
    expect(configErrorText("plain message")).toBe("Plain message");
  });
  it("toggles", () => {
    expect(toggled(["a"], "b")).toEqual(["a", "b"]);
    expect(toggled(["a", "b"], "a")).toEqual(["b"]);
  });
});

describe("credentialBody", () => {
  it("needs a value to create, keeps the stored one when editing", () => {
    expect(
      credentialBody({ name: "gh", envVar: "GITHUB_TOKEN", description: "", value: "" }, true),
    ).toEqual({ error: "A new credential needs its value." });
    expect(
      credentialBody({ name: "gh", envVar: "GITHUB_TOKEN", description: " ci ", value: "" }, false),
    ).toEqual({ body: { env_var: "GITHUB_TOKEN", description: "ci" } });
  });
  it("refuses a malformed name or variable", () => {
    expect("error" in credentialBody({ name: "Bad Name", envVar: "A", description: "", value: "v" }, true)).toBe(true);
    expect("error" in credentialBody({ name: "ok", envVar: "lower", description: "", value: "v" }, true)).toBe(true);
  });
});

describe("mcpBody", () => {
  it("builds a local server from its lines", () => {
    const out = mcpBody(
      {
        ...emptyMcpForm(),
        name: "fs",
        command: "npx\n-y\n@scope/server\n",
        environment: "ROOT=/data\nTOKEN={env:GITHUB_TOKEN}",
        credentials: ["gh"],
      },
      true,
      [cred("gh", "GITHUB_TOKEN")],
    );
    expect(out).toEqual({
      body: {
        name: "fs",
        kind: "local",
        description: "",
        credentials: ["gh"],
        command: ["npx", "-y", "@scope/server"],
        environment: { ROOT: "/data", TOKEN: "{env:GITHUB_TOKEN}" },
      },
    });
  });
  it("refuses an {env:VAR} of a credential the server does not list", () => {
    const out = mcpBody(
      { ...emptyMcpForm(), name: "r", kind: "remote", url: "https://m.example/mcp", headers: "Authorization: Bearer {env:GITHUB_TOKEN}" },
      true,
      [cred("gh", "GITHUB_TOKEN")],
    );
    expect("error" in out && out.error).toMatch(/GITHUB_TOKEN/);
  });
  it("refuses a remote server without a URL, and malformed lines", () => {
    expect("error" in mcpBody({ ...emptyMcpForm(), name: "r", kind: "remote" }, true, [])).toBe(true);
    expect("error" in mcpBody({ ...emptyMcpForm(), name: "l", command: "x", environment: "no-equals" }, true, [])).toBe(true);
  });
  it("round-trips a stored server through the form", () => {
    const form = mcpFormOf({
      name: "r",
      description: "d",
      kind: "remote",
      command: [],
      url: "https://m.example/mcp",
      environment: {},
      headers: { Authorization: "Bearer {env:T}" },
      credentials: ["t"],
      created_at: "",
      updated_at: "",
    });
    expect(form.headers).toBe("Authorization: Bearer {env:T}");
    expect(mcpBody(form, false, [cred("t", "T")])).toEqual({
      body: {
        kind: "remote",
        description: "d",
        credentials: ["t"],
        url: "https://m.example/mcp",
        headers: { Authorization: "Bearer {env:T}" },
      },
    });
  });
});
