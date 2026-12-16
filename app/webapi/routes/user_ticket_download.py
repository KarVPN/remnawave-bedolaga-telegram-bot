from __future__ import annotations

import re
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Response, Security, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.cabinet.routes.media import _content_response_params
from app.cabinet.schemas.media import TELEGRAM_FILE_ID_PATTERN
from app.config import settings
from app.database.crud.ticket import TicketCRUD
from app.database.crud.user import get_user_by_telegram_id
from app.database.models import TicketMessage
from app.services.ticket_media_service import (
    MAX_TICKET_MEDIA_DOWNLOAD_BYTES,
    TicketMediaNotFoundError,
    TicketMediaTooLargeError,
    download_ticket_media,
)

from ..dependencies import get_db_session, require_api_token


router = APIRouter()
logger = structlog.get_logger(__name__)
_FILE_ID_RE = re.compile(TELEGRAM_FILE_ID_PATTERN)


def _attachment_file_id(message: TicketMessage, index: int) -> str | None:
    items = message.media_items
    if isinstance(items, list) and items:
        if not 0 <= index < len(items) or not isinstance(items[index], dict):
            return None
        return items[index].get('file_id')
    return message.media_file_id if index == 0 else None


@router.get(
    '/by-telegram-id/{telegram_id}/{ticket_id}/messages/{message_id}/media/{index}',
    response_class=Response,
)
async def download_person_ticket_media(
    telegram_id: int,
    ticket_id: int,
    message_id: int,
    index: int,
    _: Any = Security(require_api_token),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    if not settings.is_support_tickets_enabled():
        raise HTTPException(status.HTTP_403_FORBIDDEN, 'Support tickets are disabled')

    user = await get_user_by_telegram_id(db, telegram_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'User not found')
    ticket = await TicketCRUD.get_ticket_by_id(db, ticket_id, load_messages=False, load_user=False)
    if ticket is None or ticket.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Ticket not found')
    message = await db.get(TicketMessage, message_id)
    if message is None or message.ticket_id != ticket.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Message not found')

    file_id = _attachment_file_id(message, index)
    if not isinstance(file_id, str) or not _FILE_ID_RE.fullmatch(file_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Media file not found')

    try:
        content, filename = await download_ticket_media(file_id)
    except TicketMediaNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, 'Media file not found') from error
    except TicketMediaTooLargeError as error:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f'File is too large (limit {MAX_TICKET_MEDIA_DOWNLOAD_BYTES // (1024 * 1024)} MiB)',
        ) from error
    except Exception as error:
        logger.warning(
            'Ticket media download failed', ticket_id=ticket_id, message_id=message_id, error_type=type(error).__name__
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, 'Failed to download media') from error

    filename = re.sub(r'[^\x20-\x7e]', '_', filename)
    content_type, headers = _content_response_params(filename)
    return Response(content=content, media_type=content_type, headers=headers)
