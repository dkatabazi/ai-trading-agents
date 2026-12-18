"""Deterministic, explainable market assessments from validated candles."""

from decimal import Decimal


def assess(candles):
    """Calculate descriptive indicators; unavailable inputs stay unavailable."""
    if not candles:
        return {"status": "unavailable", "reason": "No validated candles were returned."}
    closes = [c.close for c in candles]
    highs = [c.high for c in candles]
    lows = [c.low for c in candles]
    latest = candles[-1]
    count = len(candles)
    change = latest.close - candles[0].close
    momentum = (change / candles[0].close * 100) if candles[0].close else None
    ranges = [c.high - c.low for c in candles[-14:]]
    atr = sum(ranges, Decimal(0)) / len(ranges) if ranges else None
    volatility = (atr / latest.close * 100) if atr is not None and latest.close else None
    support = min(lows[-20:]) if count >= 5 else None
    resistance = max(highs[-20:]) if count >= 5 else None
    trend = "unavailable"
    trend_strength = None
    if count >= 5 and closes[0]:
        trend_strength = abs(change / closes[0] * 100)
        trend = "bullish" if change > 0 else "bearish" if change < 0 else "neutral"
    structure = "unavailable"
    structure_evidence = "At least five candles are required."
    if count >= 5:
        first = candles[max(0, count - 5)]
        structure = "higher highs and higher lows" if latest.high > first.high and latest.low > first.low else "lower highs and lower lows" if latest.high < first.high and latest.low < first.low else "range or mixed swings"
        structure_evidence = "Compared latest candle high/low with the candle five observations earlier."
    breakout = {"status": "unavailable", "direction": None, "evidence": "At least 6 candles required."}
    trap = {"status": "unavailable", "evidence": "At least 6 candles required."}
    if count >= 6:
        prior_high, prior_low = max(highs[-21:-1]), min(lows[-21:-1])
        up = latest.close > prior_high
        down = latest.close < prior_low
        breakout = {"status": "potential" if up or down else "not_detected", "direction": "bullish" if up else "bearish" if down else None, "evidence": f"Latest close {latest.close} versus preceding range {prior_low}–{prior_high}."}
        pierced_up = latest.high > prior_high and latest.close <= prior_high
        pierced_down = latest.low < prior_low and latest.close >= prior_low
        trap = {"status": "potential" if pierced_up or pierced_down else "not_detected", "evidence": "Latest candle breached a preceding boundary but closed back inside." if pierced_up or pierced_down else "No wick breach and close back inside the preceding range."}
    components = []
    if trend != "unavailable": components.append(1 if trend == "bullish" else -1 if trend == "bearish" else 0)
    if momentum is not None: components.append(1 if momentum > 0 else -1 if momentum < 0 else 0)
    if breakout["direction"]: components.append(1 if breakout["direction"] == "bullish" else -1)
    score = sum(components) / len(components) if components else None
    outlook = "unavailable" if score is None else "bullish" if score > 0.2 else "bearish" if score < -0.2 else "neutral"
    confidence = round(abs(score) * 100, 1) if score is not None else None
    evidence = [f"Trend: {trend}; net close change {change}.", f"Momentum: {momentum}% from first to latest close." if momentum is not None else "Momentum unavailable: zero starting close.", f"Breakout: {breakout['status']} — {breakout['evidence']}"]
    return {
        "status": "available", "price": str(latest.close), "previous_close": str(candles[-2].close) if count > 1 else None,
        "price_change": str(latest.close - candles[-2].close) if count > 1 else None,
        "price_change_percent": str((latest.close - candles[-2].close) / candles[-2].close * 100) if count > 1 and candles[-2].close else None,
        "trend": {"direction": trend, "strength_percent": str(trend_strength) if trend_strength is not None else None, "evidence": f"Net close change across {count} candles: {change}."},
        "support": str(support) if support is not None else None, "resistance": str(resistance) if resistance is not None else None,
        "volatility": {"atr": str(atr) if atr is not None else None, "percent": str(volatility) if volatility is not None else None, "method": "Mean high-low range of latest 14 candles."},
        "momentum": {"percent": str(momentum) if momentum is not None else None, "method": "First-to-latest close percentage change."},
        "market_structure": {"assessment": structure, "evidence": structure_evidence}, "breakout": breakout, "trap": trap,
        "risk": {"level": "elevated" if trap["status"] == "potential" else "moderate" if volatility is not None and volatility >= 1 else "lower" if volatility is not None else "unavailable", "evidence": "Potential false breakout detected." if trap["status"] == "potential" else f"ATR/price volatility: {volatility}%" if volatility is not None else "Insufficient candles to estimate volatility."},
        "outlook": outlook, "confidence_percent": confidence, "confidence_method": "Absolute mean directional agreement across available trend, momentum and breakout components; not a probability.", "evidence": evidence,
    }
