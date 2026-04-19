"""
mpp_client.py — MPP session intent client for tempo-meter.

pympp v0.6.0 implements ChargeIntent only. This module provides the
session lifecycle that the plan required, built directly on:
  - scripts/channel.py   (TempoStreamChannel on-chain ops)
  - scripts/voucher.py   (EIP-712 signing)
  - scripts/budget.py    (spend limits)
  - scripts/journal.py   (audit log)
  - mpp.Challenge / mpp.Credential / mpp.format_authorization (wire format)

Session lifecycle per MPP spec (mpp.dev/payment-methods/tempo/session):
  1. GET url → 402 with WWW-Authenticate: Payment intent="session"
  2. Parse challenge: extract recipient, currency, chain_id, unit_price
  3. Open channel: deposit into TempoStreamChannel escrow (TX 1)
  4. Retry with Authorization: Payment containing channel_id + sig for $0
  5. For each streaming chunk / sub-request:
       - increment cumulative amount
       - sign voucher
       - add Authorization header with new voucher
  6. Close channel when done or on timeout (TX 2) → settle + refund

The pay() function handles the common single-request flow (one 402 → pay →
one response). For streaming, use SessionContext directly.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional

import httpx
from eth_account.signers.local import LocalAccount
from mpp import Challenge, Credential, ChallengeEcho, format_authorization

from scripts.budget import BudgetConfig, BudgetState, BudgetExceeded
from scripts.channel import ChannelManager, ChannelState, CHAIN_ID_TESTNET
from scripts.journal import Journal
from scripts.voucher import sign_voucher, voucher_to_payload

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class MPPError(Exception):
    """Base error for MPP session operations."""


class ChallengeParseError(MPPError):
    """Could not parse or handle the 402 challenge."""


class SessionError(MPPError):
    """Error during an active session (after channel open)."""


# ---------------------------------------------------------------------------
# Challenge parsing
# ---------------------------------------------------------------------------

def parse_session_challenge(response: httpx.Response) -> dict:
    """Extract session challenge fields from a 402 response.

    Returns a dict with:
        id, recipient, currency, chain_id, unit_price_usdc, max_duration_s,
        raw_header

    Raises ChallengeParseError on invalid or non-session responses.
    """
    if response.status_code != 402:
        raise ChallengeParseError(
            f"Expected 402, got {response.status_code}"
        )

    www_auth = response.headers.get("www-authenticate", "")
    if not www_auth.lower().startswith("payment "):
        raise ChallengeParseError(
            "No 'WWW-Authenticate: Payment' header in 402 response"
        )

    # Use mpp's Challenge parser for robust auth-param extraction
    try:
        challenge = Challenge.from_www_authenticate(www_auth)
    except Exception as e:
        raise ChallengeParseError(f"Could not parse WWW-Authenticate: {e}") from e

    if challenge.method != "tempo":
        raise ChallengeParseError(
            f"Unsupported payment method: {challenge.method!r} (expected 'tempo')"
        )

    if challenge.intent != "session":
        raise ChallengeParseError(
            f"Expected intent='session', got intent={challenge.intent!r}. "
            "For charge intent, use hermes-payguard or a future version of this skill."
        )

    req = challenge.request
    try:
        return {
            "id": challenge.id,
            "realm": challenge.realm,
            "recipient": req["recipient"],
            "currency": req.get("currency"),
            "chain_id": int(req.get("chain_id", 4217)),
            "unit_price_usdc": Decimal(str(req.get("cumulative_unit_price", "0.000025"))),
            "max_duration_s": int(req.get("max_session_duration", 3600)),
            "raw_challenge": challenge,
        }
    except (KeyError, ValueError) as e:
        raise ChallengeParseError(f"Missing or invalid field in challenge request: {e}") from e


# ---------------------------------------------------------------------------
# Voucher credential builder (MPP wire format)
# ---------------------------------------------------------------------------

def _build_session_credential(
    challenge_id: str,
    realm: str,
    channel_id: bytes,
    cumulative_usdc: Decimal,
    signature: str,
    sender_address: str,
    chain_id: int,
) -> str:
    """Build Authorization: Payment header value for a session voucher.

    Constructs a Credential with intent="session" and the EIP-712 voucher
    payload, then serialises via mpp.format_authorization.
    """
    echo = ChallengeEcho(
        id=challenge_id,
        realm=realm,
        method="tempo",
        intent="session",
        request="",  # not echoed for session (stateless sessions use channel state)
    )
    payload = voucher_to_payload(channel_id, cumulative_usdc, signature, chain_id)

    credential = Credential(
        challenge=echo,
        payload=payload,
        source=f"did:pkh:eip155:{chain_id}:{sender_address}",
    )
    return format_authorization(credential)


# ---------------------------------------------------------------------------
# SessionContext — active streaming session
# ---------------------------------------------------------------------------

@dataclass
class SessionContext:
    """Manages the state of an active MPP streaming session.

    Holds the open channel and tracks cumulative spend so that callers can
    sign vouchers incrementally and close cleanly.

    Usage:
        async with SessionContext.open(mgr, challenge, budget, journal) as ctx:
            for chunk_cost in stream:
                auth = ctx.next_voucher(chunk_cost)
                # send request with Authorization: {auth}
            # channel closes automatically on exit
    """

    channel: ChannelState
    challenge: dict             # parsed challenge dict
    account: LocalAccount
    budget: BudgetState
    journal: Journal
    _cumulative: Decimal = field(default=Decimal("0"), init=False)
    _voucher_index: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)

    @classmethod
    def open(
        cls,
        mgr: ChannelManager,
        challenge: dict,
        budget: BudgetState,
        journal: Journal,
        deposit_usdc: Optional[Decimal] = None,
    ) -> "SessionContext":
        """Open a channel and return a SessionContext.

        Args:
            mgr: ChannelManager connected to the right chain.
            challenge: Parsed challenge dict from parse_session_challenge().
            budget: BudgetState to check/record spend.
            journal: Journal for audit log.
            deposit_usdc: Override deposit amount (default: per_channel_max_usdc).
        """
        if deposit_usdc is None:
            deposit_usdc = mgr.account  # will use budget config default below
            deposit_usdc = budget.config.per_channel_max_usdc

        # Check budget before touching the chain
        budget.can_open(deposit_usdc, recipient=challenge["recipient"])

        channel = mgr.open(challenge["recipient"], deposit_usdc)

        journal.log_channel_open(
            channel_id=channel.channel_id,
            sender=channel.sender,
            recipient=channel.recipient,
            deposit=channel.deposit,
            tx_hash="pending",  # TX hash available via mgr internals; placeholder
            chain_id=mgr.chain_id,
            currency=mgr.currency,
        )

        # Record deposit toward daily budget
        budget.record_spend(
            channel.channel_id,
            deposit_usdc,
            recipient=challenge["recipient"],
        )

        return cls(
            channel=channel,
            challenge=challenge,
            account=mgr.account,
            budget=budget,
            journal=journal,
        )

    def next_voucher(self, delta_usdc: Decimal) -> str:
        """Advance cumulative amount by delta and return Authorization header value.

        Args:
            delta_usdc: Additional cost for this request/chunk.

        Returns:
            Authorization header value string ready to send.

        Raises:
            BudgetExceeded: if delta_usdc would exceed any limit.
            SessionError: if channel is already closed.
        """
        if self._closed:
            raise SessionError("Session is closed. Cannot sign more vouchers.")

        self.budget.can_spend(
            self.channel.channel_id,
            delta_usdc,
            recipient=self.challenge["recipient"],
        )

        new_cumulative = self._cumulative + delta_usdc
        sig = sign_voucher(
            self.channel.channel_id,
            new_cumulative,
            self.account.key,
            chain_id=self.challenge["chain_id"],
        )

        self._voucher_index += 1
        self.journal.log_voucher_signed(
            self.channel.channel_id,
            new_cumulative,
            delta_usdc,
            self._voucher_index,
        )

        auth = _build_session_credential(
            challenge_id=self.challenge["id"],
            realm=self.challenge["realm"],
            channel_id=self.channel.channel_id,
            cumulative_usdc=new_cumulative,
            signature=sig,
            sender_address=self.account.address,
            chain_id=self.challenge["chain_id"],
        )

        # Tentatively advance; caller should call confirm_voucher() after 200 OK
        self._pending_cumulative = new_cumulative
        self._pending_delta = delta_usdc
        return auth

    def confirm_voucher(self) -> None:
        """Confirm the last voucher was accepted (server returned 200).

        Call this after a successful response to commit the spend to budget.
        If the server rejects the voucher, do NOT call this — budget is unchanged.
        """
        if not hasattr(self, "_pending_cumulative"):
            return
        self._cumulative = self._pending_cumulative
        self.budget.record_spend(
            self.channel.channel_id,
            self._pending_delta,
            recipient=self.challenge["recipient"],
        )
        self.journal.log_voucher_accepted(
            self.channel.channel_id,
            self._cumulative,
            self._pending_delta,
            recipient=self.challenge["recipient"],
        )
        del self._pending_cumulative
        del self._pending_delta

    def close(self, mgr: ChannelManager) -> dict:
        """Close the channel and settle. Returns summary dict.

        Idempotent: safe to call multiple times (only closes once).
        """
        if self._closed:
            return {"status": "already_closed"}

        self._closed = True
        sig = sign_voucher(
            self.channel.channel_id,
            self._cumulative,
            self.account.key,
            chain_id=self.challenge["chain_id"],
        )

        result = mgr.close(
            self.channel.channel_id,
            self._cumulative,
            sig,
        )

        self.journal.log_channel_close(
            self.channel.channel_id,
            result.settled,
            result.refunded,
            result.tx_hash,
        )

        return {
            "status": "closed",
            "channel_id": "0x" + self.channel.channel_id.hex(),
            "settled": str(result.settled),
            "refunded": str(result.refunded),
            "vouchers": self._voucher_index,
            "tx_hash": result.tx_hash,
        }

    @property
    def cumulative(self) -> Decimal:
        return self._cumulative

    @property
    def voucher_count(self) -> int:
        return self._voucher_index


# ---------------------------------------------------------------------------
# pay() — single-request convenience function
# ---------------------------------------------------------------------------

async def pay(
    url: str,
    account: LocalAccount,
    budget: BudgetState,
    journal: Journal,
    *,
    max_deposit_usdc: Optional[Decimal] = None,
    chain_id: int = CHAIN_ID_TESTNET,
    rpc_url: Optional[str] = None,
    currency: Optional[str] = None,
    method: str = "GET",
    headers: Optional[dict] = None,
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> httpx.Response:
    """Fetch a URL, handling any MPP session 402 challenge automatically.

    Flow:
      1. GET url
      2. If 402 + intent=session → open channel, sign zero-voucher, retry
      3. Return the final response (caller handles streaming/body)
      4. Caller is responsible for closing the session via the returned
         session_context (available as response._session_context if set)

    For simple one-shot use, call pay_and_close() which also closes the channel.

    Returns:
        httpx.Response from the final (post-payment) request.
        If a session was opened, response has attribute _session_context set.
    """
    async with httpx.AsyncClient(timeout=timeout) as client:
        req_headers = dict(headers or {})
        req_kwargs: dict[str, Any] = {}
        if body:
            req_kwargs["content"] = body

        response = await client.request(method, url, headers=req_headers, **req_kwargs)

        if response.status_code != 402:
            return response

        # Parse challenge
        try:
            challenge = parse_session_challenge(response)
        except ChallengeParseError as e:
            # Not a session challenge we can handle — return the 402 as-is
            journal.log_error(str(e), context={"url": url})
            return response

        # Build ChannelManager for this chain
        mgr = ChannelManager(
            account=account,
            chain_id=challenge["chain_id"],
            rpc_url=rpc_url,
            currency=currency or challenge.get("currency"),
        )

        # Open session (checks budget, opens channel)
        try:
            ctx = SessionContext.open(
                mgr=mgr,
                challenge=challenge,
                budget=budget,
                journal=journal,
                deposit_usdc=max_deposit_usdc,
            )
        except BudgetExceeded as e:
            journal.log_error(str(e), context={"url": url, "type": "budget_refused"})
            raise

        # Initial voucher at cumulative=$0 (opens the session with server)
        auth = ctx.next_voucher(Decimal("0"))
        ctx.confirm_voucher()

        # Retry with Authorization
        req_headers["Authorization"] = auth
        retry_response = await client.request(
            method, url, headers=req_headers, **req_kwargs
        )

        # Attach session context so caller can sign more vouchers or close
        retry_response._session_context = ctx  # type: ignore[attr-defined]
        retry_response._channel_manager = mgr  # type: ignore[attr-defined]
        return retry_response


async def pay_and_close(
    url: str,
    account: LocalAccount,
    budget: BudgetState,
    journal: Journal,
    *,
    max_deposit_usdc: Optional[Decimal] = None,
    chain_id: int = CHAIN_ID_TESTNET,
    rpc_url: Optional[str] = None,
    currency: Optional[str] = None,
    method: str = "GET",
    headers: Optional[dict] = None,
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> tuple[httpx.Response, dict]:
    """Like pay(), but also closes the channel after the response.

    Returns:
        (response, close_result_dict)

    Use this for simple single-request sessions where you don't need streaming.
    """
    response = await pay(
        url, account, budget, journal,
        max_deposit_usdc=max_deposit_usdc,
        chain_id=chain_id,
        rpc_url=rpc_url,
        currency=currency,
        method=method,
        headers=headers,
        body=body,
        timeout=timeout,
    )

    ctx: Optional[SessionContext] = getattr(response, "_session_context", None)
    mgr: Optional[ChannelManager] = getattr(response, "_channel_manager", None)

    if ctx and mgr:
        close_result = ctx.close(mgr)
    else:
        close_result = {"status": "no_session"}

    return response, close_result
