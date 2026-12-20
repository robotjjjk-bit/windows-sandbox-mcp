#!/usr/bin/env python3
"""windows-sandbox MCP server.

Turns a GitHub Actions `windows-latest` runner into an on-demand Windows
sandbox for MCP clients (Muse, Muse, Cursor, ...).

Every tool call dispatches one workflow run on a fresh, ephemeral Windows
VM, waits for it, downloads the result artifact, and returns the command
output, exit code, collected files and (optionally) a desktop screenshot.

Configuration (environment variables):
  SANDBOX_REPO       owner/repo that hosts .github/workflows/sandbox.yml
  SANDBOX_WORKFLOW   workflow file name        (default: sandbox.yml)
  SANDBOX_REF        branch to dispatch on     (default: main)
  SANDBOX_OUTPUT_DIR where collected files land (default: ./sandbox-output)
  GITHUB_TOKEN       token with Actions read/write + Contents read on the repo
  SANDBOX_HELPER     alternative to GITHUB_TOKEN: path to a helper script
                     exposing dispatch/runs/run/artifacts/download-artifact
                     subcommands (used by Muse's credential vault)

No third-party dependencies: Python 3.10+ standard library only.

Use it for builds, tests and Windows-only tooling (CI-style workloads).
It is not a persistent server: each call is a fresh VM, there are no
inbound connections, and state does not survive the call. In a public
repository, run inputs, logs and artifacts are visible to everyone --
never send secrets or private data through it.
"""

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

REPO = os.environ.get("SANDBOX_REPO", "")
WORKFLOW = os.environ.get("SANDBOX_WORKFLOW", "sandbox.yml")
REF = os.environ.get("SANDBOX_REF", "main")
OUTPUT_DIR = os.environ.get("SANDBOX_OUTPUT_DIR", "sandbox-output")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
HELPER = os.environ.get("SANDBOX_HELPER", "")
API = "https://api.github.com"
POLL_SECONDS = 10
MAX_WAIT_SECONDS = 2 * 60 * 60
MAX_OUTPUT_CHARS = 20000


# ---------------------------------------------------------------- GitHub I/O

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(method, path, body=None):
    """Direct GitHub REST call using GITHUB_TOKEN."""
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "windows-sandbox-mcp")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=60) as resp:
            if resp.status == 204:
                return {"status": 204}
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:1000]
        raise RuntimeError(f"GitHub API {method} {path} -> {e.code}: {detail}")


def helper(*args):
    """Call the external helper script; it prints one JSON object."""
    proc = subprocess.run(
        [sys.executable, HELPER, *args],
        capture_output=True, text=True, timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"helper {' '.join(args[:2])} failed: {proc.stdout[:500]} {proc.stderr[:500]}")
    return json.loads(proc.stdout)


def gh_dispatch(inputs):
    if HELPER:
        return helper("dispatch", REPO, WORKFLOW, REF, json.dumps(inputs))
    return api("POST", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
               {"ref": REF, "inputs": inputs})


def gh_runs():
    if HELPER:
        return helper("runs", REPO, WORKFLOW)["runs"]
    data = api("GET", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=5")
    return [{"id": r["id"], "status": r["status"], "conclusion": r["conclusion"],
             "created_at": r["created_at"], "html_url": r["html_url"]}
            for r in data.get("workflow_runs", [])]


def gh_run(run_id):
    if HELPER:
        return helper("run", REPO, str(run_id))
    r = api("GET", f"/repos/{REPO}/actions/runs/{run_id}")
    return {"id": r["id"], "status": r["status"], "conclusion": r["conclusion"],
            "html_url": r["html_url"]}


def gh_artifacts(run_id):
    if HELPER:
        return helper("artifacts", REPO, str(run_id))["artifacts"]
    data = api("GET", f"/repos/{REPO}/actions/runs/{run_id}/artifacts")
    return [{"id": a["id"], "name": a["name"], "size_in_bytes": a.get("size_in_bytes")}
            for a in data.get("artifacts", [])]


def gh_download_artifact(artifact_id):
    if HELPER:
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            path = tmp.name
        try:
            helper("download-artifact", REPO, str(artifact_id), path)
            with open(path, "rb") as f:
                return f.read()
        finally:
            os.unlink(path)
    req = urllib.request.Request(f"{API}/repos/{REPO}/actions/artifacts/{artifact_id}/zip")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "windows-sandbox-mcp")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise RuntimeError(f"artifact download -> {e.code}")
        # Follow the signed URL without the auth header.
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as resp:
            return resp.read()


# ---------------------------------------------------------------- sandbox run

def sandbox_run(command, screenshot=False, collect_glob=""):
    if not REPO:
        raise RuntimeError("SANDBOX_REPO is not set (expected owner/repo)")
    if not TOKEN and not HELPER:
        raise RuntimeError("set GITHUB_TOKEN (or SANDBOX_HELPER) for the sandbox server")

    before = {r["id"] for r in gh_runs()}
    inputs = {
        "command_b64": base64.b64encode(command.encode()).decode(),
        "screenshot": "true" if screenshot else "false",
        "collect_glob": collect_glob or "",
    }
    gh_dispatch(inputs)

    # The dispatch endpoint returns no run id; find the new run by diffing.
    run = None
    deadline = time.time() + 180
    while time.time() < deadline:
        for r in gh_runs():
            if r["id"] not in before:
                run = r
                break
        if run:
            break
        time.sleep(5)
    if not run:
        raise RuntimeError("dispatched, but the new run never appeared")

    run_id = run["id"]
    deadline = time.time() + MAX_WAIT_SECONDS
    while True:
        run = gh_run(run_id)
        if run["status"] == "completed":
            break
        if time.time() > deadline:
            raise RuntimeError(f"run {run_id} still {run['status']} after "
                               f"{MAX_WAIT_SECONDS // 60} min: {run['html_url']}")
        time.sleep(POLL_SECONDS)

    result = {"run_id": run_id, "run_url": run["html_url"],
              "conclusion": run["conclusion"], "exit_code": None,
              "output": "", "files": [], "screenshot_png_b64": None}

    artifacts = gh_artifacts(run_id)
    if artifacts:
        blob = gh_download_artifact(artifacts[0]["id"])
        out_dir = os.path.join(OUTPUT_DIR, str(run_id))
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for name in zf.namelist():
                data = zf.read(name)
                base = os.path.basename(name)
                if base == "output.txt":
                    text = data.decode("utf-8", "replace")
                    result["output"] = re.sub(r"\x1b\[[0-9;]*m", "", text)
                elif base == "exit_code.txt":
                    try:
                        result["exit_code"] = int(data.decode().strip())
                    except ValueError:
                        pass
                elif base == "screenshot.png":
                    result["screenshot_png_b64"] = base64.b64encode(data).decode()
                    os.makedirs(out_dir, exist_ok=True)
                    with open(os.path.join(out_dir, base), "wb") as f:
                        f.write(data)
                    result["files"].append(os.path.join(out_dir, base))
                elif "/files/" in name or name.startswith("files/"):
                    os.makedirs(out_dir, exist_ok=True)
                    dest = os.path.join(out_dir, base)
                    with open(dest, "wb") as f:
                        f.write(data)
                    result["files"].append(dest)
    return result


def format_result(result):
    output = result["output"]
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n... [truncated]"
    lines = [
        f"run: {result['run_url']}",
        f"conclusion: {result['conclusion']}  exit_code: {result['exit_code']}",
    ]
    if result["files"]:
        lines.append("files: " + ", ".join(result["files"]))
    lines.append("--- output ---")
    lines.append(output if output else "(no output)")
    return "\n".join(lines)


# ------------------------------------------------------- command builders
# Every tool below is compiled server-side into one PowerShell script that
# the generic workflow executor runs on the VM. No extra workflow needed.

def ps_quote(text):
    """Single-quote a string for PowerShell."""
    return "'" + str(text).replace("'", "''") + "'"


def b64(text):
    return base64.b64encode(text.encode()).decode()


def shell_command(shell, command):
    """Wrap code for cmd / python / node / bash via a base64 temp file,
    so quoting can never break the outer PowerShell script."""
    if shell == "powershell":
        return command
    ext = {"cmd": "bat", "python": "py", "node": "js", "bash": "sh"}[shell]
    runner = {"cmd": "cmd /c", "python": "python", "node": "node",
              "bash": "bash"}[shell]
    return (
        f"$code = [Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{b64(command)}'))\n"
        f"$code | Out-File -Encoding utf8 sandbox_code.{ext}\n"
        f"& {runner} sandbox_code.{ext}\n"
        f"exit $LASTEXITCODE\n"
    )


SENDKEYS_SPECIAL = "+^%~(){}[]"


def sendkeys_escape(text):
    out = []
    for ch in text:
        if ch in SENDKEYS_SPECIAL:
            out.append("{" + ch + "}")
        elif ch == "\n":
            out.append("{ENTER}")
        elif ch == "\t":
            out.append("{TAB}")
        else:
            out.append(ch)
    return "".join(out)


COMPUTER_PREAMBLE = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class SandboxInput {
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(
    uint flags, uint dx, uint dy, uint data, UIntPtr extra);
}
"@
function Click-Mouse([int]$x, [int]$y, [string]$button = 'left', [int]$times = 1) {
  [SandboxInput]::SetCursorPos($x, $y) | Out-Null
  Start-Sleep -Milliseconds 250
  $down = if ($button -eq 'right') { 0x0008 } else { 0x0002 }
  $up   = if ($button -eq 'right') { 0x0010 } else { 0x0004 }
  for ($i = 0; $i -lt $times; $i++) {
    [SandboxInput]::mouse_event($down, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 80
    [SandboxInput]::mouse_event($up, 0, 0, 0, [UIntPtr]::Zero)
    Start-Sleep -Milliseconds 200
  }
  Write-Host "clicked $button x$times at ($x,$y)"
}
"""


def computer_command(actions):
    """Compile a list of GUI actions into one PowerShell script."""
    lines = [COMPUTER_PREAMBLE]
    for a in actions:
        kind = a.get("type", "")
        if kind == "launch":
            args = a.get("args", "")
            wait = float(a.get("wait_seconds", 5))
            if args:
                lines.append(
                    f"Start-Process {ps_quote(a['app'])} "
                    f"-ArgumentList {ps_quote(args)}")
            else:
                lines.append(f"Start-Process {ps_quote(a['app'])}")
            lines.append(f"Write-Host 'launched {a['app']}'")
            lines.append(f"Start-Sleep -Seconds {wait}")
        elif kind == "click":
            lines.append(f"Click-Mouse {int(a['x'])} {int(a['y'])} "
                         f"{ps_quote(a.get('button', 'left'))} "
                         f"{int(a.get('times', 1))}")
        elif kind == "move":
            lines.append(f"[SandboxInput]::SetCursorPos({int(a['x'])}, {int(a['y'])}) | Out-Null")
        elif kind == "type":
            lines.append("[System.Windows.Forms.SendKeys]::SendWait("
                         f"{ps_quote(sendkeys_escape(a['text']))})")
            lines.append("Start-Sleep -Milliseconds 300")
        elif kind == "key":
            # SendKeys syntax, e.g. {ENTER}, {TAB}, ^s (Ctrl+S), %{F4} (Alt+F4)
            lines.append("[System.Windows.Forms.SendKeys]::SendWait("
                         f"{ps_quote(a['keys'])})")
            lines.append("Start-Sleep -Milliseconds 300")
        elif kind == "wait":
            lines.append(f"Start-Sleep -Seconds {float(a.get('seconds', 1))}")
        elif kind == "run":
            lines.append(a["command"])
        else:
            raise RuntimeError(f"unknown computer action type: {kind!r}")
    lines.append("Write-Host 'computer actions done'")
    return "\n".join(lines)


def install_command(package, manager, then_command):
    if manager == "winget":
        lines = [f"winget install --id {ps_quote(package)} --exact "
                 f"--accept-source-agreements --accept-package-agreements "
                 f"--silent"]
    else:  # choco
        lines = [f"choco install {ps_quote(package)} -y --no-progress"]
    lines.append(f"Write-Host 'installed {package} via {manager}'")
    if then_command:
        lines.append(then_command)
    return "\n".join(lines)


def download_command(url, filename, then_command):
    lines = [
        f"Invoke-WebRequest -Uri {ps_quote(url)} -OutFile {ps_quote(filename)}",
        f"$f = Get-Item {ps_quote(filename)}",
        'Write-Host "downloaded $($f.Name) $($f.Length) bytes"',
        'Write-Host "sha256 $((Get-FileHash $f.FullName -Algorithm SHA256).Hash)"',
    ]
    if then_command:
        lines.append(then_command)
    return "\n".join(lines)


def browse_command(url, wait_seconds):
    return "\n".join([
        "$chrome = @("
        "'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',"
        "'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe'"
        ") | Where-Object { Test-Path $_ } | Select-Object -First 1",
        "if (-not $chrome) { throw 'Chrome not found on this image' }",
        f"Start-Process $chrome -ArgumentList {ps_quote('--start-maximized ' + url)}",
        f"Start-Sleep -Seconds {float(wait_seconds)}",
        f"Write-Host 'opened {url}'",
    ])


# ---------------------------------------------------------------- MCP protocol

TOOLS = [
    {
        "name": "sandbox_exec",
        "description": (
            "Run a PowerShell command/script on a fresh ephemeral Windows VM "
            "(GitHub Actions windows-latest: 4 vCPU, 16 GB RAM, Windows "
            "Server 2025, admin, fast network, no GPU). Working directory "
            "is D:\\sandbox\\work. Download files from URLs inside the "
            "command; collect results with collect_glob (semicolon-"
            "separated patterns allowed, e.g. '*.apk;*.txt'). Each call "
            "boots a new VM (~1-3 min). State does not persist. In a "
            "public repo inputs/logs/artifacts are public: never send secrets."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string",
                            "description": "PowerShell command or multi-line script"},
                "screenshot": {"type": "boolean", "default": False,
                               "description": "Capture the desktop after the command"},
                "collect_glob": {"type": "string", "default": "",
                                 "description": "File pattern(s) to collect, e.g. *.apk"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "sandbox_shell",
        "description": (
            "Run code in a chosen shell on the Windows sandbox VM: "
            "powershell, cmd, python, node or bash (Git Bash). Same "
            "screenshot/collect options as sandbox_exec."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "shell": {"type": "string",
                          "enum": ["powershell", "cmd", "python", "node", "bash"]},
                "command": {"type": "string", "description": "Code to run"},
                "screenshot": {"type": "boolean", "default": False},
                "collect_glob": {"type": "string", "default": ""},
            },
            "required": ["shell", "command"],
        },
    },
    {
        "name": "sandbox_computer",
        "description": (
            "Operate the Windows desktop like a human: a sequence of GUI "
            "actions executed in order on one fresh VM, ending with a "
            "screenshot so you can see the result. Action types: "
            "{type:'launch', app, args?, wait_seconds?}, "
            "{type:'click', x, y, button?:'left'|'right', times?}, "
            "{type:'move', x, y}, {type:'type', text}, "
            "{type:'key', keys} (SendKeys syntax: {ENTER}, {TAB}, ^s, %{F4}), "
            "{type:'wait', seconds}, {type:'run', command} (PowerShell). "
            "Screen is 1024x768. Coordinates are absolute pixels."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Ordered GUI actions (see tool description)",
                },
                "collect_glob": {"type": "string", "default": ""},
            },
            "required": ["actions"],
        },
    },
    {
        "name": "sandbox_gui",
        "description": (
            "Launch a GUI application on the sandbox VM, optionally type "
            "text into it, then return a desktop screenshot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": {"type": "string",
                        "description": "Executable name or full path, e.g. notepad.exe"},
                "args": {"type": "string", "default": ""},
                "wait_seconds": {"type": "number", "default": 5},
                "type_text": {"type": "string", "default": "",
                              "description": "Text to type after launch"},
            },
            "required": ["app"],
        },
    },
    {
        "name": "sandbox_browse",
        "description": "Open a URL in Chrome (maximized) on the sandbox VM and screenshot it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "wait_seconds": {"type": "number", "default": 8},
            },
            "required": ["url"],
        },
    },
    {
        "name": "sandbox_install",
        "description": (
            "Install software on the sandbox VM via Chocolatey (default) or "
            "winget, then optionally run a PowerShell command with it. "
            "The install lives only for this call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "package": {"type": "string", "description": "Package id, e.g. ffmpeg"},
                "manager": {"type": "string", "enum": ["choco", "winget"],
                            "default": "choco"},
                "command": {"type": "string", "default": "",
                            "description": "PowerShell to run after installing"},
                "screenshot": {"type": "boolean", "default": False},
                "collect_glob": {"type": "string", "default": ""},
            },
            "required": ["package"],
        },
    },
    {
        "name": "sandbox_download",
        "description": (
            "Download a file from a URL into the sandbox VM, report its size "
            "and SHA-256, optionally run PowerShell on it, and collect it "
            "(or collect_glob matches) back to the local machine. This is "
            "how files enter the sandbox."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "filename": {"type": "string", "default": "",
                             "description": "Save as this name (default: from URL)"},
                "command": {"type": "string", "default": "",
                            "description": "PowerShell to run after downloading"},
                "collect_glob": {"type": "string", "default": "",
                                 "description": "Default: the downloaded file itself"},
                "screenshot": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "sandbox_screenshot",
        "description": (
            "Optionally run a PowerShell command (e.g. launch a GUI app), "
            "then return a screenshot of the Windows desktop."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "default": "",
                            "description": "Optional PowerShell to run before the screenshot"},
            },
        },
    },
    {
        "name": "sandbox_info",
        "description": (
            "Full report on the sandbox VM: OS, CPU, RAM, disks, GPU, "
            "network, screen, top processes and preinstalled tool versions."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]

INFO_COMMAND = r"""
$os = Get-CimInstance Win32_OperatingSystem
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
"OS: $($os.Caption) $($os.Version) build $($os.BuildNumber) ($($os.OSArchitecture))"
"User: $env:USERNAME  Computer: $env:COMPUTERNAME  Image: $env:ImageOS"
"CPU: $($cpu.Name) ($($cpu.NumberOfCores) cores / $($cpu.NumberOfLogicalProcessors) threads)"
"RAM: $([math]::Round($os.TotalVisibleMemorySize/1MB,1)) GB total, $([math]::Round($os.FreePhysicalMemory/1MB,1)) GB free"
Get-PSDrive -PSProvider FileSystem | ForEach-Object {
  "Drive $($_.Name): $([math]::Round(($_.Used+$_.Free)/1GB,1)) GB total, $([math]::Round($_.Free/1GB,1)) GB free"
}
Get-CimInstance Win32_VideoController | ForEach-Object { "GPU: $($_.Name)" }
Add-Type -AssemblyName System.Windows.Forms
$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
"Screen: $($b.Width)x$($b.Height)"
try { "Public IP: $((Invoke-RestMethod https://api.ipify.org -TimeoutSec 10))" } catch {}
"--- top processes by memory ---"
Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 8 |
  ForEach-Object { "$($_.ProcessName) $([math]::Round($_.WorkingSet64/1MB)) MB" }
"--- tools ---"
foreach ($t in 'python','node','java','git','dotnet','go','rustc','cargo','ruby','php','7z','choco','winget','docker','adb') {
  $c = Get-Command $t -ErrorAction SilentlyContinue
  if ($c) { "$t -> $(& $t --version 2>$null | Select-Object -First 1)" }
}
"""


def call_tool(name, args):
    if name == "sandbox_exec":
        result = sandbox_run(args["command"],
                             screenshot=bool(args.get("screenshot")),
                             collect_glob=args.get("collect_glob", ""))
    elif name == "sandbox_shell":
        result = sandbox_run(
            shell_command(args["shell"], args["command"]),
            screenshot=bool(args.get("screenshot")),
            collect_glob=args.get("collect_glob", ""))
    elif name == "sandbox_computer":
        result = sandbox_run(computer_command(args["actions"]),
                             screenshot=True,
                             collect_glob=args.get("collect_glob", ""))
    elif name == "sandbox_gui":
        actions = [{"type": "launch", "app": args["app"],
                    "args": args.get("args", ""),
                    "wait_seconds": args.get("wait_seconds", 5)}]
        if args.get("type_text"):
            actions.append({"type": "type", "text": args["type_text"]})
            actions.append({"type": "wait", "seconds": 1})
        result = sandbox_run(computer_command(actions), screenshot=True)
    elif name == "sandbox_browse":
        result = sandbox_run(
            browse_command(args["url"], args.get("wait_seconds", 8)),
            screenshot=True)
    elif name == "sandbox_install":
        result = sandbox_run(
            install_command(args["package"], args.get("manager", "choco"),
                            args.get("command", "")),
            screenshot=bool(args.get("screenshot")),
            collect_glob=args.get("collect_glob", ""))
    elif name == "sandbox_download":
        filename = args.get("filename") or \
            args["url"].rstrip("/").split("/")[-1].split("?")[0] or "download.bin"
        result = sandbox_run(
            download_command(args["url"], filename, args.get("command", "")),
            screenshot=bool(args.get("screenshot")),
            collect_glob=args.get("collect_glob") or filename)
    elif name == "sandbox_screenshot":
        result = sandbox_run(args.get("command") or "Start-Sleep -Seconds 1",
                             screenshot=True)
    elif name == "sandbox_info":
        result = sandbox_run(INFO_COMMAND)
    else:
        raise RuntimeError(f"unknown tool: {name}")

    content = [{"type": "text", "text": format_result(result)}]
    if result["screenshot_png_b64"]:
        content.append({"type": "image", "data": result["screenshot_png_b64"],
                        "mimeType": "image/png"})
    return {"content": content,
            "isError": result["exit_code"] not in (0, None)}

def handle(msg):
    method = msg.get("method", "")
    msg_id = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": msg.get("params", {}).get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "windows-sandbox", "version": "0.3.0"},
        }}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params", {})
        try:
            result = call_tool(params.get("name", ""), params.get("arguments") or {})
        except Exception as e:  # surfaced to the client as a tool error
            result = {"content": [{"type": "text", "text": f"error: {e}"}],
                      "isError": True}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if msg_id is not None:
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601, "message": f"method not found: {method}"}}
    return None


# ------------------------------------------------------------- HTTP transport
# `python3 server.py --http [--host H] [--port P]` serves MCP JSON-RPC over
# HTTP POST /mcp, for clients that connect to a remote endpoint instead of
# spawning the server over stdio.
#
# Auth is mandatory for anything beyond loopback: set SANDBOX_HTTP_TOKEN and
# clients must send `Authorization: Bearer <token>`. An unauthenticated
# public endpoint would hand arbitrary code execution on your GitHub account
# to the whole internet -- never deploy it that way. GET / is a public
# health check that reveals only the server name, version and tool names.

def serve_http(host, port):
    import collections
    import hmac
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    http_token = os.environ.get("SANDBOX_HTTP_TOKEN", "")
    token_file = os.environ.get("SANDBOX_HTTP_TOKEN_FILE", "")
    if not http_token and token_file:
        # File may be a bare token or markdown containing a line
        # "Bearer token: <token>" (e.g. a personal TOKEN.md).
        text = open(token_file).read()
        for line in text.splitlines():
            if "Bearer token:" in line:
                http_token = line.split("Bearer token:", 1)[1].strip().strip("`")
                break
        else:
            http_token = text.strip()
    if host not in ("127.0.0.1", "localhost", "::1") and not http_token:
        raise SystemExit(
            "refusing to bind a non-loopback address without "
            "SANDBOX_HTTP_TOKEN set (unauthenticated public exec endpoint)")
    calls = collections.defaultdict(list)  # ip -> [timestamps], tools/call only

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def _send(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/health"):
                self._send(200, {"name": "windows-sandbox", "version": "0.3.0",
                                 "transport": "http", "endpoint": "/mcp",
                                 "auth": "bearer" if http_token else "none (loopback)",
                                 "tools": [t["name"] for t in TOOLS]})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/mcp":
                return self._send(404, {"error": "POST /mcp only"})
            if http_token:
                given = self.headers.get("Authorization", "")
                if not hmac.compare_digest(given, f"Bearer {http_token}"):
                    return self._send(401, {"error": "missing or wrong bearer token"})
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 1_000_000:
                return self._send(400, {"error": "bad request body"})
            try:
                msg = json.loads(self.rfile.read(length))
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid JSON"})
            if isinstance(msg, dict) and msg.get("method") == "tools/call":
                now = time.time()
                bucket = [t for t in calls[self.client_address[0]]
                          if now - t < 60]
                if len(bucket) >= 20:
                    return self._send(429, {"error": "rate limit: 20 tool calls/minute"})
                bucket.append(now)
                calls[self.client_address[0]] = bucket
            response = handle(msg) if isinstance(msg, dict) else None
            if response is None:
                return self._send(202, {"ok": True})
            self._send(200, response)

    server = ThreadingHTTPServer((host, port), Handler)
    sys.stderr.write(f"windows-sandbox MCP on http://{host}:{port}/mcp "
                     f"(auth: {'bearer' if http_token else 'none, loopback only'})\n")
    server.serve_forever()


def main():
    if "--http" in sys.argv:
        host = "127.0.0.1"
        port = int(os.environ.get("PORT", "8765"))
        args = sys.argv[1:]
        if "--host" in args:
            host = args[args.index("--host") + 1]
        if "--port" in args:
            port = int(args[args.index("--port") + 1])
        serve_http(host, port)
        return
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        response = handle(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
