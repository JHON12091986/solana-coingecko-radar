# Solana Long-Tail Alpha Radar

Real-time **Solana ecosystem liquidity anomaly, volume velocity, and long-tail opportunity scanner** built with **Python + FastAPI** and powered by the **CoinGecko Analyst API**.

## Features
- **Long-Tail Alpha Score (0–100):** Ranks Solana tokens by Volume-to-Market-Cap velocity, micro/mid-cap liquidity surges, and multi-timeframe momentum (\1h\, \24h\, \7d\).
- **Actionable Signal Tagging:** Automatically flags \VOLUME SURGE\, \LONG-TAIL GEM\, \BREAKOUT MOMENTUM\, and \CAPITULATION / REVERSAL WATCH\.
- **Zero-Bloat REST API & CSV Export:** OpenAPI docs at \/docs\, JSON feed at \/api/radar\, trending tracker at \/api/trending\, and one-click CSV download at \/api/export.csv\.
- **Smart In-Memory Caching:** Respects API rate limits while keeping latency ultra-low.

## Quick Start
\\\ash
pip install -r requirements.txt
uvicorn radar:app --reload
\\\
Set \CG_PRO_API_KEY\ in your \.env\ file (never commit \.env\).
