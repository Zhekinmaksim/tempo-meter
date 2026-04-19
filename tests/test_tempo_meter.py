"""
tests/test_tempo_meter.py — Block A: voucher signing tests.

Run:
    cd tempo-meter && python -m pytest tests/ -v

All tests are deterministic and offline (no chain calls).
"""
from __future__ import annotations

import sys
import os

# Allow imports from scripts/ without install
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from decimal import Decimal

from eth_account import Account

from scripts.voucher import (
    sign_voucher,
    verify_voucher,
    voucher_to_payload,
    _normalise_channel_id,
    _to_uint256,
    ESCROW_CONTRACTS,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def test_account():
    """Deterministic test account (never use on mainnet)."""
    # Fixed private key for reproducibility
    key = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
    return Account.from_key(key)


@pytest.fixture
def channel_id_bytes():
    return b"\xab" * 31 + b"\xcd"  # 32 bytes


@pytest.fixture
def channel_id_hex(channel_id_bytes):
    return "0x" + channel_id_bytes.hex()


# ---------------------------------------------------------------------------
# _normalise_channel_id
# ---------------------------------------------------------------------------

class TestNormaliseChannelId:
    def test_bytes32_passthrough(self, channel_id_bytes):
        result = _normalise_channel_id(channel_id_bytes)
        assert result == channel_id_bytes
        assert len(result) == 32

    def test_hex_string_with_prefix(self, channel_id_bytes, channel_id_hex):
        result = _normalise_channel_id(channel_id_hex)
        assert result == channel_id_bytes

    def test_hex_string_without_prefix(self, channel_id_bytes, channel_id_hex):
        result = _normalise_channel_id(channel_id_hex[2:])  # strip 0x
        assert result == channel_id_bytes

    def test_bytes_wrong_length(self):
        with pytest.raises(ValueError, match="32 bytes"):
            _normalise_channel_id(b"\x00" * 31)

    def test_hex_wrong_length(self):
        with pytest.raises(ValueError, match="64 chars"):
            _normalise_channel_id("0x" + "ab" * 16)

    def test_wrong_type(self):
        with pytest.raises(TypeError):
            _normalise_channel_id(12345)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# _to_uint256
# ---------------------------------------------------------------------------

class TestToUint256:
    def test_zero(self):
        assert _to_uint256(Decimal("0")) == 0

    def test_one_cent(self):
        assert _to_uint256(Decimal("0.01")) == 10_000

    def test_one_dollar(self):
        assert _to_uint256(Decimal("1.00")) == 1_000_000

    def test_exact_6_decimals(self):
        assert _to_uint256(Decimal("0.000025")) == 25

    def test_truncates_excess_decimals(self):
        # 0.0000001 = 0.1 units → truncated to 0
        assert _to_uint256(Decimal("0.0000001")) == 0

    def test_negative_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            _to_uint256(Decimal("-0.01"))


# ---------------------------------------------------------------------------
# sign_voucher / verify_voucher
# ---------------------------------------------------------------------------

class TestSignVerify:
    def test_basic_sign_verify(self, test_account, channel_id_bytes):
        sig = sign_voucher(
            channel_id_bytes,
            Decimal("0.05"),
            test_account.key,
            chain_id=42431,
        )
        assert sig.startswith("0x") or len(bytes.fromhex(sig.lstrip("0x"))) == 65
        ok = verify_voucher(
            channel_id_bytes,
            Decimal("0.05"),
            sig,
            test_account.address,
            chain_id=42431,
        )
        assert ok is True

    def test_wrong_signer(self, test_account, channel_id_bytes):
        other = Account.create()
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        ok = verify_voucher(channel_id_bytes, Decimal("0.05"), sig, other.address, chain_id=42431)
        assert ok is False

    def test_wrong_amount(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        ok = verify_voucher(
            channel_id_bytes, Decimal("0.10"), sig, test_account.address, chain_id=42431
        )
        assert ok is False

    def test_wrong_channel_id(self, test_account, channel_id_bytes):
        other_channel = b"\x11" * 32
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        ok = verify_voucher(
            other_channel, Decimal("0.05"), sig, test_account.address, chain_id=42431
        )
        assert ok is False

    def test_wrong_chain_id(self, test_account, channel_id_bytes):
        """Signature on testnet (42431) must not verify on mainnet (4217)."""
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        ok = verify_voucher(
            channel_id_bytes, Decimal("0.05"), sig, test_account.address, chain_id=4217
        )
        assert ok is False

    def test_deterministic(self, test_account, channel_id_bytes):
        """Same inputs → same signature (eth_account uses deterministic k via RFC6979)."""
        sig1 = sign_voucher(channel_id_bytes, Decimal("0.25"), test_account.key, chain_id=42431)
        sig2 = sign_voucher(channel_id_bytes, Decimal("0.25"), test_account.key, chain_id=42431)
        assert sig1 == sig2

    def test_different_amounts_different_sigs(self, test_account, channel_id_bytes):
        sig1 = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        sig2 = sign_voucher(channel_id_bytes, Decimal("0.10"), test_account.key, chain_id=42431)
        assert sig1 != sig2

    def test_channel_id_as_hex_string(self, test_account, channel_id_bytes, channel_id_hex):
        sig_bytes = sign_voucher(channel_id_bytes, Decimal("1.00"), test_account.key, chain_id=42431)
        sig_hex = sign_voucher(channel_id_hex, Decimal("1.00"), test_account.key, chain_id=42431)
        assert sig_bytes == sig_hex

    def test_mainnet_chain_id(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.01"), test_account.key, chain_id=4217)
        ok = verify_voucher(
            channel_id_bytes, Decimal("0.01"), sig, test_account.address, chain_id=4217
        )
        assert ok is True

    def test_unknown_chain_id_raises(self, test_account, channel_id_bytes):
        with pytest.raises(ValueError, match="Unknown chain_id"):
            sign_voucher(channel_id_bytes, Decimal("0.01"), test_account.key, chain_id=9999)

    def test_invalid_signature_returns_false(self, channel_id_bytes):
        ok = verify_voucher(
            channel_id_bytes, Decimal("0.05"), "0x" + "ff" * 65, "0x" + "aa" * 20, chain_id=42431
        )
        assert ok is False

    def test_zero_amount_signs_and_verifies(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0"), test_account.key, chain_id=42431)
        ok = verify_voucher(
            channel_id_bytes, Decimal("0"), sig, test_account.address, chain_id=42431
        )
        assert ok is True

    def test_large_amount(self, test_account, channel_id_bytes):
        """$999.999999 — max realistic session deposit."""
        sig = sign_voucher(channel_id_bytes, Decimal("999.999999"), test_account.key, chain_id=42431)
        ok = verify_voucher(
            channel_id_bytes, Decimal("999.999999"), sig, test_account.address, chain_id=42431
        )
        assert ok is True

    def test_private_key_as_string(self, channel_id_bytes):
        acct = Account.create()
        key_str = acct.key.hex()  # hex string without 0x
        sig = sign_voucher(channel_id_bytes, Decimal("0.01"), "0x" + key_str, chain_id=42431)
        ok = verify_voucher(
            channel_id_bytes, Decimal("0.01"), sig, acct.address, chain_id=42431
        )
        assert ok is True


# ---------------------------------------------------------------------------
# voucher_to_payload
# ---------------------------------------------------------------------------

class TestVoucherToPayload:
    def test_structure(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        payload = voucher_to_payload(channel_id_bytes, Decimal("0.05"), sig, chain_id=42431)
        assert set(payload.keys()) == {"channelId", "cumulativeAmount", "signature"}

    def test_channel_id_hex(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        payload = voucher_to_payload(channel_id_bytes, Decimal("0.05"), sig)
        assert payload["channelId"].startswith("0x")
        assert len(payload["channelId"]) == 66  # 0x + 64 hex chars

    def test_cumulative_amount_format(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        payload = voucher_to_payload(channel_id_bytes, Decimal("0.05"), sig)
        assert payload["cumulativeAmount"] == "0.050000"

    def test_signature_has_prefix(self, test_account, channel_id_bytes):
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        # Pass sig without 0x prefix to test normalisation
        payload = voucher_to_payload(channel_id_bytes, Decimal("0.05"), sig.lstrip("0x"))
        assert payload["signature"].startswith("0x")

    def test_roundtrip_channel_id(self, test_account, channel_id_bytes, channel_id_hex):
        sig = sign_voucher(channel_id_bytes, Decimal("1.00"), test_account.key)
        p1 = voucher_to_payload(channel_id_bytes, Decimal("1.00"), sig)
        p2 = voucher_to_payload(channel_id_hex, Decimal("1.00"), sig)
        assert p1["channelId"] == p2["channelId"]


# ---------------------------------------------------------------------------
# Constants sanity check
# ---------------------------------------------------------------------------

class TestConstants:
    def test_escrow_addresses_known(self):
        assert 4217 in ESCROW_CONTRACTS
        assert 42431 in ESCROW_CONTRACTS

    def test_mainnet_address_checksum(self):
        from eth_utils import is_checksum_address
        assert is_checksum_address(ESCROW_CONTRACTS[4217])

    def test_testnet_address_checksum(self):
        from eth_utils import is_checksum_address
        assert is_checksum_address(ESCROW_CONTRACTS[42431])


# ===========================================================================
# BUDGET TESTS
# ===========================================================================

from scripts.budget import BudgetConfig, BudgetState, BudgetExceeded

@pytest.fixture
def default_budget():
    """BudgetState with tightly constrained config for easy limit testing."""
    cfg = BudgetConfig(
        daily_usdc_limit=Decimal("5.00"),
        per_channel_max_usdc=Decimal("1.00"),
        per_recipient_daily_usdc=Decimal("2.00"),
    )
    return BudgetState(config=cfg)


CH_A = b"\xaa" * 32
CH_B = b"\xbb" * 32
RECIPIENT_X = "0x" + "11" * 20
RECIPIENT_Y = "0x" + "22" * 20


class TestBudgetCanSpend:
    def test_allows_within_all_limits(self, default_budget):
        default_budget.can_spend(CH_A, Decimal("0.50"), RECIPIENT_X)  # no exception

    def test_blocks_daily_limit(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("4.90"), RECIPIENT_X)
        with pytest.raises(BudgetExceeded, match="daily global"):
            default_budget.can_spend(CH_B, Decimal("0.20"), RECIPIENT_Y)

    def test_blocks_per_channel_limit(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("0.90"))
        with pytest.raises(BudgetExceeded, match="per-channel"):
            default_budget.can_spend(CH_A, Decimal("0.20"))

    def test_different_channel_not_blocked(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("0.90"))
        default_budget.can_spend(CH_B, Decimal("0.50"))  # no exception

    def test_blocks_per_recipient_daily(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("1.00"), RECIPIENT_X)
        default_budget.record_spend(CH_B, Decimal("1.00"), RECIPIENT_X)
        with pytest.raises(BudgetExceeded, match="per-recipient"):
            default_budget.can_spend(b"\xcc" * 32, Decimal("0.10"), RECIPIENT_X)

    def test_exact_limit_is_allowed(self, default_budget):
        default_budget.can_spend(CH_A, Decimal("1.00"))  # exactly per_channel_max

    def test_one_over_limit_is_blocked(self, default_budget):
        with pytest.raises(BudgetExceeded):
            default_budget.can_spend(CH_A, Decimal("1.000001"))


class TestBudgetCanOpen:
    def test_allows_valid_deposit(self, default_budget):
        default_budget.can_open(Decimal("0.50"), RECIPIENT_X)  # no exception

    def test_blocks_deposit_over_per_channel_max(self, default_budget):
        with pytest.raises(BudgetExceeded, match="per-channel maximum"):
            default_budget.can_open(Decimal("1.50"))

    def test_blocks_deposit_over_daily(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("4.90"))
        with pytest.raises(BudgetExceeded, match="daily global"):
            default_budget.can_open(Decimal("0.50"))

    def test_blocks_deposit_over_recipient_daily(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("1.90"), RECIPIENT_X)
        with pytest.raises(BudgetExceeded, match="per-recipient"):
            default_budget.can_open(Decimal("0.50"), RECIPIENT_X)


class TestBudgetRecordSpend:
    def test_accumulates_daily_spend(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("0.25"))
        default_budget.record_spend(CH_A, Decimal("0.25"))
        s = default_budget.summary(CH_A)
        assert Decimal(s["daily_spent"]) == Decimal("0.50")

    def test_accumulates_per_channel(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("0.30"))
        default_budget.record_spend(CH_A, Decimal("0.20"))
        s = default_budget.summary(CH_A)
        assert Decimal(s["channel_spent"]) == Decimal("0.50")

    def test_channels_independent(self, default_budget):
        default_budget.record_spend(CH_A, Decimal("0.80"))
        default_budget.record_spend(CH_B, Decimal("0.40"))
        sa = default_budget.summary(CH_A)
        sb = default_budget.summary(CH_B)
        assert Decimal(sa["channel_spent"]) == Decimal("0.80")
        assert Decimal(sb["channel_spent"]) == Decimal("0.40")


class TestBudgetLoadFromJournal:
    def test_reconstructs_today_spend(self, default_budget):
        import time
        entries = [
            {
                "type": "voucher_accepted",
                "channel_id": "0x" + "aa" * 32,
                "amount": "0.25",
                "recipient": RECIPIENT_X,
                "timestamp": time.time(),
            },
            {
                "type": "voucher_accepted",
                "channel_id": "0x" + "aa" * 32,
                "amount": "0.15",
                "recipient": RECIPIENT_X,
                "timestamp": time.time(),
            },
        ]
        default_budget.load_from_journal(entries)
        s = default_budget.summary()
        assert Decimal(s["daily_spent"]) == Decimal("0.40")

    def test_ignores_old_entries(self, default_budget):
        old_ts = 0.0  # epoch — clearly not today
        entries = [
            {
                "type": "voucher_accepted",
                "channel_id": "0x" + "aa" * 32,
                "amount": "1.00",
                "recipient": RECIPIENT_X,
                "timestamp": old_ts,
            }
        ]
        default_budget.load_from_journal(entries)
        s = default_budget.summary()
        assert Decimal(s["daily_spent"]) == Decimal("0")

    def test_channel_open_counts_toward_daily(self, default_budget):
        import time
        entries = [
            {
                "type": "channel_open",
                "channel_id": "0x" + "aa" * 32,
                "deposit": "0.50",
                "recipient": RECIPIENT_X,
                "timestamp": time.time(),
            }
        ]
        default_budget.load_from_journal(entries)
        s = default_budget.summary()
        assert Decimal(s["daily_spent"]) == Decimal("0.50")


# ===========================================================================
# JOURNAL TESTS
# ===========================================================================

import tempfile
from scripts.journal import Journal


@pytest.fixture
def tmp_journal(tmp_path):
    return Journal(path=tmp_path / "test.jsonl")


class TestJournalWrite:
    def test_channel_open_written(self, tmp_journal):
        tmp_journal.log_channel_open(
            b"\xaa" * 32, "0xSENDER", "0xRECIP", Decimal("0.50"), "0xTXHASH", 42431, "0xUSDC"
        )
        entries = tmp_journal.read_all()
        assert len(entries) == 1
        e = entries[0]
        assert e["type"] == "channel_open"
        assert e["deposit"] == "0.50"
        assert e["chain_id"] == 42431

    def test_voucher_signed_written(self, tmp_journal):
        tmp_journal.log_voucher_signed(b"\xbb" * 32, Decimal("0.05"), Decimal("0.05"), 1)
        entries = tmp_journal.read_all()
        assert entries[0]["type"] == "voucher_signed"
        assert entries[0]["cumulative"] == "0.05"

    def test_voucher_accepted_written(self, tmp_journal):
        tmp_journal.log_voucher_accepted(b"\xbb" * 32, Decimal("0.10"), Decimal("0.05"), "0xRECIP")
        entries = tmp_journal.read_all()
        assert entries[0]["type"] == "voucher_accepted"
        assert entries[0]["amount"] == "0.05"

    def test_channel_close_written(self, tmp_journal):
        tmp_journal.log_channel_close(b"\xcc" * 32, Decimal("0.25"), Decimal("0.75"), "0xTX")
        entries = tmp_journal.read_all()
        e = entries[0]
        assert e["type"] == "channel_close"
        assert e["settled"] == "0.25"
        assert e["refunded"] == "0.75"

    def test_error_written(self, tmp_journal):
        tmp_journal.log_error("server refused voucher", b"\xdd" * 32, {"attempt": 1})
        entries = tmp_journal.read_all()
        assert entries[0]["type"] == "error"
        assert entries[0]["error"] == "server refused voucher"

    def test_multiple_entries_appended(self, tmp_journal):
        tmp_journal.log_channel_open(
            b"\xaa" * 32, "0xS", "0xR", Decimal("0.50"), "0xTX1", 42431, "0xU"
        )
        tmp_journal.log_voucher_signed(b"\xaa" * 32, Decimal("0.05"), Decimal("0.05"), 1)
        tmp_journal.log_channel_close(b"\xaa" * 32, Decimal("0.05"), Decimal("0.45"), "0xTX2")
        entries = tmp_journal.read_all()
        assert len(entries) == 3
        assert [e["type"] for e in entries] == [
            "channel_open", "voucher_signed", "channel_close"
        ]


class TestJournalRead:
    def test_read_channel_filters(self, tmp_journal):
        tmp_journal.log_channel_open(
            b"\xaa" * 32, "0xS", "0xR", Decimal("0.50"), "0xTX1", 42431, "0xU"
        )
        tmp_journal.log_voucher_signed(b"\xbb" * 32, Decimal("0.05"), Decimal("0.05"), 1)
        tmp_journal.log_voucher_signed(b"\xaa" * 32, Decimal("0.10"), Decimal("0.05"), 2)
        aa_entries = tmp_journal.read_channel(b"\xaa" * 32)
        assert len(aa_entries) == 2

    def test_open_channels_excludes_closed(self, tmp_journal):
        tmp_journal.log_channel_open(
            b"\xaa" * 32, "0xS", "0xR", Decimal("0.50"), "0xTX1", 42431, "0xU"
        )
        tmp_journal.log_channel_open(
            b"\xbb" * 32, "0xS", "0xR", Decimal("0.50"), "0xTX2", 42431, "0xU"
        )
        tmp_journal.log_channel_close(b"\xaa" * 32, Decimal("0.25"), Decimal("0.25"), "0xTX3")
        open_ch = tmp_journal.open_channels()
        assert "0x" + "bb" * 32 in open_ch
        assert "0x" + "aa" * 32 not in open_ch

    def test_today_summary(self, tmp_journal):
        tmp_journal.log_channel_open(
            b"\xaa" * 32, "0xS", "0xR", Decimal("1.00"), "0xTX1", 42431, "0xU"
        )
        tmp_journal.log_voucher_accepted(b"\xaa" * 32, Decimal("0.30"), Decimal("0.30"), "0xR")
        tmp_journal.log_channel_close(b"\xaa" * 32, Decimal("0.30"), Decimal("0.70"), "0xTX2")
        s = tmp_journal.today_summary()
        assert s["channels_opened"] == 1
        assert s["vouchers_accepted"] == 1
        assert s["channels_closed"] == 1
        assert Decimal(s["total_deposited"]) == Decimal("1.00")
        assert Decimal(s["total_spent"]) == Decimal("0.30")
        assert Decimal(s["total_refunded"]) == Decimal("0.70")

    def test_read_all_empty(self, tmp_journal):
        assert tmp_journal.read_all() == []

    def test_nonexistent_path_read_all(self):
        j = Journal(path="/tmp/nonexistent_tempo_meter_test.jsonl")
        assert j.read_all() == []


# ===========================================================================
# MPP_CLIENT TESTS
# ===========================================================================

import asyncio
import sys
sys.path.insert(0, '/home/claude/tempo-meter')

from scripts.mpp_client import (
    parse_session_challenge,
    SessionContext,
    _build_session_credential,
    ChallengeParseError,
    SessionError,
)


import base64 as _base64
import json as _json


def _make_mock_response(status: int, headers: dict = None, text: str = "") -> object:
    """Build a minimal mock httpx.Response-like object."""
    class MockResp:
        def __init__(self):
            self.status_code = status
            self.headers = headers or {}
            self.text = text
    return MockResp()


def _make_session_header(
    challenge_id: str = "ch-001",
    realm: str = "api.example.com",
    method: str = "tempo",
    intent: str = "session",
    request_data: dict = None,
) -> str:
    """Build a pympp-compatible WWW-Authenticate Payment header.

    pympp requires: id, realm, method, intent, request (base64url JSON).
    """
    if request_data is None:
        request_data = {
            "recipient": "0x" + "ab" * 20,
            "currency": "0x20c0000000000000000000000000000000000000",
            "chain_id": "42431",
            "cumulative_unit_price": "0.000025",
            "max_session_duration": "3600",
        }
    request_b64 = _base64.urlsafe_b64encode(
        _json.dumps(request_data).encode()
    ).decode().rstrip("=")
    return (
        f'Payment id="{challenge_id}",'
        f' realm="{realm}",'
        f' method="{method}",'
        f' intent="{intent}",'
        f' request="{request_b64}"'
    )


class TestParseSessionChallenge:
    def test_valid_session_challenge(self):
        www_auth = _make_session_header()
        resp = _make_mock_response(402, {"www-authenticate": www_auth})
        result = parse_session_challenge(resp)
        assert result["chain_id"] == 42431
        assert result["unit_price_usdc"] == Decimal("0.000025")
        assert result["recipient"].startswith("0x")

    def test_valid_all_fields_extracted(self):
        www_auth = _make_session_header(
            challenge_id="ch-999",
            realm="payments.example.com",
            request_data={
                "recipient": "0x" + "cc" * 20,
                "currency": "0x20c0000000000000000000000000000000000000",
                "chain_id": "4217",
                "cumulative_unit_price": "0.00005",
                "max_session_duration": "7200",
            }
        )
        resp = _make_mock_response(402, {"www-authenticate": www_auth})
        result = parse_session_challenge(resp)
        assert result["id"] == "ch-999"
        assert result["realm"] == "payments.example.com"
        assert result["recipient"] == "0x" + "cc" * 20
        assert result["chain_id"] == 4217
        assert result["unit_price_usdc"] == Decimal("0.00005")
        assert result["max_duration_s"] == 7200

    def test_raises_on_non_402(self):
        resp = _make_mock_response(200)
        with pytest.raises(ChallengeParseError, match="Expected 402"):
            parse_session_challenge(resp)

    def test_raises_on_missing_payment_header(self):
        resp = _make_mock_response(402, {}, "payment required")
        with pytest.raises(ChallengeParseError, match="No 'WWW-Authenticate"):
            parse_session_challenge(resp)

    def test_raises_on_charge_intent(self):
        # Valid pympp format but wrong intent — should fail with session message
        www_auth = _make_session_header(
            intent="charge",
            request_data={
                "recipient": "0x" + "ab" * 20,
                "currency": "0xUSDC",
                "amount": "1000000",
            }
        )
        resp = _make_mock_response(402, {"www-authenticate": www_auth})
        with pytest.raises(ChallengeParseError, match="intent='session'"):
            parse_session_challenge(resp)

    def test_raises_on_wrong_method(self):
        # Valid pympp format but method=stripe
        www_auth = _make_session_header(method="stripe")
        resp = _make_mock_response(402, {"www-authenticate": www_auth})
        with pytest.raises(ChallengeParseError, match="Unsupported payment method"):
            parse_session_challenge(resp)


class TestBuildSessionCredential:
    def test_produces_payment_header(self, test_account, channel_id_bytes):
        from scripts.voucher import sign_voucher
        sig = sign_voucher(channel_id_bytes, Decimal("0.05"), test_account.key, chain_id=42431)
        header = _build_session_credential(
            challenge_id="ch-001",
            realm="api.example.com",
            channel_id=channel_id_bytes,
            cumulative_usdc=Decimal("0.05"),
            signature=sig,
            sender_address=test_account.address,
            chain_id=42431,
        )
        assert header.startswith("Payment ")

    def test_header_is_parseable(self, test_account, channel_id_bytes):
        import base64
        import json
        from scripts.voucher import sign_voucher
        sig = sign_voucher(channel_id_bytes, Decimal("0.10"), test_account.key, chain_id=42431)
        header = _build_session_credential(
            challenge_id="ch-002",
            realm="api.example.com",
            channel_id=channel_id_bytes,
            cumulative_usdc=Decimal("0.10"),
            signature=sig,
            sender_address=test_account.address,
            chain_id=42431,
        )
        encoded = header.removeprefix("Payment ").strip()
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded))
        assert decoded["challenge"]["intent"] == "session"
        assert decoded["challenge"]["method"] == "tempo"
        payload = decoded["payload"]
        assert "channelId" in payload
        assert "cumulativeAmount" in payload
        assert "signature" in payload

    def test_source_contains_address(self, test_account, channel_id_bytes):
        import base64, json
        from scripts.voucher import sign_voucher
        sig = sign_voucher(channel_id_bytes, Decimal("0.01"), test_account.key, chain_id=42431)
        header = _build_session_credential(
            "ch-003", "realm", channel_id_bytes, Decimal("0.01"),
            sig, test_account.address, 42431
        )
        encoded = header.removeprefix("Payment ").strip()
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded))
        assert test_account.address.lower() in decoded.get("source", "").lower()


class TestSessionContextUnit:
    """Unit tests for SessionContext using a mock ChannelManager."""

    def _make_ctx(self, test_account, channel_id_bytes):
        from scripts.budget import BudgetConfig, BudgetState
        from scripts.journal import Journal
        import tempfile

        cfg = BudgetConfig(
            daily_usdc_limit=Decimal("5.00"),
            per_channel_max_usdc=Decimal("1.00"),
            per_recipient_daily_usdc=Decimal("2.00"),
        )
        budget = BudgetState(config=cfg)
        tmp = tempfile.mktemp(suffix=".jsonl")
        journal = Journal(path=tmp)

        channel = type("ChannelState", (), {
            "channel_id": channel_id_bytes,
            "channel_id_hex": "0x" + channel_id_bytes.hex(),
            "sender": test_account.address,
            "recipient": "0x" + "ab" * 20,
            "deposit": Decimal("1.00"),
            "last_settled": Decimal("0"),
            "is_open": True,
        })()

        challenge = {
            "id": "ch-test-001",
            "realm": "api.example.com",
            "recipient": "0x" + "ab" * 20,
            "currency": "0x20c000",
            "chain_id": 42431,
            "unit_price_usdc": Decimal("0.000025"),
            "max_duration_s": 3600,
        }

        ctx = SessionContext(
            channel=channel,
            challenge=challenge,
            account=test_account,
            budget=budget,
            journal=journal,
        )
        return ctx, budget, journal

    def test_next_voucher_produces_payment_header(self, test_account, channel_id_bytes):
        ctx, _, _ = self._make_ctx(test_account, channel_id_bytes)
        auth = ctx.next_voucher(Decimal("0.05"))
        assert auth.startswith("Payment ")

    def test_next_voucher_advances_pending(self, test_account, channel_id_bytes):
        ctx, _, _ = self._make_ctx(test_account, channel_id_bytes)
        ctx.next_voucher(Decimal("0.05"))
        assert ctx._pending_cumulative == Decimal("0.05")

    def test_confirm_voucher_commits_spend(self, test_account, channel_id_bytes):
        ctx, budget, _ = self._make_ctx(test_account, channel_id_bytes)
        ctx.next_voucher(Decimal("0.10"))
        assert ctx.cumulative == Decimal("0")  # not yet committed
        ctx.confirm_voucher()
        assert ctx.cumulative == Decimal("0.10")
        s = budget.summary(channel_id_bytes)
        assert Decimal(s["channel_spent"]) == Decimal("0.10")

    def test_multiple_vouchers_accumulate(self, test_account, channel_id_bytes):
        ctx, _, _ = self._make_ctx(test_account, channel_id_bytes)
        for _ in range(5):
            ctx.next_voucher(Decimal("0.05"))
            ctx.confirm_voucher()
        assert ctx.cumulative == Decimal("0.25")
        assert ctx.voucher_count == 5

    def test_reject_without_confirm_no_budget_change(self, test_account, channel_id_bytes):
        ctx, budget, _ = self._make_ctx(test_account, channel_id_bytes)
        ctx.next_voucher(Decimal("0.50"))
        # Don't call confirm — budget should not be charged
        s = budget.summary(channel_id_bytes)
        assert Decimal(s["channel_spent"]) == Decimal("0")

    def test_closed_session_raises(self, test_account, channel_id_bytes):
        ctx, _, _ = self._make_ctx(test_account, channel_id_bytes)
        ctx._closed = True
        with pytest.raises(SessionError, match="closed"):
            ctx.next_voucher(Decimal("0.01"))

    def test_budget_exceeded_propagates(self, test_account, channel_id_bytes):
        ctx, _, _ = self._make_ctx(test_account, channel_id_bytes)
        with pytest.raises(Exception):  # BudgetExceeded
            ctx.next_voucher(Decimal("999.00"))  # over daily limit


# ===========================================================================
# VEIL BRIDGE TESTS (mock — no real VEIL installation required)
# ===========================================================================

from scripts.veil_bridge import is_veil_available, VeilError


class TestVeilBridge:
    def test_is_veil_available_returns_bool(self):
        result = is_veil_available()
        assert isinstance(result, bool)

    def test_load_account_raises_if_not_installed(self):
        # In test environment VEIL is not installed — should raise VeilError
        if is_veil_available():
            pytest.skip("VEIL is installed — skip unavailability test")
        from scripts.veil_bridge import load_account
        with pytest.raises(VeilError):
            load_account()

    def test_load_account_raises_without_passphrase(self, monkeypatch):
        """If VEIL binary exists but VEIL_MASTER_PASSPHRASE unset, should raise."""
        import os
        monkeypatch.delenv("VEIL_MASTER_PASSPHRASE", raising=False)
        # Mock _veil_binary to return a fake path that "exists"
        import scripts.veil_bridge as vb
        monkeypatch.setattr(vb, "_veil_binary", lambda: "/fake/veil.py")
        with pytest.raises(VeilError, match="passphrase"):
            vb.load_account()


# ===========================================================================
# END-TO-END MOCK SERVER TEST
# ===========================================================================

import sys
sys.path.insert(0, '/home/claude/tempo-meter')


@pytest.mark.asyncio
async def test_e2e_mock_server_wire_format():
    """End-to-end: mock server issues 402, client parses and builds credentials.

    Does NOT open a real channel (no chain) — tests the HTTP wire format,
    challenge parsing, and credential building in a real HTTP round-trip.
    """
    from mock_server import MockMPPServer
    import httpx

    server = MockMPPServer(chain_id=42431, trust_all_vouchers=True)

    async with server.run() as base_url:
        async with httpx.AsyncClient() as client:
            # Step 1: GET without auth → expect 402
            r1 = await client.get(f"{base_url}/data")
            assert r1.status_code == 402
            assert "www-authenticate" in r1.headers
            assert 'intent="session"' in r1.headers["www-authenticate"]

            # Step 2: Parse the challenge
            resp_mock = type("R", (), {
                "status_code": 402,
                "headers": dict(r1.headers),
                "text": r1.text,
            })()
            challenge = parse_session_challenge(resp_mock)
            assert challenge["chain_id"] == 42431
            assert challenge["unit_price_usdc"] == Decimal("0.000025")
            assert challenge["recipient"] == "0x" + "ab" * 20

            # Step 3: Build a credential (simulate channel open + zero voucher)
            fake_channel_id = b"\x12" * 32
            test_key = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
            test_addr = Account.from_key(test_key).address

            from scripts.voucher import sign_voucher
            sig = sign_voucher(fake_channel_id, Decimal("0"), test_key, chain_id=42431)

            auth_header = _build_session_credential(
                challenge_id=challenge["id"],
                realm=challenge["realm"],
                channel_id=fake_channel_id,
                cumulative_usdc=Decimal("0"),
                signature=sig,
                sender_address=test_addr,
                chain_id=42431,
            )
            assert auth_header.startswith("Payment ")

            # Step 4: Retry with auth → expect 200
            r2 = await client.get(f"{base_url}/data", headers={"Authorization": auth_header})
            assert r2.status_code == 200
            body = r2.json()
            assert body["channel_id"] == "0x" + fake_channel_id.hex()

            # Step 5: Send a second voucher with non-zero cumulative
            sig2 = sign_voucher(fake_channel_id, Decimal("0.000025"), test_key, chain_id=42431)
            auth2 = _build_session_credential(
                challenge_id=challenge["id"],
                realm=challenge["realm"],
                channel_id=fake_channel_id,
                cumulative_usdc=Decimal("0.000025"),
                signature=sig2,
                sender_address=test_addr,
                chain_id=42431,
            )
            r3 = await client.get(f"{base_url}/data", headers={"Authorization": auth2})
            assert r3.status_code == 200


@pytest.mark.asyncio
async def test_e2e_server_challenge_format():
    """Verify 402 challenge fields match what parse_session_challenge expects."""
    from mock_server import MockMPPServer
    import httpx

    server = MockMPPServer(
        chain_id=42431,
        recipient="0x" + "cd" * 20,
        unit_price_usdc=Decimal("0.00005"),
    )
    async with server.run() as base_url:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{base_url}/data")

        resp_mock = type("R", (), {
            "status_code": 402,
            "headers": dict(r.headers),
            "text": r.text,
        })()
        challenge = parse_session_challenge(resp_mock)
        assert challenge["recipient"] == "0x" + "cd" * 20
        assert challenge["unit_price_usdc"] == Decimal("0.00005")
        assert challenge["chain_id"] == 42431
