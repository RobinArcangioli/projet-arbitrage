"""Private API keys of the execution exchanges, read from the environment only.

The keys live on the server, outside the repository, in
``~/.arbitrage-secrets/exchange-keys.env`` (mode 600), typed into a hidden prompt
(docs/DECISIONS.md D36); ``scripts/remote.sh`` passes that file to the container. This is
the only module that hands keys to ccxt (tests/unit/test_execution_guardrails.py).

Key types (official documentation, checked 2026-12-07):
  * Gate EU: an APIv4 key is an access key and a secret key
    (https://www.gate.com/en-eu/docs/developers/apiv4/en/, "Authentication").
  * Bullish: an HMAC key (public key and secret) signs the login that returns the JWT of
    the trading endpoints; it "can only be used for Trading"
    (https://docs.exchange.bullish.com/rest/authentication). ccxt logs in with it
    (``sign_in``, GET /trading-api/v1/users/hmac/login).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import ccxt.async_support as ccxt_async
from pydantic import SecretStr

from arbitrage.config import ExchangeId
from arbitrage.connectors.exchanges import PROFILES
from arbitrage.logs import register_secret

# Environment variables of each exchange's key: (key, secret). Names written by
# ~/.arbitrage-secrets/enter-keys.sh on the server.
CREDENTIAL_VARIABLES: Mapping[ExchangeId, tuple[str, str]] = MappingProxyType(
    {
        ExchangeId.GATEEU: ("GATEEU_API_KEY", "GATEEU_API_SECRET"),
        ExchangeId.BULLISH: ("BULLISH_HMAC_PUBLIC_KEY", "BULLISH_HMAC_SECRET"),
    }
)


class CredentialsError(Exception):
    """A key is missing or unsupported; the message names variables, never values."""


@dataclass(frozen=True, slots=True)
class ApiCredentials:
    exchange: ExchangeId
    key: SecretStr
    secret: SecretStr


def load_credentials(
    exchange: ExchangeId, environ: Mapping[str, str] | None = None
) -> ApiCredentials:
    """Read the key of ``exchange`` from ``environ`` (default: the process environment).

    The values are registered with the log redaction, so that they never reach the logs.
    """
    variables = CREDENTIAL_VARIABLES.get(exchange)
    if variables is None:
        raise CredentialsError(f"no private API support for {exchange.value}")
    env = os.environ if environ is None else environ
    values = [env.get(name, "").strip() for name in variables]
    missing = [name for name, value in zip(variables, values, strict=True) if not value]
    if missing:
        raise CredentialsError(
            f"{exchange.value}: missing environment variable(s) {', '.join(missing)} "
            "(see ~/.arbitrage-secrets/exchange-keys.env on the server)"
        )
    for value in values:
        register_secret(value)
    return ApiCredentials(exchange, SecretStr(values[0]), SecretStr(values[1]))


def private_exchange(credentials: ApiCredentials, *, timeout_s: float) -> Any:
    """A ccxt ``async_support`` instance of the exchange, holding its key.

    The caller closes it (``await exchange.close()``).
    """
    ccxt_id = PROFILES[credentials.exchange].ccxt_id
    exchange_class: Any = getattr(ccxt_async, ccxt_id)
    return exchange_class(
        {
            "apiKey": credentials.key.get_secret_value(),
            "secret": credentials.secret.get_secret_value(),
            "enableRateLimit": True,  # ccxt throttles REST calls to the exchange limits
            "timeout": int(timeout_s * 1000),
        }
    )
