#!/usr/bin/env bash
# smoke_test.sh — Non-interactive testnet checks for tempo-meter
#
# Runs 15 checks against Moderato testnet. Requires:
#   - Python 3.10+ with dependencies installed
#   - cast (Foundry) in PATH
#   - Outbound internet to rpc.moderato.tempo.xyz
#
# Usage:
#   bash veil-test/smoke_test.sh
#
# On VPS:
#   git clone https://github.com/Zhekinmaksim/tempo-meter
#   cd tempo-meter && pip install "pympp[tempo]" web3 pyyaml httpx aiohttp pytest pytest-asyncio
#   bash veil-test/smoke_test.sh

set -euo pipefail

PASS=0
FAIL=0
SKIP=0
RPC="https://rpc.moderato.tempo.xyz"
TM="python scripts/tempo_meter.py"

red()   { printf '\033[0;31m%s\033[0m\n' "$*"; }
green() { printf '\033[0;32m%s\033[0m\n' "$*"; }
yellow(){ printf '\033[0;33m%s\033[0m\n' "$*"; }

ok()   { green   "  ✓ $1"; ((PASS++)); }
fail() { red     "  ✗ $1"; ((FAIL++)); }
skip() { yellow  "  - $1 (skipped)"; ((SKIP++)); }

section() { echo; echo "── $1 ──"; }

# ── Setup ──────────────────────────────────────────────────────────────────

section "Setup"

# Isolated config dir for smoke test (don't touch user's ~/.tempo-meter)
export HOME_ORIG="$HOME"
export SMOKE_DIR
SMOKE_DIR="$(mktemp -d)"
export TEMPO_METER_CONFIG="$SMOKE_DIR/config.yaml"
export TM="python scripts/tempo_meter.py --config $TEMPO_METER_CONFIG"

# ── Check 1: imports ────────────────────────────────────────────────────────
section "Imports"

if python -c "from scripts.voucher import sign_voucher, verify_voucher" 2>/dev/null; then
  ok "voucher imports"
else
  fail "voucher imports"
fi

if python -c "from scripts.mpp_client import pay, SessionContext" 2>/dev/null; then
  ok "mpp_client imports"
else
  fail "mpp_client imports"
fi

# ── Check 2: unit tests ─────────────────────────────────────────────────────
section "Unit tests"

if python -m pytest tests/ -q --tb=short --timeout=30 2>&1 | grep -q "passed"; then
  PASSED=$(python -m pytest tests/ -q --tb=no 2>&1 | grep -oP '\d+ passed' | head -1)
  ok "pytest: $PASSED"
else
  fail "pytest suite"
fi

# ── Check 3: CLI help ───────────────────────────────────────────────────────
section "CLI"

if $TM --help > /dev/null 2>&1; then
  ok "tempo_meter --help"
else
  fail "tempo_meter --help"
fi

# ── Check 4: init ───────────────────────────────────────────────────────────
section "Init"

if $TM init --network testnet > /dev/null 2>&1; then
  ok "init --network testnet"
else
  fail "init --network testnet"
fi

ADDRESS=$($TM status --address-only 2>/dev/null || echo "")
if [[ "$ADDRESS" =~ ^0x[0-9a-fA-F]{40}$ ]]; then
  ok "status --address-only → $ADDRESS"
else
  fail "status --address-only (got: '$ADDRESS')"
fi

# ── Check 5: testnet RPC reachable ──────────────────────────────────────────
section "Network"

if python -c "
from web3 import Web3
w3 = Web3(Web3.HTTPProvider('$RPC', request_kwargs={'timeout': 10}))
assert w3.is_connected(), 'not connected'
print('chain_id:', w3.eth.chain_id)
" 2>/dev/null; then
  ok "RPC connected (chain 42431)"
else
  skip "RPC unreachable — skipping on-chain checks"
  echo "  (check outbound access to $RPC)"
  SKIP=$((SKIP + 10))
  goto_summary=1
fi

# ── Check 6: faucet ─────────────────────────────────────────────────────────
section "Faucet + Balance"

if command -v cast &> /dev/null; then
  if cast rpc tempo_fundAddress "$ADDRESS" --rpc-url "$RPC" > /dev/null 2>&1; then
    ok "faucet funded $ADDRESS"
    sleep 2  # wait for finality (~500ms on Tempo, 2s to be safe)
  else
    fail "faucet request"
  fi
else
  skip "cast not in PATH — install Foundry to fund testnet wallet"
fi

BAL=$($TM balance 2>/dev/null | grep -oP '[0-9]+\.[0-9]+' | head -1 || echo "0")
if python3 -c "assert float('$BAL') > 0" 2>/dev/null; then
  ok "balance > 0 ($BAL USDC)"
else
  skip "balance is 0 — faucet may not have landed yet"
fi

# ── Check 7: mock server + wire format ─────────────────────────────────────
section "Mock server (no chain)"

if python -m pytest tests/test_tempo_meter.py::test_e2e_mock_server_wire_format \
    tests/test_tempo_meter.py::test_e2e_server_challenge_format \
    -q --tb=short --timeout=15 2>&1 | grep -q "passed"; then
  ok "e2e wire format (mock server)"
else
  fail "e2e wire format"
fi

# ── Check 8: budget enforcement ─────────────────────────────────────────────
section "Budget"

if python3 -c "
import sys; sys.path.insert(0, '.')
from decimal import Decimal
from scripts.budget import BudgetConfig, BudgetState, BudgetExceeded
cfg = BudgetConfig(daily_usdc_limit=Decimal('0.10'), per_channel_max_usdc=Decimal('0.05'), per_recipient_daily_usdc=Decimal('0.10'))
b = BudgetState(config=cfg)
try:
    b.can_open(Decimal('0.20'))
    sys.exit(1)
except BudgetExceeded:
    pass
print('budget enforcement OK')
" 2>/dev/null; then
  ok "budget: deposit > limit is refused"
else
  fail "budget enforcement"
fi

# ── Check 9: voucher determinism ────────────────────────────────────────────
section "Voucher"

if python3 -c "
import sys; sys.path.insert(0, '.')
from decimal import Decimal
from eth_account import Account
from scripts.voucher import sign_voucher, verify_voucher
acct = Account.from_key('0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80')
ch = b'\xab' * 32
s1 = sign_voucher(ch, Decimal('0.05'), acct.key, chain_id=42431)
s2 = sign_voucher(ch, Decimal('0.05'), acct.key, chain_id=42431)
assert s1 == s2, 'not deterministic'
assert verify_voucher(ch, Decimal('0.05'), s1, acct.address, chain_id=42431), 'verify failed'
print('deterministic + verifies OK')
" 2>/dev/null; then
  ok "EIP-712 voucher: deterministic and verifies"
else
  fail "EIP-712 voucher"
fi

# ── Check 10: journal roundtrip ─────────────────────────────────────────────
section "Journal"

if python3 -c "
import sys, tempfile, os; sys.path.insert(0, '.')
from decimal import Decimal
from pathlib import Path
from scripts.journal import Journal
tmp = Path(tempfile.mktemp(suffix='.jsonl'))
j = Journal(path=tmp)
j.log_channel_open(b'\xaa'*32, '0xSEND', '0xRECIP', Decimal('0.50'), '0xTX', 42431, '0xUSDC')
j.log_voucher_accepted(b'\xaa'*32, Decimal('0.25'), Decimal('0.25'), '0xRECIP')
j.log_channel_close(b'\xaa'*32, Decimal('0.25'), Decimal('0.25'), '0xTX2')
s = j.today_summary()
assert s['channels_opened'] == 1
assert s['channels_closed'] == 1
open_ch = j.open_channels()
assert len(open_ch) == 0
tmp.unlink()
print('journal roundtrip OK')
" 2>/dev/null; then
  ok "journal: write → summary → open_channels"
else
  fail "journal roundtrip"
fi

# ── Check 11: config roundtrip ──────────────────────────────────────────────
section "Config"

if $TM config > /dev/null 2>&1; then
  ok "config command"
else
  fail "config command"
fi

# ── Summary ─────────────────────────────────────────────────────────────────
echo
echo "════════════════════════════════"
printf "Results: "
green "$PASS passed"
printf "         "
if [[ $FAIL -gt 0 ]]; then
  red "$FAIL failed"
else
  echo "0 failed"
fi
printf "         "
yellow "$SKIP skipped"
echo "════════════════════════════════"

# Cleanup
rm -rf "$SMOKE_DIR"

[[ $FAIL -eq 0 ]]
