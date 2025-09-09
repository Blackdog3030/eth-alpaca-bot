import os, time, json, math, traceback, random
from datetime import datetime, timezone
from dotenv import load_dotenv

# ---------- Alpaca SDK ----------
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import (
    MarketOrderRequest,
    LimitOrderRequest,
    GetOrdersRequest,
)
from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoLatestQuoteRequest

# =========================
# ENV / STRATEGY SETTINGS
# =========================
load_dotenv()

SYMBOL        = os.getenv("SYMBOL", "ETH/USD")           # one asset only
ORDER_SYMBOL  = os.getenv("ORDER_SYMBOL", SYMBOL)        # let you force a specific order ticker if needed
BASE          = SYMBOL.split("/")[0] if "/" in SYMBOL else SYMBOL

TP_PCT        = float(os.getenv("TP_PCT", "0.04"))       # +4% take-profit
SL_PCT        = float(os.getenv("SL_PCT", "0.03"))       # -3% stop-loss
POLL_SECONDS  = int(os.getenv("POLL_SECONDS", "15"))     # data poll / decision loop
USE_FRAC_CASH = float(os.getenv("USE_FRACTION_OF_CASH", "1.0"))     # 0 < x <= 1
MIN_USD_ORDER = float(os.getenv("MIN_USD_ORDER", "10"))             # broker min notional
SAFETY_BUFFER_PCT = float(os.getenv("SAFETY_BUFFER_PCT", "0.02"))   # 2% headroom on sizing

# Order modes (defaults chosen to avoid balance errors)
BUY_ORDER_MODE  = os.getenv("BUY_ORDER_MODE",  "market").lower()    # 'market' or 'limit'
SELL_ORDER_MODE = os.getenv("SELL_ORDER_MODE", "market").lower()    # 'market' or 'limit'

# Rounding steps (only relevant if you use limit/qty)
QTY_STEP   = float(os.getenv("ETH_QTY_STEP", "0.001"))
PRICE_STEP = float(os.getenv("ETH_PRICE_STEP", "0.1"))

# Safety/behavior knobs
COOLDOWN_AFTER_EXIT_SEC = int(os.getenv("COOLDOWN_AFTER_EXIT_SEC", "0"))  # wait before re-entry
MAX_LIQUIDATE_ATTEMPTS  = int(os.getenv("MAX_LIQUIDATE_ATTEMPTS", "3"))   # tries to fully exit
API_MAX_RETRIES         = int(os.getenv("API_MAX_RETRIES", "3"))
API_RETRY_BASE_MS       = int(os.getenv("API_RETRY_BASE_MS", "200"))      # backoff seed

STATE_PATH = "state.json"

assert 0 < TP_PCT < 1 and 0 < SL_PCT < 1
assert 0 < USE_FRAC_CASH <= 1.0
assert 0 <= SAFETY_BUFFER_PCT < 0.1

# =========================
# LOG / UTILS
# =========================
def now_utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')

def log(msg: str):
    print(f"[{now_utc()}] {msg}", flush=True)

def load_state():
    try:
        with open(STATE_PATH, "r") as f:
            return json.load(f)
    except:
        return {"position_base": 0.0, "entry_price": None, "last_exit_ts": 0.0}

def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)

def round_down(x, step):
    return math.floor(x / step) * step

def backoff_sleep(attempt: int):
    # jittered exponential backoff
    ms = API_RETRY_BASE_MS * (2 ** (attempt - 1))
    ms = ms + random.randint(0, API_RETRY_BASE_MS)
    time.sleep(ms / 1000.0)

# =========================
# CLIENTS / DATA
# =========================
def make_clients():
    api_key = os.getenv("ALPACA_API_KEY")
    api_sec = os.getenv("ALPACA_API_SECRET")
    mode    = os.getenv("ALPACA_MODE", "paper").lower()  # 'paper' or 'live'
    trade   = TradingClient(api_key, api_sec, paper=(mode == "paper"))
    data    = CryptoHistoricalDataClient()
    log(f"Bot online | SYMBOL={SYMBOL} (orders on {ORDER_SYMBOL}) | MODE={mode.upper()} | "
        f"TP=+{TP_PCT*100:.1f}% | SL=-{SL_PCT*100:.1f}% | BUY={BUY_ORDER_MODE.upper()} | SELL={SELL_ORDER_MODE.upper()} "
        f"| SAFETY={SAFETY_BUFFER_PCT*100:.1f}%")
    return trade, data, mode

def call_with_retry(fn, *args, **kwargs):
    last_err = None
    for attempt in range(1, API_MAX_RETRIES + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            last_err = e
            log(f"API attempt {attempt} failed: {e}")
            if attempt < API_MAX_RETRIES:
                backoff_sleep(attempt)
    # bubble last error
    raise last_err

def latest_quote(data_client, symbol):
    req = CryptoLatestQuoteRequest(symbol_or_symbols=symbol)
    q = call_with_retry(data_client.get_crypto_latest_quote, req)[symbol]
    bid = float(q.bid_price)
    ask = float(q.ask_price)
    mid = (bid + ask) / 2.0
    return mid, bid, ask

def account_available_usd(trade_client):
    """Conservative available USD for crypto: min(nmbp, cash, bp)."""
    acct = call_with_retry(trade_client.get_account)
    def f(v): 
        try: return float(v)
        except: return 0.0
    cash = f(getattr(acct, "cash", 0.0))
    bp   = f(getattr(acct, "buying_power", cash))
    nmbp = f(getattr(acct, "non_marginable_buying_power", cash))
    available = min(cash, bp, nmbp)
    log(f"Funds → cash={cash:.2f}, nmbp={nmbp:.2f}, bp={bp:.2f}, chosen available={available:.2f}")
    return available

def get_eth_position(trade_client):
    """Fetch ETH position robustly across symbol variants."""
    candidates = [ORDER_SYMBOL, SYMBOL, f"{BASE}/USD", f"{BASE}USD", BASE]
    for key in candidates:
        try:
            pos = call_with_retry(trade_client.get_open_position, symbol_or_asset_id=key)
            return float(pos.qty), float(pos.avg_entry_price)
        except Exception:
            pass
    try:
        for p in call_with_retry(trade_client.get_all_positions):
            sym = getattr(p, "symbol", "") or ""
            if BASE in sym:
                return float(p.qty), float(p.avg_entry_price)
    except Exception:
        pass
    return 0.0, None

def cancel_open_orders(trade_client, symbol_for_filter):
    """Cancel open orders for this symbol to free reserved cash/qty."""
    try:
        req = GetOrdersRequest(status="open", symbols=[symbol_for_filter])
        orders = call_with_retry(trade_client.get_orders, filter=req)
        count = 0
        for o in orders:
            try:
                call_with_retry(trade_client.cancel_order_by_id, o.id); count += 1
            except Exception as e:
                log(f"Cancel error {o.id}: {e}")
        if count: log(f"Canceled {count} open order(s) for {symbol_for_filter}.")
    except Exception as e:
        log(f"List/cancel orders failed: {e}")

# =========================
# ORDER HELPERS
# =========================
def market_buy_notional(trade_client, symbol, dollars):
    req = MarketOrderRequest(
        symbol=symbol,
        notional=round(dollars, 2),
        side=OrderSide.BUY,
        time_in_force=TimeInForce.GTC
    )
    return call_with_retry(trade_client.submit_order, order_data=req)

def market_sell_qty(trade_client, symbol, qty):
    qty = round_down(qty, QTY_STEP)
    if qty <= 0: return None
    req = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.SELL,
        time_in_force=TimeInForce.GTC
    )
    return call_with_retry(trade_client.submit_order, order_data=req)

def limit_buy_qty(trade_client, symbol, qty, limit_price):
    qty = round_down(qty, QTY_STEP)
    limit_price = round_down(limit_price, PRICE_STEP)
    if qty <= 0: return None
    req = LimitOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY,
        limit_price=limit_price,
        time_in_force=TimeInForce.GTC
    )
    return call_with_retry(trade_client.submit_order, order_data=req)

def limit_sell_qty(trade_client, symbol, qty, limit_price):
    qty = round_down(qty, QTY_STEP)
    limit_price = round_down(limit_price, PRICE_STEP)
    if qty <= 0: return None
    req = LimitOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.SELL,
        limit_price=limit_price,
        time_in_force=TimeInForce.GTC
    )
    return call_with_retry(trade_client.submit_order, order_data=req)

def liquidate_all(trade_client, symbol):
    """Best-effort to fully flatten the position (handles partial fills)."""
    for i in range(MAX_LIQUIDATE_ATTEMPTS):
        qty, _ = get_eth_position(trade_client)
        qty = round_down(qty, QTY_STEP)
        if qty <= 0:
            return True
        try:
            market_sell_qty(trade_client, symbol, qty)
            log(f"Liquidate attempt {i+1}: market sell {qty:.3f}")
        except Exception as e:
            log(f"Liquidate attempt {i+1} failed: {e}")
        time.sleep(1.0)
    # final check
    qty, _ = get_eth_position(trade_client)
    return qty <= 0.0

# =========================
# CORE LOGIC
# =========================
def cycle(trade, data, state):
    mid, bid, ask = latest_quote(data, SYMBOL)

    # Re-sync with broker each loop
    live_qty, live_entry = get_eth_position(trade)
    if abs(live_qty - state["position_base"]) > 1e-9:
        state["position_base"] = live_qty
        if live_qty > 0:
            state["entry_price"] = live_entry or state.get("entry_price") or mid
        save_state(state)

    pos   = state["position_base"]
    entry = state["entry_price"]

    # ===== FLAT → BUY =====
    if pos <= 0:
        # Cooldown after an exit if configured
        if state.get("last_exit_ts", 0) > 0 and COOLDOWN_AFTER_EXIT_SEC > 0:
            remaining = (state["last_exit_ts"] + COOLDOWN_AFTER_EXIT_SEC) - time.time()
            if remaining > 0:
                log(f"Cooling down {remaining:.0f}s before next entry…")
                return

        cancel_open_orders(trade, ORDER_SYMBOL)

        available = account_available_usd(trade)
        budget = available * USE_FRAC_CASH * (1.0 - SAFETY_BUFFER_PCT)
        if budget < MIN_USD_ORDER:
            log(f"Skip buy: budget {budget:.2f} < min {MIN_USD_ORDER:.2f}")
            return

        if BUY_ORDER_MODE == "limit":
            # Size from the exact price you send
            limit_px = round_down(ask * 1.0015, PRICE_STEP)
            qty = budget / limit_px
            order = limit_buy_qty(trade, ORDER_SYMBOL, qty, limit_px)
            log(f"LIMIT BUY qty≈{round_down(qty,QTY_STEP):.3f} @ {limit_px:.2f} | order={getattr(order,'id',None)}")
        else:
            order = market_buy_notional(trade, ORDER_SYMBOL, budget)
            log(f"MARKET BUY ${budget:.2f} | order={getattr(order,'id',None)}")

        # Refresh position/entry after fill
        time.sleep(1.0)
        q2, e2 = get_eth_position(trade)
        state["position_base"] = q2
        state["entry_price"]   = e2 or mid
        save_state(state)
        log(f"Position after buy → qty={q2:.3f}, entry={state['entry_price']:.2f}")
        return

    # ===== LONG → MANAGE TP/SL =====
    sl_line = entry * (1 - SL_PCT)
    tp_line = entry * (1 + TP_PCT)

    # Stop-loss first (risk control)
    if mid <= sl_line:
        cancel_open_orders(trade, ORDER_SYMBOL)
        ok = liquidate_all(trade, ORDER_SYMBOL)
        log(("SL EXIT complete" if ok else "SL EXIT partial") + f" (entry {entry:.2f}, mid {mid:.2f})")
        state["position_base"] = 0.0
        state["entry_price"]   = None
        state["last_exit_ts"]  = time.time()
        save_state(state)
        return

    # Take-profit
    if mid >= tp_line:
        cancel_open_orders(trade, ORDER_SYMBOL)
        ok = liquidate_all(trade, ORDER_SYMBOL)
        log(("TP EXIT complete" if ok else "TP EXIT partial") + f" (entry {entry:.2f}, mid {mid:.2f})")

        # Flat
        state["position_base"] = 0.0
        state["entry_price"]   = None
        state["last_exit_ts"]  = time.time()
        save_state(state)

        # Immediate or delayed re-entry to COMPOUND (cooldown handled at top)
        return

    # Hold status
    log(f"Holding {state['position_base']:.3f} {BASE} | entry {entry:.2f} | mid {mid:.2f} | TP {tp_line:.2f} | SL {sl_line:.2f}")

def main():
    trade, data, mode = make_clients()
    state = load_state()
    while True:
        try:
            cycle(trade, data, state)
        except Exception as e:
            log(f"Error: {e}")
            traceback.print_exc()
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
