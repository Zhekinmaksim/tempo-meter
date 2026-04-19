# Why sessions beat one-shot charges for streaming APIs

This document explains the payment model in `tempo-meter` and why it exists.

---

## The problem with one-shot charges

Every existing Hermes payment skill (as of April 2026) uses **charge intent**:
the agent makes one on-chain payment and gets one API response. This works fine
for discrete actions — generate an image, run a search, look up a price.

It fails for anything metered:

**Option A — pay per token, one-shot each time:**
- 10,000-token response = 10,000 on-chain transactions
- At 500ms finality per TX, that's 83 minutes of payment overhead for a 30-second response
- Gas fees on every TX even at sub-cent rates add up to more than the API cost

**Option B — pay a large lump sum upfront:**
- Over-pay by design; refunds require another transaction
- Server sees full deposit regardless of actual usage
- No streaming: server waits for payment confirmation before starting

Neither option is acceptable for streaming LLM inference, real-time data feeds,
or any API billed by usage units smaller than a request.

---

## What MPP sessions do differently

An MPP session separates **deposit** (on-chain) from **billing** (off-chain):

```
TX 1: deposit $1.00 into escrow
         ↓
Token 1 → sign voucher: cumulative=$0.000025 → server ecrecover → send chunk
Token 2 → sign voucher: cumulative=$0.000050 → server ecrecover → send chunk
...
Token N → sign voucher: cumulative=$0.25
         ↓
TX 2: close — server gets $0.25, you get $0.75 back
```

**Voucher signing is pure off-chain cryptography.** `eth_account` signs an
EIP-712 message in microseconds. The server verifies with `ecrecover` in
microseconds. No RPC call. No mempool. No wait.

The chain only sees:
1. Channel open (deposit)
2. Channel close (settle + refund)

Everything in between is: `sign → send → verify → respond`.

---

## The math for a 10,000-token session

| Approach | On-chain TXs | Chain time | Cost overhead |
|----------|-------------|------------|---------------|
| One-shot per token | 10,000 | ~83 min | high |
| Lump-sum upfront | 2 | ~1 sec | overpay risk |
| **MPP session (tempo-meter)** | **2** | **~1 sec** | **none** |

With `tempo-meter`, 10,000 tokens of streaming response costs:
- 1 channel open TX + 1 channel close TX
- ~200 voucher signatures (one per chunk, batched at 50 tokens each)
- Zero chain latency during inference

---

## How ecrecover enables trustless off-chain billing

The server doesn't need to call the chain to verify payment. It knows:
1. The channel escrow holds the deposit (verified once at open)
2. Each voucher is `EIP-712(channelId, cumulativeAmount)` signed by the depositor
3. `ecrecover(voucher_hash, signature) == depositor_address` proves authenticity
4. `cumulativeAmount` is strictly increasing (server enforces monotonicity)

When the server closes the channel, it submits the **last voucher** as proof.
The escrow contract runs `ecrecover` on-chain, pays `cumulativeAmount` to the
server, refunds the rest to the depositor. No trust required.

---

## Comparison with x402 (one-shot) and hermes-payguard

`hermes-payguard` by `nativ3ai` implements x402 charge intent on Base + Circle.
It's mature and excellent for what it does. For single-shot API calls, use it.

`tempo-meter` is for a different scenario: sessions where cost is metered and
unpredictable upfront. The two skills complement each other.

| | hermes-payguard | tempo-meter |
|---|---|---|
| Chain | Base | Tempo |
| Protocol | x402 charge | MPP session |
| Use case | One call = one payment | Many calls = one channel |
| On-chain per request | 1 TX | 0 (only open + close) |
| Refund on unused | No | Automatic |
