"""REST route tests.

The routes are built over injected clients, so these drive them with fakes rather than
mocking HTTP: what is under test is the mapping from our internal deck/recommendation
shapes to the camelCase contract, not the clients themselves (already covered by
tests/moxfield and tests/edhrec).
"""

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from scryfallmcp.rest import build_routes


class FakeMoxfield:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def get_deck(self, deck_id, enrich_with_scryfall="lean"):
        self.calls.append((deck_id, enrich_with_scryfall))
        return self.result


class FakeEDHRec:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def get_commander_recommendations(self, commander_name, theme=None, budget=None):
        self.calls.append((commander_name, theme, budget))
        return self.result


def client(moxfield=None, edhrec=None) -> TestClient:
    app = Starlette(routes=build_routes(moxfield=moxfield, edhrec=edhrec))
    return TestClient(app)


DECK = {
    "id": "AbCd1234",
    "name": "Prosper Treasure",
    "format": "commander",
    "price_total_usd": "412.50",
    "boards": {
        "commanders": [
            {"name": "Prosper, Tome-Bound", "quantity": 1, "set": "afc", "cn": "1"},
        ],
        "mainboard": [
            {"name": "Sol Ring", "quantity": 1, "set": "ltc", "cn": "284"},
            # A Universes Beyond reskin: the name is a flavour name, not an Oracle name.
            {"name": "Minas Morgul", "quantity": 1, "set": "ltc", "cn": "360"},
            {"name": "Swamp", "quantity": 9, "set": None, "cn": None},
        ],
        "sideboard": [{"name": "Lightning Bolt", "quantity": 1, "set": "2x2", "cn": "117"}],
        "companions": [],
    },
}

RECOMMENDATIONS = [
    {
        "category": "High Synergy Cards",
        "cards": [
            {
                "name": "Storm-Kiln Artist",
                "inclusion_percent": 36.0,
                "synergy_score": 0.239,
                "num_decks": 800,
                "potential_decks": 2221,
                "trend_zscore": 15.35,
            }
        ],
    },
    {"category": "Lands", "cards": []},
]


# ── health ─────────────────────────────────────────────────────────────────────

def test_health_returns_ok():
    response = client().get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# ── deck ───────────────────────────────────────────────────────────────────────

def test_deck_maps_boards_to_the_contract():
    response = client(moxfield=FakeMoxfield(DECK)).get("/api/deck/AbCd1234")
    assert response.status_code == 200

    body = response.json()
    assert body["id"] == "AbCd1234"
    assert body["name"] == "Prosper Treasure"
    assert body["commanders"] == ["Prosper, Tome-Bound"]
    assert len(body["mainboard"]) == 3
    assert body["sideboard"] == [
        {"name": "Lightning Bolt", "quantity": 1, "set": "2x2", "collectorNumber": "117"}
    ]
    assert body["maybeboard"] == []


def test_deck_carries_the_printing_so_reskins_can_be_resolved():
    body = client(moxfield=FakeMoxfield(DECK)).get("/api/deck/AbCd1234").json()

    reskin = next(c for c in body["mainboard"] if c["name"] == "Minas Morgul")
    assert reskin["set"] == "ltc"
    assert reskin["collectorNumber"] == "360"


def test_deck_omits_printing_fields_when_moxfield_has_none():
    body = client(moxfield=FakeMoxfield(DECK)).get("/api/deck/AbCd1234").json()

    swamp = next(c for c in body["mainboard"] if c["name"] == "Swamp")
    assert swamp == {"name": "Swamp", "quantity": 9}


def test_deck_keeps_quantities():
    body = client(moxfield=FakeMoxfield(DECK)).get("/api/deck/AbCd1234").json()
    assert next(c for c in body["mainboard"] if c["name"] == "Swamp")["quantity"] == 9


def test_deck_skips_scryfall_enrichment():
    fake = FakeMoxfield(DECK)
    client(moxfield=fake).get("/api/deck/AbCd1234")
    # The caller resolves cards itself; paying for enrichment here would be wasted.
    assert fake.calls == [("AbCd1234", False)]


def test_deck_not_found_is_404():
    fake = FakeMoxfield({"error": "deck not found", "deck_id": "nope"})
    response = client(moxfield=fake).get("/api/deck/nope")

    assert response.status_code == 404
    assert response.json()["error"] == "deck not found"


def test_invalid_deck_id_is_404():
    fake = FakeMoxfield({"error": "invalid deck id", "deck_id": "../etc"})
    assert client(moxfield=fake).get("/api/deck/bad").status_code == 404


def test_upstream_failure_is_502():
    fake = FakeMoxfield({"error": "moxfield_auth_required", "reason": "expired"})
    response = client(moxfield=fake).get("/api/deck/AbCd1234")

    assert response.status_code == 502
    assert response.json()["error"] == "moxfield_auth_required"


# ── recommendations ────────────────────────────────────────────────────────────

def test_recommendations_map_to_the_contract():
    response = client(edhrec=FakeEDHRec(RECOMMENDATIONS)).get("/api/recommendations/Prosper, Tome-Bound")
    assert response.status_code == 200

    body = response.json()
    assert body["commander"] == "Prosper, Tome-Bound"
    assert [c["category"] for c in body["categories"]] == ["High Synergy Cards", "Lands"]

    card = body["categories"][0]["cards"][0]
    assert card == {
        "name": "Storm-Kiln Artist",
        "inclusionPercent": 36.0,
        "synergyScore": 0.239,
        "numDecks": 800,
        "potentialDecks": 2221,
    }


def test_commander_names_with_commas_and_spaces_survive_routing():
    fake = FakeEDHRec(RECOMMENDATIONS)
    client(edhrec=fake).get("/api/recommendations/Prosper, Tome-Bound")
    assert fake.calls == [("Prosper, Tome-Bound", None, None)]


def test_commander_names_with_apostrophes_survive_routing():
    fake = FakeEDHRec(RECOMMENDATIONS)
    client(edhrec=fake).get("/api/recommendations/Kenrith, the Returned King")
    assert fake.calls[0][0] == "Kenrith, the Returned King"


def test_theme_and_budget_pass_through():
    fake = FakeEDHRec(RECOMMENDATIONS)
    client(edhrec=fake).get("/api/recommendations/Krenko, Mob Boss?theme=tokens&budget=budget")
    assert fake.calls == [("Krenko, Mob Boss", "tokens", "budget")]


def test_unknown_commander_is_404():
    fake = FakeEDHRec({"error": "commander_not_found", "query": "Nobody"})
    response = client(edhrec=fake).get("/api/recommendations/Nobody")

    assert response.status_code == 404
    assert response.json()["error"] == "commander_not_found"


def test_other_edhrec_error_is_502():
    fake = FakeEDHRec({"error": "edhrec_unavailable"})
    assert client(edhrec=fake).get("/api/recommendations/Anyone").status_code == 502


def test_empty_recommendations_are_not_an_error():
    response = client(edhrec=FakeEDHRec([])).get("/api/recommendations/Anyone")
    assert response.status_code == 200
    assert response.json()["categories"] == []


# ── wiring ─────────────────────────────────────────────────────────────────────

def test_rest_routes_are_mounted_alongside_mcp():
    from scryfallmcp.server import http_app

    paths = [getattr(r, "path", None) for r in http_app.router.routes]
    assert "/mcp" in paths, "the MCP endpoint must keep working"
    assert "/api/health" in paths
    assert "/api/deck/{deck_id}" in paths
    assert "/api/recommendations/{commander:path}" in paths
