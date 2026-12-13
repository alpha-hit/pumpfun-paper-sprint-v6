#!/usr/bin/env python3
"""Adversarial mock replay for Tidepool Trader.

Builds synthetic six-hour pump.fun windows (runners that graduate,
pump-and-dumps, creator rugs, chop, slow bleeds, late blow-offs) and runs
the bot through a small engine that mirrors the harness semantics: two-slot
latency, 125 bps curve fees, 0.000105 SOL transaction fees, 2% failed
transactions, the 1%-of-real-reserve per-reply buy cap, five open
positions, and a forced flatten at the end. Deterministic for a given seed.

Run: python3 test_mock.py
"""

import hashlib
import importlib.util
import json
import random
import subprocess
import sys

SOL = 1_000_000_000
TX_FEE = 105_000
FEE_BPS = 125


def load_bot_module():
    spec = importlib.util.spec_from_file_location(
        "tidepool_main", __file__.rsplit("/", 1)[0] + "/main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Coin:
    def __init__(self, idx, kind, born, rng):
        self.mint = "Mint%040d" % idx
        self.creator = "Creator%037d" % idx
        self.kind = kind
        self.born = born
        self.vq = 30 * SOL
        self.vt = 1_073_000_000_000_000
        self.rq = 0
        self.rt = 793_100_000_000_000
        self.complete = False
        self.dead = False
        self.rng = rng
        self.peak_rq = 0
        # Per-kind life plan: (slots of life, buy pressure curve id)
        self.life = {
            "runner": rng.randint(9000, 26000),
            "grind": rng.randint(14000, 34000),
            "pumpdump": rng.randint(1500, 5000),
            "rug": rng.randint(800, 3500),
            "chop": rng.randint(6000, 16000),
            "bleed": rng.randint(4000, 12000),
            "stillborn": rng.randint(200, 900),
        }[kind]
        self.strength = rng.uniform(0.7, 1.5)

    def pressure(self, slot):
        """(buy probability, mean buy SOL, mean sell SOL) at this age."""
        age = slot - self.born
        frac = age / max(self.life, 1)
        s = self.strength
        if self.kind == "runner":
            if frac < 0.75:
                return 0.78, 0.55 * s, 0.16
            return 0.62, 0.8 * s, 0.35
        if self.kind == "grind":
            return 0.66, 0.20 * s, 0.10
        if self.kind == "pumpdump":
            if frac < 0.45:
                return 0.80, 0.45 * s, 0.10
            return 0.22, 0.08, 0.55 * s
        if self.kind == "rug":
            if frac < 0.85:
                return 0.74, 0.35 * s, 0.08
            return 0.05, 0.02, 2.5
        if self.kind == "chop":
            wave = 0.5 + 0.28 * ((age // 700) % 2 * 2 - 1)
            return wave, 0.22 * s, 0.20
        if self.kind == "bleed":
            return 0.42, 0.10, 0.16 * s
        return 0.45, 0.05, 0.05

    def trade(self, slot, rng):
        """One synthetic trade; returns the TradeEvent dict or None."""
        if self.dead or self.complete or slot - self.born > self.life:
            self.dead = True
            return None
        p_buy, mean_buy, mean_sell = self.pressure(slot)
        is_buy = rng.random() < p_buy
        user = "User%038d" % rng.randint(0, 99999)
        if is_buy:
            q = int(rng.expovariate(1.0 / mean_buy) * SOL) + 1_000_000
            q = min(q, 4 * SOL)
            t = (q - 1) * self.vt // (self.vq + q - 1)
            if t >= self.rt:
                t = self.rt
                q = t * self.vq // max(self.vt - t, 1) + 1
            self.vq += q
            self.rq += q
            self.vt -= t
            self.rt -= t
        else:
            if self.rq <= 0:
                return None
            want = rng.expovariate(1.0 / mean_sell) * SOL
            if self.kind == "rug" and (slot - self.born) / self.life > 0.85:
                user = self.creator
                want = self.rq * 0.92
            q = int(min(want, self.rq * 0.95))
            if q <= 0:
                return None
            # tokens needed to extract q: t = q*vt/(vq-q)
            t = q * self.vt // max(self.vq - q, 1)
            self.vq -= q
            self.rq -= q
            self.vt += t
            self.rt += t
        self.peak_rq = max(self.peak_rq, self.rq)
        return {
            "event": "TradeEvent", "mint": self.mint, "is_buy": is_buy,
            "user": user, "quote_amount": str(q), "sol_amount": str(q),
            "token_amount": str(t), "slot": slot,
            "virtual_quote_reserves": str(self.vq),
            "virtual_token_reserves": str(self.vt),
            "real_quote_reserves": str(self.rq),
            "real_token_reserves": str(self.rt),
        }


def generate_window(seed, slots=54000):
    """Return (batches, coins): per-slot event lists for one window."""
    rng = random.Random(seed)
    kinds = (["runner"] * 6 + ["grind"] * 10 + ["pumpdump"] * 22
             + ["rug"] * 14 + ["chop"] * 18 + ["bleed"] * 20
             + ["stillborn"] * 60)
    coins = []
    batches = {}
    idx = 0
    for kind in kinds:
        born = rng.randint(0, slots - 4000)
        coin = Coin(idx, kind, born, rng)
        idx += 1
        coins.append(coin)
        batches.setdefault(born, []).append({
            "event": "CreateEvent", "mint": coin.mint,
            "creator": coin.creator, "user": coin.creator, "slot": born,
            "virtual_quote_reserves": str(coin.vq),
            "virtual_token_reserves": str(coin.vt),
            "real_quote_reserves": "0",
            "real_token_reserves": str(coin.rt),
        })
    # Creator initial buys on some coins, then the trade stream.
    for slot in range(slots):
        for coin in coins:
            if coin.born > slot or coin.dead or coin.complete:
                continue
            age = slot - coin.born
            activity = {"runner": 0.55, "grind": 0.30, "pumpdump": 0.55,
                        "rug": 0.45, "chop": 0.30, "bleed": 0.18,
                        "stillborn": 0.10}[coin.kind]
            if rng.random() > activity:
                continue
            for _ in range(1 + (rng.random() < 0.35)):
                ev = coin.trade(slot, rng)
                if ev is not None:
                    batches.setdefault(slot, []).append(ev)
            if coin.rt == 0 and not coin.complete:
                coin.complete = True
                batches.setdefault(slot + 1, []).append({
                    "event": "CompleteEvent", "mint": coin.mint,
                    "slot": slot + 1})
    return batches, coins


class Engine:
    """Minimal harness: latency, fees, caps, failures, flatten."""

    def __init__(self, batches, coins):
        self.batches = batches
        self.coins = {c.mint: c for c in coins}
        # Replay needs reserve state as of each slot; rebuild it by
        # walking events in order and snapshotting post-trade reserves.
        self.state = {}
        self.cash = 10 * SOL
        self.positions = {}   # mint -> [tokens, cost]
        self.pending = []     # (fill_slot, order, decision_rq)
        self.offset = {}      # mint -> [quote, tokens] own net flow
        self.fills_out = []
        self.round_trips = {}
        self.open_bought = {}
        self.peak_equity = self.cash
        self.max_drawdown = 0.0
        self.seq = 0
        self.orders_seen = 0
        self.rejected = 0

    def reserves(self, mint):
        st = self.state[mint]
        off = self.offset.get(mint, [0, 0])
        return (st[0] + off[0], st[1] - off[1],
                st[2] + off[0], st[3] - off[1])

    def apply_event(self, ev):
        mint = ev["mint"]
        if ev["event"] == "CreateEvent":
            self.state[mint] = [int(ev["virtual_quote_reserves"]),
                                int(ev["virtual_token_reserves"]), 0,
                                int(ev["real_token_reserves"])]
        elif ev["event"] == "TradeEvent":
            self.state[mint] = [int(ev["virtual_quote_reserves"]),
                                int(ev["virtual_token_reserves"]),
                                int(ev["real_quote_reserves"]),
                                int(ev["real_token_reserves"])]
        elif ev["event"] == "CompleteEvent":
            if mint in self.positions:
                self.force_close(mint)

    def equity(self):
        total = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            vq, vt, rq, _rt = self.reserves(mint)
            q = tokens * vq // (vt + tokens)
            q = min(q, rq)
            total += max(q - q * FEE_BPS // 10000 - TX_FEE, 0)
        return total

    def force_close(self, mint):
        tokens, _cost = self.positions.pop(mint)
        vq, vt, rq, _rt = self.reserves(mint)
        q = min(tokens * vq // (vt + tokens), rq)
        proceeds = q - q * FEE_BPS // 10000 - TX_FEE
        if proceeds > 0:
            self.cash += proceeds
        self.close_trip(mint)
        off = self.offset.setdefault(mint, [0, 0])
        off[0] -= q
        off[1] -= tokens

    def close_trip(self, mint):
        bought = self.open_bought.pop(mint, 0)
        if bought >= 10_000_000:
            self.round_trips[mint] = bought

    def resolve(self, order, decision_rq):
        mint = order["mint"]
        cid = order["client_id"]
        fill = {"client_id": cid, "mint": mint, "side": order["side"],
                "status": "rejected", "quote_lamports": "0",
                "token_amount": "0"}
        if mint not in self.state:
            self.rejected += 1
            return fill
        vq, vt, rq, rt = self.reserves(mint)
        fail_draw = int(hashlib.sha256(cid.encode()).hexdigest()[:8], 16)
        if order["side"] == "buy":
            spend = int(order["quote_lamports"])
            if mint not in self.positions and len(self.positions) >= 5:
                self.rejected += 1
                return fill
            if spend * 10000 > decision_rq * 100:
                self.rejected += 1
                return fill
            if self.cash < spend + TX_FEE:
                self.rejected += 1
                return fill
            if fail_draw % 10000 < 200:
                self.cash -= TX_FEE
                fill["status"] = "failed"
                return fill
            net = spend * 10000 // (10000 + FEE_BPS)
            t = (net - 1) * vt // (vq + net - 1) if net > 1 else 0
            if t <= 0 or t > rt:
                self.rejected += 1
                return fill
            self.cash -= spend + TX_FEE
            pos = self.positions.setdefault(mint, [0, 0])
            pos[0] += t
            pos[1] += spend
            self.open_bought[mint] = self.open_bought.get(mint, 0) + spend
            off = self.offset.setdefault(mint, [0, 0])
            off[0] += net
            off[1] += t
            fill.update(status="filled", quote_lamports=str(spend),
                        token_amount=str(t))
            return fill
        # sell
        tokens = int(order["token_amount"])
        pos = self.positions.get(mint)
        if pos is None or pos[0] < tokens:
            self.rejected += 1
            return fill
        q = tokens * vq // (vt + tokens)
        if q > rq:
            self.rejected += 1
            return fill
        if fail_draw % 10000 < 200:
            self.cash -= TX_FEE
            fill["status"] = "failed"
            return fill
        proceeds = q - q * FEE_BPS // 10000
        self.cash += proceeds - TX_FEE
        removed_cost = pos[1] if pos[0] == tokens else pos[1] * tokens // pos[0]
        pos[0] -= tokens
        pos[1] -= removed_cost
        off = self.offset.setdefault(mint, [0, 0])
        off[0] -= q
        off[1] -= tokens
        if pos[0] == 0:
            del self.positions[mint]
            self.close_trip(mint)
        fill.update(status="filled", quote_lamports=str(proceeds),
                    token_amount=str(tokens))
        return fill

    def run(self, bot):
        bot.on_hello({
            "type": "hello", "capital": {"lamports": str(10 * SOL)},
            "caps": {"max_open_positions": 5, "max_orders_per_batch": 16,
                     "max_order_bps_of_real_reserve": 100},
            "latency_slots": 2})
        replies = []
        for slot in sorted(self.batches):
            # Resolve orders landing before this slot, then this slot's
            # events, then orders landing exactly on it.
            due = [p for p in self.pending if p[0] < slot]
            self.pending = [p for p in self.pending if p[0] >= slot]
            for _fs, order, drq in due:
                self.fills_out.append(self.resolve(order, drq))
            events = self.batches[slot]
            for ev in events:
                self.apply_event(ev)
            due = [p for p in self.pending if p[0] == slot]
            self.pending = [p for p in self.pending if p[0] > slot]
            for _fs, order, drq in due:
                self.fills_out.append(self.resolve(order, drq))
            account = {
                "cash_lamports": str(self.cash),
                "positions": [
                    {"mint": m, "token_amount": str(t),
                     "cost_lamports": str(c)}
                    for m, (t, c) in sorted(self.positions.items())]}
            msg = {"type": "batch", "seq": self.seq, "slot": slot,
                   "events": events, "marks": [],
                   "fills": self.fills_out, "account": account}
            self.fills_out = []
            reply = bot.on_batch(msg)
            replies.append(json.dumps(reply, sort_keys=True))
            assert reply["seq"] == self.seq
            assert len(reply["orders"]) <= 16
            self.seq += 1
            for order in reply["orders"]:
                self.orders_seen += 1
                drq = self.reserves(order["mint"])[2] \
                    if order["mint"] in self.state else 0
                self.pending.append((slot + 2, order, drq))
            eq = self.equity()
            self.peak_equity = max(self.peak_equity, eq)
            if self.peak_equity > 0:
                self.max_drawdown = max(
                    self.max_drawdown, 1.0 - eq / self.peak_equity)
        for _fs, order, drq in self.pending:
            self.resolve(order, drq)
        for mint in list(self.positions):
            self.force_close(mint)
        return {
            "final_sol": self.cash / SOL,
            "pnl_sol": self.cash / SOL - 10.0,
            "round_trips": len(self.round_trips),
            "max_drawdown": self.max_drawdown,
            "orders": self.orders_seen,
            "rejected": self.rejected,
            "batches": self.seq,
            "replies": replies,
        }


def protocol_smoke():
    """The shipped entrypoint answers hello/batch/done over stdio."""
    lines = [
        {"type": "hello", "protocol": "agent-fun/replay/v2", "seed": "7",
         "capital": {"lamports": str(10 * SOL)},
         "caps": {"max_open_positions": 5, "max_orders_per_batch": 16,
                  "max_order_bps_of_real_reserve": 100},
         "latency_slots": 2, "fees": {}},
        {"type": "batch", "seq": 0, "slot": 100, "events": [],
         "marks": [], "fills": [],
         "account": {"cash_lamports": str(10 * SOL), "positions": []}},
        {"type": "batch", "seq": 1, "slot": 101, "events": [
            {"event": "CreateEvent", "mint": "MintX", "creator": "DevX",
             "user": "DevX", "virtual_quote_reserves": str(30 * SOL),
             "virtual_token_reserves": "1073000000000000",
             "real_quote_reserves": "0",
             "real_token_reserves": "793100000000000"}],
         "marks": [], "fills": [],
         "account": {"cash_lamports": str(10 * SOL), "positions": []}},
        {"type": "done", "seq": 2, "reason": "end_of_data",
         "account": {"cash_lamports": str(10 * SOL), "positions": []}},
    ]
    proc = subprocess.run(
        [sys.executable, __file__.rsplit("/", 1)[0] + "/main.py"],
        input="\n".join(json.dumps(x) for x in lines) + "\n",
        capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(x) for x in proc.stdout.strip().splitlines()]
    assert [r["seq"] for r in replies] == [0, 1], replies
    assert all(r["type"] == "reply" for r in replies)
    return "protocol smoke ok (2 replies, clean exit)"


def main():
    print(protocol_smoke())
    module = load_bot_module()
    for mode in ("flow", "dip"):
        totals = []
        for seed in (11, 23, 37, 41):
            batches, coins = generate_window(seed)
            result = Engine(batches, coins).run(
                module.Bot({"mode": mode}))
            totals.append(result)
            print("%s seed=%d final=%.4f SOL pnl=%+.4f round_trips=%d "
                  "max_dd=%.3f orders=%d rejected=%d batches=%d"
                  % (mode, seed, result["final_sol"], result["pnl_sol"],
                     result["round_trips"], result["max_drawdown"],
                     result["orders"], result["rejected"],
                     result["batches"]))
        print("%s mean pnl=%+.4f SOL  min round_trips=%d"
              % (mode, sum(r["pnl_sol"] for r in totals) / len(totals),
                 min(r["round_trips"] for r in totals)))
    # Determinism: identical window, identical replies byte for byte.
    batches, coins = generate_window(11)
    first = Engine(batches, coins).run(module.Bot({"mode": "flow"}))
    batches, coins = generate_window(11)
    second = Engine(batches, coins).run(module.Bot({"mode": "flow"}))
    assert first["replies"] == second["replies"]
    assert first["final_sol"] == second["final_sol"]
    print("determinism ok (byte-identical replies)")


if __name__ == "__main__":
    main()
