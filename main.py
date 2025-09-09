import os, time, json, math, traceback
from datetime import datetime, timezone
from dotenv import load_dotenv

# Alpaca SDK
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, GetOrdersRequest
from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoLatestQuoteRequest

# ---------- CONFIG (env) ----------
SYMBOL        = os.getenv("SYMBOL", "ETH/USD")           # one asset only
TP_PCT        = float(os.getenv("TP_PCT", "0.04"))       # +4% take-profit
SL_PCT        = float(os.getenv("SL_PCT", "0.03"))       # -3% stop-loss
SLIP_BPS      = float(os.getenv("SLIPPAGE_BPS", "15"))   # 0.15% limit padding
POLL_SECONDS  = int(os.getenv("POLL_SECONDS", "10"))
USE_FRAC_CASH = float(os.getenv("USE_FRACTION_OF_CASH", "1.0"))  # 0<x≤1
MIN_USD_ORDER = float(os.getenv("MIN_USD_ORDER", "10"))
SAFETY_BUFFER_PCT = float(os.getenv("SAFETY_BUFFER_PCT", "0.02"))  # 2% headroom

# Alpaca ETH increments (safe defaults; adjust if your account differs)
QTY_STEP   = float(os.getenv("ETH_QTY_STEP", "0.001"))  # min qty step
PRICE_STEP = float(os.getenv("ETH_PRICE_STEP", "0.1"))  # price tick

STATE_PATH = "state.json"

assert 0 < TP_PCT < 1 and 0 < SL_PCT < 1
assert 0 < USE_FRAC_CASH <= 1.0
assert 0 <= SAFETY_BUFFER_PCT < 0.1

# ---------- Utils ----------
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

def price_with_slip(px, bps, side):
    return px * (1 + bps/10000.0) if side == "buy" else px * (1 - bps/10000.0)

# ---------- Alpaca setup ----------
def make_clients():
    load_dotenv()
    api_key = os.getenv("ALPACA_API_KEY")
    api_sec = os.getenv("ALPACA_API_SECRET")
    mode    = os.getenv("ALPACA_MODE", "paper")  # 'paper' or 'live'
    paper   = (mode.lower() == "paper")

    trade = TradingClient(api_key, api_sec, paper=paper)
    data  = CryptoHistoricalDataClient()  # latest quotes
    return trade, data, paper

def get_latest_quote(data_client, symbol):
    req = CryptoLatestQuoteRequest(symbol_or_symbols=symbol)
    q = data_client.get_crypto_latest_quote(req)[symbol]
    bid = float(q.bid_price)
    ask = float(q.ask_price)
    mid = (bid + ask) / 2.0
    return mid, bid, ask

def account_cash(trade_client):
    acct = trade_client.get_account()
    return float(acct.cash)

def get_eth_position(trade_client, symbol):
    base = symbol.split("/")[0]  # "ETH"
    try:
        pos = trade_client.get_open_position(symbol_or_asset_id=base)
        qty = float(pos.qty)
        entry = float(pos.avg_entry_price)
        return qty, entry
    except Exception:
        return 0.0, None

def cancel_open_orders_for_symbol(trade_client, symbol):
    """Cancel any open orders for this symbol to free reserved cash."""
    try:
        req = GetOrdersRequest(status="open", symbols=[symbol])
        orders = trade_client.get_orders(filter=req)
        count = 0
        for o in orders:
            try:
                trade_client.cancel_order_by_id(o.id)
                count += 1
            except Exception as e:
                log(f"Cancel error for {o.id}: {e}")
        if count:
            log(f"Canceled {count} open order(s) for {symbol}.")
    except Exception as e:
        log(f"Could not list/cancel open orders: {e}")

def submit_limit(trade_client, symbol, side, qty, limit_price):
    qty         = round_down(qty, QTY_STEP)
    limit_price = round_down(limit_price, PRICE_STEP)
    if qty <= 0:
        return None
    req = LimitOrderRequest(
        symbol=symbol,
        qty=qty,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        limit_price=limit_price,
        time_in_force=TimeInForce.GTC
    )
    return trade_client.submit_order(order_data=req)

# Optional: market order helper (unused by default)
def submit_market_notional(trade_client, symbol, side, notional_usd):
    req = MarketOrderRequest(
        symbol=symbol,
        notional=round(notional_usd, 2),
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.GTC
    )
    return trade_client.submit_order(order_data=req)

# ---------- Core loop ----------
def cycle(trade, data, state):
    mid, bid, ask = get_latest_quote(data, SYMBOL)

    # Resync from broker
    live_qty, live_entry = get_eth_position(trade, SYMBOL)
    if abs(live_qty - state["position_base"]) > 1e-9:
        state["position_base"] = live_qty
        if live_qty > 0 and state["entry_price"] is None:
            state["entry_price"] = live_entry or mid
            log("Resynced: set entry from broker.")

    pos   = state["position_base"]
    entry = state["entry_price"]

    # Flat -> BUY
    if pos <= 0:
        # Always clear any stale open orders before sizing a new one
        cancel_open_orders_for_symbol(trade, SYMBOL)

        cash = account_cash(trade)
        # Headroom to avoid overspend + use the same price we will send
        limit_px = round_down(price_with_slip(ask, SLIP_BPS, "buy"), PRICE_STEP)
        budget = cash * USE_FRAC_CASH * (1.0 - SAFETY_BUFFER_PCT)

        if budget < MIN_USD_ORDER:
            log(f"Not enough USD to buy (have {cash:.2f}, budget {budget:.2f}, need ≥ {MIN_USD_ORDER:.2f}).")
            return

        qty = round_down(budget / limit_px, QTY_STEP)
        if qty <= 0:
            log("Qty rounded to 0; waiting.")
            return

        order = submit_limit(trade, SYMBOL, "buy", qty, limit_px)
        state["position_base"] = qty
        state["entry_price"]   = limit_px
        save_state(state)
        log(f"BUY {qty:.3f} ETH @ {limit_px:.2f} | order={getattr(order,'id',None)}")
        return

    # Long -> manage TP/SL
    sl_line = entry * (1 - SL_PCT)
    tp_line = entry * (1 + TP_PCT)

    if mid <= sl_line:
        cancel_open_orders_for_symbol(trade, SYMBOL)
        qty = round_down(state["position_base"], QTY_STEP)
        px  = round_down(price_with_slip(bid, SLIP_BPS, "sell"), PRICE_STEP)
        order = submit_limit(trade, SYMBOL, "sell", qty, px)
        log(f"SL SELL {qty:.3f} ETH @ {px:.2f} (entry {entry:.2f}) | order={getattr(order,'id',None)}")
        state["position_base"] = 0.0
        state["entry_price"]   = None
        save_state(state)
        return

    if mid >= tp_line:
        cancel_open_orders_for_symbol(trade, SYMBOL)
        qty = round_down(state["position_base"], QTY_STEP)
        px  = round_down(price_with_slip(bid, SLIP_BPS, "sell"), PRICE_STEP)
        order = submit_limit(trade, SYMBOL, "sell", qty, px)
        log(f"TP SELL {qty:.3f} ETH @ {px:.2f} (entry {entry:.2f}) | order={getattr(order,'id',None)}")

        state["position_base"] = 0.0
        state["entry_price"]   = None
        save_state(state)

        time.sleep(1.0)
        # Re-enter (compound)
        cash_after = account_cash(trade)
        limit_px2  = round_down(price_with_slip(ask, SLIP_BPS, "buy"), PRICE_STEP)
        budget2    = cash_after * USE_FRAC_CASH * (1.0 - SAFETY_BUFFER_PCT)

        if budget2 < MIN_USD_ORDER:
            log(f"Skip re-entry; USD too low (cash {cash_after:.2f}, budget {budget2:.2f}).")
            return

        qty2 = round_down(budget2 / limit_px2, QTY_STEP)
        if qty2 > 0:
            order2 = submit_limit(trade, SYMBOL, "buy", qty2, limit_px2)
            state["position_base"] = qty2
            state["entry_price"]   = limit_px2
            save_state(state)
            log(f"COMPOUND BUY {qty2:.3f} ETH @ {limit_px2:.2f} | order={getattr(order2,'id',None)}")
        else:
            log("Re-entry qty rounded to 0; waiting.")
        return

    log(f"Holding {state['position_base']:.3f} ETH | entry {entry:.2f} | mid {mid:.2f} | TP {tp_line:.2f} | SL {sl_line:.2f}")

def main():
    trade, data, paper = make_clients()
    state = load_state()
    log(f"Bot online | SYMBOL={SYMBOL} | MODE={'paper' if paper else 'live'} "
        f"| TP=+{TP_PCT*100:.1f}% | SL=-{SL_PCT*100:.1f}% | SAFETY={SAFETY_BUFFER_PCT*100:.1f}%")
    while True:
        try:
            cycle(trade, data, state)
        except Exception as e:
            log(f"Error: {e}")
            traceback.print_exc()
        time.sleep(POLL_SECONDS)

if __name__ == "__main__":
    main()
