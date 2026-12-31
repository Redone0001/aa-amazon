from celery import shared_task

from . import digests
from .contracts import TRACKED_STATUSES, sync_source
from .discord import ready_deliveries, send_delivery
from .models import ContractSource, DiscordDelivery, Order


@shared_task
def check_source(source_id):
    return sync_source(source_id)


@shared_task
def check_contracts():
    pending = Order.objects.filter(status__in=TRACKED_STATUSES).values("seller_id")
    sources = ContractSource.objects.filter(seller_id__in=pending, token__isnull=False)
    for pk in sources.values_list("pk", flat=True).iterator():
        check_source.delay(pk)


@shared_task
def deliver_discord(pk):
    if DiscordDelivery.objects.filter(pk=pk, digest_at__isnull=False).exists():
        digests.send(pk)
    else:
        send_delivery(pk)


@shared_task
def dispatch_pending_discord():
    """Dispatch scheduled summaries and recover interrupted attempts every minute."""
    for pk in digests.ready_ids()[:100]:
        deliver_discord.delay(pk)
    pending = ready_deliveries().order_by("next_attempt_at", "pk")
    for pk in pending.values_list("pk", flat=True)[:100]:
        deliver_discord.delay(pk)
