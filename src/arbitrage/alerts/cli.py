"""Telegram helpers: ``python -m arbitrage.alerts.cli test|chat-id``.

* ``test`` (``make telegram-test``): sends a test message with the configured bot token and
  chat id (full configuration and secrets required).
* ``chat-id``: lists the chats that recently wrote to the bot, with their id, so that
  ``TELEGRAM_CHAT_ID`` can be filled in. Only ``TELEGRAM_BOT_TOKEN`` is needed. Telegram
  keeps updates for 24 hours, and getUpdates does not work while a webhook is set
  (https://core.telegram.org/bots/api#getupdates).

Exit codes: 0 success, 1 Telegram error, 2 configuration error.
"""

from __future__ import annotations

import asyncio
import os
import sys

from arbitrage import revision
from arbitrage.alerts import messages
from arbitrage.alerts.telegram import TelegramClient, TelegramError, server_prefix
from arbitrage.config import ConfigError, load_settings

USAGE = "usage: python -m arbitrage.alerts.cli test|chat-id"


async def _send_test() -> int:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return 2
    secrets = settings.secrets
    client = TelegramClient(
        secrets.telegram_bot_token.get_secret_value(),
        secrets.telegram_chat_id.get_secret_value(),
    )
    try:
        prefix = server_prefix(settings.config.server_label)
        await client.send_message(prefix + messages.test_message(revision=revision()))
    except TelegramError as exc:
        print(f"Telegram test message NOT sent: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    print("Telegram test message sent.")
    return 0


async def _chat_ids() -> int:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TELEGRAM_BOT_TOKEN is not set.", file=sys.stderr)
        return 2
    client = TelegramClient(token, chat_id="")
    try:
        me = await client.get_me()
        updates = await client.get_updates()
    except TelegramError as exc:
        print(f"Telegram request failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    print(f"Bot: @{me.get('username')}")
    chats: dict[int, str] = {}
    for update in updates:
        for field in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = update.get(field, {}).get("chat")
            if isinstance(chat, dict) and "id" in chat:
                name = chat.get("title") or chat.get("username") or chat.get("first_name") or "?"
                chats[chat["id"]] = f"{chat.get('type', '?')} '{name}'"
    if not chats:
        print(
            f"No chat found. Send a message to @{me.get('username')} (or add it to a group and"
            " write there), then run this again."
        )
        return 0
    for chat_id, description in chats.items():
        print(f"TELEGRAM_CHAT_ID={chat_id}    ({description})")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["test"]:
        return asyncio.run(_send_test())
    if args == ["chat-id"]:
        return asyncio.run(_chat_ids())
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
