# windows-sandbox MCP

An MCP server that turns a GitHub Actions `windows-latest` runner into an
on-demand **Windows sandbox** for AI agents: every tool call boots a fresh,
ephemeral Windows VM (Windows Server 2025, 4 vCPU, 16 GB RAM, admin user,
fast network), runs your PowerShell, and returns the output, exit code,
collected files and optionally a desktop screenshot.

No third-party dependencies — Python 3.10+ standard library only.

## Tools

| Tool | What it does |
| --- | --- |
| `sandbox_exec` | Run a PowerShell command/script. Options: `screenshot`, `collect_glob` (e.g. `*.apk`, `;`-separated patterns) to bring files back. |
| `sandbox_shell` | Run code in `powershell`, `cmd`, `python`, `node` or `bash`. |
| `sandbox_computer` | Operate the desktop like a human: ordered actions — `launch` an app, `click`/`move` the mouse, `type` text, send `key` combos (SendKeys syntax), `wait`, `run` PowerShell — ending with a screenshot. Screen is 1024×768. |
| `sandbox_gui` | Launch a GUI app, optionally type into it, screenshot the result. |
| `sandbox_browse` | Open a URL in maximized Chrome and screenshot it. |
| `sandbox_install` | Install software via Chocolatey or winget, then optionally run a command with it. |
| `sandbox_download` | Download a file from a URL into the VM (size + SHA-256 reported), optionally process it, collect it back. This is how files enter the sandbox. |
| `sandbox_screenshot` | Optionally run a command, then screenshot the desktop. |
| `sandbox_info` | OS / CPU / RAM / disks / GPU / network / screen / top processes / tool versions. |

The working directory inside the VM is `D:\sandbox\work`. To bring files
**in**, download them from a URL inside your command. To get files **out**,
set `collect_glob`; they land in `SANDBOX_OUTPUT_DIR/<run-id>/` locally.

## Setup

1. Create a GitHub repository (public = free standard-runner minutes;
   private = smaller runner and Windows minutes count double).
2. Copy [`workflow/sandbox.yml`](workflow/sandbox.yml) to
   `.github/workflows/sandbox.yml` in that repository.
3. Create a token that can dispatch workflows and read artifacts on the
   repo (fine-grained: Actions read/write, Contents read; or classic
   `repo` + `workflow`).
4. Register the server with your MCP client, e.g.:

```json
{
  "mcpServers": {
    "windows-sandbox": {
      "command": "python3",
      "args": ["/path/to/windows-sandbox-mcp/server.py"],
      "env": {
        "SANDBOX_REPO": "your-name/your-repo",
        "GITHUB_TOKEN": "github_pat_..."
      }
    }
  }
}
```

Optional env: `SANDBOX_WORKFLOW` (default `sandbox.yml`), `SANDBOX_REF`
(default `main`), `SANDBOX_OUTPUT_DIR` (default `./sandbox-output`).

## Remote endpoint (HTTP transport)

For MCP clients that connect to a URL instead of spawning the server:

```bash
SANDBOX_REPO=your-name/your-repo \
GITHUB_TOKEN=github_pat_... \
SANDBOX_HTTP_TOKEN=$(openssl rand -hex 32) \
python3 server.py --http --host 0.0.0.0 --port 8765
```

Clients POST MCP JSON-RPC to `/mcp` with header
`Authorization: Bearer <SANDBOX_HTTP_TOKEN>`. `GET /` is a public health
check (name/version/tool names only). Tool calls are rate-limited to
20/minute per IP.

**Never expose this endpoint without the bearer token.** The server
refuses to bind a non-loopback address unless `SANDBOX_HTTP_TOKEN` is
set: an unauthenticated public endpoint would give the whole internet
arbitrary code execution on your GitHub account. Deploy it on any host
that runs Python (a small VPS, Fly.io, Render, Railway, ...) and put
TLS in front of it (the platform's HTTPS URL usually does this).

## Honest limits

- **Not a persistent machine.** Each call is a fresh VM; nothing survives
  between calls except what you collect. Boot + queue time means roughly
  1–3 minutes before output returns. A single job can run at most
  6 hours (this workflow caps at 120 minutes).
- **No inbound connections, no GPU, no Bluetooth.** It is a build/test
  sandbox, not a VPS: no hosting, no proxies, no mining, no 24/7 loops.
  Use it for CI-style workloads (builds, tests, Windows-only tooling)
  and respect GitHub's Actions terms.
- **Public repo = public everything.** Run inputs (base64 is not
  encryption), logs and artifacts are visible to everyone. Never send
  secrets, credentials or private source code through a public repo.
  Use a private repo for anything sensitive.
- Only people with write access to the repository can dispatch the
  workflow, so the sandbox is not open to the public even when the
  repository is.

## License

MIT
