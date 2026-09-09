"""Plain REST routes alongside the MCP transport.

The MCP endpoint at `/mcp` speaks JSON-RPC over an SSE-framed stream, which is the
right shape for an LLM client and the wrong shape for a plain HTTP caller that just
wants a deck or a list of recommendations. These routes expose the same handler
functions over ordinary `GET`s so a non-MCP service can consume them.

Same handlers, different transport: every route here delegates to the client objects
that back the corresponding MCP tool, so there is no second implementation to keep in
step.

Response shapes are camelCase, matching the contract the deck-analyzer service
consumes. That differs from the snake_case the MCP tools return, deliberately: the MCP
tools' shapes are already depended on by Claude clients and are not changed here.
"""

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# Boards Moxfield returns that make up the deck proper.
_DECK_BOARDS = ("mainboard", "sideboard", "commanders", "companions")

# Moxfield goes through curl_cffi, which raises its own error types rather than
# httpx's, so both families are caught. Flat tuple: `except (A, ())` is a TypeError.
_UPSTREAM_ERRORS: tuple[type[BaseException], ...] = (httpx.HTTPError,)
try:  # pragma: no cover - depends on the installed curl_cffi
    from curl_cffi.requests.exceptions import RequestException as _CurlError

    _UPSTREAM_ERRORS = (*_UPSTREAM_ERRORS, _CurlError)
except Exception:  # pragma: no cover
    pass


def _upstream_failure(service: str, error: Exception) -> JSONResponse:
    """A failure at a third party is a 502, not our 500.

    The message is deliberately generic: upstream error bodies can echo the request
    back, and this endpoint is public.
    """
    status = getattr(getattr(error, "response", None), "status_code", None)
    return JSONResponse(
        {
            "error": "upstream_unavailable",
            "service": service,
            "upstreamStatus": status,
        },
        status_code=502,
    )


def _entry(card: dict) -> dict:
    """One decklist line, carrying the printing when Moxfield knows it.

    The set code and collector number matter more than they look: a Universes Beyond
    reskin prints a flavour name that is not an Oracle name, so a consumer holding only
    the name cannot resolve it against Scryfall. Passing the printing through lets them
    fall back to a set + collector-number lookup.
    """
    entry = {"name": card.get("name"), "quantity": card.get("quantity", 1)}
    if card.get("set"):
        entry["set"] = card["set"]
    if card.get("cn"):
        entry["collectorNumber"] = str(card["cn"])
    return entry


def _deck_response(deck: dict) -> dict:
    boards = deck.get("boards", {})
    return {
        "id": deck.get("id") or "",
        "name": deck.get("name") or "",
        "format": deck.get("format"),
        "commanders": [c.get("name") for c in boards.get("commanders", []) if c.get("name")],
        "mainboard": [_entry(c) for c in boards.get("mainboard", [])],
        "sideboard": [_entry(c) for c in boards.get("sideboard", [])],
        "maybeboard": [],
        "companions": [_entry(c) for c in boards.get("companions", [])],
        "priceTotalUsd": deck.get("price_total_usd"),
    }


def _recommendation(card: dict) -> dict:
    return {
        "name": card.get("name"),
        "inclusionPercent": card.get("inclusion_percent"),
        "synergyScore": card.get("synergy_score"),
        "numDecks": card.get("num_decks"),
        "potentialDecks": card.get("potential_decks"),
    }


def build_routes(*, moxfield, edhrec) -> list[Route]:
    """Build the REST routes over the given clients.

    Clients are injected rather than imported so tests can drive these with fakes and
    so the routes share the one rate-limited Scryfall client the MCP tools use.
    """

    async def health(_: Request) -> JSONResponse:
        """Liveness, and the endpoint a caller pings to wake a sleeping free-tier
        instance before doing real work."""
        return JSONResponse({"status": "ok"})

    async def deck(request: Request) -> JSONResponse:
        deck_id = request.path_params["deck_id"].strip()
        if not deck_id:
            return JSONResponse({"error": "deck id is required"}, status_code=400)

        # Enrichment costs a Scryfall round trip per deck and this contract exposes
        # none of it; the caller resolves cards itself.
        try:
            result = await moxfield.get_deck(deck_id, enrich_with_scryfall=False)
        except _UPSTREAM_ERRORS as e:
            return _upstream_failure("moxfield", e)

        if "error" in result:
            status = 404 if result["error"] in ("deck not found", "invalid deck id") else 502
            return JSONResponse({"error": result["error"], "deckId": deck_id}, status_code=status)

        return JSONResponse(_deck_response(result))

    async def recommendations(request: Request) -> JSONResponse:
        commander = request.path_params["commander"].strip().strip("/")
        # Guard before the call: an empty name slugs to "" and would still send a
        # request upstream, which EDHREC answers 200 with nothing useful.
        if not commander:
            return JSONResponse({"error": "commander name is required"}, status_code=400)

        theme = request.query_params.get("theme")
        budget = request.query_params.get("budget")

        # EDHREC's client swallows 404 but lets every other status through. Unhandled,
        # any upstream hiccup surfaces as a 500 with a traceback; a 502 is both the
        # honest status and the one that does not look like our own bug.
        try:
            result = await edhrec.get_commander_recommendations(commander, theme=theme, budget=budget)
        except _UPSTREAM_ERRORS as e:
            return _upstream_failure("edhrec", e)

        if isinstance(result, dict):
            error = result.get("error", "unknown_error")
            return JSONResponse(
                {"error": error, "commander": commander},
                status_code=404 if error == "commander_not_found" else 502,
            )

        return JSONResponse(
            {
                "commander": commander,
                "categories": [
                    {
                        "category": group.get("category") or "",
                        "cards": [_recommendation(c) for c in group.get("cards", [])],
                    }
                    for group in result
                ],
            }
        )

    return [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/deck/{deck_id}", deck, methods=["GET"]),
        # Commander names contain commas, spaces and apostrophes; :path keeps them
        # intact rather than truncating at the first separator.
        Route("/api/recommendations/{commander:path}", recommendations, methods=["GET"]),
    ]
