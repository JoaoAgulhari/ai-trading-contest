"""
Trades strategies/claude.py on an OANDA PRACTICE account. It cannot trade a live account: the only address in
this file is OANDA's practice server, which refuses live tokens.

    python bot/practice_bot.py check     connect, load prices, show what each trade would do. Sends no orders.
    python bot/practice_bot.py run       trade until you press Ctrl+C
    python bot/practice_bot.py close     close every trade this bot opened
    python bot/practice_bot.py report    results so far, from the journal

The decisions come from strategies/claude.py, which is loaded unchanged. This file supplies prices and account
values, sends the orders, and closes each trade at its exit time. Trades you open by hand are left alone.
"""
import argparse
import csv
import http.client
import importlib.util
import json
import os
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections import namedtuple

try:
    import numpy as np
    import pandas as pd
    if sys.platform == "win32":
        import tzdata  # noqa: F401  (Windows has no list of time zones of its own)
except ImportError:                                 # the first start: install what is missing, then start again
    if os.environ.get("BOT_INSTALLED"):
        raise
    print("Installing what the bot needs. This happens once and can take a few minutes...", flush=True)
    needs = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
    failed = subprocess.call([sys.executable, "-m", "pip", "install", "-r", needs])
    if not failed:
        failed = subprocess.call([sys.executable, os.path.abspath(__file__)] + sys.argv[1:],
                                 env=dict(os.environ, BOT_INSTALLED="1"))
    else:
        print("\nThe Python packages could not be installed. The reason is in the lines above.")
        if len(sys.argv) == 1:
            input("Press Enter to close.")
    sys.exit(failed)

HOST = "https://api-fxpractice.oanda.com"           # practice only, on purpose
HERE = os.path.dirname(os.path.abspath(__file__))
STRATEGY = os.path.join(HERE, "..", "strategies", "claude.py")
TOKEN_FILE = os.path.join(os.path.expanduser("~"), ".oanda_practice_token")
JOURNAL = os.path.join(HERE, "journal.csv")
SENT_FILE = os.path.join(HERE, "sent_orders.json")

# OANDA's cost in price units, used by the strategy's safety switch: spread only, no commission.
# Taken from Joao's screen on 30 December 2026: 0.7 pips on EURUSD, 1.2 pips on USDJPY.
SPREAD = {"EURUSD": 0.00007, "USDJPY": 0.012}
COMMISSION = 0.0

HISTORY_DAYS = 1000         # the safety switch looks back about two years
BAR = 300                   # seconds in a 5-minute bar
MAX_LATE = 30               # an entry more than this many seconds late is skipped
ID_PREFIX = "clockbot-"     # marks this bot's trades
OANDA_NAME = {"EURUSD": "EUR_USD", "USDJPY": "USD_JPY"}
DIGITS = {"EURUSD": 5, "USDJPY": 3}
FIELDS = ["time_utc", "event", "trade", "market", "units", "wanted_price", "fill_price", "slippage_pips",
          "spread_pips", "profit", "account_value", "note"]


class ApiError(Exception):
    def __init__(self, status, text):
        super().__init__(f"OANDA answered {status}: {text[:300]}")
        self.status = status


class Api:
    """HTTPS calls to OANDA's practice server."""

    def __init__(self, token):
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                        "Accept-Datetime-Format": "UNIX"}

    def __call__(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(HOST + path, data=data, method=method, headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode("utf-8", "replace")) from None


class Clock:
    now = staticmethod(time.time)
    sleep = staticmethod(time.sleep)


Position = namedtuple("Position", "id tag market side units entry_ns")
Pending = namedtuple("Pending", "market side size_pct stop tag")


class Bars:
    """Closed 5-minute bid bars of one pair, in the shape the strategy expects."""

    def __init__(self):
        self.time = np.empty(0, dtype="datetime64[ns]")
        self.open = np.empty(0)
        self.close = np.empty(0)

    def __len__(self):
        return len(self.close)

    def add(self, rows):
        if rows:
            stamps = np.array([r[0] for r in rows], dtype="int64") * 1_000_000_000
            self.time = np.concatenate([self.time, stamps.view("datetime64[ns]")])
            self.open = np.concatenate([self.open, [r[1] for r in rows]])
            self.close = np.concatenate([self.close, [r[2] for r in rows]])

    @property
    def last(self):
        return int(self.time[-1].astype("int64")) // 1_000_000_000 if len(self) else None


class Ctx:
    """What the strategy's on_bar receives. Same names as in judge.py."""

    def __init__(self, bars):
        self._bars, self.state = bars, {}
        self.now, self.equity, self.open_trades, self.wanted = None, 0.0, [], []

    def bars(self, market, timeframe):
        return self._bars[market]

    def price(self, market):
        return float(self._bars[market].close[-1])

    def positions(self, market=None):
        return [t for t in self.open_trades if market in (None, t.market)]

    def orders(self, market=None):
        return [o for o in self.wanted if market in (None, o.market)]

    def close(self, trade):
        pass                                        # Bot.close_due has already done it

    def buy(self, market, size_pct, stop, expire_bars=None, tag=""):
        self.wanted.append(Pending(market, +1, size_pct, stop, tag))

    def sell(self, market, size_pct, stop, expire_bars=None, tag=""):
        self.wanted.append(Pending(market, -1, size_pct, stop, tag))


def load_strategy():
    spec = importlib.util.spec_from_file_location("claude_strategy", STRATEGY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.SPREAD, module.COMMISSION = SPREAD, COMMISSION
    return module


def utc(seconds):
    return pd.Timestamp(int(seconds), unit="s").strftime("%Y-%m-%d %H:%M:%S")


class Bot:
    def __init__(self, api, clock=Clock, journal=JOURNAL, sent_file=SENT_FILE, quiet=False):
        self.api, self.clock, self.quiet = api, clock, quiet
        self.journal, self.sent_file = journal, sent_file
        self.s = load_strategy()
        self.offset = 0.0                           # OANDA's clock minus this computer's clock
        self.bars = {pair: Bars() for pair, _ in self.s.DATA}
        self.ctx = Ctx(self.bars)
        self.account = self.find_account()
        self.base = f"/v3/accounts/{self.account}"
        self.sent = {}
        if os.path.exists(sent_file):
            with open(sent_file) as f:
                self.sent = json.load(f)

    # ---- talking to OANDA

    def now(self):
        return self.clock.now() + self.offset

    def say(self, text):
        if not self.quiet:
            print(f"{utc(self.now())} UTC  {text}", flush=True)

    def find_account(self):
        accounts = [a["id"] for a in self.api("GET", "/v3/accounts")["accounts"] if "MT4" not in a.get("tags", [])]
        wanted = os.environ.get("OANDA_ACCOUNT")
        if wanted:
            if wanted not in accounts:
                raise SystemExit(f"Account {wanted} is not one this token can use.")
            return wanted
        if not accounts:
            raise SystemExit("This token has no practice account that works with the API (a v20 account, not MT4).")
        return accounts[0]

    def quotes(self):
        """Bid, ask and the value of the account in US dollars. Also sets the clock by OANDA's time."""
        names = ",".join(OANDA_NAME[p] for p in self.bars)
        before = self.clock.now()
        answer = self.api("GET", f"{self.base}/pricing?instruments={names}&includeHomeConversions=true")
        self.offset = float(answer["time"]) - (before + self.clock.now()) / 2
        prices = {p["instrument"]: p for p in answer["prices"]}
        found = {pair: (float(prices[OANDA_NAME[pair]]["bids"][0]["price"]),
                        float(prices[OANDA_NAME[pair]]["asks"][0]["price"])) for pair in self.bars}
        summary = self.api("GET", f"{self.base}/summary")["account"]
        self.value, self.currency = float(summary["NAV"]), summary["currency"]
        per_dollar = 1.0 if self.currency == "USD" else next(
            float(c["positionValue"]) for c in answer["homeConversions"] if c["currency"] == "USD")
        return found, self.value / per_dollar

    def my_trades(self):
        trades = []
        for t in self.api("GET", f"{self.base}/openTrades")["trades"]:
            mine = t.get("clientExtensions", {})
            if not mine.get("id", "").startswith(ID_PREFIX):
                continue
            pair = next(k for k, v in OANDA_NAME.items() if v == t["instrument"])
            units = float(t["currentUnits"])
            opened = int(float(t["openTime"])) // BAR * BAR
            trades.append(Position(t["id"], mine["tag"], pair, 1 if units > 0 else -1, abs(units),
                                   opened * 1_000_000_000))
        return trades

    def load_bars(self, pair, until):
        """Adds every closed bar that opened before `until`."""
        bars = self.bars[pair]
        start = bars.last + BAR if len(bars) else until - HISTORY_DAYS * 86400
        while start < until:
            answer = self.api("GET", f"/v3/instruments/{OANDA_NAME[pair]}/candles"
                                     f"?price=B&granularity=M5&from={start}&count=5000")["candles"]
            rows = [(int(float(c["time"])), float(c["bid"]["o"]), float(c["bid"]["c"])) for c in answer
                    if c["complete"] and start <= int(float(c["time"])) < until]
            bars.add(rows)
            if not rows or len(answer) < 5000:
                return
            start = rows[-1][0] + BAR

    # ---- trading

    def note(self, event, **values):
        row = dict.fromkeys(FIELDS, "")
        row.update(values, time_utc=utc(self.now()), event=event, account_value=f"{self.value:.2f}")
        new = not os.path.exists(self.journal)
        with open(self.journal, "a", newline="") as f:
            writer = csv.DictWriter(f, FIELDS)
            if new:
                writer.writeheader()
            writer.writerow(row)
        self.say("  ".join([event.upper()] + [f"{k}={v}" for k, v in values.items() if v != ""]))

    def close_trade(self, trade, quote=None):
        fill = self.api("PUT", f"{self.base}/trades/{trade.id}/close", {"units": "ALL"}).get("orderFillTransaction")
        if not fill:
            self.note("not closed", trade=trade.tag, market=trade.market, note="OANDA did not fill the close")
            return False
        self.value = float(fill["accountBalance"])
        values = dict(trade=trade.tag, market=trade.market, units=-trade.side * trade.units, fill_price=fill["price"],
                      profit=fill["pl"])
        if quote:
            values.update(self.fill_quality(trade.market, -trade.side, quote, float(fill["price"])))
        self.note("closed", **values)
        return True

    def close_due(self, quotes, at):
        """Closes this bot's trades whose exit time has come, including after a restart. True if none is left."""
        done = True
        for trade in self.my_trades():
            if self.s.is_due(trade, at * 1_000_000_000):
                done = self.close_trade(trade, quotes[trade.market]) and done
        return done

    def fill_quality(self, pair, side, quote, price):
        pip = 10.0 ** (1 - DIGITS[pair])
        wanted = quote[1] if side > 0 else quote[0]
        return dict(wanted_price=wanted, slippage_pips=round(side * (price - wanted) / pip, 2),
                    spread_pips=round((quote[1] - quote[0]) / pip, 2))

    def send(self, order, at, quotes, dollars):
        name = order.tag.split(" ")[0]
        ref = f"{ID_PREFIX}{name}-{utc(at)[:10]}"
        if ref in self.sent:
            return self.say(f"{name}: already sent today, not sent again")
        bid = quotes[order.market][0]
        per_unit = 1.0 if order.market in self.s.DOLLAR_FIRST else bid          # dollars in one unit
        units = int(dollars * order.size_pct / 100.0 / per_unit) * order.side
        if units == 0:
            return self.say(f"{name}: the account is too small for one unit")
        body = {"order": {"type": "MARKET", "instrument": OANDA_NAME[order.market], "units": str(units),
                          "timeInForce": "FOK", "positionFill": "DEFAULT",
                          "stopLossOnFill": {"price": f"{order.stop:.{DIGITS[order.market]}f}", "timeInForce": "GTC"},
                          "tradeClientExtensions": {"id": ref, "tag": order.tag}}}
        # Written down before it is sent, and never sent twice: if the connection breaks we can't know whether
        # OANDA got it. If it did, the next look at the open trades finds it.
        self.sent[ref] = utc(self.now())
        with open(self.sent_file, "w") as f:
            json.dump(self.sent, f)
        answer = self.api("POST", f"{self.base}/orders", body)
        fill = answer.get("orderFillTransaction")
        common = dict(trade=order.tag, market=order.market, units=units)
        if not fill:
            reason = answer.get("orderCancelTransaction", {}).get("reason", "no fill")
            return self.note("not opened", note=reason, **common)
        price = float(fill["price"])
        self.note("opened", fill_price=price, note=f"stop {body['order']['stopLossOnFill']['price']}", **common,
                  **self.fill_quality(order.market, order.side, quotes[order.market], price))

    def entries_at(self, at):
        """The trades whose entry minute is this moment, on the clock of their city."""
        ns = at * 1_000_000_000
        ahead = self.s.minutes_from_utc(self.ctx, ns)
        found = []
        for row in self.s.TRADES:
            day, weekday, minute = self.s.wall_clock(ns, ahead[row[3]])
            if weekday <= 4 and minute == self.s.minute_of(row[4]) and (not row[8] or self.s.settlement_day(day)):
                found.append(row)
        return found

    def step(self, at):
        """One 5-minute mark. `at` is that moment, in seconds since 1970."""
        quotes, _ = self.quotes()
        flat = self.close_due(quotes, at)
        due = self.entries_at(at)
        if not due:
            return
        if not flat:
            return self.say("an old trade could not be closed, so no new trade is opened")
        for row in due:                             # wait until OANDA has finished the bar that just closed
            while True:
                self.load_bars(row[1], at)
                if self.bars[row[1]].last == at - BAR or self.now() > at + MAX_LATE - 5:
                    break
                self.clock.sleep(1)
        quotes, dollars = self.quotes()
        self.ctx.now, self.ctx.equity = pd.Timestamp(at, unit="s", tz="UTC"), dollars
        self.ctx.open_trades, self.ctx.wanted = self.my_trades(), []
        self.s.on_bar(self.ctx)
        orders = self.ctx.wanted
        if not orders:
            names = ", ".join(r[0] for r in due)
            self.say(f"{names}: skipped (its safety switch is off, or a price bar is missing)")
        for order in orders:
            if self.now() > at + MAX_LATE:
                self.note("not opened", trade=order.tag, market=order.market, note="too late")
            else:
                self.send(order, at, quotes, dollars)

    def prepare(self):
        """Loads the price history and builds the safety switch's paper record, so entries are quick later."""
        _, dollars = self.quotes()
        at = int(self.now()) // BAR * BAR
        for pair in self.bars:
            self.load_bars(pair, at)
        self.say(f"practice account {self.account}: {self.value:,.2f} {self.currency}")
        for row in self.s.TRADES:
            ahead = self.s.minutes_from_utc(self.ctx, at * 1_000_000_000)[row[3]]
            today = self.s.wall_clock(at * 1_000_000_000, ahead)[0]
            results = self.s.past_results(self.ctx, row, today)
            count = self.s.SWITCH[row[8]]
            if len(results) < count:
                raise SystemExit(f"Only {len(results)} past signals for {row[0]}, {count} are needed. Not trading.")
            total = sum(results[-count:])
            size = row[6] * self.s.SIZE * 10.0 / row[7] / 100.0
            self.say(f"{row[0]:10} {'ON ' if total > 0 else 'OFF'} (last {count} signals on paper: {total:+.0f} "
                     f"basis points), {row[4][0]}:{row[4][1]:02d} to {row[5][0]}:{row[5][1]:02d} {row[3]} time, "
                     f"about {size:.1f} times the account")
        return dollars

    def next_entry(self):
        """The next entry time of a trade whose safety switch is on, in UK time."""
        at = (int(self.now()) // BAR + 1) * BAR
        for moment in range(at, at + 8 * 86400, BAR):
            for row in self.entries_at(moment):
                results = self.ctx.state["paper"][row[0]]["results"]
                if sum(results[-self.s.SWITCH[row[8]]:]) > 0:
                    return f"{row[0]}, {pd.Timestamp(moment, unit='s', tz='UTC').tz_convert(self.s.LONDON):%A %d %B at %H:%M} UK time"
        return "none in the next week"

    def run(self, until=None):
        self.prepare()
        self.say(f"next possible trade: {self.next_entry()}")
        self.say("running. Keep this window open and the computer awake. Ctrl+C stops it.")
        mark = int(self.now()) // BAR * BAR
        while until is None or mark < until:
            mark = max(mark + BAR, int(self.now()) // BAR * BAR)
            while self.now() < mark:
                self.clock.sleep(min(20, max(0.05, mark - self.now())))
            for attempt in range(5):                # exits are tried again. An entry is never sent twice.
                try:
                    self.step(mark)
                    break
                except ApiError as error:
                    if error.status in (401, 403):
                        raise
                    self.say(str(error))
                except (OSError, ValueError, LookupError, http.client.HTTPException) as error:
                    self.say(f"problem: {error!r}")
                self.clock.sleep(3)


def ask_token():
    """Typed in the open, because hidden input ignores Ctrl+V in some Windows windows. The screen is cleared after."""
    print("Paste your OANDA PRACTICE token (Ctrl+V or right-click) and press Enter.")
    token = "".join(c for c in input("Token: ") if c.isalnum() or c == "-")
    os.system("cls" if sys.platform == "win32" else "clear")
    return token


def connect():
    """Logs in with the token from OANDA_PRACTICE_TOKEN, the saved file or the keyboard. Saves one only if it works."""
    token = os.environ.get("OANDA_PRACTICE_TOKEN", "").strip()
    if token:
        return Bot(Api(token))
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
    typed = not token
    while True:
        token = token or ask_token()
        if token:
            print("Connecting to OANDA's practice server...")
            try:
                bot = Bot(Api(token))
                break
            except ApiError as error:
                if error.status not in (400, 401, 403):
                    raise
        print("OANDA refused that token. It has to be an fxTrade PRACTICE token. A live token doesn't work here.")
        token, typed = "", True
    if typed:
        with os.fdopen(os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(token)
        print(f"Connected. The token is saved in {TOKEN_FILE}. Delete that file to forget it.")
    return bot


def keep_awake():
    if sys.platform == "win32":                     # stops Windows from going to sleep while the bot runs
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)


def report(path=JOURNAL):
    if not os.path.exists(path):
        return print("No trades yet.")
    rows = pd.read_csv(path)
    fills = rows[rows.event.isin(["opened", "closed"])]
    closed = rows[rows.event == "closed"]
    print(f"{len(closed)} trades closed by the bot, profit {closed.profit.sum():+.2f} in the account's currency.")
    print("Trades closed by their stop loss are not in this total: see Transaction History at OANDA.")
    if len(fills):
        print(fills.groupby("market")[["spread_pips", "slippage_pips"]].mean().round(2).to_string())
    print(f"Backtest assumed spreads of 0.7 (EURUSD) and 1.2 (USDJPY) and no slippage. "
          f"Orders not filled: {(rows.event == 'not opened').sum()}")


def main():
    parser = argparse.ArgumentParser(description="Claude's strategy on an OANDA practice account")
    parser.add_argument("command", nargs="?", default="run", choices=["check", "run", "close", "report"])
    command = parser.parse_args().command
    if command == "report":
        return report()
    try:
        bot = connect()
        if command == "check":
            bot.prepare()
            print("Check finished. No orders were sent.")
        elif command == "close":
            bot.quotes()
            for trade in bot.my_trades():
                bot.close_trade(trade)
            print("Done.")
        else:
            keep_awake()
            bot.run()
    except ApiError as error:
        if error.status in (401, 403):
            raise SystemExit(f"OANDA refused the token. Delete {TOKEN_FILE}, start again and paste a new PRACTICE token.")
        raise SystemExit(str(error))
    except OSError as error:
        raise SystemExit(f"Could not reach OANDA: {error}\nCheck the internet connection, then start again.")
    except KeyboardInterrupt:
        print("\nStopped. An open trade stays open, with its stop loss, until you run this again or use 'close'.")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main()
    else:                                           # double-clicked: keep the window open so any message can be read
        try:
            main()
        except SystemExit as stop:
            print(stop)
        except Exception:
            traceback.print_exc()
        input("\nThe bot has stopped. Press Enter to close.")
