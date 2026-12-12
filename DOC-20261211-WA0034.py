import os
import sys
import json
import time
import ccxt
import requests
import pandas as pd
import numpy as np
from datetime import datetime, timezone

# ==========================================
# CONFIGURATION & SECRETS (OKX)
# ==========================================
API_KEY = os.getenv("OKX_API_KEY")
API_SECRET = os.getenv("OKX_SECRET")
API_PASSWORD = os.getenv("OKX_PASSWORD")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

SANDBOX = os.getenv("OKX_SANDBOX", "true").lower() == "true"

SYMBOL = "SOL/USDT:USDT"
TIMEFRAME = "4h"
LEVERAGE = 3
JOURNAL_FILE = "trade_journal.json"
STATE_FILE = "bot_state.json"

# --- Strategy parameters (unchanged from the original) ---
DON_LEN = 20
ADX_MIN = 20
VOL_MULT = 1.5
INIT_SL_ATR = 2.0
TRAIL_ATR = 3.0

# --- Data ---
HISTORY_BARS = 800   # EMA200 needs hundreds of bars to converge
MIN_BARS = 500       # refuse to trade on less history than this

# --- Sizing ---
MARGIN_USD = 1.0
# If the exchange minimum order needs more margin than MARGIN_USD:
#   False -> skip the trade and tell me (safe default)
#   True  -> trade the exchange minimum anyway (real risk > MARGIN_USD)
ALLOW_MIN_SIZE_OVERRIDE = False

# --- Entry / trail behaviour (YOUR CALL, tune these) ---
MAX_ENTRY_DELAY_MIN = 30     # ignore a signal older than this many minutes after the candle closed
TRAIL_MIN_STEP_ATR = 0.1     # only move the exchange stop if it improves by >= this many ATR


# ==========================================
# HELPERS
# ==========================================
def log(msg):
    print(msg, flush=True)


def now_utc():
    return datetime.now(timezone.utc)


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=4)
    os.replace(tmp, path)


def send_telegram(message, markdown=True):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    if markdown:
        payload["parse_mode"] = "Markdown"
    try:
        r = requests.post(url, json=payload, timeout=10)
        if not r.ok:
            if markdown:
                send_telegram(message, markdown=False)
            else:
                log(f"Telegram rejected message: {r.status_code} {r.text[:200]}")
    except requests.RequestException as e:
        log(f"Telegram send failed: {e}")


def load_json(path, default):
    """Missing file -> default. Corrupt file -> quarantine it and HALT.
    The old version returned [] on corruption, which made the bot forget open trades."""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        backup = f"{path}.corrupt-{now_utc().strftime('%Y%m%dT%H%M%S')}"
        try:
            os.replace(path, backup)
        except OSError:
            pass
        msg = f"{path} unreadable ({e}). Moved to {backup}. Bot halted until you fix it."
        send_telegram(msg, markdown=False)
        raise RuntimeError(msg)


def alert(msg):
    log(msg)
    send_telegram(msg, markdown=False)


# ==========================================
# EXCHANGE
# ==========================================
def detect_hedge_mode(ex):
    """OKX accounts are either net_mode or long_short_mode (hedge). Orders differ."""
    try:
        cfg = ex.privateGetAccountConfig()
        return cfg["data"][0]["posMode"] == "long_short_mode"
    except Exception as e:
        log(f"Could not detect position mode, assuming net mode: {e}")
        return False


def initialize_exchange():
    ex = ccxt.okx({
        "apiKey": API_KEY, "secret": API_SECRET, "password": API_PASSWORD,
        "enableRateLimit": True, "options": {"defaultType": "swap"},
    })
    ex.set_sandbox_mode(SANDBOX)
    ex.load_markets()
    ex.options["hedged"] = detect_hedge_mode(ex)  # ccxt then adds posSide itself
    return ex


def fetch_candles(ex, symbol, timeframe, bars):
    """Paginated history. OKX returns at most 300 candles per call."""
    dur = ex.parse_timeframe(timeframe) * 1000
    now = ex.milliseconds()
    since = now - bars * dur
    out = {}
    for _ in range(20):
        if since >= now:
            break
        batch = ex.fetch_ohlcv(symbol, timeframe, since=since, limit=300)
        if not batch:
            break
        for c in batch:
            out[c[0]] = c
        nxt = batch[-1][0] + dur
        if nxt <= since:
            break
        since = nxt
    return [out[k] for k in sorted(out)]


def get_position(ex, symbol):
    for p in ex.fetch_positions([symbol]):
        if abs(float(p.get("contracts") or 0)) > 0:
            return p
    return None


def fill_price(ex, order, symbol):
    """Actual average fill, or None if the order can't be confirmed filled."""
    oid = order.get("id")
    for _ in range(5):
        try:
            o = ex.fetch_order(oid, symbol)
            avg = o.get("average") or o.get("price")
            if o.get("status") == "closed" and avg:
                return float(avg)
        except Exception as e:
            log(f"fetch_order retry: {e}")
        time.sleep(1)
    return None


def place_stop(ex, symbol, trade_side, amount, price):
    """Real exchange-side stop (conditional, market, reduce-only)."""
    close_side = "sell" if trade_side == "buy" else "buy"
    params = {
        "stopLossPrice": float(ex.price_to_precision(symbol, price)),
        "reduceOnly": True,
        "tdMode": "isolated",
    }
    order = ex.create_order(symbol, "market", close_side, amount, params=params)
    return order["id"]


def cancel_stop(ex, symbol, order_id):
    try:
        ex.cancel_order(order_id, symbol, {"trigger": True})
    except ccxt.OrderNotFound:
        pass  # already triggered or cancelled


# ==========================================
# INDICATORS
# ==========================================
def add_indicators(df):
    prev_close = df["close"].shift()
    df["tr"] = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr"] = df["tr"].ewm(alpha=1 / 14, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()
    df["vol_ma"] = df["volume"].rolling(20).mean()
    df["don_high"] = df["high"].rolling(DON_LEN).max().shift(1)
    df["don_low"] = df["low"].rolling(DON_LEN).min().shift(1)

    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    tr_s = df["tr"].ewm(alpha=1 / 14, adjust=False).mean()
    pdi = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / tr_s
    mdi = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / tr_s
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    df["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    return df


def load_closed_candles(ex):
    rows = fetch_candles(ex, SYMBOL, TIMEFRAME, HISTORY_BARS)
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"])
    dur = ex.parse_timeframe(TIMEFRAME) * 1000
    # Drop the still-forming candle by timestamp, not by blindly cutting the last row.
    df = df[df["time"] + dur <= ex.milliseconds()].reset_index(drop=True)
    return add_indicators(df)


# ==========================================
# JOURNAL / RECONCILIATION
# ==========================================
def calc_pnl(ex, trade, exit_price):
    cs = float(ex.market(trade["symbol"])["contractSize"] or 1)
    direction = 1 if trade["side"] == "buy" else -1
    return (exit_price - trade["entry"]) * direction * trade["amount"] * cs


def finalize_trade(ex, trade, journal, exit_price, reason):
    trade["status"] = "CLOSED"
    trade["exit"] = exit_price
    trade["close_reason"] = reason
    trade["closed_at"] = now_utc().isoformat()
    line = f"Entry: {trade['entry']:.4f}\nExit: {exit_price:.4f}" if exit_price else f"Entry: {trade['entry']:.4f}\nExit: unknown"
    if exit_price:
        trade["pnl_usd_gross"] = round(calc_pnl(ex, trade, exit_price), 4)
        line += f"\nGross PnL: {trade['pnl_usd_gross']:+.4f} USDT (before fees)"
    save_json(JOURNAL_FILE, journal)
    send_telegram(f"🛑 TRADE CLOSED ({reason})\nAsset: {trade['symbol']}\n{line}", markdown=False)


def last_exit_price(ex, trade):
    try:
        since = int(datetime.fromisoformat(trade["time"]).timestamp() * 1000)
        close_side = "sell" if trade["side"] == "buy" else "buy"
        fills = [f for f in ex.fetch_my_trades(trade["symbol"], since=since, limit=50) if f["side"] == close_side]
        if fills:
            return float(fills[-1]["price"])
    except Exception as e:
        log(f"Could not fetch exit fill: {e}")
    return None


def reconcile(ex, journal):
    """The exchange is the source of truth, not the JSON file.
    Returns (open_trade_or_None, blocked)."""
    open_trades = [t for t in journal if t["symbol"] == SYMBOL and t["status"] == "OPEN"]
    pos = get_position(ex, SYMBOL)

    if open_trades and not pos:
        for t in open_trades:
            if t.get("sl_order_id"):
                try:
                    cancel_stop(ex, SYMBOL, t["sl_order_id"])
                except Exception as e:
                    log(f"Leftover stop cancel failed: {e}")
            finalize_trade(ex, t, journal, last_exit_price(ex, t), "Closed on exchange (stop hit or manual)")
        return None, False

    if pos and not open_trades:
        alert(f"⚠️ {SYMBOL}: position exists on the exchange but is not in the journal. "
              f"Bot will NOT trade or manage it. Resolve manually.")
        return None, True

    return (open_trades[0] if open_trades else None), False


# ==========================================
# EXECUTION & MANAGEMENT
# ==========================================
def move_stop(ex, journal, trade, new_sl):
    """Place the new stop FIRST, then cancel the old one, so there is never an unprotected gap."""
    new_sl = float(ex.price_to_precision(SYMBOL, new_sl))
    new_id = place_stop(ex, SYMBOL, trade["side"], trade["amount"], new_sl)
    old_id = trade.get("sl_order_id")
    trade["sl"] = new_sl
    trade["sl_order_id"] = new_id
    save_json(JOURNAL_FILE, journal)
    log(f"[{SYMBOL}] Exchange stop moved to {new_sl:.4f}")
    if old_id:
        try:
            cancel_stop(ex, SYMBOL, old_id)
        except Exception as e:
            alert(f"⚠️ New stop placed but old stop {old_id} not cancelled: {e}")


def close_trade(ex, journal, trade, reason):
    close_side = "sell" if trade["side"] == "buy" else "buy"
    try:
        order = ex.create_order(SYMBOL, "market", close_side, trade["amount"],
                                params={"reduceOnly": True, "tdMode": "isolated"})
    except Exception as e:
        alert(f"⚠️ CLOSE FAILED ({reason}) {SYMBOL}: {e}. Position may still be open.")
        return False
    exit_price = fill_price(ex, order, SYMBOL) or float(ex.fetch_ticker(SYMBOL)["last"])
    if trade.get("sl_order_id"):
        try:
            cancel_stop(ex, SYMBOL, trade["sl_order_id"])
        except Exception as e:
            alert(f"⚠️ Position closed but stop {trade['sl_order_id']} not cancelled: {e}")
    finalize_trade(ex, trade, journal, exit_price, reason)
    return True


def manage_trade(ex, journal, trade, atr):
    price = float(ex.fetch_ticker(SYMBOL)["last"])
    step = TRAIL_MIN_STEP_ATR * atr

    if trade["side"] == "buy":
        candidate = price - TRAIL_ATR * atr
        improved = candidate > trade["sl"] + step
    else:
        candidate = price + TRAIL_ATR * atr
        improved = candidate < trade["sl"] - step

    if improved:
        try:
            move_stop(ex, journal, trade, candidate)
        except Exception as e:
            alert(f"⚠️ Trail update failed, previous stop still live: {e}")

    breached = price <= trade["sl"] if trade["side"] == "buy" else price >= trade["sl"]
    if breached:
        close_trade(ex, journal, trade, "Stop breached (software backstop)")


def execute_trade(ex, journal, state, signal_ts, side, atr):
    """Returns True if the signal was consumed (traded or deliberately skipped)."""
    pos_side = "long" if side == "buy" else "short"
    try:
        lev_params = {"mgnMode": "isolated"}
        if ex.options.get("hedged"):
            lev_params["posSide"] = pos_side
        ex.set_leverage(LEVERAGE, SYMBOL, lev_params)

        market = ex.market(SYMBOL)
        cs = float(market["contractSize"] or 1)
        min_amt = float((market.get("limits", {}).get("amount", {}) or {}).get("min") or 0)
        price = float(ex.fetch_ticker(SYMBOL)["last"])

        raw = (MARGIN_USD * LEVERAGE / price) / cs
        amount = float(ex.amount_to_precision(SYMBOL, raw))

        if amount < min_amt or amount <= 0:
            needed = min_amt * cs * price / LEVERAGE
            if not ALLOW_MIN_SIZE_OVERRIDE:
                alert(f"⏭ {SYMBOL} {side.upper()} signal SKIPPED: exchange minimum ({min_amt} contracts) "
                      f"needs ~{needed:.2f} USDT margin at {LEVERAGE}x, your cap is {MARGIN_USD:.2f}. "
                      f"Raise MARGIN_USD or set ALLOW_MIN_SIZE_OVERRIDE = True.")
                state["last_signal_ts"] = signal_ts
                save_json(STATE_FILE, state)
                return True
            amount = min_amt
            alert(f"⚠️ Min-size override active: trading {amount} contracts, real margin ~{needed:.2f} USDT "
                  f"(not {MARGIN_USD:.2f}).")

        log(f"Placing MARKET {side.upper()} {amount} contracts")
        order = ex.create_order(SYMBOL, "market", side, amount, params={"tdMode": "isolated"})
        fill = fill_price(ex, order, SYMBOL)
        if fill is None:
            alert(f"⚠️ {SYMBOL}: entry order {order.get('id')} not confirmed filled. "
                  f"If a position appeared, the bot will flag it as untracked next run.")
            return False

        sl = float(ex.price_to_precision(SYMBOL, fill - INIT_SL_ATR * atr if side == "buy" else fill + INIT_SL_ATR * atr))
        try:
            sl_id = place_stop(ex, SYMBOL, side, amount, sl)
        except Exception as e:
            # Never leave a position naked.
            alert(f"⚠️ Stop placement failed ({e}). Closing the position immediately.")
            close_side = "sell" if side == "buy" else "buy"
            try:
                ex.create_order(SYMBOL, "market", close_side, amount,
                                params={"reduceOnly": True, "tdMode": "isolated"})
                alert("Position closed after stop failure.")
            except Exception as e2:
                alert(f"🚨 NAKED POSITION: stop failed AND emergency close failed: {e2}. Close manually NOW.")
            state["last_signal_ts"] = signal_ts
            save_json(STATE_FILE, state)
            return True

        journal.append({
            "symbol": SYMBOL, "side": side, "entry": fill, "sl": sl, "sl_order_id": sl_id,
            "tp": 0, "amount": amount, "status": "OPEN", "atr": atr,
            "signal_ts": signal_ts, "time": now_utc().isoformat(),
        })
        save_json(JOURNAL_FILE, journal)
        state["last_signal_ts"] = signal_ts
        save_json(STATE_FILE, state)

        send_telegram(f"✅ SOL 4H TREND EXECUTED\nAsset: {SYMBOL}\nSide: {side.upper()}\n"
                      f"Fill: {fill:.4f}\nInitial SL: {sl:.4f} (live on exchange)\nSize: {amount} contracts",
                      markdown=False)
        return True

    except Exception as e:
        alert(f"⚠️ Order failed {SYMBOL}: {e}")
        return False


# ==========================================
# STRATEGY ENGINE: SOL 4H TREND
# ==========================================
def run_sol_strategy(ex, journal, state):
    log(f"--- Scanning {SYMBOL} ({TIMEFRAME} Trend) ---")

    df = load_closed_candles(ex)
    if df is None or len(df) < MIN_BARS:
        alert(f"⚠️ {SYMBOL}: only {0 if df is None else len(df)} closed candles, need {MIN_BARS}. Skipping.")
        return

    last = df.iloc[-1]
    needed = ["adx", "ema200", "vol_ma", "don_high", "don_low", "atr"]
    if last[needed].isna().any():
        log("Indicators not ready (NaN). Skipping.")
        return

    # 1. Reconcile with the exchange, then manage any open trade
    trade, blocked = reconcile(ex, journal)
    if blocked:
        return
    if trade:
        manage_trade(ex, journal, trade, float(last["atr"]))
        return

    # 2. Entry check on the last CLOSED candle
    signal_ts = int(last["time"])
    dur = ex.parse_timeframe(TIMEFRAME) * 1000

    is_trending = last["adx"] > ADX_MIN
    vol_ok = last["volume"] > last["vol_ma"] * VOL_MULT
    is_bullish = last["close"] > last["ema200"]
    is_bearish = last["close"] < last["ema200"]
    broke_high = last["close"] > last["don_high"]
    broke_low = last["close"] < last["don_low"]

    side = None
    if is_trending and vol_ok and is_bullish and broke_high:
        side = "buy"
    elif is_trending and vol_ok and is_bearish and broke_low:
        side = "sell"

    price = float(ex.fetch_ticker(SYMBOL)["last"])
    note = "Waiting for setup."

    if side:
        age_min = (ex.milliseconds() - (signal_ts + dur)) / 60000
        if state.get("last_signal_ts") == signal_ts:
            note = "Signal already acted on this candle. No re-entry."
            side = None
        elif age_min > MAX_ENTRY_DELAY_MIN:
            note = f"Signal is stale ({age_min:.0f} min after candle close, limit {MAX_ENTRY_DELAY_MIN}). Skipped."
            side = None
        else:
            execute_trade(ex, journal, state, signal_ts, side, float(last["atr"]))
            return

    # 3. Report once per candle, not once per run
    if state.get("last_report_ts") != signal_ts:
        msg = (
            f"🔍 SOL 4H TREND ANALYSIS (HOLD)\n\n"
            f"Price: {price:.4f}\n"
            f"ADX: {last['adx']:.1f} (needs >{ADX_MIN})\n"
            f"Vol Filter: {'PASS' if vol_ok else 'FAIL'}\n"
            f"Above EMA200? {is_bullish}\n"
            f"Below EMA200? {is_bearish}\n"
            f"Broken High? {broke_high}\n"
            f"Broken Low? {broke_low}\n"
            f"Result: {note}"
        )
        send_telegram(msg, markdown=False)
        log(msg)
        state["last_report_ts"] = signal_ts
        save_json(STATE_FILE, state)


# ==========================================
# MAIN
# ==========================================
def main():
    mode = "SANDBOX" if SANDBOX else "LIVE"
    log(f"--- Master Bot Run at {now_utc().strftime('%Y-%m-%d %H:%M:%S')} UTC [{mode}] ---")
    try:
        ex = initialize_exchange()
        journal = load_json(JOURNAL_FILE, [])
        state = load_json(STATE_FILE, {})
        run_sol_strategy(ex, journal, state)
    except RuntimeError:
        sys.exit(1)  # already alerted
    except Exception as e:
        alert(f"⚠️ Bot run crashed: {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
