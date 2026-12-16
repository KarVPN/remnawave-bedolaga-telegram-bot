from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import bot_factory
from app.config import settings
from app.database.models import TicketMessage
from app.services.ticket_media_service import MAX_TICKET_MEDIA_DOWNLOAD_BYTES
from app.webapi.dependencies import get_db_session, web_api_token_service
from app.webapi.routes import user_ticket_download as route
from app.webapi.routes.user_tickets import router as user_tickets_router


LEGACY_FILE = 'LEGACY_TELEGRAM_FILE_ID'
PHOTO_FILE = 'PHOTO_TELEGRAM_FILE_ID'
DOCUMENT_FILE = 'DOCUMENT_TELEGRAM_FILE_ID'
URL = '/tickets/by-telegram-id/123/7/messages/21/media'
HEADERS = {'X-API-Key': 'test-key'}
pytestmark = pytest.mark.asyncio


class _DownloadBot:
    def __init__(self):
        self.session = SimpleNamespace(close=AsyncMock())
        self.file_id = None
        self.file_size = None
        self.filename = 'photo.jpg'
        self.chunks = [b'photo bytes']
        self.download_started = False

    async def get_file(self, file_id):
        self.file_id = file_id
        return SimpleNamespace(file_path='attachments/' + self.filename, file_size=self.file_size)

    async def download_file(self, file_path, *, destination, seek):
        assert file_path == 'attachments/' + self.filename
        self.download_started = True
        for chunk in self.chunks:
            destination.write(chunk)


@pytest_asyncio.fixture
async def media_client(monkeypatch):
    app = FastAPI()
    app.include_router(user_tickets_router, prefix='/tickets')
    message = TicketMessage(id=21, ticket_id=7, media_file_id=LEGACY_FILE)
    db = SimpleNamespace(get=AsyncMock(return_value=message), commit=AsyncMock())
    app.dependency_overrides[get_db_session] = lambda: db
    monkeypatch.setattr(web_api_token_service, 'authenticate', AsyncMock(return_value=object()))
    monkeypatch.setattr(type(settings), 'is_support_tickets_enabled', lambda _: True)
    monkeypatch.setattr(route, 'get_user_by_telegram_id', AsyncMock(return_value=SimpleNamespace(id=9)))
    ticket = SimpleNamespace(id=7, user_id=9)
    monkeypatch.setattr(route.TicketCRUD, 'get_ticket_by_id', AsyncMock(return_value=ticket))
    bot = _DownloadBot()
    monkeypatch.setattr(bot_factory, 'create_bot', lambda: bot)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://bot') as client:
        yield client, ticket, message, bot


async def test_download_uses_legacy_file_and_cabinet_safe_headers(media_client):
    client, _, _, bot = media_client

    response = await client.get(f'{URL}/0?file_id=IGNORED_TELEGRAM_FILE_ID', headers=HEADERS)

    assert response.status_code == 200
    assert response.content == b'photo bytes'
    assert response.headers['content-type'] == 'image/jpeg'
    assert response.headers['content-disposition'] == 'inline; filename="photo.jpg"'
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.headers['x-content-type-options'] == 'nosniff'
    assert bot.file_id == LEGACY_FILE
    bot.session.close.assert_awaited_once()


async def test_download_uses_gallery_index_and_sanitizes_opaque_download(media_client):
    client, _, message, bot = media_client
    message.media_items = [{'type': 'photo', 'file_id': PHOTO_FILE}, {'type': 'document', 'file_id': DOCUMENT_FILE}]
    bot.filename = 'some\\report"\r\n📝.html'
    bot.chunks = [b'<html/>']

    response = await client.get(f'{URL}/1', headers=HEADERS)

    assert response.status_code == 200
    assert response.content == b'<html/>'
    assert response.headers['content-type'] == 'application/octet-stream'
    assert response.headers['content-disposition'] == 'attachment; filename="report___.html"'
    assert bot.file_id == DOCUMENT_FILE


@pytest.mark.parametrize(
    ('case', 'expected'),
    [('anonymous', 401), ('disabled', 403), ('owner', 404), ('message', 404), ('index', 404), ('url', 404)],
)
async def test_inaccessible_or_invalid_attachment_never_reaches_telegram(media_client, monkeypatch, case, expected):
    client, ticket, message, bot = media_client
    if case == 'disabled':
        monkeypatch.setattr(type(settings), 'is_support_tickets_enabled', lambda _: False)
    elif case == 'owner':
        ticket.user_id = 10
    elif case == 'message':
        message.ticket_id = 8
    elif case == 'url':
        message.media_file_id = 'https://example.test/attachment'

    index = -1 if case == 'index' else 0
    response = await client.get(f'{URL}/{index}', headers={} if case == 'anonymous' else HEADERS)

    assert response.status_code == expected
    assert bot.file_id is None


@pytest.mark.parametrize('size_known', [True, False])
async def test_oversize_is_rejected_with_or_without_telegram_size(media_client, size_known):
    client, _, _, bot = media_client
    limit = MAX_TICKET_MEDIA_DOWNLOAD_BYTES
    assert limit == 20 * 1024 * 1024
    if size_known:
        bot.file_size = limit + 1
    else:
        chunk = b'x' * (64 * 1024)
        bot.chunks = [chunk] * (limit // len(chunk)) + [b'x']

    response = await client.get(f'{URL}/0', headers=HEADERS)

    assert response.status_code == 413
    assert bot.download_started is not size_known
    bot.session.close.assert_awaited_once()
