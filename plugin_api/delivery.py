"""Stable turn references and the local-time window shared by delivery and reminders."""
from datetime import datetime, timedelta
from uuid import UUID, uuid5


def exchange_turn_id(delivery_id: str, role: str) -> str:
    """A turn keeps the same reference during planning, delivery and crash recovery."""
    return uuid5(UUID(delivery_id), role).hex


def waking_time_at(epoch, zone):
    local = datetime.fromtimestamp(epoch, zone)
    if 8 <= local.hour < 22:
        return epoch
    morning = local.replace(hour=8, minute=0, second=0, microsecond=0)
    if local.hour >= 22:
        morning += timedelta(days=1)
    return morning.timestamp()
