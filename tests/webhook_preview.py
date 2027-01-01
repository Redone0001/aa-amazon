"""Opt-in Discord channel preview with synthetic data. By default run without network access."""

import argparse
import getpass
import os
import re
import sys
import time
from datetime import UTC, datetime

import requests


def endpoint(value):
    match = re.fullmatch(
        r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/"
        r"(\d{16,20})/([\w.-]{32,128})/?",
        value.strip(),
        re.ASCII,
    )
    if not match:
        raise ValueError("Expected a Discord webhook URL without extra parameters.")
    return "https://discord.com/api/v10/webhooks/" + "/".join(match.groups())


def previews():
    from django.test import override_settings

    from aamazon.embeds import Notice
    from tests.discord_preview import example, restock_example

    when = datetime.now(UTC).replace(microsecond=0)
    with override_settings(SITE_URL="https://auth.example.test", SITE_NAME="Aurora Alliance"):
        for event in Notice:
            sample = example(event, when=when)
            if sample["buyer"]:
                yield event.name, "Buyer", sample["buyer"]
            if sample["seller"]:
                yield event.name, "Importer" if sample["importing"] else "Seller", sample["seller"]
        yield "RESTOCK", "Buyer", restock_example(when)["buyer"]


def messages():
    batch = list(previews())
    for i, (kind, role, payload) in enumerate(batch, 1):
        yield (
            kind,
            role,
            {
                **payload,
                "username": "AAmazon Test",
                "content": f"**TEST {i:02}/{len(batch)}** · {role} · Fictional order, demo links only",
                "allowed_mentions": {"parse": []},
                "flags": 1 << 12,  # SUPPRESS_NOTIFICATIONS
            },
        )


def post(session, url, payload):
    from aamazon.discord import rate_limit_delay

    for attempt in range(5):
        try:
            response = session.post(
                url,
                params={"wait": "true", "with_components": "true"},
                json=payload,
                timeout=(8, 20),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            # A timeout may happen after a successful send. Do not retry blindly.
            raise RuntimeError(
                f"No acknowledgement ({type(exc).__name__}). Check the channel."
            ) from None
        if response.status_code == 429:
            if attempt < 4:
                time.sleep(rate_limit_delay(response) + 0.25)
            continue
        if response.status_code != 200:
            try:
                code = response.json().get("code")
            except (ValueError, AttributeError):
                code = None
            reason = f", Discord code {code}" if isinstance(code, int) else ""
            raise RuntimeError(f"HTTP {response.status_code}{reason}")
        try:
            message = response.json()
        except ValueError:
            raise RuntimeError("Invalid acknowledgement. Check the channel.") from None
        if not isinstance(message, dict) or not str(message.get("id", "")).isdigit():
            raise RuntimeError("Missing message ID. Check the channel.")
        if response.headers.get("X-RateLimit-Remaining") == "0":
            time.sleep(float(response.headers.get("X-RateLimit-Reset-After", 2)) + 0.25)
        return message
    raise RuntimeError("Discord is still rate limiting this webhook.")


def verify(payload, message):
    expected = payload["embeds"][0]
    embeds = message.get("embeds", [])
    embed = embeds[0] if embeds else {}
    embed_ok = all(
        embed.get(key) == expected[key]
        for key in ["title", "url", "description", "color", "fields"]
    )
    button = payload["components"][0]["components"][0]
    button_ok = any(
        all(item.get(k) == v for k, v in button.items())
        for row in message.get("components", [])
        for item in row.get("components", [])
    )
    return embed_ok, button_ok


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="Post all examples to a test channel")
    parser.add_argument(
        "--start", type=int, default=1, help="First message to send, counting from 1"
    )
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "tests.settings"
    import django

    django.setup()
    batch = list(messages())
    if not 1 <= args.start <= len(batch):
        parser.error("Start must point to a message in the preview.")
    print(f"{len(batch)} fictional messages for {len(set(k for k, _, _ in batch))} events.")
    if not args.send:
        print("Dry run. Nothing sent.")
        return
    if not sys.stdin.isatty():
        parser.error("Run from a terminal for hidden webhook entry.")
    url = endpoint(getpass.getpass("Test channel webhook (hidden): "))
    sent = set()
    embeds = buttons = 0
    with requests.Session() as session:
        session.headers["User-Agent"] = "AAmazon Discord channel preview"
        for index, (kind, role, payload) in enumerate(batch, 1):
            if index < args.start:
                continue
            if sent:
                time.sleep(0.7)
            try:
                message = post(session, url, payload)
            except RuntimeError as exc:
                raise RuntimeError(f"Stopped at {index} ({kind}, {role}). {exc}") from None
            sent.add(message["id"])
            embed_ok, button_ok = verify(payload, message)
            embeds += embed_ok
            buttons += button_ok
            print(f"{index:02} {kind} {role} | embed {embed_ok} | button {button_ok}", flush=True)
    print(
        f"Confirmed {len(sent)} unique messages, {embeds} matching embeds, {buttons} link buttons."
    )
    if len(sent) != len(batch) - args.start + 1 or embeds != len(sent) or buttons != len(sent):
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
