// Agent Studio → an agent → Grants: which credentials, MCP servers, folders and network the
// agent's workers get beyond their worktree and model. Every agent starts with none.

import { useEffect, useId, useState } from "react";
import { api } from "../api";
import {
  type AgentGrantsValue,
  type Credential,
  type McpServer,
  type Network,
  grantsSummary,
  toggled,
} from "../grants";
import { Button, input } from "../ui";

export function AgentGrantsEditor({
  agent,
  value,
  onChange,
}: {
  agent: string;
  value: AgentGrantsValue;
  onChange: (next: AgentGrantsValue) => void;
}) {
  const uid = useId();
  const [credentials, setCredentials] = useState<Credential[] | null>(null);
  const [servers, setServers] = useState<McpServer[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    Promise.all([api.listCredentials(), api.listMcpServers()]).then(
      ([c, s]) => {
        if (!live) return;
        setCredentials(c);
        setServers(s);
      },
      (e: unknown) => live && setLoadError(e instanceof Error ? e.message : String(e)),
    );
    return () => {
      live = false;
    };
  }, []);

  // A grant whose registry entry is gone still shows, so it can be removed.
  const credentialNames = [
    ...(credentials ?? []).map((c) => c.name),
    ...value.credentials.filter((n) => !(credentials ?? []).some((c) => c.name === n)),
  ];
  const serverNames = [
    ...(servers ?? []).map((s) => s.name),
    ...value.mcp_servers.filter((n) => !(servers ?? []).some((s) => s.name === n)),
  ];
  const envOf = (name: string) => credentials?.find((c) => c.name === name)?.env_var;
  const missing = (name: string, list: { name: string }[] | null) =>
    list !== null && !list.some((x) => x.name === name);

  return (
    <fieldset className="space-y-2.5 border-t border-zinc-800 pt-2.5">
      <legend className="sr-only">Grants of {agent}</legend>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-[11px] font-semibold text-zinc-300">Grants</span>
        <span className="text-[11px] text-zinc-400">{grantsSummary(value)}</span>
      </div>
      <p className="text-[11px] text-zinc-400">
        What this agent's workers get beyond their worktree. Add entries in Settings → Credentials
        and Settings → MCP servers. A grant that is missing when the agent runs stops its step.
      </p>
      {loadError && (
        <p role="alert" className="text-[11px] text-rose-300">
          Could not load the registries: {loadError}
        </p>
      )}

      <div role="group" aria-labelledby={`${uid}-cred`} className="space-y-1">
        <span id={`${uid}-cred`} className="block text-[11px] text-zinc-400">
          Credentials (as environment variables)
        </span>
        {credentials !== null && credentialNames.length === 0 ? (
          <p className="text-[11px] text-zinc-500">None in the registry yet.</p>
        ) : (
          <div className="flex flex-wrap gap-x-3 gap-y-0.5">
            {credentialNames.map((name) => (
              <label key={name} className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-zinc-300">
                <input
                  type="checkbox"
                  checked={value.credentials.includes(name)}
                  onChange={() => onChange({ ...value, credentials: toggled(value.credentials, name) })}
                />
                {name}
                {envOf(name) && (
                  <code className="font-mono text-[11px] text-zinc-500">${envOf(name)}</code>
                )}
                {missing(name, credentials) && (
                  <span className="text-[11px] text-amber-300">not in the registry</span>
                )}
              </label>
            ))}
          </div>
        )}
      </div>

      <div role="group" aria-labelledby={`${uid}-mcp`} className="space-y-1">
        <span id={`${uid}-mcp`} className="block text-[11px] text-zinc-400">
          MCP servers (opencode workers; each brings its own credentials)
        </span>
        {servers !== null && serverNames.length === 0 ? (
          <p className="text-[11px] text-zinc-500">None in the registry yet.</p>
        ) : (
          <div className="flex flex-wrap gap-x-3 gap-y-0.5">
            {serverNames.map((name) => (
              <label key={name} className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-zinc-300">
                <input
                  type="checkbox"
                  checked={value.mcp_servers.includes(name)}
                  onChange={() => onChange({ ...value, mcp_servers: toggled(value.mcp_servers, name) })}
                />
                {name}
                {missing(name, servers) && (
                  <span className="text-[11px] text-amber-300">not in the registry</span>
                )}
              </label>
            ))}
          </div>
        )}
      </div>

      <div role="group" aria-labelledby={`${uid}-dirs`} className="space-y-1">
        <span id={`${uid}-dirs`} className="block text-[11px] text-zinc-400">
          Folders of this computer shown in its sandbox
        </span>
        {value.folders.map((f, i) => (
          <div key={i} className="flex flex-wrap items-center gap-2">
            <input
              className={`${input} min-w-0 flex-1 font-mono text-xs`}
              value={f.path}
              placeholder="/srv/company-docs"
              aria-label={`Folder ${i + 1} path`}
              spellCheck={false}
              onChange={(e) =>
                onChange({
                  ...value,
                  folders: value.folders.map((g, j) => (j === i ? { ...g, path: e.target.value } : g)),
                })
              }
            />
            <label className="inline-flex min-h-[28px] items-center gap-1.5 text-xs text-zinc-300">
              <input
                type="checkbox"
                checked={f.writable}
                onChange={() =>
                  onChange({
                    ...value,
                    folders: value.folders.map((g, j) => (j === i ? { ...g, writable: !g.writable } : g)),
                  })
                }
              />
              Writable
            </label>
            <Button
              size="sm"
              variant="ghost"
              aria-label={`Remove folder ${i + 1}`}
              onClick={() => onChange({ ...value, folders: value.folders.filter((_, j) => j !== i) })}
            >
              Remove
            </Button>
          </div>
        ))}
        {value.folders.length < 20 && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => onChange({ ...value, folders: [...value.folders, { path: "", writable: false }] })}
          >
            Add folder
          </Button>
        )}
        <p className="text-[11px] text-zinc-500">
          Read-only unless ticked. Your home folder, its key folders (.ssh, cloud logins) and
          Conclave's own data are refused.
        </p>
      </div>

      <label className="block space-y-1">
        <span className="block text-[11px] text-zinc-400">Network</span>
        <select
          className={`${input} text-xs`}
          value={value.network}
          onChange={(e) => onChange({ ...value, network: e.target.value as Network })}
        >
          <option value="">The project's (execution.sandbox_network)</option>
          <option value="isolated">Isolated: the internet, not this computer's services</option>
          <option value="host">Host: also this computer's local services</option>
        </select>
      </label>
    </fieldset>
  );
}
