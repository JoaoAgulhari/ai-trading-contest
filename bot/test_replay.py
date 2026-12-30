"""
Replays past prices through the bot with a pretend OANDA, and compares its trades with judge.py's.
Needs the price files described in the README. Sends nothing anywhere.

    python bot/test_replay.py --data data --from 2026-01-01 --to 2026-04-01
"""
import argparse
import csv
import os
import re
import sys
import tempfile

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import judge
import practice_bot as pb

GBP = 1.25                  # the pretend account is in pounds, at a fixed rate


class FakeClock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class FakeOanda:
    """Fills at the open of the bar that contains the current moment, as judge.py does."""

    def __init__(self, data, clock):
        self.clock, self.trades, self.next_id, self.balance, self.done = clock, {}, 1, 10_000 / GBP, []
        self.lose_reply_at = set()                  # order numbers whose answer gets lost on the way back
        self.orders = 0
        self.px = {}
        for pair in pb.OANDA_NAME:
            d = pd.read_csv(os.path.join(data, f"{pair}_M5.csv"))
            self.px[pb.OANDA_NAME[pair]] = (pd.to_datetime(d.time).to_numpy("datetime64[s]").astype("int64"),
                                            d.open.to_numpy(), d.high.to_numpy(), d.low.to_numpy(), d.close.to_numpy())

    def quote(self, name):
        t, o = self.px[name][:2]
        bid = float(o[np.searchsorted(t, self.clock.now(), "right") - 1])
        return bid, bid + pb.SPREAD[name.replace("_", "")]

    def profit(self, tr, price):
        gain = (price - tr["price"]) * tr["units"]
        return (gain / price if tr["name"] == "USD_JPY" else gain) / GBP

    def hit_stops(self):
        for i, tr in list(self.trades.items()):
            t, o, h, l, c = self.px[tr["name"]]
            a, b = np.searchsorted(t, tr["seen"], "left"), np.searchsorted(t, self.clock.now() // 300 * 300, "left")
            hit = (l[a:b] <= tr["stop"]) if tr["units"] > 0 else (h[a:b] + self.quote(tr["name"])[1]
                                                                 - self.quote(tr["name"])[0] >= tr["stop"])
            tr["seen"] = self.clock.now() // 300 * 300
            if hit.any():
                self.finish(i, tr["stop"], "stop")

    def finish(self, i, price, why):
        tr = self.trades.pop(i)
        gain = self.profit(tr, price)
        self.balance += gain
        self.done.append(dict(tag=tr["tag"], open=tr["time"], close=self.clock.now(), units=tr["units"],
                              ratio=tr["ratio"], entry=tr["price"], exit=price, why=why))
        return gain

    def nav(self):
        return self.balance + sum(self.profit(t, self.quote(t["name"])[t["units"] < 0]) for t in self.trades.values())

    def __call__(self, method, path, body=None):
        self.clock.t += 0.2                         # every call takes a moment
        self.hit_stops()
        if path == "/v3/accounts":
            return {"accounts": [{"id": "101-MT4", "tags": ["MT4"]}, {"id": "101-1", "tags": []}]}
        if "/pricing" in path:
            q = {n: self.quote(n) for n in self.px}
            return {"time": f"{self.clock.now():.9f}", "homeConversions": [{"currency": "USD", "positionValue": str(1 / GBP)}],
                    "prices": [{"instrument": n, "bids": [{"price": str(b)}], "asks": [{"price": str(a)}]}
                               for n, (b, a) in q.items()]}
        if path.endswith("/summary"):
            return {"account": {"NAV": str(self.nav()), "currency": "GBP"}}
        if path.endswith("/openTrades"):
            return {"trades": [{"id": i, "instrument": t["name"], "currentUnits": str(t["units"]),
                                "openTime": f"{t['time']:.9f}", "clientExtensions": {"id": t["ref"], "tag": t["tag"]}}
                               for i, t in self.trades.items()] + [{"id": "999", "instrument": "EUR_USD",
                                                                   "currentUnits": "5", "openTime": "1.0"}]}
        if "/candles" in path:
            name, start = re.search(r"instruments/(\w+)/", path)[1], int(re.search(r"from=(\d+)", path)[1])
            t, o, _, _, c = self.px[name]
            a, b = np.searchsorted(t, start), np.searchsorted(t, self.clock.now(), "right")
            return {"candles": [{"time": f"{t[k]}.000000000", "bid": {"o": str(o[k]), "c": str(c[k])},
                                 "complete": bool(t[k] + 300 + 2 <= self.clock.now())} for k in range(a, min(b, a + 5000))]}
        if method == "PUT":
            i = path.split("/")[-2]
            assert i in self.trades, "tried to close a trade that isn't the bot's"
            price = self.quote(self.trades[i]["name"])[self.trades[i]["units"] < 0]
            gain = self.finish(i, price, "bot")
            return {"orderFillTransaction": {"price": str(price), "pl": str(gain), "accountBalance": str(self.balance)}}
        if method == "POST":
            od = body["order"]
            self.orders += 1
            bid, ask = self.quote(od["instrument"])
            units, i = int(od["units"]), str(self.next_id)
            self.next_id += 1
            price = ask if units > 0 else bid
            dollars = abs(units) * (1 if od["instrument"] == "USD_JPY" else bid)
            self.trades[i] = dict(name=od["instrument"], units=units, price=price, stop=float(od["stopLossOnFill"]["price"]),
                                  time=self.clock.now(), seen=self.clock.now() // 300 * 300,
                                  ref=od["tradeClientExtensions"]["id"], tag=od["tradeClientExtensions"]["tag"],
                                  ratio=dollars / (self.nav() * GBP))
            if self.orders in self.lose_reply_at:
                raise TimeoutError("pretend: the answer was lost")
            return {"orderFillTransaction": {"price": str(price)}}
        raise AssertionError((method, path))


def judge_trades(data, start, end):
    """judge.py's trades with the same costs as the bot."""
    with tempfile.TemporaryDirectory() as tmp:
        for f in os.listdir(data):
            if f.endswith("M5.csv") or f == "fx_daily.csv":
                os.symlink(os.path.abspath(os.path.join(data, f)), os.path.join(tmp, f))
        with open(os.path.join(data, "markets.csv")) as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            if r["market"] in pb.SPREAD:
                r["spread_fixed"], r["commission_usd_per_lot"] = pb.SPREAD[r["market"]], 0
        with open(os.path.join(tmp, "markets.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, rows[0].keys())
            w.writeheader()
            w.writerows(rows)
        copy = os.path.join(tmp, "claude.py")
        with open(pb.STRATEGY) as f:
            text = f.read()
        text += f"\nSPREAD = {pb.SPREAD!r}\nCOMMISSION = {pb.COMMISSION!r}\n"
        with open(copy, "w") as f:
            f.write(text)
        engine = judge.Engine(copy, tmp, end=end, start=start)
        engine.run()
        return engine


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", default="data")
    p.add_argument("--from", dest="start", default="2026-01-01")
    p.add_argument("--to", dest="end", default="2026-04-01")
    p.add_argument("--faults", action="store_true", help="lose some replies and restart the bot in the middle of trades")
    a = p.parse_args()
    t0, t1 = (int(pd.Timestamp(x).timestamp()) for x in (a.start, a.end))
    clock = FakeClock(t0 + 7)
    fake = FakeOanda(a.data, clock)
    with tempfile.TemporaryDirectory() as tmp:
        files = dict(journal=os.path.join(tmp, "j.csv"), sent_file=os.path.join(tmp, "s.json"), quiet=True)
        stops = [t1]
        if a.faults:
            fake.lose_reply_at = {3, 10}
            stops = sorted([t0 + 86400 * k + 10 * 3600 for k in range(4, (t1 - t0) // 86400, 9)]) + [t1]
        for stop in stops:                          # each round is a restart of the bot, some in the middle of a trade
            pb.Bot(fake, clock, **files).run(until=stop)
    judged = judge_trades(a.data, a.start, a.end)
    return fake, judged


if __name__ == "__main__":
    fake, judged = main()
    key = lambda tag, t: (tag.split(" ")[0], int(t) // 300 * 300)
    mine = {key(d["tag"], d["open"]): d for d in fake.done}
    theirs = {key(t.tag, t.entry_ns // 10**9): t for t in judged.closed}
    both = mine.keys() & theirs.keys()
    print(f"bot {len(mine)} trades, judge {len(theirs)}, in both {len(both)}")
    print("only bot:", sorted(mine.keys() - theirs.keys())[:5], " only judge:", sorted(theirs.keys() - mine.keys())[:5])
    price = max(abs(mine[k]["entry"] - theirs[k].entry) + abs(mine[k]["exit"] - theirs[k].exit) for k in both)
    late = max(abs(int(mine[k]["close"]) // 300 * 300 - theirs[k].exit_ns // 10**9) for k in both)
    print(f"largest price difference {price:.6f}, largest exit time difference {late:.0f} s")
    print("bot's end value: %.2f dollars" % (fake.balance * GBP), " open at the end:", len(fake.trades))
    gap = fake.balance * GBP / judged.balance - 1
    print(f"judge's end value: {judged.balance:.2f} dollars, difference {gap:+.2%}")
    ok = abs(gap) < 0.01 and mine.keys() == theirs.keys() and price < 1e-6 and late == 0
    print("PASS" if ok else "DIFFERENT")
    sys.exit(not ok)
