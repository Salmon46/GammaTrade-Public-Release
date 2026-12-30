# Combining strategies

PortfolioLab backtests several strategies on the same bars, measures how their returns move together, and chooses weights for combining them. Combining strategies lowers risk only to the extent that their returns are not correlated, and correlations tend to rise in sell-offs, so PortfolioLab also reports how the weighted portfolio behaves with every correlation raised to a stress level.

## Running it

```bash
gammatrade portfolio sma_crossover donchian_breakout trend_momentum -s BTC/USD,ETH/USD --start 2026-06-01 --end 2026-12-01
```

```text
Portfolio Allocation (min_variance) across sma_crossover, donchian_breakout, trend_momentum
      Optimal Weights
 Strategy           Weight
 sma_crossover       0.00%
 donchian_breakout  67.37%
 trend_momentum     32.63%
Annualized return                   -4.27%
Annualized volatility               14.80%
Portfolio Sharpe                    -0.29
Max drawdown                        10.46%
Avg pairwise correlation            +0.587
Diversification ratio               1.15x
Stressed vol / Sharpe (rho>=0.85)   16.40% / -0.26
MC Risk of Ruin / 95% VaR / CVaR    0.0% / 18.6% / 22.3%
```

Without names, `portfolio` combines all built-in strategies. Each strategy is backtested separately with the same costs and risk settings, and its returns per bar form one column of the matrix that the rest of the analysis works on.

| Option | Default | Meaning |
| --- | --- | --- |
| `--allocator` | `min_variance` | How to weight the strategies, from the table below |
| `--stress-corr` | `0.85` | The correlation floor for the stress test |
| `--report FILE` | | Writes an HTML report with the weights, the correlation matrix, and the equity curve |
| `--json` | | Prints everything as JSON |

## Allocators

All allocators are long-only and their weights sum to one.

| Name | Weights |
| --- | --- |
| `equal_weight` | The same for every strategy |
| `inverse_vol` | Proportional to one over each strategy's volatility |
| `min_variance` | The combination with the lowest variance |
| `max_sharpe` | The combination with the highest Sharpe ratio, solved as a convex problem (the Charnes-Cooper form) |

`min_variance` is the default because it depends only on the covariance of the returns, which can be estimated far more reliably than their means. `max_sharpe` needs estimates of the means too and is correspondingly more sensitive to noise in them.

## What the figures mean

| Figure | Definition |
| --- | --- |
| Annualized return, volatility, Sharpe | Of the weighted portfolio returns |
| Max drawdown | Of the weighted portfolio |
| Avg pairwise correlation | The mean correlation between the strategies' returns |
| Diversification ratio | The weighted average of the strategies' volatilities over the portfolio's volatility. 1 means no diversification at all |
| Stressed vol / Sharpe | The same weights, with every correlation raised to at least `--stress-corr` |
| Risk of Ruin / VaR / CVaR | From 1,000 stationary block-bootstrap paths of the portfolio returns: the chance of a 40% drawdown, and the 95% value at risk and expected shortfall of the final return |

The stressed figures are the honest ones to plan with. In the run above the strategies already move together (+0.587 on average), so the diversification ratio is only 1.15, and forcing correlations up to 0.85 raises the volatility by only 1.6 points, from 14.80% to 16.40%. A portfolio of truly independent strategies would show a much larger gap.

The weights are estimated on the same period they are evaluated on, so the portfolio figures are in-sample in the same sense that an optimized backtest is. They describe how the strategies relate, not what the weighted portfolio will earn.

## From Python

```python
from gammatrade import load_bars
from gammatrade.verify import PortfolioLab, benjamini_hochberg

bars = load_bars(["BTC/USD", "ETH/USD"], timeframe="1h")
lab = PortfolioLab(["sma_crossover", "donchian_breakout", "momentum.py"], bars)
report = lab.evaluate(allocator="max_sharpe", stress_corr=0.9, mc_paths=2000, ruin_drawdown=0.3)
print(report.weights, report.stressed_sharpe)
report.save("portfolio.html")
```

`PortfolioLab(strategies, bars, *, costs=None, risk=None, events=(), instruments=None, seed=1)` needs at least two strategies. `strategies` can also be a dictionary from labels to strategies, which allows the same class with different parameters:

```python
from gammatrade.strategies import DonchianBreakout

lab = PortfolioLab({"fast": DonchianBreakout(period=24), "slow": DonchianBreakout(period=96)}, bars)
```

## Correcting for many strategies

Testing many strategies at once creates a multiple-testing problem: with twenty strategies and a 5% threshold, one is expected to pass by chance alone. `gammatrade compare --verify` runs a permutation test on each strategy and adjusts the p-values with the Benjamini-Hochberg procedure, which controls the expected share of false discoveries among the strategies that pass. The same procedure is available directly:

```python
from gammatrade.verify import benjamini_hochberg

for q, significant in benjamini_hochberg([0.003, 0.04, 0.2, 0.01], alpha=0.05):
    print(f"q = {q:.3f}", "significant" if significant else "")
```
