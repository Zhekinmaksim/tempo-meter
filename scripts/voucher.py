"""
voucher.py — EIP-712 cumulative voucher signing for TempoStreamChannel.

All signing lives here. Every other module that needs a voucher goes through
this file so there is exactly one signing path.

Voucher type (per TempoStreamChannel spec):
    Voucher(bytes32 channelId, uint256 cumulativeAmount)

Domain:
    name: "TempoStreamChannel"
    version: "1"
    chainId: <4217 mainnet | 42431 testnet>
    verifyingContract: <escrow contract address>

Usage:
    from scripts.voucher import sign_voucher, verify_voucher

    sig = sign_voucher(channel_id, cumulative_usdc, private_key, chain_id)
    ok  = verify_voucher(channel_id, cumulative_usdc, sig, signer_addr, chain_id)
"""

from __future__ import annotations

from decimal import Decimal

from eth_account import Account
from eth_account.messages import encode_typed_data

# TempoStreamChannel escrow contract addresses (from pympp.ESCROW_CONTRACTS)
ESCROW_CONTRACTS: dict[int, str] = {
    4217: "0x33b901018174DDabE4841042ab76ba85D4e24f25",   # mainnet
    42431: "0xe1c4d3dce17BC111181DdF716F75Bae49e61a336",  # testnet (Moderato)
}

USDC_DECIMALS = 6
_USDC_UNIT = Decimal(10 ** USDC_DECIMALS)

# EIP-712 types — must match TempoStreamChannel.sol exactly
_MESSAGE_TYPES = {
    "Voucher": [
        {"name": "channelId", "type": "bytes32"},
        {"name": "cumulativeAmount", "type": "uint128"},
    ]
}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _escrow_address(chain_id: int) -> str:
    """Return the TempoStreamChannel address for the given chain, raise if unknown."""
    try:
        return ESCROW_CONTRACTS[chain_id]
    except KeyError:
        raise ValueError(
            f"Unknown chain_id {chain_id}. "
            f"Known: {list(ESCROW_CONTRACTS)}"
        ) from None


def _to_uint256(cumulative_usdc: Decimal) -> int:
    """Convert a Decimal USDC amount to uint256 (6 decimals, truncate)."""
    if cumulative_usdc < 0:
        raise ValueError(f"cumulative_usdc must be non-negative, got {cumulative_usdc}")
    return int(cumulative_usdc * _USDC_UNIT)


def _normalise_channel_id(channel_id: bytes | str) -> bytes:
    """Accept channel_id as bytes32 or 0x hex string, always return 32-byte bytes."""
    if isinstance(channel_id, str):
        s = channel_id.removeprefix("0x")
        if len(s) != 64:
            raise ValueError(
                f"channel_id hex string must be 64 chars (32 bytes), got {len(s)}"
            )
        return bytes.fromhex(s)
    if isinstance(channel_id, bytes):
        if len(channel_id) != 32:
            raise ValueError(
                f"channel_id bytes must be 32 bytes, got {len(channel_id)}"
            )
        return channel_id
    raise TypeError(f"channel_id must be bytes or str, got {type(channel_id)}")


def _build_signable(
    channel_id: bytes,
    cumulative_usdc: Decimal,
    chain_id: int,
) -> object:
    """Return the signable message for encode_typed_data."""
    domain = {
        "name": "Tempo Stream Channel",
        "version": "1",
        "chainId": chain_id,
        "verifyingContract": _escrow_address(chain_id),
    }
    message = {
        "channelId": channel_id,
        "cumulativeAmount": int(cumulative_usdc * _USDC_UNIT),
    }
    return encode_typed_data(
        domain_data=domain,
        message_types=_MESSAGE_TYPES,
        message_data=message,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def sign_voucher(
    channel_id: bytes | str,
    cumulative_usdc: Decimal,
    private_key: str | bytes,
    chain_id: int = 4217,
) -> str:
    """Sign a cumulative payment voucher with EIP-712.

    Args:
        channel_id: 32-byte channel ID as bytes or 0x-prefixed hex string.
        cumulative_usdc: Running total paid so far (Decimal, e.g. Decimal("0.05")).
        private_key: Wallet private key (hex string or bytes).
        chain_id: Tempo chain ID (default: 4217 mainnet, use 42431 for testnet).

    Returns:
        0x-prefixed hex signature string (65 bytes, EIP-712).

    Raises:
        ValueError: On invalid channel_id format or negative amount.
    """
    raw_id = _normalise_channel_id(channel_id)
    signable = _build_signable(raw_id, cumulative_usdc, chain_id)
    signed = Account.sign_message(signable, private_key=private_key)
    return signed.signature.hex() if isinstance(signed.signature, (bytes, bytearray)) \
        else signed.signature


def verify_voucher(
    channel_id: bytes | str,
    cumulative_usdc: Decimal,
    signature: str | bytes,
    signer_address: str,
    chain_id: int = 4217,
) -> bool:
    """Verify an EIP-712 voucher signature via ecrecover.

    Args:
        channel_id: 32-byte channel ID as bytes or 0x-prefixed hex string.
        cumulative_usdc: Cumulative amount claimed in the voucher.
        signature: 65-byte signature as hex string or bytes.
        signer_address: Expected signer (channel sender) address.
        chain_id: Tempo chain ID.

    Returns:
        True if the signature was produced by signer_address, False otherwise.
    """
    raw_id = _normalise_channel_id(channel_id)
    signable = _build_signable(raw_id, cumulative_usdc, chain_id)
    try:
        recovered = Account.recover_message(signable, signature=signature)
        return recovered.lower() == signer_address.lower()
    except Exception:
        return False


def voucher_to_payload(
    channel_id: bytes | str,
    cumulative_usdc: Decimal,
    signature: str,
    chain_id: int = 4217,
) -> dict:
    """Build the MPP credential payload dict for the Authorization header.

    Returns a dict matching the MPP wire format 'payload' field:
        {
            "channelId": "0x...",
            "cumulativeAmount": "0.050000",
            "signature": "0x..."
        }
    """
    raw_id = _normalise_channel_id(channel_id)
    return {
        "channelId": "0x" + raw_id.hex(),
        "cumulativeAmount": f"{cumulative_usdc:.{USDC_DECIMALS}f}",
        "signature": signature if signature.startswith("0x") else "0x" + signature,
    }
