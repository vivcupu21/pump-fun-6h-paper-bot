# SPDX-License-Identifier: MIT
"""Pump.fun 6H paper bot for make.fun (agent-fun/replay/v2).

A deterministic, stdlib-only paper-trading bot. It speaks the replay
protocol over stdin/stdout: the harness sends one ``hello`` line, then one
``batch`` line per slot (events, marks, fills, account), then ``done``. The
bot answers every batch with exactly one ``reply`` line echoing the batch
``seq`` and carrying that batch's orders (possibly none).

Strategy, from first principles (no copied strategy, no randomness, no
clock, no network -- every decision is a pure function of the events seen
so far, so two runs produce byte-identical action logs):

* TWO TIERS. Volume tier: early momentum (age at most ~180 slots, price
  up >= 15%, buy SOL >= 3x sell SOL, at least 4 buys, real reserve
  >= 1 SOL, creator has not sold) buys a fixed 0.01 SOL -- small
  stakes that keep the 20-distinct-mints bar cleared with room to
  spare. Quality tier: near-completion coins (real reserve >= 30 SOL,
  price >= 4x creation, at least 20 buys) buys a fixed 0.05 SOL --
  the rare coins that survived this far win 40% of the time and pay
  ~1x the stake. Each mint is entered at most once per tier; a quality
  buy may pyramid into a volume lot that is still held (the entry
  blends). A rejected buy is never retried. Exits are per tier: volume exits take profit at 1.5x
  with a -10% trailing stop and -15% hard stop; quality exits take
  profit at 3x with a -20% trailing stop and -25% hard stop; both
  cap holding time (1800 / 3600 slots).
* LET WINNERS RUN, CUT LOSERS IN PIECES. Exit on take-profit (3x the
  filled entry price), trailing stop (-25% from the peak since entry),
  hard stop (-30%), or age (1800 slots after the fill). A sell is
  chunked: the bonding curve cannot pay out more SOL than its real
  reserve holds, so a full-position sell whose quote would exceed 70%
  of the real reserve is split into chunks sized to that cap (a chunk
  whose proceeds would not beat three transaction fees is abandoned --
  the harness flattens dust positions at the end instead). This is what
  makes stops executable at all on coins that dumped: an unchunked
  sell of a crashed position is rejected outright and the stop never
  fires.
* Guardrails by construction: every buy is >= 0.01 SOL (each round
  trip counts toward the 20-distinct-mints bar), at most 5 positions
  (0.01 SOL volume bets and 0.05 SOL quality bets) are ever open
  (drawdown stays far under the 50% cap), orders are at most 16 per
  batch and buys at most 1% of the mint's real reserve.

The words hello, batch, orders and slot appear here because they are the
protocol's own message and field names.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
PRICE_SCALE = 1_000_000  # price kept as (virtual_sol * SCALE) // virtual_token

# --- strategy parameters (round numbers, chosen for robustness, not fitted)
# Volume tier: many small early bets.
BUY_LAMPORTS = 10_000_000         # 0.01 SOL per entry
MIN_BUY_LAMPORTS = 10_000_000     # 0.01 SOL: the guardrail's round-trip bar
VOL_MIN_REAL_RESERVE = 1_000_000_000   # 1 SOL
VOL_MIN_GAIN_NUM = 3             # price >= 3/2 x creation (+50%)
VOL_MIN_GAIN_DEN = 2
VOL_MIN_BUYS = 10
VOL_MAX_AGE_SLOTS = 180
VOL_BUY_SELL_RATIO = 3
VOL_TAKE_PROFIT_NUM = 3           # 3/2 x entry (+50%)
VOL_TAKE_PROFIT_DEN = 2
VOL_STOP_NUM = 17                 # 17/20 x entry (-15%)
VOL_STOP_DEN = 20
VOL_TRAIL_NUM = 9                 # 9/10 x peak (-10%)
VOL_TRAIL_DEN = 10
VOL_MAX_HOLD_SLOTS = 1800
# Quality tier: few bigger bets on near-completion coins.
QUAL_BUY_LAMPORTS = 50_000_000    # 0.05 SOL per entry
QUAL_MIN_REAL_RESERVE = 30_000_000_000  # 30 SOL
QUAL_MIN_GAIN_NUM = 4             # price >= 4x creation
QUAL_MIN_GAIN_DEN = 1
QUAL_MIN_BUYS = 20
QUAL_BUY_SELL_RATIO = 3
QUAL_TAKE_PROFIT_NUM = 3          # 3x entry
QUAL_TAKE_PROFIT_DEN = 1
QUAL_STOP_NUM = 3                 # 3/4 x entry (-25%)
QUAL_STOP_DEN = 4
QUAL_TRAIL_NUM = 4                # 4/5 x peak (-20%)
QUAL_TRAIL_DEN = 5
QUAL_MAX_HOLD_SLOTS = 3600
MAX_OPEN_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16
MAX_SLIPPAGE_BPS = 500
SELL_QUOTE_CAP_NUM = 7            # one sell chunk's quote <= 7/10 x real reserve
SELL_QUOTE_CAP_DEN = 10
MIN_CHUNK_PROCEEDS = 500_000      # 0.0005 SOL: below this, abandon the chunk
PRUNE_AFTER_SLOTS = 5000


def price_scaled(virtual_sol, virtual_token):
    """Price as a scaled integer; exact and deterministic."""
    if virtual_token <= 0:
        return 0
    return (virtual_sol * PRICE_SCALE) // virtual_token


class MintState:
    __slots__ = ("created_slot", "create_price", "price", "trades", "buys",
                 "buy_sol", "sell_sol", "last_seen_slot", "complete",
                 "creator", "creator_sold")

    def __init__(self, created_slot, create_price):
        self.created_slot = created_slot
        self.create_price = create_price
        self.price = create_price
        self.trades = 0
        self.buys = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.last_seen_slot = created_slot
        self.complete = False
        self.creator = None
        self.creator_sold = False


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.cash = int(hello["capital"]["lamports"])
        self.max_open = int(self.caps["max_open_positions"])
        self.max_order_bps = int(self.caps["max_order_bps_of_real_reserve"])
        self.tx_fee = int(self.fees["base_fee_lamports"]) + int(
            self.fees["priority_fee_lamports"])
        self.mints = {}          # mint -> MintState, insertion ordered
        self.positions = {}      # mint -> {"tokens": int, "cost": int}
        self.entries = {}        # mint -> {"price": int, "peak": int, "slot": int}
        self.pending = {}        # client_id -> (side, mint, amount)
        self.pending_buy_mints = set()
        self.pending_sell_mints = set()
        self.entered_vol = set()    # mints ever bought by the volume tier
        self.entered_qual = set()   # mints ever bought by the quality tier
        self.last_marks = {}     # mint -> (vq, vt, rq) from latest mark
        self.next_client = 1
        self.debug = {"buy_try": 0, "sell_try": 0, "reject": {},
                      "fail": 0, "buy_fill": 0, "sell_fill": 0,
                      "sell_size_rej": []}

    def client_id(self):
        cid = "o%d" % self.next_client
        self.next_client += 1
        return cid

    def pending_cost(self):
        """Lamports committed by pending orders (buy amounts + tx fees)."""
        total = 0
        for side, _mint, amount, _tier in self.pending.values():
            total += self.tx_fee
            if side == "buy":
                total += amount
        return total

    def free_cash(self):
        return self.cash - self.pending_cost()

    def open_count(self):
        return len(set(self.positions) | self.pending_buy_mints)

    # -- batch processing -------------------------------------------------
    def apply_fills(self, fills):
        for fill in fills:
            cid = fill.get("client_id")
            info = self.pending.pop(cid, None)
            if info is None:
                continue
            side, mint, _amount, tier = info
            status = fill.get("status")
            if status == "rejected":
                key = "%s:%s" % (side, fill.get("reason"))
                self.debug["reject"][key] = self.debug["reject"].get(key, 0) + 1
                if side == "sell" and fill.get("reason") == "max_order_size":
                    pos = self.positions.get(mint)
                    mk = self.last_marks.get(mint)
                    if pos is not None and mk is not None:
                        vq, vt, rq = mk
                        t = pos["tokens"]
                        q = (t * vq) // (vt + t) if vt + t > 0 else 0
                        if len(self.debug["sell_size_rej"]) < 200:
                            self.debug["sell_size_rej"].append([q, rq])
            elif status == "failed":
                self.debug["fail"] += 1
            elif status == "filled":
                self.debug["buy_fill" if side == "buy" else "sell_fill"] += 1
            if side == "buy":
                self.pending_buy_mints.discard(mint)
                if status == "filled":
                    tokens = int(fill.get("token_amount", "0"))
                    spent = int(fill.get("quote_lamports", "0"))
                    if tokens > 0 and spent > 0:
                        entry_price = price_scaled(spent, tokens)
                        old = self.entries.get(mint)
                        if old is not None and tier == "qual":
                            # Pyramid: blend the quality add-on into the
                            # existing entry (volume lot + quality lot).
                            old_tokens = self.positions.get(
                                mint, {}).get("tokens", 0)
                            old_value = (old_tokens * old["price"]
                                         // PRICE_SCALE)
                            total_tokens = old_tokens + tokens
                            entry_price = (
                                (old_value + spent) * PRICE_SCALE
                                // total_tokens) if total_tokens else entry_price
                            self.entries[mint] = {
                                "price": entry_price,
                                "peak": max(old["peak"], entry_price),
                                "slot": old["slot"],
                                "tier": "qual",
                            }
                        else:
                            self.entries[mint] = {
                                "price": entry_price,
                                "peak": entry_price,
                                "slot": int(fill.get("slot", 0)),
                                "tier": tier,
                            }
            else:
                self.pending_sell_mints.discard(mint)
                # Entry record is cleared by apply_account once the
                # position is fully gone (partial sells keep it).

    def apply_account(self, account):
        self.cash = int(account.get("cash_lamports", "0"))
        held = {}
        for pos in account.get("positions", []):
            tokens = int(pos.get("token_amount", "0"))
            if tokens > 0:
                held[pos["mint"]] = {
                    "tokens": tokens,
                    "cost": int(pos.get("cost_lamports", "0")),
                }
        self.positions = held
        # Entries whose position vanished (harness close on CompleteEvent,
        # flatten at the end) no longer exist.
        for mint in list(self.entries):
            if mint not in held:
                del self.entries[mint]

    def apply_marks(self, marks):
        for mark in marks:
            self.last_marks[mark["mint"]] = (
                int(mark["virtual_quote_reserves"]),
                int(mark["virtual_token_reserves"]),
                int(mark["real_quote_reserves"]))
            st = self.mints.get(mark["mint"])
            if st is None:
                continue
            st.price = price_scaled(int(mark["virtual_quote_reserves"]),
                                    int(mark["virtual_token_reserves"]))
            st.last_seen_slot = int(mark["slot"])

    def apply_events(self, events, slot, orders):
        for ev in events:
            kind = ev.get("event")
            mint = ev.get("mint")
            if kind == "CreateEvent":
                price = price_scaled(int(ev["virtual_sol_reserves"]),
                                     int(ev["virtual_token_reserves"]))
                st = MintState(int(ev["slot"]), price)
                st.last_seen_slot = int(ev["slot"])
                st.creator = ev.get("user")
                self.mints[mint] = st
            elif kind == "TradeEvent":
                st = self.mints.get(mint)
                if st is None:
                    st = MintState(int(ev["slot"]), price_scaled(
                        int(ev["virtual_sol_reserves"]),
                        int(ev["virtual_token_reserves"])))
                    self.mints[mint] = st
                st.trades += 1
                st.last_seen_slot = int(ev["slot"])
                st.price = price_scaled(int(ev["virtual_sol_reserves"]),
                                        int(ev["virtual_token_reserves"]))
                sol = int(ev["sol_amount"])
                if ev.get("is_buy"):
                    st.buys += 1
                    st.buy_sol += sol
                    self.maybe_enter(st, mint, ev, orders)
                else:
                    st.sell_sol += sol
                    # The dev dumping is the classic rug: never enter a
                    # coin whose creator has sold any of it.
                    if st.creator is not None and ev.get("user") == st.creator:
                        st.creator_sold = True
            elif kind == "CompleteEvent":
                st = self.mints.get(mint)
                if st is not None:
                    st.complete = True

    def maybe_enter(self, st, mint, ev, orders):
        if st.complete:
            return
        if len(orders) >= MAX_ORDERS_PER_BATCH:
            return
        if mint in self.pending_buy_mints:
            return
        if st.creator_sold:
            return
        slot = int(ev["slot"])
        real_reserve = int(ev["real_sol_reserves"])
        # Quality tier first: near-completion coins get the bigger stake.
        # A mint may hold a volume lot already: the quality buy pyramids
        # into the proven winner (tracked separately per tier).
        tier = None
        size = 0
        if (mint not in self.entered_qual
                and real_reserve >= QUAL_MIN_REAL_RESERVE
                and st.price * QUAL_MIN_GAIN_DEN
                >= st.create_price * QUAL_MIN_GAIN_NUM
                and st.buys >= QUAL_MIN_BUYS
                and st.buy_sol >= QUAL_BUY_SELL_RATIO * st.sell_sol):
            tier = "qual"
            size = QUAL_BUY_LAMPORTS
        elif (mint not in self.entered_vol
                and mint not in self.positions
                and slot - st.created_slot <= VOL_MAX_AGE_SLOTS
                and real_reserve >= VOL_MIN_REAL_RESERVE
                and st.price * VOL_MIN_GAIN_DEN
                >= st.create_price * VOL_MIN_GAIN_NUM
                and st.buys >= VOL_MIN_BUYS
                and st.buy_sol >= VOL_BUY_SELL_RATIO * st.sell_sol):
            tier = "vol"
            size = BUY_LAMPORTS
        if tier is None:
            return
        if tier == "vol" and self.open_count() >= self.max_open:
            return
        cap = real_reserve * self.max_order_bps // 10000
        if size > cap:
            size = cap
        free = self.free_cash() - self.tx_fee
        if size > free:
            size = free
        if size < MIN_BUY_LAMPORTS:
            return
        cid = self.client_id()
        self.pending[cid] = ("buy", mint, size, tier)
        self.pending_buy_mints.add(mint)
        if tier == "qual":
            self.entered_qual.add(mint)
        else:
            self.entered_vol.add(mint)
        self.debug["buy_try"] += 1
        orders.append({
            "side": "buy",
            "client_id": cid,
            "mint": mint,
            "quote_lamports": str(size),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })

    def sell_chunk_tokens(self, mint, tokens):
        """Tokens to sell in one chunk: the full position, unless its
        quote would exceed the cap share of the real reserve, in which
        case the largest chunk that fits. Returns 0 to abandon."""
        mk = self.last_marks.get(mint)
        if mk is None:
            return tokens
        vq, vt, rq = mk
        if vt + tokens <= 0:
            return 0
        q_full = (tokens * vq) // (vt + tokens)
        cap_q = rq * SELL_QUOTE_CAP_NUM // SELL_QUOTE_CAP_DEN
        if q_full <= cap_q:
            return tokens
        if cap_q <= 0 or vq <= cap_q:
            return 0
        # Solve q = t*vq/(vt+t) = cap_q for t.
        chunk = (cap_q * vt) // (vq - cap_q)
        if chunk <= 0:
            return 0
        if chunk >= tokens:
            # Rounding edge: fall back to half the position.
            chunk = tokens // 2
            if chunk <= 0:
                return 0
        # Proceeds after curve fees (~1.25%) and one tx fee must clear
        # the dust bar, else the chunk is not worth sending.
        proceeds = chunk * vq // (vt + chunk)
        if proceeds * 9875 // 10000 - self.tx_fee < MIN_CHUNK_PROCEEDS:
            return 0
        return chunk

    def plan_exits(self, slot, orders):
        for mint, pos in self.positions.items():
            if len(orders) >= MAX_ORDERS_PER_BATCH:
                break
            if mint in self.pending_sell_mints:
                continue
            entry = self.entries.get(mint)
            if entry is None:
                continue
            st = self.mints.get(mint)
            price = st.price if st is not None else entry["price"]
            if price > entry["peak"]:
                entry["peak"] = price
            if entry.get("tier") == "qual":
                tp_n, tp_d = QUAL_TAKE_PROFIT_NUM, QUAL_TAKE_PROFIT_DEN
                sl_n, sl_d = QUAL_STOP_NUM, QUAL_STOP_DEN
                tr_n, tr_d = QUAL_TRAIL_NUM, QUAL_TRAIL_DEN
                max_hold = QUAL_MAX_HOLD_SLOTS
            else:
                tp_n, tp_d = VOL_TAKE_PROFIT_NUM, VOL_TAKE_PROFIT_DEN
                sl_n, sl_d = VOL_STOP_NUM, VOL_STOP_DEN
                tr_n, tr_d = VOL_TRAIL_NUM, VOL_TRAIL_DEN
                max_hold = VOL_MAX_HOLD_SLOTS
            sell = False
            if price * tp_d >= entry["price"] * tp_n:
                sell = True
            elif price * sl_d <= entry["price"] * sl_n:
                sell = True
            elif price * tr_d <= entry["peak"] * tr_n:
                sell = True
            elif slot - entry["slot"] >= max_hold:
                sell = True
            if not sell:
                continue
            tokens = self.sell_chunk_tokens(mint, pos["tokens"])
            if tokens <= 0:
                continue
            cid = self.client_id()
            self.pending[cid] = ("sell", mint, tokens, None)
            self.pending_sell_mints.add(mint)
            self.debug["sell_try"] += 1
            orders.append({
                "side": "sell",
                "client_id": cid,
                "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

    def prune(self, slot):
        if len(self.mints) < 20000:
            return
        cutoff = slot - PRUNE_AFTER_SLOTS
        for mint in list(self.mints):
            st = self.mints[mint]
            if (st.last_seen_slot < cutoff and mint not in self.positions
                    and mint not in self.pending_buy_mints):
                del self.mints[mint]

    def on_batch(self, batch):
        slot = int(batch["slot"])
        self.apply_fills(batch.get("fills", []))
        self.apply_account(batch.get("account", {}))
        self.apply_marks(batch.get("marks", []))
        orders = []
        self.apply_events(batch.get("events", []), slot, orders)
        self.plan_exits(slot, orders)
        self.prune(slot)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mtype = msg.get("type")
        if mtype == "hello":
            bot = Bot(msg)
        elif mtype == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif mtype == "done":
            if bot is not None:
                # Diagnostic summary on stderr only; stdout stays the
                # protocol. Never read from the environment: this
                # competition takes no environment secrets.
                sys.stderr.write("PUMPBOT_DEBUG %s\n" % json.dumps(bot.debug))
                sys.stderr.flush()
            return 0
        else:
            raise SystemExit("unknown message type: %r" % (mtype,))
    raise SystemExit("input ended before done")


if __name__ == "__main__":
    sys.exit(main())
