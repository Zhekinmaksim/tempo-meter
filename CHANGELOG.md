# Changelog

## [0.1.0] — 2026-04

Initial release.

### Added
- `scripts/voucher.py` — EIP-712 cumulative voucher signing and verification
- `scripts/channel.py` — TempoStreamChannel open / top-up / close via web3.py
- `scripts/budget.py` — Three-tier spending limits (daily, per-channel, per-recipient)
- `scripts/journal.py` — Append-only JSONL audit log with today_summary / open_channels
- `scripts/mpp_client.py` — MPP session lifecycle: SessionContext, pay(), pay_and_close()
- `scripts/tempo_meter.py` — Full CLI: init, status, balance, channels, pay, config
- `scripts/veil_bridge.py` — Optional VEIL vault integration for encrypted key storage
- `SKILL.md` — Hermes skill frontmatter with session and HTTP 402 triggers
- CI on Python 3.10 / 3.11 / 3.12 (testnet only)
- 83 unit + integration tests, all offline except two e2e mock-server tests

### Architecture note
pympp v0.6.0 implements ChargeIntent only. SessionIntent is not yet in the SDK.
Session lifecycle is implemented directly against TempoStreamChannel via web3.py.
When pympp ships SessionIntent, mpp_client.py can delegate to it while keeping
the same external API.

### Known limitations
- Inbound payments (agent as server) not supported — v0.2
- Agent-to-agent (a2a) sessions not supported — v0.3
- Single currency per channel (USDC mainnet, pathUSD testnet)
