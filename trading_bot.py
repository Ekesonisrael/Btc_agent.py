import os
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

SANDBOX = os.getenv("OKX_SANDBOX", "false").lower() == "true"  # default is now LIVE; set OKX_SANDBOX=true for demo

SYMBOLS = ["SOL/USDT:USDT"]
LEVERAGE = 3
JOURNAL_FILE = "trade_journal.json"
STATE_FILE = "bot_state.json"

last_telegram_time = 0

# --- Added settings (YOUR CALL) ---
ENTRY_BARS = 800                # FIX: EMA200 needs hundreds of candles (was 100)
MIN_BARS = 500                  # refuse to trade on less history than this
ALLOW_MIN_SIZE_OVERRIDE = True  # True = keep your old behaviour (trade the exchange minimum even if it
                                # needs more than $1 margin). False = skip such trades and alert instead.
TRAIL_MIN_STEP_ATR = 0.1        # only move the exchange stop if it improves by >= this many ATR
SHOW_FUNNEL = True              # append a 30-day "which filter blocked what" breakdown to the HOLD message
TELEGRAM_EVERY_RUN = True       # True = a Telegram update on EVERY run (HOLD analysis, or open-trade status).
                                # False = HOLD analysis only once per 4H candle (needs bot_state.json saved).

def now_utc():
    return datetime.now(timezone.utc)

def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f: return json.load(f)
    except Exception as e:
        # FIX: a corrupt file used to silently become [] and the bot forgot its open trades
        backup = f"{path}.corrupt-{now_utc().strftime('%Y%m%dT%H%M%S')}"
        try: os.replace(path, backup)
        except OSError: pass
        msg = f"{path} unreadable ({e}). Moved to {backup}. Bot halted until you fix it."
        print(msg, flush=True)
        send_telegram(msg, markdown=False)
        raise SystemExit(1)

def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(data, f, indent=4)
    os.replace(tmp, path)

def send_telegram(message, markdown=True):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram NOT configured: TELEGRAM_TOKEN / TELEGRAM_CHAT_ID missing in this run", flush=True)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    if markdown: payload["parse_mode"] = "Markdown"
    try:
        r = requests.post(url, json=payload, timeout=10)
        if not r.ok and markdown: send_telegram(message, markdown=False)
        elif not r.ok: print(f"Telegram rejected message: {r.status_code} {r.text[:200]}", flush=True)
    except Exception as e:
        print(f"Telegram send failed: {e}", flush=True)

def initialize_exchange():
    ex = ccxt.okx({
        "apiKey": API_KEY, "secret": API_SECRET, "password": API_PASSWORD,
        "enableRateLimit": True, "options": {"defaultType": "swap"},
    })
    ex.set_sandbox_mode(SANDBOX)
    ex.load_markets()
    return ex

def fetch_ohlcv(exchange, symbol, timeframe, limit):
    try:
        if limit <= 300:
            return exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
        # FIX: OKX returns max 300 candles per call, so paginate for longer history
        dur = exchange.parse_timeframe(timeframe) * 1000
        now = exchange.milliseconds()
        since = now - limit * dur
        out = {}
        for _ in range(20):
            if since >= now: break
            batch = exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=300)
            if not batch: break
            for c in batch: out[c[0]] = c
            nxt = batch[-1][0] + dur
            if nxt <= since: break
            since = nxt
        return [out[k] for k in sorted(out)]
    except Exception as e:
        print(f"Fetch error {symbol} {timeframe}: {e}")
        return []

# ==========================================
# ADDED HELPERS (exchange-side stops, reconciliation)
# ==========================================
def get_position(exchange, symbol):
    for p in exchange.fetch_positions([symbol]):
        if abs(float(p.get('contracts') or 0)) > 0:
            return p
    return None

def get_fill_price(exchange, order, symbol, fallback):
    """Actual average fill price; falls back to the old ticker price if it can't be read."""
    for _ in range(5):
        try:
            o = exchange.fetch_order(order['id'], symbol)
            avg = o.get('average') or o.get('price')
            if o.get('status') == 'closed' and avg: return float(avg)
        except Exception as e:
            print(f"fetch_order retry: {e}", flush=True)
        time.sleep(1)
    return fallback

def place_stop(exchange, symbol, trade_side, amount, price):
    """Real exchange-side stop: conditional, market, reduce-only."""
    close_side = 'sell' if trade_side == 'buy' else 'buy'
    params = {'stopLossPrice': float(exchange.price_to_precision(symbol, price)),
              'reduceOnly': True, 'tdMode': 'isolated'}
    return exchange.create_order(symbol, 'market', close_side, amount, params=params)['id']

def cancel_stop(exchange, symbol, order_id):
    try:
        exchange.cancel_order(order_id, symbol, {'trigger': True})
    except ccxt.OrderNotFound:
        pass  # already triggered or cancelled

def move_stop(exchange, journal, trade, new_sl):
    """FIX: the trailing stop used to exist only in the JSON. Now it moves on the exchange.
    New stop is placed FIRST, old one cancelled after, so there is never an unprotected gap."""
    try:
        new_sl = float(exchange.price_to_precision(trade['symbol'], new_sl))
        new_id = place_stop(exchange, trade['symbol'], trade['side'], trade['amount'], new_sl)
    except Exception as e:
        print(f"Trail update failed: {e}", flush=True)
        send_telegram(f"⚠️ Trailing stop update failed, previous stop still live: {e}", markdown=False)
        return
    old_id = trade.get('sl_order_id')
    trade['sl'] = new_sl
    trade['sl_order_id'] = new_id
    save_json(JOURNAL_FILE, journal)
    print(f"[{trade['symbol']}] Trailing Stop updated to {new_sl:.4f} (live on exchange)", flush=True)
    if not TELEGRAM_EVERY_RUN:
        send_telegram(f"🔧 {trade['symbol']}: trailing stop moved to {new_sl:.4f}", markdown=False)
    if old_id:
        try: cancel_stop(exchange, trade['symbol'], old_id)
        except Exception as e:
            send_telegram(f"⚠️ New stop placed but old stop {old_id} not cancelled: {e}", markdown=False)

# ==========================================
# STRATEGY ENGINE: SOL 4H TREND
# ==========================================
def funnel_report(df, days=30):
    """Shows, for the last N days, how many breakouts happened and which filter blocked each one.
    Uses the SAME rules as the entry check (ADX>20, volume>1.5x, EMA200 side, 20-bar close breakout)."""
    w = df.iloc[-days * 6:].dropna(subset=['don_high', 'don_low', 'vol_ma', 'adx', 'ema200'])
    if w.empty:
        return ""
    up = w['close'] > w['don_high']
    dn = w['close'] < w['don_low']
    brk = up | dn
    vol = w['volume'] > w['vol_ma'] * 1.5
    adx = w['adx'] > 20
    ema = (up & (w['close'] > w['ema200'])) | (dn & (w['close'] < w['ema200']))
    lines = [f"📊 LAST {days} DAYS ({len(w)} candles)",
             f"Breakouts (close beyond 20-bar high/low): {int(brk.sum())}",
             f"  + volume >1.5x: {int((brk & vol).sum())}",
             f"  + ADX >20: {int((brk & vol & adx).sum())}",
             f"  + right side of EMA200: {int((brk & vol & adx & ema).sum())}  = would-be signals",
             f"Breakouts blocked by volume: {int((brk & ~vol).sum())} | ADX: {int((brk & ~adx).sum())} | EMA: {int((brk & ~ema).sum())}"]
    recent = w[brk].tail(6)
    if len(recent):
        lines.append("Latest breakouts (UTC):")
        for i, r in recent.iterrows():
            t = pd.to_datetime(int(r['time']), unit='ms', utc=True).strftime('%b %d %H:%M')
            arrow = "UP" if up[i] else "DOWN"
            ratio = r['volume'] / r['vol_ma'] if r['vol_ma'] else 0
            lines.append(f"{t} {arrow} vol {ratio:.1f}x {'ok' if vol[i] else 'FAIL'} | ADX {r['adx']:.0f} {'ok' if adx[i] else 'FAIL'} | EMA {'ok' if ema[i] else 'FAIL'}")
    return "\n".join(lines)

def send_open_trade_status(exchange, symbol, trade):
    """Telegram status for a trade that is still open (so open trades are not silent)."""
    try:
        price = float(exchange.fetch_ticker(symbol)['last'])
        cs = float(exchange.market(symbol)['contractSize'] or 1)
        d = 1 if trade['side'] == 'buy' else -1
        pnl = (price - trade['entry']) * d * trade['amount'] * cs
        pct = (price - trade['entry']) / trade['entry'] * 100 * d
        send_telegram(f"📈 SOL TRADE OPEN ({trade['side'].upper()})\nPrice: {price:.4f}\n"
                      f"Entry: {trade['entry']:.4f}\nStop: {trade['sl']:.4f}\n"
                      f"Unrealized: {pnl:+.4f} USDT ({pct:+.2f}% price move, before fees)", markdown=False)
    except Exception as e:
        print(f"Open-trade status failed: {e}", flush=True)

def run_sol_strategy(exchange, journal):
    global last_telegram_time
    symbol = "SOL/USDT:USDT"
    print(f"--- Scanning {symbol} (4H Trend) ---", flush=True)
    
    # 0. FIX: RECONCILE JOURNAL WITH THE EXCHANGE (the exchange is the source of truth).
    # Before this, a stop that fired on OKX left the journal saying OPEN forever and the
    # bot skipped every future signal ("Trade already open").
    open_trades = [t for t in journal if t['symbol'] == symbol and t['status'] == "OPEN"]
    try:
        position = get_position(exchange, symbol)
    except Exception as e:
        msg = f"⚠️ Cannot read positions from OKX, not trading this run: {e}"
        print(msg, flush=True)
        send_telegram(msg, markdown=False)
        return
    if open_trades and not position:
        for t in open_trades:
            if t.get('sl_order_id'):
                try: cancel_stop(exchange, symbol, t['sl_order_id'])
                except Exception as e: print(f"Leftover stop cancel failed: {e}", flush=True)
            t['status'] = 'CLOSED'
            t['close_reason'] = 'Closed on exchange (stop hit or manual)'
            t['closed_at'] = now_utc().isoformat()
        save_json(JOURNAL_FILE, journal)
        send_telegram(f"🛑 {symbol}: journal said OPEN but OKX has no position. Marked CLOSED (stop hit or closed manually).", markdown=False)
        open_trades = []
    elif position and not open_trades:
        msg = f"⚠️ {symbol}: position exists on OKX but is not in the journal. Bot will NOT trade or manage it. Resolve manually."
        print(msg, flush=True)
        send_telegram(msg, markdown=False)
        return

    # 1. MANAGE OPEN TRADES (Trailing Stop Logic)
    for trade in open_trades:
        try:
            current_price = float(exchange.fetch_ticker(symbol)['last'])
            
            raw_4h = fetch_ohlcv(exchange, symbol, "4h", 50)
            if not raw_4h: continue
            df = pd.DataFrame(raw_4h, columns=['time', 'open', 'high', 'low', 'close', 'volume'])
            df['tr'] = pd.concat([df['high'] - df['low'], (df['high'] - df['close'].shift()).abs(), (df['low'] - df['close'].shift()).abs()], axis=1).max(axis=1)
            df['atr'] = df['tr'].ewm(alpha=1/14, adjust=False).mean()
            current_atr = df['atr'].iloc[-1]
            
            if trade['side'] == 'buy':
                trail_sl = current_price - (current_atr * 3.0)
                if trail_sl > trade['sl'] + TRAIL_MIN_STEP_ATR * current_atr:
                    move_stop(exchange, journal, trade, trail_sl)
                
                if current_price <= trade['sl']:
                    close_trade(exchange, journal, trade, current_price, "Trailing Stop Hit")
                    return
            else:
                trail_sl = current_price + (current_atr * 3.0)
                if trail_sl < trade['sl'] - TRAIL_MIN_STEP_ATR * current_atr:
                    move_stop(exchange, journal, trade, trail_sl)
                
                if current_price >= trade['sl']:
                    close_trade(exchange, journal, trade, current_price, "Trailing Stop Hit")
                    return
        except Exception as e:
            print(f"Error managing SOL trade: {e}", flush=True)

    # 2. CHECK FOR NEW ENTRIES
    if open_trades: 
        print(f"[SKIP] {symbol}: Trade already open.", flush=True)
        if TELEGRAM_EVERY_RUN:
            for t in open_trades: send_open_trade_status(exchange, symbol, t)
        return

    raw_4h = fetch_ohlcv(exchange, symbol, "4h", ENTRY_BARS)
    if not raw_4h: return

    df = pd.DataFrame(raw_4h, columns=['time', 'open', 'high', 'low', 'close', 'volume'])
    df = df.iloc[:-1].reset_index(drop=True)
    if len(df) < MIN_BARS:
        msg = f"⚠️ {symbol}: only {len(df)} closed candles, need {MIN_BARS} for a reliable EMA200. Skipping."
        print(msg, flush=True)
        send_telegram(msg, markdown=False)
        return

    df['tr'] = pd.concat([df['high'] - df['low'], (df['high'] - df['close'].shift()).abs(), (df['low'] - df['close'].shift()).abs()], axis=1).max(axis=1)
    df['atr'] = df['tr'].ewm(alpha=1/14, adjust=False).mean()
    df['ema200'] = df['close'].ewm(span=200, adjust=False).mean()
    df['vol_ma'] = df['volume'].rolling(20).mean()
    df['don_high'] = df['high'].rolling(20).max().shift(1)
    df['don_low'] = df['low'].rolling(20).min().shift(1)
    
    up = df['high'].diff()
    down = -df['low'].diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr_s = df['tr'].ewm(alpha=1/14, adjust=False).mean()
    pdi = 100 * pd.Series(plus_dm).ewm(alpha=1/14, adjust=False).mean() / tr_s
    mdi = 100 * pd.Series(minus_dm).ewm(alpha=1/14, adjust=False).mean() / tr_s
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    df['adx'] = dx.ewm(alpha=1/14, adjust=False).mean()

    last = df.iloc[-1]
    current_price = float(exchange.fetch_ticker(symbol)['last'])
    
    is_trending = last['adx'] > 20
    vol_ok = last['volume'] > last['vol_ma'] * 1.5
    is_bullish = last['close'] > last['ema200']
    is_bearish = last['close'] < last['ema200']
    
    side = None
    if is_trending and vol_ok and is_bullish and last['close'] > last['don_high']:
        side = 'buy'
    elif is_trending and vol_ok and is_bearish and last['close'] < last['don_low']:
        side = 'sell'

    # FIX: one trade per signal candle. Without this, a trade stopped out mid-candle was
    # re-entered on the very next run because the same closed candle still showed the breakout.
    signal_ts = int(last['time'])
    result_note = "Waiting for setup."
    if side and any(t.get('signal_ts') == signal_ts for t in journal if t['symbol'] == symbol):
        print(f"[SKIP] {symbol}: this signal candle was already traded.", flush=True)
        side = None
        result_note = "Signal already traded on this candle. No re-entry."

    if side:
        entry = current_price
        atr = last['atr']
        
        if side == 'buy':
            sl = entry - (atr * 2.0)
            tp = 0
        else:
            sl = entry + (atr * 2.0)
            tp = 0 

        execute_trade(exchange, journal, symbol, side, entry, sl, tp, atr, signal_ts)
    else:
        # ✅ DEBUG TELEGRAM: every run if TELEGRAM_EVERY_RUN, else once per candle
        state = {} if TELEGRAM_EVERY_RUN else load_json(STATE_FILE, {})
        if TELEGRAM_EVERY_RUN or state.get('last_report_ts') != signal_ts:
            debug_msg = (
                f"🔍 *SOL 4H TREND ANALYSIS (HOLD)*\n\n"
                f"Price: {current_price:.4f}\n"
                f"ADX: {last['adx']:.1f} (Needs >20)\n"
                f"Vol Filter: {'PASS' if vol_ok else 'FAIL'}\n"
                f"Above EMA200? {is_bullish}\n"
                f"Below EMA200? {is_bearish}\n"
                f"Broken High? {last['close'] > last['don_high']}\n"
                f"Broken Low? {last['close'] < last['don_low']}\n"
                f"Result: {result_note}"
            )
            if SHOW_FUNNEL:
                try: debug_msg += "\n\n" + funnel_report(df)
                except Exception as e: print(f"funnel_report failed: {e}", flush=True)
            send_telegram(debug_msg)
            print(debug_msg)
            if not TELEGRAM_EVERY_RUN:
                state['last_report_ts'] = signal_ts
                save_json(STATE_FILE, state)

# ==========================================
# EXECUTION & MANAGEMENT
# ==========================================
def execute_trade(exchange, journal, symbol, side, entry, sl, tp, atr, signal_ts=None):
    try:
        # ✅ Set Isolated Margin at 3x Leverage
        exchange.set_leverage(LEVERAGE, symbol, {'mgnMode': 'isolated'})
        
        # ✅ FIXED MARGIN: $1 Margin * 3x Leverage = $3 Notional Value
        margin_usd = 1.0
        notional_value = margin_usd * LEVERAGE 
        
        market = exchange.market(symbol)
        contract_size = float(market['contractSize'])
        
        # Amount of contracts = (Notional Value / Price) / Contract Size
        raw_contracts = (notional_value / entry) / contract_size
        amount = float(exchange.amount_to_precision(symbol, raw_contracts))
        
        # ✅ Ensure we don't go below the exchange minimum
        min_amount = market['limits']['amount']['min']
        if amount < min_amount:
            needed = float(min_amount) * contract_size * entry / LEVERAGE
            if not ALLOW_MIN_SIZE_OVERRIDE:
                send_telegram(f"⏭ {symbol} {side.upper()} signal SKIPPED: exchange minimum needs ~{needed:.2f} USDT margin, your cap is {margin_usd:.2f}.", markdown=False)
                return
            # FIX: this used to be silent. Real margin is NOT $1 when this triggers.
            send_telegram(f"⚠️ Min-size override: trading {min_amount} contracts, real margin ~{needed:.2f} USDT (not {margin_usd:.2f}).", markdown=False)
            amount = float(min_amount)

        if amount <= 0: return

        params = {'tdMode': 'isolated'}

        print(f"Placing MARKET Order: {side.upper()} {amount} contracts (Notional: ${notional_value:.2f})")
        
        # ✅ Ensure we don't go below the exchange minimum
        min_amount = market['limits']['amount']['min']
        if amount < min_amount:
            needed = float(min_amount) * contract_size * entry / LEVERAGE
            if not ALLOW_MIN_SIZE_OVERRIDE:
                send_telegram(f"⏭ {symbol} {side.upper()} signal SKIPPED: exchange minimum needs ~{needed:.2f} USDT margin, your cap is {margin_usd:.2f}.", markdown=False)
                return
            # FIX: this used to be silent. Real margin is NOT $1 when this triggers.
            send_telegram(f"⚠️ Min-size override: trading {min_amount} contracts, real margin ~{needed:.2f} USDT (not {margin_usd:.2f}).", markdown=False)
            amount = float(min_amount)

        if amount <= 0: return

        params = {'tdMode': 'isolated'}

        print(f"Placing MARKET Order: {side.upper()} {amount} contracts (Notional: ${notional_value:.2f})")
        
        # ✅ THIS IS A MARKET ORDER
        order = exchange.create_order(symbol, 'market', side, amount, params=params)

        # FIX: use the real fill price, and place the stop as its own order so it can be trailed later
        entry = get_fill_price(exchange, order, symbol, entry)
        sl = entry - atr * 2.0 if side == 'buy' else entry + atr * 2.0
        sl = float(exchange.price_to_precision(symbol, sl))
        try:
            sl_order_id = place_stop(exchange, symbol, side, amount, sl)
        except Exception as e:
            # never leave a position without a stop
            send_telegram(f"⚠️ Stop placement failed ({e}). Closing the position immediately.", markdown=False)
            close_side = 'sell' if side == 'buy' else 'buy'
            try:
                exchange.create_order(symbol, 'market', close_side, amount, params={'reduceOnly': True, 'tdMode': 'isolated'})
                send_telegram("Position closed after stop failure.", markdown=False)
            except Exception as e2:
                send_telegram(f"🚨 NAKED POSITION: stop failed AND emergency close failed: {e2}. Close manually NOW.", markdown=False)
            # record the signal so the bot doesn't retry the same candle every run
            journal.append({"symbol": symbol, "side": side, "entry": entry, "sl": sl, "tp": 0, "amount": amount,
                            "status": "CLOSED", "close_reason": "Stop placement failed", "atr": atr,
                            "signal_ts": signal_ts, "time": now_utc().isoformat()})
            save_json(JOURNAL_FILE, journal)
            return

        trade_data = {
            "symbol": symbol, "side": side, "entry": entry, "sl": sl, "tp": 0,
            "amount": amount, "status": "OPEN", "atr": atr,
            "sl_order_id": sl_order_id, "signal_ts": signal_ts,
            "time": now_utc().isoformat()
        }
        
        journal.append(trade_data)
        save_json(JOURNAL_FILE, journal)
        
        send_telegram(f"✅ *SOL 4H TREND EXECUTED*\nAsset: {symbol}\nSide: {side.upper()}\nEntry: {entry:.4f}\nInitial SL: {sl:.4f}\nSize: {amount} contracts")
        
    except Exception as e:
        print(f"Order Failed: {e}")
        send_telegram(f"⚠️ Order Failed {symbol}: {e}", markdown=False)

def close_trade(exchange, journal, trade, exit_price, reason):
    try:
        side = 'sell' if trade['side'] == 'buy' else 'buy'
        # FIX: tdMode must match the isolated position, otherwise OKX can reject the close and the
        # trade stays "OPEN" in the journal forever, blocking every future entry.
        order = exchange.create_order(trade['symbol'], 'market', side, trade['amount'], params={'reduceOnly': True, 'tdMode': 'isolated'})
        exit_price = get_fill_price(exchange, order, trade['symbol'], exit_price)
        if trade.get('sl_order_id'):
            try: cancel_stop(exchange, trade['symbol'], trade['sl_order_id'])
            except Exception as e: print(f"Stop cancel after close failed: {e}", flush=True)
        
        trade['status'] = 'CLOSED'
        trade['exit'] = exit_price
        trade['close_reason'] = reason
        trade['closed_at'] = now_utc().isoformat()
        save_json(JOURNAL_FILE, journal)
        
        send_telegram(f"🛑 *TRADE CLOSED* ({reason})\nAsset: {trade['symbol']}\nEntry: {trade['entry']:.4f}\nExit: {exit_price:.4f}")
    except Exception as e:
        print(f"Close error: {e}")
        # FIX: close failures were print-only, so a stuck trade went unnoticed
        send_telegram(f"⚠️ CLOSE FAILED ({reason}) {trade['symbol']}: {e}. Position may still be open.", markdown=False)

# ==========================================
# MAIN
# ==========================================
if __name__ == "__main__":
    exchange = initialize_exchange()
    journal = load_json(JOURNAL_FILE, [])
    
    print(f"--- Master Bot Run at {now_utc().strftime('%Y-%m-%d %H:%M:%S')} UTC [{'SANDBOX/DEMO' if SANDBOX else 'LIVE'}] ---", flush=True)
    
    run_sol_strategy(exchange, journal)
