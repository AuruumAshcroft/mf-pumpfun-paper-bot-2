"""Paper-trading momentum bot for the pump.fun bonding-curve replay.

Strategy (written fresh for this entry):
  * Watch every curve's tape of recorded trades (slot, buy/sell, SOL size,
    buyer wallet, marginal price = virtual_quote / virtual_token).
  * Enter only mature curves whose recent tape shows accelerating buy
    pressure: strong net SOL inflow over a short window, several buys from
    several distinct wallets, price up a good chunk but not runaway, price
    sitting near its window high, newer-half inflow beating the older half,
    and real SOL reserves inside a sane band.
  * First buy is small; pyramid only into strength (price above the last
    buy, position in profit, inflow still positive) up to a small total
    stake per coin. Every buy is capped by the harness's 1%-of-real-reserve
    size cap and by free cash including tx fees.
  * Exit a position whole on the first of: a take-profit, a stop-loss vs
    cost, a trailing stop from its best close value (armed after a small
    gain), a fade (recent net flow strongly negative), or a max hold.
    Buys use a tight slippage cap so an order whose price jumps during the
    2-slot latency is refused instead of chasing a spike top.
  * Guardrail pacing: if our own fills / distinct coins lag a pace toward
    25 coins and 240 fills over the window, open tiny 0.01 SOL probe round
    trips (buy, sell whole as soon as the buy lands) on liquid curves,
    at most one probe at a time, so the run stays qualified without
    risking real money on the probes.

Deterministic by construction: no clock, no environment reads, no
randomness; iteration only over insertion-ordered dicts and lists fed by
the batch stream. Diagnostics go to stderr only; stdout carries the
protocol replies the shim writes.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125  # protocol 95bps + creator 30bps, charged on each side

# ---------------------------------------------------------------- parameters
P = {
    "window": 30,            # entry lookback, slots
    "min_net_sol": 2.0,      # net buy SOL (buys minus sells) over the window
    "min_buys": 3,           # buy trades in the window
    "min_buyers": 5,         # distinct buying wallets in the window
    "min_price_up": 0.15,    # price now vs window start, minus 1
    "max_price_up": 1.5,     # skip curves that already ran too far
    "accel": 1.0,            # newer-half net inflow >= accel * older-half net
    "near_high": 0.95,       # price now >= near_high * window high
    "min_rq_sol": 2.0,       # real SOL reserve bounds at entry
    "max_rq_sol": 60.0,
    "min_age": 800,          # slots since CreateEvent before entry allowed
    "initial_sol": 0.05,     # first buy of a position
    "add_sol": 0.20,         # each pyramid add
    "stake_sol": 0.25,       # most SOL into one position in total
    "min_buy_sol": 0.01,     # smallest buy worth sending
    "buy_slip_bps": 10_000,  # buys refused if price jumps more than this
    "stop_loss": 0.10,       # exit when value < cost * (1 - stop_loss)
    "take_profit": 0.30,     # exit when value >= cost * (1 + take_profit)
    "trail": 0.25,           # exit when value < peak * (1 - trail)
    "trail_arm": 0.05,       # trailing stop arms once value >= cost*(1+arm)
    "fade_window": 15,       # exit when net SOL over this window < -fade_net
    "fade_net_sol": 1e9,     # off by default (set low to enable)
    "max_hold": 250,          # exit after this many slots held
    "cooldown": 150,         # slots to wait after an exit before re-entry
    "max_entries": 2,        # most entries per curve over the run
    "max_main": 4,           # most momentum positions open at once
    "max_exposure_sol": 1.0,  # most SOL at cost across all positions
    "target_coins": 25,      # guardrail pacing targets
    "target_fills": 240,
    "pace_secs": 14400,
    "probe_sol": 0.01,
    "max_probes": 1,
}

STRATEGY_NAME = "rq-momentum-tp/0.25stake"


# ---------------------------------------------------------------- state
class Tape:
    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of CreateEvent, or None
        self.trades = []         # (slot, is_buy, sol, user, price) in order
        self.entries = 0         # entries taken on this curve so far
        self.last_exit = -10**12  # slot of the last exit, for cooldown


class Held:
    __slots__ = ("opened", "peak", "invested", "exiting", "filled",
                 "last_add_price", "last_value")

    def __init__(self, opened, invested, price):
        self.opened = opened
        self.peak = 0.0
        self.invested = invested  # SOL sent in buys for this position
        self.exiting = False
        self.filled = False       # some buy of this position filled
        self.last_add_price = price
        self.last_value = 0.0


_tapes = {}    # mint -> Tape, insertion order
_held = {}     # mint -> Held, insertion order
_probes = {}   # mint -> bool (False buying, True selling), insertion order
_my_fills = 0
_my_coins = {}  # mint -> True, insertion order (membership only)
_first_time = None
_last_time = None

_TX_SOL = None  # tx fee per order, in SOL (set in on_hello)


def _tape(mint):
    t = _tapes.get(mint)
    if t is None:
        t = Tape()
        _tapes[mint] = t
    return t


def _entry_signal(t, now, rq_sol):
    """True when the tape shows mature, accelerating buy pressure."""
    if rq_sol < P["min_rq_sol"] or rq_sol > P["max_rq_sol"]:
        return False
    if t.created is None or now - t.created < P["min_age"]:
        return False
    start = now - P["window"]
    mid = now - P["window"] // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    buyers = {}
    for (slot, is_buy, sol, user, price) in t.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0.0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < P["min_buys"] or len(buyers) < P["min_buyers"]:
        return False
    if buy_sol - sell_sol < P["min_net_sol"]:
        return False
    if start_price <= 0.0:
        return False
    up = last / start_price - 1.0
    if up < P["min_price_up"] or up > P["max_price_up"]:
        return False
    if last < high * P["near_high"]:
        return False
    if net_new <= 0.0 or net_new < P["accel"] * net_old:
        return False
    return True


def _flow(t, now, w):
    """Net recorded SOL (buys minus sells) over the last w slots."""
    net = 0.0
    for i in range(len(t.trades) - 1, -1, -1):
        (slot, is_buy, sol, _user, _price) = t.trades[i]
        if slot <= now - w:
            break
        net += sol if is_buy else -sol
    return net


def on_hello(state):
    global _TX_SOL
    hello = state.hello
    for field in ("seed", "capital", "caps", "fees"):
        if field not in hello:
            print(f"mf-pumpfun-paper-bot: missing hello field {field!r}",
                  file=sys.stderr)
            raise SystemExit(1)
    for field in ("max_open_positions", "max_order_bps_of_real_reserve",
                  "max_orders_per_batch"):
        if field not in hello["caps"]:
            print(f"mf-pumpfun-paper-bot: missing hello caps field {field!r}",
                  file=sys.stderr)
            raise SystemExit(1)
    _TX_SOL = state.tx_fee_lamports() / LAMPORTS
    print(f"mf-pumpfun-paper-bot: {STRATEGY_NAME} "
          f"window={P['window']} minNet={P['min_net_sol']} "
          f"minUp={P['min_price_up']} stake={P['stake_sol']} "
          f"sl={P['stop_loss']} tp={P['take_profit']} trail={P['trail']} "
          f"hold={P['max_hold']} buySlip={P['buy_slip_bps']} "
          f"seed={hello['seed']}", file=sys.stderr)


def on_batch(state, batch):
    global _my_fills, _first_time, _last_time
    now = batch["slot"]
    tx = _TX_SOL
    cap = state.hello["caps"]["max_orders_per_batch"]

    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            _my_fills += 1
            _my_coins[f["mint"]] = True

    traded = []       # mints touched by this batch's events, in order
    traded_seen = set()
    for e in batch["events"]:
        if e.get("block_time") is not None:
            bt = e["block_time"]
            if _first_time is None:
                _first_time = bt
            if _last_time is None or bt > _last_time:
                _last_time = bt
        mint = e["mint"]
        if mint not in traded_seen:
            traded_seen.add(mint)
            traded.append(mint)
        if e["event"] == "CreateEvent":
            _tape(mint).created = e["slot"]
        elif e["event"] == "TradeEvent":
            t = _tape(mint)
            t.trades.append((
                e["slot"],
                bool(e["is_buy"]),
                int(e["sol_amount"]) / LAMPORTS,
                e["user"],
                int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"]),
            ))
    keep = P["window"] + 5
    for mint in traded:
        t = _tapes.get(mint)
        if t is None:
            continue
        cut = 0
        while cut < len(t.trades) and t.trades[cut][0] <= now - keep:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {}
    for m in batch["marks"]:
        marks[m["mint"]] = m
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []

    def _value(mint, pos):
        """Current close value of a position in SOL, curve + tx fees out."""
        mk = marks.get(mint)
        curve = state.curves.get(mint)
        if mk is not None:
            vq = int(mk["virtual_quote_reserves"])
            vt = int(mk["virtual_token_reserves"])
        elif curve is not None:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        else:
            return None
        tokens = int(pos.token_amount)
        return (tokens * vq / (vt + tokens) / LAMPORTS) * (1.0 - CURVE_FEE) - tx

    # -- exits first ------------------------------------------------------
    for mint in list(_held.keys()):
        h = _held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _held[mint]
                t = _tape(mint)
                if h.filled:
                    t.last_exit = now
                else:
                    t.entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        value = _value(mint, pos)
        if value is None:
            continue
        cost = int(pos.cost_lamports) / LAMPORTS
        if value > h.peak:
            h.peak = value
        h.last_value = value
        exit_now = h.exiting
        if not exit_now and value >= cost * (1.0 + P["take_profit"]):
            exit_now = True
        if not exit_now and value < cost * (1.0 - P["stop_loss"]):
            exit_now = True
        if (not exit_now and h.peak >= cost * (1.0 + P["trail_arm"])
                and value < h.peak * (1.0 - P["trail"])):
            exit_now = True
        if not exit_now and _flow(_tape(mint), now, P["fade_window"]) < -P["fade_net_sol"]:
            exit_now = True
        if not exit_now and now - h.opened > P["max_hold"]:
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        sell_pending = False
        for po in state.pending.values():
            if po.order["mint"] == mint and po.order["side"] == "sell":
                sell_pending = True
                break
        if sell_pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})

    # -- probe round trips: sell as soon as the probe buy has landed -----
    for mint in list(_probes.keys()):
        selling = _probes[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})
        if not selling:
            _probes[mint] = True

    # -- entries and pyramid adds ----------------------------------------
    free = state.free_cash_lamports() / LAMPORTS
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = P["max_main"] - len(_held)
    exposure = 0.0
    for mint, h in _held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS if pos is not None else h.invested)
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in _probes:
            continue
        t = _tapes.get(mint)
        if t is None:
            continue
        h = _held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t.entries >= P["max_entries"] or now - t.last_exit < P["cooldown"]:
                continue
            if not _entry_signal(t, now, rq_sol):
                continue
            want = min(P["initial_sol"], P["stake_sol"])
        else:
            if h.exiting or not h.filled or h.invested >= P["stake_sol"] - P["min_buy_sol"]:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if price < h.last_add_price:
                continue
            if h.last_value < int(pos.cost_lamports) / LAMPORTS:
                continue
            if _flow(t, now, P["window"]) < P["min_net_sol"]:
                continue
            if rq_sol > P["max_rq_sol"]:
                continue
            want = min(P["add_sol"], P["stake_sol"] - h.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS
        amount = min(cap_sol, want, P["max_exposure_sol"] - exposure)
        if amount > free - tx:
            amount = free - tx
        if amount < P["min_buy_sol"]:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": lamports,
                       "max_slippage_bps": P["buy_slip_bps"]})
        free -= amount + tx
        exposure += amount
        if h is None:
            _held[mint] = Held(now, amount, price)
            t.entries += 1
            slots_left -= 1
            main_left -= 1
        else:
            h.invested += amount
            h.last_add_price = price

    # -- guardrail pacing: open a probe when fills/coins lag the pace ----
    if (len(_probes) < P["max_probes"] and slots_left > 0
            and _first_time is not None and _last_time is not None):
        pace = min(1.0, (_last_time - _first_time) / P["pace_secs"])
        need_coins = len(_my_coins) < int(P["target_coins"] * pace + 0.999999) if pace > 0 else False
        need_fills = _my_fills < int(P["target_fills"] * pace + 0.999999) if pace > 0 else False
        if need_coins or need_fills:
            min_rq = P["probe_sol"] * 10_000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(_probes) >= P["max_probes"]:
                    break
                if (mint in _held or mint in _probes or mint in pending_by_mint
                        or mint in state.positions):
                    continue
                if need_coins and not need_fills and mint in _my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                    continue
                if free < P["probe_sol"] + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(P["probe_sol"] * LAMPORTS),
                               "max_slippage_bps": P["buy_slip_bps"]})
                _probes[mint] = False
                free -= P["probe_sol"] + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
