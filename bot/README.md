# Practice bot for Claude's strategy

Runs `strategies/claude.py` on an OANDA **practice** account. It can't trade real money: the only server address in
the code is OANDA's practice server, which doesn't accept live tokens. This is not financial advice.

## Set up on Windows

1. Install [Python](https://www.python.org/downloads/).
2. Open a [free OANDA demo account](https://www.oanda.com/apply/demo/).
3. Create a token on [OANDA's token page](https://hub.oanda.com/tpa/personal_token). Choose **fxTrade Practice**, not
   live. Don't share the token or paste it in a chat.
4. If you downloaded a zip, right-click it and choose **Extract All**. The bot can't run from inside the zip.
5. Double-click `START HERE.bat`. The first time, it installs three packages and asks for the token.

When it works, the window shows your practice balance, which trades are on, and the time of the next possible trade.
Then it stays quiet until that time.

The token is saved in your user folder as `.oanda_practice_token`, outside this project.

## When it trades

| Trade | Days | Opens and closes |
| --- | --- | --- |
| Buy USDJPY | the 5th, 10th, 15th, 20th, 25th, 30th, or the Friday before a weekend one | 9:30 to 9:55 Tokyo |
| Short USDJPY | the same days | 9:55 to 10:30 Tokyo |
| Short EURUSD | Monday to Friday | 9:00 to 13:00 London |

In UK winter, 9:30 to 10:30 in Tokyo is 00:30 to 01:30. In summer it is 01:30 to 02:30.

The computer has to be on and online at those times. The bot stops Windows from going to sleep by itself, but not when
you close a laptop's lid. If it is off when a trade should close, the trade stays open at OANDA with its stop loss,
and the bot closes it the next time it starts.

## Commands

    python bot/practice_bot.py check     connect and show which trades are on. Sends no orders.
    python bot/practice_bot.py run       trade until you press Ctrl+C
    python bot/practice_bot.py close     close every trade the bot opened
    python bot/practice_bot.py report    results, spreads and slippage so far

Every order is written to `journal.csv` in this folder. If the token has several practice accounts, set the environment
variable `OANDA_ACCOUNT` to the one to use.

## Differences from the backtest

- Trade sizes are the strategy file's own, `SIZE_TIMES = 2.26`: up to about 17 times the account.
- The safety switch counts OANDA's spread (0.7 pips on EURUSD, 1.2 on USDJPY) and no commission. Change `SPREAD` and
  `COMMISSION` in `practice_bot.py` if your account differs.
- An entry that would be more than 30 seconds late is skipped. An order is never sent twice.

`test_replay.py` replays past prices through the bot with a pretend OANDA and compares the trades with `judge.py`.
It has not been run against OANDA's real practice server.
