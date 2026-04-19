#!/usr/bin/env python3
"""
tempo_meter.py — tempo-meter CLI for Hermes Agent.

Commands:
  init                          Create ~/.tempo-meter/, generate wallet
  status                        Show wallet, balance, open channels, daily spend
  balance                       Query on-chain USDC balance
  channels list                 List open/closed channels with spend
  channels open <recip> <amt>   Manually open a channel
  channels close <channel-id>   Manually close a channel (use last signed voucher)
  pay --url <url>               Fetch URL, handling 402 session challenge
  config                        Show current config

Usage from Hermes agent:
  python scripts/tempo_meter.py pay --url https://api.example.com/inference \\
    --max-deposit 1.00

Usage for setup:
  python scripts/tempo_meter.py init --network testnet
  python scripts/tempo_meter.py status
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Optional

import yaml
from eth_account import Account

# Allow running from repo root
sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.budget import BudgetConfig, BudgetState
from scripts.channel import ChannelManager, CHAIN_ID_MAINNET, CHAIN_ID_TESTNET, RPC_URLS
from scripts.journal import Journal
from scripts.mpp_client import pay as mpp_pay, parse_session_challenge, MPPError, ChallengeParseError

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DEFAULT_CONFIG_DIR = Path.home() / ".tempo-meter"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_WALLET_PATH = DEFAULT_CONFIG_DIR / "wallet.key"
DEFAULT_JOURNAL_PATH = DEFAULT_CONFIG_DIR / "journal.jsonl"

DEFAULT_CONFIG = {
    "network": "mainnet",
    "rpc_url": None,
    "wallet_backend": "file",
    "wallet_path": str(DEFAULT_WALLET_PATH),
    "budget": {
        "daily_usdc_limit": 5.00,
        "per_channel_max_usdc": 1.00,
        "per_recipient_daily_usdc": 2.00,
    },
    "session": {
        "default_deposit_usdc": 0.50,
        "auto_close_after_idle_hours": 24,
    },
    "journal_path": str(DEFAULT_JOURNAL_PATH),
}


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    if not config_path.exists():
        return dict(DEFAULT_CONFIG)
    with open(config_path) as f:
        user = yaml.safe_load(f) or {}
    # Deep merge with defaults
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(user)
    if "budget" in user:
        cfg["budget"] = {**DEFAULT_CONFIG["budget"], **user["budget"]}
    if "session" in user:
        cfg["session"] = {**DEFAULT_CONFIG["session"], **user["session"]}
    return cfg


def save_config(cfg: dict, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w") as f:
        yaml.dump(cfg, f, default_flow_style=False)


def get_chain_id(cfg: dict) -> int:
    network = cfg.get("network", "mainnet")
    return CHAIN_ID_TESTNET if network == "testnet" else CHAIN_ID_MAINNET


def load_account_from_config(cfg: dict):
    backend = cfg.get("wallet_backend", "file")
    if backend == "veil":
        from scripts.veil_bridge import load_account as veil_load
        return veil_load()
    else:
        wallet_path = Path(cfg.get("wallet_path", str(DEFAULT_WALLET_PATH)))
        if not wallet_path.exists():
            print(f"ERROR: Wallet file not found: {wallet_path}", file=sys.stderr)
            print("Run: python scripts/tempo_meter.py init", file=sys.stderr)
            sys.exit(1)
        key_hex = wallet_path.read_text().strip()
        return Account.from_key(key_hex)


def make_budget(cfg: dict, journal: Journal) -> BudgetState:
    budget_cfg = BudgetConfig.from_dict(cfg.get("budget", {}))
    state = BudgetState(config=budget_cfg)
    state.load_from_journal(journal.read_all())
    return state


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_init(args, cfg: dict) -> None:
    """Create config dir, generate or import wallet."""
    config_dir = DEFAULT_CONFIG_DIR
    config_dir.mkdir(parents=True, exist_ok=True)

    network = args.network or cfg.get("network", "mainnet")
    cfg["network"] = network

    wallet_path = Path(cfg.get("wallet_path", str(DEFAULT_WALLET_PATH)))

    if args.import_key:
        key = args.import_key.strip()
        account = Account.from_key(key)
        wallet_path.write_text(key)
        wallet_path.chmod(0o600)
        print(f"Wallet imported: {account.address}")
    elif wallet_path.exists() and not args.force:
        account = Account.from_key(wallet_path.read_text().strip())
        print(f"Wallet already exists: {account.address}")
        print("Use --force to regenerate.")
    else:
        account = Account.create()
        wallet_path.parent.mkdir(parents=True, exist_ok=True)
        wallet_path.write_text(account.key.hex())
        wallet_path.chmod(0o600)
        print(f"New wallet generated: {account.address}")

    save_config(cfg)
    print(f"Config: {DEFAULT_CONFIG_PATH}")
    print(f"Network: {network}")
    if network == "testnet":
        print(f"\nFund with testnet USDC:")
        print(f"  cast rpc tempo_fundAddress {account.address} --rpc-url {RPC_URLS[CHAIN_ID_TESTNET]}")


def cmd_status(args, cfg: dict) -> None:
    """Show wallet address, balance, open channels, daily spend."""
    account = load_account_from_config(cfg)
    journal = Journal(Path(cfg.get("journal_path", str(DEFAULT_JOURNAL_PATH))))
    budget = make_budget(cfg, journal)

    if args.address_only:
        print(account.address)
        return

    chain_id = get_chain_id(cfg)

    print(f"Address : {account.address}")
    print(f"Network : {cfg.get('network', 'mainnet')} (chain {chain_id})")

    # Try on-chain balance
    try:
        mgr = ChannelManager(account, chain_id=chain_id, rpc_url=cfg.get("rpc_url"))
        bal = mgr.balance()
        print(f"Balance : {bal:.6f} USDC")
    except Exception as e:
        print(f"Balance : (offline — {e})")

    # Budget
    summary = budget.summary()
    print(f"\nBudget (today {summary['date']}):")
    print(f"  Spent   : {Decimal(summary['daily_spent']):.6f} / {summary['daily_limit']} USDC")
    print(f"  Remaining: {Decimal(summary['daily_remaining']):.6f} USDC")

    # Journal summary
    js = journal.today_summary()
    print(f"\nActivity today:")
    print(f"  Channels opened  : {js['channels_opened']}")
    print(f"  Channels closed  : {js['channels_closed']}")
    print(f"  Vouchers accepted: {js['vouchers_accepted']}")
    print(f"  Total deposited  : {js['total_deposited']} USDC")
    print(f"  Total spent      : {js['total_spent']} USDC")
    print(f"  Total refunded   : {js['total_refunded']} USDC")

    # Open channels
    open_ch = journal.open_channels()
    if open_ch:
        print(f"\nOpen channels ({len(open_ch)}):")
        for cid in open_ch:
            print(f"  {cid}")
    else:
        print("\nNo open channels.")


def cmd_balance(args, cfg: dict) -> None:
    """Print on-chain USDC balance."""
    account = load_account_from_config(cfg)
    chain_id = get_chain_id(cfg)
    mgr = ChannelManager(account, chain_id=chain_id, rpc_url=cfg.get("rpc_url"))
    bal = mgr.balance()
    print(f"{bal:.6f} USDC ({account.address})")


def cmd_channels_list(args, cfg: dict) -> None:
    """List channels from journal."""
    journal = Journal(Path(cfg.get("journal_path", str(DEFAULT_JOURNAL_PATH))))
    all_entries = journal.read_all()
    opens = {e["channel_id"]: e for e in all_entries if e["type"] == "channel_open"}
    closes = {e["channel_id"]: e for e in all_entries if e["type"] == "channel_close"}

    if not opens:
        print("No channels recorded.")
        return

    for cid, open_e in opens.items():
        status = "OPEN" if cid not in closes else "CLOSED"
        close_e = closes.get(cid, {})
        print(f"Channel: {cid}")
        print(f"  Status   : {status}")
        print(f"  Recipient: {open_e.get('recipient', '?')}")
        print(f"  Deposit  : {open_e.get('deposit', '?')} USDC")
        if close_e:
            print(f"  Settled  : {close_e.get('settled', '?')} USDC")
            print(f"  Refunded : {close_e.get('refunded', '?')} USDC")
        print()


def cmd_channels_open(args, cfg: dict) -> None:
    """Manually open a channel."""
    account = load_account_from_config(cfg)
    chain_id = get_chain_id(cfg)
    journal = Journal(Path(cfg.get("journal_path", str(DEFAULT_JOURNAL_PATH))))
    budget = make_budget(cfg, journal)
    deposit = Decimal(args.amount)
    recipient = args.recipient

    budget.can_open(deposit, recipient=recipient)

    mgr = ChannelManager(account, chain_id=chain_id, rpc_url=cfg.get("rpc_url"))
    print(f"Opening channel to {recipient} with deposit {deposit} USDC ...")
    channel = mgr.open(recipient, deposit)

    journal.log_channel_open(
        channel.channel_id, account.address, recipient, deposit,
        "see-explorer", chain_id, mgr.currency
    )
    budget.record_spend(channel.channel_id, deposit, recipient)

    print(f"Channel opened: {channel.channel_id_hex}")


def cmd_channels_close(args, cfg: dict) -> None:
    """Manually close a channel with zero cumulative (no vouchers signed)."""
    account = load_account_from_config(cfg)
    chain_id = get_chain_id(cfg)
    journal = Journal(Path(cfg.get("journal_path", str(DEFAULT_JOURNAL_PATH))))

    channel_id = bytes.fromhex(args.channel_id.removeprefix("0x"))

    # Find last accepted voucher cumulative from journal
    ch_entries = journal.read_channel(channel_id)
    accepted = [e for e in ch_entries if e["type"] == "voucher_accepted"]
    if accepted:
        cumulative = Decimal(accepted[-1]["cumulative"])
    else:
        cumulative = Decimal("0")

    from scripts.voucher import sign_voucher
    sig = sign_voucher(channel_id, cumulative, account.key, chain_id=chain_id)

    mgr = ChannelManager(account, chain_id=chain_id, rpc_url=cfg.get("rpc_url"))
    print(f"Closing channel {args.channel_id} with cumulative={cumulative} USDC ...")
    result = mgr.close(channel_id, cumulative, sig)

    journal.log_channel_close(
        channel_id, result.settled, result.refunded, result.tx_hash
    )
    print(f"Closed. Settled={result.settled}, Refunded={result.refunded}, TX={result.tx_hash}")


def cmd_pay(args, cfg: dict) -> None:
    """Fetch a URL, handling MPP session 402 automatically."""
    account = load_account_from_config(cfg)
    chain_id = get_chain_id(cfg)
    journal = Journal(Path(cfg.get("journal_path", str(DEFAULT_JOURNAL_PATH))))
    budget = make_budget(cfg, journal)

    max_deposit = None
    if args.max_deposit:
        max_deposit = Decimal(args.max_deposit)

    async def _run():
        import httpx
        try:
            response = await mpp_pay(
                url=args.url,
                account=account,
                budget=budget,
                journal=journal,
                max_deposit_usdc=max_deposit,
                chain_id=chain_id,
                rpc_url=cfg.get("rpc_url"),
            )
        except Exception as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)

        ctx = getattr(response, "_session_context", None)
        mgr = getattr(response, "_channel_manager", None)

        print(f"HTTP {response.status_code}")
        print(response.text[:2000])

        if ctx and mgr and args.close_after:
            result = ctx.close(mgr)
            print(f"\nChannel closed: {json.dumps(result, indent=2)}")

    asyncio.run(_run())


def cmd_config(args, cfg: dict) -> None:
    """Show current config."""
    print(yaml.dump(cfg, default_flow_style=False))


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tempo_meter",
        description="Streaming micropayments on Tempo for Hermes Agent",
    )
    parser.add_argument(
        "--config", default=str(DEFAULT_CONFIG_PATH),
        help="Config file path"
    )

    sub = parser.add_subparsers(dest="command")

    # init
    p_init = sub.add_parser("init", help="Initialize wallet and config")
    p_init.add_argument("--network", choices=["mainnet", "testnet"], default="testnet")
    p_init.add_argument("--import-key", dest="import_key", default=None,
                        help="Import existing private key (hex)")
    p_init.add_argument("--force", action="store_true",
                        help="Overwrite existing wallet")

    # status
    p_status = sub.add_parser("status", help="Show wallet status and daily spend")
    p_status.add_argument("--address-only", action="store_true", dest="address_only",
                          help="Print only the wallet address (for scripting)")

    # balance
    sub.add_parser("balance", help="Query on-chain USDC balance")

    # channels
    p_ch = sub.add_parser("channels", help="Channel management")
    ch_sub = p_ch.add_subparsers(dest="channels_command")

    ch_sub.add_parser("list", help="List all channels")

    p_open = ch_sub.add_parser("open", help="Manually open a channel")
    p_open.add_argument("recipient", help="Recipient address (0x...)")
    p_open.add_argument("amount", help="Deposit amount in USDC (e.g. 0.50)")

    p_close = ch_sub.add_parser("close", help="Manually close a channel")
    p_close.add_argument("channel_id", help="Channel ID (0x...)")

    # pay
    p_pay = sub.add_parser("pay", help="Fetch URL with MPP session payment")
    p_pay.add_argument("--url", required=True, help="URL to fetch")
    p_pay.add_argument("--max-deposit", dest="max_deposit", default=None,
                       help="Max deposit in USDC (default: per_channel_max_usdc from config)")
    p_pay.add_argument("--close-after", dest="close_after", action="store_true",
                       help="Close channel immediately after response")

    # config
    sub.add_parser("config", help="Show current config")

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    cfg = load_config(Path(args.config))

    if args.command == "init":
        cmd_init(args, cfg)
    elif args.command == "status":
        cmd_status(args, cfg)
    elif args.command == "balance":
        cmd_balance(args, cfg)
    elif args.command == "channels":
        if args.channels_command == "list":
            cmd_channels_list(args, cfg)
        elif args.channels_command == "open":
            cmd_channels_open(args, cfg)
        elif args.channels_command == "close":
            cmd_channels_close(args, cfg)
        else:
            parser.parse_args(["channels", "--help"])
    elif args.command == "pay":
        cmd_pay(args, cfg)
    elif args.command == "config":
        cmd_config(args, cfg)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
