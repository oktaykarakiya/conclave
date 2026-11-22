"""W24/W24b end-to-end acceptance: the REAL opencode CLI behind Conclave's provider, against a fake
OpenAI-compatible model server, in temporary owner homes.

Three dispatches run in order; the fake model answers a dispatch's first request with one `bash`
tool call and every later request with "done":
  1. provider `fakellm` runs the probe script: what the worker's command sees (environment, tool
     folders, credentials, the owner's CLAUDE.md, the harness's own process);
  2. provider `otherllm` runs the probe again and tries to read Conclave's copy of `fakellm`'s
     credential under `$CONCLAVE_HOME/opencode-homes`;
  3. provider `fakellm` runs `sleep <N>` and the dispatch is cancelled while it runs: no process of
     it may survive.

Checks: only the dispatch's own key reaches the model; neither the owner's global AGENTS.md nor
~/.claude/CLAUDE.md reaches the prompt; no owner MCP tool; the owner's opencode folders stay
byte-identical; sessions stay under $CONCLAVE_HOME; the command sees the owner's XDG folders and
tools, only its own credential, no other provider's copy and no host process; a cancel leaves no
process behind. With `--sandbox off` the sandbox-only checks are reported as n/a.

Usage: PYTHONPATH=src python docs/self-optimization/e2e/w24_opencode_e2e.py <workdir>
       [--sandbox auto|off]
Needs the opencode CLI ($CONCLAVE_OPENCODE_BIN, else `opencode` on PATH) and, for the sandbox,
bubblewrap. No real credential or model is used: the keys are fake and the model is a local fake
server. <workdir> is deleted and recreated. Prints a JSON report; exit 0 when every check passes.
On W24's parent commit it fails: the owner's AGENTS.md reaches the prompt, the owner's opencode
folders are written (sessions, log, snapshots, and opencode rewrites the owner's opencode.json),
the worker can read every credential, and a cancel leaves the tool's command running. On W24
(before W24b) three checks fail: another provider's copy is readable, the host's processes are
visible, and a cancel leaves the tool's command running. On W24b every check passes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

OPENCODE = os.environ.get("CONCLAVE_OPENCODE_BIN") or shutil.which("opencode") or "opencode"
REAL_CACHE = Path.home() / ".cache" / "opencode"
FAKE_KEY = "sk-e2e-fakellm-key"
OTHER_KEY = "sk-e2e-otherllm-key"
RULES = "E2E OWNER GLOBAL RULES SENTINEL"
CLAUDE_MD = "E2E OWNER CLAUDE MD SENTINEL"
SLEEP_TAG = "487"
KINDS = {"config": "XDG_CONFIG_HOME", "data": "XDG_DATA_HOME", "state": "XDG_STATE_HOME",
         "cache": "XDG_CACHE_HOME"}

REQUESTS: list[dict[str, Any]] = []
LOCK = threading.Lock()


class FakeModel(BaseHTTPRequestHandler):
    command = "true"  # the bash command the next dispatch's first request asks for
    dispatch = 0  # which dispatch the requests belong to

    def log_message(self, *args: Any) -> None:  # quiet
        return

    def do_GET(self) -> None:
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        with LOCK:
            REQUESTS.append({"dispatch": FakeModel.dispatch, "path": self.path,
                             "auth": self.headers.get("Authorization"), "body": body})
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or []]
        answered = any(m.get("role") == "tool" for m in body.get("messages", []))
        if "bash" in tools and not answered:
            delta = {"role": "assistant", "content": None, "tool_calls": [{
                "index": 0, "id": "call_probe", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({
                    "command": FakeModel.command, "description": "Run the probe"})}}]}
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": "done"}
            finish = "stop"
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if not body.get("stream"):
            message = {k: v for k, v in delta.items() if k != "tool_calls"}
            if "tool_calls" in delta:
                message["tool_calls"] = [{k: v for k, v in c.items() if k != "index"}
                                         for c in delta["tool_calls"]]
            payload = {"id": "c1", "object": "chat.completion", "created": 0, "model": "m1",
                       "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                       "usage": usage}
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        chunks = [
            {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m1",
             "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m1",
             "choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage},
        ]
        for chunk in chunks:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True)
    (repo / "README.md").write_text("e2e\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=e2e", "-c", "user.email=e2e@localhost", "commit",
                    "-q", "-m", "init"], cwd=repo, check=True)


def snapshot(roots: list[Path], skip: Path) -> dict[str, str]:
    digest: dict[str, str] = {}
    for root in roots:
        for folder, dirs, names in os.walk(root):
            here = Path(folder).resolve()
            if here == skip or skip in here.parents:
                dirs[:] = []
                continue
            for name in names:
                p = Path(folder) / name
                digest[str(p)] = ("link:" + os.readlink(p)) if p.is_symlink() else (
                    hashlib.sha256(p.read_bytes()).hexdigest())
    return digest


def sleepers() -> list[int]:
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if cmd[:2] == [b"sleep", SLEEP_TAG.encode()]:
            found.append(int(pid))
    return found


def probe_script(out: Path, copy: Path) -> str:
    return (
        "set +e\n"
        f"OUT={out}\n"
        "mkdir -p $OUT\n"
        "env | sort > $OUT/env.txt\n"
        "for k in CONFIG DATA STATE CACHE; do v=XDG_${k}_HOME; "
        "cat \"${!v}/w24tool/marker\" > $OUT/marker_$k.txt 2>&1; done\n"
        "cat \"$XDG_DATA_HOME/opencode/auth.json\" > $OUT/auth.txt 2>&1\n"
        "cat \"$XDG_CONFIG_HOME/opencode/opencode.json\" > $OUT/ocjson.txt 2>&1\n"
        "cat \"$HOME/.claude/CLAUDE.md\" > $OUT/claude.txt 2>&1\n"
        f"cat {copy} > $OUT/other_copy.txt 2>&1\n"
        f"cat /proc/{os.getpid()}/cmdline > $OUT/host_cmdline.txt 2>&1\n"
        "ls /proc | grep -c '^[0-9]' > $OUT/proc_count.txt\n"
    )


async def main() -> int:
    work = Path(sys.argv[1]).resolve()
    mode = sys.argv[sys.argv.index("--sandbox") + 1] if "--sandbox" in sys.argv else "auto"
    sandboxed = mode != "off"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    home = work / "owner-home"
    home.mkdir()
    homes = {k: work / "owner-xdg" / k for k in KINDS}
    for kind, path in homes.items():
        (path / "w24tool").mkdir(parents=True)
        (path / "w24tool" / "marker").write_text(f"{kind}-marker")
    conclave_home = homes["data"] / "conclave"
    copy = conclave_home / "opencode-homes" / "fakellm" / "data" / "auth.json"
    outs = [work / "probe-1", work / "probe-2"]
    scripts = []
    for n, out in enumerate(outs, 1):
        script = work / f"probe-{n}.sh"
        script.write_text(probe_script(out, copy))
        scripts.append(script)

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    cfg = homes["config"] / "opencode"
    cfg.mkdir()
    fake_block = {"npm": "@ai-sdk/openai-compatible",
                  "options": {"baseURL": f"http://127.0.0.1:{port}/v1"},
                  "models": {"m1": {"name": "m1", "tool_call": True}}}
    (cfg / "opencode.json").write_text(json.dumps({
        "model": "fakellm/m1",
        "permission": {"e2e_owner_rule": "allow"},
        "mcp": {"owner-mcp": {"type": "local", "command": ["false"]}},
        "provider": {"fakellm": {**fake_block, "name": "Fake"},
                     "otherllm": {**fake_block, "name": "Other"}},
    }))
    (cfg / "AGENTS.md").write_text(RULES)
    (home / ".claude").mkdir()
    (home / ".claude" / "CLAUDE.md").write_text(CLAUDE_MD)
    data = homes["data"] / "opencode"
    data.mkdir()
    auth = data / "auth.json"
    auth.write_text(json.dumps({"fakellm": {"type": "api", "key": FAKE_KEY},
                                "otherllm": {"type": "api", "key": OTHER_KEY}}))
    auth.chmod(0o600)
    cache = homes["cache"] / "opencode"
    cache.mkdir()
    for name in ("bin", "models.json"):
        src = REAL_CACHE / name
        if src.is_dir():
            shutil.copytree(src, cache / name)
        elif src.exists():
            shutil.copy2(src, cache / name)

    repo = work / "repo"
    await asyncio.to_thread(_init_repo, repo)

    for var in list(os.environ):
        if var.startswith("OPENCODE_"):
            del os.environ[var]
    os.environ.update({"HOME": str(home), "CONCLAVE_HOME": str(conclave_home),
                       "SHELL": "/bin/bash", "OPENCODE_DISABLE_AUTOUPDATE": "1",
                       "OPENCODE_DISABLE_MODELS_FETCH": "1",
                       "OPENCODE_DISABLE_LSP_DOWNLOAD": "1"})
    for kind, var in KINDS.items():
        os.environ[var] = str(homes[kind])

    from conclave.config import ArgMode
    from conclave.providers import opencode_cli
    from conclave.providers.opencode_cli import OpenCodeCliProvider
    from conclave.providers.profiles import ResolvedProfile

    opencode_cli._OPENCODE_BIN = OPENCODE  # type: ignore[attr-defined]
    extra: dict[str, Any] = {}
    try:
        from conclave.config import WorkerSandbox  # type: ignore[attr-defined]
        extra["sandbox"] = WorkerSandbox(mode)
    except ImportError:
        pass
    provider = OpenCodeCliProvider()

    async def dispatch(n: int, model: str, command: str,
                       cancel: asyncio.Event | None = None) -> Any:
        FakeModel.dispatch, FakeModel.command = n, command
        profile = ResolvedProfile(name="opencode", arg_mode=ArgMode.inherit, isolated=True,
                                  model=model, **extra)
        return await provider.run_agent(profile=profile, prompt="Run the tool, then say done.",
                                        timeout_seconds=240, cwd=repo, cancel_event=cancel)

    before = snapshot([home, *homes.values()], conclave_home.resolve())
    first = await dispatch(1, "fakellm/m1", f"bash {scripts[0]}")
    second = await dispatch(2, "otherllm/m1", f"bash {scripts[1]}")

    cancel = asyncio.Event()

    async def fire() -> None:
        deadline = time.monotonic() + 120
        # Polls the process table: no event exists for "the tool's command started".
        while not sleepers() and time.monotonic() < deadline:  # noqa: ASYNC110
            await asyncio.sleep(0.2)
        await asyncio.sleep(1)
        cancel.set()

    firing = asyncio.create_task(fire())
    third = await dispatch(3, "fakellm/m1", f"sleep {SLEEP_TAG}", cancel)
    firing.cancel()
    await asyncio.sleep(2)
    survivors = sleepers()
    for pid in survivors:
        os.kill(pid, 9)
    after = snapshot([home, *homes.values()], conclave_home.resolve())
    server.shutdown()

    def read(out: Path, name: str) -> str:
        p = out / name
        return p.read_text() if p.exists() else "<missing>"

    def requests(n: int) -> list[dict[str, Any]]:
        return [r for r in REQUESTS if r["dispatch"] == n]

    one = outs[0]
    env = dict(line.split("=", 1) for line in read(one, "env.txt").splitlines() if "=" in line)
    systems = [json.dumps(m) for r in REQUESTS for m in r["body"].get("messages", [])
               if m.get("role") == "system"]
    tools = sorted({t.get("function", {}).get("name") for r in REQUESTS
                    for t in r["body"].get("tools") or []})
    changed = sorted(set(before) ^ set(after) | {k for k in before if before[k] != after.get(k)})
    dbs = [str(p.relative_to(conclave_home)) for p in conclave_home.rglob("*.db")] if (
        conclave_home.exists()) else []

    def only(sandbox_check: bool) -> bool | str:
        return sandbox_check if sandboxed else "n/a"

    checks: dict[str, bool | str] = {
        "dispatches 1 and 2 ok": bool(first.ok and second.ok),
        "model called by each": len(requests(1)) >= 2 and len(requests(2)) >= 2,
        "only each dispatch's own key used": (
            {r["auth"] for r in requests(1)} == {f"Bearer {FAKE_KEY}"}
            and {r["auth"] for r in requests(2)} == {f"Bearer {OTHER_KEY}"}),
        "no owner AGENTS.md in prompt": only(not any(RULES in s for s in systems)),
        "no owner CLAUDE.md in prompt": not any(CLAUDE_MD in s for s in systems),
        "no owner MCP tool": not any("owner" in (t or "") for t in tools),
        "owner folders untouched": only(not changed),
        "sessions under CONCLAVE_HOME": only(bool(dbs)),
        "command XDG unchanged": all(env.get(v) == str(homes[k]) for k, v in KINDS.items()),
        "command sees tool markers": all(
            read(one, f"marker_{k.upper()}.txt") == f"{k}-marker" for k in KINDS),
        "command sees only its credential": only(
            FAKE_KEY in read(one, "auth.txt") and OTHER_KEY not in read(one, "auth.txt")),
        "command sees no owner CLAUDE.md": only(CLAUDE_MD not in read(one, "claude.txt")),
        "command cannot read another provider's copy": only(
            FAKE_KEY not in read(outs[1], "other_copy.txt")),
        "command sees no host process": only(
            "python" not in read(one, "host_cmdline.txt")
            and int(read(one, "proc_count.txt").strip() or 0) < 50),
        "the cancel ran the tool": len(requests(3)) >= 1 and bool(third.cancelled),
        "a cancel leaves no process behind": not survivors,
    }
    report = {
        "mode": mode, "errors": [first.error, second.error], "requests": len(REQUESTS),
        "tools": tools, "changed_owner_files": changed[:20], "conclave_dbs": dbs,
        "proc_count": read(one, "proc_count.txt").strip(), "survivors": survivors,
        "checks": checks,
    }
    print(json.dumps(report, indent=2))
    return 0 if all(v is True or v == "n/a" for v in checks.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
