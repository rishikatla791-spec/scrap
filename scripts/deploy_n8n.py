"""Deploy the SCRAPE workflows + credentials to n8n (local or Cloud) via the n8n public API.

    python scripts/deploy_n8n.py                 # create/update everything, activate
    python scripts/deploy_n8n.py --dry-run       # render to n8n/rendered/ only, touch nothing
    python scripts/deploy_n8n.py --no-activate

Reads .env (see .env.example). Idempotent: ids are kept in .n8n-deploy-state.json,
so re-running updates the same workflows instead of creating duplicates.
Standard library only.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WF_DIR = ROOT / "n8n" / "workflows"
STATE = ROOT / ".n8n-deploy-state.json"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ORDER = ["90_brain_incident_handler", "01_ingest_api", "10_dispatcher", "20_ai_extract", "91_brain_supervisor",
         "30_sheets_export", "31_sheets_setup"]
NO_ACTIVATE: set[str] = set()  # n8n 2.x only runs sub-workflows that are published, so the brain is activated too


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


def need(env: dict, *keys) -> None:
    missing = [k for k in keys if not env.get(k)]
    if missing:
        sys.exit(f"missing in .env: {', '.join(missing)}")


def credential_specs(env: dict) -> dict:
    # No database credential: the engine owns the SQLite file and n8n only talks to the engine.
    if env["CLAUDE_MODE"] == "cli":  # Claude via your subscription through scripts/claude_bridge.py (no API key)
        claude = {"bridge": {"name": "Claude Bridge Key", "type": "httpHeaderAuth",
                             "data": {"name": "X-Bridge-Key", "value": env.get("BRIDGE_API_KEY", "")}}}
    else:
        claude = {"anthropic": {"name": "Anthropic", "type": "anthropicApi",
                                "data": {"apiKey": env.get("ANTHROPIC_API_KEY", ""), "url": "https://api.anthropic.com",
                                         "header": False}}}
    return {**claude,
        "engine": {"name": "Scrape Engine Key", "type": "httpHeaderAuth",
                   "data": {"name": "X-Engine-Key", "value": env["ENGINE_API_KEY"]}},
        "ingest": {"name": "Scrape Ingest Key", "type": "httpHeaderAuth",
                   "data": {"name": "X-Api-Key", "value": env["INGEST_API_KEY"]}},
        "n8n": {"name": "n8n API", "type": "n8nApi",
                "data": {"apiKey": env.get("N8N_API_KEY", ""), "baseUrl": env["N8N_API_URL"].rstrip("/") + "/api/v1"}},
    }


def use_bridge(wf: dict, bridge_url: str, cred_id: str) -> None:
    """Point every Claude API call at the local Claude bridge (same request/response shape)."""
    for n in wf["nodes"]:
        p = n["parameters"]
        if n["type"] != "n8n-nodes-base.httpRequest" or p.get("url") != ANTHROPIC_URL:
            continue
        p["url"] = bridge_url.rstrip("/") + "/v1/messages"
        p["authentication"] = "genericCredentialType"
        p["genericAuthType"] = "httpHeaderAuth"
        p.pop("nodeCredentialType", None)
        p["options"]["timeout"] = 900000          # CLI calls are slower than the API
        if "batching" in p["options"]:
            p["options"]["batching"] = {"batch": {"batchSize": 2, "batchInterval": 1000}}
        n["credentials"] = {"httpHeaderAuth": {"id": cred_id, "name": "Claude Bridge Key"}}


def render(raw: str, mapping: dict) -> dict:
    for k, v in mapping.items():
        raw = raw.replace(k, v)
    wf = json.loads(raw)
    leftover = sorted({p for p in ("__ENGINE_URL__", "__WF_BRAIN__", "__CRED_") if p in raw})
    if leftover:
        sys.exit(f"unfilled placeholders {leftover} in {wf['name']}")
    return wf


class Api:
    def __init__(self, base: str, key: str):
        self.base, self.key = base.rstrip("/") + "/api/v1", key

    def call(self, method: str, path: str, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-N8N-API-KEY": self.key, "Content-Type": "application/json",
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                txt = r.read().decode()
                return json.loads(txt) if txt else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:800]
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-activate", action="store_true")
    args = ap.parse_args()

    env = load_env()
    env["N8N_API_URL"] = env.get("N8N_API_URL") or "http://localhost:5678"
    env["ENGINE_URL"] = env.get("ENGINE_URL") or "http://localhost:8080"
    env["CLAUDE_MODE"] = (env.get("CLAUDE_MODE") or "api").lower()
    env["CLAUDE_BRIDGE_URL"] = env.get("CLAUDE_BRIDGE_URL") or "http://127.0.0.1:8787"
    need(env, "ENGINE_API_KEY", "INGEST_API_KEY")
    if not args.dry_run:
        need(env, "N8N_API_KEY", "BRIDGE_API_KEY" if env["CLAUDE_MODE"] == "cli" else "ANTHROPIC_API_KEY")

    state = json.loads(STATE.read_text()) if STATE.exists() else {"credentials": {}, "workflows": {}}
    api = None if args.dry_run else Api(env["N8N_API_URL"], env["N8N_API_KEY"])

    # 1. credentials (secrets go only into n8n's encrypted credential store)
    for key, spec in credential_specs(env).items():
        override = env.get(f"N8N_CRED_{key.upper()}_ID")
        if override:
            state["credentials"][key] = override
        elif key not in state["credentials"]:
            if args.dry_run:
                state["credentials"][key] = f"dry-run-{key}"
                continue
            created = api.call("POST", "/credentials", spec)
            state["credentials"][key] = created["id"]
            print(f"credential created: {spec['name']} ({created['id']})")

    # Google Sheets: reuse a Google Sheets OAuth2 credential already connected in n8n (set up in the n8n UI)
    if env.get("N8N_CRED_GOOGLE_ID"):
        state["credentials"]["google"] = env["N8N_CRED_GOOGLE_ID"]
    elif "google" not in state["credentials"]:
        sys.exit("missing in .env: N8N_CRED_GOOGLE_ID (id of a 'Google Sheets OAuth2 API' credential in n8n)")
    mapping = {"__ENGINE_URL__": env["ENGINE_URL"].rstrip("/")}
    mapping.update({f"__CRED_{k.upper()}__": v for k, v in state["credentials"].items()})
    if env["CLAUDE_MODE"] == "cli":
        mapping["__CRED_ANTHROPIC__"] = state["credentials"]["bridge"]  # rewired to the bridge below

    # 2. workflows: brain first, so its id can be wired into everyone's errorWorkflow
    out_dir = ROOT / "n8n" / "rendered"
    out_dir.mkdir(exist_ok=True)
    for key in ORDER:
        raw = (WF_DIR / f"{key}.json").read_text(encoding="utf-8")
        mapping["__WF_BRAIN__"] = state["workflows"].get("90_brain_incident_handler", "dry-run-brain")
        wf = render(raw, mapping)
        if env["CLAUDE_MODE"] == "cli":
            use_bridge(wf, env["CLAUDE_BRIDGE_URL"], state["credentials"]["bridge"])
        (out_dir / f"{key}.json").write_text(json.dumps(wf, indent=2, ensure_ascii=False), encoding="utf-8")
        if args.dry_run:
            print(f"rendered {key}")
            if key == "90_brain_incident_handler":
                state["workflows"][key] = "dry-run-brain"
            continue
        body = {k: wf[k] for k in ("name", "nodes", "connections", "settings")}
        wid = state["workflows"].get(key)
        if wid:
            api.call("PUT", f"/workflows/{wid}", body)
            print(f"updated  {wf['name']} ({wid})")
        else:
            wid = api.call("POST", "/workflows", body)["id"]
            state["workflows"][key] = wid
            print(f"created  {wf['name']} ({wid})")
        STATE.write_text(json.dumps(state, indent=2))
        if not args.no_activate and key not in NO_ACTIVATE:
            try:
                api.call("POST", f"/workflows/{wid}/activate")
                print(f"active   {wf['name']}")
            except RuntimeError as e:
                print(f"WARNING could not activate {wf['name']}: {e}")

    if not args.dry_run:
        STATE.write_text(json.dumps(state, indent=2))
        print(f"\nstate saved to {STATE.name}. Webhooks:\n"
              f"  POST {env['N8N_API_URL'].rstrip('/')}/webhook/scrape-jobs   (header X-Api-Key)\n"
              f"  GET  {env['N8N_API_URL'].rstrip('/')}/webhook/scrape-stats  (header X-Api-Key)")


if __name__ == "__main__":
    main()
