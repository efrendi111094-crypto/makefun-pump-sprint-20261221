#!/usr/bin/env python3
"""Pump.fun 6h paper sprint bot (agent-fun/replay/v2, NDJSON over stdio).

Strategy: regime-gated pullback entries on mid-curve coins only.
A coin must have real SOL reserve in the curve (so our order fits the
1%-of-real-reserve cap and the coin has survived its first minutes),
be well above its first-seen price (proven demand), yet pulled back
from its peak (not buying the top / dead-cat bounce guard: net buy
flow over the recent window must still be positive and the last
trades must not be a sell cascade). Small fixed size, at most four
concurrent positions, hard stop-loss, take-profit, trailing stop
after a good run, time stop, and a halt on new entries after two
consecutive stop-outs. A late-window relaxation makes sure the
20-distinct-mints guardrail is met with tiny orders if needed.
Deterministic, standard library only.
"""
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- sizing / risk knobs -------------------------------------------------
ORDER_SOL = 0.15            # normal position size
SMALL_SOL = 0.03            # guardrail-filler size (min buy is 0.01)
MAX_OPEN = 4                # harness cap is 5; keep one slot spare
MAX_ROUND_TRIPS = 44
STOP_LOSS = 0.78            # exit at -22% from entry price
TAKE_PROFIT = 1.50          # exit at +50%
TRAIL_ARM = 1.28            # trailing stop arms at +28%
TRAIL_GAP = 0.84            # ... and exits 16% below the peak since entry
TIME_STOP_SLOTS = 5200      # ~35 min at 0.4 s/slot
NO_NEW_AFTER_SLOTS = 88000  # 6 h window is ~100k slots; stop late entries
SLIPPAGE_BPS = 600

# --- entry filters -------------------------------------------------------
MIN_REAL_SOL = 4.0          # real reserve floor (order-cap + survival)
MAX_REAL_SOL = 78.0         # stay off the graduation cliff edge
MIN_AGE_SLOTS = 120         # coin must be a minute or two old
MIN_RUNUP = 1.22            # price >= 1.22x first-seen price
PULLBACK_LO = 0.60          # price between 60% and 93% of peak
PULLBACK_HI = 0.93
FLOW_WINDOW = 900           # slots of trade flow we summarise
MIN_NET_FLOW_SOL = 0.15     # net buy flow in window must exceed this
MIN_BUYERS = 5              # distinct recent buyers
MAX_SELL_SHARE = 0.47       # sells may be at most 47% of window volume


class Coin:
    __slots__ = ("mint", "first_slot", "first_price", "peak_price",
                 "price", "real_sol", "flow", "complete", "last_slot")

    def __init__(self, mint, slot, price, real_sol):
        self.mint = mint
        self.first_slot = slot
        self.first_price = price
        self.peak_price = price
        self.price = price
        self.real_sol = real_sol
        self.flow = deque()          # (slot, signed_sol, user)
        self.complete = False
        self.last_slot = slot


class Position:
    __slots__ = ("mint", "entry_price", "entry_slot", "peak_price",
                 "token_amount", "cost_lamports", "pending_sell")

    def __init__(self, mint, price, slot):
        self.mint = mint
        self.entry_price = price
        self.entry_slot = slot
        self.peak_price = price
        self.token_amount = 0
        self.cost_lamports = 0
        self.pending_sell = False


def price_of(virtual_quote, virtual_token):
    vt = int(virtual_token)
    if vt <= 0:
        return 0.0
    return int(virtual_quote) / vt


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}          # mint -> Position
        self.pending_buys = set()
        self.traded_mints = set()
        self.round_trips = 0
        self.consecutive_stops = 0
        self.halted_until = -1       # slot until which new entries pause
        self.first_slot = None
        self.cash = 10 * LAMPORTS
        self.order_seq = 0
        self.max_open_cap = 5
        self.max_order_bps = 100

    # -- bookkeeping ------------------------------------------------------
    def note_coin(self, mint, slot, price, real_sol):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot, price, real_sol)
            self.coins[mint] = coin
        if price > 0:
            coin.price = price
            if price > coin.peak_price:
                coin.peak_price = price
        coin.real_sol = real_sol
        coin.last_slot = slot
        return coin

    def prune_flow(self, coin, slot):
        flow = coin.flow
        while flow and slot - flow[0][0] > FLOW_WINDOW:
            flow.popleft()

    def flow_stats(self, coin, slot):
        self.prune_flow(coin, slot)
        net = 0.0
        gross = 0.0
        sell_vol = 0.0
        buyers = set()
        for _, signed, user in coin.flow:
            net += signed
            gross += abs(signed)
            if signed > 0:
                buyers.add(user)
            else:
                sell_vol -= signed
        sell_share = sell_vol / gross if gross > 0 else 1.0
        return net, sell_share, len(buyers)

    # -- exits ------------------------------------------------------------
    def exit_orders(self, slot):
        orders = []
        for mint, pos in list(self.positions.items()):
            coin = self.coins.get(mint)
            if coin is None or pos.pending_sell or pos.token_amount <= 0:
                continue
            price = coin.price
            if price > pos.peak_price:
                pos.peak_price = price
            ratio = price / pos.entry_price if pos.entry_price > 0 else 1.0
            peak_ratio = pos.peak_price / pos.entry_price
            reason = None
            if coin.complete:
                reason = "complete"
            elif ratio <= STOP_LOSS:
                reason = "stop"
            elif ratio >= TAKE_PROFIT:
                reason = "target"
            elif peak_ratio >= TRAIL_ARM and price <= pos.peak_price * TRAIL_GAP:
                reason = "trail"
            elif slot - pos.entry_slot >= TIME_STOP_SLOTS:
                reason = "time"
            if reason:
                pos.pending_sell = True
                self.order_seq += 1
                orders.append({
                    "side": "sell",
                    "client_id": f"s{self.order_seq}-{reason}",
                    "mint": mint,
                    "token_amount": str(pos.token_amount),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                if reason == "stop":
                    self.consecutive_stops += 1
                    if self.consecutive_stops >= 2:
                        # Two stop-outs in a row: cool down, do not quit.
                        self.halted_until = slot + 45000
                        self.consecutive_stops = 0
                elif reason in ("target", "trail"):
                    self.consecutive_stops = 0
        return orders

    # -- entries ----------------------------------------------------------
    def entry_candidate(self, coin, slot, relaxed):
        if coin.complete or coin.mint in self.positions:
            return False
        if coin.mint in self.pending_buys or coin.mint in self.traded_mints:
            return False   # one shot per mint; no chasing a coin twice
        if not (MIN_REAL_SOL <= coin.real_sol <= MAX_REAL_SOL):
            return False
        if slot - coin.first_slot < MIN_AGE_SLOTS:
            return False
        if coin.first_price <= 0 or coin.peak_price <= 0:
            return False
        runup = coin.price / coin.first_price
        pullback = coin.price / coin.peak_price
        net, sell_share, buyers = self.flow_stats(coin, slot)
        if relaxed:
            return (runup >= 1.25 and 0.55 <= pullback <= 0.93
                    and net >= 0.15 and sell_share <= 0.50 and buyers >= 4)
        return (runup >= MIN_RUNUP
                and PULLBACK_LO <= pullback <= PULLBACK_HI
                and net >= MIN_NET_FLOW_SOL
                and sell_share <= MAX_SELL_SHARE
                and buyers >= MIN_BUYERS)

    def entry_orders(self, slot, budget):
        orders = []
        if budget <= 0 or self.round_trips >= MAX_ROUND_TRIPS:
            return orders
        elapsed = slot - (self.first_slot or slot)
        if elapsed >= NO_NEW_AFTER_SLOTS:
            return orders
        open_count = len(self.positions) + len(self.pending_buys)
        # Guardrail: need >= 20 distinct mints. If we are behind pace,
        # relax filters and shrink size; a halted bot still fills the
        # guardrail with tiny orders rather than failing it outright.
        distinct = len(self.traded_mints) + len(self.pending_buys)
        # Pace: aim for 24 distinct mints by slot 78000 of the window.
        expected = 24.0 * elapsed / 78000.0
        behind = distinct < 22 and elapsed > 9000 and distinct < expected - 1.5
        cooling = slot < self.halted_until
        if cooling and not behind:
            return orders
        relaxed = behind
        size_sol = SMALL_SOL if (behind or cooling) else ORDER_SOL

        candidates = []
        for coin in self.coins.values():
            if slot - coin.last_slot > 1500:
                continue
            if self.entry_candidate(coin, slot, relaxed):
                net, _, buyers = self.flow_stats(coin, slot)
                score = net + 0.05 * buyers + 0.01 * coin.real_sol
                candidates.append((score, coin))
        candidates.sort(key=lambda item: -item[0])

        for _, coin in candidates:
            if len(orders) >= budget or open_count >= MAX_OPEN:
                break
            # Respect the harness cap: order <= bps of real reserve.
            cap_lamports = int(coin.real_sol * LAMPORTS
                               * self.max_order_bps / 10000 * 0.92)
            want = int(size_sol * LAMPORTS)
            amount = min(want, cap_lamports)
            if amount < 12_000_000:      # guardrail min buy is 0.01 SOL
                continue
            if amount > self.cash - LAMPORTS // 2:
                continue
            self.pending_buys.add(coin.mint)
            self.order_seq += 1
            orders.append({
                "side": "buy",
                "client_id": f"b{self.order_seq}",
                "mint": coin.mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            open_count += 1
        return orders

    # -- message handling ---------------------------------------------------
    def on_hello(self, msg):
        self.cash = int(msg["capital"]["lamports"])
        caps = msg.get("caps") or {}
        self.max_open_cap = int(caps.get("max_open_positions", 5))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))

    def on_batch(self, msg):
        slot = int(msg["slot"])
        if self.first_slot is None:
            self.first_slot = slot
        for fill in msg.get("fills") or []:
            self.on_fill(fill, slot)
        account = msg.get("account") or {}
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        for pos in account.get("positions") or []:
            held = self.positions.get(pos["mint"])
            if held is not None:
                held.token_amount = int(pos["token_amount"])
                held.cost_lamports = int(pos["cost_lamports"])
        for event in msg.get("events") or []:
            self.on_event(event, slot)
        for mark in msg.get("marks") or []:
            price = price_of(mark["virtual_quote_reserves"],
                             mark["virtual_token_reserves"])
            real_sol = int(mark["real_quote_reserves"]) / LAMPORTS
            self.note_coin(mark["mint"], int(mark.get("slot", slot)),
                           price, real_sol)
        orders = self.exit_orders(slot)
        orders += self.entry_orders(slot, 16 - len(orders))
        return {"type": "reply", "seq": msg["seq"], "orders": orders[:16]}

    def on_fill(self, fill, slot):
        mint = fill["mint"]
        if fill["side"] == "buy":
            self.pending_buys.discard(mint)
            if fill["status"] == "filled":
                coin = self.coins.get(mint)
                price = coin.price if coin else 0.0
                self.positions[mint] = Position(mint, price, slot)
                self.traded_mints.add(mint)
        else:
            pos = self.positions.get(mint)
            if pos is not None:
                pos.pending_sell = False
                if fill["status"] == "filled":
                    del self.positions[mint]
                    self.round_trips += 1

    def on_event(self, event, slot):
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            return
        ev_slot = int(event.get("slot", slot))
        if kind == "CreateEvent":
            price = price_of(event["virtual_sol_reserves"],
                             event["virtual_token_reserves"])
            self.note_coin(mint, ev_slot, price, 0.0)
        elif kind == "TradeEvent":
            price = price_of(event["virtual_sol_reserves"],
                             event["virtual_token_reserves"])
            real_sol = int(event["real_sol_reserves"]) / LAMPORTS
            coin = self.note_coin(mint, ev_slot, price, real_sol)
            sol = int(event["sol_amount"]) / LAMPORTS
            signed = sol if event.get("is_buy") else -sol
            coin.flow.append((ev_slot, signed, event.get("user", "")))
            self.prune_flow(coin, ev_slot)
        elif kind == "CompleteEvent":
            coin = self.coins.get(mint)
            if coin is not None:
                coin.complete = True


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
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
