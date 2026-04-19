"""
journal.py — Append-only audit log for tempo-meter.

Records every significant event to ~/.tempo-meter/journal.jsonl.
One JSON object per line. Used by:
  - `tempo-meter status` to display today's spend
  - budget.py to reconstruct daily spend across restarts
  - Mainnet showcase: proof of channel lifecycle for explorer links

Entry types:
  channel_open    — channel opened on-chain
  channel_topup   — channel topped up
  voucher_signed  — EIP-712 voucher signed (not yet accepted by server)
  voucher_accepted — server responded 200 to voucher (cost is now committed)
  channel_close   — channel closed, settlement + refund recorded
  error           — any payment error worth logging
"""

from __future__ import annotations

import json
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Optional

DEFAULT_JOURNAL_PATH = Path.home() / ".tempo-meter" / "journal.jsonl"


class Journal:
    """Append-only JSONL log.

    Thread safety: not guaranteed. For single-process agent use only.
    File is created on first write if it doesn't exist.
    """

    def __init__(self, path: Path | str = DEFAULT_JOURNAL_PATH) -> None:
        self.path = Path(path)

    def _write(self, entry: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------------
    # Write methods
    # ------------------------------------------------------------------

    def log_channel_open(
        self,
        channel_id: bytes | str,
        sender: str,
        recipient: str,
        deposit: Decimal,
        tx_hash: str,
        chain_id: int,
        currency: str,
    ) -> None:
        self._write({
            "type": "channel_open",
            "timestamp": time.time(),
            "channel_id": _hex(channel_id),
            "sender": sender,
            "recipient": recipient,
            "deposit": str(deposit),
            "tx_hash": tx_hash,
            "chain_id": chain_id,
            "currency": currency,
        })

    def log_channel_topup(
        self,
        channel_id: bytes | str,
        amount: Decimal,
        tx_hash: str,
    ) -> None:
        self._write({
            "type": "channel_topup",
            "timestamp": time.time(),
            "channel_id": _hex(channel_id),
            "amount": str(amount),
            "tx_hash": tx_hash,
        })

    def log_voucher_signed(
        self,
        channel_id: bytes | str,
        cumulative: Decimal,
        delta: Decimal,
        voucher_index: int,
    ) -> None:
        """Log that a voucher was signed (off-chain). NOT the same as accepted."""
        self._write({
            "type": "voucher_signed",
            "timestamp": time.time(),
            "channel_id": _hex(channel_id),
            "cumulative": str(cumulative),
            "delta": str(delta),
            "voucher_index": voucher_index,
        })

    def log_voucher_accepted(
        self,
        channel_id: bytes | str,
        cumulative: Decimal,
        amount: Decimal,
        recipient: Optional[str] = None,
    ) -> None:
        """Log that the server accepted the voucher (200 OK). Budget records this."""
        self._write({
            "type": "voucher_accepted",
            "timestamp": time.time(),
            "channel_id": _hex(channel_id),
            "cumulative": str(cumulative),
            "amount": str(amount),
            "recipient": recipient,
        })

    def log_channel_close(
        self,
        channel_id: bytes | str,
        settled: Decimal,
        refunded: Decimal,
        tx_hash: str,
    ) -> None:
        self._write({
            "type": "channel_close",
            "timestamp": time.time(),
            "channel_id": _hex(channel_id),
            "settled": str(settled),
            "refunded": str(refunded),
            "tx_hash": tx_hash,
        })

    def log_error(
        self,
        error: str,
        channel_id: Optional[bytes | str] = None,
        context: Optional[dict] = None,
    ) -> None:
        entry: dict = {
            "type": "error",
            "timestamp": time.time(),
            "error": error,
        }
        if channel_id is not None:
            entry["channel_id"] = _hex(channel_id)
        if context:
            entry["context"] = context
        self._write(entry)

    # ------------------------------------------------------------------
    # Read methods
    # ------------------------------------------------------------------

    def read_all(self) -> list[dict]:
        """Read all journal entries in chronological order."""
        if not self.path.exists():
            return []
        entries = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass  # skip corrupt lines
        return entries

    def read_today(self) -> list[dict]:
        """Read entries from today (UTC) only."""
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        result = []
        for entry in self.read_all():
            ts = entry.get("timestamp", 0)
            entry_date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
            if entry_date == today:
                result.append(entry)
        return result

    def read_channel(self, channel_id: bytes | str) -> list[dict]:
        """Read all entries for a specific channel."""
        target = _hex(channel_id)
        return [e for e in self.read_all() if e.get("channel_id") == target]

    def today_summary(self) -> dict:
        """Return summary stats for today's activity."""
        entries = self.read_today()
        channels_opened = [e for e in entries if e["type"] == "channel_open"]
        vouchers_accepted = [e for e in entries if e["type"] == "voucher_accepted"]
        channels_closed = [e for e in entries if e["type"] == "channel_close"]

        total_spent = sum(
            Decimal(e.get("amount", "0")) for e in vouchers_accepted
        )
        total_deposited = sum(
            Decimal(e.get("deposit", "0")) for e in channels_opened
        )
        total_refunded = sum(
            Decimal(e.get("refunded", "0")) for e in channels_closed
        )

        return {
            "channels_opened": len(channels_opened),
            "vouchers_accepted": len(vouchers_accepted),
            "channels_closed": len(channels_closed),
            "total_deposited": str(total_deposited),
            "total_spent": str(total_spent),
            "total_refunded": str(total_refunded),
        }

    def open_channels(self) -> list[str]:
        """Return channel IDs that have been opened but not yet closed."""
        opened = {e["channel_id"] for e in self.read_all() if e["type"] == "channel_open"}
        closed = {e["channel_id"] for e in self.read_all() if e["type"] == "channel_close"}
        return list(opened - closed)


def _hex(channel_id: bytes | str) -> str:
    """Normalise channel_id to 0x-prefixed hex string."""
    if isinstance(channel_id, (bytes, bytearray)):
        return "0x" + channel_id.hex()
    s = str(channel_id)
    return s if s.startswith("0x") else "0x" + s
