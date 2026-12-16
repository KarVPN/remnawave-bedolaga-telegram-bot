from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import Ticket, TicketMessage, TicketPushDevice


async def unread_tickets(db: AsyncSession, user_id: int) -> list[tuple[int, int, int]]:
    result = await db.execute(
        select(Ticket.id, func.count(TicketMessage.id), func.max(TicketMessage.id))
        .join(TicketMessage, TicketMessage.ticket_id == Ticket.id)
        .where(
            Ticket.user_id == user_id,
            TicketMessage.is_from_admin.is_(True),
            TicketMessage.id > Ticket.last_read_message_id,
        )
        .group_by(Ticket.id)
        .order_by(func.max(TicketMessage.id).desc())
    )
    return [(ticket_id, count, last_id) for ticket_id, count, last_id in result]


async def mark_ticket_read(db: AsyncSession, user_id: int, ticket_id: int, message_id: int) -> bool:
    message_exists = select(TicketMessage.id).where(
        TicketMessage.ticket_id == ticket_id, TicketMessage.id == message_id
    ).exists()
    updated = await db.scalar(
        update(Ticket)
        .where(Ticket.id == ticket_id, Ticket.user_id == user_id, message_exists)
        .values(
            last_read_message_id=case(
                (Ticket.last_read_message_id < message_id, message_id), else_=Ticket.last_read_message_id
            ),
            updated_at=Ticket.updated_at,
        )
        .returning(Ticket.id)
    )
    await db.commit()
    return updated is not None


async def register_push_device(
    db: AsyncSession, user_id: int, device_id: str, token: str, platform: str, locale: str
) -> None:
    is_postgresql = db.get_bind().dialect.name == 'postgresql'
    if is_postgresql:
        await db.execute(text('SELECT pg_advisory_xact_lock(738191035, 1)'))

    await db.execute(
        delete(TicketPushDevice).where(TicketPushDevice.token == token, TicketPushDevice.device_id != device_id)
    )
    insert = postgresql_insert if is_postgresql else sqlite_insert
    values = {
        'user_id': user_id,
        'token': token,
        'platform': platform,
        'locale': locale,
        'registration_id': uuid4().hex,
        'registered_at': datetime.now(UTC),
    }
    await db.execute(
        insert(TicketPushDevice)
        .values(device_id=device_id, **values)
        .on_conflict_do_update(index_elements=[TicketPushDevice.device_id], set_=values)
    )
    await db.commit()


async def remove_push_device(db: AsyncSession, user_id: int, device_id: str) -> None:
    await db.execute(
        delete(TicketPushDevice).where(TicketPushDevice.user_id == user_id, TicketPushDevice.device_id == device_id)
    )
    await db.commit()
