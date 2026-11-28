"""Telegram Channel — aiogram-based bot that routes messages to ChatService.

Supports two modes (configured in channels table, NixOS-style):
- **polling** (default): Long polling via dp.start_polling(). No webhook needed.
- **webhook**: Receives messages via POST /telegram/webhook.

Access is restricted via an allowlist stored in the channels table.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

import uuid

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from mycelos.chat.events import ChatEvent
from mycelos.chat.service import ChatService
from mycelos.i18n import t

logger = logging.getLogger("mycelos.telegram")

# Module-level dispatcher — shared across the Gateway
dp = Dispatcher()

# These are set during setup
_bot: Bot | None = None
_chat_service: ChatService | None = None
_app: Any | None = None  # App instance — avoid accessing _chat_service._app
_session_map: dict[int, str] = {}  # telegram_user_id → mycelos_session_id
_webhook_secret: str | None = None
_allowed_users: set[int] = set()  # Telegram user IDs allowed to use the bot
_polling_thread: threading.Thread | None = None
_polling_loop: asyncio.AbstractEventLoop | None = None
_polling_task: asyncio.Task | None = None
_pending_permissions: dict[str, dict] = {}  # permission_id → {telegram_user_id, permission}
# Maps session_id → filename of an attachment uploaded without a caption.
# Cleared when the next text message arrives in that session — that text
# becomes the user's question and the attachment is already in the
# session's attachments folder, so the Multi-Part build picks it up.
_pending_attachments: dict[str, str] = {}


def _mycelos_base_url() -> str:
    """Absolute URL base for Web-UI links shown in Telegram.

    Telegram clients can't open `localhost` URLs (the user is usually
    on a phone, not the host computer), so any link we emit needs an
    absolute host. Uses MYCELOS_PUBLIC_URL when set; otherwise falls
    back to http://localhost:9100 — paired with the hint text the user
    knows what to do.
    """
    import os
    return os.environ.get("MYCELOS_PUBLIC_URL", "http://localhost:9100").rstrip("/")


def _build_permission_keyboard(permission_id: str, agent_name: str) -> InlineKeyboardMarkup:
    """Build inline keyboard for permission prompt."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t("permission.button.allow_session", agent=agent_name),
                callback_data=f"perm:allow_session:{permission_id}"),
            InlineKeyboardButton(
                text=t("permission.button.allow_always", agent=agent_name),
                callback_data=f"perm:allow_always:{permission_id}"),
        ],
        [
            InlineKeyboardButton(
                text=t("permission.button.allow_all"),
                callback_data=f"perm:allow_all:{permission_id}"),
            InlineKeyboardButton(
                text=t("permission.button.deny"),
                callback_data=f"perm:deny:{permission_id}"),
        ],
        [
            InlineKeyboardButton(
                text=t("permission.button.never", agent=agent_name),
                callback_data=f"perm:never:{permission_id}"),
        ],
    ])


def _parse_permission_callback(data: str) -> tuple[str, str] | None:
    """Parse 'perm:{decision}:{id}' callback data. Returns (decision, perm_id) or None."""
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "perm":
        return None
    return parts[1], parts[2]


# Approval cards (Package 8, slice 5) get inline buttons. The callback names
# only the action and the proposal id; the server decides what it does.
_PROPOSAL_PREFIX = "prop"


def _approval_card_proposal(event: ChatEvent) -> str | None:
    """The proposal id of an approval card widget event, else None."""
    if event.type != "widget" or not isinstance(event.data, dict):
        return None
    view = event.data.get("widget")
    if not isinstance(view, dict) or view.get("type") != "approval_card":
        return None
    data = view.get("data") if isinstance(view.get("data"), dict) else {}
    proposal = data.get("proposal")
    return proposal if isinstance(proposal, str) and proposal else None


def _split_approval_cards(events: list[ChatEvent]) -> tuple[list[ChatEvent], list[dict]]:
    """Separate approval cards (sent with buttons) from the rest of a turn."""
    rest: list[ChatEvent] = []
    cards: list[dict] = []
    for event in events:
        if _approval_card_proposal(event):
            cards.append(event.data["widget"])
        else:
            rest.append(event)
    return rest, cards


def _approval_card_text(view: dict) -> str:
    """Title and fallback text of a card, without the numbered action list."""
    fallback = view.get("fallback_text") if isinstance(view.get("fallback_text"), str) else ""
    # The fallback lists the actions as "1. Label"; the buttons replace them.
    data = view.get("data") if isinstance(view.get("data"), dict) else {}
    numbered = {f"{i}. {a.get('label')}" for i, a in enumerate(data.get("actions") or [], 1)
                if isinstance(a, dict)}
    body = "\n".join(line for line in fallback.split("\n") if line not in numbered)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    title = view.get("title") if isinstance(view.get("title"), str) else ""
    return f"*{title}*\n{body}" if title else body


def _build_proposal_keyboard(view: dict) -> InlineKeyboardMarkup:
    proposal = view["data"]["proposal"]
    rows = []
    for action in view["data"].get("actions") or []:
        if not isinstance(action, dict) or not isinstance(action.get("id"), str):
            continue
        rows.append([InlineKeyboardButton(
            text=str(action.get("label") or action["id"]),
            callback_data=f"{_PROPOSAL_PREFIX}:{action['id']}:{proposal}",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _parse_proposal_callback(data: str | None) -> tuple[str, str] | None:
    """Parse 'prop:{action}:{proposal_id}'. Returns (action, proposal_id) or None."""
    parts = (data or "").split(":")
    if len(parts) != 3 or parts[0] != _PROPOSAL_PREFIX or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def _proposal_result_text(result: dict) -> str:
    """The outcome line after a card button, same wording as the web chat."""
    status = result.get("status") or ""
    if status == "moved":
        key = "web.views.result.moved_rule" if result.get("rule") else "web.views.result.moved"
        return t(key, count=result.get("moved") or 1)
    if status == "attached":
        return t("web.views.result.attached_not_started"
                 if result.get("import") == "not_started" else "web.views.result.attached")
    if status in ("accepted", "task", "ask_where", "cancelled"):
        return t("web.views.result." + status)
    return t("web.views.result.cancelled") if not status else status


def _proposal_error_text(code: str) -> str:
    key = code if code in ("expired", "already_resolved") else "failed"
    return t("web.views.error." + key)


def setup_telegram(
    bot_token: str,
    chat_service: ChatService,
    webhook_secret: str | None = None,
    allowed_users: list[int] | None = None,
    app: Any | None = None,
) -> Bot:
    """Initialize the Telegram bot with a token and ChatService.

    Args:
        bot_token: The Telegram Bot API token from @BotFather.
        chat_service: The Mycelos ChatService instance.
        webhook_secret: Secret for webhook verification (webhook mode only).
        allowed_users: List of Telegram user IDs allowed to use the bot.

    Returns:
        The configured Bot instance.
    """
    global _bot, _chat_service, _webhook_secret, _app
    _bot = Bot(token=bot_token, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    _chat_service = chat_service
    _webhook_secret = webhook_secret
    _app = app

    # Set allowlist — coerce to int. Values may arrive as strings when
    # they come from the channels table (JSON-encoded) or from the web
    # wizard, where input fields hand back strings. The check at
    # is_user_allowed compares against message.from_user.id (int), so
    # an un-coerced string would always miss.
    _allowed_users.clear()
    if allowed_users:
        for u in allowed_users:
            try:
                _allowed_users.add(int(u))
            except (TypeError, ValueError):
                logger.warning("Telegram allowlist: skipping non-numeric user %r", u)

    logger.info(
        "Telegram bot initialized (allowed_users: %s, webhook_secret: %s)",
        list(_allowed_users) if _allowed_users else "any",
        "set" if webhook_secret else "none",
    )
    return _bot


_last_update_seen: float = 0.0  # monotonic ts of the last incoming update
_polling_started_at: float = 0.0  # monotonic ts of when polling last started
_heartbeat_thread: threading.Thread | None = None
_heartbeat_stop = threading.Event()


@dp.update.outer_middleware()
async def _trace_updates_middleware(handler, event, data):
    """Log every incoming Telegram update at INFO.

    Long-polling is opaque from the outside — when nothing arrives we
    can't tell if Telegram has nothing for us or if our HTTP roundtrip
    is broken. Logging each update at INFO makes traffic visible in
    the regular gateway log (no --debug needed) while staying terse
    (one short line per update, no content).
    """
    global _last_update_seen
    _last_update_seen = time.monotonic()
    try:
        update_id = getattr(event, "update_id", "?")
        # Best-effort summary of what's inside (avoids dumping content).
        kind = "?"
        if getattr(event, "message", None):
            kind = "message"
        elif getattr(event, "edited_message", None):
            kind = "edited_message"
        elif getattr(event, "callback_query", None):
            kind = "callback_query"
        elif getattr(event, "channel_post", None):
            kind = "channel_post"
        logger.info("Telegram update received: id=%s kind=%s", update_id, kind)
    except Exception:
        pass
    return await handler(event, data)


def _start_heartbeat(interval: float = 60.0) -> None:
    """Periodically log polling-thread health so silent hangs are visible.

    aiogram's long-poll tick is invisible by default — a stuck HTTP
    roundtrip looks identical to "no updates queued". This thread logs
    every `interval` seconds at INFO: thread alive, seconds since the
    last update was received, and seconds since polling started. If
    the thread dies, it logs a WARNING (separate signal from a healthy
    quiet idle).
    """
    global _heartbeat_thread
    if _heartbeat_thread and _heartbeat_thread.is_alive():
        return

    _heartbeat_stop.clear()

    def _run() -> None:
        while not _heartbeat_stop.wait(interval):
            try:
                alive = bool(_polling_thread and _polling_thread.is_alive())
                now = time.monotonic()
                since_update = (
                    f"{now - _last_update_seen:.0f}s"
                    if _last_update_seen else "never"
                )
                uptime = (
                    f"{now - _polling_started_at:.0f}s"
                    if _polling_started_at else "?"
                )
                if not alive and _polling_started_at:
                    logger.warning(
                        "Telegram polling thread is NOT alive (uptime=%s, "
                        "last_update=%s)",
                        uptime, since_update,
                    )
                else:
                    logger.info(
                        "Telegram polling heartbeat: alive=%s last_update=%s "
                        "uptime=%s",
                        alive, since_update, uptime,
                    )
            except Exception:
                logger.debug("heartbeat tick failed", exc_info=True)

    _heartbeat_thread = threading.Thread(
        target=_run, daemon=True, name="telegram-heartbeat",
    )
    _heartbeat_thread.start()


# Backoff schedule for polling auto-restart. Each entry is the number
# of seconds to wait before the next reconnect attempt. The last entry
# is reused for any subsequent failures (steady-state cap).
_POLLING_BACKOFF_SCHEDULE: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0, 120.0)

# A polling run that lasted at least this long counts as "healthy" and
# resets the backoff counter — without this guard a single multi-minute
# hang would still be treated as an early failure when it eventually
# breaks, and we'd never escape the slow side of the backoff schedule.
_POLLING_HEALTHY_AFTER_SEC: float = 30.0


def start_polling() -> threading.Thread | None:
    """Start long polling in a daemon thread with auto-restart.

    The wrapper thread runs ``dp.start_polling`` in a loop: on any
    exception (network blip, Telegram 5xx, asyncio cancel) it logs the
    error and reconnects with exponential backoff, so a single hiccup
    no longer takes the bot offline until the next gateway restart.

    Two intentional exceptions to the restart loop:

    - HTTP 409 ``Conflict`` — another process is polling the same
      bot. Restarting would just fight it; we log a WARNING and stop.
    - ``_heartbeat_stop`` is set (via ``stop_polling``) — a clean
      shutdown should not respawn.

    Returns the thread, or None if bot is not initialized.
    """
    global _polling_thread, _polling_started_at

    if not _bot:
        logger.warning("Cannot start polling: bot not initialized")
        return None

    if _polling_thread and _polling_thread.is_alive():
        logger.warning("Polling already running")
        return _polling_thread

    def _run_polling() -> None:
        global _polling_started_at, _polling_loop, _polling_task
        attempt = 0
        while not _heartbeat_stop.is_set():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            run_started = time.monotonic()
            _polling_started_at = run_started
            try:
                # handle_signals=False — signal handlers only work in
                # the main thread; we're in a daemon worker.
                # aiogram keeps these events across runs; each worker owns a new loop.
                dp._stop_signal = None
                dp._stopped_signal = None
                _polling_loop = loop
                _polling_task = loop.create_task(dp.start_polling(_bot, handle_signals=False))
                if _heartbeat_stop.is_set():
                    _polling_task.cancel()
                loop.run_until_complete(_polling_task)
                # Clean exit (e.g. dp.shutdown via stop_polling). Do
                # not respawn — the user asked us to stop.
                logger.info("Telegram polling exited cleanly")
                return
            except asyncio.CancelledError:
                return
            except Exception as e:
                run_secs = time.monotonic() - run_started
                msg = str(e)

                # Conflict means another instance is polling this bot.
                # Auto-restarting would just thrash; bail loud instead.
                if "Conflict" in msg or "terminated by other getUpdates" in msg:
                    logger.warning(
                        "Telegram polling conflict — another process is "
                        "polling this bot. Not auto-restarting. (%s)",
                        msg,
                    )
                    return

                # Healthy run that died — treat as fresh failure.
                if run_secs >= _POLLING_HEALTHY_AFTER_SEC:
                    attempt = 0

                delay = _POLLING_BACKOFF_SCHEDULE[
                    min(attempt, len(_POLLING_BACKOFF_SCHEDULE) - 1)
                ]
                attempt += 1
                logger.warning(
                    "Telegram polling crashed after %.1fs (attempt #%d): %s "
                    "— retrying in %.0fs",
                    run_secs, attempt, msg, delay,
                )
                # Use the heartbeat stop event so a concurrent
                # stop_polling() interrupts the wait immediately.
                if _heartbeat_stop.wait(delay):
                    return
            finally:
                _polling_task = None
                _polling_loop = None
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()
                except Exception:
                    pass

    _heartbeat_stop.clear()
    _polling_thread = threading.Thread(
        target=_run_polling,
        daemon=True,
        name="telegram-polling",
    )
    _polling_thread.start()
    _polling_started_at = time.monotonic()
    _start_heartbeat()
    logger.info("Telegram polling started (auto-restart enabled)")
    return _polling_thread


def stop_polling() -> None:
    """Stop polling gracefully."""
    global _polling_thread
    _heartbeat_stop.set()
    if _polling_thread and _polling_thread.is_alive():
        if _polling_loop and _polling_task and not _polling_loop.is_closed():
            _polling_loop.call_soon_threadsafe(_polling_task.cancel)
        _polling_thread.join(timeout=10)
        if _polling_thread.is_alive():
            raise RuntimeError("Telegram receiver did not stop")
        logger.info("Telegram polling stopped")
    _polling_thread = None


def verify_webhook_secret(request_secret: str | None) -> bool:
    """Verify the webhook secret token from Telegram.

    Fail-closed: no secret configured = reject all webhooks (Constitution Rule 3).
    Polling mode does not use webhooks, so this only matters for webhook mode.
    """
    if _webhook_secret is None:
        logger.warning("Telegram webhook secret not configured — rejecting request (fail-closed)")
        return False
    import hmac
    return hmac.compare_digest(request_secret or "", _webhook_secret or "")


def is_user_allowed(user_id: int) -> bool:
    """Check if a Telegram user is allowed to use the bot.

    Fail-closed: an empty allowlist means NO users are allowed
    (Constitution Rule 3). The allowlist must be populated at setup time
    (``mycelos connector setup telegram``). There is deliberately no
    "auto-trust the first sender" bootstrap: whoever discovered the bot
    handle first would otherwise gain permanent access.
    """
    if not _allowed_users:
        logger.warning("Telegram allowlist is empty — blocking user %s (fail-closed)", user_id)
        return False
    return user_id in _allowed_users


def get_bot() -> Bot | None:
    """Get the current bot instance."""
    return _bot


def get_allowed_users() -> set[int]:
    """Get the current allowlist."""
    return _allowed_users.copy()


@dp.callback_query(F.data.startswith("perm:"))
async def handle_permission_callback(callback: types.CallbackQuery) -> None:
    """Handle permission button clicks."""
    if not _chat_service:
        await callback.answer(t("telegram.service_not_ready"))
        return

    result = _parse_permission_callback(callback.data)
    if not result:
        await callback.answer(t("telegram.invalid_callback"))
        return

    decision_key, perm_id = result
    pending = _pending_permissions.get(perm_id)

    if not pending:
        await callback.answer(t("permission.expired"))
        return

    # SECURITY: verify the clicking user matches the requesting user
    if callback.from_user.id != pending["telegram_user_id"]:
        await callback.answer(t("telegram.not_your_permission"))
        return

    # Map callback to numeric input for _handle_permission_response
    DECISION_MAP = {
        "allow_session": "1",
        "allow_always": "2",
        "allow_all": "3",
        "deny": "4",
        "never": "5",
    }
    numeric = DECISION_MAP.get(decision_key, "4")

    # Remove from pending
    del _pending_permissions[perm_id]

    # Process via ChatService
    user_id = pending["telegram_user_id"]
    session_id = _get_session(user_id)
    try:
        events = _chat_service.handle_message(
            numeric, session_id, f"telegram:{user_id}"
        )
    except Exception as e:
        logger.error("Permission callback error: %s", e)
        events = []

    # Edit original message to show result
    decision_labels = {
        "allow_session": t("permission.decision.allow_session"),
        "allow_always": t("permission.decision.allow_always"),
        "allow_all": t("permission.decision.allow_all"),
        "deny": t("permission.decision.deny"),
        "never": t("permission.decision.never"),
    }
    label = decision_labels.get(decision_key, t("permission.decision.processed"))
    try:
        await callback.message.edit_text(
            f"{callback.message.text}\n\n✅ {label}",
            reply_markup=None,
        )
    except Exception:
        pass  # Message may have been deleted
    await callback.answer(label)

    # Send response if any
    response_text = _render_events(events)
    if response_text:
        await _safe_answer(callback.message, response_text)


@dp.callback_query(F.data.startswith(_PROPOSAL_PREFIX + ":"))
async def handle_proposal_callback(callback: types.CallbackQuery) -> None:
    """An approval card button. Fail-closed: only allowed users, and only
    the user the card was made for (the proposal is looked up by their id)."""
    user_id = callback.from_user.id if callback.from_user else 0
    if not is_user_allowed(user_id):
        await callback.answer(t("telegram.not_your_permission"))
        return
    if _app is None:
        await callback.answer(t("telegram.service_not_ready"))
        return
    parsed = _parse_proposal_callback(callback.data)
    if not parsed:
        await callback.answer(t("telegram.invalid_callback"))
        return
    action, proposal_id = parsed

    from mycelos.knowledge.proposals import ProposalError, ProposalService
    service = ProposalService(_app, f"telegram:{user_id}")
    try:
        result = await asyncio.to_thread(service.resolve, proposal_id, action)
    except ProposalError as exc:
        note = _proposal_error_text(exc.code)
        if exc.code in ("expired", "already_resolved", "not_found"):
            # The card cannot be answered any more: drop its buttons.
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        await callback.answer(note, show_alert=exc.code not in ("expired", "already_resolved"))
        return
    except Exception:
        logger.warning("Telegram proposal callback failed", exc_info=True)
        await callback.answer(_proposal_error_text("failed"), show_alert=True)
        return

    note = _proposal_result_text(result)
    try:
        await callback.message.edit_text(
            f"{callback.message.text}\n\n✅ {note}", reply_markup=None, parse_mode=None,
        )
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    await callback.answer(note)


async def _send_events(message: types.Message, events: list[ChatEvent]) -> None:
    """Send a chat turn: approval cards with buttons, then the text."""
    rest, cards = _split_approval_cards(events)
    for card in cards:
        text = _approval_card_text(card)
        keyboard = _build_proposal_keyboard(card)
        try:
            await message.answer(text, parse_mode=ParseMode.MARKDOWN, reply_markup=keyboard)
        except Exception:
            try:
                await message.answer(_strip_markdown(text), parse_mode=None, reply_markup=keyboard)
            except Exception:
                logger.warning("Could not send approval card to Telegram", exc_info=True)
    response_text = _render_events(rest)
    if response_text:
        for chunk in _split_message(response_text, 4000):
            await _safe_answer(message, chunk)


async def _process_telegram_chat(
    message: types.Message,
    text: str,
    session_id: str,
    user_id: int,
) -> None:
    """Run a chat turn for a Telegram message, with continuous typing indicator."""
    if not _chat_service or not _bot:
        return
    chat_id = message.chat.id
    typing_active = True

    async def _keep_typing() -> None:
        while typing_active:
            try:
                await _bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass
            await asyncio.sleep(4)

    typing_task = asyncio.create_task(_keep_typing())
    try:
        events = await asyncio.to_thread(
            _chat_service.handle_message,
            message=text,
            session_id=session_id,
            user_id=f"telegram:{user_id}",
            channel="telegram",
        )
    finally:
        typing_active = False
        typing_task.cancel()

    await _send_events(message, events)


@dp.message(F.document)
async def handle_document(message: types.Message) -> None:
    """Save the document to the session's attachment folder. If the
    message has a caption, treat it as the user's question and run a
    normal chat turn — the Multi-Part build picks the file up. If no
    caption, stash a pending_attachment marker and ask "Was möchtest du
    wissen?" so the next text turn carries the question.
    """
    if not _chat_service or not _bot or not _app:
        return
    user_id = message.from_user.id if message.from_user else 0
    if not is_user_allowed(user_id):
        await message.answer(
            t("telegram.not_authorized", user_id=user_id),
            parse_mode=ParseMode.MARKDOWN,
        )
        logger.warning("Unauthorized Telegram document from: %s", user_id)
        return

    doc = message.document
    if doc is None:
        return

    # Fast pre-check using Telegram's reported size (may be None for some
    # messages). The post-download check still runs as a true-bytes guard.
    from mycelos.files.session_attachments import SIZE_CAPS_BYTES, content_kind
    pre_kind = content_kind(Path(doc.file_name or f"doc-{doc.file_unique_id}"))
    if pre_kind == "unsupported":
        await _safe_answer(message, t("telegram.attachment_unsupported", filename=doc.file_name or "unknown"))
        return
    pre_cap_key = "pdf" if pre_kind == "document" else pre_kind
    pre_cap = SIZE_CAPS_BYTES.get(pre_cap_key, 0)
    if pre_cap and doc.file_size and doc.file_size > pre_cap:
        await _safe_answer(
            message,
            t("telegram.attachment_too_large",
              size_mb=doc.file_size // 1024 // 1024,
              cap_mb=pre_cap // 1024 // 1024,
              kind=pre_kind),
        )
        return

    await _bot.send_chat_action(message.chat.id, "typing")

    try:
        file = await _bot.get_file(doc.file_id)
        data = await _bot.download_file(file.file_path)
        file_bytes = data.read()
    except Exception as e:
        logger.error("Document download failed: %s", e, exc_info=True)
        await _safe_answer(message, t("telegram.file_process_failed"))
        return

    from mycelos.files.session_attachments import (
        SessionAttachmentStore, SIZE_CAPS_BYTES, content_kind,
    )

    filename = doc.file_name or f"doc-{doc.file_unique_id}"
    kind = content_kind(Path(filename))
    if kind == "unsupported":
        await _safe_answer(message, t("telegram.attachment_unsupported", filename=filename))
        return

    cap_key = "pdf" if kind == "document" else kind
    cap = SIZE_CAPS_BYTES.get(cap_key, 0)
    if cap and len(file_bytes) > cap:
        await _safe_answer(
            message,
            t("telegram.attachment_too_large",
              size_mb=len(file_bytes) // 1024 // 1024,
              cap_mb=cap // 1024 // 1024,
              kind=kind),
        )
        return

    session_id = _get_session(user_id)
    store = SessionAttachmentStore(_app.data_dir / "sessions")
    try:
        saved = store.save(session_id, file_bytes, filename)
    except ValueError as e:
        await _safe_answer(message, t("telegram.save_failed", error=str(e)))
        return

    try:
        _app.audit.log(
            "chat.attachment_uploaded",
            details={
                "session_id": session_id,
                "filename": saved.name,
                "kind": kind,
                "size": len(file_bytes),
                "channel": "telegram",
            },
            user_id=f"telegram:{user_id}",
        )
    except Exception:
        logger.exception("Failed to audit Telegram attachment upload")

    if message.caption:
        # Caption = question. Process a normal chat turn; the Multi-Part
        # build will see the freshly-saved attachment.
        await _process_telegram_chat(message, message.caption, session_id, user_id)
    else:
        if session_id in _pending_attachments:
            logger.debug(
                "Overwriting pending attachment %s → %s for session %s",
                _pending_attachments[session_id], saved.name, session_id[:8],
            )
        _pending_attachments[session_id] = saved.name
        await _safe_answer(message, t("telegram.attachment_caption_prompt"))


@dp.message(F.photo)
async def handle_photo(message: types.Message) -> None:
    """Save the photo to the session's attachment folder. Same caption /
    no-caption logic as handle_document.
    """
    if not _chat_service or not _bot or not _app:
        return
    user_id = message.from_user.id if message.from_user else 0
    if not is_user_allowed(user_id):
        await message.answer(
            t("telegram.not_authorized", user_id=user_id),
            parse_mode=ParseMode.MARKDOWN,
        )
        logger.warning("Unauthorized Telegram photo from: %s", user_id)
        return

    photo = message.photo[-1] if message.photo else None
    if photo is None:
        return

    try:
        file = await _bot.get_file(photo.file_id)
        data = await _bot.download_file(file.file_path)
        photo_bytes = data.read()
    except Exception as e:
        logger.error("Photo download failed: %s", e, exc_info=True)
        await _safe_answer(message, t("telegram.photo_save_failed"))
        return

    from mycelos.files.session_attachments import (
        SessionAttachmentStore, SIZE_CAPS_BYTES,
    )

    if len(photo_bytes) > SIZE_CAPS_BYTES["image"]:
        await _safe_answer(
            message,
            t("telegram.image_too_large",
              size_mb=len(photo_bytes) // 1024 // 1024,
              cap_mb=SIZE_CAPS_BYTES["image"] // 1024 // 1024),
        )
        return

    filename = f"photo-{photo.file_unique_id}.jpg"
    session_id = _get_session(user_id)
    store = SessionAttachmentStore(_app.data_dir / "sessions")
    try:
        saved = store.save(session_id, photo_bytes, filename)
    except ValueError as e:
        await _safe_answer(message, t("telegram.save_failed", error=str(e)))
        return

    try:
        _app.audit.log(
            "chat.attachment_uploaded",
            details={
                "session_id": session_id,
                "filename": saved.name,
                "kind": "image",
                "size": len(photo_bytes),
                "channel": "telegram",
            },
            user_id=f"telegram:{user_id}",
        )
    except Exception:
        logger.exception("Failed to audit Telegram photo upload")

    if message.caption:
        await _process_telegram_chat(message, message.caption, session_id, user_id)
    else:
        if session_id in _pending_attachments:
            logger.debug(
                "Overwriting pending attachment %s → %s for session %s",
                _pending_attachments[session_id], saved.name, session_id[:8],
            )
        _pending_attachments[session_id] = saved.name
        await _safe_answer(message, t("telegram.attachment_caption_prompt"))


@dp.message(F.voice)
async def handle_voice_message(message: types.Message) -> None:
    """Handle incoming voice messages — transcribe and process as text."""
    if not _chat_service or not _bot:
        return

    user_id = message.from_user.id if message.from_user else 0

    # Check allowlist
    if not is_user_allowed(user_id):
        await message.answer(
            t("telegram.not_authorized", user_id=user_id),
            parse_mode=ParseMode.MARKDOWN,
        )
        logger.warning("Unauthorized Telegram voice from: %s", user_id)
        return

    # Check proxy is available
    if not _app or not _app.proxy_client:
        await _safe_answer(message, t("telegram.voice_needs_gateway"))
        return

    logger.debug("Telegram voice from %s (%ds)", user_id, message.voice.duration or 0)

    # Typing indicator
    await _bot.send_chat_action(message.chat.id, "typing")

    try:
        # Download voice file
        file = await _bot.get_file(message.voice.file_id)
        audio_data = await _bot.download_file(file.file_path)
        audio_bytes = audio_data.read()

        # Transcribe
        # The user's configured language beats Whisper auto-detection,
        # which misfires on short voice notes.
        from mycelos.i18n import get_language
        result = _app.proxy_client.stt_transcribe(
            audio=audio_bytes,
            filename="voice.ogg",
            language=get_language(),
            user_id=f"telegram:{user_id}",
        )

        # Check for error in response (e.g., missing credential)
        if "error" in result and "text" not in result:
            error_msg = result.get("error", "")
            if "not configured" in error_msg.lower() or "credential" in error_msg.lower():
                await _safe_answer(message, t("telegram.voice_needs_key"))
            else:
                await _safe_answer(message, t("telegram.voice_transcription_failed", error=error_msg))
            return

        text = result.get("text", "").strip()

        if not text:
            await _safe_answer(message, t("telegram.voice_not_understood"))
            return

        # Show transcription to user
        await _safe_answer(message, f"_{text}_")

        # Continuous typing indicator while LLM processes
        chat_id = message.chat.id
        typing_active = True

        async def _keep_typing():
            while typing_active:
                try:
                    await _bot.send_chat_action(chat_id, "typing")
                except Exception:
                    pass
                await asyncio.sleep(4)

        typing_task = asyncio.create_task(_keep_typing())

        # Process as chat message — in thread pool to keep event loop free
        session_id = _get_session(user_id)
        _pending_attachments.pop(session_id, None)
        events = await asyncio.to_thread(
            _chat_service.handle_message,
            f"[Voice] {text}", session_id, f"telegram:{user_id}",
        )
        typing_active = False
        typing_task.cancel()

        await _send_events(message, events)

    except Exception as e:
        error_str = str(e).lower()
        logger.error("Voice transcription error: %s", e, exc_info=True)
        if "not configured" in error_str or "credential" in error_str or "api_key" in error_str:
            await _safe_answer(message, t("telegram.voice_needs_key_short"))
        else:
            await _safe_answer(message, t("telegram.voice_failed_retry"))


@dp.message()
async def handle_message(message: types.Message) -> None:
    """Handle incoming Telegram messages."""
    if not message.text or not _chat_service or not _bot:
        return

    user_id = message.from_user.id if message.from_user else 0
    text = message.text.strip()

    # Security: check user authorization (H-01)
    if not is_user_allowed(user_id):
        await message.answer(
            t("telegram.not_authorized", user_id=user_id),
            parse_mode=ParseMode.MARKDOWN,
        )
        logger.warning("Unauthorized Telegram user: %s", user_id)
        return

    logger.debug("Telegram message from %s: %s", user_id, text[:80])

    # Slash commands — handle directly (bypass LLM)
    if text.startswith("/") and not text.startswith("/start"):
        from mycelos.chat.slash_commands import handle_slash_command
        # Need an app instance for slash commands
        if _app is not None:
            result = handle_slash_command(_app, text)
            if isinstance(result, list):
                # ChatEvent list (e.g. from /demo widget)
                response_text = _render_events(result)
                if response_text:
                    for chunk in _split_message(response_text, 4000):
                        await _safe_answer(message, chunk)
            else:
                # Slash output can carry note titles and headlines with
                # unbalanced "_" or "*"; _safe_answer falls back to plain text.
                for chunk in _split_message(result, 4000):
                    await _safe_answer(message, chunk)
            return

    # /start command — Telegram special
    if text == "/start":
        await message.answer(
            t("telegram.start_greeting"),
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Get or create session for this Telegram user
    session_id = _get_session(user_id)

    # If the user sent an attachment without a caption last turn, clear
    # the pending marker. The attachment is already in the session's
    # folder and the Multi-Part build sees it. We only need to clear
    # the channel-side flag.
    _pending_attachments.pop(session_id, None)

    # Store chat_id for proactive notifications (reminders etc.)
    if _app:
        try:
            stored_chat_id = _app.memory.get("default", "system", "telegram_chat_id")
            if not stored_chat_id:
                _app.memory.set(
                    "default", "system", "telegram_chat_id",
                    str(message.chat.id), created_by="telegram",
                )
        except Exception:
            pass

    # Show "typing..." indicator continuously while processing
    chat_id = message.chat.id
    typing_active = True

    async def _keep_typing():
        while typing_active:
            try:
                await _bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass
            await asyncio.sleep(4)

    typing_task = asyncio.create_task(_keep_typing())

    # Process through ChatService — run in thread pool so the event loop
    # stays free for the _keep_typing() task to refresh the indicator.
    try:
        events = await asyncio.to_thread(
            _chat_service.handle_message,
            message=text,
            session_id=session_id,
            user_id=f"telegram:{user_id}",
            channel="telegram",
        )
        typing_active = False
        typing_task.cancel()

        # Check for permission prompt in events
        for event in events:
            if (event.type == "widget"
                    and isinstance(event.data, dict)
                    and event.data.get("widget", {}).get("type") == "permission_prompt"):

                widget = event.data["widget"]
                perm_id = widget.get("permission_id", uuid.uuid4().hex[:12])
                agent_name = widget.get("agent", "Agent")

                _pending_permissions[perm_id] = {
                    "telegram_user_id": user_id,
                }

                keyboard = _build_permission_keyboard(perm_id, agent_name)
                text = (
                    f"⚠️ *Permission Required*\n\n"
                    f"*{agent_name}* → `{widget.get('tool', '')}`\n"
                    f"`{widget.get('target', '')}`\n"
                    f"_{widget.get('reason', '')}_"
                )
                try:
                    await message.answer(text, parse_mode="Markdown", reply_markup=keyboard)
                except Exception:
                    await message.answer(text, reply_markup=keyboard)
                return  # Wait for button click, don't send normal response

        # Render events as Telegram messages (approval cards get buttons)
        await _send_events(message, events)

    except Exception as e:
        typing_active = False
        typing_task.cancel()
        logger.error("Telegram handler error: %s", e, exc_info=True)
        await message.answer(t("telegram.error_occurred"))


async def _safe_answer(message: types.Message, text: str) -> None:
    """Send a message to Telegram with robust fallback.

    1. Try Markdown
    2. Try plain text (no parse_mode)
    3. Try stripped text (remove all Markdown chars)
    4. Send error message
    """
    # Attempt 1: Markdown
    try:
        await message.answer(text, parse_mode=ParseMode.MARKDOWN)
        return
    except Exception:
        pass

    # Attempt 2: plain text (no parse_mode — but some chars still cause issues)
    try:
        await message.answer(text, parse_mode=None)
        return
    except Exception:
        pass

    # Attempt 3: strip all Markdown special chars
    try:
        stripped = _strip_markdown(text)
        await message.answer(stripped, parse_mode=None)
        return
    except Exception:
        pass

    # Attempt 4: give up, send error
    try:
        await message.answer(t("telegram.format_failed"))
    except Exception:
        logger.error("Failed to send ANY message to Telegram")


def _strip_markdown(text: str) -> str:
    """Remove Markdown formatting characters that Telegram can't handle."""
    import re
    # Remove backtick code blocks
    text = re.sub(r"```[\s\S]*?```", "[code block]", text)
    # Remove inline code
    text = re.sub(r"`([^`]*)`", r"\1", text)
    # Remove bold/italic markers
    text = text.replace("**", "").replace("__", "")
    text = text.replace("*", "").replace("_", "")
    # Remove link syntax [text](url) → text (url)
    text = re.sub(r"\[([^\]]*)\]\(([^)]*)\)", r"\1 (\2)", text)
    return text


def _get_session(telegram_user_id: int) -> str:
    """Get or create a Mycelos session for a Telegram user.

    Persists across server restarts by looking up the most recent
    session for this Telegram user in the SessionStore.
    """
    if telegram_user_id not in _session_map:
        user_id = f"telegram:{telegram_user_id}"
        # Try to find an existing session for this user
        existing = _app.session_store.list_sessions() if _app else []
        for s in existing:
            if s.get("user_id") == user_id:
                _session_map[telegram_user_id] = s["session_id"]
                logger.debug("Resumed session %s for %s", s["session_id"][:8], user_id)
                break
        else:
            # No existing session — create a new one
            session_id = _chat_service.create_session(user_id=user_id)
            _session_map[telegram_user_id] = session_id
            logger.debug("New session %s for %s", session_id[:8], user_id)
    return _session_map[telegram_user_id]


def _render_events(events: list[ChatEvent]) -> str:
    """Convert ChatEvents to a single Telegram message."""
    parts: list[str] = []
    _tools_used: set[str] = set()

    for event in events:
        if event.type == "text":
            parts.append(event.data.get("content", ""))
        elif event.type == "system-response":
            parts.append(event.data.get("content", ""))
        elif event.type == "error":
            parts.append(f"Error: {event.data.get('message', 'Error')}")
        elif event.type == "step-progress":
            # Collect tool names silently — shown in footer
            step = event.data.get("step_id", "")
            status = event.data.get("status", "")
            if status == "done" and step and step not in ("auto-compact",):
                _tools_used.add(step)
        elif event.type == "done":
            tokens = event.data.get("tokens", 0)
            model = (event.data.get("model", "") or "").split("/")[-1]  # Strip provider prefix
            cost = event.data.get("cost", 0)
            footer_parts = []
            if tokens:
                footer_parts.append(f"{tokens} tokens")
            if model:
                footer_parts.append(model)
            if _tools_used:
                footer_parts.append(f"{len(_tools_used)} tools")
            if cost and cost > 0:
                footer_parts.append(f"${cost:.4f}")
            if footer_parts:
                parts.append(f"\n_({' | '.join(footer_parts)})_")
        elif event.type == "widget":
            from mycelos.widgets import widget_from_dict
            from mycelos.widgets.telegram_renderer import TelegramRenderer
            widget = widget_from_dict(event.data["widget"])
            parts.append(TelegramRenderer().render(widget))
        elif event.type == "suggested-actions":
            # Only handle link-kind actions — slash-command suggestions
            # are Web-UI-only and don't translate to Telegram.
            actions = event.data.get("actions") or []
            link_actions = [a for a in actions if a.get("kind") == "link" and a.get("url")]
            if not link_actions:
                continue
            base = _mycelos_base_url()
            for action in link_actions:
                label = action.get("label", "Open link")
                # `url` from the tool is a path like /pages/connectors.html#gmail
                # — prepend base so Telegram can render it as a real link.
                full_url = f"{base}{action['url']}"
                parts.append(f"[{label}]({full_url})")
            parts.append(f"_{t('telegram.web_link_hint')}_")

    return "\n".join(parts)


def _split_message(text: str, max_len: int = 4000) -> list[str]:
    """Split a long message into chunks for Telegram."""
    if len(text) <= max_len:
        return [text]

    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        # Find a good split point (newline or space)
        split_at = text.rfind("\n", 0, max_len)
        if split_at < max_len // 2:
            split_at = text.rfind(" ", 0, max_len)
        if split_at < max_len // 2:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip()

    return chunks


def _record_telegram_outcome(app: Any, result: dict) -> None:
    """Write last_success_at / last_error on the telegram connector row.

    Best-effort — any storage hiccup is swallowed. Telegram is a hot path
    (every reminder fires through it); we never want telemetry to block
    the real call.
    """
    try:
        registry = getattr(app, "connector_registry", None)
        if registry is None:
            return
        if result.get("ok"):
            registry.record_success("telegram")
        else:
            registry.record_failure(
                "telegram",
                str(result.get("description") or "unknown error"),
            )
    except Exception:
        logger.debug("telegram telemetry write failed", exc_info=True)


def call_telegram_api_with_token(
    app: Any,
    token: str,
    method: str,
    payload: dict | None = None,
    *,
    http_method: str = "POST",
    timeout: int = 10,
) -> dict:
    """Call the Telegram API with an inline token (not yet stored).

    Used by the setup wizard's getMe / getUpdates / sendMessage
    validation flow, where the user has just typed a token and we
    need to probe it before persisting. Never stores or logs the
    value. In two-container mode the proxy still substitutes and
    validates SSRF; the gateway never sees api.telegram.org's IP.
    """
    import json as _json
    import urllib.request

    url = f"https://api.telegram.org/bot{{credential}}/{method}"

    if http_method.upper() == "GET" and payload:
        from urllib.parse import urlencode
        url += "?" + urlencode(payload)

    from mycelos.connectors import http_tools as _http_tools
    pc = getattr(_http_tools, "_proxy_client", None)
    if pc is not None:
        try:
            if http_method.upper() == "GET":
                resp = pc.http_get(
                    url,
                    inline_credential=token,
                    inject_as="url_path",
                    timeout=timeout,
                )
            else:
                resp = pc.http_post(
                    url,
                    body=payload or {},
                    inline_credential=token,
                    inject_as="url_path",
                    timeout=timeout,
                )
        except Exception as e:
            return {"ok": False, "description": f"proxy transport error: {e}".replace(token, "<redacted>")}

        body = resp.get("body", "")
        if not body:
            return {"ok": False, "description": f"proxy returned empty body (HTTP {resp.get('status', 0)})"}
        try:
            parsed = _json.loads(body)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        return {"ok": False, "description": f"non-JSON response (HTTP {resp.get('status', 0)})"}

    # Single-container fallback: open the socket ourselves.
    resolved = url.replace("{credential}", token)
    try:
        data = _json.dumps(payload or {}).encode() if http_method.upper() == "POST" else None
        req = urllib.request.Request(
            resolved,
            data=data,
            headers={"Content-Type": "application/json"} if data else {},
            method=http_method.upper(),
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            parsed = _json.loads(r.read())
            if isinstance(parsed, dict):
                return parsed
            return {"ok": False, "description": "non-dict response"}
    except Exception as e:
        return {"ok": False, "description": str(e).replace(token, "<redacted>")}


def call_telegram_api(
    app: Any,
    method: str,
    payload: dict | None = None,
    *,
    http_method: str = "POST",
    timeout: int = 10,
) -> dict:
    """Call the Telegram Bot API through the SecurityProxy when available.

    The bot token never crosses the gateway process boundary in the
    two-container deployment: we hand the proxy a URL with a literal
    ``{credential}`` placeholder and let it substitute. In the
    single-container mode (no MYCELOS_PROXY_URL) we fall back to a
    direct call using the local credential.

    Returns the parsed Telegram response (``{"ok": bool, …}``) or, on
    transport failure, a synthetic ``{"ok": False, "description": "..."}``
    so callers can treat all errors uniformly.
    """
    import json as _json
    import urllib.request

    url = f"https://api.telegram.org/bot{{credential}}/{method}"

    def _inner() -> dict:
        # --- Two-container path: delegate to SecurityProxy ---
        from mycelos.connectors import http_tools as _http_tools
        pc = getattr(_http_tools, "_proxy_client", None)
        if pc is not None:
            try:
                if http_method.upper() == "GET":
                    resp = pc.http_get(url, credential="telegram", inject_as="url_path", timeout=timeout)
                else:
                    resp = pc.http_post(
                        url,
                        body=payload or {},
                        credential="telegram",
                        inject_as="url_path",
                        timeout=timeout,
                    )
            except Exception as e:
                return {"ok": False, "description": f"proxy transport error: {e}"}

            status = resp.get("status", 0)
            body = resp.get("body", "")
            if not body:
                return {"ok": False, "description": f"proxy returned empty body (HTTP {status})"}
            try:
                parsed = _json.loads(body)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
            return {"ok": False, "description": f"non-JSON response (HTTP {status})"}

        # --- Single-container fallback: local credential ---
        try:
            cred = app.credentials.get_credential("telegram")
        except Exception as e:
            return {"ok": False, "description": f"credential lookup failed: {e}"}
        if not cred or not cred.get("api_key"):
            return {"ok": False, "description": "no telegram credential"}
        token = cred["api_key"]

        resolved = url.replace("{credential}", token)
        try:
            data = _json.dumps(payload or {}).encode()
            req = urllib.request.Request(
                resolved,
                data=data if http_method.upper() == "POST" else None,
                headers={"Content-Type": "application/json"},
                method=http_method.upper(),
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                parsed = _json.loads(resp.read())
                if isinstance(parsed, dict):
                    return parsed
                return {"ok": False, "description": "non-dict response"}
        except Exception as e:
            return {"ok": False, "description": str(e)}

    result = _inner()
    _record_telegram_outcome(app, result)
    return result


class TelegramChannel:
    """Channel-protocol wrapper around the Telegram functions.

    Reminder / notifier code gets a uniform ``Channel`` interface —
    ``is_active()``, ``send()`` — and doesn't need to know anything about
    bots, tokens, or aiogram. Adding Slack or email later is "write one
    more class that matches this shape", not "rewire every call site".
    """

    channel_id: str = "telegram"

    def __init__(self, app: Any) -> None:
        self._app = app

    def is_active(self) -> bool:
        """True when the telegram channel row is ``status='active'`` AND
        a chat_id is known (we need somewhere to send the message)."""
        try:
            row = self._app.storage.fetchone(
                "SELECT status FROM channels WHERE id = 'telegram'"
            )
            if not row or row.get("status") != "active":
                return False
            chat_id = self._app.memory.get("default", "system", "telegram_chat_id")
            return bool(chat_id)
        except Exception:
            return False

    def send(self, message: str) -> bool:
        """Delegates to send_notification() which already handles chunking,
        proxy routing, and telemetry."""
        return send_notification(self._app, message)


def send_notification(app: Any, message: str) -> bool:
    """Send a proactive notification message via Telegram.

    Uses the stored telegram_chat_id from memory. The bot token is
    resolved inside the SecurityProxy (two-container) or via the local
    credential (single-container) — never visible in the gateway.

    Automatically splits messages exceeding Telegram's 4096-character
    limit. Returns True if every chunk was accepted.
    """
    try:
        chat_id = app.memory.get("default", "system", "telegram_chat_id")
        if not chat_id:
            logger.debug("No Telegram chat_id configured — skipping notification")
            return False

        chunks = _split_message(message, max_len=4096)

        for chunk in chunks:
            result = call_telegram_api(
                app,
                "sendMessage",
                {"chat_id": chat_id, "text": chunk},
            )
            if not result.get("ok"):
                logger.warning("Telegram API error: %s", result.get("description"))
                return False

        logger.info("Telegram notification sent to chat_id=%s (%d part(s))", chat_id, len(chunks))
        return True
    except Exception as e:
        logger.warning("Telegram notification failed: %s", e)
        return False


def _split_message(text: str, max_len: int = 4096) -> list[str]:
    """Split a message into chunks that fit Telegram's character limit.

    Tries to split at paragraph boundaries, then line boundaries.
    """
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break

        # Try to split at a paragraph boundary (double newline)
        split_at = remaining.rfind("\n\n", 0, max_len)
        if split_at == -1 or split_at < max_len // 2:
            # Try single newline
            split_at = remaining.rfind("\n", 0, max_len)
        if split_at == -1 or split_at < max_len // 2:
            # Hard split at limit
            split_at = max_len

        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")

    return chunks


def load_channel_config(storage: Any) -> dict[str, Any] | None:
    """Load Telegram channel config from channels table.

    Returns dict with keys: mode, allowed_users, config, status
    or None if not configured.

    allowed_users is normalized to a list[int] — older rows stored
    string IDs (from the web wizard's input field), which broke the
    int-vs-str membership check in is_user_allowed.
    """
    try:
        row = storage.fetchone(
            "SELECT * FROM channels WHERE id = 'telegram' AND status = 'active'"
        )
        if not row:
            return None

        config = row["config"]
        allowed = row["allowed_users"]
        if isinstance(config, str):
            config = json.loads(config)
        if isinstance(allowed, str):
            allowed = json.loads(allowed)

        # Normalize to ints — see docstring.
        normalized: list[int] = []
        for u in allowed or []:
            try:
                normalized.append(int(u))
            except (TypeError, ValueError):
                logger.warning("load_channel_config: dropping non-numeric allowed user %r", u)

        return {
            "mode": row["mode"],
            "config": config,
            "allowed_users": normalized,
            "status": row["status"],
        }
    except Exception:
        return None
