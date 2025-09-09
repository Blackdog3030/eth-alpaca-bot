import os, time, json, math, traceback
from datetime import datetime, timezone
from dotenv import load_dotenv

# Alpaca SDK
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import (
    LimitOrderRequest,
    MarketOrderRequest,
    GetOrdersRequest,
)
from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoLatestQuoteRequest

# =========================
# ENV / STRATEGY SETTINGS
# =========================
SYMBOL        = os.getenv("SYMBOL", "ETH/USD")          # trade one asset only
TP_PCT        = float(os.getenv("TP_PCT", "0.04"))      # +4% take-profit
SL_PCT        = float(os.getenv("SL_PCT", "0.03"))      # -3% stop-loss
POLL_SECONDS  = int(os.getenv("POLL_SECONDS", "10"))
USE_FRAC_CASH = float(os.getenv("USE_FRACTION_OF_CASH", "1.0"))  # 0 < x <= 1
MIN_USD_O
