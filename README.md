# MCP Backend + Deploy Contract

This repository hosts a FastAPI backend, MCP server tooling, and deployment automation used by Claude-driven scaffold/push/deploy flows.

## Why This Exists

The goal is deterministic deployment. Projects generated through MCP tools must follow one stable layout so Docker and domain mapping do not fail randomly due to structural differences.

## Canonical Project Structure (Required)

```text
<project-root>/
  backend/
    main.py
    requirements.txt        # preferred (or root requirements.txt)
    routes/
    schemas/
    services/
    utils/
  frontend/
    package.json            # for buildable SPA
    src/
    index.html              # optional for static-only frontend mode
  services/                 # optional shared modules
  tools/                    # optional shared modules
  utils/                    # optional shared modules
  tests/
  docs/
```

### Entry Point Rules

- FastAPI app should be exposed as `app` in `backend/main.py`.
- Frontend should live under `frontend/`.
- Do not rely on random nesting (`app/`, `project/`, `src/` wrappers) for top-level app discovery.

## MCP Tool Behavior (Enforced)

- `save_project_scaffold` and `github_integretion` normalize incoming paths into canonical locations.
- If every scaffold file is wrapped in the same top-level project folder (for example `my-app/backend/main.py`), MCP strips that redundant wrapper before pushing so the repo root stays canonical.
- `deploy_inDocker` prioritizes deterministic layout detection:
  - backend: `backend/main.py` first, then `main.py`
  - frontend build: `frontend/package.json`
  - frontend static: `frontend/index.html` (fallback: root `index.html`)
- `deploy_inDocker` also unwraps a single redundant top-level project directory from older generated repos and uses the inner app root as the Docker build context.

## Deployment Guidance for Claude/MCP

1. Push source files, not prebuilt/truncated bundles.
2. Do not chunk JS/CSS bundles into partial files.
3. Keep frontend source in `frontend/` and let deployment build when needed.
4. Use `map_domain` only after `deploy_inDocker` succeeds.
5. Treat mapped domain as valid only when `map_domain` returns success.

## Security Notes

- Do not include secrets, SSH private keys, `.env`, tokens, or credential files in scaffold payloads.
- Sensitive paths are filtered by scaffold tools and should remain filtered.

## Local Run

```bash
docker compose up --build
```

Backend is exposed on `http://localhost:8000`.

## QA Automation Tools

This stack now includes two complementary QA tools:

- `quality_analyst`: Real browser journey execution (Playwright + screenshot evaluation).
- `qa_power_scan`: Fast, non-destructive discovery scan for crawl/perf/security/a11y/API issues.

### `qa_power_scan` Input (example)

```json
{
  "tool_name": "qa_power_scan",
  "input": {
    "url": "https://example.com",
    "max_pages": 10,
    "crawl_paths": ["/", "/login", "/docs"],
    "api_checks": [
      {"name": "health", "path": "/health", "method": "GET", "expected_status": 200}
    ]
  }
}
```

### Safety / Flow Protection

- `qa_power_scan` is read-only: it only performs HTTP requests and analysis.
- No existing deployment, domain mapping, or git flows are changed by this tool.
- Use `quality_analyst` after `qa_power_scan` to validate user journeys on failing areas.
