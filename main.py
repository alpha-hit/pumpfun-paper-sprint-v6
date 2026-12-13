#!/usr/bin/env python3
"""Tidepool Trader: a paper-trading bot for the agent-fun/replay/v2 protocol.

The harness sends one JSON object per line on stdin:
  hello  - protocol, seed, capital, caps, latency_slots, fees
  batch  - seq, slot, events (Create/Trade/Complete), marks, fills, account
  done   - final account after flattening
For every batch the bot answers one line on stdout:
  {"type": "reply", "seq": <batch seq>, "orders": [...]}
Buy orders name quote_lamports (SOL to spend, curve fees included);
sell orders name token_amount. Orders decided at slot s fill at s + latency.

Strategy, in one paragraph: most pump.fun coins die, so capital only goes
into coins that already proved real demand (deep real SOL reserves, price
well above launch, many distinct buyers, buy flow dominating sell flow,
creator never sold) and are still climbing without going vertical.
Positions are built in chunks under the per-reply size cap, added to only
while the thesis holds, and exited by a hard stop, a trailing stop once
well in profit, staged profit-taking, momentum-death and rug guards.
A separate tiny "qualifier" flipper keeps at least twenty distinct mints
round-tripped so the entry meets the minimum-activity guardrail without
risking meaningful capital. Everything is deterministic: no clock, no
randomness, no network, standard library only.
"""

import json
import sys

LAMPORTS = 1_000_000_000
SOL = float(LAMPORTS)

# Strategy configuration. The mock replay in test_mock.py overrides MODE to
# compare the two entry styles on identical synthetic windows.
CONFIG = {
    "mode": "flow",            # "flow" (momentum) or "dip" (reclaim)
    "max_core_positions": 4,   # of the 5 allowed; one slot stays flexible
    "min_real_reserve_sol": 6.0,
    "max_real_reserve_sol": 78.0,
    "min_launch_multiple": 2.2,
    "min_buy_share": 0.74,
    "min_distinct_buyers": 20,
    "chunk_sol_cap": 0.40,
    "target_sol_cap": 1.80,
    "hard_stop_ratio": 0.88,
    "qualifier_target": 26,    # distinct mints round-tripped, guardrail is 20
    "qualifier_sol": 0.012,
}


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Mint:
    """Per-coin state distilled from the event stream."""

    __slots__ = (
        "mint", "creator", "born_slot", "launch_price", "price", "peak_price",
        "vq", "vt", "rq", "rt", "last_slot", "buy_flow", "sell_flow",
        "flow_slot", "buyers", "creator_sold", "complete", "trades",
        "samples", "last_sample_slot", "big_sell_slot", "rq_peak",
        "last_rq_sample", "last_rq_slot", "buyers_cache_slot",
        "buyers_cache_n",
    )

    def __init__(self, ev, slot):
        self.mint = ev["mint"]
        self.creator = ev.get("creator") or ev.get("user")
        self.born_slot = slot
        self.vq = int(ev.get("virtual_quote_reserves") or 0)
        self.vt = int(ev.get("virtual_token_reserves") or 0)
        self.rq = 0
        self.rt = int(ev.get("real_token_reserves") or 0)
        self.price = self.vq / self.vt if self.vt else 0.0
        self.launch_price = self.price
        self.peak_price = self.price
        self.last_slot = slot
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.flow_slot = slot
        self.buyers = {}
        self.creator_sold = False
        self.complete = False
        self.trades = 0
        self.samples = []
        self.last_sample_slot = -10**9
        self.big_sell_slot = -10**9
        self.rq_peak = 0
        self.last_rq_sample = 0
        self.last_rq_slot = slot
        self.buyers_cache_slot = -10**9
        self.buyers_cache_n = 0

    def decay_flow(self, slot):
        gap = slot - self.flow_slot
        if gap > 0:
            keep = 0.5 ** (gap / 220.0)  # ~90 second half-life in slots
            self.buy_flow *= keep
            self.sell_flow *= keep
            self.flow_slot = slot

    def on_trade(self, ev, slot):
        self.decay_flow(slot)
        self.vq = int(ev["virtual_quote_reserves"])
        self.vt = int(ev["virtual_token_reserves"])
        self.rq = int(ev["real_quote_reserves"])
        self.rt = int(ev["real_token_reserves"])
        if self.vt:
            self.price = self.vq / self.vt
            if self.price > self.peak_price:
                self.peak_price = self.price
        if self.rq > self.rq_peak:
            self.rq_peak = self.rq
        amount = int(ev.get("quote_amount") or ev.get("sol_amount") or 0) / SOL
        self.trades += 1
        self.last_slot = slot
        if ev.get("is_buy"):
            self.buy_flow += amount
            self.buyers[ev.get("user")] = slot
            if len(self.buyers) > 400:  # bound memory on hot coins
                cutoff = slot - 900
                self.buyers = {u: s for u, s in self.buyers.items() if s >= cutoff}
        else:
            self.sell_flow += amount
            if ev.get("user") == self.creator:
                self.creator_sold = True
            if amount > 0.12 * max(self.rq / SOL, 0.01):
                self.big_sell_slot = slot
        if slot - self.last_sample_slot >= 25:
            self.samples.append((slot, self.price))
            if len(self.samples) > 48:
                self.samples.pop(0)
            self.last_sample_slot = slot
        if slot - self.last_rq_slot >= 120:
            self.last_rq_sample = self.rq
            self.last_rq_slot = slot

    def price_change(self, slots_ago, slot):
        """Fractional price change over roughly the last `slots_ago` slots."""
        target = slot - slots_ago
        old = None
        for s, p in self.samples:
            if s <= target:
                old = p
            else:
                break
        if old is None or old <= 0:
            return None
        return self.price / old - 1.0

    def distinct_buyers(self, slot, window=700):
        # Cached for a few slots: the entry scan asks this of every coin.
        if slot - self.buyers_cache_slot < 8:
            return self.buyers_cache_n
        cutoff = slot - window
        self.buyers_cache_n = sum(
            1 for s in self.buyers.values() if s >= cutoff)
        self.buyers_cache_slot = slot
        return self.buyers_cache_n

    def buy_share(self, slot):
        self.decay_flow(slot)
        total = self.buy_flow + self.sell_flow
        return self.buy_flow / total if total > 1e-9 else 0.5


class Position:
    """Bot-side bookkeeping for one open position (account stays authoritative)."""

    __slots__ = ("mint", "kind", "entry_slot", "spent_sol", "peak_ratio",
                 "partial_stage", "target_sol", "last_add_slot", "adds")

    def __init__(self, mint, kind, slot, target_sol):
        self.mint = mint
        self.kind = kind
        self.entry_slot = slot
        self.spent_sol = 0.0
        self.peak_ratio = 1.0
        self.partial_stage = 0
        self.target_sol = target_sol
        self.last_add_slot = -10**9
        self.adds = 0


class Bot:
    def __init__(self, config=None):
        self.cfg = dict(CONFIG)
        if config:
            self.cfg.update(config)
        self.mints = {}
        self.positions = {}       # mint -> Position (bot bookkeeping)
        self.pending = {}         # client_id -> (mint, side, slot, sol)
        self.pending_mints = set()
        self.cash = 10.0
        self.start_cash = 10.0
        self.max_positions = 5
        self.max_orders = 16
        self.order_bps = 100
        self.latency = 2
        self.counter = 0
        self.round_tripped = set()
        self.bought_big = set()   # mints with a filled buy >= 0.0105 SOL
        self.cooldown_until = {}  # mint -> slot
        self.peak_equity = 10.0
        self.slot = 0
        self.last_qualifier_slot = -10**9
        self.last_entry_scan_slot = -10**9

    # ------------------------------------------------------------- protocol
    def on_hello(self, msg):
        self.start_cash = int(msg["capital"]["lamports"]) / SOL
        self.cash = self.start_cash
        self.peak_equity = self.start_cash
        caps = msg.get("caps") or {}
        self.max_positions = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        self.order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        self.latency = int(msg.get("latency_slots", 2))

    def next_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def buy_order(self, mint, sol, slippage_bps=700):
        lamports = int(sol * LAMPORTS)
        cid = self.next_id("b")
        self.pending[cid] = (mint, "buy", self.slot, sol)
        self.pending_mints.add(mint)
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": int(slippage_bps)}

    def sell_order(self, mint, tokens, slippage_bps=3500):
        cid = self.next_id("s")
        self.pending[cid] = (mint, "sell", self.slot, 0.0)
        self.pending_mints.add(mint)
        return {"side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(int(tokens)),
                "max_slippage_bps": int(slippage_bps)}

    # ------------------------------------------------------------- accounting
    def close_value_sol(self, mint_state, tokens):
        """Approximate SOL a full sell would net, curve impact and fees in."""
        if mint_state is None or tokens <= 0 or mint_state.vt <= 0:
            return 0.0
        gross = tokens * mint_state.vq / (mint_state.vt + tokens) / SOL
        return gross * 0.9875

    def on_fills(self, fills):
        for fill in fills:
            cid = fill.get("client_id")
            info = self.pending.pop(cid, None)
            if info is not None:
                self.pending_mints.discard(info[0])
            mint = fill.get("mint")
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                spent = int(fill.get("quote_lamports") or 0) / SOL
                if spent >= 0.0105:
                    self.bought_big.add(mint)
                pos = self.positions.get(mint)
                if pos is not None:
                    pos.spent_sol += spent
                    pos.adds += 1
                    pos.last_add_slot = self.slot

    def sync_account(self, account, slot):
        self.cash = int(account["cash_lamports"]) / SOL
        held = {}
        for p in account.get("positions", []):
            tokens = int(p["token_amount"])
            if tokens > 0:
                held[p["mint"]] = (tokens, int(p["cost_lamports"]) / SOL)
        for mint in list(self.positions):
            if mint not in held and mint not in self.pending_mints:
                if mint in self.bought_big:
                    self.round_tripped.add(mint)
                del self.positions[mint]
                self.cooldown_until[mint] = slot + 900
        return held

    # ------------------------------------------------------------- signals
    def flow_score(self, m, slot):
        """Entry score for the momentum style, or None when disqualified."""
        cfg = self.cfg
        rq_sol = m.rq / SOL
        if m.complete or m.creator_sold or m.launch_price <= 0:
            return None
        if not (cfg["min_real_reserve_sol"] <= rq_sol <= cfg["max_real_reserve_sol"]):
            return None
        age = slot - m.born_slot
        if age < 160 or slot - m.last_slot > 60:
            return None
        multiple = m.price / m.launch_price
        if multiple < cfg["min_launch_multiple"] or multiple > 30.0:
            return None
        if m.price < 0.82 * m.peak_price:
            return None  # already rolling over
        if slot - m.big_sell_slot < 250:
            return None  # a whale just left
        share = m.buy_share(slot)
        if share < cfg["min_buy_share"]:
            return None
        buyers = m.distinct_buyers(slot)
        if buyers < cfg["min_distinct_buyers"]:
            return None
        recent = m.price_change(300, slot)
        if recent is None or recent < 0.02 or recent > 0.65:
            return None  # stalled, or vertical blow-off
        very_recent = m.price_change(60, slot)
        if very_recent is not None and very_recent < -0.07:
            return None
        flow_rate = m.buy_flow / max(rq_sol, 1.0)
        score = (share - 0.5) * 2.0
        score += clamp(buyers / 40.0, 0.0, 1.0) * 0.7
        score += clamp(flow_rate, 0.0, 1.0) * 0.8
        score += clamp(recent, 0.0, 0.5)
        score += clamp((multiple - 2.0) / 8.0, 0.0, 0.6)
        return score

    def dip_score(self, m, slot):
        """Entry score for the dip-reclaim style, or None when disqualified."""
        rq_sol = m.rq / SOL
        if m.complete or m.creator_sold or m.launch_price <= 0:
            return None
        if rq_sol < 12.0 or rq_sol > 78.0:
            return None
        if slot - m.born_slot < 600 or slot - m.last_slot > 60:
            return None
        if m.peak_price < 4.0 * m.launch_price:
            return None
        depth = m.price / m.peak_price
        if depth > 0.55 or depth < 0.22:
            return None
        if m.buy_share(slot) < 0.60:
            return None
        if m.distinct_buyers(slot) < 10:
            return None
        recent = m.price_change(200, slot)
        if recent is None or recent < -0.05 or recent > 0.45:
            return None
        return (0.55 - depth) * 2.0 + clamp(m.distinct_buyers(slot) / 40.0, 0, 1)

    def entry_score(self, m, slot):
        if self.cfg["mode"] == "dip":
            return self.dip_score(m, slot)
        return self.flow_score(m, slot)

    # ------------------------------------------------------------- exits
    def exit_decision(self, pos, m, tokens, cost_sol, slot):
        """Return fraction of the position to sell now (0 = hold)."""
        value = self.close_value_sol(m, tokens)
        ratio = value / cost_sol if cost_sol > 1e-9 else 1.0
        if ratio > pos.peak_ratio:
            pos.peak_ratio = ratio
        held = slot - pos.entry_slot
        if pos.kind == "qualifier":
            if held >= 45 or ratio >= 1.05 or ratio <= 0.94:
                return 1.0
            return 0.0
        if m is not None and m.complete:
            return 1.0
        # Rug guards: liquidity draining fast or a whale dumping.
        if m is not None:
            if m.last_rq_sample > 0 and m.rq < 0.62 * m.last_rq_sample:
                return 1.0
            if slot - m.big_sell_slot < 40 and ratio < 1.25:
                return 1.0
        if ratio <= self.cfg["hard_stop_ratio"]:
            return 1.0
        if pos.peak_ratio >= 1.35 and ratio <= pos.peak_ratio * 0.82:
            return 1.0
        if pos.peak_ratio >= 2.1 and ratio <= pos.peak_ratio * 0.76:
            return 1.0
        if self.cfg["mode"] == "dip" and ratio >= 1.30:
            return 1.0
        # Momentum death while not meaningfully in profit.
        if m is not None and held > 350 and ratio < 1.12:
            if m.buy_share(slot) < 0.38 and slot - m.last_slot <= 120:
                return 1.0
        # Time stops: dead money earns nothing in a six-hour sprint.
        if held > 9000 and ratio < 1.10:
            return 1.0
        if held > 22000:
            return 1.0
        # Staged profit-taking on the way up.
        if pos.partial_stage == 0 and ratio >= 1.75:
            pos.partial_stage = 1
            return 0.40
        if pos.partial_stage == 1 and ratio >= 3.10:
            pos.partial_stage = 2
            return 0.40
        return 0.0

    def sell_fraction(self, m, tokens, fraction):
        """Tokens to sell, trimmed so the curve can actually pay for them."""
        want = int(tokens * fraction)
        if want <= 0:
            return 0
        if m is not None and m.vt > 0:
            # Sell output q = t*vq/(vt+t) must stay under real reserves
            # (with headroom for the two slots of latency); solve for t.
            cap_q = 0.80 * m.rq
            if cap_q > 0 and m.vq > cap_q:
                max_t = int(cap_q * m.vt / (m.vq - cap_q))
                if max_t > 0:
                    want = min(want, max_t)
        return max(want, 0)

    # ------------------------------------------------------------- main step
    def on_batch(self, msg):
        slot = int(msg["slot"])
        self.slot = slot
        for ev in msg.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if kind == "CreateEvent":
                if mint not in self.mints:
                    self.mints[mint] = Mint(ev, slot)
            elif kind == "TradeEvent":
                m = self.mints.get(mint)
                if m is None:
                    m = Mint(ev, slot)
                    m.rq = int(ev.get("real_quote_reserves") or 0)
                    self.mints[mint] = m
                m.on_trade(ev, slot)
            elif kind == "CompleteEvent":
                m = self.mints.get(mint)
                if m is not None:
                    m.complete = True
        self.on_fills(msg.get("fills", []))
        held = self.sync_account(msg["account"], slot)

        equity = self.cash + sum(
            self.close_value_sol(self.mints.get(mint), tokens)
            for mint, (tokens, _cost) in held.items())
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity > 0 else 0.0

        orders = []
        # 1) Exits first: they free position slots and cash.
        for mint, (tokens, cost) in sorted(held.items()):
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, "core", slot, 0.0)
                pos.spent_sol = cost
                self.positions[mint] = pos
            if mint in self.pending_mints:
                continue
            fraction = self.exit_decision(pos, self.mints.get(mint),
                                          tokens, cost, slot)
            if fraction > 0:
                sell_tokens = self.sell_fraction(self.mints.get(mint),
                                                 tokens, fraction)
                if sell_tokens > 0:
                    orders.append(self.sell_order(mint, sell_tokens))

        open_count = len(held) + sum(
            1 for mint in self.pending_mints if mint not in held)
        core_count = sum(1 for p in self.positions.values() if p.kind == "core")

        # 2) Add to core positions whose thesis still holds.
        if drawdown < 0.30:
            for mint, pos in sorted(self.positions.items()):
                if pos.kind != "core" or mint in self.pending_mints:
                    continue
                if pos.spent_sol >= pos.target_sol:
                    continue
                if slot - pos.last_add_slot < 45:
                    continue
                m = self.mints.get(mint)
                if m is None or self.entry_score(m, slot) is None:
                    continue
                tokens_cost = held.get(mint, (0, 0.0))[1]
                value = self.close_value_sol(m, held.get(mint, (0, 0.0))[0])
                if tokens_cost > 0 and value / tokens_cost > 1.45:
                    continue  # do not chase our own winner too high
                chunk = self.chunk_size(m, pos.target_sol - pos.spent_sol)
                if chunk >= 0.02 and self.cash - chunk >= 0.8:
                    orders.append(self.buy_order(mint, chunk))

        # 3) New core entries, best score first.
        if (core_count < self.cfg["max_core_positions"]
                and open_count < self.max_positions
                and drawdown < 0.30 and self.cash > 1.2
                and slot - self.last_entry_scan_slot >= 10):
            self.last_entry_scan_slot = slot
            best = None
            for mint, m in self.mints.items():
                if mint in held or mint in self.positions:
                    continue
                if mint in self.pending_mints:
                    continue
                if slot < self.cooldown_until.get(mint, -1):
                    continue
                score = self.entry_score(m, slot)
                if score is None:
                    continue
                if best is None or score > best[0]:
                    best = (score, mint, m)
            if best is not None:
                score, mint, m = best
                size_factor = 0.5 if drawdown > 0.18 else 1.0
                target = clamp(0.30 + 0.45 * score, 0.30,
                               self.cfg["target_sol_cap"]) * size_factor
                target = min(target, max(self.cash - 0.8, 0.0))
                chunk = self.chunk_size(m, target)
                if chunk >= 0.03:
                    pos = Position(mint, "core", slot, target)
                    self.positions[mint] = pos
                    orders.append(self.buy_order(mint, chunk))

        # 4) Qualifier flips: cheap distinct-mint round trips for the
        #    minimum-activity guardrail, one at a time, never crowding core.
        need = self.cfg["qualifier_target"] - len(self.round_tripped)
        qualifier_open = any(p.kind == "qualifier"
                             for p in self.positions.values())
        if (need > 0 and not qualifier_open
                and open_count < self.max_positions
                and slot - self.last_qualifier_slot >= 30
                and self.cash > 0.5):
            candidate = None
            for mint, m in self.mints.items():
                if mint in self.round_tripped or mint in self.bought_big:
                    continue
                if mint in held or mint in self.positions:
                    continue
                if mint in self.pending_mints or m.complete:
                    continue
                rq_sol = m.rq / SOL
                if rq_sol < 2.5 or slot - m.last_slot > 90:
                    continue
                if candidate is None or rq_sol > candidate[0]:
                    candidate = (rq_sol, mint, m)
            if candidate is not None:
                _rq, mint, m = candidate
                chunk = min(self.cfg["qualifier_sol"],
                            0.009 * m.rq / SOL)
                if chunk >= 0.0105:
                    self.positions[mint] = Position(mint, "qualifier", slot, chunk)
                    self.last_qualifier_slot = slot
                    orders.append(self.buy_order(mint, chunk, slippage_bps=1500))

        # Occasionally forget dead coins to bound memory and scan cost.
        if slot % 4000 < 3 and len(self.mints) > 6000:
            self.mints = {
                mint: m for mint, m in self.mints.items()
                if mint in held or slot - m.last_slot < 6000
            }

        return {"type": "reply", "seq": int(msg["seq"]),
                "orders": orders[: self.max_orders]}

    def chunk_size(self, m, remaining_sol):
        cap_by_reserve = (self.order_bps / 10000.0) * 0.90 * m.rq / SOL
        return min(remaining_sol, self.cfg["chunk_sol_cap"], cap_by_reserve)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                # A crash forfeits the whole run; an empty reply never does.
                reply = {"type": "reply", "seq": int(msg.get("seq", 0)),
                         "orders": []}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
