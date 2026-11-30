"""Configuration loading.

All knobs come from environment variables. The CLI surfaces a flag for
each one too — the flag wins when both are set.

The config is built once at startup and held by reference. We do NOT
re-read the environment on every reconcile loop; cron / systemd is
expected to re-invoke the process for each cycle.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Hosts that may legitimately appear without TLS — local dev and the
# explicit loopback addresses. Anything else MUST be https://.
_PLAINTEXT_OK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Defaults for the public Optimum endpoints and Ethereum mainnet, so the
# dashboard's boilerplate can omit them. An explicit env var or flag wins.
_DEFAULT_API_URL = "https://console.getoptimum.xyz"
_DEFAULT_AUTH_URL = "https://auth.getoptimum.io"
_DEFAULT_NETWORK = "mainnet"
_DEFAULT_CHAIN_ID = "0x1"


def _require_https(name: str, url: str, allow_plaintext: bool = False) -> None:
    """Reject plaintext URLs against non-loopback hosts at config time.

    keysync carries the `ovi_live_*` on the wire as the Bearer of every
    API call (the direct-auth model — no JWT exchange). A mistyped
    `http://console.getoptimum.xyz` would silently send the credential in
    plaintext on every reconcile. Fail-fast at startup so a misconfigured
    cron doesn't quietly leak.

    We also refuse any URL carrying userinfo (`http://user:pass@host`).
    The `ovi_live_*` is the credential — embedding additional creds in
    the URL is bad hygiene and tools tend to log full URLs at debug
    level, leaking whatever was put there.

    `allow_plaintext` is for the beacon URL only: the beacon client
    makes plain GETs and never sends the API key (no Authorization
    header), so a plaintext beacon on the LAN, a Docker service name,
    or a Kubernetes service does not expose the credential — the README
    Quickstart example (`http://your-beacon-node:5052`) relies on it.
    Omitting the key does not protect the HTTP responses themselves
    from on-path modification, so plaintext requires a trusted network.
    """
    if not url:
        return
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            f"{name} must not embed userinfo (user:pass@host); the operator "
            f"API key is the only credential this CLI presents."
        )
    if not parts.scheme:
        raise ValueError(
            f"{name} must include a scheme, e.g. https:// (got {url!r}); a bare "
            f"host like 'console.getoptimum.xyz' is rejected."
        )
    if parts.scheme in ("http", "https") and not parts.hostname:
        raise ValueError(
            f"{name} must include a host (got {url!r}); a scheme-only or "
            f"hostless URL passes config but fails at request time."
        )
    if parts.scheme == "https":
        return
    if parts.scheme == "http" and parts.hostname and (
        allow_plaintext or parts.hostname in _PLAINTEXT_OK_HOSTS
    ):
        return
    if allow_plaintext:
        raise ValueError(
            f"{name} must use http:// or https:// (got {url!r}); plaintext "
            f"http is allowed for the beacon URL, but this scheme is not."
        )
    raise ValueError(
        f"{name} must use https:// (got {url!r}). Plaintext is only allowed "
        f"for loopback hosts ({sorted(_PLAINTEXT_OK_HOSTS)}) — dev convenience only."
    )


class KeysyncConfig(BaseModel):
    """Resolved configuration for one keysync invocation.

    Field names use the convention `KEYSYNC_<UPPER>` ↔ `<lower>` so the
    mapping between env vars and attributes is obvious. `model_validator`
    enforces the conditional rule: either a beacon URL + pubkeys file,
    or an indices file, must be provided — a config with neither has no
    way to compute the desired set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # api_url is the Optimum console API host exposing the validator endpoints
    # (list/assign/unassign + validator-keys/batch). Defaults to the public
    # console host so the dashboard boilerplate can omit it.
    api_url: Annotated[str, Field(min_length=1)] = _DEFAULT_API_URL
    # auth_url is the optimum-auth host that exposes GET /api/v1/me. keysync
    # hits it to resolve operator_id from the API key when KEYSYNC_OPERATOR_ID
    # is not set explicitly. Distinct from api_url: auth.getoptimum.io is a
    # separate Cloudflare Worker. Defaults to the public auth host.
    auth_url: Annotated[str, Field(min_length=1)] = _DEFAULT_AUTH_URL
    api_key: Annotated[str, Field(min_length=1)]
    # operator_id is optional: when omitted, the CLI resolves it via
    # `GET /api/v1/me` on auth_url on first contact. An explicit value
    # (env or flag) wins, so existing configs keep working.
    operator_id: str | None = None
    # network/chain_id default to Ethereum mainnet. Override both together for
    # a testnet (e.g. network=hoodi with its chain_id).
    network: Annotated[str, Field(min_length=1)] = _DEFAULT_NETWORK
    chain_id: Annotated[str, Field(min_length=1)] = _DEFAULT_CHAIN_ID

    beacon_url: str | None = None
    pubkeys_file: Path | None = None
    # index_list_file is the index → pubkey counterpart of pubkeys_file:
    # a plain newline-separated list of validator indices, resolved to
    # pubkeys via the beacon node. Distinct from indices_file (a full
    # JSON of pre-computed records that needs no lookup).
    index_list_file: Path | None = None
    indices_file: Path | None = None

    log_format: str = "console"

    @field_validator("operator_id", mode="before")
    @classmethod
    def _empty_operator_id_is_none(cls, v: object) -> object:
        """Treat an empty string as "not set". Keeps the CLI's
        `if not operator_id` lazy-lookup branch working for both
        unset env vars and explicitly-empty ones, while letting
        a future Field(min_length=...) tighten the non-empty case."""
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @field_validator("log_format")
    @classmethod
    def _known_log_format(cls, v: str) -> str:
        # The --log-format flag is enum-restricted by click, but the env var
        # path isn't; reject an unknown value here instead of silently
        # rendering console output.
        if v not in ("console", "json"):
            raise ValueError(f"log_format must be 'console' or 'json' (got {v!r})")
        return v

    @model_validator(mode="after")
    def _at_least_one_source(self) -> KeysyncConfig:
        # pubkeys_file and index_list_file are both beacon-resolved, so the
        # beacon URL is mandatory whenever either is set, even alongside an
        # indices_file. Enforce here rather than letting resolve() fail later.
        beacon_input = self.pubkeys_file is not None or self.index_list_file is not None
        if beacon_input and not self.beacon_url:
            raise ValueError(
                "KEYSYNC_BEACON_URL is required when KEYSYNC_PUBKEYS_FILE "
                "or KEYSYNC_INDEX_LIST_FILE is set; those inputs are resolved "
                "against the beacon node"
            )
        if not self.indices_file and not beacon_input:
            raise ValueError(
                "supply either KEYSYNC_INDICES_FILE, or KEYSYNC_BEACON_URL "
                "together with KEYSYNC_PUBKEYS_FILE and/or "
                "KEYSYNC_INDEX_LIST_FILE. There is no way to compute the "
                "desired validator set otherwise"
            )
        if not self.api_key.startswith("ovi_"):
            raise ValueError(
                "KEYSYNC_API_KEY must start with 'ovi_' — that prefix is the "
                "operator-portal API key shape, the only credential the "
                "console API accepts on this path"
            )
        _require_https("KEYSYNC_API_URL", self.api_url)
        _require_https("KEYSYNC_AUTH_URL", self.auth_url)
        if self.beacon_url:
            _require_https("KEYSYNC_BEACON_URL", self.beacon_url, allow_plaintext=True)
        return self


def from_env(overrides: dict[str, str | Path | None] | None = None) -> KeysyncConfig:
    """Build a KeysyncConfig from the environment with optional flag overrides.

    `overrides` mirrors KeysyncConfig field names directly (i.e. lowercase,
    without the `KEYSYNC_` prefix). A `None` override is treated as "no
    override" so click's default-`None` flags don't accidentally clear an
    env-supplied value.
    """
    overrides = overrides or {}

    def pick(name: str) -> str | None:
        if (val := overrides.get(name)) is not None:
            return str(val)
        return os.environ.get(f"KEYSYNC_{name.upper()}") or None

    def pick_path(name: str) -> Path | None:
        if (val := overrides.get(name)) is not None:
            return Path(val) if not isinstance(val, Path) else val
        if env := os.environ.get(f"KEYSYNC_{name.upper()}"):
            return Path(env)
        return None

    return KeysyncConfig(
        api_url=pick("api_url") or _DEFAULT_API_URL,
        auth_url=pick("auth_url") or _DEFAULT_AUTH_URL,
        api_key=pick("api_key") or "",
        operator_id=pick("operator_id"),
        network=pick("network") or _DEFAULT_NETWORK,
        chain_id=pick("chain_id") or _DEFAULT_CHAIN_ID,
        beacon_url=pick("beacon_url"),
        pubkeys_file=pick_path("pubkeys_file"),
        index_list_file=pick_path("index_list_file"),
        indices_file=pick_path("indices_file"),
        log_format=pick("log_format") or "console",
    )
