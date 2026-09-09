# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

A Python MCP (Model Context Protocol) server that gives Claude access to Scryfall card data and Moxfield deck data. It is registered in Claude Desktop as an MCP server and communicates over stdio (or `streamable-http` / `sse` when deployed via Docker for network access).

## Commands

```bash
# Install (once)
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# Run the server locally (opens MCP Inspector at http://localhost:5173)
mcp dev scryfallmcp/server.py

# Run all tests
pytest tests/ -v

# Run a single test file
pytest tests/scryfall/test_client.py -v

# Run a single test by name
pytest tests/moxfield/test_client.py::test_get_deck_with_enrichment -v

# Renew Moxfield credentials (interactive — paste Bearer token from browser DevTools)
python save_moxfield_credentials.py
```

## Architecture

```
scryfallmcp/
  server.py          — FastMCP app; registers all tools; entry point (main())
  scryfall/
    client.py        — ScryfallClient: async httpx + tenacity retry on 429; _card_to_dict trims fields
  moxfield/
    client.py        — MoxfieldClient: wraps CredentialManager + ScryfallClient; _enrich_deck merges data
    auth.py          — CredentialManager: loads/saves credentials.json; get_valid_credentials raises on missing/expired
```

`server.py` creates **one shared instance** of `ScryfallClient` and passes it into `MoxfieldClient` so the rate-limit semaphore and HTTP connection pool are shared across all tools.

## Key behaviours to know

**Moxfield auth flow** — Moxfield has no public API and is Cloudflare-protected. Auth is **optional**: `MoxfieldClient._get()` tries `get_valid_credentials()` but falls through to an unauthenticated request (browser headers only) when creds are missing/expired; it only attaches the Bearer token + cookies (needed for private decks) when valid creds exist, and only runs the 401→`login()` retry when creds were present. `credentials.json` is written manually via `save_moxfield_credentials.py` (paste Bearer token from browser DevTools). The `refresh_moxfield_credentials` MCP tool uses the Playwright path which is unreliable — the manual script is the canonical approach.

**Moxfield public tools (`search_decks`, `get_deck`, `get_user_decks`/`find_deck`)** hit read-only `api2.moxfield.com/v2/*` endpoints (`/v2/decks/search`, `/v2/decks/all/{id}`; `get_user_decks` uses `search?authorUserNames=`). `get_deck` accepts a full `moxfield.com/decks/...` URL and validates the id against `^[A-Za-z0-9_-]+$` before interpolating it into the path (path-injection guard); pagination and query length are clamped. **Cloudflare:** Moxfield HTTP goes through `curl_cffi`'s `AsyncSession(impersonate="chrome")`, not `httpx` — plain `httpx` is 403'd on *both* routes (OpenSSL TLS fingerprint). `"chrome"` (not a pinned `chromeNNN`) tracks the newest profile the installed `curl_cffi` ships, so bumping the pin refreshes the fingerprint. `_headers()` deliberately sends **no** `User-Agent`: `curl_cffi` supplies one matching the fingerprint it presents, and a hand-written UA contradicts it. Note `AsyncSession` spells shutdown `close()` while `httpx` spells it `aclose()` — `MoxfieldClient.close()` handles both.

**Cloudflare is stricter on the datacenter egress than on a home IP — the fingerprint must be current.** Resolved 2026-09-01. Symptom: all three Moxfield tools 403'd from Render while the identical code returned 200 from a residential Windows IP under `curl_cffi` 0.9.0 *and* 0.13.0, with or without our headers — so neither the version pin nor the header set was the whole story. What fixed it in the cloud was `impersonate="chrome"` on `curl_cffi` 0.13.0 (chrome136) *plus* removing the hand-written `Chrome/120.0` User-Agent that contradicted the TLS fingerprint. Read that as: from a datacenter ASN, Cloudflare scores hard enough that a stale profile or a UA/fingerprint mismatch tips it over, while the same request sails through from residential. **So when Moxfield 403s in the cloud again, bump the `curl_cffi` pin first** — do not add a UA, and do not reach for credentials (a public deck id 403s identically to an owned one, so creds are never implicated). `_MoxfieldHTTPError` captures `cf-ray` / `cf-mitigated` / `server` and a 200-char body snippet, so the next failure states whether it is a Cloudflare edge block or a Moxfield application error. Verify a change from the deploy, not from your laptop: `tests/moxfield/test_live_cloudflare.py` passes locally either way.

**Scryfall rate limiting** — `ScryfallClient._get/_post` sleep 100ms before every request and retry on 429 with exponential backoff (up to 3 attempts). `get_cards_bulk` chunks at 75 names and runs up to 3 chunks concurrently via a semaphore.

**Transport** — `MCP_TRANSPORT` env var selects `stdio` (default), `streamable-http`, or `sse`. Docker deployment sets this to `streamable-http` on port 8000. `server.py` also exposes a module-level ASGI app `http_app = mcp.streamable_http_app()` (mounted at `/mcp`); when `MCP_TRANSPORT=streamable-http`, `main()` serves it via `uvicorn` on `0.0.0.0:$PORT` (default 8080) instead of `mcp.run(...)`.

**REST routes alongside MCP** — `scryfallmcp/rest.py` exposes `GET /api/health`, `GET /api/deck/{deck_id}` and `GET /api/recommendations/{commander}` on the same `http_app`, for callers that are not MCP clients (the Kotlin deck-analyzer service consumes these). They are built by `build_routes(moxfield=..., edhrec=...)` and appended to `http_app.router.routes`, delegating to the same client objects the MCP tools use — same handlers, different transport, no second implementation. Two deliberate differences from the MCP tools: responses are **camelCase** (the MCP tools' snake_case shapes are already depended on by Claude clients and are unchanged), and `/api/deck` calls `get_deck(enrich_with_scryfall=False)` because that contract exposes no Scryfall fields and the caller resolves cards itself. The commander route uses `{commander:path}` so names containing commas and spaces survive routing. `_parse_deck` now carries `set`/`cn` through from Moxfield: a Universes Beyond reskin prints a flavour name that is not an Oracle name, so without the printing a consumer cannot resolve it against Scryfall at all. Note these routes widen the same unauthenticated surface flagged below — if the URL leaks, a shared-secret check belongs on `http_app`, covering `/mcp` and `/api/*` together.

**Render deployment** — the server can be deployed publicly to Render (at `https://<service-name>.onrender.com/mcp`) for use as a claude.ai custom connector. `render.yaml` (free-tier blueprint) runs `uvicorn scryfallmcp.server:http_app`, but **the deployed service builds from the `Dockerfile`**, not that blueprint — a failed deploy traceback rooted at `/app/` is the tell. `requirements.txt` holds the pinned, tested deps (no `fastmcp` — this uses the SDK's bundled `mcp.server.fastmcp`), and the Dockerfile now installs from it and then runs `pip install --no-deps -e .`, so those pins are what actually reach production. **Pin dependencies in `requirements.txt`; `pyproject.toml`'s ranges are for local dev.** Resolved 2026-09-09: the Dockerfile previously ran `pip install -e .`, which re-resolved `pyproject.toml`'s open ranges at build time. A rebuild picked up `mcp` 2.x, where `FastMCP` was renamed to `MCPServer` and `mcp.server.fastmcp` no longer exists, and the deploy died on the import in `server.py`. `pyproject.toml` now caps `mcp[cli]<2` as a second line of defence; migrating to `MCPServer` is the way off that pin. The same trap applies to `curl_cffi`: an open range silently upgraded it to 0.16.3, away from the 0.13.0 fingerprint that was actually verified against Cloudflare. `FastMCP` is constructed with `TransportSecuritySettings(enable_dns_rebinding_protection=False)` so the external `*.onrender.com` Host header isn't rejected with `421` (FastMCP auto-enables that protection on localhost binds). In the cloud, `admin_action: refresh_moxfield_credentials` and private-deck access don't work (no `credentials.json`, no headful browser). The public Moxfield tools (`search_decks`, `get_deck`, `get_user_decks`) are auth-optional and verified working unauthenticated from Render as of 2026-09-01, subject to the fingerprint caveat above; Scryfall/EDHREC/Spellbook/Rulings tools work unauthenticated. Note the endpoint is public and unauthenticated with DNS-rebinding protection disabled — if the `*.onrender.com` URL ever leaks, add a shared-secret header check on `http_app` to prevent it being used as an open Moxfield/Scryfall proxy.

**`credentials.json`** — stored at the project root (resolved via `Path(__file__).parent.parent.parent` in `auth.py`). It is gitignored and written with `chmod 600`. Tests mock `CredentialManager` entirely — never hit real credentials.

## Testing conventions

Tests use `respx` to mock `httpx` at the transport level (no real HTTP). `pytest-asyncio` is configured with `asyncio_mode = "auto"` so all `async def` test functions run automatically. Moxfield tests mock `CredentialManager` via `MagicMock` + `AsyncMock` and inject a fake `ScryfallClient` — the two clients are always tested independently.

`tests/moxfield/test_live_cloudflare.py` is the one exception: it hits the real endpoints and is deselected by default via `addopts = "-m 'not live'"`. Run it with `pytest tests/moxfield/test_live_cloudflare.py -m live -v` to check whether a given host's egress gets through Cloudflare — that is the question the mocked suite structurally cannot answer.
