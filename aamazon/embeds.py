"""Message text and presentation are frozen at the time of the order event."""

import re
from enum import Enum
from urllib.parse import urlsplit

from django.conf import settings
from django.urls import reverse

from .templatetags.aamazon import contract_isk, duration, exact_isk, isk

BLUE = 0x4285DE
TEAL = 0x16A085
PURPLE = 0x9463DA
AMBER = 0xE89C32
RED = 0xD95656


class Notice(Enum):
    def __init__(self, title, color, buyer, seller):
        self.title = title
        self.color = color
        self.buyer = buyer
        self.seller = seller

    PLACED = (
        "Order placed",
        BLUE,
        "Your order is with the seller. Watch for a private contract or arrange a direct trade.",
        "Create a private item exchange in EVE with the values below, or arrange a direct trade.",
    )
    TEAM_ORDER = (
        "Team order placed",
        BLUE,
        "Your stock is reserved. The team has been asked to assign a seeder.",
        "Claim this order in the team queue before arranging delivery.",
    )
    CLAIMED = (
        "Team order claimed",
        TEAL,
        "A seeder has taken your order. The original delivery deadline still applies.",
        "You claimed this order. Use the details below for a private contract or arrange a direct trade.",
    )
    ADJUSTED = (
        "Team order updated",
        AMBER,
        "Review the updated order before accepting delivery.",
        "Review the revised fit and price before issuing the contract.",
    )
    RETURNED = (
        "Order returned to team",
        AMBER,
        "Another seeder can now claim your order. Your reservation and delivery deadline are unchanged.",
        "This order is available again. Claim it before arranging delivery.",
    )
    REQUESTED = (
        "Import requested",
        PURPLE,
        "Your request is on the import desk. You can withdraw it until you accept a quote.",
        "Quote a total including fees and an estimated delivery time. The buyer can decline until they accept.",
    )
    QUOTED = (
        "Import quote ready",
        PURPLE,
        "Review the price and delivery time. Accept here or accept the matching EVE contract after checking the goods.",
        "You can send a private item exchange now from a linked source. The buyer can still decline. AAmazon cannot cancel an EVE contract.",
    )
    ACCEPTED = (
        "Import quote accepted",
        TEAL,
        "Your importer can now source the goods. The delivery deadline is set.",
        "The buyer accepted your quote. You can now import the goods.",
    )
    QUOTE_DECLINED = (
        "Import quote declined",
        AMBER,
        "Your request is back on the import desk for another quote.",
        "The buyer declined your quote. The request has returned to the import desk.",
    )
    RETRACTED = (
        "Import quote retracted",
        AMBER,
        "The importer withdrew the quote. Your request is open to other importers.",
        "Your quote has been withdrawn. No delivery is due.",
    )
    CONTRACT = (
        "Contract sent",
        BLUE,
        "Check the contents, price and pickup location in EVE before accepting the contract.",
        "ESI matched your contract. The order stays open until the buyer accepts or confirms receipt.",
    )
    REOPENED = (
        "Order reopened",
        AMBER,
        "The contract is no longer available. Your original delivery deadline still applies.",
        "The previous contract is no longer available. Issue a replacement or arrange a direct trade.",
    )
    CONFIRMATION = (
        "Receipt confirmation requested",
        AMBER,
        "Your seller reported a direct trade. Confirm receipt only after you have everything.",
        "The buyer has been asked to confirm receipt. Your order is still open.",
    )
    CONFIRMED = (
        "Delivery confirmed",
        TEAL,
        "You confirmed receipt. This order is complete.",
        "The buyer confirmed receipt. This order is complete.",
    )
    COMPLETED = (
        "Contract completed",
        TEAL,
        "ESI confirmed that your character accepted the contract. This order is complete.",
        "ESI confirmed that the buyer accepted the contract. This order is complete.",
    )
    WITHDRAWN = (
        "Order withdrawn",
        RED,
        "You withdrew this order. No delivery is due.",
        "The buyer withdrew this order. No delivery is due.",
    )
    DECLINED = (
        "Order declined",
        RED,
        "The seller declined this order. You can place another order from the marketplace.",
        "You declined this order. No delivery is due.",
    )


def plain(value):
    """Keep member-supplied names and locations from becoming links, mentions or formatting."""
    text = " ".join(value.split())
    text = re.sub(r"[\u202a-\u202e\u2066-\u2069]", "", text)
    text = re.sub(r"(?i)(https?|ftp)(?=://)|(?:www|discord)(?=\.)", lambda m: m[0] + "\u200b", text)
    return re.sub(r"([\\`*_~|\[\]<>@])", r"\\\1", text) or "—"


def copy_block(value):
    """Keep the text inside each Discord code block ready to paste verbatim."""
    if "`" in value or not value.isprintable():
        return plain(value)
    return f"```\n{value}\n```"


def absolute_url(path):
    base = (getattr(settings, "SITE_URL", "") or "").rstrip("/")
    try:
        parts = urlsplit(base)
        if (
            parts.scheme in ("https", "http")
            and parts.hostname
            and parts.username is None
            and not any(c.isspace() for c in base)
            and not parts.query
            and not parts.fragment
            and len(base + path) <= 512
        ):
            return base + path
    except ValueError:
        pass
    return ""


def message_payload(event, kind, *, buyer):
    order = event.order
    invitation = not buyer and kind is Notice.REQUESTED
    released = not buyer and kind in (Notice.QUOTE_DECLINED, Notice.RETRACTED)
    seeding = not buyer and kind in (Notice.TEAM_ORDER, Notice.RETURNED)
    sending = (
        not buyer
        and not order.eve_contract_id
        and kind
        in (
            Notice.PLACED,
            Notice.QUOTED,
            Notice.ACCEPTED,
            Notice.REOPENED,
            Notice.CLAIMED,
            Notice.ADJUSTED,
        )
    )
    item = plain(order.title)
    if order.quantity > 1:
        item += f" × {order.quantity:,}"
    fields = []

    def field(name, value, inline=True):
        fields.append({"name": name, "value": value, "inline": inline})

    if sending:
        field("Assign to", copy_block(order.recipient_name), False)
        field(f"You receive · {isk(order.total)}", copy_block(contract_isk(order.total)), False)
        field("Contract title", copy_block(order.reference), False)
    elif order.total is not None:
        total = exact_isk(order.total)
        compact = isk(order.total)
        field(
            "This order" if order.combined_id else "Total",
            f"**{compact}**" + (f"\n{total}" if compact != total else ""),
        )
    if not released:
        if order.team_id:
            field("Seeding team", plain(order.team.name))
        if buyer and order.seller_name:
            field("Importer" if order.is_import else "Seller", plain(order.seller_name))
        if invitation:
            field("Request", "Janice appraisal" if order.janice_url else "Item list")
        elif not sending and not seeding:
            field("Recipient" if buyer else "Deliver to", plain(order.recipient_name))
        field("Destination" if invitation else "Location", plain(order.location), sending)

    if kind is Notice.QUOTED:
        field("Delivery after acceptance", duration(order.delivery_hours))
    elif kind is Notice.CONTRACT:
        field("Expires", f"<t:{int(order.contract_expiry.timestamp())}:f>")
    elif order.is_live:
        due = int(order.due_at.timestamp())
        field("Delivery due", f"<t:{due}:f>\n<t:{due}:R>")
    elif order.completed_at:
        field("Completed", f"<t:{int(order.completed_at.timestamp())}:f>")
    if order.combined_id:
        group = order.combined
        field(
            "Combined contract",
            f"`{group.reference}` · {group.size} orders · **{exact_isk(group.total)}**",
            False,
        )
    if order.eve_contract_id:
        field("Contract ID", f"`{order.eve_contract_id}`")
    if not sending:
        field("Order reference", f"`{order.reference}`")

    title = "New import request" if invitation else kind.title
    text = kind.buyer if buyer else kind.seller
    if kind is Notice.ADJUSTED:
        text = f"{event.message}\n{text}"
    if order.pending_quote and kind is Notice.CONTRACT:
        title = "Contract sent · quote pending"
        text = (
            "Check the items, price and location. Accepting this contract in EVE also accepts the quote."
            if buyer
            else "The quote stays pending until the buyer accepts in AA or EVE."
        )
        text += " AAmazon cannot cancel an EVE contract."
    elif order.pending_quote and kind is Notice.REOPENED:
        title = "Contract closed · quote pending"
        text = "The contract is no longer available. The quote remains open."
    elif kind is Notice.ACCEPTED and order.eve_contract_id:
        text = "The quote has been accepted. The existing contract still awaits acceptance in EVE."
    elif kind is Notice.COMPLETED and order.is_import and order.completed_at == order.committed_at:
        text = "The buyer accepted the contract in EVE. The quote was accepted automatically and the order is complete."
    elif (
        order.is_import
        and not order.committed_at
        and kind in (Notice.QUOTE_DECLINED, Notice.RETRACTED, Notice.WITHDRAWN)
    ):
        text += " AAmazon cannot cancel an EVE contract."
    side = "Purchase" if buyer else ("Import" if order.is_import else "Sale")
    embed = {
        "author": {"name": "AAmazon  ·  Import desk" if invitation else f"AAmazon  ·  {side}"},
        "title": title,
        "description": f"**{item}**\n{text}",
        "color": kind.color,
        "fields": fields,
        "footer": {"text": plain(settings.SITE_NAME)[:100] or "Alliance Auth"},
        "timestamp": event.created_at.isoformat(),
    }
    if seeding:
        path = reverse("aamazon:team", args=[order.team_id]) + f"?q={order.reference}"
        label = "Open team queue"
    elif released:
        path, label = reverse("aamazon:desk"), "Open import desk"
    elif invitation:
        path, label = reverse("aamazon:review_request", args=[order.pk]), "Review request"
    else:
        path, label = reverse("aamazon:order", args=[order.pk]), "View order"
        if buyer and kind == Notice.QUOTED:
            label = "Review quote"
        elif kind == Notice.CONFIRMATION and buyer:
            label = "Review delivery"
        elif kind == Notice.REQUESTED:
            label = "View request"
    return linked_message(embed, path, label)


def restock_payload(listing, when):
    embed = {
        "author": {"name": "AAmazon  ·  Marketplace"},
        "title": "Back in stock",
        "description": f"**{plain(listing.title)}**\nYou asked for a stock alert. Check availability before ordering.",
        "color": TEAL,
        "fields": [
            {"name": "Unit price", "value": exact_isk(listing.price), "inline": True},
            {"name": "Location", "value": plain(listing.location), "inline": True},
            {"name": "Delivery", "value": duration(listing.delivery_hours), "inline": True},
        ],
        "footer": {"text": plain(settings.SITE_NAME)[:100] or "Alliance Auth"},
        "timestamp": when.isoformat(),
    }
    return linked_message(embed, reverse("aamazon:checkout", args=[listing.pk]), "View listing")


def linked_message(embed, path, label):
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    if url := absolute_url(path):
        embed["url"] = url
        payload["components"] = [
            {"type": 1, "components": [{"type": 2, "style": 5, "label": label, "url": url}]}
        ]
    return payload


def summary_payload(deliveries, when):
    """Show the latest enabled event for each order without including private delivery data."""
    latest = {}
    for delivery in deliveries:
        key = (
            ("stock", delivery.restock_id)
            if delivery.restock_id
            else ("order", delivery.event.order_id)
        )
        if key not in latest or (delivery.event_id or delivery.pk) > (
            latest[key].event_id or latest[key].pk
        ):
            latest[key] = delivery

    sections = {}
    links = {}
    destinations = {}
    for row in latest.values():
        if row.restock_id:
            section, action, title = "Back in stock", "Available", row.restock.title
            quantity, price = 1, None
            links[section] = ("Marketplace", reverse("aamazon:market"))
            direct = ("View listing", reverse("aamazon:checkout", args=[row.restock_id]))
        else:
            order = row.event.order
            direct = ("View order", reverse("aamazon:order", args=[order.pk]))
            buyer = row.user_id == order.buyer_id
            action = Notice[row.kind].title
            if order.pending_quote and row.kind in ("CONTRACT", "REOPENED"):
                action = (
                    "Contract sent · quote pending" if order.contract_id else "Quote still pending"
                )
            title, quantity = order.title, order.quantity
            price = (
                order.total
                if not order.pending_quote
                and row.kind
                in {
                    "PLACED",
                    "ACCEPTED",
                    "CLAIMED",
                    "ADJUSTED",
                    "TEAM_ORDER",
                    "RETURNED",
                    "REOPENED",
                    "CONTRACT",
                    "CONFIRMATION",
                    "COMPLETED",
                    "CONFIRMED",
                }
                else None
            )
            if buyer:
                section = "Purchases"
                links[section] = ("My orders", reverse("aamazon:orders"))
            elif row.kind in ("TEAM_ORDER", "RETURNED"):
                section = "Team seeding"
                action = "To claim"
                title = f"{order.team.name} · {title}"
                links.setdefault(
                    section, ("Team queue", reverse("aamazon:team", args=[order.team_id]))
                )
                direct = (
                    "Team queue",
                    reverse("aamazon:team", args=[order.team_id]) + "?q=" + order.reference,
                )
            elif row.kind in ("REQUESTED", "QUOTE_DECLINED", "RETRACTED"):
                section = "Import desk"
                links[section] = ("Import desk", reverse("aamazon:desk"))
                direct = links[section]
                if row.kind == "REQUESTED":
                    direct = ("Review request", reverse("aamazon:review_request", args=[order.pk]))
            else:
                section = "Sales"
                links[section] = ("My sales", reverse("aamazon:orders") + "?role=seller")
        destinations[section] = direct
        entries = sections.setdefault(section, {})
        line = entries.setdefault((action, title), {"units": 0, "price": 0, "count": 0})
        line["units"] += quantity
        line["price"] += price or 0
        line["count"] += 1

    fields = []
    for section, entries in sections.items():
        lines = []
        count = sum(e["count"] for e in entries.values())
        if count == 1:
            links[section] = destinations[section]
        for (action, title), entry in entries.items():
            label = plain(title[:85])
            units = f"{entry['units']:,} × " if section != "Back in stock" else ""
            amount = f" · {isk(entry['price'])}" if entry["price"] else ""
            line = f"**{action}** · {units}{label}{amount}"
            if len(("\n".join([*lines, line])).encode("utf-16-le")) > 1820:
                lines.append(f"… and {len(entries) - len(lines)} more. Open AAmazon for details.")
                break
            lines.append(line)
        fields.append({"name": f"{section} · {count}", "value": "\n".join(lines), "inline": False})
    n = len(deliveries)
    embed = {
        "author": {"name": "AAmazon  ·  Notifications"},
        "title": "AAmazon · Discord summary",
        "description": f"{n} update{'s' if n != 1 else ''} · Latest enabled update per order or listing",
        "color": TEAL,
        "fields": fields,
        "timestamp": when.isoformat(),
        "footer": {"text": plain(settings.SITE_NAME)[:100] or "Alliance Auth"},
    }
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    buttons = [
        {"type": 2, "style": 5, "label": label, "url": url}
        for label, path in links.values()
        if (url := absolute_url(path))
    ]
    if buttons:
        embed["url"] = buttons[0]["url"]
        payload["components"] = [{"type": 1, "components": buttons}]
    return payload
