#!/usr/bin/env python3
"""
demo_server.py — MPP session server with real EIP-712 verification.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from aiohttp import web
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3
from pytempo import TempoTransaction, Call
from scripts.channel import STREAM_CHANNEL_ABI, ESCROW_CONTRACTS
from web3 import Web3
from pytempo import TempoTransaction, Call
from scripts.channel import STREAM_CHANNEL_ABI, ESCROW_CONTRACTS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("demo_server")

CHAIN_IDS = {"mainnet": 4217, "testnet": 42431}

ESCROW_CONTRACTS = {
    4217:  "0x33b901018174DDabE4841042ab76ba85D4e24f25",
    42431: "0xe1c4d3dce17BC111181DdF716F75Bae49e61a336",
}

UNIT_PRICE_USDC = Decimal("0.000025")
TOKENS_PER_RESPONSE = 200
RESPONSE_COST = UNIT_PRICE_USDC * TOKENS_PER_RESPONSE

SESSION_LOG = Path("demo_sessions.jsonl")

_MESSAGE_TYPES = {
    "Voucher": [
        {"name": "channelId", "type": "bytes32"},
        {"name": "cumulativeAmount", "type": "uint256"},
    ]
}

_USDC_UNIT = Decimal(10 ** 6)


def _verify_voucher(channel_id_hex, cumulative_usdc, signature, chain_id):
    try:
        raw_id = bytes.fromhex(channel_id_hex.removeprefix("0x"))
        if len(raw_id) != 32:
            return None
        cumulative_uint = int(cumulative_usdc * _USDC_UNIT)
        domain = {
            "name": "TempoStreamChannel",
            "version": "1",
            "chainId": chain_id,
            "verifyingContract": ESCROW_CONTRACTS[chain_id],
        }
        signable = encode_typed_data(
            domain_data=domain,
            message_types=_MESSAGE_TYPES,
            message_data={"channelId": raw_id, "cumulativeAmount": cumulative_uint},
        )
        return Account.recover_message(signable, signature=signature)
    except Exception as e:
        log.debug("ecrecover failed: %s", e)
        return None


@dataclass
class Session:
    channel_id: str
    sender: str
    cumulative: Decimal = Decimal("0")
    vouchers: int = 0
    opened_at: float = field(default_factory=time.time)

    def log_entry(self, event, **kwargs):
        return {"ts": time.time(), "event": event, "channel_id": self.channel_id,
                "sender": self.sender, "cumulative": str(self.cumulative),
                "vouchers": self.vouchers, **kwargs}


class DemoServer:
    def __init__(self, chain_id, recipient_key=None):
        self.chain_id = chain_id
        self.realm = f"demo.tempo-meter.local:{chain_id}"
        self._sessions = {}
        self._challenge_n = 0
        if recipient_key:
            self._recipient = Account.from_key(recipient_key)
        else:
            self._recipient = Account.create()
            log.info("Demo recipient wallet: %s", self._recipient.address)
        self._app = self._build_app()

    @property
    def recipient_address(self):
        return self._recipient.address

    def _build_app(self):
        app = web.Application()
        app.router.add_route("GET",  "/inference", self._handle_inference)
        app.router.add_route("POST", "/inference", self._handle_inference)
        app.router.add_route("GET",  "/status",    self._handle_status)
        app.router.add_route("GET",  "/sessions",  self._handle_sessions)
        app.router.add_route("POST", "/close-channel", self._handle_close_channel)
        return app

    def _make_402(self):
        self._challenge_n += 1
        challenge_id = f"demo-{self.chain_id}-{self._challenge_n:06d}"
        request_data = {
            "recipient": self.recipient_address,
            "currency": "0x20c0000000000000000000000000000000000000",
            "chain_id": str(self.chain_id),
            "cumulative_unit_price": str(UNIT_PRICE_USDC),
            "max_session_duration": "3600",
            "suggestedDeposit": "0.50",
        }
        request_b64 = base64.urlsafe_b64encode(
            json.dumps(request_data).encode()
        ).decode().rstrip("=")
        www_auth = (
            f'Payment id="{challenge_id}",'
            f' realm="{self.realm}",'
            f' method="tempo",'
            f' intent="session",'
            f' request="{request_b64}"'
        )
        log.info("→ 402  challenge_id=%s", challenge_id)
        return web.Response(
            status=402,
            headers={"WWW-Authenticate": www_auth, "Cache-Control": "no-store"},
            text="Payment required",
        )

    def _parse_and_verify(self, auth_header):
        try:
            encoded = auth_header.removeprefix("Payment ").strip()
            padded = encoded + "=" * (-len(encoded) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded))
            payload = decoded.get("payload", {})
            channel_id = payload.get("channelId", "")
            cumulative = Decimal(str(payload.get("cumulativeAmount", "0")))
            signature = payload.get("signature", "")
            signer = _verify_voucher(channel_id, cumulative, signature, self.chain_id)
            return channel_id, cumulative, signer
        except Exception as e:
            log.debug("parse_and_verify error: %s", e)
            return None, Decimal("0"), None

    async def _handle_inference(self, request):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Payment "):
            return self._make_402()

        channel_id, cumulative, signer = self._parse_and_verify(auth)

        if channel_id is None or signer is None:
            log.warning("✗ invalid voucher (ecrecover failed)")
            return web.Response(status=402, text="Invalid payment credential")

        if channel_id not in self._sessions:
            if cumulative != Decimal("0"):
                return web.Response(status=402, text="First voucher must have cumulativeAmount=0")
            sess = Session(channel_id=channel_id, sender=signer)
            self._sessions[channel_id] = sess
            log.info("✓ session opened  channel=%.8s...  sender=%s", channel_id, signer)
            self._write_log(sess.log_entry("open"))
        else:
            sess = self._sessions[channel_id]
            if cumulative <= sess.cumulative and sess.vouchers > 0:
                return web.Response(status=402, text="Voucher cumulativeAmount must increase")
            if signer.lower() != sess.sender.lower():
                return web.Response(status=402, text="Voucher signer mismatch")

        delta = cumulative - sess.cumulative
        sess.cumulative = cumulative
        sess.vouchers += 1
        log.info("✓ voucher #%d  channel=%.8s...  Δ=%s  cumulative=%s",
                 sess.vouchers, channel_id, delta, cumulative)
        self._write_log(sess.log_entry("voucher", delta=str(delta)))

        import random
        words = ["streaming","payment","session","tempo","voucher",
                 "channel","escrow","cumulative","refund","settle",
                 "agent","wallet","mainnet","demo","hermes"]
        fake_tokens = " ".join(random.choices(words, k=TOKENS_PER_RESPONSE))

        receipt = base64.urlsafe_b64encode(json.dumps({
            "channelId": channel_id, "cumulativeAmount": str(cumulative),
            "tokensDelivered": TOKENS_PER_RESPONSE, "cost": str(RESPONSE_COST),
        }).encode()).decode().rstrip("=")

        return web.Response(
            status=200,
            text=json.dumps({"tokens": TOKENS_PER_RESPONSE, "cost_usdc": str(RESPONSE_COST),
                             "text": fake_tokens, "channel": channel_id,
                             "cumulative": str(cumulative)}),
            content_type="application/json",
            headers={"Payment-Receipt": receipt},
        )

    async def _handle_status(self, request):
        return web.Response(status=200, content_type="application/json",
            text=json.dumps({"status": "ok", "chain_id": self.chain_id,
                             "recipient": self.recipient_address,
                             "sessions": len(self._sessions),
                             "unit_price": str(UNIT_PRICE_USDC)}))

    async def _handle_sessions(self, request):
        return web.Response(status=200, content_type="application/json",
            text=json.dumps({cid: {"sender": s.sender, "cumulative": str(s.cumulative),
                                   "vouchers": s.vouchers,
                                   "age_s": round(time.time() - s.opened_at, 1)}
                             for cid, s in self._sessions.items()}))

    async def _handle_close_channel(self, request):
        body = await request.json()
        channel_id_hex = body.get("channel_id", "")
        if not channel_id_hex:
            return web.Response(status=400, text="channel_id required")
        try:
            from web3 import Web3
            from pytempo import TempoTransaction, Call
            from scripts.channel import STREAM_CHANNEL_ABI, ESCROW_CONTRACTS
            channel_id = bytes.fromhex(channel_id_hex.removeprefix("0x"))
            rpc_url = "https://rpc.moderato.tempo.xyz" if self.chain_id == 42431 else "https://rpc.tempo.xyz"
            w3 = Web3(Web3.HTTPProvider(rpc_url))
            escrow_addr = Web3.to_checksum_address(ESCROW_CONTRACTS[self.chain_id])
            escrow = w3.eth.contract(address=escrow_addr, abi=STREAM_CHANNEL_ABI)
            currency = Web3.to_checksum_address("0x20c0000000000000000000000000000000000000")
            calldata = escrow.encode_abi(abi_element_identifier="close", args=[channel_id, 0, b""])
            call = Call.create(to=escrow_addr, data=bytes.fromhex(calldata[2:]))
            nonce = w3.eth.get_transaction_count(self._recipient.address, "pending")
            gas_price = w3.eth.gas_price
            tx = TempoTransaction.create(
                chain_id=self.chain_id, gas_limit=1_500_000,
                max_fee_per_gas=gas_price, max_priority_fee_per_gas=gas_price,
                nonce=nonce, nonce_key=0, fee_token=currency, calls=(call,),
            )
            signed = tx.sign(self._recipient.key.hex())
            raw = "0x" + signed.encode().hex()
            result = w3.provider.make_request("eth_sendRawTransaction", [raw])
            if "error" in result:
                raise Exception(str(result["error"]))
            tx_hash = result["result"]
            log.info("✓ close() tx=%s", tx_hash[:20])
            return web.Response(status=200, content_type="application/json",
                text=json.dumps({"status": "closed", "tx_hash": tx_hash, "channel_id": channel_id_hex}))
        except Exception as e:
            log.error("close-channel error: %s", e)
            return web.Response(status=500, text=str(e))

    def _write_log(self, entry):
        with open(SESSION_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def run(self, host="127.0.0.1", port=8402):
        log.info("Starting demo MPP server on %s:%d", host, port)
        log.info("Chain: %s (id=%d)", "mainnet" if self.chain_id == 4217 else "testnet", self.chain_id)
        log.info("Recipient: %s", self.recipient_address)
        log.info("Unit price: %s USDC/token", UNIT_PRICE_USDC)
        log.info("Endpoints: GET/POST /inference  GET /status  GET /sessions")
        web.run_app(self._app, host=host, port=port, print=None)


def main():
    parser = argparse.ArgumentParser(description="tempo-meter demo MPP session server")
    parser.add_argument("--port", type=int, default=8402)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--chain", choices=["mainnet", "testnet"], default="testnet")
    parser.add_argument("--recipient-key", default=None)
    args = parser.parse_args()
    server = DemoServer(chain_id=CHAIN_IDS[args.chain], recipient_key=args.recipient_key)
    server.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
