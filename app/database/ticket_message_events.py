import asyncio

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import TicketMessage


def install_ticket_message_events() -> None:
    event.listen(Session, 'after_flush', _record_new_admin_messages)
    event.listen(Session, 'after_commit', _schedule_committed_admin_messages)


def _record_new_admin_messages(session, _flush_context) -> None:
    if not settings.KARVPN_SUPPORT_FCM_CREDENTIALS:
        return

    replies = {
        (message.ticket_id, message.id)
        for message in session.new
        if isinstance(message, TicketMessage) and message.is_from_admin
    }
    if not replies:
        return

    recorded = session.info.setdefault('ticket_push_recorded', set())
    fresh = replies - recorded
    if not fresh:
        return
    recorded |= fresh
    session.info.setdefault('ticket_push_pending', set()).update(fresh)


def _schedule_committed_admin_messages(session) -> None:
    pending = session.info.get('ticket_push_pending')
    if not pending:
        return

    replies = set(pending)
    pending.clear()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    from app.services.ticket_reply_push import schedule_reply_pushes

    schedule_reply_pushes(loop, replies)
