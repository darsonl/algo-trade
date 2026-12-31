import discord

_SIGNAL_COLORS = {
    "BUY": discord.Color.green(),
    "HOLD": discord.Color.yellow(),
    "SKIP": discord.Color.red(),
    "SELL": discord.Color.red(),
}


def build_recommendation_embed(
    ticker: str,
    signal: str,
    reasoning: str,
    price: float,
    dividend_yield: float | None,
    forward_pe: float | None,
    confidence: str | None = None,
    earnings_date: str | None = None,   # NEW — Phase 16 SIG-05
    scan_time: str | None = None,       # NEW — Phase 17 RISK-04
    peg_ratio: float | None = None,
    analyst_verdict: str | None = None,
) -> discord.Embed:
    """Build a Discord embed for a BUY/HOLD/SKIP recommendation with price and fundamental fields.

    `analyst_verdict` is the analyst's own BUY/HOLD/SKIP ("none" if it could not
    answer). A stock is posted whatever it says, so a verdict that is not BUY
    changes the colour and is spelled out: the reasoning below the title is then
    an argument AGAINST the post.
    """
    if signal not in _SIGNAL_COLORS:
        raise ValueError(f"Invalid signal '{signal}': must be BUY, HOLD, or SKIP")

    embed = discord.Embed(
        title=f"{ticker} — {signal}",
        description=reasoning,
        color=_SIGNAL_COLORS.get(analyst_verdict or signal, discord.Color.light_grey()),
    )
    if analyst_verdict is not None:
        embed.add_field(
            name="Analyst",
            value={"BUY": "BUY", "none": "No verdict"}.get(
                analyst_verdict, f"⚠️ {analyst_verdict} (does not agree)"),
            inline=True,
        )
    price_value = f"${price:.2f}"
    if scan_time is not None:
        price_value += f"\nas of {scan_time}"
    embed.add_field(name="Price", value=price_value, inline=True)
    embed.add_field(
        name="Dividend Yield",
        value=f"{dividend_yield:.2%}" if dividend_yield is not None else "N/A",
        inline=True,
    )
    # Forward P/E is what the fundamental gate judged; PEG is context only.
    embed.add_field(
        name="Fwd P/E",
        value=f"{forward_pe:.1f}" if forward_pe is not None else "N/A",
        inline=True,
    )
    embed.add_field(
        name="PEG",
        value=f"{peg_ratio:.2f}" if peg_ratio is not None else "N/A",
        inline=True,
    )
    if confidence is not None:
        embed.add_field(name="Confidence", value=confidence.capitalize(), inline=True)
    if earnings_date is not None:
        embed.add_field(name="Next Earnings", value=earnings_date, inline=True)
    return embed


def build_etf_recommendation_embed(
    ticker: str,
    signal: str,
    reasoning: str,
    price: float | None,
    rsi: float | None,
    ma50: float | None,
    expense_ratio: float | None,
    etf_max_expense_ratio: float | None = None,
    confidence: str | None = None,
) -> discord.Embed:
    """Build a Discord embed for an ETF BUY/HOLD/SKIP recommendation with technical and expense ratio fields (per ETF-04), with optional expense ratio flag per Phase 12 D-06/D-07."""
    if signal not in _SIGNAL_COLORS:
        raise ValueError(f"Invalid signal '{signal}': must be BUY, HOLD, or SKIP")

    embed = discord.Embed(
        title=f"{ticker} — {signal} [ETF]",
        description=reasoning,
        color=_SIGNAL_COLORS[signal],
    )
    embed.add_field(
        name="Price",
        value=f"${price:.2f}" if price is not None else "N/A",
        inline=True,
    )
    embed.add_field(
        name="RSI",
        value=f"{rsi:.1f}" if rsi is not None else "N/A",
        inline=True,
    )
    if price is not None and ma50 is not None:
        trend = "Above MA50" if price >= ma50 else "Below MA50"
    else:
        trend = "N/A"
    embed.add_field(name="MA50 Trend", value=trend, inline=True)
    if expense_ratio is None:
        expense_value = "N/A"
    elif etf_max_expense_ratio is not None and expense_ratio > etf_max_expense_ratio:
        expense_value = f"⚠️ {expense_ratio:.4f} (High)"
    else:
        expense_value = f"{expense_ratio:.4f}"
    embed.add_field(name="Expense Ratio", value=expense_value, inline=True)
    if confidence is not None:
        embed.add_field(name="Confidence", value=confidence.capitalize(), inline=True)
    return embed


def build_sell_embed(
    ticker: str,
    reasoning: str,
    entry_price: float,
    current_price: float,
    pnl_pct: float,
    shares: float,
    rsi: float,
    confidence: str | None = None,
) -> discord.Embed:
    """Build a Discord embed for a SELL recommendation with position P&L context."""
    embed = discord.Embed(
        title=f"{ticker} — SELL",
        description=reasoning,
        color=discord.Color.red(),
    )
    embed.add_field(name="Entry Price", value=f"${entry_price:.2f}", inline=True)
    embed.add_field(name="Current Price", value=f"${current_price:.2f}", inline=True)
    embed.add_field(name="P&L", value=f"{pnl_pct:+.1%}", inline=True)
    embed.add_field(name="Shares", value=f"{shares}", inline=True)
    embed.add_field(name="RSI", value=f"{rsi:.1f}", inline=True)
    if confidence is not None:
        embed.add_field(name="Confidence", value=confidence.capitalize(), inline=True)
    return embed


def build_stop_embed(
    ticker: str,
    result,
    current_price: float | None,
    entry_price: float,
    shares: int,
) -> discord.Embed:
    """Build the trailing-stop alert. `result` is a due `StopResult`.

    The title does not say "loss": a stop can also sell at a gain.
    """
    price = current_price or result.last_close
    gain = (price - entry_price) * shares
    embed = discord.Embed(
        title=f"{ticker} — Trailing stop reached",
        description=result.reason,
        color=discord.Color.red(),
    )
    fields = (
        ("Last close", f"${result.last_close:.2f} ({result.last_date})"),
        ("Highest close", f"${result.highest_close:.2f} ({result.highest_date})"),
        ("Stop price", f"${result.stop_price:.2f}"),
        ("Current price",
         f"${current_price:.2f}" if current_price else "Could not be read"),
        ("Purchase price", f"${entry_price:.2f}"),
        ("Gain or loss" if current_price else "Gain or loss at last close",
         f"{(price - entry_price) / entry_price:+.1%} ({'-' if gain < 0 else '+'}${abs(gain):,.2f})"),
        ("Shares to sell", f"{shares}"),
    )
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=True)
    embed.set_footer(text="The buttons work only while the bot is running. "
                          "This alert expires after 24 hours.")
    return embed


def build_positions_embed(summaries: list[dict]) -> discord.Embed:
    """Build a Discord embed showing open positions with P&L.

    Each position gets an inline field with ticker, shares, avg cost, current price, and P&L%.
    Shows 'No open positions.' if summaries is empty. Truncates at 25 fields (Discord limit).
    Footer aggregates total unrealized P&L when pnl_usd values are available (PORT-01).
    """
    embed = discord.Embed(title="Open Positions", color=discord.Color.blurple())
    for s in summaries[:25]:
        pnl_str = f"{s['pnl_pct']:.1%}" if s['pnl_pct'] is not None else "N/A"
        price_str = f"${s['current_price']:.2f}" if s['current_price'] is not None else "N/A"
        embed.add_field(
            name=s["ticker"],
            value=(
                f"Shares: {s['shares']}\n"
                f"Avg Cost: ${s['avg_cost_usd']:.2f}\n"
                f"Current: {price_str}\n"
                f"P&L: {pnl_str}"
            ),
            inline=True,
        )
    if not summaries:
        embed.description = "No open positions."
    else:
        # Footer: aggregate P&L from positions that have pnl_usd
        valid = [s for s in summaries if s.get("pnl_usd") is not None]
        if valid:
            total_pnl_usd = sum(s["pnl_usd"] for s in valid)
            total_cost = sum(s["avg_cost_usd"] * s["shares"] for s in valid)
            agg_pct = total_pnl_usd / total_cost if total_cost else 0.0
            sign = "+" if total_pnl_usd >= 0 else ""
            footer_text = f"Total unrealized: {sign}${total_pnl_usd:.2f} ({agg_pct:+.1%})"
            if len(valid) < len(summaries):
                footer_text += " (partial)"
            embed.set_footer(text=footer_text)
        # If no valid positions, omit footer entirely
    return embed


def build_history_embed(trades: list[dict]) -> discord.Embed:
    """Build 'Trade History' embed — monospaced code-block table of last N closed trades.

    Caller MUST pass a non-empty list; empty-state is handled at the command layer.
    Columns per D-02: Ticker  Entry     Exit      P&L%     Date (ISO YYYY-MM-DD per D-03).
    P&L% prefixed with '+' for gains, '-' for losses (embedded sign format).
    """
    header = "Ticker  Entry     Exit      P&L%     Date"
    lines = [header]
    for t in trades:
        ticker = t["ticker"]
        entry = t["cost_basis"]
        exit_price = t["price"]
        pnl_pct = (exit_price - entry) / entry * 100.0 if entry != 0 else 0.0
        sign = "+" if pnl_pct >= 0 else "-"
        pnl_str = f"{sign}{abs(pnl_pct):.1f}%"
        # ISO date only — strip time portion if executed_at is 'YYYY-MM-DDTHH:MM:SS'
        date_iso = str(t["executed_at"])[:10]
        lines.append(
            f"{ticker:<7} {entry:>8.2f}  {exit_price:>8.2f}  {pnl_str:>8}  {date_iso}"
        )
    table = "\n".join(lines)
    embed = discord.Embed(title="Trade History", color=discord.Color.blurple())
    embed.description = f"```\n{table}\n```"
    return embed


def build_stats_embed(stats: dict) -> discord.Embed:
    """Build a Trade Statistics embed from get_trade_stats() result dict (PORT-02).

    Args:
        stats: dict with keys total, wins, losses, win_rate, avg_gain_pct, avg_loss_pct
    """
    embed = discord.Embed(title="Trade Statistics", color=discord.Color.blurple())
    embed.description = (
        f"Closed Trades: {stats['total']}   "
        f"Wins: {stats['wins']}   "
        f"Losses: {stats['losses']}"
    )
    embed.add_field(name="Win Rate", value=f"{stats['win_rate']:.1%}", inline=True)
    gain_pct = stats["avg_gain_pct"]
    loss_pct = stats["avg_loss_pct"]
    embed.add_field(
        name="Avg Gain",
        value=f"+{gain_pct:.1%}" if gain_pct is not None else "N/A",
        inline=True,
    )
    embed.add_field(
        name="Avg Loss",
        value=f"{loss_pct:.1%}" if loss_pct is not None else "N/A",  # loss_pct is always <= 0
        inline=True,
    )
    return embed


_TREND_STYLE = {
    "calm": ("🟢", discord.Color.green()),
    "watch": ("🟡", discord.Color.gold()),
    "warning": ("🔴", discord.Color.red()),
    "unknown": ("⚪", discord.Color.light_grey()),
}


def build_market_trend_embed(readings) -> discord.Embed:
    """Build the /market_trend embed: one field per gauge, colored by the worst status."""
    from screener.market_trend import worst_status

    embed = discord.Embed(title="Market Trend", color=_TREND_STYLE[worst_status(readings)][1])
    embed.description = "🟢 calm · 🟡 watch · 🔴 warning · ⚪ unavailable"
    for r in readings:
        value = f"**{r.value}**\n{r.detail}"
        if r.as_of is not None:
            value += f"\n_as of {r.as_of.isoformat()}_"
        embed.add_field(name=f"{_TREND_STYLE[r.status][0]} {r.name}", value=value[:1024], inline=False)
    embed.set_footer(text="Yields and fed funds target: FRED (about 1 business day behind) · Indices: Yahoo Finance")
    return embed
