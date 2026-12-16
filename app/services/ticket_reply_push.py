import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, time

import httpx
import jwt
import structlog
from sqlalchemy import delete, select

from app.config import settings
from app.database.models import Ticket, TicketMessage, TicketPushDevice
from app.localization.texts import get_texts


logger = structlog.get_logger(__name__)
_OAUTH_URL = 'https://oauth2.googleapis.com/token'
_FCM_SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
_tasks: set[asyncio.Task] = set()
_cached_oauth: tuple[str, str, str, float] | None = None


async def _get_oauth(client: httpx.AsyncClient, credentials_path: str) -> tuple[str, str]:
    global _cached_oauth

    if _cached_oauth:
        path, project_id, access_token, expires_at = _cached_oauth
        if path == credentials_path and monotonic() < expires_at:
            return project_id, access_token

    credentials = json.loads(await asyncio.to_thread(Path(credentials_path).read_text, encoding='utf-8'))
    if credentials['type'] != 'service_account':
        raise ValueError('FCM requires a service account')
    now = int(time())
    project_id = credentials['project_id']
    assertion = jwt.encode(
        {
            'iss': credentials['client_email'],
            'scope': _FCM_SCOPE,
            'aud': _OAUTH_URL,
            'iat': now,
            'exp': now + 3600,
        },
        credentials['private_key'],
        algorithm='RS256',
    )
    response = await client.post(
        _OAUTH_URL, data={'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer', 'assertion': assertion}
    )
    response.raise_for_status()
    payload = response.json()
    access_token = payload['access_token']
    _cached_oauth = (credentials_path, project_id, access_token, monotonic() + int(payload['expires_in']) - 60)
    return project_id, access_token


def _fcm_message(device: TicketPushDevice, ticket_id: int, message_id: int) -> dict:
    texts = get_texts(device.locale)
    message = {
        'token': device.token,
        'notification': {
            'title': texts.t('TICKET_PUSH_TITLE'),
            'body': texts.t('TICKET_PUSH_BODY'),
        },
        'data': {'ticket_id': str(ticket_id), 'message_id': str(message_id)},
    }
    if device.platform == 'ios':
        message['apns'] = {'headers': {'apns-push-type': 'alert', 'apns-priority': '10'}}
    return message


async def _remove_unregistered_device(db_session_factory, device: TicketPushDevice) -> None:
    async with db_session_factory() as db:
        await db.execute(
            delete(TicketPushDevice).where(
                TicketPushDevice.device_id == device.device_id,
                TicketPushDevice.registration_id == device.registration_id,
            )
        )
        await db.commit()


async def _deliver(ticket_id: int, message_id: int, queued_at: datetime, credentials_path: str) -> None:
    from app.database.database import AsyncSessionLocal

    try:
        async with asyncio.timeout(120), httpx.AsyncClient(timeout=10) as client:
            async with AsyncSessionLocal() as db:
                device_ids = list(
                    await db.scalars(
                        select(TicketPushDevice.device_id)
                        .join(Ticket, Ticket.user_id == TicketPushDevice.user_id)
                        .join(TicketMessage, TicketMessage.ticket_id == Ticket.id)
                        .where(
                            Ticket.id == ticket_id,
                            TicketMessage.id == message_id,
                            TicketMessage.is_from_admin.is_(True),
                            TicketPushDevice.registered_at <= queued_at,
                        )
                    )
                )
            if not device_ids:
                return

            project_id, access_token = await _get_oauth(client, credentials_path)
            for device_id in device_ids:
                async with AsyncSessionLocal() as db:
                    device = await db.scalar(
                        select(TicketPushDevice)
                        .join(Ticket, Ticket.user_id == TicketPushDevice.user_id)
                        .where(
                            Ticket.id == ticket_id,
                            TicketPushDevice.device_id == device_id,
                            TicketPushDevice.registered_at <= queued_at,
                        )
                    )
                    if device is None:
                        continue
                    try:
                        response = await client.post(
                            f'https://fcm.googleapis.com/v1/projects/{project_id}/messages:send',
                            headers={'Authorization': f'Bearer {access_token}'},
                            json={'message': _fcm_message(device, ticket_id, message_id)},
                        )
                        if response.is_success:
                            continue
                        if response.status_code == 404 and any(
                            detail.get('errorCode') == 'UNREGISTERED'
                            for detail in response.json().get('error', {}).get('details', [])
                        ):
                            await _remove_unregistered_device(AsyncSessionLocal, device)
                        else:
                            logger.warning('FCM rejected a support notification', status_code=response.status_code)
                    except Exception as error:
                        logger.warning('Support notification send failed', error_type=type(error).__name__)
    except Exception as error:
        logger.warning('Support notification delivery failed', error_type=type(error).__name__)


def schedule_reply_pushes(loop: asyncio.AbstractEventLoop, replies: set[tuple[int, int]]) -> None:
    if not settings.KARVPN_SUPPORT_FCM_CREDENTIALS:
        return

    queued_at = datetime.now(UTC)
    for ticket_id, message_id in replies:
        task = loop.create_task(_deliver(ticket_id, message_id, queued_at, settings.KARVPN_SUPPORT_FCM_CREDENTIALS))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
