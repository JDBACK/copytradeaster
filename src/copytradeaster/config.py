"""Application settings loaded from environment (prefix CT_) and .env file."""

from __future__ import annotations

import ipaddress
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from copytradeaster.aster.network_profile import AsterNetworkProfile
from copytradeaster.domain.coercion import validate_builder_fee_rate, validate_evm_address
from copytradeaster.logging_utils import (
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_MAX_BYTES,
    DEFAULT_LOG_PATH,
)

MAINNET_MAX_INIT_DATA_TTL_S = 3600
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_POSITIVE_INTS = (
    ("reconcile_interval_s", "master_resnapshot_every_sweeps", "listenkey_keepalive_min")
    + ("weight_limit_per_min", "orders_limit_per_min", "orders_limit_per_10s", "max_followers")
    + (
        "telegram_polling_timeout_s",
        "telegram_tasks_concurrency_limit",
        "log_max_bytes",
        "bridge_stale_seconds",
    )
)


def _parse_env_list(value: Any, env_name: str) -> list[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        if not (raw := value.strip()):
            return []
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            decoded = re.split(r"[\s,]+", raw.strip("[]"))
        return decoded if isinstance(decoded, list) else [decoded]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    raise ValueError(f"{env_name} must be a list or string")


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CT_", env_file=".env", extra="ignore")

    rest_base_url: str = "https://fapi.asterdex-testnet.com"
    ws_user_base: str = "wss://fstream.asterdex-testnet.com/ws"
    db_path: Path = Path("data/copytrade.sqlite3")
    encryption_key: SecretStr
    log_level: str = "INFO"
    log_path: Path = DEFAULT_LOG_PATH
    log_max_bytes: int = DEFAULT_LOG_MAX_BYTES
    log_backup_count: int = DEFAULT_LOG_BACKUP_COUNT
    reconcile_interval_s: int = 15
    master_resnapshot_every_sweeps: int = 4
    listenkey_keepalive_min: int = 50
    weight_limit_per_min: int = 2400  # Aster testnet reports sentinel -2; mainnet default is 2400
    orders_limit_per_min: int = 1200
    orders_limit_per_10s: int = 300
    fee_buffer_pct: Decimal = Decimal("0.001")
    working_type: str = "MARK_PRICE"
    position_mode: str = "ONE_WAY"
    symbol_whitelist: list[str] = ["BTCUSDT", "ETHUSDT"]
    trading_chain_id: int = 714
    registration_chain_id: int = 56
    builder_address: str = ""
    builder_name: str = "copytradeaster"
    max_fee_rate: str = "0.0001"
    builder_agent_expiry_days: int = 30
    builder_approval_ttl_s: int = 600
    miniapp_enabled: bool = False
    miniapp_bind_host: str = "127.0.0.1"
    miniapp_port: int = 8080
    miniapp_static_dir: Path | None = None
    miniapp_public_url: str = ""
    miniapp_init_data_ttl_s: int = 86_400
    miniapp_dev_unsigned: bool = False
    miniapp_dev_user_id: int | None = None
    dry_run: bool = False
    allow_mainnet: bool = False
    shadow_accounts_enabled: bool = False
    shadow_auto_trigger_conditionals: bool = True
    follower_snapshot_symbols: list[str] = []
    max_followers: int = 10
    operator_max_leverage: int | None = None
    max_total_risk_pct: Decimal = Decimal("0.10")
    master_source: str = "aster_ws"
    sizing_mode: str = "stop_risk"
    allow_naked_positions: bool = False
    allow_dynamic_symbols: bool = False
    deposit_share_margin_cap: Decimal = Decimal("0.95")
    margin_sync_min_delta_usdt: Decimal = Decimal("1.0")
    bridge_enabled: bool = False
    bridge_bind_host: str = "127.0.0.1"
    bridge_port: int = 8091
    bridge_token: SecretStr | None = None
    bridge_stale_seconds: int = 45
    bridge_symbol_aliases: str = ""
    reentry_prompt_enabled: bool = False
    auto_reentry_on_stop_out: bool = False
    auto_reentry_max_attempts_per_episode: int = 3
    auto_reentry_cooldown_s: int = 30
    telegram_bot_token: SecretStr | None = None
    telegram_bot_key_file: Path = Path(".botkey")
    telegram_admin_ids: list[int] | str = []
    telegram_polling_timeout_s: int = 10
    telegram_tasks_concurrency_limit: int = 16
    telegram_notifications_enabled: bool = True
    telegram_outbox_poll_interval_s: Decimal = Decimal("1")
    aster_egress_ips: list[str] | str = []
    require_agent_ip_whitelist: bool = True
    testnet_ip_whitelist_override: bool = False

    @field_validator("encryption_key")
    @classmethod
    def _validate_encryption_key(cls, value: SecretStr | str) -> SecretStr:
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        try:
            decoded = bytes.fromhex(raw)
        except ValueError as exc:
            raise ValueError("CT_ENCRYPTION_KEY must be a hex string") from exc
        _require(len(decoded) == 32, "CT_ENCRYPTION_KEY must decode to exactly 32 bytes")
        return SecretStr(raw)

    @field_validator("telegram_bot_token", "bridge_token", mode="before")
    @classmethod
    def _normalize_bot_token(cls, value: SecretStr | str | None) -> SecretStr | None:
        if value is None:
            return None
        raw = (value.get_secret_value() if isinstance(value, SecretStr) else str(value)).strip()
        return SecretStr(raw) if raw else None

    @field_validator("master_source")
    @classmethod
    def _validate_master_source(cls, value: str) -> str:
        norm = str(value).strip().lower()
        _require(norm in {"aster_ws", "signal_bridge"}, "CT_MASTER_SOURCE invalid")
        return norm

    @field_validator("sizing_mode")
    @classmethod
    def _validate_sizing_mode(cls, value: str) -> str:
        norm = str(value).strip().lower()
        _require(norm in {"stop_risk", "deposit_share"}, "CT_SIZING_MODE invalid")
        return norm

    @field_validator("telegram_admin_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: list[int] | str | None) -> list[int]:
        try:
            result = [int(i) for i in _parse_env_list(value, "CT_TELEGRAM_ADMIN_IDS")]
        except (TypeError, ValueError) as exc:
            raise ValueError("CT_TELEGRAM_ADMIN_IDS must contain integer IDs") from exc
        _require(all(i > 0 for i in result), "CT_TELEGRAM_ADMIN_IDS must contain positive IDs")
        return list(dict.fromkeys(result))

    @field_validator("aster_egress_ips", mode="before")
    @classmethod
    def _parse_egress_ips(cls, value: list[str] | str | None) -> list[str]:
        items = _parse_env_list(value, "CT_ASTER_EGRESS_IPS")
        normalized = list(dict.fromkeys(str(i).strip() for i in items if str(i).strip()))
        for item in normalized:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError("CT_ASTER_EGRESS_IPS must contain IPs or CIDRs") from exc
        return normalized

    @field_validator("symbol_whitelist", "follower_snapshot_symbols")
    @classmethod
    def _normalize_symbols(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(s.strip().upper() for s in values if s.strip()))

    def _normalize_scalars(self) -> None:
        for attr, allowed, msg in (
            ("log_level", _LOG_LEVELS, "CT_LOG_LEVEL invalid"),
            ("position_mode", {"ONE_WAY", "HEDGE"}, "CT_POSITION_MODE invalid"),
            ("working_type", {"MARK_PRICE", "CONTRACT_PRICE"}, "CT_WORKING_TYPE invalid"),
        ):
            norm = str(getattr(self, attr)).strip().upper()
            _require(norm in allowed, msg)
            setattr(self, attr, norm)
        self.miniapp_public_url = self.miniapp_public_url.strip()
        if self.miniapp_public_url:
            p = urlparse(self.miniapp_public_url)
            _require(p.scheme == "https" and bool(p.netloc), "CT_MINIAPP_PUBLIC_URL must be https")
        if addr := self.builder_address.strip():
            try:
                self.builder_address = validate_evm_address(addr, checksum=True)
            except ValueError as exc:
                raise ValueError("CT_BUILDER_ADDRESS must be a valid EVM address") from exc
        else:
            self.builder_address = ""
        self.builder_name = self.builder_name.strip()
        _require(
            0 < len(self.builder_name) <= 64 and self.builder_name.isprintable(),
            "CT_BUILDER_NAME must be printable and 1..64 characters",
        )
        try:
            self.max_fee_rate = format(validate_builder_fee_rate(str(self.max_fee_rate)), "f")
        except (TypeError, ValueError) as exc:
            raise ValueError("CT_MAX_FEE_RATE must be in [0, 0.001]") from exc

    @model_validator(mode="after")
    def _validate_all_guards(self) -> Settings:
        self._normalize_scalars()
        if self.telegram_bot_token is None and (token := _read_botkey(self.telegram_bot_key_file)):
            self.telegram_bot_token = SecretStr(token)
        if self.miniapp_dev_unsigned:
            _require(self.miniapp_dev_user_id is not None, "CT_MINIAPP_DEV_UNSIGNED needs user id")
            _require(self.is_testnet and not self.allow_mainnet, "CT_MINIAPP_DEV_UNSIGNED mainnet")
            _require(not self.miniapp_public_url, "CT_MINIAPP_DEV_UNSIGNED forbids public URL")
            _require(
                self.miniapp_bind_host.strip().lower() in _LOOPBACK_HOSTS,
                "CT_MINIAPP_DEV_UNSIGNED requires loopback host",
            )
        if invalid := [n for n in _POSITIVE_INTS if getattr(self, n) <= 0]:
            raise ValueError(f"settings must be positive: {', '.join(invalid)}")
        checks = (
            (
                self.operator_max_leverage is None or self.operator_max_leverage > 0,
                "CT_OPERATOR_MAX_LEVERAGE must be positive",
            ),
            (self.miniapp_init_data_ttl_s > 0, "CT_MINIAPP_INIT_DATA_TTL_S must be positive"),
            (1 <= self.builder_agent_expiry_days <= 365, "CT_BUILDER_AGENT_EXPIRY_DAYS 1..365"),
            (30 <= self.builder_approval_ttl_s <= 3600, "CT_BUILDER_APPROVAL_TTL_S 30..3600"),
            (self.trading_chain_id in {714, 1666}, "CT_TRADING_CHAIN_ID must be 714 or 1666"),
            (self.registration_chain_id == 56, "CT_REGISTRATION_CHAIN_ID must be 56"),
            (Decimal(0) < self.max_total_risk_pct <= Decimal(1), "CT_MAX_TOTAL_RISK_PCT (0,1]"),
            (1 <= self.bridge_port <= 65535, "CT_BRIDGE_PORT must be between 1 and 65535"),
            (bool(self.bridge_bind_host.strip()), "CT_BRIDGE_BIND_HOST must not be empty"),
            (
                self.deposit_share_margin_cap.is_finite()
                and Decimal(0) < self.deposit_share_margin_cap <= Decimal(1),
                "CT_DEPOSIT_SHARE_MARGIN_CAP must be in (0, 1]",
            ),
            (
                self.margin_sync_min_delta_usdt.is_finite()
                and self.margin_sync_min_delta_usdt > Decimal(0),
                "CT_MARGIN_SYNC_MIN_DELTA_USDT must be positive",
            ),
            (
                not self.bridge_enabled
                or (
                    self.bridge_token is not None
                    and bool(self.bridge_token.get_secret_value().strip())
                ),
                "CT_BRIDGE_ENABLED requires a non-empty CT_BRIDGE_TOKEN",
            ),
            (Decimal(0) <= self.fee_buffer_pct < Decimal(1), "CT_FEE_BUFFER_PCT [0,1)"),
            (
                bool(self.symbol_whitelist) or self.allow_dynamic_symbols,
                "CT_SYMBOL_WHITELIST must not be empty",
            ),
            (self.telegram_outbox_poll_interval_s > 0, "CT_TELEGRAM_OUTBOX_POLL_INTERVAL_S"),
            (self.auto_reentry_max_attempts_per_episode >= 0, "CT_AUTO_REENTRY_MAX_ATTEMPTS >= 0"),
            (self.auto_reentry_cooldown_s >= 0, "CT_AUTO_REENTRY_COOLDOWN_S must be non-negative"),
            (self.log_backup_count >= 0, "CT_LOG_BACKUP_COUNT must be non-negative"),
            (
                not self.testnet_ip_whitelist_override or self.is_testnet,
                "CT_TESTNET_IP_WHITELIST_OVERRIDE is allowed only for testnet URLs",
            ),
            (
                self.allow_mainnet or self.is_testnet,
                "Stage 1 refuses non-testnet REST/WS URLs without CT_ALLOW_MAINNET",
            ),
        )
        for ok, msg in checks:
            _require(ok, msg)
        if self.bridge_symbol_aliases.strip():
            from copytradeaster.bridge.source import parse_bridge_symbol_aliases

            parse_bridge_symbol_aliases(self.bridge_symbol_aliases)
        if not self.is_testnet:
            cap = MAINNET_MAX_INIT_DATA_TTL_S
            if "miniapp_init_data_ttl_s" not in self.model_fields_set:
                self.miniapp_init_data_ttl_s = min(self.miniapp_init_data_ttl_s, cap)
            else:
                _require(
                    self.miniapp_init_data_ttl_s <= cap,
                    f"CT_MINIAPP_INIT_DATA_TTL_S must be <= {cap}",
                )
        _ = self.network_profile
        return self

    def encryption_key_bytes(self) -> bytes:
        return bytes.fromhex(self.encryption_key.get_secret_value())

    def _hosts_match(self, rest_expected: str, ws_expected: str) -> bool:
        rest = (urlparse(self.rest_base_url).hostname or "").lower().rstrip(".")
        ws = (urlparse(self.ws_user_base).hostname or "").lower().rstrip(".")
        return rest == rest_expected and ws == ws_expected

    @property
    def is_testnet(self) -> bool:
        return self._hosts_match("fapi.asterdex-testnet.com", "fstream.asterdex-testnet.com")

    @property
    def is_mainnet(self) -> bool:
        return self._hosts_match("fapi.asterdex.com", "fstream.asterdex.com")

    @property
    def network_profile(self) -> AsterNetworkProfile:
        return AsterNetworkProfile.resolve(
            self.rest_base_url, self.ws_user_base, self.trading_chain_id, self.registration_chain_id
        )

    @property
    def dynamic_symbols_enabled(self) -> bool:
        """Whether any active TRADING exchangeInfo symbol is accepted."""
        return self.allow_dynamic_symbols or "*" in self.symbol_whitelist

    def bridge_token_value(self) -> str:
        if self.bridge_token is None:
            raise ValueError("Signal Bridge token is not configured; set CT_BRIDGE_TOKEN")
        return self.bridge_token.get_secret_value()

    def telegram_token_value(self) -> str:
        if self.telegram_bot_token is None:
            raise ValueError(
                "Telegram bot token is not configured; set CT_TELEGRAM_BOT_TOKEN or .botkey"
            )
        return self.telegram_bot_token.get_secret_value()

    def redacted_dump(self) -> dict[str, Any]:
        data = self.model_dump()
        data["encryption_key"] = "***"
        data["telegram_bot_token"] = "***" if self.telegram_bot_token else None
        data["bridge_token"] = "***" if self.bridge_token else None
        return data


def _read_botkey(path: Path) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        key, sep, val = line.strip().partition("=")
        if sep and not key.startswith("#") and key.strip() == "BOT_KEY":
            return val.strip() or None
    return None
