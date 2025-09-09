# ETHUSD Compounding Bot (Alpaca + Render)

**What it does**
- Trades **ETH/USD** only
- +4% take-profit, −3% stop-loss (configurable)
- Sells at TP/SL, then re-enters to **compound**
- Sizes from **available USD** with **2% headroom**
- Default **market orders** to avoid “insufficient balance”
- Cancels open orders before new ones, retries transient API errors
- 24/7 on Render Background Worker

## Deploy on Render
1) Push this repo to GitHub.
2) In Render: **New → Background Worker → Connect repo** (Docker auto-detected).
3) Add env vars (see `render.yaml`). Set `ALPACA_MODE=paper` and your Paper API keys.
4) **Create Worker** → watch **Logs**.

## Flip to live (later)
- Change `ALPACA_MODE=live`, swap in **Live** keys → Redeploy.

## Quick tuning
- Use less cash: `USE_FRACTION_OF_CASH=0.10`
- Slower loop: `POLL_SECONDS=30`
- Faster demo: temporarily set `TP_PCT=0.001` to see TP/compound, then restore.

## Safety
- This is example code; crypto is volatile. Paper trade first.
