import math
from functools import lru_cache
from typing import Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration loaded from environment variables."""

    sentinel_mode: Literal["LIVE", "MOCK"] = Field(
        default="MOCK", alias="SENTINEL_MODE", description="Toggle between live APIs and mock scenarios."
    )
    gemini_api_key: Optional[str] = Field(default=None, alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-2.5-flash", alias="GEMINI_MODEL")
    owm_api_key: Optional[str] = Field(default=None, alias="OWM_API_KEY")
    sentinel_private_key: Optional[str] = Field(default=None, alias="SENTINEL_PRIVATE_KEY")
    etherscan_base_url: str = Field(
        default="https://etherscan.io/tx/",
        alias="ETHERSCAN_BASE_URL",
        description="Used to build clickable payout links.",
    )
    sentinel_admin_token: Optional[str] = Field(
        default=None, alias="SENTINEL_ADMIN_TOKEN", description="Unlocks admin routes and real payouts."
    )
    ledger_persistent: bool = Field(
        default=False,
        alias="SENTINEL_LEDGER_PERSISTENT",
        description="Operator promise that the database file survives restarts and redeploys. Real payouts are refused without it.",
    )
    near_match_km: float = Field(
        default=100.0,
        alias="SENTINEL_NEAR_MATCH_KM",
        description="A new event of the same kind this close to a paid or pending one is held for an admin.",
    )
    near_match_hours: float = Field(
        default=72.0,
        alias="SENTINEL_NEAR_MATCH_HOURS",
        description="How long after a payout a nearby event of the same kind is still held.",
    )
    db_path: str = Field(default="sentinel.db", alias="SENTINEL_DB_PATH", description="SQLite file for logs and the payout ledger.")
    # Blockchain configuration (optional - if not set, uses mock transactions)
    rpc_url: Optional[str] = Field(default=None, alias="RPC_URL", description="Ethereum RPC endpoint (e.g., Sepolia testnet)")
    contract_address: Optional[str] = Field(default=None, alias="CONTRACT_ADDRESS", description="UniversalSentinel contract address")
    chain_id: Optional[int] = Field(default=None, alias="CHAIN_ID", description="Chain ID (e.g., 11155111 for Sepolia)")
    # Solana / Phantom path
    solana_rpc_url: Optional[str] = Field(default=None, alias="SOLANA_RPC_URL")
    solana_program_id: Optional[str] = Field(default=None, alias="SOLANA_PROGRAM_ID")
    solana_usdc_mint: Optional[str] = Field(default=None, alias="SOLANA_USDC_MINT")
    solana_vault_ata: Optional[str] = Field(default=None, alias="SOLANA_VAULT_ATA")
    solana_keypair: Optional[str] = Field(
        default=None,
        alias="SOLANA_PRIVATE_KEY",
        description="Base58 or JSON array for signing payouts server-side.",
    )

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @field_validator("ledger_persistent", mode="before")
    @classmethod
    def _persistent_flag(cls, value):
        """Blank, padded or odd-cased values must not stop startup. Anything but a clear yes is no."""
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}
        return value

    @field_validator("near_match_km", "near_match_hours", mode="before")
    @classmethod
    def _limit(cls, value, info):
        """Blank means the default. Anything that is not a finite number above zero stops startup."""
        field = cls.model_fields[info.field_name]
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return field.default
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = float("nan")
        if not math.isfinite(number) or number <= 0:
            raise ValueError(f"{field.alias} must be a finite number above zero, got {value!r}")
        return number


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()


def get_admin_token() -> Optional[str]:
    """The admin token from the environment or .env, trimmed. Read fresh so a changed value takes effect.

    None means admin actions are disabled (fail closed), including when the
    settings cannot be loaded at all.
    """
    try:
        token = Settings().sentinel_admin_token
    except Exception:
        return None
    token = (token or "").strip()
    return token or None


def get_near_match_limits() -> tuple[float, float]:
    """(km, hours) for the near-duplicate hold, read fresh. Falls back to the defaults if the settings cannot be loaded."""
    try:
        settings = Settings()
        return settings.near_match_km, settings.near_match_hours
    except Exception:
        return 100.0, 72.0
