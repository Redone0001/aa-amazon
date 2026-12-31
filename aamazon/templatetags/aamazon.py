from decimal import Decimal

from django import template

register = template.Library()


@register.filter
def isk(value):
    """Short form for browsing. Checkout and contract instructions also show the exact amount."""
    if value is None:
        return "Awaiting quote"
    for divisor, suffix in [(10**9, "B"), (10**6, "M")]:
        if value >= divisor:
            amount = f"{Decimal(value) / divisor:,.3f}".rstrip("0").rstrip(".")
            return f"{amount} {suffix} ISK"
    return exact_isk(value)


@register.filter
def exact_isk(value):
    return f"{value:,.2f}".removesuffix(".00") + " ISK"


@register.filter
def m3(value):
    if value is None:
        return "Unknown"
    return f"{value:,.6f}".rstrip("0").rstrip(".") + " m³"


@register.filter
def contract_isk(value):
    """Unlocalized decimal text for the price field in EVE."""
    return f"{value:.2f}".removesuffix(".00")


@register.filter
def duration(hours):
    if hours and hours % 24 == 0:
        days = hours // 24
        return f"{days} day" + ("s" if days != 1 else "")
    return f"{hours} hour" + ("s" if hours != 1 else "")


@register.filter
def category_icon(value):
    return {
        "ship": "rocket",
        "module": "microchip",
        "service": "screwdriver-wrench",
        "import": "truck-fast",
    }.get(value, "cubes")
