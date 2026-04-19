# SHOWCASE_POST.md — tempo-meter launch materials

Paste-ready text for Nous Research Discord and Twitter.
Screenshots to capture are listed inline.

---

## Nous Research Discord — #community-projects-showcase

**Title:** `tempo-meter — agents that stream stablecoin payments per token`

---

**Post body:**

Hey everyone 👋

Shipping **tempo-meter** — a Hermes skill that gives your agent a streaming payment channel on Tempo.

**What it does:**
Your agent hits a metered API (LLM inference, data feeds, anything usage-based). The server responds with `402 Payment Required`. tempo-meter opens a `TempoStreamChannel`, signs EIP-712 vouchers in microseconds for each chunk, and closes the channel when done — automatically refunding the unused deposit.

**The numbers:**
- $1.00 deposit, 10,000-token streaming response
- 200 vouchers signed off-chain (~50μs each, zero RPC calls during inference)
- Two on-chain transactions total: open + close
- $0.75 refunded automatically

Try doing this with x402 or one-shot charges. Each token = one on-chain settle. Latency dominates. Sessions make metered billing practical.

**Install:**
```
hermes skills install Zhekinmaksim/tempo-meter
python scripts/tempo_meter.py init --network testnet
```

**vs. hermes-payguard** (shoutout to @nativ3ai — excellent skill):
payguard = Base + x402 + one-shot charges. Use it for discrete API calls.
tempo-meter = Tempo + MPP sessions + streaming. Different scenario, different primitive. They complement each other.

**Optional:** pairs with my other skill [hermes-veil](https://github.com/Zhekinmaksim/hermes-veil) for encrypted key storage — set `wallet_backend: veil` and your private key never touches disk in plaintext.

Repo: https://github.com/Zhekinmaksim/tempo-meter

[SCREENSHOT 1: terminal showing `tempo_meter.py pay` output with settled/refunded]
[SCREENSHOT 2: Tempo explorer showing channel open + close TXs]
[SCREENSHOT 3: `tempo_meter.py status` showing daily spend summary]
[SCREENSHOT 4: `tempo_meter.py channels list` with open/closed channels]

---

## Twitter / X thread (5 tweets)

---

**Tweet 1/5 — Hook**

Your Hermes agent can now pay $0.000025 per LLM token.

$1 deposit. 10,000 tokens streaming. Two on-chain transactions.
$0.75 refunded automatically.

Introducing tempo-meter 🧵

[ATTACH: 1600×900 Dry Ink card — dark bg, large mono type:
"$1 deposit → 200 vouchers → $0.75 refunded"
subtitle: "tempo-meter · streaming payments for Hermes Agent"]

---

**Tweet 2/5 — What it does**

tempo-meter is a Hermes skill that handles MPP session payments on Tempo.

When your agent hits a 402 response with intent=session:
→ Opens TempoStreamChannel (deposit into escrow)
→ Signs EIP-712 vouchers for each chunk — off-chain, ~50μs
→ Closes channel → settles to server, refunds you

Zero chain ops during inference.

```
hermes skills install Zhekinmaksim/tempo-meter
python scripts/tempo_meter.py pay \
  --url https://api.example.com/inference \
  --max-deposit 1.00 --close-after
```

[ATTACH: terminal screenshot of the pay command output]

---

**Tweet 3/5 — Why sessions matter**

x402 and one-shot charges are wrong for streaming billing.

10,000-token response with per-token charges:
❌ 10,000 on-chain TXs
❌ 83 minutes of payment overhead
❌ Gas fees exceed API cost

MPP sessions:
✅ 1 deposit TX
✅ 200 voucher signatures in memory (~10ms total)
✅ 1 close TX
✅ Unused deposit refunded

The chain sees two transactions. The server sees 200 cryptographic proofs via ecrecover. No trust required.

---

**Tweet 4/5 — Comparison + context**

Real talk: @nativ3ai shipped hermes-payguard (Base + x402) and it's great for one-shot API calls. Use it.

tempo-meter is for a different scenario:
→ Tempo (not Base)
→ MPP sessions (not x402 charges)
→ Streaming / metered billing (not single requests)

They complement each other. Different chains, different primitives, different use cases.

Also optional: pair with hermes-veil for encrypted key storage.
github.com/Zhekinmaksim/hermes-veil

---

**Tweet 5/5 — Links + tags**

Repo: github.com/Zhekinmaksim/tempo-meter

83 tests, CI on Python 3.10/3.11/3.12, testnet smoke suite.
Mainnet-first design. MIT license.

@NousResearch @Teknium @TempoxyzHQ

---

## Screenshot checklist (capture before posting)

Run these on your VPS (46.146.128.173) connected to Moderato testnet:

```bash
# Screenshot 1: Full pay flow
python scripts/tempo_meter.py pay \
  --url https://[real-mpp-service]/inference \
  --max-deposit 1.00 --close-after

# Screenshot 2: Status after a session
python scripts/tempo_meter.py status

# Screenshot 3: Channel list
python scripts/tempo_meter.py channels list

# Screenshot 4: Tempo explorer
# open https://explore.testnet.tempo.xyz/tx/<open_tx_hash>
# open https://explore.testnet.tempo.xyz/tx/<close_tx_hash>
```

Terminal theme: dark background, monospace font, Dry Ink palette where possible.
Crop to show relevant output only. No raw key material visible.

## Twitter card image spec (1600×900, Dry Ink)

```
Background:  #1f1d1a  (warm ink)
Headline:    "tempo-meter"  —  Newsreader, 96pt, #f5f0e6
Subhead:     "$1 deposit  →  200 vouchers  →  $0.75 refunded"
             Geist Mono, 36pt, #f5f0e6
Rule:        1px horizontal line, #8a3a2c (accent red), 80% width
Footer left: "github.com/Zhekinmaksim/tempo-meter"  Geist Mono 24pt
Footer right: "Hermes Agent · Tempo · MPP sessions"  Geist Mono 24pt, muted
```
