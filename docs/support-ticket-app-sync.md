# Support tickets: app unread counters and push delivery

Machine-API surface for the mobile app under `/tickets/by-telegram-id/{telegram_id}`
and `/tickets/by-user-id/{user_id}` (same machine key as the rest of the API).
Person-scoped routes only; admin abilities stay in `app/webapi/routes/tickets.py`.

## Endpoints

| Route | Body | Returns |
|---|---|---|
| `GET .../unread` | — | `{unread_count, tickets: [{ticket_id, unread_count, last_message_id}]}` |
| `POST .../{ticket_id}/read` | `{message_id}` | `{ok: true}`; 404 when the message is not in that ticket |
| `PUT .../push-device` | `{device_id, token, platform, locale}` | `{ok: true}` |
| `DELETE .../push-device` | `{device_id}` | `{ok: true}` |

`unread_count` also appears on every ticket item in the list and detail answers.
Only admin replies count as unread. Ticket detail messages sort by
`(created_at, id)` so same-timestamp rows keep insertion order.

`/unread` is registered before the `/{ticket_id}` detail route; do not reorder,
or `unread` matches `{ticket_id}` and answers 422.

## Read cursor

`tickets.last_read_message_id` (migration `0134`, server default `0`) is the one
cursor the app advances. `POST .../read` accepts any message id belonging to the
owned ticket and advances monotonically (`CASE` update — an older id never
downgrades the cursor). Because the default is `0`, deploying the migration
marks historical replies unread in the counters but never sends a push for them.

## Push devices

Table `ticket_push_devices`: primary key `device_id`, unique `token`, owner
`user_id` (CASCADE), `platform` (`android`/`ios`), `locale` (`ru`/`en`).
PUT is an upsert on `device_id`; a token arriving under a new `device_id`
moves to the new registration (login from a reinstalled app). A token is
delisted when FCM reports `UNREGISTERED` (delete is matched on
`device_id + registration_id` so it can never remove a re-registered row).
DELETE removes only the caller's own device and answers `{ok: true}` either way.

## Push delivery (FCM HTTP v1 → Android + APNs)

`app/database/ticket_message_events.py` listens on every SQLAlchemy session:
a flush records newly inserted admin replies, the commit hands them to
`app/services/ticket_reply_push.py` as fire-and-forget tasks on the running
event loop. This catches every entry path (bot handler, cabinet REST, support
websocket, machine API) without touching the reply paths, and the request that
writes the reply never waits for FCM.

Per reply, delivery re-checks in its own session that the ticket still owns an
admin message with that id and that each device still belongs to the ticket
owner and was registered before the reply was queued — so rolled-back replies,
logouts and token re-binds cannot produce a send. The payload carries only
data strings `ticket_id`/`message_id` plus a generic localized alert
(`TICKET_PUSH_TITLE`/`TICKET_PUSH_BODY`, locales `ru`/`en`); no message text,
no tokens in logs.

### Configuration

`KARVPN_SUPPORT_FCM_CREDENTIALS` — path to the Firebase service-account JSON.
Unset means the feature is off (no recording, no sends). Keep the file outside
git, mount it read-only (Compose volume or secret), and restrict the Google
service account to `roles/firebase.cloudmessaging.admin` on the FCM project.
The bot exchanges the key for an OAuth token (cached ~55 min) and posts to
`fcm.googleapis.com/v1/projects/{project_id}/messages:send`; iOS devices get
`apns` headers for alert delivery through APNs.

## Media downloads

Attachment download routes live in `app/webapi/routes/user_ticket_download.py`
(media-agent-owned) and are included into this router last, so they never
shadow `/unread` or `/{ticket_id}`.

## Tests

- `tests/test_webapi_ticket_app_notifications.py` — counters, cursor rules,
  device upsert/scoped logout, and end-to-end FCM delivery (mock transport):
  only committed fresh admin replies, deduped, current owners only.
- `tests/migrations/test_0134_ticket_app_notifications.py` — migration matches
  the models on PostgreSQL and reverts.
