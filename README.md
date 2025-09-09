# ETH / Alpaca Compounding Bot (Render + GitHub)
- Trades ETH/USD only
- +4% take-profit, -3% stop-loss
- Sells at TP, then immediately re-buys to compound
- Starts in paper mode; flip to live later

## Deploy on Render
1) Create a Background Worker from this repo.
2) Add environment variables (see render.yaml).
3) Set ALPACA_MODE=paper and add paper API key/secret.
4) Deploy and watch Logs.
