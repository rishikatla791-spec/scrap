"""Claude bridge: lets n8n use Claude through your Claude subscription (Claude Code CLI) instead of an API key.

n8n POSTs a Messages-API-shaped body to http://127.0.0.1:8787/v1/messages (header X-Bridge-Key).
The bridge runs `claude -p` headless and answers in the Messages API response shape, so the
workflows' parsing code works unchanged in both modes.

Locked down on purpose: no tools, no MCP servers, no project settings or CLAUDE.md, an empty
working directory. Scraped page text sent through it can only influence the JSON that comes back.

    python scripts/claude_bridge.py          # needs: `claude` on PATH and logged in (claude auth login)
Standard library only. Settings come from .env: BRIDGE_API_KEY, CLAUDE_BRIDGE_PORT, CLAUDE_BRIDGE_CONCURRENCY.
"""
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env() -> dict:
    env = dict(os.environ)
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


ENV = load_env()
KEY = ENV.get("BRIDGE_API_KEY", "")
PORT = int(ENV.get("CLAUDE_BRIDGE_PORT") or 8787)
SLOTS = threading.Semaphore(int(ENV.get("CLAUDE_BRIDGE_CONCURRENCY") or 2))
TIMEOUT_S = int(ENV.get("CLAUDE_BRIDGE_TIMEOUT_S") or 600)
CLAUDE = shutil.which("claude") or "claude"
WORKDIR = Path(tempfile.gettempdir()) / "claude-bridge-cwd"
WORKDIR.mkdir(exist_ok=True)
EMPTY_MCP = WORKDIR / "no-mcp.json"
EMPTY_MCP.write_text('{"mcpServers": {}}', encoding="utf-8")


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def flatten(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def run_claude(body: dict) -> tuple[int, dict]:
    prompt = "\n\n".join(flatten(m.get("content")) for m in body.get("messages", []) if m.get("role") == "user")
    if not prompt.strip():
        return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "no user message"}}
    system = body.get("system") or ""
    system = system if isinstance(system, str) else flatten(system)
    oc = body.get("output_config") or {}
    schema = (oc.get("format") or {}).get("schema")
    # CLAUDE_BRIDGE_MODEL (e.g. "sonnet") overrides the workflow's model, for plans without Opus access
    model = ENV.get("CLAUDE_BRIDGE_MODEL") or body.get("model") or "sonnet"

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8", dir=WORKDIR) as sf:
        sf.write(system)
    args = [CLAUDE, "-p", "--output-format", "json", "--model", model, "--tools", "",
            "--strict-mcp-config", "--mcp-config", str(EMPTY_MCP), "--no-session-persistence",
            "--system-prompt-file", sf.name]
    if oc.get("effort"):
        args += ["--effort", oc["effort"]]
    if schema:
        args += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
    t0 = time.time()
    try:
        with SLOTS:  # the prompt goes over stdin: page text can be far longer than a Windows command line
            p = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8",
                               cwd=WORKDIR, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return 504, {"type": "error", "error": {"type": "timeout_error", "message": f"claude -p exceeded {TIMEOUT_S}s"}}
    finally:
        Path(sf.name).unlink(missing_ok=True)
    try:
        out = json.loads(p.stdout)
    except ValueError:
        msg = (p.stderr or p.stdout or "no output").strip()[:1500]
        return 502, {"type": "error", "error": {"type": "cli_error", "message": msg}}
    if out.get("is_error"):
        return 502, {"type": "error", "error": {"type": "cli_error", "message": str(out.get("result"))[:1500]}}

    structured = out.get("structured_output")
    text = json.dumps(structured, ensure_ascii=False) if structured is not None else str(out.get("result") or "")
    used = list((out.get("modelUsage") or {}).keys())
    log(f"ok {model} in {time.time() - t0:.1f}s ({len(prompt)} chars in, {len(text)} out)")
    return 200, {"id": out.get("session_id"), "type": "message", "role": "assistant",
                 "model": used[0] if used else model, "content": [{"type": "text", "text": text}],
                 "stop_reason": "end_turn", "usage": out.get("usage"), "via": "claude-code-cli"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        return bool(KEY) and hmac.compare_digest(self.headers.get("X-Bridge-Key", ""), KEY)

    def do_GET(self):
        if self.path == "/health":
            st = subprocess.run([CLAUDE, "auth", "status"], capture_output=True, text=True, timeout=30)
            try:
                auth = json.loads(st.stdout)
            except ValueError:
                auth = {"raw": st.stdout[:300]}
            self._send(200, {"ok": bool(auth.get("loggedIn")), "claude": CLAUDE, "auth": auth})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/v1/messages":
            return self._send(404, {"error": "not found"})
        if not self._authorized():
            return self._send(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad X-Bridge-Key"}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self._send(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "invalid JSON"}})
        code, payload = run_claude(body)
        if code != 200:
            log(f"error {code}: {payload['error']['message'][:200]}")
        self._send(code, payload)

    def log_message(self, *_):  # quiet default access log
        pass


if __name__ == "__main__":
    if not KEY:
        sys.exit("BRIDGE_API_KEY is missing in .env")
    log(f"Claude bridge on http://127.0.0.1:{PORT} using {CLAUDE}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
