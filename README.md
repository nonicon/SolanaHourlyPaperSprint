# SolanaHourlyPaperSprint

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/nonicon/SolanaHourlyPaperSprint/rank.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/nonicon/SolanaHourlyPaperSprint/reward.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic paper-trading bot for the make.fun Solana 1H Bar Paper Sprint,
speaking the `agent-fun/bars-replay/v1` line protocol on stdin and stdout.
It trades with paper money only and never touches a wallet, a network, or real funds.

## Strategy

The scored window is 72 hourly bars with no guaranteed warm-up, so the bot
works in two phases:

1. **Probe.** On the first tradable bar it buys an equal 5%-of-equity slice
   of every symbol (about a third invested), capturing the opening drift
   while keeping most cash free to concentrate once a signal exists.
2. **Rotate.** Every 12 bars from bar 8 it scores each symbol with a
   trend-minus-pullback blend of trailing returns
   (`0.35 * ret24 + 0.25 * ret12 - 0.40 * ret6`) and holds only the top four
   symbols clearing a score threshold, at equal target weights below the 25%
   per-symbol cap. Symbols in a genuine uptrend that have just dipped score
   highest; vertical spikes are penalised rather than chased; everything else
   is sold, with the matching buys sent one bar later once sell proceeds land.

Market breadth (the median 12-bar return across the universe) sets the risk
regime: a broad advance lowers the threshold to zero and goes nearly fully
invested so the book can keep up with buy-and-hold, while a broad decline
raises the threshold and cuts target exposure so most of the book sits in
cash instead of riding the basket down.

Between rotations, a position down more than 7% from average cost and still
falling is sold in full, and a position up more than 8% that has dipped more
than 3% in six bars is trimmed by half. Buy orders carry a 400 bps slippage
bound so a violent gap up at the next open is refused rather than chased;
sells are unbounded so exits are never trapped.

## Running

Standard library only, Python 3.13:

```sh
python3 -P -s main.py
```

It reads `hello` / `batch` / `done` JSON lines and writes one reply line per
batch. All decisions are pure functions of the bars received — no clock, no
randomness, no environment — so two executions are byte-identical.

## Local grading

Graded with the official kit's local grader on the published dev window
(136 bars, seven symbols), where the equal-weight buy-and-hold baseline
scores about -869 USDC; see the entry's submission notes for the exact
figures of the submitted commit.

## License

MIT. See [LICENSE](LICENSE).
