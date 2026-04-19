"""
mock_server.py — In-process mock MPP session 402 server for tests.

Starts a local HTTP server that:
  1. Returns 402 with a proper MPP session challenge on first request
  2. Verifies the Authorization voucher on retry
  3. Tracks cumulative payments per channel
  4. Supports /close endpoint to settle and "pay out"

Run as a pytest fixture or standalone:
    server = MockMPPServer(chain_id=42431, unit_price=Decimal("0.000025"))
    async with server.run() as base_url:
        # base_url = "http://127.0.0.1:<port>"
        response = await client.get(f"{base_url}/data")

Deliberately simple: no real chain interaction, no real EIP-712 verification.
Tests use this to verify the full wire format without touching testnet.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal

from aiohttp import web

# ---------------------------------------------------------------------------
# Server state
# ---------------------------------------------------------------------------

@dataclass
class ChannelRecord:
    channel_id: str
    sender: str
    deposit: Decimal
    cumulative: Decimal = Decimal("0")
    voucher_count: int = 0
    opened_at: float = field(default_factory=time.time)
    closed: bool = False
    settled: Decimal = Decimal("0")
    refunded: Decimal = Decimal("0")


class MockMPPServer:
    """Minimal MPP session server for integration tests.

    Does NOT verify EIP-712 signatures — that is tested in unit tests.
    Focuses on HTTP wire format: 402, Authorization parsing, receipts.
    """

    def __init__(
        self,
        chain_id: int = 42431,
        recipient: str = "0x" + "ab" * 20,
        currency: str = "0x20c0000000000000000000000000000000000000",
        unit_price_usdc: Decimal = Decimal("0.000025"),
        max_session_duration: int = 3600,
        secret_key: str = "test-server-secret",
        # If True, auto-accept any Authorization (skip signature check)
        trust_all_vouchers: bool = True,
    ) -> None:
        self.chain_id = chain_id
        self.recipient = recipient
        self.currency = currency
        self.unit_price = unit_price_usdc
        self.max_session_duration = max_session_duration
        self.secret_key = secret_key
        self.trust_all_vouchers = trust_all_vouchers

        self._channels: dict[str, ChannelRecord] = {}
        self._challenge_counter = 0
        self._app = self._build_app()

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("GET", "/data", self._handle_data)
        app.router.add_route("GET", "/stream", self._handle_stream)
        app.router.add_route("POST", "/close", self._handle_close)
        app.router.add_route("GET", "/channels", self._handle_channels)
        return app

    async def _handle_data(self, request: web.Request) -> web.Response:
        """Single-shot endpoint: returns 402 then data."""
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Payment "):
            return self._make_402_response()

        channel_id, cumulative = self._parse_auth(auth)
        if channel_id is None:
            return web.Response(status=400, text="Invalid Authorization header")

        rec = self._channels.get(channel_id)
        if rec is None:
            # First payment: register channel
            rec = ChannelRecord(
                channel_id=channel_id,
                sender="0x" + "ff" * 20,  # mock — real sender from voucher
                deposit=Decimal("1.00"),
            )
            self._channels[channel_id] = rec

        rec.cumulative = cumulative
        rec.voucher_count += 1

        return web.Response(
            status=200,
            text=json.dumps({
                "data": "mock response data",
                "channel_id": channel_id,
                "cumulative": str(cumulative),
            }),
            content_type="application/json",
            headers={"Payment-Receipt": f"mock-receipt-{rec.voucher_count}"},
        )

    async def _handle_stream(self, request: web.Request) -> web.StreamResponse:
        """Streaming endpoint: sends N chunks, each needing a voucher."""
        auth = request.headers.get("Authorization", "")
        chunks = int(request.query.get("chunks", "5"))
        price_per_chunk = self.unit_price * 50  # 50 tokens per chunk

        if not auth.startswith("Payment "):
            return self._make_402_response()

        channel_id, cumulative = self._parse_auth(auth)
        if channel_id is None:
            return web.Response(status=400, text="Bad Authorization")

        rec = self._channels.setdefault(
            channel_id,
            ChannelRecord(channel_id=channel_id, sender="0xMock", deposit=Decimal("1.00")),
        )
        rec.voucher_count += 1

        response = web.StreamResponse(
            status=200,
            headers={"Content-Type": "application/x-ndjson"},
        )
        await response.prepare(request)

        for i in range(chunks):
            chunk = json.dumps({
                "chunk": i,
                "text": f"token_{i * 50}_to_{(i+1)*50}",
                "cumulative_expected": str(cumulative + price_per_chunk * (i + 1)),
            })
            await response.write((chunk + "\n").encode())
            await asyncio.sleep(0.01)  # simulate streaming latency

        return response

    async def _handle_close(self, request: web.Request) -> web.Response:
        """Close a channel — settle and compute refund."""
        body = await request.json()
        channel_id = body.get("channel_id")
        final_cumulative = Decimal(str(body.get("cumulative", "0")))

        rec = self._channels.get(channel_id)
        if rec is None:
            return web.Response(status=404, text="Channel not found")

        if rec.closed:
            return web.Response(status=409, text="Channel already closed")

        rec.closed = True
        rec.settled = final_cumulative
        rec.refunded = rec.deposit - final_cumulative

        return web.Response(
            status=200,
            text=json.dumps({
                "status": "closed",
                "channel_id": channel_id,
                "settled": str(rec.settled),
                "refunded": str(rec.refunded),
            }),
            content_type="application/json",
        )

    async def _handle_channels(self, request: web.Request) -> web.Response:
        """Debug endpoint: list all channels."""
        return web.Response(
            status=200,
            text=json.dumps({
                cid: {
                    "cumulative": str(r.cumulative),
                    "voucher_count": r.voucher_count,
                    "closed": r.closed,
                    "settled": str(r.settled),
                }
                for cid, r in self._channels.items()
            }),
            content_type="application/json",
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_402_response(self) -> web.Response:
        import base64, json as _json
        self._challenge_counter += 1
        challenge_id = f"test-challenge-{self._challenge_counter}"

        # pympp requires realm + request (base64url-encoded JSON) in the header
        request_data = {
            "recipient": self.recipient,
            "currency": self.currency,
            "chain_id": str(self.chain_id),
            "cumulative_unit_price": str(self.unit_price),
            "max_session_duration": str(self.max_session_duration),
        }
        request_b64 = base64.urlsafe_b64encode(
            _json.dumps(request_data).encode()
        ).decode().rstrip("=")

        www_auth = (
            f'Payment id="{challenge_id}",'
            f' realm="mock.tempo-meter.test",'
            f' method="tempo",'
            f' intent="session",'
            f' request="{request_b64}"'
        )
        return web.Response(
            status=402,
            headers={
                "WWW-Authenticate": www_auth,
                "Cache-Control": "no-store",
            },
            text="Payment required",
        )

    def _parse_auth(self, auth: str) -> tuple[str | None, Decimal]:
        """Extract channel_id and cumulativeAmount from Authorization header."""
        import base64
        try:
            encoded = auth.removeprefix("Payment ").strip()
            # Add padding
            padded = encoded + "=" * (-len(encoded) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded))
            payload = decoded.get("payload", {})
            channel_id = payload.get("channelId", "")
            cumulative = Decimal(str(payload.get("cumulativeAmount", "0")))
            return channel_id, cumulative
        except Exception:
            return None, Decimal("0")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def run(self, host: str = "127.0.0.1", port: int = 0):
        """Start the server and yield its base URL.

        Uses port=0 for OS-assigned free port (safe for parallel tests).
        """
        runner = web.AppRunner(self._app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()

        # Get the actual port assigned
        actual_port = runner.addresses[0][1]
        base_url = f"http://{host}:{actual_port}"

        try:
            yield base_url
        finally:
            await runner.cleanup()
