import os
import json
import time
import logging
import csv
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
import pandas as pd

import price_action
import price_action_strategy

# ============================================================
# CRYPTO AI AGENT V6.0
# WEEX SPOT + USDT FUTURES | CMC TOP-N / COINGECKO FALLBACK
# Multi-timeframe analysis only. NO live order execution.
# ============================================================

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
REPORT_DIR = os.path.join(ROOT, "reports")

SPOT_URL = "https://api-spot.weex.com"
FUTURES_URL = "https://api-contract.weex.com"
CMC_URL = "https://pro-api.coinmarketcap.com/public-api/v3/cryptocurrency/listings/latest"
COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/markets"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Crypto-AI-Agent/6.0"})
UNIVERSE_SOURCE = "unknown"

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("crypto-agent")


def load_config():
    if not os.path.exists(CONFIG_PATH):
        raise FileNotFoundError("config.json was not found next to main.py")

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    cfg.setdefault("universe", {})
    cfg["universe"].setdefault("mode", "top_cmc")
    cfg["universe"].setdefault("limit", 50)
    cfg["universe"].setdefault("symbols", [])
    cfg["universe"].setdefault("exclude_symbols", [])

    cfg.setdefault("markets", ["SPOT", "FUTURES"])
    cfg.setdefault("timeframes", ["5m", "15m", "1h", "4h"])
    cfg.setdefault("strategies", {})
    cfg.setdefault("risk", {})
    cfg.setdefault("scanner", {})

    cfg["scanner"].setdefault("candle_limit", 100)
    cfg["scanner"].setdefault("request_pause_seconds", 0.15)
    cfg["scanner"].setdefault("min_strategy_votes", 1)
    cfg["scanner"].setdefault("api_retries", 3)
    cfg["scanner"].setdefault("retry_base_seconds", 1.5)

    cfg["risk"].setdefault("capital_usdt", 250)
    cfg["risk"].setdefault("risk_per_trade_pct", 1.0)
    cfg["risk"].setdefault("atr_stop_multiplier", 1.5)
    cfg["risk"].setdefault("risk_reward_ratio", 2.0)
    cfg["risk"].setdefault("planning_max_leverage", 1.0)

    # Validate core configuration early.
    cfg["markets"] = [str(x).upper() for x in cfg["markets"]]
    invalid_markets = set(cfg["markets"]) - {"SPOT", "FUTURES"}
    if invalid_markets:
        raise ValueError(f"Unsupported markets in config: {sorted(invalid_markets)}")
    if not cfg["markets"]:
        raise ValueError("At least one market must be enabled")
    if not cfg["timeframes"]:
        raise ValueError("At least one timeframe must be enabled")
    if int(cfg["scanner"]["candle_limit"]) < 60:
        raise ValueError("scanner.candle_limit must be at least 60")

    return cfg


def request_json(url, params=None, headers=None, retries=3, timeout=25):
    """GET JSON with bounded retries for transient errors and rate limits."""
    last_error = None
    for attempt in range(max(1, int(retries))):
        try:
            response = SESSION.get(
                url, params=params, headers=headers, timeout=timeout
            )

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else 10 * (attempt + 1)
                except (TypeError, ValueError):
                    wait = 10 * (attempt + 1)
                last_error = RuntimeError(
                    f"HTTP 429 rate limit from {url}; retry after {wait:.0f}s"
                )
                if attempt < retries - 1:
                    log.warning(str(last_error))
                    time.sleep(min(wait, 45))
                    continue
                raise last_error

            if response.status_code in (500, 502, 503, 504):
                last_error = RuntimeError(f"Temporary HTTP {response.status_code} from {url}")
                if attempt < retries - 1:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_error

            response.raise_for_status()
            payload = response.json()

            # WEEX APIs commonly use code=00000 for success.
            if isinstance(payload, dict) and "code" in payload:
                code = str(payload.get("code"))
                if code not in ("00000", "0", "None"):
                    raise RuntimeError(
                        f"API returned code={code}: {payload.get('msg', payload)}"
                    )
            return payload

        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        except requests.HTTPError:
            raise
        except ValueError:
            # Invalid JSON should not be retried as if it were a rate limit.
            raise

    raise RuntimeError(f"Request failed: {last_error}")


def is_unsupported_market_symbol_error(exc):
    """WEEX may list a symbol in metadata while rejecting its candle history."""
    return (
        isinstance(exc, requests.HTTPError)
        and getattr(getattr(exc, "response", None), "status_code", None) == 400
    )


def get_weex_symbols(market, cfg):
    if market == "SPOT":
        url = f"{SPOT_URL}/api/v3/apiTradingSymbols"
    else:
        url = f"{FUTURES_URL}/capi/v3/market/apiTradingSymbols"

    payload = request_json(
        url,
        retries=int(cfg["scanner"]["api_retries"])
    )

    # Accommodate either a plain list or common data-wrapped responses.
    if isinstance(payload, dict):
        payload = payload.get("data", payload.get("symbols"))

    if not isinstance(payload, list):
        raise ValueError(f"Unexpected WEEX symbol response for {market}: {type(payload).__name__}")

    symbols = set()
    for item in payload:
        if isinstance(item, str):
            raw = item
        elif isinstance(item, dict):
            raw = item.get("symbol", "")
            status = str(item.get("status", "")).lower()
            if status and status not in ("online", "trading", "1", "true"):
                continue
        else:
            continue

        raw = str(raw).upper().replace("/", "").replace("-", "").strip()
        if raw.endswith("USDT"):
            symbols.add(raw)

    if not symbols:
        raise ValueError(f"WEEX returned zero USDT symbols for {market}")
    return symbols


def _clean_ranked_symbols(coins, limit):
    excluded = {
        "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "USDS",
        "USDD", "PYUSD", "USDP", "EURC", "USTC", "UST"
    }
    symbols = []
    for coin in coins:
        symbol = str(coin.get("symbol", "")).upper().strip()
        if symbol and symbol not in excluded and symbol not in symbols:
            symbols.append(symbol)
        if len(symbols) >= int(limit):
            break
    if not symbols:
        raise ValueError("Ranking provider returned no usable symbols")
    return symbols


def get_cmc_top_symbols(limit, cfg):
    payload = request_json(
        CMC_URL,
        params={"start": 1, "limit": int(limit), "convert": "USD"},
        retries=int(cfg["scanner"]["api_retries"])
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Unexpected CoinMarketCap listings response")
    return _clean_ranked_symbols(payload["data"], limit)


def get_coingecko_top_symbols(limit, cfg):
    limit = max(1, min(int(limit), 250))
    headers = {}
    api_key = os.getenv("COINGECKO_DEMO_API_KEY", "").strip()
    if api_key:
        headers["x-cg-demo-api-key"] = api_key

    payload = request_json(
        COINGECKO_URL,
        params={
            "vs_currency": "usd",
            "order": "market_cap_desc",
            "per_page": limit,
            "page": 1,
            "sparkline": "false"
        },
        headers=headers or None,
        retries=int(cfg["scanner"]["api_retries"])
    )
    if not isinstance(payload, list):
        raise ValueError("Unexpected CoinGecko markets response")
    return _clean_ranked_symbols(payload, limit)


def build_universe(cfg, available_by_market):
    global UNIVERSE_SOURCE
    universe_cfg = cfg["universe"]
    mode = str(universe_cfg.get("mode", "top_cmc")).lower()

    if mode == "custom":
        candidates = [
            str(s).upper().replace("/USDT", "").replace("-", "").replace("USDT", "").strip()
            for s in universe_cfg.get("symbols", [])
        ]
        UNIVERSE_SOURCE = "CUSTOM"
    elif mode in ("top_cmc", "top_market_cap", "top"):
        limit = int(universe_cfg.get("limit", 50))
        if not 1 <= limit <= 250:
            raise ValueError("universe.limit must be between 1 and 250")
        try:
            candidates = get_cmc_top_symbols(limit, cfg)
            UNIVERSE_SOURCE = "COINMARKETCAP"
            log.info("Universe source: CoinMarketCap")
        except Exception as cmc_error:
            log.warning(f"CoinMarketCap unavailable: {cmc_error}")
            log.info("Trying CoinGecko fallback...")
            try:
                candidates = get_coingecko_top_symbols(limit, cfg)
                UNIVERSE_SOURCE = "COINGECKO_FALLBACK"
                log.info("Universe source: CoinGecko fallback")
            except Exception as cg_error:
                raise RuntimeError(
                    "Both ranking providers failed. "
                    f"CMC: {cmc_error} | CoinGecko: {cg_error}"
                )
    else:
        raise ValueError(f"Unknown universe.mode: {mode}")

    excluded = {str(s).upper().strip() for s in universe_cfg.get("exclude_symbols", [])}
    candidates = list(dict.fromkeys(s for s in candidates if s and s not in excluded))

    matched = {}
    for market in cfg["markets"]:
        available = available_by_market.get(market, set())
        matched[market] = [symbol for symbol in candidates if f"{symbol}USDT" in available]

    return candidates, matched


def timeframe_ms(timeframe):
    units = {"m": 60_000, "h": 3_600_000, "d": 86_400_000}
    value = int(timeframe[:-1])
    unit = timeframe[-1]
    if value <= 0 or unit not in units:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    return value * units[unit]


def prepare_dataframe(rows):
    clean = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    if not clean:
        raise ValueError("No valid candle rows received")

    df = pd.DataFrame(clean)
    names = [
        "time", "open", "high", "low", "close", "volume",
        "close_time", "quote_volume", "trades",
        "taker_buy_base", "taker_buy_quote"
    ]
    df = df.iloc[:, :min(len(df.columns), len(names))]
    df.columns = names[:len(df.columns)]

    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    df["time"] = pd.to_datetime(
        pd.to_numeric(df["time"], errors="coerce"),
        unit="ms", utc=True, errors="coerce"
    )

    if "close_time" in df.columns:
        df["close_time"] = pd.to_numeric(df["close_time"], errors="coerce")

    df = df.dropna(subset=["time", "open", "high", "low", "close", "volume"])
    df = df.sort_values("time").drop_duplicates("time").reset_index(drop=True)

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if "close_time" in df.columns and df["close_time"].notna().any():
        df = df[df["close_time"].notna() & (df["close_time"] < now_ms)]
    else:
        # Conservative fallback: do not use the newest possibly-open candle.
        df = df.iloc[:-1]

    df = df.reset_index(drop=True)
    if len(df) < 60:
        raise ValueError(f"Not enough closed candles: {len(df)}")
    return df


def fetch_candles(market, symbol, timeframe, limit, cfg):
    pair = f"{symbol}USDT"
    retries = int(cfg["scanner"]["api_retries"])

    if market == "SPOT":
        url = f"{SPOT_URL}/api/v3/market/historyKlines"
        interval_ms = timeframe_ms(timeframe)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        current_open = (now_ms // interval_ms) * interval_ms
        start_ms = current_open - (limit * interval_ms)

        all_rows = []
        remaining = limit
        page_start = start_ms
        while remaining > 0:
            page_size = min(100, remaining)
            page_end = page_start + page_size * interval_ms - 1
            rows = request_json(
                url,
                params={
                    "symbol": pair,
                    "interval": timeframe,
                    "startTime": page_start,
                    "endTime": page_end,
                    "limit": page_size,
                    "priceType": "LAST"
                },
                retries=retries
            )
            if not isinstance(rows, list):
                raise ValueError(f"Unexpected spot candles for {pair} {timeframe}")
            all_rows.extend(rows)
            page_start += page_size * interval_ms
            remaining -= page_size
            time.sleep(0.05)
        return prepare_dataframe(all_rows)

    url = f"{FUTURES_URL}/capi/v3/market/klines"
    rows = request_json(
        url,
        params={"symbol": pair, "interval": timeframe, "limit": limit},
        retries=retries
    )
    if not isinstance(rows, list):
        raise ValueError(f"Unexpected futures candles for {pair} {timeframe}")
    return prepare_dataframe(rows)


def calculate_indicators(df):
    df = df.copy()
    close = df["close"]

    # Trend stack: fast/medium/long EMAs and SMAs.
    for span in (20, 50, 100, 200):
        df[f"EMA{span}"] = close.ewm(span=span, adjust=False).mean()
    for span in (20, 50, 100, 200):
        df[f"SMA{span}"] = close.rolling(span, min_periods=span).mean()

    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    avg_loss = loss.ewm(alpha=1/14, adjust=False, min_periods=14).mean()
    rs = avg_gain / avg_loss.replace(0, float("nan"))
    df["RSI"] = 100 - (100 / (1 + rs))
    df.loc[(avg_loss == 0) & (avg_gain > 0), "RSI"] = 100
    df.loc[(avg_loss == 0) & (avg_gain == 0), "RSI"] = 50

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_HIST"] = df["MACD"] - df["MACD_SIGNAL"]

    prev_close = close.shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    df["ATR"] = tr.rolling(14).mean()

    up_move = df["high"].diff()
    down_move = -df["low"].diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
    atr_for_adx = tr.rolling(14).mean().replace(0, float("nan"))
    plus_di = 100 * plus_dm.rolling(14).mean() / atr_for_adx
    minus_di = 100 * minus_dm.rolling(14).mean() / atr_for_adx
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, float("nan"))
    df["ADX"] = dx.rolling(14).mean()

    typical = (df["high"] + df["low"] + df["close"]) / 3
    vol_sum = df["volume"].rolling(20).sum()
    df["VWAP20"] = (typical * df["volume"]).rolling(20).sum() / vol_sum.replace(0, float("nan"))

    df["VOL_SMA20"] = df["volume"].rolling(20).mean()
    df["RELATIVE_VOLUME20"] = df["volume"] / df["VOL_SMA20"].replace(0, float("nan"))
    signed_volume = df["volume"] * close.diff().apply(lambda x: 1 if x > 0 else (-1 if x < 0 else 0))
    df["OBV"] = signed_volume.fillna(0).cumsum()
    df["OBV_EMA20"] = df["OBV"].ewm(span=20, adjust=False).mean()
    df["OBV_TREND"] = df["OBV"] - df["OBV_EMA20"]
    df["BB_MID"] = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    df["BB_UPPER"] = df["BB_MID"] + 2 * bb_std
    df["BB_LOWER"] = df["BB_MID"] - 2 * bb_std
    df["PREV_HIGH20"] = df["high"].shift(1).rolling(20).max()
    df["PREV_LOW20"] = df["low"].shift(1).rolling(20).min()
    return df




def indicator_snapshot(row):
    """JSON-safe, human-readable snapshot of complementary indicator context."""
    def value(key, digits=8):
        item = row.get(key)
        return round(float(item), digits) if pd.notna(item) else None

    close = value("close")
    ema20, ema50, ema200 = value("EMA20"), value("EMA50"), value("EMA200")
    sma50, sma200 = value("SMA50"), value("SMA200")
    if close is not None and ema20 is not None and ema50 is not None:
        trend = "bullish" if close > ema20 > ema50 else (
            "bearish" if close < ema20 < ema50 else "mixed"
        )
    else:
        trend = "unknown"
    macd_hist = value("MACD_HIST")
    obv_trend = value("OBV_TREND")
    return {
        # Legacy aliases remain for the report, Telegram and multi-timeframe consumers.
        "rsi": value("RSI", 2), "ema20": ema20, "ema50": ema50,
        "macd": value("MACD"), "macd_signal": value("MACD_SIGNAL"),
        "atr": value("ATR"), "adx": value("ADX", 2), "vwap20": value("VWAP20"),
        "rsi_14": value("RSI", 2),
        "ema_20": ema20, "ema_50": ema50, "ema_100": value("EMA100"),
        "ema_200": ema200,
        "sma_20": value("SMA20"), "sma_50": sma50,
        "sma_100": value("SMA100"), "sma_200": sma200,
        "trend_stack": trend,
        "price_vs_ema200": ("above" if close > ema200 else "below") if close is not None and ema200 is not None else "unavailable",
        "price_vs_sma200": ("above" if close > sma200 else "below") if close is not None and sma200 is not None else "unavailable",
        "macd": value("MACD"), "macd_signal": value("MACD_SIGNAL"),
        "macd_histogram": macd_hist,
        "macd_momentum": ("bullish" if macd_hist > 0 else "bearish" if macd_hist < 0 else "flat") if macd_hist is not None else "unavailable",
        "atr_14": value("ATR"), "adx_14": value("ADX", 2),
        "vwap_20": value("VWAP20"),
        "relative_volume_20": value("RELATIVE_VOLUME20", 2),
        "obv": value("OBV"), "obv_trend": ("rising" if obv_trend > 0 else "falling" if obv_trend < 0 else "flat") if obv_trend is not None else "unavailable",
    }


def indicator_confirmation(row, direction):
    """Directional context score only; intentionally does not alter entry decisions."""
    if direction not in ("LONG", "SHORT"):
        return {"score": 0, "out_of": 6, "label": "not_scored", "factors": []}
    sign = 1 if direction == "LONG" else -1
    factors = []
    close = float(row["close"])
    ema20, ema50, ema200 = row.get("EMA20"), row.get("EMA50"), row.get("EMA200")
    if all(pd.notna(x) for x in (ema20, ema50, ema200)):
        aligned = (close > float(ema20) > float(ema50) and close > float(ema200)) if sign > 0 else (
            close < float(ema20) < float(ema50) and close < float(ema200)
        )
        factors.append({"name": "ema_trend_stack", "aligned": bool(aligned)})
    hist = row.get("MACD_HIST")
    if pd.notna(hist):
        factors.append({"name": "macd_momentum", "aligned": float(hist) * sign > 0})
    rsi = row.get("RSI")
    if pd.notna(rsi):
        value = float(rsi)
        factors.append({"name": "rsi_momentum_zone", "aligned": (50 <= value <= 70) if sign > 0 else (30 <= value <= 50)})
    obv = row.get("OBV_TREND")
    if pd.notna(obv):
        factors.append({"name": "obv_flow", "aligned": float(obv) * sign > 0})
    adx = row.get("ADX")
    if pd.notna(adx):
        factors.append({"name": "adx_trend_strength", "aligned": float(adx) >= 20})
    relvol = row.get("RELATIVE_VOLUME20")
    if pd.notna(relvol):
        factors.append({"name": "relative_volume", "aligned": float(relvol) >= 1.2})
    score, total = sum(bool(x["aligned"]) for x in factors), len(factors)
    ratio = score / total if total else 0
    label = "supportive" if ratio >= 0.67 else ("mixed" if ratio >= 0.34 else "weak")
    return {"score": score, "out_of": total, "label": label, "factors": factors,
            "note": "Research metadata only; does not veto or create a trade signal."}

def strategy_vote(name, row, prev, settings):
    if not settings.get("enabled", True):
        return 0, "disabled"

    price = float(row["close"])
    rsi = float(row["RSI"])
    ema20 = float(row["EMA20"])
    ema50 = float(row["EMA50"])
    macd = float(row["MACD"])
    macd_signal = float(row["MACD_SIGNAL"])
    volume = float(row["volume"])
    vol_sma = float(row["VOL_SMA20"]) if pd.notna(row["VOL_SMA20"]) else 0

    if name == "ema_rsi_macd":
        if (
            price > ema20 > ema50
            and float(settings.get("long_rsi_min", 52)) <= rsi <= float(settings.get("long_rsi_max", 68))
            and macd > macd_signal
        ):
            return 1, "EMA trend + bounded RSI + MACD bullish"
        if (
            price < ema20 < ema50
            and float(settings.get("short_rsi_min", 32)) <= rsi <= float(settings.get("short_rsi_max", 48))
            and macd < macd_signal
        ):
            return -1, "EMA trend + bounded RSI + MACD bearish"
        return 0, "EMA/RSI/MACD conditions not aligned"

    if name == "breakout_volume":
        high, low = row["PREV_HIGH20"], row["PREV_LOW20"]
        multiplier = float(settings.get("volume_multiplier", 1.5))
        if pd.notna(high) and price > float(high) and vol_sma > 0 and volume >= vol_sma * multiplier:
            return 1, "20-candle upside breakout with volume"
        if pd.notna(low) and price < float(low) and vol_sma > 0 and volume >= vol_sma * multiplier:
            return -1, "20-candle downside breakdown with volume"
        return 0, "No confirmed volume breakout"

    if name == "bollinger_rsi":
        if price < float(row["BB_LOWER"]) and rsi <= float(settings.get("oversold_rsi", 30)):
            return 1, "Below lower Bollinger Band with oversold RSI"
        if price > float(row["BB_UPPER"]) and rsi >= float(settings.get("overbought_rsi", 70)):
            return -1, "Above upper Bollinger Band with overbought RSI"
        return 0, "No Bollinger/RSI reversal condition"

    if name == "vwap_momentum":
        vwap = row["VWAP20"]
        if pd.isna(vwap):
            return 0, "VWAP unavailable"
        if price > float(vwap) and price > ema20 and rsi > 50 and ema20 > float(prev["EMA20"]):
            return 1, "Price above VWAP with positive momentum"
        if price < float(vwap) and price < ema20 and rsi < 50 and ema20 < float(prev["EMA20"]):
            return -1, "Price below VWAP with negative momentum"
        return 0, "VWAP momentum conditions not aligned"

    return 0, f"Unknown strategy: {name}"


def build_trade_plan(direction, market, price, atr, cfg):
    risk_cfg = cfg["risk"]
    capital = float(risk_cfg.get("capital_usdt", 250))
    risk_pct = float(risk_cfg.get("risk_per_trade_pct", 1.0))
    atr_mult = float(risk_cfg.get("atr_stop_multiplier", 1.5))
    rr = float(risk_cfg.get("risk_reward_ratio", 2.0))
    max_leverage = float(risk_cfg.get("planning_max_leverage", 1.0))

    risk_amount = capital * risk_pct / 100
    empty = {
        "entry": None, "stop_loss": None, "take_profit": None,
        "risk_reward": None, "risk_amount_usdt": round(risk_amount, 2),
        "estimated_base_quantity": 0,
        "estimated_position_value_usdt": 0,
        "calculation_only": True
    }

    if direction == "WAIT" or (market == "SPOT" and direction == "SHORT"):
        return empty

    if capital <= 0 or not 0 < risk_pct <= 100 or atr_mult <= 0 or rr <= 0 or max_leverage <= 0:
        raise ValueError("Invalid risk configuration")
    stop_distance = atr * atr_mult
    if stop_distance <= 0 or price <= 0:
        raise ValueError("Invalid price or ATR for risk calculation")

    if direction == "LONG":
        stop = price - stop_distance
        target = price + stop_distance * rr
    else:
        stop = price + stop_distance
        target = price - stop_distance * rr

    if stop <= 0 or target <= 0:
        raise ValueError("Calculated stop/target is not positive")

    fee_rate = float(cfg.get("backtest", {}).get("fee_rate_pct", 0.06)) / 100.0
    slippage = float(cfg.get("backtest", {}).get("slippage_pct", 0.02)) / 100.0
    risk_per_unit = stop_distance + stop * slippage + fee_rate * (price + stop)
    risk_qty = risk_amount / risk_per_unit
    max_qty = (capital * max_leverage) / price
    qty = min(risk_qty, max_qty)
    estimated_all_in_risk = qty * risk_per_unit

    return {
        "entry": round(price, 10),
        "stop_loss": round(stop, 10),
        "take_profit": round(target, 10),
        "risk_reward": rr,
        "risk_amount_usdt": round(risk_amount, 2),
        "estimated_all_in_risk_usdt": round(estimated_all_in_risk, 6),
        "risk_estimate_includes_fees_and_slippage": True,
        "funding_cost_included_in_risk_estimate": False,
        "estimated_base_quantity": round(qty, 10),
        "estimated_position_value_usdt": round(qty * price, 2),
        "calculation_only": True,
        "exchange_filters_checked": False
    }


def classify_regime(row, routing):
    """ADX/ATR regime label from the latest closed candle."""
    if not routing.get("enabled", False):
        return "unclassified"
    close = float(row["close"])
    atr = float(row["ATR"])
    adx = float(row["ADX"]) if pd.notna(row.get("ADX")) else float("nan")
    if close <= 0 or atr <= 0 or pd.isna(adx):
        return "unknown"
    if atr / close * 100 >= float(routing.get("max_atr_pct", 2.5)):
        return "high_volatility"
    if adx >= float(routing.get("adx_trend_min", 25)):
        return "trending"
    if adx <= float(routing.get("adx_range_max", 18)):
        return "ranging"
    return "transitional"

def required_strategy_votes(cfg, enabled_vote_count):
    """Require configured consensus, but never demand more votes than routing enabled."""
    enabled = max(0, int(enabled_vote_count))
    configured = max(1, int(cfg.get("scanner", {}).get("min_strategy_votes", 1)))
    if cfg.get("profile", {}).get("id") == "regime_aware":
        return min(configured, enabled) if enabled else 1
    return configured


def analyze_one(market, symbol, timeframe, cfg, raw_data=None):
    raw = raw_data if raw_data is not None else fetch_candles(
        market, symbol, timeframe,
        int(cfg["scanner"]["candle_limit"]), cfg
    )
    df = calculate_indicators(raw)
    row, prev = df.iloc[-1], df.iloc[-2]
    price_action_report = price_action.analyze_price_action(
        df[["open", "high", "low", "close", "volume"]].to_dict("records"),
        cfg.get("price_action", {})
    )

    needed = [
        "close", "EMA20", "EMA50", "RSI", "MACD",
        "MACD_SIGNAL", "ATR", "ADX", "BB_UPPER", "BB_LOWER"
    ]
    if row[needed].isna().any():
        raise ValueError("Indicator values are incomplete")

    strategy_cfg = cfg["strategies"]
    regime = classify_regime(row, cfg.get("regime_routing", {}))
    if cfg.get("profile", {}).get("id") == "regime_aware":
        if regime in ("high_volatility", "unknown"):
            price, atr = float(row["close"]), float(row["ATR"])
            return {
                "exchange": "WEEX", "market": market, "symbol": f"{symbol}/USDT",
                "timeframe": timeframe, "market_regime": regime,
                "price": round(price, 10), "candle_open": round(float(row["open"]), 10),
                "candle_time": row["time"].isoformat(),
                "indicators": indicator_snapshot(row),
                "price_action": price_action_report,
                "indicator_confirmation": indicator_confirmation(row, "WAIT"),
                "strategy_votes": {"bullish": 0, "bearish": 0, "enabled": 0, "minimum_required": 0},
                "direction": "WAIT", "signal": "WAIT",
                "trade_plan": build_trade_plan("WAIT", market, price, atr, cfg),
                "strategy_details": [], "reason": f"Regime filter: {regime}; no entry",
                "note": "Analysis only. No live order is sent."
            }
        import copy
        strategy_cfg = copy.deepcopy(strategy_cfg)
        if regime == "ranging":
            strategy_cfg["ema_rsi_macd"]["enabled"] = False
            strategy_cfg["breakout_volume"]["enabled"] = False
            strategy_cfg["bollinger_rsi"]["enabled"] = True
        elif regime == "trending":
            strategy_cfg["ema_rsi_macd"]["enabled"] = True
            strategy_cfg["breakout_volume"]["enabled"] = True
            strategy_cfg["bollinger_rsi"]["enabled"] = False
        else:
            strategy_cfg["ema_rsi_macd"]["enabled"] = True
            strategy_cfg["breakout_volume"]["enabled"] = False
            strategy_cfg["bollinger_rsi"]["enabled"] = False

    votes, reasons = [], []
    for name, settings in strategy_cfg.items():
        if not settings.get("enabled", False):
            continue
        vote, reason = strategy_vote(name, row, prev, settings)
        votes.append(vote)
        reasons.append({"strategy": name, "vote": vote, "reason": reason})

    if not votes:
        raise ValueError("No strategies are enabled")

    bullish = sum(v > 0 for v in votes)
    bearish = sum(v < 0 for v in votes)
    min_votes = required_strategy_votes(cfg, len(votes))

    if bullish >= min_votes and bullish > bearish:
        direction = "LONG"
    elif bearish >= min_votes and bearish > bullish:
        direction = "SHORT"
    else:
        direction = "WAIT"

    if market == "SPOT" and direction == "SHORT":
        signal, plan_direction = "EXIT_BIAS", "WAIT"
    elif direction == "LONG":
        signal, plan_direction = "BUY", "LONG"
    elif direction == "SHORT":
        signal, plan_direction = "SHORT", "SHORT"
    else:
        signal, plan_direction = "WAIT", "WAIT"

    price, atr = float(row["close"]), float(row["ATR"])
    plan = build_trade_plan(plan_direction, market, price, atr, cfg)

    return {
        "exchange": "WEEX",
        "market": market,
        "symbol": f"{symbol}/USDT",
        "timeframe": timeframe,
        "market_regime": regime,
        "price": round(price, 10),
        "candle_open": round(float(row["open"]), 10),
        "candle_time": row["time"].isoformat(),
        "indicators": indicator_snapshot(row),
        "price_action": price_action_report,
        "indicator_confirmation": indicator_confirmation(row, direction),
        "strategy_votes": {
            "bullish": int(bullish), "bearish": int(bearish),
            "enabled": len(votes),
            "minimum_required": min_votes
        },
        "direction": direction,
        "signal": signal,
        "trade_plan": plan,
        "strategy_details": reasons,
        "note": "Analysis only. No live order is sent."
    }



def apply_multi_timeframe_filter(results, cfg):
    """Apply 1h/15m alignment plus optional 4h, VWAP and candle-quality vetoes."""
    by_key = {}
    for result in results:
        by_key.setdefault((result.get("profile", "default"), result["market"], result["symbol"]), {})[
            result["timeframe"]
        ] = result

    filters = cfg.get("entry_filters", {})
    block_if_4h_opposed = bool(filters.get("block_if_4h_opposed", False))
    require_vwap = bool(filters.get("require_vwap_alignment", False))
    require_candle = bool(filters.get("require_candle_confirmation", False))

    for frames in by_key.values():
        one_hour = frames.get("1h")
        fifteen = frames.get("15m")
        four_hour = frames.get("4h")

        # Higher timeframes provide context and never create entry signals.
        for context in (one_hour, four_hour):
            if context:
                context["context_only"] = True
                context["signal"] = "CONTEXT_ONLY"
                context["trade_plan"] = build_trade_plan(
                    "WAIT", context["market"], context["price"],
                    context["indicators"]["atr"], cfg
                )

        for tf in ("15m", "5m"):
            item = frames.get(tf)
            if not item or item.get("direction") == "WAIT":
                continue

            reasons = []
            required = [one_hour]
            if tf == "5m":
                required.append(fifteen)
            aligned = all(
                ref is not None
                and ref.get("direction") in ("LONG", "SHORT")
                and ref.get("direction") == item.get("direction")
                for ref in required
            )
            if not aligned:
                reasons.append("higher-timeframe direction mismatch")

            direction = item.get("direction")
            if (
                block_if_4h_opposed
                and four_hour is not None
                and four_hour.get("direction") in ("LONG", "SHORT")
                and four_hour.get("direction") != direction
            ):
                reasons.append("4h context opposes the entry direction")

            if require_vwap:
                vwap = item.get("indicators", {}).get("vwap20")
                price = float(item.get("price", 0))
                if vwap is None or (
                    direction == "LONG" and price <= float(vwap)
                ) or (
                    direction == "SHORT" and price >= float(vwap)
                ):
                    reasons.append("price is not aligned with rolling VWAP")

            if require_candle:
                candle_open = item.get("candle_open")
                price = float(item.get("price", 0))
                if candle_open is None or (
                    direction == "LONG" and price <= float(candle_open)
                ) or (
                    direction == "SHORT" and price >= float(candle_open)
                ):
                    reasons.append("15m/5m candle confirmation failed")

            if reasons:
                item["direction"] = "WAIT"
                item["signal"] = "WAIT"
                item["trade_plan"] = build_trade_plan(
                    "WAIT", item["market"], item["price"], item["indicators"]["atr"], cfg
                )
                item["filter_reason"] = "Entry blocked: " + "; ".join(reasons) + "."
            else:
                item["filter_reason"] = (
                    "Aligned with 1h trend and enabled 4h/VWAP/candle filters"
                )
    return results


def parse_news_published_at(entry):
    """Parse RSS/Atom publication time; return None when source omits a usable timestamp."""
    candidates = ["pubDate", "published", "updated",
        "{http://www.w3.org/2005/Atom}published", "{http://www.w3.org/2005/Atom}updated"]
    for tag in candidates:
        node = entry.find(tag)
        raw = (node.text or "").strip() if node is not None else ""
        if not raw:
            continue
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def apply_news_risk_filter(results, news_items, cfg, now=None):
    """Flag actionable signals near timestamped, high-impact headlines; never guess missing dates."""
    news_cfg = cfg.get("news", {})
    if not news_cfg.get("risk_filter_enabled", True):
        return results
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    window = max(0.0, float(news_cfg.get("risk_window_hours", 3)))
    keywords = [str(x).lower() for x in news_cfg.get("risk_keywords", [
        "fed", "fomc", "rate decision", "interest rate", "cpi", "inflation",
        "sec", "regulation", "lawsuit", "hack", "exploit", "security breach",
        "exchange outage", "liquidation", "bankruptcy", "depeg", "etf approval", "etf rejection"
    ])]
    recent_risk = []
    for item in news_items or []:
        published = item.get("published_at")
        if not published:
            continue
        try:
            stamp = datetime.fromisoformat(str(published).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            age_hours = (now - stamp.astimezone(timezone.utc)).total_seconds() / 3600
        except (TypeError, ValueError):
            continue
        title = str(item.get("title", ""))
        title_lower = title.lower()
        matched = [word for word in keywords if (
            word in title_lower if " " in word else re.search(r"\b" + re.escape(word) + r"\b", title_lower)
        )]
        if 0 <= age_hours <= window and matched:
            recent_risk.append({"title": title, "published_at": stamp.isoformat(), "matched_keywords": matched})
    for result in results:
        actionable = result.get("timeframe") in ("15m", "5m") and result.get("signal") in ("BUY", "SHORT")
        result["news_risk_flag"] = bool(actionable and recent_risk)
        result["news_risk_headlines"] = [x["title"] for x in recent_risk] if result["news_risk_flag"] else []
        if result["news_risk_flag"]:
            result["news_risk_reason"] = "Recent timestamped high-impact headline; manual review required"
    return results


def fetch_news(cfg):
    """Fetch optional RSS headlines; headlines are informational, not a trade trigger."""
    news_cfg = cfg.get("news", {})
    if not news_cfg.get("enabled", True):
        return []
    feeds = news_cfg.get("rss_feeds", [])
    items, seen = [], set()
    for feed_url in feeds[:8]:
        try:
            response = SESSION.get(feed_url, timeout=12)
            response.raise_for_status()
            root = ET.fromstring(response.content)
            entries = root.findall(".//item")
            if not entries:
                entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
            for entry in entries[:10]:
                title_node = entry.find("title")
                link_node = entry.find("link")
                title = (title_node.text or "").strip() if title_node is not None else ""
                link = ""
                if link_node is not None:
                    link = link_node.text or link_node.attrib.get("href", "")
                if title and title not in seen:
                    seen.add(title)
                    published = parse_news_published_at(entry)
                    items.append({"title": title, "link": link, "source": feed_url,
                        "published_at": published.isoformat() if published else None})
        except Exception as exc:
            log.warning(f"News feed unavailable ({feed_url}): {exc}")
    return items[:30]


def export_csv(results, report_dir, timestamp):
    path = os.path.join(
        report_dir, timestamp.strftime("weex_v6_signals_%Y%m%d_%H%M%S.csv")
    )
    columns = [
        "profile", "profile_label_fa", "signal_quality", "signal_quality_score",
        "market_regime", "adx", "news_risk_flag", "news_risk_reason",
        "exchange", "market", "symbol", "timeframe", "candle_time",
        "price", "direction", "signal", "rsi", "atr", "entry",
        "stop_loss", "take_profit", "risk_amount_usdt", "estimated_all_in_risk_usdt",
        "estimated_position_value_usdt", "filter_reason"
    ]
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for result in results:
            indicators = result.get("indicators", {})
            plan = result.get("trade_plan", {})
            row = dict(result)
            row.update({
                "rsi": indicators.get("rsi"),
                "atr": indicators.get("atr"),
                "adx": indicators.get("adx"),
                "entry": plan.get("entry"),
                "stop_loss": plan.get("stop_loss"),
                "take_profit": plan.get("take_profit"),
                "risk_amount_usdt": plan.get("risk_amount_usdt"),
                "estimated_all_in_risk_usdt": plan.get("estimated_all_in_risk_usdt"),
                "estimated_position_value_usdt": plan.get("estimated_position_value_usdt")
            })
            writer.writerow(row)
    return path


def select_telegram_alerts(results, cfg, now=None):
    """Select fresh, deduplicated paper alerts from one configured profile."""
    alert_cfg = cfg.get("telegram", {})
    selected_profile = str(alert_cfg.get("alert_profile", "regime_aware"))
    minimum_quality = str(alert_cfg.get("minimum_signal_quality", "MEDIUM")).upper()
    quality_rank = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}
    minimum_rank = quality_rank.get(minimum_quality, 2)
    max_alerts = max(1, int(alert_cfg.get("max_alerts_per_run", 10)))
    max_age_minutes = max(0.5, float(alert_cfg.get("max_signal_age_minutes", 5)))
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    candidates = []
    for item in results:
        timeframe = item.get("timeframe")
        if item.get("profile") != selected_profile:
            continue
        if timeframe not in ("15m", "5m"):
            continue
        if item.get("signal") not in ("BUY", "SHORT"):
            continue
        if item.get("news_risk_flag", False):
            continue
        if item.get("trade_plan", {}).get("entry") is None:
            continue
        if quality_rank.get(str(item.get("signal_quality", "LOW")).upper(), 0) < minimum_rank:
            continue

        # A stateless freshness window prevents the same closed candle being
        # re-alerted on each five-minute workflow run. Missing timestamps fail closed.
        try:
            candle_time = datetime.fromisoformat(
                str(item.get("candle_time", "")).replace("Z", "+00:00")
            )
            if candle_time.tzinfo is None:
                continue
            candle_close_ts = candle_time.timestamp() + timeframe_ms(timeframe) / 1000.0
            age_minutes = (now.timestamp() - candle_close_ts) / 60.0
            if age_minutes < 0 or age_minutes >= max_age_minutes:
                continue
        except (TypeError, ValueError, OverflowError):
            continue

        candidates.append(item)

    # Prefer 15m, then higher heuristic grades; 5m is only a fallback.
    candidates.sort(key=lambda item: (
        0 if item.get("timeframe") == "15m" else 1,
        -int(item.get("signal_quality_score", 0) or 0)
    ))
    selected = []
    seen = set()
    for item in candidates:
        key = (item.get("market"), item.get("symbol"), item.get("signal"))
        if key in seen:
            continue
        seen.add(key)
        selected.append(item)
        if len(selected) >= max_alerts:
            break
    return selected


def send_telegram_alerts(results, cfg):
    """Send deduplicated paper-only alerts from the configured profile."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"enabled": False, "sent": 0, "reason": "Telegram credentials not configured"}
    alert_cfg = cfg.get("telegram", {})
    candidates = select_telegram_alerts(results, cfg)
    sent = 0
    paper_only = bool(alert_cfg.get("paper_only", True))
    for item in candidates:
        plan = item["trade_plan"]
        prefix = (
            "PAPER ONLY — strategy has not passed out-of-sample profitability validation.\n"
            if paper_only else ""
        )
        message = (
            prefix
            + f"WEEX {item['market']} {item['symbol']} {item['timeframe']} "
            f"{item['signal']} | {item.get('profile_label_fa', item.get('profile'))} | اعتبار: {item.get('signal_quality', 'نامشخص')}\n"
            f"Entry: {plan['entry']}\nStop: {plan['stop_loss']}\nTarget: {plan['take_profit']}\n"
            f"Risk incl. est. fees/slippage: {plan.get('estimated_all_in_risk_usdt', plan['risk_amount_usdt'])} USDT\n"
            f"Regime: {item.get('market_regime', 'نامشخص')}\n"
            "Analysis only — no order was placed."
        )
        try:
            response = SESSION.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": message},
                timeout=15
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("ok"):
                sent += 1
            else:
                log.warning(f"Telegram rejected alert: {payload}")
        except Exception as exc:
            log.warning(f"Telegram alert failed: {exc}")
    return {
        "enabled": True, "sent": sent, "selected": len(candidates),
        "profile": alert_cfg.get("alert_profile", "regime_aware"),
        "paper_only": paper_only
    }



def strategy_profiles(base_cfg):
    """Four profiles; regime-aware routing is evaluated alongside fixed profiles."""
    import copy
    profiles = []
    for name, label in (("strict", "محافظه‌کارانه"), ("balanced", "متعادل"), ("opportunity", "فرصت‌محور"), ("regime_aware", "هوشمندِ وضعیت بازار")):
        cfg = copy.deepcopy(base_cfg)
        cfg["profile"] = {"id": name, "label_fa": label}
        if name == "strict":
            cfg["scanner"]["min_strategy_votes"] = 2
            cfg["entry_filters"] = {"require_vwap_alignment": True, "require_candle_confirmation": True, "block_if_4h_opposed": True}
        else:
            cfg["scanner"]["min_strategy_votes"] = 1
            cfg["entry_filters"] = {"require_vwap_alignment": False, "require_candle_confirmation": False, "block_if_4h_opposed": False}
        if name == "opportunity":
            cfg["strategies"]["ema_rsi_macd"].update({"long_rsi_min": 48, "long_rsi_max": 72, "short_rsi_min": 28, "short_rsi_max": 52})
            cfg["strategies"]["breakout_volume"]["volume_multiplier"] = 1.2
        if name == "regime_aware":
            # Require two votes when two regime-appropriate strategies are active.
            # Ranging/transitional routing may activate one strategy; it can signal,
            # but signal-quality grading caps single-strategy setups below HIGH.
            cfg["scanner"]["min_strategy_votes"] = 2
            cfg["regime_routing"] = {"enabled": True, "adx_range_max": 18, "adx_trend_min": 25, "max_atr_pct": 2.5}
            cfg["entry_filters"] = {"require_vwap_alignment": True, "require_candle_confirmation": True, "block_if_4h_opposed": True}
        profiles.append((name, cfg))
    return profiles


def label_signal_quality(results):
    """Heuristic confluence grade, not a statistically calibrated win probability."""
    grouped = {}
    for item in results:
        grouped.setdefault((item.get("profile"), item["market"], item["symbol"]), {})[item["timeframe"]] = item
    for frames in grouped.values():
        for tf in ("15m", "5m"):
            item = frames.get(tf)
            if not item:
                continue
            votes = item.get("strategy_votes", {})
            enabled = max(1, int(votes.get("enabled", 2)))
            agreeing = max(int(votes.get("bullish", 0)), int(votes.get("bearish", 0)))
            # Neutral strategies count too: one vote out of two is not full consensus.
            score = int(40 * min(agreeing, enabled) / enabled)
            one_hour = frames.get("1h")
            if one_hour and one_hour.get("direction") == item.get("direction") and item.get("direction") in ("LONG", "SHORT"):
                score += 20
            four_hour = frames.get("4h")
            if four_hour and four_hour.get("direction") == item.get("direction") and item.get("direction") in ("LONG", "SHORT"):
                score += 10
            vwap, price = item.get("indicators", {}).get("vwap20"), item.get("price")
            if vwap is not None and price is not None and ((item.get("direction") == "LONG" and price > vwap) or (item.get("direction") == "SHORT" and price < vwap)):
                score += 10
            candle_open = item.get("candle_open")
            if candle_open is not None and ((item.get("direction") == "LONG" and price > candle_open) or (item.get("direction") == "SHORT" and price < candle_open)):
                score += 10
            score = min(100, score)
            # A single active strategy cannot earn a HIGH grade, regardless of secondary confirmations.
            if enabled < 2:
                score = min(score, 74)
            item["signal_quality_score"] = score
            item["signal_quality"] = "HIGH" if score >= 75 else "MEDIUM" if score >= 55 else "LOW"
            item["signal_quality_note"] = "Confluence heuristic; neutral strategies count against consensus. Not a win probability."
    return results


def main():
    cfg = load_config()
    os.makedirs(REPORT_DIR, exist_ok=True)

    print("=" * 68)
    print("CRYPTO AI AGENT V6 | WEEX SPOT + USDT FUTURES")
    print("=" * 68)
    print("Universe:", cfg["universe"].get("mode", "top_cmc"))
    print("Timeframes:", ", ".join(cfg["timeframes"]))
    print("Markets:", ", ".join(cfg["markets"]))
    print("Enabled strategies:", ", ".join(
        k for k, v in cfg["strategies"].items() if v.get("enabled", False)
    ))

    available, errors, results = {}, [], []
    skipped_symbols = []

    for market in cfg["markets"]:
        try:
            available[market] = get_weex_symbols(market, cfg)
            print(f"{market}: {len(available[market])} WEEX USDT symbols")
        except Exception as exc:
            available[market] = set()
            errors.append(f"{market} symbol list: {exc}")
            print(f"ERROR loading {market} symbols: {exc}")

    if not any(available.values()):
        raise SystemExit("Could not retrieve any WEEX symbols. No scan performed.")

    try:
        candidates, matched = build_universe(cfg, available)
    except Exception as exc:
        raise SystemExit(f"Could not build scan universe: {exc}")

    print("Universe source:", UNIVERSE_SOURCE)
    print(f"Candidate assets: {len(candidates)}")
    for market in cfg["markets"]:
        print(f"{market} matched assets: {len(matched.get(market, []))}")

    pause = max(0.0, float(cfg["scanner"].get("request_pause_seconds", 0.15)))
    profiles = strategy_profiles(cfg)
    for market in cfg["markets"]:
        for symbol in matched.get(market, []):
            raw_by_tf = {}
            symbol_unavailable = False
            for timeframe in cfg["timeframes"]:
                try:
                    raw_by_tf[timeframe] = fetch_candles(market, symbol, timeframe, int(cfg["scanner"]["candle_limit"]), cfg)
                except requests.HTTPError as exc:
                    if is_unsupported_market_symbol_error(exc):
                        skipped_symbols.append({
                            "market": market,
                            "symbol": symbol,
                            "reason": "WEEX rejected candle-history request with HTTP 400; symbol is listed in market metadata but not queryable for this scan."
                        })
                        log.warning(f"Skipping unsupported {market} symbol {symbol}: WEEX candle endpoint returned HTTP 400.")
                        symbol_unavailable = True
                        break
                    errors.append(f"{market} {symbol} {timeframe}: {exc}")
                except Exception as exc:
                    errors.append(f"{market} {symbol} {timeframe}: {exc}")
                time.sleep(pause)
            if symbol_unavailable:
                continue
            try:
                price_action_setup = price_action_strategy.evaluate_price_action_setup(
                    raw_by_tf.get("15m", []),
                    raw_by_tf.get("1h", []),
                    raw_by_tf.get("5m", []),
                    raw_by_tf.get("4h", []),
                    cfg.get("price_action_strategy", {})
                )
            except Exception as exc:
                price_action_setup = {
                    "ready": False, "direction": "WAIT",
                    "reason": f"price_action_engine_error: {exc}"
                }
            for profile_name, profile_cfg in profiles:
                for timeframe, raw_data in raw_by_tf.items():
                    try:
                        result = analyze_one(market, symbol, timeframe, profile_cfg, raw_data=raw_data)
                        result["profile"] = profile_name
                        result["profile_label_fa"] = profile_cfg["profile"]["label_fa"]
                        if timeframe == "15m":
                            result["price_action_setup"] = price_action_setup
                        results.append(result)
                    except Exception as exc:
                        errors.append(f"{market} {symbol} {timeframe} [{profile_name}]: {exc}")
    for profile_name, profile_cfg in profiles:
        apply_multi_timeframe_filter([r for r in results if r.get("profile") == profile_name], profile_cfg)
    results = label_signal_quality(results)
    news_items = fetch_news(cfg)
    results = apply_news_risk_filter(results, news_items, cfg)
    telegram_status = send_telegram_alerts(results, cfg)

    timestamp = datetime.now(timezone.utc)
    csv_path = export_csv(results, REPORT_DIR, timestamp)

    # Only 15m/5m signals are actionable entries. 1h and 4h are context.
    entry_results = [
        item for item in results
        if item.get("timeframe") in ("15m", "5m")
    ]
    buy_count = sum(item.get("signal") == "BUY" for item in entry_results)
    short_count = sum(item.get("signal") == "SHORT" for item in entry_results)
    wait_count = sum(item.get("signal") in ("WAIT", "EXIT_BIAS") for item in entry_results)
    profile_summary = {
        name: {
            "buy": sum(x.get("profile") == name and x.get("signal") == "BUY" for x in entry_results),
            "short": sum(x.get("profile") == name and x.get("signal") == "SHORT" for x in entry_results),
        }
        for name in ("strict", "balanced", "opportunity", "regime_aware")
    }
    context_count = sum(
        item.get("timeframe") in ("1h", "4h")
        for item in results
    )

    report = {
        "version": "6.1",
        "signal_profiles": ["strict", "balanced", "opportunity", "regime_aware"],
        "signal_quality_is_probability": False,
        "exchange": "WEEX",
        "generated_at": timestamp.isoformat(),
        "universe_mode": cfg["universe"].get("mode", "top_cmc"),
        "universe_source": UNIVERSE_SOURCE,
        "candidate_assets": candidates,
        "matched_assets": matched,
        "markets": cfg["markets"],
        "timeframes": cfg["timeframes"],
        "successful_analyses": len(results),
        "failed_analyses": len(errors),
        "skipped_unsupported_symbols": skipped_symbols,
        "results": results,
        "news_risk_summary": {
            "enabled": bool(cfg.get("news", {}).get("risk_filter_enabled", True)),
            "window_hours": float(cfg.get("news", {}).get("risk_window_hours", 3)),
            "signals_flagged": sum(1 for x in results if x.get("news_risk_flag")),
            "note": "Only timestamped headlines inside the configured window can flag alerts; missing timestamps never trigger a block."
        },
        "news": news_items,
        "signal_summary": {
            "actionable_timeframes": ["15m", "5m"],
            "buy_entries": buy_count,
            "short_entries": short_count,
            "wait_or_exit_bias": wait_count,
            "by_profile": profile_summary,
            "context_only_analyses": context_count
        },
        "news_headlines": news_items,
        "telegram": telegram_status,
        "csv_report": csv_path,
        "errors": errors,
        "safety": {
            "live_trading_enabled": False,
            "orders_placed": 0,
            "message": "Analysis and estimated risk plans only. No live orders are sent."
        }
    }

    filename = timestamp.strftime("weex_v6_market_%Y%m%d_%H%M%S.json")
    report_path = os.path.join(REPORT_DIR, filename)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    print("\n" + "=" * 68)
    print("V6 SCAN COMPLETED")
    print(f"Universe source: {UNIVERSE_SOURCE}")
    print(f"Successful analyses: {len(results)}")
    print(f"Failed analyses: {len(errors)}")
    print(f"Skipped unsupported symbols: {len(skipped_symbols)}")
    print(f"Actionable BUY entries (15m/5m): {buy_count}")
    print(f"Actionable SHORT entries (15m/5m): {short_count}")
    print(f"WAIT / EXIT_BIAS entries (15m/5m): {wait_count}")
    print(f"Context-only analyses (1h/4h): {context_count}")
    print(f"JSON report: {report_path}")
    print(f"CSV report: {csv_path}")
    print(f"News headlines: {len(news_items)}")
    print(f"Telegram alerts sent: {telegram_status.get('sent', 0)}")
    print("No real orders were placed.")
    print("=" * 68)

    if not results:
        raise SystemExit("No valid WEEX market analyses were produced.")
    if errors:
        log.warning(f"Completed with {len(errors)} analysis/API errors. Check report.")


if __name__ == "__main__":
    main()
