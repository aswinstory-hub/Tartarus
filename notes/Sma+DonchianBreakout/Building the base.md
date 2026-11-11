---
id: 23946161-8c85-45d0-9ce9-f26d1ba5db98
title: Building the base
tags: []
pinned: false
created: 2026-11-03T12:39:20.675191500+00:00
modified: 2026-11-05T11:29:30.253098700+00:00
---
# Building the base

## Hypothesis

> 10-Period Donchian channel with SMA 21, 9 for broader trend identification and Supertrend

## Rules

### <span style="color: #22c55e">Long Side</span>

> - SMA 9 above SMA 21
> - Price Breaks Above Donchian Channel
> - Price Above SuperTrend
> 
>
> Enter a Long position
>
> Stop-Loss:- 1.5 * ATR
>
> Target:- 2 * ATR

### <span style="color: #ef4444">Short Side</span>

> - SMA 9 Below SMA 21
> - Price Breaks Below Donchian Channel
> - Price Below SuperTrend
> 
>
> Enter a Short position
>
> Stop-Loss:- 1.5 * ATR
>
> Target:- 2 * ATR

### NOTE

- For both sides of entries, the limit will be placed at the close of the candle in which the signal was triggered
- The limit order has to be hit within the third candle from the triggered candle
