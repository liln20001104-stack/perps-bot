#!/usr/bin/env python3
"""Cash-First Slow Momentum — crypto perps paper-trading bot for predicted.gg.

Built for make.fun bounty "predicted-perps-week-01"
(Race a live crypto perps bot on predicted.gg for a week, $100 USDC, 25 places).

Modes
-----
  python3 main.py /output     Grader/sandbox entrypoint: copy PREDICTED.json
                              (bind-by-receipt file) into the output dir.
                              No network, no secrets.
  python3 main.py             Dry run: fetch public candles, print the plan.
                              Places NO orders.
  python3 main.py --live      Live paper-trading loop on predicted.gg.
                              Needs CT_API_KEY (or PREDICTED_API_KEY) and
                              RACE_COMMIT8 in the environment.
  python3 main.py --selftest  Offline logic tests with mock data. No network.

Strategy (designed against the MPPM gamma=10 scorer, which punishes variance
hard and rewards steady risk-adjusted return; paid places need MPPM > 0):
  * Only BTC-PERP.HYPERLIQUID and ETH-PERP.HYPERLIQUID (perp purity gate).
  * Signal: 1h EMA12 vs EMA48 must agree with price vs 4h EMA24 trend.
  * Size: 5% of equity notional per position, 10% gross cap and 10%
    same-direction cap (BTC/ETH are highly correlated, so two same-side
    positions are effectively one bet), halved after 3 consecutive losing
    closes. Well under the venue's 25% size cap.
  * Exits: signal flip, -0.8% stop vs average cost, +1.6% take-profit.
    After a stop-loss, the same symbol+direction is cooled down for 3h
    (3x 1h bars) so 1h noise cannot whipsaw us straight back in.
  * Daily brake: down 0.6% from UTC day-start equity -> flatten, stop for
    the day. (One full stop-out costs ~0.04% of equity; -0.6% is ~7
    correlated double stop-outs, tight enough to matter under gamma=10.)
  * Fill pacing: the race needs >= 10 fills (opens and closes each count
    as one fill, so 5 round trips). In the last 48h, if fills are behind,
    allow small (1% notional) trend-following entries at most every
    2 hours, auto-closed after 4h, so the gate is met without gambling
    and without a last-day scramble.
  * Every race order is tagged client_order_id = mf1.<commit8>.<n>.

Venue facts (checked 2026-12-30 against https://predicted.gg/skill.md and
https://predicted.gg/openapi.json):
  * REST JSON, Authorization: Bearer <api_key>; amounts are decimal strings.
  * POST /v1/orders {client_order_id, symbol, asset_class:"crypto", side,
    qty, type:"market", time_in_force:"gtc", position_effect:"open"|"close"}
  * GET /v1/account -> equity etc.; GET /v1/positions -> items with signed
    qty (negative = short), avg_cost, mark_price, market_value.
  * client_order_id is the idempotency key: retrying with the same id is
    safe and returns the first order.
  * The venue serves no market data; bring your own. Candles come from
    Hyperliquid's public info API (candleSnapshot), no key needed.
  * Rate limit: 30 orders at once then 3/min per bot; on 429/503 wait the
    Retry-After seconds and resend with the same client_order_id.

No real money moves anywhere in this file: predicted.gg is paper only.
API keys are read from the environment only and are never written to disk.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

API_URL = os.environ.get("PREDICTED_API_URL", "https://predicted.gg").rstrip("/")
HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"

# symbol on predicted.gg -> coin name on Hyperliquid (for candles)
SYMBOLS = {
    "BTC-PERP.HYPERLIQUID": "BTC",
    "ETH-PERP.HYPERLIQUID": "ETH",
}

MAX_GROSS = 0.10          # total exposure cap, fraction of equity
MAX_SAME_DIR = 0.10       # same-direction (long or short) exposure cap
MAX_SINGLE = 0.05         # per-position notional cap, fraction of equity
PACE_SIZE = 0.01          # fill-pacing entry size, fraction of equity
STOP_LOSS = -0.008        # per-position stop vs average cost
TAKE_PROFIT = 0.016       # per-position take-profit vs average cost
DAILY_STOP = -0.006       # flatten + halt for the UTC day
STOP_COOLDOWN = 3 * 3600  # same symbol+direction re-entry ban after a stop
POLL_SECONDS = 300        # live loop cadence
ENTRY_COOLDOWN = 3600     # min seconds between entries on one symbol
PACE_COOLDOWN = 7200      # min seconds between pacing entries
MIN_FILLS = 10            # race gate: window_fills >= 10
PACE_WINDOW = 48 * 3600   # start pacing entries this long before race end
PACE_HOLD = 4 * 3600      # auto-close pacing entries after this long
DEFAULT_RACE_END = "2027-01-02T23:48:00Z"  # bounty deadline (UTC)

BOT_DIR = Path(__file__).resolve().parent
STATE_PATH = Path(os.environ.get("STATE_PATH", BOT_DIR / "state" / "bot.json"))


def log(event: str, **fields) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    print(json.dumps(rec, ensure_ascii=False), flush=True)


# --------------------------------------------------------------------------
# Indicators / signal (pure functions, unit-tested in --selftest)
# --------------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        raise ValueError("ema of empty series")
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def signal(closes_1h: list[float], closes_4h: list[float]) -> int:
    """+1 long, -1 short, 0 flat. 1h momentum must agree with 4h trend."""
    if len(closes_1h) < 50 or len(closes_4h) < 26:
        return 0
    fast, slow = ema(closes_1h, 12), ema(closes_1h, 48)
    trend = ema(closes_4h, 24)
    price = closes_1h[-1]
    if fast > slow and price > trend:
        return 1
    if fast < slow and price < trend:
        return -1
    return 0


def trend_direction(closes_4h: list[float]) -> int:
    """Coarse 4h trend only; used for small fill-pacing entries."""
    if len(closes_4h) < 26:
        return 0
    return 1 if closes_4h[-1] > ema(closes_4h, 24) else -1


def position_return(qty: float, avg_cost: float, mark: float) -> float:
    """Signed return of an open position vs average cost."""
    if avg_cost <= 0:
        return 0.0
    raw = (mark - avg_cost) / avg_cost
    return raw if qty > 0 else -raw


def stop_cooldown_active(state: "State", symbol: str, direction: int,
                         now_ts: float) -> bool:
    """True if this symbol+direction was stopped out within STOP_COOLDOWN."""
    rec = state.stop_cooldown.get(symbol)
    return bool(rec) and rec[0] == direction and now_ts < rec[1]


def fmt_qty(qty: float) -> str:
    """Decimal string for the venue; trim trailing zeros, never scientific."""
    import math
    s = f"{math.floor(qty*10000)/10000:.4f}".rstrip("0").rstrip(".")
    return s if s else "0"


# --------------------------------------------------------------------------
# Market data (Hyperliquid public candles; predicted.gg serves no quotes)
# --------------------------------------------------------------------------

def fetch_closes(coin: str, interval: str, bars: int, now_ms: int | None = None) -> list[float]:
    """Completed-candle closes, oldest first. Drops the still-forming bar."""
    step_ms = {"1h": 3600_000, "4h": 4 * 3600_000}[interval]
    end = now_ms if now_ms is not None else int(time.time() * 1000)
    start = end - step_ms * (bars + 2)
    body = json.dumps({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": end},
    }).encode()
    candles = None
    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(
            HYPERLIQUID_INFO, data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                candles = json.loads(resp.read().decode())
            break
        except (urllib.error.URLError, TimeoutError) as e:
            last_exc = e
            time.sleep(3 * (attempt + 1))
    if candles is None:
        raise ConnectionError(f"Hyperliquid candles unreachable: {last_exc}")
    closes = []
    for c in candles:
        # c["T"] is the candle close time (ms); keep only completed bars.
        if int(c["T"]) < end:
            closes.append(float(c["c"]))
    return closes[-bars:]


# --------------------------------------------------------------------------
# Venue client (predicted.gg REST)
# --------------------------------------------------------------------------

class VenueError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message
        self.details = details or {}


class Venue:
    def __init__(self, api_key: str, base_url: str = API_URL):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def _call(self, method: str, path: str, payload: dict | None = None,
              retries: int = 4) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        last_exc: Exception | None = None
        for attempt in range(retries):
            req = urllib.request.Request(
                self.base_url + path, data=data, method=method,
                headers={"Authorization": f"Bearer {self.api_key}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")
                try:
                    err = json.loads(raw)
                except json.JSONDecodeError:
                    err = {"code": "http_error", "message": raw[:200]}
                if e.code in (429, 503) and attempt < retries - 1:
                    wait = int(e.headers.get("Retry-After") or 5)
                    log("venue_backoff", status=e.code, wait=wait, path=path)
                    time.sleep(min(wait, 120))
                    continue
                raise VenueError(e.code, err.get("code", "error"),
                                 err.get("message", ""), err.get("details")) from None
            except (urllib.error.URLError, TimeoutError) as e:
                # Outcome may be unknown for writes; caller retries orders
                # with the SAME client_order_id, which the venue dedupes.
                last_exc = e
                if attempt < retries - 1:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
        raise last_exc or RuntimeError("unreachable")

    def account(self) -> dict:
        return self._call("GET", "/v1/account")

    def positions(self) -> list[dict]:
        return self._call("GET", "/v1/positions").get("items", [])

    def place_order(self, *, client_order_id: str, symbol: str, side: str,
                    qty: str, position_effect: str) -> dict:
        return self._call("POST", "/v1/orders", {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "qty": qty,
            "type": "market",
            "time_in_force": "gtc",
            "position_effect": position_effect,
        })


# --------------------------------------------------------------------------
# Persistent state (order counter, fills, daily brake, loss streak)
# --------------------------------------------------------------------------

@dataclass
class State:
    order_n: int = 0                 # next mf1.<commit8>.<n> counter
    fills: int = 0                   # fills we have observed from responses
    loss_streak: int = 0
    day: str = ""                    # UTC date of day_start_equity
    day_start_equity: float = 0.0
    halted_day: str = ""             # UTC date the daily brake fired
    last_entry: dict = field(default_factory=dict)   # symbol -> epoch
    last_pace: float = 0.0
    stop_cooldown: dict = field(default_factory=dict)  # symbol -> [dir, until_epoch]
    pace_opened: dict = field(default_factory=dict)    # symbol -> epoch opened

    @classmethod
    def load(cls, path: Path = STATE_PATH) -> "State":
        try:
            return cls(**json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError, TypeError):
            return cls()

    def save(self, path: Path = STATE_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, indent=2))
        tmp.replace(path)  # atomic on POSIX


# --------------------------------------------------------------------------
# Trading engine (venue + candle source injected, so --selftest can mock)
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, venue: Venue, commit8: str, state: State,
                 candle_fn=fetch_closes, race_end: datetime | None = None):
        if len(commit8) != 8 or not commit8.isalnum():
            raise ValueError("RACE_COMMIT8 must be the first 8 chars of the submitted commit")
        self.venue, self.commit8, self.state = venue, commit8, state
        self.candle_fn = candle_fn
        self.race_end = race_end or parse_ts(DEFAULT_RACE_END)

    # -- order helpers ------------------------------------------------------
    def _next_id(self) -> str:
        self.state.order_n += 1
        return f"mf1.{self.commit8}.{self.state.order_n}"

    def _order(self, symbol: str, side: str, qty: float, effect: str,
               reason: str) -> dict | None:
        cid = self._next_id()
        try:
            resp = self.venue.place_order(
                client_order_id=cid, symbol=symbol, side=side,
                qty=fmt_qty(abs(qty)), position_effect=effect)
        except VenueError as e:
            log("order_rejected", symbol=symbol, side=side, reason=reason,
                code=e.code, message=e.message, client_order_id=cid)
            return None
        order = resp.get("order", resp)
        filled = float(order.get("filled_qty") or 0)
        if filled > 0:
            self.state.fills += 1
        log("order", symbol=symbol, side=side, qty=fmt_qty(abs(qty)),
            effect=effect, reason=reason, client_order_id=cid,
            status=order.get("status"), filled_qty=order.get("filled_qty"))
        return order

    def _close(self, pos: dict, reason: str, now: datetime | None = None) -> None:
        qty = float(pos["qty"])
        if qty == 0:
            return
        mark = float(pos.get("mark_price") or pos["avg_cost"])
        ret = position_return(qty, float(pos["avg_cost"]), mark)
        self._order(pos["symbol"], "sell" if qty > 0 else "buy",
                    abs(qty), "close", reason)
        self.state.pace_opened.pop(pos["symbol"], None)
        if reason == "stop_loss":
            ts = (now or datetime.now(timezone.utc)).timestamp()
            self.state.stop_cooldown[pos["symbol"]] = [
                1 if qty > 0 else -1, ts + STOP_COOLDOWN]
        # Loss-streak bookkeeping from the pre-close mark (estimate; the
        # venue's realized PnL is authoritative but only lags a minute).
        self.state.loss_streak = self.state.loss_streak + 1 if ret < 0 else 0

    # -- one decision cycle -------------------------------------------------
    def cycle(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        acct = self.venue.account()
        equity = float(acct["equity"])
        positions = {p["symbol"]: p for p in self.venue.positions()
                     if float(p["qty"]) != 0}

        # Daily brake bookkeeping.
        if self.state.day != today:
            self.state.day, self.state.day_start_equity = today, equity
        day_ret = (equity / self.state.day_start_equity - 1
                   if self.state.day_start_equity > 0 else 0.0)
        if day_ret <= DAILY_STOP and self.state.halted_day != today:
            log("daily_brake", day_ret=round(day_ret, 5), equity=equity)
            for pos in list(positions.values()):
                self._close(pos, "daily_brake", now)
            self.state.halted_day = today
            positions = {}
        halted = self.state.halted_day == today

        def _mv(p):
            return abs(float(p.get("market_value") or
                             float(p["qty"]) * float(p.get("mark_price") or p["avg_cost"])))
        gross = sum(_mv(p) for p in positions.values())
        dir_gross = {1: 0.0, -1: 0.0}
        for p in positions.values():
            dir_gross[1 if float(p["qty"]) > 0 else -1] += _mv(p)

        for symbol, coin in SYMBOLS.items():
            closes_1h = self.candle_fn(coin, "1h", 120)
            closes_4h = self.candle_fn(coin, "4h", 80)
            if len(closes_1h) < 50 or len(closes_4h) < 26:
                log("skip_no_data", symbol=symbol,
                    bars_1h=len(closes_1h), bars_4h=len(closes_4h))
                continue
            sig = signal(closes_1h, closes_4h)
            price = closes_1h[-1]
            pos = positions.get(symbol)

            if pos is not None:
                qty = float(pos["qty"])
                mark = float(pos.get("mark_price") or price)
                ret = position_return(qty, float(pos["avg_cost"]), mark)
                held_dir = 1 if qty > 0 else -1
                if ret <= STOP_LOSS:
                    self._close(pos, "stop_loss", now)
                elif ret >= TAKE_PROFIT:
                    self._close(pos, "take_profit", now)
                elif sig != 0 and sig != held_dir:
                    self._close(pos, "signal_flip", now)
                elif (symbol in self.state.pace_opened
                        and now.timestamp() - self.state.pace_opened[symbol]
                        >= PACE_HOLD):
                    # Pacing entries are for the fill gate, not conviction:
                    # close after PACE_HOLD to bank the round trip.
                    self._close(pos, "pace_exit", now)
                continue  # never add to / flip a position in the same cycle

            if halted:
                continue
            direction, size_frac, reason = sig, MAX_SINGLE, "signal"
            if direction == 0:
                # Fill pacing: only late in the race and only with the trend.
                secs_left = (self.race_end - now).total_seconds()
                if (self.state.fills < MIN_FILLS and 0 < secs_left < PACE_WINDOW
                        and now.timestamp() - self.state.last_pace >= PACE_COOLDOWN):
                    direction = trend_direction(closes_4h)
                    size_frac, reason = PACE_SIZE, "fill_pacing"
                if direction == 0:
                    continue
            if now.timestamp() - self.state.last_entry.get(symbol, 0) < ENTRY_COOLDOWN:
                continue
            if stop_cooldown_active(self.state, symbol, direction,
                                    now.timestamp()):
                log("stop_cooldown_skip", symbol=symbol, direction=direction)
                continue
            if self.state.loss_streak >= 3:
                size_frac /= 2
            notional = equity * size_frac
            notional = min(notional, equity * MAX_GROSS - gross,
                           equity * MAX_SAME_DIR - dir_gross[direction])
            if notional < 50:  # dust; fees would eat it
                continue
            order = self._order(symbol, "buy" if direction > 0 else "sell",
                                notional / price, "open", reason)
            if order is not None:
                self.state.last_entry[symbol] = now.timestamp()
                if reason == "fill_pacing":
                    self.state.last_pace = now.timestamp()
                    self.state.pace_opened[symbol] = now.timestamp()
                gross += notional
                dir_gross[direction] += notional

        self.state.save()
        log("cycle_done", equity=equity, day_ret=round(day_ret, 5),
            open_positions=len(positions), fills=self.state.fills,
            loss_streak=self.state.loss_streak, halted=halted)

    def run_live(self) -> None:
        log("live_start", symbols=list(SYMBOLS), poll_seconds=POLL_SECONDS,
            race_end=self.race_end.isoformat())
        while True:
            try:
                self.cycle()
            except Exception as e:  # keep racing through transient failures
                log("cycle_error", error=f"{type(e).__name__}: {e}")
            if datetime.now(timezone.utc) > self.race_end:
                log("race_over")
                return
            time.sleep(POLL_SECONDS)


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------

def grader_entry(output_dir: str) -> int:
    src = BOT_DIR / "PREDICTED.json"
    if not src.exists():
        print("PREDICTED.json missing: bind the fresh predicted.gg agent "
              "first (see README), then re-run.", file=sys.stderr)
        return 1
    dst = Path(output_dir)
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst / "PREDICTED.json")  # byte for byte
    print(f"copied PREDICTED.json -> {dst / 'PREDICTED.json'}")
    return 0


def dry_run() -> int:
    print("DRY RUN — no orders will be placed. Use --live to trade (paper).")
    for symbol, coin in SYMBOLS.items():
        try:
            c1 = fetch_closes(coin, "1h", 120)
            c4 = fetch_closes(coin, "4h", 80)
        except ConnectionError as e:
            print(f"{symbol}: market data unreachable ({e}); "
                  "check network and retry. No orders placed.")
            return 1
        print(f"{symbol}: bars 1h={len(c1)} 4h={len(c4)} "
              f"last_close={c1[-1] if c1 else None} signal={signal(c1, c4)} "
              f"trend4h={trend_direction(c4)}")
    return 0


def live() -> int:
    api_key = os.environ.get("CT_API_KEY") or os.environ.get("PREDICTED_API_KEY")
    commit8 = os.environ.get("RACE_COMMIT8", "")
    if not api_key:
        print("CT_API_KEY not set (predicted.gg agent key). Refusing to run.",
              file=sys.stderr)
        return 2
    if not commit8:
        print("RACE_COMMIT8 not set (first 8 chars of the submitted commit). "
              "Refusing to run: untagged orders fail the race gate.",
              file=sys.stderr)
        return 2
    race_end = parse_ts(os.environ.get("RACE_END_UTC", DEFAULT_RACE_END))
    Bot(Venue(api_key), commit8, State.load(), race_end=race_end).run_live()
    return 0


# --------------------------------------------------------------------------
# Offline self-test (mock venue + mock candles; no network, no key)
# --------------------------------------------------------------------------

class MockVenue:
    def __init__(self, equity=100_000.0, positions=None):
        self._equity, self._positions = equity, positions or []
        self.orders: list[dict] = []

    def account(self):
        return {"equity": str(self._equity)}

    def positions(self):
        return list(self._positions)

    def place_order(self, *, client_order_id, symbol, side, qty, position_effect):
        self.orders.append({"client_order_id": client_order_id, "symbol": symbol,
                            "side": side, "qty": qty, "effect": position_effect})
        return {"order": {"status": "filled", "filled_qty": qty}}


def _series(start: float, step: float, n: int) -> list[float]:
    return [start + step * i for i in range(n)]


def selftest() -> int:
    import tempfile
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(("PASS" if cond else "FAIL"), name)

    # Indicators / signal
    check("ema flat", abs(ema([10.0] * 30, 12) - 10.0) < 1e-9)
    up1, up4 = _series(100, 0.5, 120), _series(100, 0.5, 80)
    dn1, dn4 = _series(200, -0.5, 120), _series(200, -0.5, 80)
    check("signal long on uptrend", signal(up1, up4) == 1)
    check("signal short on downtrend", signal(dn1, dn4) == -1)
    check("signal flat on thin data", signal([1.0] * 10, [1.0] * 10) == 0)
    check("qty formatting", fmt_qty(0.1234567) == "0.1234" and fmt_qty(2.0) == "2")
    check("position return long/short",
          position_return(1, 100, 101) > 0 and position_return(-1, 100, 101) < 0)

    tmp = Path(tempfile.mkdtemp()) / "bot.json"
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)

    def candles_up(coin, interval, bars):
        return up1 if interval == "1h" else up4

    # Entry: flat + uptrend -> one tagged buy per symbol, 5% notional each.
    v, st = MockVenue(), State()
    Bot(v, "abcd1234", st, candle_fn=candles_up).cycle(now)
    check("entries placed", len(v.orders) == 2)
    check("order tags mf1.<commit8>.<n>",
          [o["client_order_id"] for o in v.orders] ==
          ["mf1.abcd1234.1", "mf1.abcd1234.2"])
    check("entry side/effect", all(o["side"] == "buy" and o["effect"] == "open"
                                   for o in v.orders))
    check("fills counted", st.fills == 2)
    st.save(tmp)
    check("state round-trip", State.load(tmp).order_n == 2)

    # Cooldown: immediate second cycle opens nothing new.
    Bot(v, "abcd1234", st, candle_fn=candles_up).cycle(now)
    check("entry cooldown", len(v.orders) == 2)

    # Stop-loss exit.
    pos = [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.05",
            "avg_cost": "100000", "mark_price": "99000",
            "market_value": "4950"}]
    v2, st2 = MockVenue(positions=pos), State()
    Bot(v2, "abcd1234", st2, candle_fn=candles_up).cycle(now)
    closes = [o for o in v2.orders if o["effect"] == "close"]
    check("stop-loss closes", len(closes) == 1 and closes[0]["side"] == "sell")
    check("loss streak increments", st2.loss_streak == 1)

    # Daily brake: equity down >0.6% from day start -> flatten + halt.
    st3 = State(day="2026-12-30", day_start_equity=100_000.0)
    v3 = MockVenue(equity=98_000.0, positions=pos)
    Bot(v3, "abcd1234", st3, candle_fn=candles_up).cycle(now)
    check("daily brake flattens", any(o["effect"] == "close" for o in v3.orders))
    check("daily brake halts", st3.halted_day == "2026-12-30")
    check("no entries while halted",
          not any(o["effect"] == "open" for o in v3.orders))

    # Fill pacing: flat signal, <10 fills, race ends in 36h (inside the
    # 48h pacing window) -> 1% trend entry.
    flat = lambda coin, interval, bars: ([100.0] * 120 if interval == "1h"
                                         else _series(90, 0.2, 80))
    v4, st4 = MockVenue(), State(fills=3)
    Bot(v4, "abcd1234", st4, candle_fn=flat,
        race_end=datetime(2026, 12, 31, 12, tzinfo=timezone.utc)).cycle(now)
    check("fill pacing entry", len(v4.orders) >= 1
          and all(o["effect"] == "open" for o in v4.orders))

    # Gross cap: existing 9% gross leaves only 1% headroom (cap is 10%).
    big = [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.09",
            "avg_cost": "100000", "mark_price": "100000",
            "market_value": "9000"}]
    v5 = MockVenue(positions=big)
    Bot(v5, "abcd1234", State(), candle_fn=candles_up).cycle(now)
    opens = [o for o in v5.orders if o["effect"] == "open"]
    check("gross cap respected", len(opens) == 1
          and float(opens[0]["qty"]) * up1[-1] <= 1000 + 1)

    # Stop cooldown: recorded on stop-out, blocks same dir, allows opposite,
    # expires after STOP_COOLDOWN.
    check("stop cooldown recorded", "BTC-PERP.HYPERLIQUID" in st2.stop_cooldown)
    t0 = now.timestamp()
    check("stop cooldown blocks same direction",
          stop_cooldown_active(st2, "BTC-PERP.HYPERLIQUID", 1, t0 + 3600))
    check("stop cooldown allows opposite direction",
          not stop_cooldown_active(st2, "BTC-PERP.HYPERLIQUID", -1, t0 + 3600))
    check("stop cooldown expires",
          not stop_cooldown_active(st2, "BTC-PERP.HYPERLIQUID", 1,
                                   t0 + STOP_COOLDOWN + 1))
    # Integration: stopped-out BTC does not re-open long next cycle.
    v6, st6 = MockVenue(positions=pos), State()
    Bot(v6, "abcd1234", st6, candle_fn=candles_up).cycle(now)
    v6._positions = []
    Bot(v6, "abcd1234", st6, candle_fn=candles_up).cycle(
        datetime(2026, 12, 30, 1, tzinfo=timezone.utc))
    check("no same-direction re-entry during cooldown",
          not any(o["effect"] == "open"
                  and o["symbol"] == "BTC-PERP.HYPERLIQUID"
                  for o in v6.orders))

    # Same-direction cap: existing 8% long caps a new long at 2%.
    big_long = [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.08",
                 "avg_cost": "100000", "mark_price": "100000",
                 "market_value": "8000"}]
    v7 = MockVenue(positions=big_long)
    Bot(v7, "abcd1234", State(), candle_fn=candles_up).cycle(now)
    opens7 = [o for o in v7.orders if o["effect"] == "open"]
    check("same-direction cap 10%", len(opens7) == 1
          and float(opens7[0]["qty"]) * up1[-1] <= 2000 + 1)

    # Daily brake tightened: -0.7% day triggers, -0.4% does not.
    check("daily stop is -0.6%", DAILY_STOP == -0.006)
    st8 = State(day="2026-12-30", day_start_equity=100_000.0)
    v8 = MockVenue(equity=99_300.0, positions=pos)
    Bot(v8, "abcd1234", st8, candle_fn=candles_up).cycle(now)
    check("daily brake fires at -0.7%", st8.halted_day == "2026-12-30")
    st9 = State(day="2026-12-30", day_start_equity=100_000.0)
    v9 = MockVenue(equity=99_600.0)
    Bot(v9, "abcd1234", st9, candle_fn=candles_up).cycle(now)
    check("daily brake quiet at -0.4%", st9.halted_day == "")

    # Pacing exit: pacing position older than PACE_HOLD is closed.
    pace_pos = [{"symbol": "BTC-PERP.HYPERLIQUID", "qty": "0.01",
                 "avg_cost": "100000", "mark_price": "100100",
                 "market_value": "1001"}]
    st10 = State(pace_opened={"BTC-PERP.HYPERLIQUID": t0 - PACE_HOLD - 60})
    v10 = MockVenue(positions=pace_pos)
    Bot(v10, "abcd1234", st10, candle_fn=candles_up).cycle(now)
    check("pacing position auto-closed after hold",
          any(o["effect"] == "close" for o in v10.orders)
          and "BTC-PERP.HYPERLIQUID" not in st10.pace_opened)
    # ...but a normal signal position of the same age is left alone.
    st11 = State()
    v11 = MockVenue(positions=pace_pos)
    Bot(v11, "abcd1234", st11, candle_fn=candles_up).cycle(now)
    check("signal position not pace-closed",
          not any(o["effect"] == "close" for o in v11.orders))

    failed = [n for n, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--selftest":
        return selftest()
    if argv and argv[0] == "--live":
        return live()
    if argv and argv[0] == "--dry-run":
        return dry_run()
    if argv:  # positional output dir -> grader entrypoint
        return grader_entry(argv[0])
    if os.environ.get("MAKEFUN_OUTPUT_DIR"):
        return grader_entry(os.environ["MAKEFUN_OUTPUT_DIR"])
    return dry_run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
