import os
import time
import csv
import io
import statistics
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse

load_dotenv(override=True)

CG_PRO_API_KEY = os.getenv("CG_PRO_API_KEY", "").strip()
CG_BASE_URL = os.getenv("CG_BASE_URL", "https://pro-api.coingecko.com/api/v3").rstrip("/")
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "60"))

# Activos pegados a fiat, BTC o ETH/SOL wrapped que distorsionan el análisis Long-Tail
EXCLUDED_SYMBOLS = {
    "USDT", "USDC", "USD1", "USDG", "USDS", "USDE", "PYUSD", "USDGO", "AUSD",
    "EURC", "EURCV", "SOFID", "FDUSD", "DAI", "TUSD", "USDP",
    "WSOL", "JITOSOL", "BBSOL", "MSOL", "BSOL", "INF",
    "WBTC", "CBBTC", "TBTC", "ETH", "WETH", "PAXG", "XAUT"
}

app = FastAPI(
    title="Solana Long-Tail Alpha Radar",
    description="Institutional-grade Solana ecosystem liquidity anomaly, volume velocity & long-tail opportunity scanner powered by CoinGecko Analyst API.",
    version="2.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_CACHE: Dict[str, Dict[str, Any]] = {}


def _get_headers() -> Dict[str, str]:
    if not CG_PRO_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="Falta configurar CG_PRO_API_KEY en el archivo .env o variables de entorno.",
        )
    return {
        "Accept": "application/json",
        "x-cg-pro-api-key": CG_PRO_API_KEY,
    }


async def cg_get(endpoint: str, params: Optional[Dict[str, Any]] = None, ttl: int = CACHE_TTL_SECONDS) -> Any:
    cache_key = f"{endpoint}:{sorted((params or {}).items())}"
    now = time.time()

    if cache_key in _CACHE and (now - _CACHE[cache_key]["ts"]) < ttl:
        return _CACHE[cache_key]["data"]

    url = f"{CG_BASE_URL}{endpoint}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_get_headers(), params=params)
        if resp.status_code == 429:
            if cache_key in _CACHE:
                return _CACHE[cache_key]["data"]
            raise HTTPException(status_code=429, detail="Rate limit alcanzado en CoinGecko API.")
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=resp.status_code,
                detail=f"Error CoinGecko ({resp.status_code}): {resp.text[:200]}",
            )
        data = resp.json()

    _CACHE[cache_key] = {"ts": now, "data": data}
    return data


def compute_long_tail_signals(coin: Dict[str, Any]) -> Dict[str, Any]:
    mcap = float(coin.get("market_cap") or 0)
    vol_24h = float(coin.get("total_volume") or 0)
    price = float(coin.get("current_price") or 0)
    chg_1h = float(coin.get("price_change_percentage_1h_in_currency") or 0)
    chg_24h = float(coin.get("price_change_percentage_24h_in_currency") or coin.get("price_change_percentage_24h") or 0)
    chg_7d = float(coin.get("price_change_percentage_7d_in_currency") or 0)
    ath_chg = float(coin.get("ath_change_percentage") or 0)
    rank = coin.get("market_cap_rank") or 9999

    vol_mcap_ratio = (vol_24h / mcap) if mcap > 0 else 0.0

    # 1. Puntaje de Liquidez / Velocidad de Volumen (hasta 45 pts)
    # Capamos el ratio efectivo en 2.0 (200%) para que anomalías extremas no distorsionen el ranking
    effective_ratio = min(vol_mcap_ratio, 2.0)
    liq_score = min(45.0, (effective_ratio / 0.45) * 45.0)

    # 2. Puntaje Long-Tail (hasta 25 pts)
    if mcap <= 0:
        tail_score = 5.0
        segment = "Unreported MCap"
    elif mcap < 150_000_000:
        segment = "Long-Tail (<$150M)"
        if vol_24h < 250_000:
            tail_score = 6.0
        elif mcap < 15_000_000:
            tail_score = 25.0
        else:
            tail_score = 22.0
    elif mcap < 1_000_000_000:
        segment = "Mid Cap"
        tail_score = 13.0
    else:
        segment = "Large Cap"
        tail_score = 7.0

    # 3. Puntaje de Momentum Saludable (hasta 20 pts)
    momentum_raw = (chg_1h * 1.5) + (chg_24h * 0.6) + (chg_7d * 0.2)
    momentum_score = max(0.0, min(20.0, 10.0 + (momentum_raw / 3.0)))

    # 4. Margen de Descuento desde ATH (hasta 10 pts)
    discount_score = min(10.0, abs(min(0.0, ath_chg)) / 10.0)

    # Penalización suave si el ratio supera 1000% (posible wash trading o micro-cap ilíquido)
    wash_penalty = 12.0 if vol_mcap_ratio > 10.0 else 0.0
    alpha_score = round(max(1.0, min(99.9, liq_score + tail_score + momentum_score + discount_score - wash_penalty)), 1)

    tags: List[str] = []
    if vol_mcap_ratio > 10.0:
        tags.append("EXTREME TURNOVER / WASH WATCH")
    elif vol_mcap_ratio >= 0.35:
        tags.append("VOLUME SURGE")
    elif vol_mcap_ratio >= 0.15:
        tags.append("HIGH LIQUIDITY")

    if 0 < mcap < 150_000_000 and vol_24h >= 1_000_000 and vol_mcap_ratio <= 10.0:
        tags.append("LONG-TAIL GEM")

    if chg_1h > 2.0 and chg_24h > 5.0:
        tags.append("BREAKOUT MOMENTUM")
    elif chg_24h < -10.0 and vol_mcap_ratio >= 0.20:
        tags.append("CAPITULATION / REVERSAL")

    if not tags:
        tags.append("STEADY FLOW")

    return {
        "id": coin.get("id"),
        "symbol": (coin.get("symbol") or "").upper(),
        "name": coin.get("name"),
        "image": coin.get("image"),
        "rank": rank,
        "price": price,
        "market_cap": mcap,
        "volume_24h": vol_24h,
        "vol_mcap_ratio": round(vol_mcap_ratio * 100, 2),
        "change_1h": round(chg_1h, 2),
        "change_24h": round(chg_24h, 2),
        "change_7d": round(chg_7d, 2),
        "ath_change_pct": round(ath_chg, 2),
        "alpha_score": alpha_score,
        "segment": segment,
        "signals": tags,
        "sparkline": (coin.get("sparkline_in_7d") or {}).get("price", [])[-24:],
    }


@app.get("/api/health")
async def health_check():
    ping = await cg_get("/ping", ttl=15)
    return {
        "status": "ok",
        "service": "Solana Long-Tail Alpha Radar",
        "coingecko_status": ping.get("gecko_says", "connected"),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/radar")
async def get_solana_radar(
    limit: int = Query(80, ge=10, le=150),
    min_volume: float = Query(250000, ge=0),
    only_long_tail: bool = Query(False),
    exclude_stables_wrapped: bool = Query(True),
    sort_by: str = Query("alpha_score", pattern="^(alpha_score|vol_mcap_ratio|volume_24h|change_24h)$"),
):
    params = {
        "vs_currency": "usd",
        "category": "solana-ecosystem",
        "order": "volume_desc",
        "per_page": limit,
        "page": 1,
        "sparkline": "true",
        "price_change_percentage": "1h,24h,7d",
    }

    raw_coins = await cg_get("/coins/markets", params=params, ttl=CACHE_TTL_SECONDS)

    analyzed: List[Dict[str, Any]] = []
    for c in raw_coins:
        sym = (c.get("symbol") or "").upper()
        vol = float(c.get("total_volume") or 0)
        mcap = float(c.get("market_cap") or 0)

        if exclude_stables_wrapped and sym in EXCLUDED_SYMBOLS:
            continue
        if vol < min_volume:
            continue
        if only_long_tail and (mcap <= 0 or mcap >= 150_000_000):
            continue

        analyzed.append(compute_long_tail_signals(c))

    analyzed.sort(key=lambda x: x.get(sort_by, 0), reverse=True)

    total_vol = sum(x["volume_24h"] for x in analyzed)
    total_mcap = sum(x["market_cap"] for x in analyzed)
    valid_ratios = [x["vol_mcap_ratio"] for x in analyzed if 0 < x["vol_mcap_ratio"] <= 1000]
    median_ratio = round(statistics.median(valid_ratios), 2) if valid_ratios else 0.0

    top_gem = next(
        (x for x in analyzed if 0 < x["market_cap"] < 150_000_000 and x["vol_mcap_ratio"] <= 1000),
        analyzed[0] if analyzed else None,
    )

    return {
        "meta": {
            "ecosystem": "Solana",
            "source": "CoinGecko Analyst API v3",
            "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
            "count": len(analyzed),
            "cache_ttl_sec": CACHE_TTL_SECONDS,
        },
        "kpis": {
            "tracked_volume_24h": round(total_vol, 2),
            "tracked_market_cap": round(total_mcap, 2),
            "median_vol_mcap_ratio_pct": median_ratio,
            "top_long_tail_gem": top_gem,
        },
        "tokens": analyzed,
    }


@app.get("/api/alpha-brief")
async def get_alpha_brief():
    """Endpoint estructurado para AI Agents / Trading Bots con las mejores oportunidades del momento."""
    radar = await get_solana_radar(limit=80, min_volume=250000, only_long_tail=True, exclude_stables_wrapped=True)
    top_3 = radar["tokens"][:3]
    highlights = [
        f"{t['symbol']} ({t['name']}): Alpha Score {t['alpha_score']}/100, Vol/MCap {t['vol_mcap_ratio']}%, 24h {t['change_24h']}%, Signals: {', '.join(t['signals'])}"
        for t in top_3
    ]
    return {
        "timestamp_utc": radar["meta"]["updated_at_utc"],
        "market_summary": f"Scanning {radar['meta']['count']} native Solana long-tail assets. Median Vol/MCap velocity is {radar['kpis']['median_vol_mcap_ratio_pct']}%.",
        "top_opportunities": top_3,
        "agent_prompt_context": highlights,
    }


@app.get("/api/export.csv")
async def export_radar_csv(
    min_volume: float = Query(250000, ge=0),
    only_long_tail: bool = Query(False),
    exclude_stables_wrapped: bool = Query(True),
):
    radar = await get_solana_radar(
        limit=100,
        min_volume=min_volume,
        only_long_tail=only_long_tail,
        exclude_stables_wrapped=exclude_stables_wrapped,
        sort_by="alpha_score",
    )
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Rank", "Symbol", "Name", "Segment", "Alpha_Score", "Price_USD",
        "Market_Cap_USD", "Volume_24h_USD", "Vol_MCap_Ratio_Pct",
        "Change_1h_Pct", "Change_24h_Pct", "Change_7d_Pct", "Signals"
    ])
    for t in radar["tokens"]:
        writer.writerow([
            t["rank"], t["symbol"], t["name"], t["segment"], t["alpha_score"],
            t["price"], t["market_cap"], t["volume_24h"], t["vol_mcap_ratio"],
            t["change_1h"], t["change_24h"], t["change_7d"], " | ".join(t["signals"])
        ])
    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=solana_long_tail_radar.csv"},
    )


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Solana Long-Tail Alpha Radar | CoinGecko × Superteam</title>
  <style>
    :root {
      --bg: #090d16;
      --card: #111827;
      --card-border: #1f2937;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --sol-green: #14f195;
      --sol-purple: #9945ff;
      --cg-lime: #8dc63f;
      --danger: #f87171;
      --warn: #fbbf24;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: radial-gradient(circle at top right, #161b33 0%, var(--bg) 55%);
      color: var(--text);
      min-height: 100vh;
      padding: 24px;
    }
    .container { max-width: 1320px; margin: 0 auto; }
    header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 16px; margin-bottom: 24px; padding-bottom: 18px; border-bottom: 1px solid var(--card-border);
    }
    .title-group h1 {
      font-size: 1.65rem; font-weight: 800;
      background: linear-gradient(90deg, var(--sol-green), #60a5fa, var(--sol-purple));
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    }
    .title-group p { color: var(--muted); font-size: 0.9rem; margin-top: 4px; }
    .badges { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .badge {
      background: rgba(20, 241, 149, 0.1); border: 1px solid rgba(20, 241, 149, 0.35);
      color: var(--sol-green); padding: 6px 12px; border-radius: 999px; font-size: 0.78rem; font-weight: 600;
    }
    .badge.cg {
      background: rgba(141, 198, 63, 0.12); border-color: rgba(141, 198, 63, 0.4); color: var(--cg-lime);
    }
    .kpis {
      display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
      gap: 16px; margin-bottom: 22px;
    }
    .kpi-card {
      background: var(--card); border: 1px solid var(--card-border); border-radius: 14px; padding: 16px 18px;
    }
    .kpi-label { color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.05em; }
    .kpi-value { font-size: 1.45rem; font-weight: 700; margin-top: 6px; }
    .kpi-sub { font-size: 0.8rem; color: var(--sol-green); margin-top: 4px; }
    .controls {
      display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
      background: var(--card); border: 1px solid var(--card-border); padding: 14px 16px;
      border-radius: 12px; margin-bottom: 18px;
    }
    .control-left, .control-right { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
    label { font-size: 0.85rem; color: #e5e7eb; display: flex; align-items: center; gap: 6px; cursor: pointer; }
    select, input[type="number"], button, a.btn {
      background: #0b1120; color: var(--text); border: 1px solid #374151;
      padding: 8px 12px; border-radius: 8px; font-size: 0.85rem; text-decoration: none;
    }
    button.primary {
      background: linear-gradient(90deg, #10b981, #059669); border: none; font-weight: 600; cursor: pointer;
    }
    button.primary:hover { filter: brightness(1.1); }
    a.btn:hover { border-color: var(--sol-green); }
    .table-wrap {
      background: var(--card); border: 1px solid var(--card-border); border-radius: 14px;
      overflow-x: auto;
    }
    table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
    th {
      text-align: left; padding: 13px 14px; color: var(--muted); font-weight: 600;
      border-bottom: 1px solid var(--card-border); white-space: nowrap;
    }
    td { padding: 12px 14px; border-bottom: 1px solid rgba(31, 41, 55, 0.6); white-space: nowrap; }
    tr:hover { background: rgba(255, 255, 255, 0.02); }
    .token-cell { display: flex; align-items: center; gap: 10px; }
    .token-cell img { width: 26px; height: 26px; border-radius: 50%; }
    .sym { font-weight: 700; }
    .name { color: var(--muted); font-size: 0.8rem; }
    .score-pill {
      display: inline-block; padding: 4px 10px; border-radius: 999px; font-weight: 700; font-size: 0.82rem;
      background: rgba(20, 241, 149, 0.15); color: var(--sol-green); border: 1px solid rgba(20, 241, 149, 0.35);
    }
    .score-mid { background: rgba(251, 191, 36, 0.14); color: var(--warn); border-color: rgba(251, 191, 36, 0.35); }
    .sig-tag {
      display: inline-block; padding: 3px 8px; border-radius: 6px; font-size: 0.72rem; font-weight: 600;
      background: rgba(153, 69, 255, 0.16); color: #d8b4fe; border: 1px solid rgba(153, 69, 255, 0.35);
      margin-right: 4px;
    }
    .sig-warn { background: rgba(248, 113, 113, 0.15); color: #fca5a5; border-color: rgba(248, 113, 113, 0.35); }
    .pos { color: var(--sol-green); font-weight: 600; }
    .neg { color: var(--danger); font-weight: 600; }
    .footer-note { margin-top: 16px; color: var(--muted); font-size: 0.8rem; text-align: right; }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>Solana Long-Tail Alpha Radar</h1>
        <p>Liquidity Anomaly, Volume Velocity & Long-Tail Opportunity Scanner on Solana</p>
      </div>
      <div class="badges">
        <span class="badge cg">Powered by CoinGecko Analyst API</span>
        <span class="badge" id="statusBadge">Connecting...</span>
      </div>
    </header>

    <section class="kpis">
      <div class="kpi-card">
        <div class="kpi-label">24h Native Solana Volume</div>
        <div class="kpi-value" id="kpiVol">--</div>
        <div class="kpi-sub" id="kpiCount">Loading tokens...</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Tracked Market Cap</div>
        <div class="kpi-value" id="kpiMcap">--</div>
        <div class="kpi-sub">Active Solana Ecosystem Assets</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Median Liquidity Velocity</div>
        <div class="kpi-value" id="kpiRatio">--</div>
        <div class="kpi-sub">Outlier-resistant Vol/MCap</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Top Long-Tail Gem (<$150M)</div>
        <div class="kpi-value" id="kpiGem">--</div>
        <div class="kpi-sub" id="kpiGemSub">Scanning anomalies...</div>
      </div>
    </section>

    <section class="controls">
      <div class="control-left">
        <label>
          <input type="checkbox" id="excludeStables" checked /> Exclude Stables & Wrapped
        </label>
        <label>
          <input type="checkbox" id="onlyLongTail" /> Long-Tail Only (<$150M)
        </label>
        <label>Min 24h Vol ($):
          <input type="number" id="minVol" value="250000" step="50000" style="width:115px" />
        </label>
        <label>Sort:
          <select id="sortBy">
            <option value="alpha_score">Alpha Score</option>
            <option value="vol_mcap_ratio">Vol / MCap Ratio (%)</option>
            <option value="volume_24h">24h Volume ($)</option>
            <option value="change_24h">24h Change (%)</option>
          </select>
        </label>
      </div>
      <div class="control-right">
        <button class="primary" onclick="loadRadar()">Refresh Scan</button>
        <a class="btn" id="csvLink" href="/api/export.csv" target="_blank">Export CSV</a>
        <a class="btn" href="/api/alpha-brief" target="_blank">Agent JSON</a>
        <a class="btn" href="/docs" target="_blank">API Docs</a>
      </div>
    </section>

    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Token</th>
            <th>Segment</th>
            <th>Alpha Score</th>
            <th>Price (USD)</th>
            <th>24h Volume</th>
            <th>Market Cap</th>
            <th>Vol/MCap</th>
            <th>1h %</th>
            <th>24h %</th>
            <th>7d %</th>
            <th>Actionable Signal</th>
          </tr>
        </thead>
        <tbody id="radarBody">
          <tr><td colspan="11" style="text-align:center;padding:28px;color:#9ca3af;">Scanning Solana ecosystem via CoinGecko...</td></tr>
        </tbody>
      </table>
    </div>
    <div class="footer-note" id="updatedAt">Last update: --</div>
  </div>

  <script>
    const fmtUSD = (n) => {
      if (!n || n <= 0) return 'N/A';
      if (n >= 1e9) return '$' + (n / 1e9).toFixed(2) + 'B';
      if (n >= 1e6) return '$' + (n / 1e6).toFixed(2) + 'M';
      if (n >= 1e3) return '$' + (n / 1e3).toFixed(1) + 'K';
      return '$' + Number(n).toFixed(4);
    };
    const fmtPrice = (p) => p >= 1 ? '$' + p.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 4}) : '$' + p.toFixed(6);
    const pctHtml = (v) => `<span class="${v >= 0 ? 'pos' : 'neg'}">${v >= 0 ? '+' : ''}${v.toFixed(2)}%</span>`;

    async function loadRadar() {
      const exStables = document.getElementById('excludeStables').checked;
      const onlyLT = document.getElementById('onlyLongTail').checked;
      const minVol = document.getElementById('minVol').value || 0;
      const sortBy = document.getElementById('sortBy').value;

      document.getElementById('csvLink').href = `/api/export.csv?min_volume=${minVol}&only_long_tail=${onlyLT}&exclude_stables_wrapped=${exStables}`;
      document.getElementById('statusBadge').textContent = 'Scanning...';

      try {
        const res = await fetch(`/api/radar?limit=80&min_volume=${minVol}&only_long_tail=${onlyLT}&exclude_stables_wrapped=${exStables}&sort_by=${sortBy}`);
        const data = await res.json();

        document.getElementById('kpiVol').textContent = fmtUSD(data.kpis.tracked_volume_24h);
        document.getElementById('kpiMcap').textContent = fmtUSD(data.kpis.tracked_market_cap);
        document.getElementById('kpiRatio').textContent = data.kpis.median_vol_mcap_ratio_pct + '%';
        document.getElementById('kpiCount').textContent = `${data.meta.count} native Solana assets`;

        const gem = data.kpis.top_long_tail_gem;
        if (gem) {
          document.getElementById('kpiGem').textContent = `${gem.symbol} (${gem.alpha_score})`;
          document.getElementById('kpiGemSub').textContent = `Vol/MCap: ${gem.vol_mcap_ratio}% | ${gem.signals[0]}`;
        }

        const tbody = document.getElementById('radarBody');
        tbody.innerHTML = data.tokens.map(t => `
          <tr>
            <td>
              <div class="token-cell">
                <img src="${t.image || ''}" alt="${t.symbol}" />
                <div>
                  <div class="sym">${t.symbol}</div>
                  <div class="name">${t.name}</div>
                </div>
              </div>
            </td>
            <td>${t.segment}</td>
            <td><span class="score-pill ${t.alpha_score < 55 ? 'score-mid' : ''}">${t.alpha_score}</span></td>
            <td>${fmtPrice(t.price)}</td>
            <td>${fmtUSD(t.volume_24h)}</td>
            <td>${fmtUSD(t.market_cap)}</td>
            <td><strong>${t.vol_mcap_ratio}%</strong></td>
            <td>${pctHtml(t.change_1h)}</td>
            <td>${pctHtml(t.change_24h)}</td>
            <td>${pctHtml(t.change_7d)}</td>
            <td>${t.signals.map(s => `<span class="sig-tag ${s.includes('WASH') ? 'sig-warn' : ''}">${s}</span>`).join('')}</td>
          </tr>
        `).join('');

        document.getElementById('statusBadge').textContent = 'Live • Solana Ecosystem';
        document.getElementById('updatedAt').textContent = `Updated: ${data.meta.updated_at_utc} (Cache TTL: ${data.meta.cache_ttl_sec}s)`;
      } catch (err) {
        document.getElementById('statusBadge').textContent = 'Error';
        console.error(err);
      }
    }

    document.getElementById('excludeStables').addEventListener('change', loadRadar);
    document.getElementById('onlyLongTail').addEventListener('change', loadRadar);
    document.getElementById('sortBy').addEventListener('change', loadRadar);
    loadRadar();
  </script>
</body>
</html>
"""