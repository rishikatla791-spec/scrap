# Scrape platform: runbook for Claude Code

You are the engineering brain of this platform. The runtime brain (SCRAPE · 90/91 workflows in n8n)
handles routine problems with whitelisted actions. Anything it cannot fix is set to
`status = 'escalated'` in `incidents`, and that work is yours.

## Map
- `engine/`: Python FastAPI + Scrapling scrape engine (fetch tiers, robots, politeness, LinkedIn providers).
- `engine/migrations/*.sql`: the SQLite schema, applied once each by name on engine start.
  **Never edit an applied migration in place: add `002_*.sql`.**
- `engine/app/store.py`: every state transition (enqueue, claim, fail/backoff, incidents, the whitelisted
  brain actions). The engine is the only process that writes the database; n8n reaches data only through the engine API.
- `n8n/build_workflows.py`: source of truth for the workflows. It generates `n8n/workflows/*.json`.
- `scripts/deploy_n8n.py`: pushes credentials + workflows to n8n (default: local `http://localhost:5678`).
- MCP servers (`.mcp.json`): `n8n-mcp` (czlonkowski, full workflow CRUD/validation/executions) and
  `n8n-instance` (the local instance's own MCP endpoint). They need `N8N_API_KEY` / `N8N_MCP_TOKEN` in the environment.

## Handling escalations
1. List them: `GET {ENGINE_URL}/v1/incidents?status=escalated` (header `X-Engine-Key`).
2. Read context: `GET /v1/incidents/{id}/context`. For a failing site, `POST /v1/probe {"url": ...}`
   shows what the engine sees right now (status, tier, challenge/JS-shell detection, markdown preview, selector output).
3. For n8n failures, inspect the execution with n8n-mcp (`n8n_executions`, `n8n_get_workflow`).
4. Fix at the right layer:
   - Policy/tuning: `POST /v1/brain/actions` with the same action schema the runtime brain uses (logged, clamped).
   - Engine bug: edit `engine/app/*`, run it locally against a test DB, then redeploy the engine.
   - Workflow bug: edit `n8n/build_workflows.py`, regenerate, `python scripts/deploy_n8n.py`, then verify with
     n8n-mcp `n8n_get_workflow` (check `connections`) and `n8n_validate_workflow`.
   - Schema change: a new migration file (logic changes go in `store.py`).
   - Read data directly: `GET /v1/backup` gives a consistent copy of the SQLite file to query.
5. Close it: `POST /v1/incidents/{id}/resolve {"summary": "...", "status": "resolved"}`.

## Rules
- LinkedIn is `provider_only`: never fetch linkedin.com directly, never automate logins or accounts.
- Never add code that solves CAPTCHAs or defeats access controls. Pause the domain and tell the user instead.
- Keep `respect_robots = true` unless the user explicitly says otherwise for a specific domain they control.
- Secrets live in `.env` (local) and n8n credentials (cloud). Never put them in workflow JSON or commit them.
- Ask before running anything that costs money at scale (large provider runs, mass requeues, extraction of big backlogs).
