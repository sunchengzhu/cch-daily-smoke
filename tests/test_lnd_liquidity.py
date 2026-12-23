from types import SimpleNamespace

import pytest

import test_cch_daily_smoke as smoke
import scripts.ensure_lnd_liquidity as liquidity
from scripts.ensure_lnd_liquidity import minimum_spendable_for_load


def test_inactive_local_channel_reconnects_and_waits_for_both_sides(monkeypatch):
    config = SimpleNamespace(lnd_a_container="lnd-a", lnd_channel_id=None)
    monkeypatch.delenv("CCH_SMOKE_LND_A_PEER_ADDR", raising=False)
    monkeypatch.setattr(liquidity.time, "sleep", lambda _seconds: None)
    calls = []
    # lnd-b becomes active first, then lnd-a catches up on the next poll.
    b_checks = iter([False, True, True])
    a_checks = iter([False, False, True])

    def fake_lncli(_config, node, args):
        calls.append((node, args))
        if args == ["getinfo"]:
            return {"identity_pubkey": "a-pubkey" if node == "lnd-a" else "b-pubkey"}
        if args == ["listchannels"] and node == "lnd-b":
            return {
                "channels": [
                    {
                        "remote_pubkey": "a-pubkey",
                        "channel_point": "txid:1",
                        "active": next(b_checks),
                    }
                ]
            }
        if args == ["listchannels"] and node == "lnd-a":
            return {
                "channels": [
                    {
                        "remote_pubkey": "b-pubkey",
                        "channel_point": "txid:1",
                        "active": next(a_checks),
                    }
                ]
            }
        if args == ["listpeers"]:
            return {"peers": []}
        if args[0] == "connect":
            return {"status": "initiated"}
        raise AssertionError((node, args))

    monkeypatch.setattr(liquidity, "lncli_json", fake_lncli)
    liquidity.ensure_local_lnd_peer(config)

    assert ("lnd-b", ["connect", "--perm", "a-pubkey@lnd-a:9735"]) in calls
    assert calls.count(("lnd-b", ["listchannels"])) == 3
    assert calls.count(("lnd-a", ["listchannels"])) == 3


def test_active_local_channel_does_not_reconnect(monkeypatch):
    config = SimpleNamespace(lnd_a_container="lnd-a", lnd_channel_id=None)
    calls = []

    def fake_lncli(_config, node, args):
        calls.append((node, args))
        if args == ["getinfo"]:
            return {"identity_pubkey": "a-pubkey" if node == "lnd-a" else "b-pubkey"}
        if args == ["listchannels"] and node == "lnd-b":
            return {
                "channels": [
                    {
                        "remote_pubkey": "a-pubkey",
                        "channel_point": "txid:1",
                        "active": True,
                    }
                ]
            }
        if args == ["listchannels"] and node == "lnd-a":
            return {
                "channels": [
                    {
                        "remote_pubkey": "b-pubkey",
                        "channel_point": "txid:1",
                        "active": True,
                    }
                ]
            }
        raise AssertionError((node, args))

    monkeypatch.setattr(liquidity, "lncli_json", fake_lncli)
    liquidity.ensure_local_lnd_peer(config)

    assert calls == [
        ("lnd-a", ["getinfo"]),
        ("lnd-b", ["getinfo"]),
        ("lnd-b", ["listchannels"]),
        ("lnd-a", ["listchannels"]),
    ]


def test_connect_already_connected_race_continues_polling(monkeypatch):
    config = SimpleNamespace(lnd_a_container="lnd-a", lnd_channel_id=None)
    monkeypatch.setenv("CCH_SMOKE_LND_A_PEER_ADDR", "   ")
    monkeypatch.setattr(liquidity.time, "sleep", lambda _seconds: None)
    calls = []
    b_checks = iter([False, True])
    a_checks = iter([False, True])

    def fake_lncli(_config, node, args):
        calls.append((node, args))
        if args == ["getinfo"]:
            return {"identity_pubkey": "a-pubkey" if node == "lnd-a" else "b-pubkey"}
        if args == ["listchannels"] and node == "lnd-b":
            return {"channels": [{"remote_pubkey": "a-pubkey", "active": next(b_checks)}]}
        if args == ["listchannels"] and node == "lnd-a":
            return {"channels": [{"remote_pubkey": "b-pubkey", "active": next(a_checks)}]}
        if args == ["listpeers"]:
            return {"peers": []}
        if args[0] == "connect":
            raise AssertionError(
                "command failed (1): docker exec lnd-b lncli connect\n"
                "stderr:\n[lncli] rpc error: code = Unknown desc = already connected to peer: a-pubkey"
            )
        raise AssertionError((node, args))

    monkeypatch.setattr(liquidity, "lncli_json", fake_lncli)
    liquidity.ensure_local_lnd_peer(config)

    assert ("lnd-b", ["connect", "--perm", "a-pubkey@lnd-a:9735"]) in calls


def test_peer_already_listed_but_inactive_times_out_with_diagnostics(
    monkeypatch, capsys
):
    config = SimpleNamespace(lnd_a_container="lnd-a", lnd_channel_id=None)
    monkeypatch.setattr(liquidity, "PEER_RECONNECT_WAIT_SECONDS", 4)
    monkeypatch.setattr(liquidity, "PEER_RECONNECT_POLL_SECONDS", 2)
    clock = iter([0.0, 2.0, 4.0])
    monkeypatch.setattr(liquidity.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(liquidity.time, "sleep", lambda _seconds: None)
    calls = []

    def fake_lncli(_config, node, args):
        calls.append((node, args))
        if args == ["getinfo"]:
            if node == "lnd-a":
                return {
                    "identity_pubkey": "a-pubkey",
                    "synced_to_chain": False,
                    "synced_to_graph": False,
                    "block_height": 12345,
                    "num_peers": 0,
                    "num_active_channels": 0,
                    "num_inactive_channels": 1,
                }
            return {
                "identity_pubkey": "b-pubkey",
                "synced_to_chain": True,
                "synced_to_graph": True,
                "block_height": 12350,
                "num_peers": 1,
                "num_active_channels": 0,
                "num_inactive_channels": 1,
            }
        if args == ["listchannels"]:
            remote = "a-pubkey" if node == "lnd-b" else "b-pubkey"
            return {
                "channels": [
                    {
                        "chan_id": "chan-1",
                        "channel_point": "txid:1",
                        "remote_pubkey": remote,
                        "active": False,
                    }
                ]
            }
        if args == ["listpeers"]:
            return {"peers": [{"pub_key": "a-pubkey"}] if node == "lnd-b" else []}
        raise AssertionError((node, args))

    monkeypatch.setattr(liquidity, "lncli_json", fake_lncli)

    with pytest.raises(RuntimeError) as exc_info:
        liquidity.ensure_local_lnd_peer(config)

    assert not any(args[0] == "connect" for _node, args in calls)
    message = str(exc_info.value)
    assert "peer already listed on lnd-b" in message
    assert "synced_to_chain=False" in message
    assert "block_height=12345" in message
    assert "lnd-b_sees_lnd-a=True" in message
    assert "lnd-a_sees_lnd-b=False" in message
    assert '"active": false' in message
    assert "[lnd-liquidity] diagnostics:" in capsys.readouterr().out


def test_connect_failure_raises_runtime_error_with_diagnostics(monkeypatch):
    config = SimpleNamespace(lnd_a_container="lnd-a", lnd_channel_id=None)
    monkeypatch.setenv("CCH_SMOKE_LND_A_PEER_ADDR", "lnd-a:19735")

    def fake_lncli(_config, node, args):
        if args == ["getinfo"]:
            return {
                "identity_pubkey": "a-pubkey" if node == "lnd-a" else "b-pubkey",
                "synced_to_chain": True,
                "block_height": 99,
            }
        if args == ["listchannels"]:
            remote = "a-pubkey" if node == "lnd-b" else "b-pubkey"
            return {"channels": [{"remote_pubkey": remote, "active": False}]}
        if args == ["listpeers"]:
            return {"peers": []}
        if args[0] == "connect":
            raise AssertionError("connection refused")
        raise AssertionError((node, args))

    monkeypatch.setattr(liquidity, "lncli_json", fake_lncli)

    with pytest.raises(RuntimeError) as exc_info:
        liquidity.ensure_local_lnd_peer(config)

    message = str(exc_info.value)
    assert "lnd-a:19735" in message
    assert "connection refused" in message
    assert "diagnostics:" in message
    assert "lnd-b_sees_lnd-a=False" in message


def test_load_liquidity_keeps_base_floor_for_small_run():
    minimum, details = minimum_spendable_for_load(
        base_minimum_sats=1_000_000,
        load_mode="fixed-tps",
        tps=2,
        duration_seconds=300,
        amount_sats=100,
        max_inflight=100,
    )

    assert minimum == 1_000_000
    assert details == {
        "target_transactions": 600,
        "principal_sats": 60_000,
        "headroom_sats": 100_000,
    }


def test_load_liquidity_scales_with_total_one_way_volume():
    minimum, details = minimum_spendable_for_load(
        base_minimum_sats=1_000_000,
        load_mode="fixed-tps",
        tps=5,
        duration_seconds=14_400,
        amount_sats=100,
        max_inflight=100,
    )

    assert minimum == 8_640_000
    assert details == {
        "target_transactions": 72_000,
        "principal_sats": 7_200_000,
        "headroom_sats": 1_440_000,
    }


def test_load_liquidity_accounts_for_large_inflight_window():
    minimum, details = minimum_spendable_for_load(
        base_minimum_sats=1_000_000,
        load_mode="fixed-tps",
        tps=1,
        duration_seconds=10,
        amount_sats=100_000,
        max_inflight=100,
    )

    assert minimum == 11_000_000
    assert details["principal_sats"] == 1_000_000
    assert details["headroom_sats"] == 10_000_000


def test_top_up_includes_channel_reserve_when_balance_is_below_reserve(
    monkeypatch, capsys
):
    config = SimpleNamespace(lnd_topup_sats=5_000)
    calls = {}
    liquidity = iter(
        [
            {
                "local_balance": 100,
                "reserve_sats": 150_000,
                "spendable_sats": 0,
            },
            {
                "local_balance": 150_110,
                "reserve_sats": 150_000,
                "spendable_sats": 110,
            },
        ]
    )

    monkeypatch.setattr(
        smoke,
        "lnd_b_liquidity",
        lambda _config: next(liquidity),
    )

    def add_invoice(_config, node_name, amount_sats, memo):
        calls["invoice"] = (node_name, amount_sats, memo)
        return {"payment_request": "invoice", "r_hash": "hash"}

    monkeypatch.setattr(smoke, "add_lnd_invoice", add_invoice)
    monkeypatch.setattr(
        smoke,
        "pay_lnd_invoice",
        lambda _config, node_name, pay_req: calls.setdefault(
            "payment", (node_name, pay_req)
        ),
    )
    monkeypatch.setattr(
        smoke,
        "wait_lnd_invoice_settled",
        lambda _config, node_name, payment_hash, amount_sats: calls.setdefault(
            "settled", (node_name, payment_hash, amount_sats)
        ),
    )

    result = smoke.top_up_lnd_b_if_needed(config, needed_sats=110)

    assert calls["invoice"][0:2] == ("lnd-b", 150_010)
    assert calls["payment"] == ("lnd-a", "invoice")
    assert calls["settled"] == ("lnd-b", "hash", 150_010)
    assert result == {
        "amount_sats": 150_010,
        "previous_spendable_sats": 0,
        "updated_spendable_sats": 110,
        "reserve_sats": 150_000,
    }
    output = capsys.readouterr().out
    assert "[lnd-topup] insufficient" in output
    assert "transferring 150,010 sats from lnd-a" in output
    assert "[lnd-topup] completed" in output
    assert "spendable=110 sats" in output


def test_top_up_uses_large_configured_buffer(monkeypatch):
    config = SimpleNamespace(lnd_topup_sats=3_000_000)
    liquidity = iter(
        [
            {
                "local_balance": 100,
                "reserve_sats": 150_000,
                "spendable_sats": 0,
            },
            {
                "local_balance": 3_000_100,
                "reserve_sats": 150_000,
                "spendable_sats": 2_850_100,
            },
        ]
    )
    invoice_amounts = []
    monkeypatch.setattr(smoke, "lnd_b_liquidity", lambda _config: next(liquidity))
    monkeypatch.setattr(
        smoke,
        "add_lnd_invoice",
        lambda _config, _node_name, amount_sats, _memo: (
            invoice_amounts.append(amount_sats)
            or {"payment_request": "invoice", "r_hash": "hash"}
        ),
    )
    monkeypatch.setattr(smoke, "pay_lnd_invoice", lambda *_args: None)
    monkeypatch.setattr(smoke, "wait_lnd_invoice_settled", lambda *_args: None)

    result = smoke.top_up_lnd_b_if_needed(config, needed_sats=110)

    assert invoice_amounts == [3_000_000]
    assert result["updated_spendable_sats"] == 2_850_100


def test_top_up_is_skipped_when_spendable_balance_is_enough(monkeypatch):
    config = SimpleNamespace(lnd_topup_sats=5_000)
    monkeypatch.setattr(
        smoke,
        "lnd_b_liquidity",
        lambda _config: {
            "local_balance": 200_000,
            "reserve_sats": 150_000,
            "spendable_sats": 50_000,
        },
    )
    monkeypatch.setattr(
        smoke,
        "add_lnd_invoice",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected top-up")),
    )

    assert smoke.top_up_lnd_b_if_needed(config, needed_sats=110) is None
