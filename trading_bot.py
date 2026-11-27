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

SANDBOX = os.getenv("OKX_SANDBOX", "true").lower() == "true"

SYMBOLS = ["SOL/USDT:USDT"]
LEVERAGE = 3
JOURNAL_FILE = "trade_journal.json"

last_telegram_time = 0

def now_utc():
    return datetime.now(timezone.utc)

def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r") as f: return json.load(f)
        except: pass
    return default

def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(data, f, indent=4)
    os.replace(tmp, path)

def send_telegram(message, markdown=True):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID: return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    if markdown: payload["parse_mode"] = "Markdown"
    try:
        r = requests.post(url, json=payload, timeout=10)
        if not r.ok and markdown: send_telegram(message, markdown=False)
    except: pass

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
        return exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
    except Exception as e:
        print(f"Fetch error {symbol} {timeframe}: {e}")
        return []

# ==========================================
# STRATEGY ENGINE: SOL 4H TREND
# ==========================================
def run_sol_strategy(exchange, journal):
    global last_telegram_time
    symbol = "SOL/USDT:USDT"
    print(f"--- Scanning {symbol} (4H Trend) ---", flush=True)
    
    # 1. MANAGE OPEN TRADES (Trailing Stop Logic)
    open_trades = [t for t in journal if t['symbol'] == symbol and t['status'] == "OPEN"]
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
                if trail_sl > trade['sl']:
                    trade['sl'] = trail_sl
                    save_json(JOURNAL_FILE, journal)
                    print(f"[{symbol}] Trailing Stop updated to {trail_sl:.4f}", flush=True)
                
                if current_price <= trade['sl']:
                    close_trade(exchange, journal, trade, current_price, "Trailing Stop Hit")
                    return
            else:
                trail_sl = current_price + (current_atr * 3.0)
                if trail_sl < trade['sl']:
                    trade['sl'] = trail_sl
                    save_json(JOURNAL_FILE, journal)
                    print(f"[{symbol}] Trailing Stop updated to {trail_sl:.4f}", flush=True)
                
                if current_price >= trade['sl']:
                    close_trade(exchange, journal, trade, current_price, "Trailing Stop Hit")
                    return
        except Exception as e:
            print(f"Error managing SOL trade: {e}", flush=True)

    # 2. CHECK FOR NEW ENTRIES
    if open_trades: 
        print(f"[SKIP] {symbol}: Trade already open.", flush=True)
        return

    raw_4h = fetch_ohlcv(exchange, symbol, "4h", 100)
    if not raw_4h: return

    df = pd.DataFrame(raw_4h, columns=['time', 'open', 'high', 'low', 'close', 'volume'])
    df = df.iloc[:-1].reset_index(drop=True)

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

    if side:
        entry = current_price
        atr = last['atr']
        
        if side == 'buy':
            sl = entry - (atr * 2.0)
            tp = 0
        else:
            sl = entry + (atr * 2.0)
            tp = 0 

        execute_trade(exchange, journal, symbol, side, entry, sl, tp, atr)
    else:
        # ✅ DEBUG TELEGRAM (1 hour cooldown)
        if time.time() - last_telegram_time > 3600:
            debug_msg = (
                f"🔍 *SOL 4H TREND ANALYSIS (HOLD)*\n\n"
                f"Price: {current_price:.4f}\n"
                f"ADX: {last['adx']:.1f} (Needs >20)\n"
                f"Vol Filter: {'PASS' if vol_ok else 'FAIL'}\n"
                f"Above EMA200? {is_bullish}\n"
                f"Below EMA200? {is_bearish}\n"
                f"Broken High? {last['close'] > last['don_high']}\n"
                f"Broken Low? {last['close'] < last['don_low']}\n"
                f"Result: Waiting for setup."
            )
            send_telegram(debug_msg)
            print(debug_msg)
            last_telegram_time = time.time()

# ==========================================
# EXECUTION & MANAGEMENT
# ==========================================
def execute_trade(exchange, journal, symbol, side, entry, sl, tp, atr):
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
            amount = float(min_amount)

        if amount <= 0: return

        params = {'tdMode': 'isolated'}
        if sl > 0:
            params['stopLoss'] = {'triggerPrice': float(exchange.price_to_precision(symbol, sl))}

        print(f"Placing MARKET Order: {side.upper()} {amount} contracts (Notional: ${notional_value:.2f})")
        
        # ✅ THIS IS A MARKET ORDER
        order = exchange.create_order(symbol, 'market', side, amount, params=params)
        
        trade_data = {
            "symbol": symbol, "side": side, "entry": entry, "sl": sl, "tp": 0,
            "amount": amount, "status": "OPEN", "atr": atr,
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
        exchange.create_order(trade['symbol'], 'market', side, trade['amount'], params={'reduceOnly': True})
        
        trade['status'] = 'CLOSED'
        trade['exit'] = exit_price
        trade['close_reason'] = reason
        trade['closed_at'] = now_utc().isoformat()
        save_json(JOURNAL_FILE, journal)
        
        send_telegram(f"🛑 *TRADE CLOSED* ({reason})\nAsset: {trade['symbol']}\nEntry: {trade['entry']:.4f}\nExit: {exit_price:.4f}")
    except Exception as e:
        print(f"Close error: {e}")

# ==========================================
# MAIN
# ==========================================
if __name__ == "__main__":
    exchange = initialize_exchange()
    journal = load_json(JOURNAL_FILE, [])
    
    print(f"--- Master Bot Run at {now_utc().strftime('%Y-%m-%d %H:%M:%S')} UTC ---", flush=True)
    
    run_sol_strategy(exchange, journal)
