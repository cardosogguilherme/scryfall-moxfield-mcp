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

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# Boards Moxfield returns that make up the deck proper.
_DECK_BOARDS = ("mainboard", "sideboard", "commanders", "companions")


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
        deck_id = request.path_params["deck_id"]

        # Enrichment costs a Scryfall round trip per deck and this contract exposes
        # none of it; the caller resolves cards itself.
        result = await moxfield.get_deck(deck_id, enrich_with_scryfall=False)

        if "error" in result:
            status = 404 if result["error"] in ("deck not found", "invalid deck id") else 502
            return JSONResponse({"error": result["error"], "deckId": deck_id}, status_code=status)

        return JSONResponse(_deck_response(result))

    async def recommendations(request: Request) -> JSONResponse:
        commander = request.path_params["commander"]
        theme = request.query_params.get("theme")
        budget = request.query_params.get("budget")

        result = await edhrec.get_commander_recommendations(commander, theme=theme, budget=budget)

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
