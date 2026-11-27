import os
import ccxt
import time
from datetime import datetime

# ==========================================
# CONFIGURATION
# ==========================================
API_KEY = os.getenv("OKX_API_KEY")
API_SECRET = os.getenv("OKX_SECRET")
API_PASSWORD = os.getenv("OKX_PASSWORD")

# Set this to False to test on your real $5 account
# Set to True if you want to test on Demo first
SANDBOX = False 

SYMBOL = "SOL/USDT:USDT"

def run_test():
    print(f"--- Starting Limit Order Test at {datetime.now()} ---", flush=True)
    
    ex = ccxt.okx({
        'apiKey': API_KEY,
        'secret': API_SECRET,
        'password': API_PASSWORD,
        'enableRateLimit': True,
        'options': {'defaultType': 'swap'}
    })
    ex.set_sandbox_mode(SANDBOX)
    ex.load_markets()

    # 1. Get current price
    ticker = ex.fetch_ticker(SYMBOL)
    current_price = float(ticker['last'])
    print(f"Current {SYMBOL} Price: {current_price:.4f}", flush=True)

    # 2. Calculate Limit Price (15% below current)
    limit_price = current_price * 0.85
    print(f"Setting Limit Price at: {limit_price:.4f}", flush=True)

    # 3. Determine minimum order size
    market = ex.market(SYMBOL)
    min_amount = market['limits']['amount']['min']
    print(f"Minimum Order Size: {min_amount} contracts", flush=True)

    try:
        # 4. Place the Limit Order
        print("Placing Limit Buy Order...", flush=True)
        order = ex.create_order(
            symbol=SYMBOL,
            type='limit',
            side='buy',
            amount=min_amount,
            price=ex.price_to_precision(SYMBOL, limit_price),
            params={'tdMode': 'isolated'} # Isolated margin as requested
        )
        
        print(f"✅ ORDER PLACED SUCCESSFULLY!", flush=True)
        print(f"Order ID: {order['id']}", flush=True)
        print(f"Order Status: {order['status']}", flush=True)
        
        # 5. Wait 5 seconds
        print("Waiting 5 seconds before canceling...", flush=True)
        time.sleep(5)

        # 6. Cancel the order
        print("Canceling Order...", flush=True)
        ex.cancel_order(order['id'], SYMBOL)
        print("✅ ORDER CANCELED SUCCESSFULLY.", flush=True)

    except Exception as e:
        print(f"❌ API ERROR: {e}", flush=True)

if __name__ == "__main__":
    run_test()
