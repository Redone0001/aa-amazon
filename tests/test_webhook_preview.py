from unittest.mock import Mock, patch

import pytest
import requests

from aamazon.embeds import Notice

from .webhook_preview import endpoint, messages, post, verify


def test_all_event_roles_quiet_and_fictional():
    batch = list(messages())
    assert len(batch) == 33
    assert {kind for kind, _, _ in batch} == {notice.name for notice in Notice} | {"RESTOCK"}
    for _, _, payload in batch:
        assert payload["flags"] == 4096 and payload["allowed_mentions"] == {"parse": []}
        assert payload["embeds"][0]["url"].startswith("https://auth.example.test/aamazon/")
        assert verify(payload, payload) == (True, True)
        assert verify(payload, {"components": []}) == (False, False)
    assert [role for kind, role, _ in batch if kind == "REQUESTED"] == ["Buyer", "Importer"]
    for event in ("CLAIMED", "RETURNED"):
        assert [role for kind, role, _ in batch if kind == event] == ["Seller"]


def test_webhook_only_accepts_discord_endpoints():
    path = "/api/webhooks/" + "1" * 18 + "/" + "x" * 64
    discord = "https://discord.com"
    assert endpoint(discord + path).startswith(discord + "/api/v10/webhooks/")
    for invalid in [
        discord + ".example.test" + path,
        "http://discord.com" + path,
        discord + path + "?q=1",
    ]:
        with pytest.raises(ValueError):
            endpoint(invalid)


def test_webhook_requests_confirmation_and_respects_limits():
    session = Mock()
    limit = Mock(status_code=429)
    limit.json.return_value = {"retry_after": 1.8}
    ok = Mock(status_code=200, headers={})
    ok.json.return_value = {"id": "1234"}
    session.post.side_effect = [limit, ok]
    with patch("tests.webhook_preview.time.sleep") as pause:
        assert post(session, "unused", {}) == {"id": "1234"}
    pause.assert_called_once_with(2.25)
    options = session.post.call_args.kwargs
    assert not options["allow_redirects"]
    assert options["params"] == {"wait": "true", "with_components": "true"}


def test_no_retry_after_ambiguous_timeout():
    session = Mock()
    session.post.side_effect = requests.Timeout("private URL")
    with pytest.raises(RuntimeError) as error:
        post(session, "unused", {})
    assert "private URL" not in str(error.value)
    session.post.assert_called_once()
