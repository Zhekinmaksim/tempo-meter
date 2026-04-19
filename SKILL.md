---
name: tempo-meter
description: |
  Streaming micropayments on Tempo via MPP. Use when the agent encounters
  an HTTP 402 response with intent=session, when the user asks to pay for
  a metered API per-token or per-call, or when discussing streaming LLM
  inference billing. Opens a payment channel, signs cumulative EIP-712
  vouchers for each request, closes with automatic refund of unused deposit.
version: 0.1.0
author: Zhekinmaksim
license: MIT
homepage: https://github.com/Zhekinmaksim/tempo-meter

triggers:
  explicit_cues:
    - "pay per token"
    - "open a payment channel"
    - "metered API"
    - "streaming payment"
    - "MPP session"
    - "tempo session"
    - "тарификация по токенам"
    - "оплати запрос"
    - "открой платёжный канал"
  http_signals:
    - 'HTTP/* 402'
    - 'WWW-Authenticate: Payment'
    - 'intent="session"'

requires_tools: [terminal]
requires_skills: []
optional_skills: [veil]

required_environment_variables:
  - name: TEMPO_METER_RPC_URL
    description: Tempo network RPC endpoint
    default: https://rpc.mainnet.tempo.xyz
  - name: VEIL_MASTER_PASSPHRASE
    description: Required ONLY if wallet_backend=veil
    required: false
---

# tempo-meter

**Streaming micropayments on Tempo for Hermes Agent.**

Open a session, pay per token, close with refund.  
Three on-chain transactions. Thousands of API calls. Zero per-request chain ops.

---

## Quick start

```bash
# Install
hermes skills install Zhekinmaksim/tempo-meter

# Initialize wallet (testnet)
python scripts/tempo_meter.py init --network testnet

# Fund wallet (testnet only)
cast rpc tempo_fundAddress $(python scripts/tempo_meter.py status --address-only) \
  --rpc-url https://rpc.moderato.tempo.xyz

# Check balance
python scripts/tempo_meter.py balance

# Pay a metered endpoint (agent-facing)
python scripts/tempo_meter.py pay --url https://api.example.com/inference \
  --max-deposit 1.00
```

---

## Agent procedure

When the agent encounters an HTTP 402 with `intent="session"`:

1. Parse `WWW-Authenticate: Payment` header — extract `recipient`, `currency`,
   `chain_id`, `cumulative_unit_price`.
2. Check budget: `python scripts/tempo_meter.py status` — confirm daily cap not
   exceeded and per-channel max is sufficient.
3. Open channel: `python scripts/tempo_meter.py channels open <recipient> <deposit>`.
4. For each subsequent request to that server, sign a voucher with the running
   cumulative amount: handled automatically by `pay` command.
5. On session end (or `auto_close_after_idle_hours` timeout), close channel:
   `python scripts/tempo_meter.py channels close <channel-id>`.
6. Journal records open/vouchers/close. `status` shows daily spend.

---

## Configuration

`~/.tempo-meter/config.yaml`:

```yaml
network: mainnet            # mainnet | testnet
rpc_url: ~                  # auto-resolved from network if omitted

wallet_backend: file        # file | veil
wallet_path: ~/.tempo-meter/wallet.key

budget:
  daily_usdc_limit: 5.00
  per_channel_max_usdc: 1.00
  per_recipient_daily_usdc: 2.00

session:
  default_deposit_usdc: 0.50
  auto_close_after_idle_hours: 24

journal_path: ~/.tempo-meter/journal.jsonl
```

---

## Optional: encrypted wallet with VEIL

```bash
hermes skills install Zhekinmaksim/hermes-veil
# then set wallet_backend: veil in config
```

Key is decrypted only in-process, never written to disk in plaintext.

---

## References

- `references/sessions-explained.md` — why sessions beat one-shot charges
- `references/tempo-setup.md` — wallet, RPC, faucet
- `references/mpp-flow.md` — full HTTP 402 → session lifecycle
- `references/budget-model.md` — spending limits design
- `references/threat-model.md` — what this skill does and does not protect
