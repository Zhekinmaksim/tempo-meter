"""
budget.py — Spending limit enforcement for tempo-meter.

Enforces three independent limits before any voucher is signed or any
channel is opened:

  1. daily_usdc_limit    — global cap for the UTC calendar day
  2. per_channel_max_usdc — max deposit into any single channel
  3. per_recipient_daily_usdc — cap per destination address per day

All limits are checked by can_spend() before signing. Record spend with
record_spend() after a voucher is accepted (not just signed, to avoid
penalising retries against a server that hasn't acknowledged yet).

The budget state is backed by journal.py: on startup, today's spend is
reconstructed from the journal so limits survive process restarts.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional


# ---------------------------------------------------------------------------
# Config (mirrors config.yaml budget section)
# ---------------------------------------------------------------------------

@dataclass
class BudgetConfig:
    daily_usdc_limit: Decimal = Decimal("5.00")
    per_channel_max_usdc: Decimal = Decimal("1.00")
    per_recipient_daily_usdc: Decimal = Decimal("2.00")

    @classmethod
    def from_dict(cls, d: dict) -> "BudgetConfig":
        return cls(
            daily_usdc_limit=Decimal(str(d.get("daily_usdc_limit", "5.00"))),
            per_channel_max_usdc=Decimal(str(d.get("per_channel_max_usdc", "1.00"))),
            per_recipient_daily_usdc=Decimal(str(d.get("per_recipient_daily_usdc", "2.00"))),
        )


# ---------------------------------------------------------------------------
# Refusal error
# ---------------------------------------------------------------------------

class BudgetExceeded(Exception):
    """Raised by can_spend() when a limit would be exceeded."""

    def __init__(self, reason: str, limit: Decimal, current: Decimal, requested: Decimal) -> None:
        self.reason = reason
        self.limit = limit
        self.current = current
        self.requested = requested
        super().__init__(
            f"Budget refused: {reason}. "
            f"Limit={limit:.6f}, current={current:.6f}, requested={requested:.6f}"
        )


# ---------------------------------------------------------------------------
# Budget state
# ---------------------------------------------------------------------------

def _today_utc() -> str:
    """Return today's UTC date as YYYY-MM-DD string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@dataclass
class BudgetState:
    """In-memory spend tracking. Reconstructed from journal on startup.

    Keys in _channel_spent and _recipient_spent are normalised to lowercase hex.
    All amounts are Decimal USDC.
    """
    config: BudgetConfig
    _date: str = field(default_factory=_today_utc, init=False)
    _daily_spent: Decimal = field(default=Decimal("0"), init=False)
    _channel_spent: dict[str, Decimal] = field(default_factory=dict, init=False)
    _recipient_daily: dict[str, Decimal] = field(default_factory=dict, init=False)

    def _reset_if_new_day(self) -> None:
        today = _today_utc()
        if today != self._date:
            self._date = today
            self._daily_spent = Decimal("0")
            self._recipient_daily = {}
            # Note: per-channel spend persists (channels span days; totals still apply)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def can_spend(
        self,
        channel_id: bytes | str,
        additional: Decimal,
        recipient: Optional[str] = None,
    ) -> None:
        """Raise BudgetExceeded if spending `additional` USDC would violate any limit.

        Args:
            channel_id: Identifies which channel budget to check.
            additional: New amount being requested (delta, not cumulative).
            recipient: Optional recipient address for per-recipient check.

        Raises:
            BudgetExceeded: if any limit would be exceeded.
        """
        self._reset_if_new_day()
        key = self._normalise(channel_id)
        channel_total = self._channel_spent.get(key, Decimal("0"))

        # 1. Daily global limit
        if self._daily_spent + additional > self.config.daily_usdc_limit:
            raise BudgetExceeded(
                "daily global limit",
                self.config.daily_usdc_limit,
                self._daily_spent,
                additional,
            )

        # 2. Per-channel total limit
        if channel_total + additional > self.config.per_channel_max_usdc:
            raise BudgetExceeded(
                "per-channel limit",
                self.config.per_channel_max_usdc,
                channel_total,
                additional,
            )

        # 3. Per-recipient daily limit
        if recipient:
            rec_key = recipient.lower()
            rec_total = self._recipient_daily.get(rec_key, Decimal("0"))
            if rec_total + additional > self.config.per_recipient_daily_usdc:
                raise BudgetExceeded(
                    f"per-recipient daily limit (recipient={recipient})",
                    self.config.per_recipient_daily_usdc,
                    rec_total,
                    additional,
                )

    def can_open(self, deposit: Decimal, recipient: Optional[str] = None) -> None:
        """Validate that opening a channel with `deposit` is within all limits.

        Separate from can_spend() because opening uses per_channel_max_usdc as
        a hard ceiling on the deposit itself, not just on cumulative spend.
        """
        if deposit > self.config.per_channel_max_usdc:
            raise BudgetExceeded(
                "deposit exceeds per-channel maximum",
                self.config.per_channel_max_usdc,
                Decimal("0"),
                deposit,
            )
        self._reset_if_new_day()
        if self._daily_spent + deposit > self.config.daily_usdc_limit:
            raise BudgetExceeded(
                "deposit would exceed daily global limit",
                self.config.daily_usdc_limit,
                self._daily_spent,
                deposit,
            )
        if recipient:
            rec_key = recipient.lower()
            rec_total = self._recipient_daily.get(rec_key, Decimal("0"))
            if rec_total + deposit > self.config.per_recipient_daily_usdc:
                raise BudgetExceeded(
                    f"deposit would exceed per-recipient daily limit (recipient={recipient})",
                    self.config.per_recipient_daily_usdc,
                    rec_total,
                    deposit,
                )

    def record_spend(
        self,
        channel_id: bytes | str,
        amount: Decimal,
        recipient: Optional[str] = None,
    ) -> None:
        """Record that `amount` USDC has been successfully spent on this channel.

        Call this after a voucher is accepted by the server, not just signed.
        """
        self._reset_if_new_day()
        key = self._normalise(channel_id)
        self._daily_spent += amount
        self._channel_spent[key] = self._channel_spent.get(key, Decimal("0")) + amount
        if recipient:
            rec_key = recipient.lower()
            self._recipient_daily[rec_key] = (
                self._recipient_daily.get(rec_key, Decimal("0")) + amount
            )

    def load_from_journal(self, entries: list[dict]) -> None:
        """Reconstruct today's spend state from journal entries.

        Processes entries in order; resets automatically on date change.
        Entries should be the full journal — this method filters to today.

        Expected entry format (subset of journal schema):
            {"type": "voucher_accepted", "channel_id": "0x...", "amount": "0.05",
             "recipient": "0x...", "timestamp": 1234567890.0}
            {"type": "channel_open", "channel_id": "0x...", "deposit": "0.50",
             "recipient": "0x...", "timestamp": 1234567890.0}
        """
        today = _today_utc()
        for entry in entries:
            ts = entry.get("timestamp", 0)
            entry_date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            if entry_date != today:
                continue

            etype = entry.get("type")
            channel_id = entry.get("channel_id", "")
            recipient = entry.get("recipient")

            if etype == "voucher_accepted":
                amount = Decimal(str(entry.get("amount", "0")))
                self.record_spend(channel_id, amount, recipient)
            elif etype == "channel_open":
                # Count deposit toward daily cap (it leaves the wallet)
                amount = Decimal(str(entry.get("deposit", "0")))
                self.record_spend(channel_id, amount, recipient)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def summary(self, channel_id: Optional[bytes | str] = None) -> dict:
        """Return current budget usage as a dict (for status command)."""
        self._reset_if_new_day()
        result = {
            "date": self._date,
            "daily_spent": str(self._daily_spent),
            "daily_limit": str(self.config.daily_usdc_limit),
            "daily_remaining": str(self.config.daily_usdc_limit - self._daily_spent),
            "per_channel_max": str(self.config.per_channel_max_usdc),
            "per_recipient_daily": str(self.config.per_recipient_daily_usdc),
        }
        if channel_id is not None:
            key = self._normalise(channel_id)
            ch_spent = self._channel_spent.get(key, Decimal("0"))
            result["channel_spent"] = str(ch_spent)
            result["channel_remaining"] = str(self.config.per_channel_max_usdc - ch_spent)
        return result

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _normalise(channel_id: bytes | str) -> str:
        """Normalise channel_id to lowercase 64-char hex string (no 0x)."""
        if isinstance(channel_id, (bytes, bytearray)):
            return channel_id.hex()
        s = str(channel_id).lower().removeprefix("0x")
        return s.zfill(64)
