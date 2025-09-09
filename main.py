import os, time, json, math, traceback
from datetime import datetime, timezone
from dotenv import load_dotenv

# Alpaca SDK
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
SYMBOL        = os.getenv("SYMBOL", "ETH/USD")           # one asset only
TP_PCT        = float(os.getenv("TP_PCT", "0.04"))       # +4% TP
SL_PCT        = float(os.getenv("SL_PCT", "0.03"))       # -3% SL
POLL_SECONDS  = int(os.getenv("POLL_SECONDS", "10"))
USE_FRAC_CASH = float(os.getenv("USE_FRACTION_OF_CASH", "1.0"))   # 0<x<=1
MIN_USD_ORDER = float(os.getenv("MIN_USD_ORDER", "10"))           # <-- keep exact name
SAFETY_BUFFER_PCT = float(os.getenv("SAFETY_BUFFER_PCT", "0.02")) # 2% headroom

# Default to market orders (safest for balance errors). You can switch to "limit".
BUY_ORDER_MODE  = os.getenv("BUY_ORDER_MODE",  "market").lower()
SELL_ORDER_MODE = os.getenv("SELL_ORDER_MODE", "market").lower()

# Rounding steps (only relevant if you use limit/qty)
QTY_STEP   = float(os.getenv("ETH_QTY_STEP", "0.001"))
PRICE_STEP = float(os.getenv("ETH_PRICE_STEP", "0.1"))

STATE_PATH = "state.json"
BASE = SYMBOL.split("/")[0] if "/" in SYMBOL else SYMBOL

assert 0 < TP_PCT < 1 and 0 < SL_PCT < 1
assert 0 < USE_FRAC_CASH <= 1.0
assert 0 <= SAFETY_BUFFER_PCT < 0.1

# =========================
# UTILS
# =========================
def log(msg: str):
    print(f"[{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}] {msg}", flush=True)

def load_state():
    try:
        with open(STATE_PATH, "r") as f:
            return json.load(f)
    except:
        return {"position_base": 0.0, "entry_price": None}

def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)

def round_down(x, step):
    return math.floor(x / step) * step

# =========================
# ALPACA CLIENTS / DATA
# =========================
def make_clients():
    load_dotenv()
    api_key = os.getenv("ALPACA_API_KEY")
    api_sec = os.getenv("ALPACA_API_SECRET")
    mode    = os.getenv("ALPACA_MODE", "paper").lower()  # 'paper' or 'live'
    trade   = TradingClient(api_key, api_sec, paper=(mode == "paper"))
    data    = CryptoHistoricalDataClient()
    return trade, data, mode

def latest_quote(data_client, symbol):
    req = CryptoLatestQuoteRequest(symbol_or_symbols=symbol)
    q = data_client.get_crypto_latest_quote(req)[symbol]
    bid = float(q.bid_price)
    ask = float(q.ask_price)
    mid = (bid + ask) / 2.0
    return mid, bid, ask

def account_available_usd(trade_client):
    """Conservative available USD for crypto: min(nmbp, cash, bp)."""
    acct = trade_client.get_account()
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
    """Fetch ETH position robustly."""
    candidates = [f"{BASE}/USD", f"{BASE}USD", BASE]
    for key in candidates:
        try:
            pos = trade_client.get_open_position(symbol_or_asset_id=key)
            return float(pos.qty), float(pos.avg_entry_price)
        except Exception:
            pass
    try:
        for p in trade_client.get_all_positions():
            sym = getattr(p, "symbol", "") or ""
            if BASE in sym:
                return float(p.qty), float(p.avg_entry_price)
    except Exception:
        pass
    return 0.0, None

def cancel_open_orders(trade_client, symbol):
    """Cancel open orders for this symbol to free reserved cash/qty."""
    try:
        req = GetOrdersRequest(status="open", symbols=[symbol])
        orders = trade_client.get_orders(filter=req)
        count = 0
        for o in orders:
            try:
                trade_client.cancel_order_by_id(o.id); count += 1
            except Exception as e:
                log(f"Cancel error {o.id}: {e}")
        if count: log(f"Canceled {count} open order(s) for {symbol}.")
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
    return trade_client.submit_order(order_data=req)

def market_sell_qty(trade_client, symbol, qty):
    qty = round_down(qty, QTY_STEP)
    if qty <= 0: return None
    req = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.SELL,
        time_in_force=TimeInForce.GTC
    )
    return trade_client.submit_order(order_data=req)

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
    return trade_client.submit_order(order_data=req)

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
    return trade_client.submit_order(order_data=req)

# =========================
# CORE LOGIC
# =========================
def cycle(trade, data, state):
    mid, bid, ask = latest_quote(data, SYMBOL)

    # Re-sync with broker each loop
    live_qty, live_entry = get_eth_position(trade)
    if abs(live_qty - state["position_base"]) > 1e-9:
        state["position_base"] = live_qty
        if live_qty > 0 and state["entry_price"] is None:
            state["entry_price"] = live_entry or mid
            log("Resynced: entry set from broker.")
        save_state(state)

    pos   = state["position_base"]
    entry = state["entry_price"]

    # ===== FLAT → BUY =====
    if pos <= 0:
        cancel_open_orders(trade, SYMBOL)
        available = account_available_usd(trade)
        budget = available * USE_FRAC_CASH * (1.0 - SAFETY_BUFFER_PCT)

        if budget < MIN_USD_ORDER:
            log(f"Skip buy: budget {budget:.2f} < min {MIN_USD_ORDER:.2f}")
            return

        if BUY_ORDER_MODE == "limit":
            # If you prefer limits, size from the price you actually send.
            limit_px = round_down(ask * 1.0015, PRICE_STEP)
            qty = budget / limit_px
            order = limit_buy_qty(trade, SYMBOL, qty, limit_px)
            log(f"LIMIT BUY qty≈{round_down(qty,QTY_STEP):.3f} @ {limit_px:.2f} | order={getattr(order,'id',None)}")
        else:
            order = market_buy_notional(trade, SYMBOL, budget)
            log(f"MARKET BUY ${budget:.2f} | order={getattr(order,'id',None)}")

        time.sleep(1.0)  # let fills register
        q2, e2 = get_eth_position(trade)
        state["position_base"] = q2
        state["entry_price"]   = e2 or mid
        save_state(state)
        log(f"Position after buy → qty={q2:.3f}, entry={state['entry_price']:.2f}")
        return

    # ===== LONG → MANAGE TP/SL =====
    sl_line = entry * (1 - SL_PCT)
    tp_line = entry * (1 + TP_PCT)

    # Stop-loss
    if mid <= sl_line:
        cancel_open_orders(trade, SYMBOL)
        qty = state["position_base"]
        if SELL_ORDER_MODE == "limit":
            px = round_down(bid * 0.9985, PRICE_STEP)
            order = limit_sell_qty(trade, SYMBOL, qty, px)
            log(f"SL LIMIT SELL {round_down(qty,QTY_STEP):.3f} @ {px:.2f} | order={getattr(order,'id',None)}")
        else:
            order = market_sell_qty(trade, SYMBOL, qty)
            log(f"SL MARKET SELL {round_down(qty,QTY_STEP):.3f} | order={getattr(order,'id',None)}")

        state["position_base"] = 0.0
        state["entry_price"]   = None
        save_state(state)
        return

    # Take-profit (then compound)
    if mid >= tp_line:
        cancel_open_orders(trade, SYMBOL)
        qty = state["position_base"]
        if SELL_ORDER_MODE == "limit":
            px = round_down(bid * 0.9985, PRICE_STEP)
            order = limit_sell_qty(trade, SYMBOL, qty, px)
            log(f"TP LIMIT SELL {round_down(qty,QTY_STEP):.3f} @ {px:.2f} | order={getattr(order,'id',None)}")
        else:
            order = market_sell_qty(trade, SYMBOL, qty)
            log(f"TP MARKET SELL {round_down(qty,QTY_STEP):.3f} | order={getattr(order,'id',None)}")

        state["position_base"] = 0.0
        state["entry_price"]   = None
        save_state(state)

        # Immediate re-entry to compound
        time.sleep(1.0)
        available = account_available_usd(trade)
        budget2 = available * USE_FRAC_CASH * (1.0 - SAFETY_BUFFER_PCT)
        if budget2 >= MIN_USD_ORDER:
            if BUY_ORDER_MODE == "limit":
                limit_px2 = round_down(latest_quote(data, SYMBOL)[2] * 1.0015, PRICE_STEP)
                qty2 = budget2 / limit_px2
                order2 = limit_buy_qty(trade, SYMBOL, qty2, limit_px2)
                log(f"COMPOUND LIMIT BUY qty≈{round_down(qty2,QTY_STEP):.3f} @ {limit_px2:.2f} | order={getattr(order2,'id',None)}")
            else:
                order2 = market_buy_notional(trade, SYMBOL, budget2)
                log(f"COMPOUND MARKET BUY ${budget2:.2f} | order={getattr(order2,'id',None)}")

            time.sleep(1.0)
            q3, e3 = get_eth_position(trade)
            state["position_base"] = q3
            state["entry_price"]   = e3 or mid
            save_state(state)
            log(f"Position after compound → qty={q3:.3f}, entry={state['entry_price']:.2f}")
        else:
            log(f"Skip compound: budget {budget2:.2f} < min {MIN_USD_ORDER:.2f}")
        return

    # Hold
    log(f"Holding {state['position_base']:.3f} {BASE} | entry {entry:.2f} | mid {mid:.2f} | TP {tp_line:.2f} | SL {sl_line:.2f}")

def main():
    trade, data, mode = make_clients()
    state = load_state()
    log(f"Bot online | {SYMBOL} | MODE={mode.upper()} | TP=+{TP_PCT*100:.1f}% | SL=-{SL_PCT*100:.1f}% "
        f"| BUY={BUY_ORDER_MODE.upper()} | SELL={SELL_ORDER_MODE.upper()} | SAFETY={SAFETY_BUFFER_PCT*100:.1f}%")
    while True:
        try:
            cycle(trade, data, state)
        except Exception as e:
            log(f"Error: {e}")
            traceback.print_exc()
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
