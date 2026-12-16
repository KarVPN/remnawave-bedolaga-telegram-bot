"""Серверные счётчики непрочитанного, курсор прочтения и FCM-пуши ответов поддержки.

Курсор живёт в таблице ``tickets`` (миграция 0134), поэтому список, деталь и
``/unread`` считают одно и то же. Пуш — только по свежим админским ответам и
только по устройствам, привязанным к владельцу тикета; проверка повторяется в
момент доставки, чтобы откат транзакции, logout или переезд токена на другого
человека не могли отправить лишнего.
"""

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from sqlalchemy import event as sa_event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import database
from app.database.crud.ticket import TicketMessageCRUD
from app.database.crud.ticket_app_notifications import register_push_device
from app.database.models import Base, Ticket, TicketMessage, TicketPushDevice, User
from app.services import ticket_reply_push
from app.webapi.dependencies import get_db_session, require_api_token
from app.webapi.routes import user_tickets
from tests.fixtures.sqlite_memory import ensure_real_aiosqlite, memory_session


TABLES = [model.__table__ for model in (User, Ticket, TicketMessage, TicketPushDevice)]
TELEGRAM = '/tickets/by-telegram-id/700'
ACCOUNT = '/tickets/by-user-id/1'
OTHER_ACCOUNT = '/tickets/by-user-id/2'
CREATED_AT = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _push_disabled(monkeypatch):
    monkeypatch.setattr(settings, 'KARVPN_SUPPORT_FCM_CREDENTIALS', None)


def _message(ticket_id: int, *, admin: bool = True) -> TicketMessage:
    return TicketMessage(
        ticket_id=ticket_id,
        user_id=3 if admin else 1,
        message_text='private reply content',
        is_from_admin=admin,
        created_at=CREATED_AT,
    )


async def _seed(db):
    db.add_all([User(id=1, telegram_id=700), User(id=2), User(id=3)])
    await db.flush()
    db.add_all(
        [
            Ticket(id=11, user_id=1, title='First ticket', updated_at=CREATED_AT),
            Ticket(id=22, user_id=2, title='Other ticket'),
        ]
    )
    await db.commit()


def _app(db, monkeypatch):
    async def get_db():
        yield db

    async def find_user_by_telegram_id(db, telegram_id):
        return await db.scalar(select(User).where(User.telegram_id == telegram_id))

    monkeypatch.setattr(user_tickets, 'get_user_by_telegram_id', find_user_by_telegram_id)
    monkeypatch.setattr(user_tickets, 'get_user_by_id', lambda db, user_id: db.get(User, user_id))
    monkeypatch.setattr(settings, 'SUPPORT_SYSTEM_MODE', 'both')
    app = FastAPI()
    app.include_router(user_tickets.router, prefix='/tickets')
    app.dependency_overrides[get_db_session] = get_db
    app.dependency_overrides[require_api_token] = object
    return app


async def _call(app, method, path, body=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://bot') as client:
        return await client.request(method, path, json=body)


async def test_unread_cursor_is_shared_and_only_advances_to_an_owned_message(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        first = _message(11)
        displayed = _message(11, admin=False)
        later = _message(11)
        foreign = _message(22)
        db.add_all([first, displayed, later, foreign])
        await db.commit()
        app = _app(db, monkeypatch)

        response = await _call(app, 'GET', f'{TELEGRAM}/unread')
        assert response.status_code == 200
        assert response.json() == {
            'unread_count': 2,
            'tickets': [{'ticket_id': 11, 'unread_count': 2, 'last_message_id': later.id}],
        }
        detail = (await _call(app, 'GET', f'{ACCOUNT}/11')).json()
        assert [message['id'] for message in detail['messages']] == [first.id, displayed.id, later.id]
        assert detail['last_message']['id'] == later.id
        assert detail['unread_count'] == 2

        assert (await _call(app, 'POST', f'{ACCOUNT}/11/read', {'message_id': foreign.id})).status_code == 404
        assert (await _call(app, 'POST', f'{OTHER_ACCOUNT}/11/read', {'message_id': later.id})).status_code == 404
        assert (await _call(app, 'POST', f'{ACCOUNT}/11/read', {'message_id': 0})).status_code == 422
        for message_id in (displayed.id, first.id):
            assert (await _call(app, 'POST', f'{ACCOUNT}/11/read', {'message_id': message_id})).json() == {'ok': True}

        after = (await _call(app, 'GET', ACCOUNT)).json()['items'][0]
        assert after['unread_count'] == 1
        assert after['updated_at'] == detail['updated_at']
        assert (await _call(app, 'GET', f'{ACCOUNT}/unread')).json() == {
            'unread_count': 1,
            'tickets': [{'ticket_id': 11, 'unread_count': 1, 'last_message_id': later.id}],
        }
        assert (await _call(app, 'POST', f'{TELEGRAM}/11/read', {'message_id': later.id})).json() == {'ok': True}
        assert (await _call(app, 'GET', f'{ACCOUNT}/unread')).json() == {'unread_count': 0, 'tickets': []}


async def test_push_device_rebinds_by_token_and_logout_is_scoped(monkeypatch):
    async with memory_session(monkeypatch, TABLES) as db:
        await _seed(db)
        app = _app(db, monkeypatch)
        registration = {'device_id': 'installation-1', 'token': 'fcm-test-token', 'platform': 'ios', 'locale': 'en'}

        assert (await _call(app, 'PUT', f'{TELEGRAM}/push-device', registration)).json() == {'ok': True}
        assert (
            await _call(app, 'PUT', f'{ACCOUNT}/push-device', {**registration, 'platform': 'symbian'})
        ).status_code == 422
        registration['device_id'] = 'installation-2'
        assert (await _call(app, 'PUT', f'{OTHER_ACCOUNT}/push-device', registration)).json() == {'ok': True}

        assert (await _call(app, 'DELETE', f'{ACCOUNT}/push-device', {'device_id': 'installation-2'})).json() == {
            'ok': True
        }
        devices = (await db.scalars(select(TicketPushDevice))).all()
        assert [(device.device_id, device.user_id) for device in devices] == [('installation-2', 2)]

        assert (await _call(app, 'DELETE', f'{OTHER_ACCOUNT}/push-device', {'device_id': 'installation-2'})).json() == {
            'ok': True
        }
        assert (await db.scalars(select(TicketPushDevice))).all() == []


@contextlib.asynccontextmanager
async def _file_sessions(monkeypatch, tmp_path):
    """Файловая SQLite: сессии доставки живут на отдельных соединениях, как в проде."""
    ensure_real_aiosqlite(monkeypatch)
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/support.db')

    @sa_event.listens_for(engine.sync_engine, 'connect')
    def _pragmas(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA busy_timeout=5000')
        cursor.execute('PRAGMA journal_mode=WAL')
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(lambda connection: Base.metadata.create_all(connection, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(database, 'AsyncSessionLocal', maker)
    try:
        async with maker() as session:
            yield session
    finally:
        ticket_reply_push._tasks.clear()
        ticket_reply_push._cached_oauth = None
        await engine.dispose()


async def test_only_committed_new_admin_replies_push_to_current_owner_devices(monkeypatch, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    credentials = tmp_path / 'service-account.json'
    credentials.write_text(
        json.dumps(
            {
                'type': 'service_account',
                'project_id': 'example-project',
                'client_email': 'fcm@example-project.iam.gserviceaccount.com',
                'private_key': key.private_bytes(
                    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
                ).decode(),
            }
        ),
        encoding='utf-8',
    )
    sends = []

    def fcm(request):
        if request.url.host == 'oauth2.googleapis.com':
            assertion = httpx.QueryParams(request.content.decode())['assertion']
            claims = jwt.decode(assertion, key.public_key(), algorithms=['RS256'], audience=str(request.url))
            assert claims['scope'] == 'https://www.googleapis.com/auth/firebase.messaging'
            return httpx.Response(200, json={'access_token': 'test-access-token', 'expires_in': 3600})
        assert str(request.url) == 'https://fcm.googleapis.com/v1/projects/example-project/messages:send'
        assert request.headers['Authorization'] == 'Bearer test-access-token'
        message = json.loads(request.content)['message']
        sends.append(message)
        if message['token'] == 'invalid-token':
            return httpx.Response(404, json={'error': {'details': [{'errorCode': 'UNREGISTERED'}]}})
        return httpx.Response(200)

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(fcm), **kwargs)

    monkeypatch.setattr(ticket_reply_push, 'httpx', SimpleNamespace(AsyncClient=client))

    async with _file_sessions(monkeypatch, tmp_path) as db:
        await _seed(db)
        await register_push_device(db, 1, 'iPhone', 'ios-token', 'ios', 'ru')
        await register_push_device(db, 1, 'Android', 'android-token', 'android', 'en')
        await register_push_device(db, 1, 'unregistered', 'invalid-token', 'android', 'en')
        await register_push_device(db, 2, 'OtherDevice', 'other-token', 'android', 'en')

        db.add(_message(11))
        await db.commit()
        await asyncio.gather(*ticket_reply_push._tasks)
        assert sends == []

        monkeypatch.setattr(settings, 'KARVPN_SUPPORT_FCM_CREDENTIALS', str(credentials))
        savepoint = await db.begin_nested()
        db.add(_message(11))
        await db.flush()
        await savepoint.rollback()
        db.add(_message(11, admin=False))
        await db.commit()
        await asyncio.gather(*ticket_reply_push._tasks)
        assert sends == []

        reply_a = _message(11)
        db.add(reply_a)
        await db.commit()
        await asyncio.gather(*ticket_reply_push._tasks)
        assert {int(message['data']['message_id']) for message in sends} == {reply_a.id}

        with patch('app.services.event_emitter.event_emitter.emit'):
            reply_b = await TicketMessageCRUD.add_message(db, 11, 3, 'second private reply', is_from_admin=True)
        await asyncio.gather(*ticket_reply_push._tasks)

        assert {(int(m['data']['message_id']), m['token']) for m in sends} == {
            (reply_a.id, 'ios-token'),
            (reply_a.id, 'android-token'),
            (reply_a.id, 'invalid-token'),
            (reply_b.id, 'ios-token'),
            (reply_b.id, 'android-token'),
        }
        for send in sends:
            assert send['data']['ticket_id'] == '11'
            assert set(send['data']) == {'ticket_id', 'message_id'}
            assert 'private' not in json.dumps(send)
        bodies = {message['token']: message['notification']['body'] for message in sends}
        assert bodies == {
            'ios-token': 'У вас новый ответ от поддержки.',
            'android-token': 'You have a new reply from support.',
            'invalid-token': 'You have a new reply from support.',
        }
        assert all('apns' in message for message in sends if message['token'] == 'ios-token')
        assert all('apns' not in message for message in sends if message['token'] != 'ios-token')

        async with database.AsyncSessionLocal() as probe:
            assert await probe.get(TicketPushDevice, 'unregistered') is None
