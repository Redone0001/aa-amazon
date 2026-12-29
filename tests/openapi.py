"""Opt-in check against CCP's downloaded public schema. No player or SSO requests."""

from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest

from aamazon import contracts
from aamazon.models import Status

from .helpers import contract_for, token_for


@pytest.mark.parametrize("corporate", [False, True])
def test_contract_pages(seller, order, corporate):
    spec = Path(".review/esi-openapi.json").resolve()
    source = contracts.register_source(seller, token_for(seller, corporate=corporate), corporate)
    row = vars(contract_for(source, order))
    row.pop("date_completed")
    for field in ("date_expired", "date_issued"):
        row[field] = row[field].isoformat()
    endpoint = "corporations" if corporate else "characters"
    pages = []

    def respond(request, **kwargs):
        assert request.url.path == f"/{endpoint}/{source.entity_id}/contracts"
        assert request.headers["Authorization"] == "Bearer test-only"
        pages.append(request.url.params["page"])
        return httpx2.Response(
            200,
            request=request,
            json=[row] if pages[-1] == "2" else [row | {"title": "unrelated", "contract_id": 404}],
            headers={"X-Pages": "2", "expires": "Fri, 01 Jan 2038 12:00:00 GMT"},
        )

    # AA's production rate limiter needs Redis. The local test site uses Django's memory cache.
    with (
        patch("esi.openapi_clients.ESIRateLimits"),
        patch.object(contracts.esi, "_spec_file", str(spec)),
        patch.object(contracts.esi, "_client", None),
        patch.object(httpx2.Client, "send", side_effect=respond),
    ):
        result = contracts.fetch_contracts(source)
        assert contracts.apply_contract(source, order.pk, result[1])
        assert pages == ["1", "2"]
        order.refresh_from_db()
        assert order.status == Status.SENT
