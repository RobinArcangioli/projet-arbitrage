"""Telegram alerts (specification section 6.5), the only alert channel.

* ``telegram``: Bot API client (sendMessage, getMe, getUpdates);
* ``messages``: every message template, in English;
* ``sender``: rate-limited send queue with retries; a Telegram outage never stops the engine;
* ``opportunities``: opening and closing alerts with the per-pair cooldown (anti-spam);
* ``system``: exchange and book outages, service start and stop;
* ``cli``: ``test`` (``make telegram-test``) and ``chat-id`` (finds the chat id).
"""
