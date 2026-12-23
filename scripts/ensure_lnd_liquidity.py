#!/usr/bin/env python3
"""Ensure lnd-b has a reusable outbound-liquidity buffer before smoke runs."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_cch_daily_smoke import (  # noqa: E402
    CchSmokeConfig,
    lnd_b_liquidity,
    lncli_json,
    top_up_lnd_b_if_needed,
)


LOAD_HEADROOM_RATIO = 0.20
MIN_LOAD_HEADROOM_SATS = 100_000
PEER_RECONNECT_WAIT_SECONDS = 30
PEER_RECONNECT_POLL_SECONDS = 2


def _summarize_node_info(
    info: dict | None, error: Exception | None = None
) -> str:
    if error is not None:
        return f"error={error}"
    if not isinstance(info, dict):
        return "unavailable"
    return (
        f"synced_to_chain={info.get('synced_to_chain')}, "
        f"synced_to_graph={info.get('synced_to_graph')}, "
        f"block_height={info.get('block_height')}, "
        f"peers={info.get('num_peers')}, "
        f"active_channels={info.get('num_active_channels')}, "
        f"inactive_channels={info.get('num_inactive_channels')}"
    )


def _summarize_channels(channels: list[dict]) -> list[dict]:
    return [
        {
            "chan_id": channel.get("chan_id"),
            "channel_point": channel.get("channel_point"),
            "active": channel.get("active"),
        }
        for channel in channels
    ]


def _safe_lncli(
    config, node_name: str, args: list[str]
) -> tuple[dict | None, Exception | None]:
    try:
        return lncli_json(config, node_name, args), None
    except Exception as exc:
        return None, exc


def _collect_local_lnd_diagnostics(
    config,
    lnd_a_pubkey: str,
    lnd_b_pubkey: str,
    b_channels: list[dict],
    a_channels: list[dict],
) -> str:
    a_info, a_info_err = _safe_lncli(config, "lnd-a", ["getinfo"])
    b_info, b_info_err = _safe_lncli(config, "lnd-b", ["getinfo"])
    b_peers, b_peers_err = _safe_lncli(config, "lnd-b", ["listpeers"])
    a_peers, a_peers_err = _safe_lncli(config, "lnd-a", ["listpeers"])

    b_sees_a = (
        f"error={b_peers_err}"
        if b_peers_err is not None
        else any(
            peer.get("pub_key") == lnd_a_pubkey
            for peer in (b_peers or {}).get("peers", [])
        )
    )
    a_sees_b = (
        f"error={a_peers_err}"
        if a_peers_err is not None
        else any(
            peer.get("pub_key") == lnd_b_pubkey
            for peer in (a_peers or {}).get("peers", [])
        )
    )
    return (
        f"lnd-a=({_summarize_node_info(a_info, a_info_err)}), "
        f"lnd-b=({_summarize_node_info(b_info, b_info_err)}), "
        f"lnd-b_sees_lnd-a={b_sees_a}, "
        f"lnd-a_sees_lnd-b={a_sees_b}, "
        f"lnd-b_channels={json.dumps(_summarize_channels(b_channels), sort_keys=True)}, "
        f"lnd-a_channels={json.dumps(_summarize_channels(a_channels), sort_keys=True)}"
    )


def _both_sides_active(b_channels: list[dict], a_channels: list[dict]) -> bool:
    b_active = [channel for channel in b_channels if channel.get("active")]
    if not b_active:
        return False
    target_points = {
        channel.get("channel_point")
        for channel in b_active
        if channel.get("channel_point")
    }
    return any(
        channel.get("active")
        and (not target_points or channel.get("channel_point") in target_points)
        for channel in a_channels
    )


def ensure_local_lnd_peer(config) -> None:
    """Reconnect the existing lnd-b <-> lnd-a channel after a peer disconnect."""

    lnd_a_pubkey = lncli_json(config, "lnd-a", ["getinfo"])["identity_pubkey"]
    lnd_b_pubkey = lncli_json(config, "lnd-b", ["getinfo"])["identity_pubkey"]

    def matching_channels(node_name: str, remote_pubkey: str) -> list[dict]:
        return [
            channel
            for channel in lncli_json(config, node_name, ["listchannels"]).get(
                "channels", []
            )
            if channel.get("remote_pubkey") == remote_pubkey
            and (
                config.lnd_channel_id is None
                or channel.get("chan_id") == config.lnd_channel_id
            )
        ]

    b_channels = matching_channels("lnd-b", lnd_a_pubkey)
    if not b_channels:
        return
    a_channels = matching_channels("lnd-a", lnd_b_pubkey)
    if _both_sides_active(b_channels, a_channels):
        return

    peers = lncli_json(config, "lnd-b", ["listpeers"]).get("peers", [])
    peer_connected = any(peer.get("pub_key") == lnd_a_pubkey for peer in peers)
    connect_note = "peer already listed on lnd-b"
    if not peer_connected:
        address = (
            os.environ.get("CCH_SMOKE_LND_A_PEER_ADDR", "").strip()
            or f"{config.lnd_a_container}:9735"
        )
        print(
            f"[lnd-liquidity] channel inactive; reconnecting lnd-b to "
            f"lnd-a at {address}",
            flush=True,
        )
        try:
            lncli_json(
                config,
                "lnd-b",
                ["connect", "--perm", f"{lnd_a_pubkey}@{address}"],
            )
            connect_note = f"reconnected lnd-b to lnd-a at {address}"
        except AssertionError as exc:
            if "already connected to peer" in str(exc).lower():
                print(
                    "[lnd-liquidity] lnd-b is already connected to lnd-a; "
                    "waiting for channel activation",
                    flush=True,
                )
                connect_note = "already connected to peer during connect race"
            else:
                diagnostics = _collect_local_lnd_diagnostics(
                    config, lnd_a_pubkey, lnd_b_pubkey, b_channels, a_channels
                )
                print(f"[lnd-liquidity] diagnostics: {diagnostics}", flush=True)
                raise RuntimeError(
                    f"failed to reconnect lnd-b to lnd-a at {address}: {exc}; "
                    f"diagnostics: {diagnostics}"
                ) from exc
    else:
        print(
            "[lnd-liquidity] channel inactive while lnd-a is already listed in "
            "lnd-b peers; waiting for channel activation",
            flush=True,
        )

    deadline = time.monotonic() + PEER_RECONNECT_WAIT_SECONDS
    while True:
        b_channels = matching_channels("lnd-b", lnd_a_pubkey)
        a_channels = matching_channels("lnd-a", lnd_b_pubkey)
        if _both_sides_active(b_channels, a_channels):
            print(
                "[lnd-liquidity] local LND channel active on both lnd-a and lnd-b",
                flush=True,
            )
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(PEER_RECONNECT_POLL_SECONDS, remaining))

    diagnostics = _collect_local_lnd_diagnostics(
        config, lnd_a_pubkey, lnd_b_pubkey, b_channels, a_channels
    )
    print(f"[lnd-liquidity] diagnostics: {diagnostics}", flush=True)
    raise RuntimeError(
        "lnd-b <-> lnd-a channel remained inactive after waiting "
        f"({connect_note}); inspect both nodes before attempting a payment; "
        f"diagnostics: {diagnostics}"
    )


def minimum_spendable_for_load(
    *,
    base_minimum_sats: int,
    load_mode: str | None,
    tps: float | None,
    duration_seconds: float | None,
    amount_sats: int | None,
    max_inflight: int | None,
) -> tuple[int, dict[str, int]]:
    """Calculate one-way load volume plus a conservative liquidity buffer."""

    details = {
        "target_transactions": 0,
        "principal_sats": 0,
        "headroom_sats": 0,
    }
    if load_mode != "fixed-tps":
        return base_minimum_sats, details

    if not all(
        value is not None
        for value in (tps, duration_seconds, amount_sats, max_inflight)
    ):
        raise ValueError("fixed-tps liquidity calculation requires all load inputs")
    if tps <= 0 or duration_seconds <= 0 or amount_sats <= 0 or max_inflight <= 0:
        raise ValueError("fixed-tps liquidity inputs must be positive")

    target_transactions = math.ceil(tps * duration_seconds)
    principal_sats = target_transactions * amount_sats
    headroom_sats = max(
        math.ceil(principal_sats * LOAD_HEADROOM_RATIO),
        max_inflight * amount_sats,
        MIN_LOAD_HEADROOM_SATS,
    )
    details.update(
        target_transactions=target_transactions,
        principal_sats=principal_sats,
        headroom_sats=headroom_sats,
    )
    return max(base_minimum_sats, principal_sats + headroom_sats), details


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--load-mode", choices=["fixed-tps", "sequential"])
    parser.add_argument("--tps", type=float)
    parser.add_argument("--duration-seconds", type=float)
    parser.add_argument("--amount-sats", type=int)
    parser.add_argument("--max-inflight", type=int)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config = CchSmokeConfig.from_env()
    base_minimum_spendable = int(
        os.environ.get("CCH_SMOKE_LND_MIN_SPENDABLE_SATS", "1000000")
    )
    if base_minimum_spendable <= 0:
        raise ValueError("CCH_SMOKE_LND_MIN_SPENDABLE_SATS must be positive")
    if config.lnd_topup_sats <= 0:
        raise ValueError("CCH_SMOKE_LND_TOPUP_SATS must be positive")

    minimum_spendable, load = minimum_spendable_for_load(
        base_minimum_sats=base_minimum_spendable,
        load_mode=args.load_mode,
        tps=args.tps,
        duration_seconds=args.duration_seconds,
        amount_sats=args.amount_sats,
        max_inflight=args.max_inflight,
    )
    if args.load_mode == "fixed-tps":
        print(
            "[lnd-liquidity] load requirement: "
            f"transactions={load['target_transactions']:,}, "
            f"principal={load['principal_sats']:,} sats, "
            f"headroom={load['headroom_sats']:,} sats, "
            f"minimum={minimum_spendable:,} sats",
            flush=True,
        )

    ensure_local_lnd_peer(config)
    before = lnd_b_liquidity(config)
    print(
        "[lnd-liquidity] preflight: "
        f"local={before['local_balance']:,} sats, "
        f"reserve={before['reserve_sats']:,} sats, "
        f"spendable={before['spendable_sats']:,} sats, "
        f"minimum={minimum_spendable:,} sats, "
        f"top-up-buffer={config.lnd_topup_sats:,} sats",
        flush=True,
    )

    result = top_up_lnd_b_if_needed(config, minimum_spendable)
    if result is None:
        print("[lnd-liquidity] ready; no top-up required", flush=True)
    else:
        print(
            "[lnd-liquidity] ready after top-up: "
            f"transferred={result['amount_sats']:,} sats, "
            f"spendable={result['previous_spendable_sats']:,} -> "
            f"{result['updated_spendable_sats']:,} sats",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
