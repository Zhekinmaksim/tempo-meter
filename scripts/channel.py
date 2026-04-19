"""
channel.py — TempoStreamChannel on-chain operations.

Handles deposit (open), top-up, and close (settle + refund) against the
TempoStreamChannel escrow contract deployed on Tempo mainnet and testnet.

NOTE: pympp v0.6.0 does not implement SessionIntent. This module talks to
the contract directly via web3.py using a hand-built ABI derived from the
reference implementation at:
  https://github.com/tempoxyz/tempo/blob/main/tips/ref-impls/src/TempoStreamChannel.sol

ABI VERIFICATION NOTE (known unknown #2 from PROJECT_PLAN.md §12):
The function signatures below match what the plan documents. Before any
mainnet use, verify against the deployed contract ABI using:
  cast abi-decode or cast interface <contract_address> --rpc-url <rpc>
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

from eth_account import Account
from eth_account.signers.local import LocalAccount
from web3 import Web3
from web3.contract import Contract

# ---------------------------------------------------------------------------
# Network constants (from pympp._defaults, cross-verified)
# ---------------------------------------------------------------------------

CHAIN_ID_MAINNET = 4217
CHAIN_ID_TESTNET = 42431

RPC_URLS: dict[int, str] = {
    CHAIN_ID_MAINNET: "https://rpc.tempo.xyz",
    CHAIN_ID_TESTNET: "https://rpc.moderato.tempo.xyz",
}

ESCROW_CONTRACTS: dict[int, str] = {
    CHAIN_ID_MAINNET: "0x33b901018174DDabE4841042ab76ba85D4e24f25",
    CHAIN_ID_TESTNET: "0xe1c4d3dce17BC111181DdF716F75Bae49e61a336",
}

# USDC contract on Tempo (from pympp._defaults.USDC)
# Testnet uses pathUSD (PATH_USD) as default currency
USDC_MAINNET = "0x20C000000000000000000000b9537d11c60E8b50"
PATH_USD = "0x20c0000000000000000000000000000000000000"

DEFAULT_CURRENCIES: dict[int, str] = {
    CHAIN_ID_MAINNET: USDC_MAINNET,
    CHAIN_ID_TESTNET: PATH_USD,
}

USDC_DECIMALS = 6
_USDC_UNIT = Decimal(10 ** USDC_DECIMALS)

# ---------------------------------------------------------------------------
# TempoStreamChannel ABI
# Derived from reference implementation. Verify with `cast interface` before mainnet.
# ---------------------------------------------------------------------------

STREAM_CHANNEL_ABI: list[dict] = [
    # open(address payee, address token, uint128 deposit, bytes32 salt, address authorizedSigner)
    {
        "name": "open",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "payee", "type": "address"},
            {"name": "token", "type": "address"},
            {"name": "deposit", "type": "uint128"},
            {"name": "salt", "type": "bytes32"},
            {"name": "authorizedSigner", "type": "address"},
        ],
        "outputs": [{"name": "channelId", "type": "bytes32"}],
    },
    # topUp(bytes32 channelId, uint256 additionalDeposit)
    {
        "name": "topUp",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "channelId", "type": "bytes32"},
            {"name": "additionalDeposit", "type": "uint256"},
        ],
        "outputs": [],
    },
    # settle(bytes32 channelId, uint128 cumulativeAmount, bytes signature) — called by server
    {
        "name": "settle",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "channelId", "type": "bytes32"},
            {"name": "cumulativeAmount", "type": "uint128"},
            {"name": "signature", "type": "bytes"},
        ],
        "outputs": [],
    },
    # close(bytes32 channelId, uint128 cumulativeAmount, bytes signature) — called by server
    {
        "name": "close",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "channelId", "type": "bytes32"},
            {"name": "cumulativeAmount", "type": "uint128"},
            {"name": "signature", "type": "bytes"},
        ],
        "outputs": [],
    },
    # requestClose(bytes32 channelId) — called by client to start grace period
    {
        "name": "requestClose",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "channelId", "type": "bytes32"}],
        "outputs": [],
    },
    # withdraw(bytes32 channelId) — called by client after grace period
    {
        "name": "withdraw",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [{"name": "channelId", "type": "bytes32"}],
        "outputs": [],
    },
    # channels(bytes32) — public mapping getter
    {
        "name": "channels",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "channelId", "type": "bytes32"}],
        "outputs": [
            {"name": "payer", "type": "address"},
            {"name": "payee", "type": "address"},
            {"name": "token", "type": "address"},
            {"name": "authorizedSigner", "type": "address"},
            {"name": "deposit", "type": "uint128"},
            {"name": "settled", "type": "uint128"},
            {"name": "closeRequestedAt", "type": "uint64"},
            {"name": "finalized", "type": "bool"},
        ],
    },
    # ChannelOpened event
    {
        "name": "ChannelOpened",
        "type": "event",
        "inputs": [
            {"name": "channelId", "type": "bytes32", "indexed": True},
            {"name": "sender", "type": "address", "indexed": True},
            {"name": "recipient", "type": "address", "indexed": True},
            {"name": "currency", "type": "address", "indexed": False},
            {"name": "depositAmount", "type": "uint256", "indexed": False},
        ],
    },
    # ChannelClosed event
    {
        "name": "ChannelClosed",
        "type": "event",
        "inputs": [
            {"name": "channelId", "type": "bytes32", "indexed": True},
            {"name": "settled", "type": "uint256", "indexed": False},
            {"name": "refunded", "type": "uint256", "indexed": False},
        ],
    },
]

# TIP-20 approve ABI (needed before open/topUp)
TIP20_APPROVE_ABI: list[dict] = [
    {
        "name": "approve",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "spender", "type": "address"},
            {"name": "amount", "type": "uint256"},
        ],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "allowance",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ChannelState:
    channel_id: bytes          # bytes32
    sender: str                # checksummed address
    recipient: str             # checksummed address
    deposit: Decimal           # USDC amount
    last_settled: Decimal      # USDC amount (cumulative settled so far)
    is_open: bool
    opened_at: float = field(default_factory=time.time)  # unix timestamp

    @property
    def channel_id_hex(self) -> str:
        return "0x" + self.channel_id.hex()

    @property
    def available(self) -> Decimal:
        return self.deposit - self.last_settled


@dataclass
class CloseResult:
    channel_id: bytes
    settled: Decimal    # amount paid to recipient
    refunded: Decimal   # amount returned to sender
    tx_hash: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _usdc_to_uint(amount: Decimal) -> int:
    return int(amount * _USDC_UNIT)


def _uint_to_usdc(raw: int) -> Decimal:
    return Decimal(raw) / _USDC_UNIT


def _get_rpc(chain_id: int, rpc_url: str | None) -> str:
    if rpc_url:
        return rpc_url
    url = RPC_URLS.get(chain_id)
    if not url:
        raise ValueError(f"Unknown chain_id {chain_id}. Pass rpc_url explicitly.")
    return url


def _get_currency(chain_id: int, currency: str | None) -> str:
    if currency:
        return currency
    c = DEFAULT_CURRENCIES.get(chain_id)
    if not c:
        raise ValueError(f"Unknown chain_id {chain_id}. Pass currency explicitly.")
    return c


# ---------------------------------------------------------------------------
# ChannelManager — main API
# ---------------------------------------------------------------------------

class ChannelManager:
    """Manage TempoStreamChannel lifecycle: open, top-up, close, query.

    Args:
        account: eth_account LocalAccount for signing transactions.
        chain_id: Tempo chain ID (4217 mainnet, 42431 testnet).
        rpc_url: Override RPC endpoint (auto-resolved from chain_id if omitted).
        currency: Override token contract address (USDC/pathUSD auto-resolved).

    Example:
        from eth_account import Account
        from scripts.channel import ChannelManager
        from decimal import Decimal

        acct = Account.from_key("0x...")
        mgr = ChannelManager(acct, chain_id=42431)
        state = mgr.open("0xRecipient...", Decimal("0.50"))
        # ... sign vouchers ...
        result = mgr.close(state.channel_id, Decimal("0.12"), voucher_sig)
    """

    def __init__(
        self,
        account: LocalAccount,
        chain_id: int = CHAIN_ID_MAINNET,
        rpc_url: str | None = None,
        currency: str | None = None,
    ) -> None:
        self.account = account
        self.chain_id = chain_id
        self.rpc_url = _get_rpc(chain_id, rpc_url)
        self.currency = _get_currency(chain_id, currency)

        escrow_addr = ESCROW_CONTRACTS.get(chain_id)
        if not escrow_addr:
            raise ValueError(f"No escrow contract known for chain_id {chain_id}")
        self.escrow_address = Web3.to_checksum_address(escrow_addr)

        self.w3 = Web3(Web3.HTTPProvider(self.rpc_url))
        self._escrow: Contract = self.w3.eth.contract(
            address=self.escrow_address,
            abi=STREAM_CHANNEL_ABI,
        )
        self._token: Contract = self.w3.eth.contract(
            address=Web3.to_checksum_address(self.currency),
            abi=TIP20_APPROVE_ABI,
        )

    # ------------------------------------------------------------------
    # Internal TX helpers
    # ------------------------------------------------------------------

    def _get_nonce(self) -> int:
        # Use standard eth_getTransactionCount — pytempo Nonce precompile
        # may have different ABI on testnet vs mainnet.
        return self.w3.eth.get_transaction_count(self.account.address, 'pending')

    def _build_and_send(self, calls: tuple) -> str:
        from pytempo import TempoTransaction
        gas_price = self.w3.eth.gas_price
        nonce = self._get_nonce()
        tx = TempoTransaction.create(
            chain_id=self.chain_id,
            gas_limit=1_500_000,
            max_fee_per_gas=gas_price,
            max_priority_fee_per_gas=gas_price,
            nonce=nonce,
            nonce_key=0,
            fee_token=Web3.to_checksum_address(self.currency),
            calls=calls,
        )
        signed = tx.sign(self.account.key.hex())
        raw = "0x" + signed.encode().hex()
        result = self.w3.provider.make_request("eth_sendRawTransaction", [raw])
        if "error" in result:
            raise RuntimeError(f"Transaction failed: {result['error']}")
        return result["result"]

    def _wait(self, tx_hash: str, timeout: int = 30) -> dict:
        """Wait for transaction receipt (raises on timeout or revert)."""
        receipt = self.w3.eth.wait_for_transaction_receipt(
            bytes.fromhex(tx_hash.lstrip("0x")), timeout=timeout
        )
        if receipt["status"] != 1:
            raise RuntimeError(f"Transaction reverted: {tx_hash}")
        return dict(receipt)

    # ------------------------------------------------------------------
    # Token approval
    # ------------------------------------------------------------------

    def ensure_approval(self, amount: Decimal) -> Optional[str]:
        """Approve the escrow contract to spend `amount` tokens if needed.

        Returns tx_hash if an approval transaction was sent, None if already approved.
        """
        raw_amount = _usdc_to_uint(amount)
        current = self._token.functions.allowance(
            self.account.address, self.escrow_address
        ).call()
        if current >= raw_amount:
            return None  # already approved

        from pytempo.contracts import TIP20 as _TIP20
        from pytempo import Call as _TC
        approve_call = _TIP20(Web3.to_checksum_address(self.currency)).approve(
            spender=self.escrow_address, amount=raw_amount
        )
        tx_hash = self._build_and_send((approve_call,))
        self._wait(tx_hash)
        return tx_hash

    def balance(self) -> Decimal:
        """Return current token balance of the signer wallet."""
        raw = self._token.functions.balanceOf(self.account.address).call()
        return _uint_to_usdc(raw)

    # ------------------------------------------------------------------
    # Channel lifecycle
    # ------------------------------------------------------------------

    def open(self, recipient: str, deposit: Decimal) -> ChannelState:
        """Open a payment channel by depositing into escrow.

        Automatically calls approve() if the escrow allowance is insufficient.

        Args:
            recipient: Server wallet address (from MPP 402 challenge).
            deposit: USDC amount to lock in escrow.

        Returns:
            ChannelState with the new channel_id and metadata.
        """
        if deposit <= 0:
            raise ValueError(f"deposit must be positive, got {deposit}")

        recipient = Web3.to_checksum_address(recipient)
        raw_amount = _usdc_to_uint(deposit)

        self.ensure_approval(deposit)

        import os
        salt = os.urandom(32)
        calldata = self._escrow.encode_abi(
            abi_element_identifier="open",
            args=[
                Web3.to_checksum_address(recipient),
                Web3.to_checksum_address(self.currency),
                raw_amount,
                salt,
                Web3.to_checksum_address("0x0000000000000000000000000000000000000000"),
            ],
        )
        from pytempo import Call as _TC
        call = _TC.create(to=self.escrow_address, data=bytes.fromhex(calldata[2:]))
        tx_hash = self._build_and_send((call,))
        receipt = self._wait(tx_hash)
        channel_id = self._parse_channel_id(receipt, recipient)

        return ChannelState(
            channel_id=channel_id,
            sender=self.account.address,
            recipient=recipient,
            deposit=deposit,
            last_settled=Decimal("0"),
            is_open=True,
        )

    def top_up(self, channel_id: bytes, amount: Decimal) -> str:
        """Add more funds to an open channel. Returns tx_hash."""
        if amount <= 0:
            raise ValueError(f"amount must be positive, got {amount}")

        self.ensure_approval(amount)
        raw_amount = _usdc_to_uint(amount)

        calldata = self._escrow.encode_abi(abi_element_identifier="topUp", args=[channel_id, raw_amount])
        from pytempo import Call as _TC
        call = _TC.create(to=self.escrow_address, data=bytes.fromhex(calldata[2:]))
        tx_hash = self._build_and_send((call,))
        self._wait(tx_hash)
        return tx_hash

    def close(
        self,
        channel_id: bytes,
        cumulative_amount: Decimal,
        signature: str | bytes,
    ) -> CloseResult:
        """Close the channel and settle the final balance.

        The caller must provide the last signed voucher's cumulative amount and
        signature. The contract settles `cumulative_amount` to the recipient and
        refunds the rest to the sender.

        Args:
            channel_id: 32-byte channel ID.
            cumulative_amount: Total spent (from the final voucher).
            signature: EIP-712 voucher signature (hex string or bytes).

        Returns:
            CloseResult with settled/refunded amounts and tx_hash.
        """
        if isinstance(signature, str):
            sig_bytes = bytes.fromhex(signature.lstrip("0x"))
        else:
            sig_bytes = signature

        raw_cumulative = _usdc_to_uint(cumulative_amount)

        calldata = self._escrow.encode_abi(
            abi_element_identifier="close",
            args=[channel_id, raw_cumulative, sig_bytes],
        )
        from pytempo import Call as _TC
        call = _TC.create(to=self.escrow_address, data=bytes.fromhex(calldata[2:]))
        tx_hash = self._build_and_send((call,))
        receipt = self._wait(tx_hash)

        settled, refunded = self._parse_close_event(receipt)

        return CloseResult(
            channel_id=channel_id,
            settled=settled,
            refunded=refunded,
            tx_hash=tx_hash,
        )

    def get_channel(self, channel_id: bytes) -> ChannelState:
        """Query current on-chain channel state via channels() mapping getter."""
        result = self._escrow.functions.channels(channel_id).call()
        payer, payee, token, authorized_signer, deposit_raw, settled_raw, close_requested_at, finalized = result
        return ChannelState(
            channel_id=channel_id,
            sender=payer,
            recipient=payee,
            deposit=_uint_to_usdc(deposit_raw),
            last_settled=_uint_to_usdc(settled_raw),
            is_open=not finalized,
        )

    # ------------------------------------------------------------------
    # Event log parsing
    # ------------------------------------------------------------------

    def _parse_channel_id(self, receipt: dict, recipient: str) -> bytes:
        """Extract channelId from ChannelOpened event in receipt."""
        try:
            events = self._escrow.events.ChannelOpened().process_receipt(receipt)
            if events:
                return bytes(events[0]["args"]["channelId"])
        except Exception:
            pass

        # Fallback: extract first bytes32 topic from logs matching escrow address
        for log in receipt.get("logs", []):
            if log["address"].lower() == self.escrow_address.lower():
                topics = log.get("topics", [])
                if len(topics) >= 2:
                    raw = topics[1]
                    if isinstance(raw, (bytes, bytearray)):
                        return bytes(raw)
                    return bytes.fromhex(str(raw).lstrip("0x"))

        raise RuntimeError("Could not extract channelId from transaction receipt")

    def _parse_close_event(self, receipt: dict) -> tuple[Decimal, Decimal]:
        """Extract (settled, refunded) from ChannelClosed event."""
        try:
            events = self._escrow.events.ChannelClosed().process_receipt(receipt)
            if events:
                args = events[0]["args"]
                return _uint_to_usdc(args["settled"]), _uint_to_usdc(args["refunded"])
        except Exception:
            pass
        # Can't parse — return zeros; caller should use getChannel for ground truth
        return Decimal("0"), Decimal("0")
