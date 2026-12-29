from celery import shared_task

from .contracts import sync_source
from .discord import ready_deliveries, send_delivery
from .models import ContractSource, Order, Status


@shared_task
def check_source(source_id):
    return sync_source(source_id)


@shared_task
def check_contracts():
    pending = Order.objects.filter(status__in=[Status.OPEN, Status.SENT]).values("seller_id")
    sources = ContractSource.objects.filter(seller_id__in=pending, token__isnull=False)
    for pk in sources.values_list("pk", flat=True).iterator():
        check_source.delay(pk)


@shared_task
def deliver_discord(pk):
    send_delivery(pk)


@shared_task
def dispatch_pending_discord():
    """Recover missed publishes, expired worker leases and transient failures."""
    pending = ready_deliveries().order_by("next_attempt_at", "pk")
    for pk in pending.values_list("pk", flat=True)[:100]:
        deliver_discord.delay(pk)
