import asyncio
import csv
import html
import io
import json
import logging
import math
import re
import time
import tempfile
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import aiohttp
from aiohttp import web
try:
    from kiteconnect import KiteTicker
except Exception:
    KiteTicker = None
import config
from ai_client import AsyncAIClient
from gist_storage import GistStorage, today_ist_str
from kite_client import ReadOnlyKiteClient
import paper_trading
import zero_ip_executor
from replay_engine import ReplayConfig, load_bars, replay_opening_range_breakout, summarize
from state_machine import TradingAssistantEngine
from telegram_notifier import send_telegram_html
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", )
logger = logging.getLogger("main")
IST = ZoneInfo("Asia/Kolkata")
BASE_DIR = Path(__file__).resolve().parent
DASHBOARD_FILE = BASE_DIR / "dashboard.html"
AI_CHAT_FILE = BASE_DIR / "ai_chat.html"
_RE_NON_NUMERIC = re.compile(r"[^\d.\-]")
_RE_PARENS = re.compile(r"\((.*?)\)")
kite_client = ReadOnlyKiteClient()
gist_storage = GistStorage()
ai_client = AsyncAIClient()
engine = TradingAssistantEngine(kite_client, gist_storage, ai_client)
# Shared HTTP session + lightweight in-memory caches
_HTTP_SESSION: aiohttp.ClientSession | None = None
_NFO_CACHE: dict = {"date": "", "by_underlying": {}}
_HTML_CACHE: dict[str, tuple[float, str]] = {}
_STATE_CACHE: dict = {"ts": 0.0, "data": None}
_STATE_CACHE_TTL = 5.0 # seconds
# Backend Auto-Scanner runtime state (works with cron-job.org 1m heartbeat + background loop)
_SCAN_LOCK = asyncio.Lock()
_WAKEUP_EVENT = asyncio.Event()
_SCAN_INTERVAL_MINUTES: int = 5
_LAST_SCAN_MONO: float = 0.0
_TOKEN_CACHE: dict[str, int] = {
    "NIFTY 50": 256265,
    "NIFTY": 256265,
    "BANK NIFTY": 260105,
    "BANKNIFTY": 260105,
    "FINNIFTY": 257801,
    "CNXFINANCE": 257801,
    "NIFTY FIN SERVICE": 257801,
    "SENSEX": 265, }
INDEX_TO_NFO_NAME = {
    "NIFTY 50": "NIFTY",
    "BANK NIFTY": "BANKNIFTY",
    "FINNIFTY": "FINNIFTY",
    "SENSEX": "SENSEX", }
DEFAULT_LOT_SIZES = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "FINNIFTY": 60,
    "SENSEX": 20, }
DEFAULT_AI_MODELS = [
    "Gemini 4 Hydrogen",
    "Gemini 4 Argon",
    "Gemini 3.1 Pro",
    "GPT 6.2 Astra",
    "Opus 5.5 Fast",
    "Claude Sonnet 5.5",
    "Grok 4.7",
    "Kimi K3.1 Pro",
    "Nano Banana Pro", ]
async def _get_http_session() -> aiohttp.ClientSession:
    global _HTTP_SESSION
    if _HTTP_SESSION is None or _HTTP_SESSION.closed:
        connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
        _HTTP_SESSION = aiohttp.ClientSession(connector=connector)
    return _HTTP_SESSION
def _clamp_minutes(val, default: int = 5) -> int:
    try:
        m = int(float(val))
    except (TypeError, ValueError):
        m = default
    return max(1, min(240, m))
def _bool_query(request: web.Request, key: str, default: bool = False) -> bool:
    if key not in request.query:
        return default
    return request.query.get(key, "").strip().lower() in ("1", "true", "yes", "on")
@web.middleware
async def security_headers_middleware(request: web.Request, handler):
    response = await handler(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(),geolocation=()")
    return response
def _parse_price(val) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else None
    cleaned = _RE_NON_NUMERIC.sub("", str(val))
    try:
        return float(cleaned) if cleaned else None
    except ValueError:
        return None
def _round_tick(price: float, tick: float = 0.05) -> float:
    if price <= 0:
        return 0.0
    return round(round(price / tick) * tick, 2)
def _kite_instrument_for_symbol(symbol: str) -> str:
    sym = symbol.upper().strip()
    return config.KITE_INDEX_INSTRUMENTS.get(sym, f"NSE:{sym}")
def _kite_exchange_and_symbol(symbol: str) -> tuple[str, str]:
    inst = _kite_instrument_for_symbol(symbol)
    if ":" in inst:
        exch, sym = inst.split(":", 1)
        return exch.strip().upper(), sym.strip()
    return "NSE", inst.strip()
def _kite_headers(access_token: str) -> dict[str, str]:
    return {
        "X-Kite-Version": "3",
        "Authorization": f"token {getattr(config, 'KITE_API_KEY', '')}:{access_token}",
    }
def _get_session_status(now_ist: datetime | None = None) -> dict:
    """Return a human-readable NSE cash-session phase in IST."""
    now = now_ist or datetime.now(IST)
    hhmm = now.strftime("%H:%M")
    weekday = now.weekday()
    if weekday >= 5:
        return {"label": "Market Closed - Weekend", "phase": "WEEKEND", "is_open": False}
    if hhmm < "09:00":
        return {"label": "Pre-market - Opens 09:15 IST", "phase": "PRE_MARKET", "is_open": False}
    if hhmm < "09:15":
        return {"label": "NSE Pre-open Session", "phase": "PRE_OPEN", "is_open": False}
    if hhmm <= "10:00":
        return {"label": "NSE Live - Opening Drive", "phase": "OPENING", "is_open": True}
    if config.MIDDAY_CHOP_START <= hhmm <= config.MIDDAY_CHOP_END:
        return {"label": "NSE Live - Midday Chop", "phase": "MIDDAY", "is_open": True}
    if hhmm <= "14:45":
        return {"label": "NSE Live - Regular Session", "phase": "REGULAR", "is_open": True}
    if hhmm <= "15:30":
        return {"label": "NSE Live - Closing Window", "phase": "CLOSING", "is_open": True}
    return {"label": "Market Closed - After 15:30 IST", "phase": "AFTER_MARKET", "is_open": False}

def _get_session_label(now_ist: datetime | None = None) -> str:
    return str(_get_session_status(now_ist)["label"])

def _is_market_closed(now_ist: datetime | None = None) -> bool:
    return not bool(_get_session_status(now_ist)["is_open"])
def _is_market_open_login_window(now_ist: datetime | None = None) -> bool:
    """True on weekdays from KITE_MARKET_OPEN_LOGIN_TIME (default 09:05 IST) through
15:30 IST."""
    now = now_ist or datetime.now(IST)
    if now.weekday() >= 5:
        return False
    hhmm = now.strftime("%H:%M")
    start_hhmm = getattr(config, "KITE_MARKET_OPEN_LOGIN_TIME", "09:05") or "09:05"
    return start_hhmm <= hhmm <= "15:30"
def _infer_direction(row: dict) -> str:
    d = str(row.get("direction") or "").upper().strip()
    if d in ("LONG", "SHORT"):
        return d
    bias = str(row.get("bias") or "").upper()
    strike = str(row.get("strike") or "").upper()
    return "SHORT" if ("SHORT" in bias or "PE" in strike) else "LONG"
async def _load_state_cached(force_fresh: bool = False) -> dict:
    global _SCAN_INTERVAL_MINUTES
    now = time.monotonic()
    if (
        not force_fresh
        and _STATE_CACHE["data"] is not None
        and (now - _STATE_CACHE["ts"]) < _STATE_CACHE_TTL
    ):
        return _STATE_CACHE["data"]
    state = await gist_storage.load_state()
    _STATE_CACHE["data"] = state
    _STATE_CACHE["ts"] = now
    if "scan_interval_minutes" in state:
        _SCAN_INTERVAL_MINUTES = _clamp_minutes(state.get("scan_interval_minutes"), _SCAN_INTERVAL_MINUTES)
    return state
async def _save_state_sync(state: dict) -> None:
    global _SCAN_INTERVAL_MINUTES
    if "scan_interval_minutes" in state:
        _SCAN_INTERVAL_MINUTES = _clamp_minutes(state.get("scan_interval_minutes"), _SCAN_INTERVAL_MINUTES)
    await gist_storage.save_state(state)
    _STATE_CACHE["data"] = state
    _STATE_CACHE["ts"] = time.monotonic()
def _read_cached_html(path: Path) -> str:
    mtime = path.stat().st_mtime
    cached = _HTML_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    content = path.read_text(encoding="utf-8")
    _HTML_CACHE[str(path)] = (mtime, content)
    return content
async def _try_auto_login_and_save(state: dict | None = None, force: bool = False) -> dict:
    if not getattr(kite_client, "is_auto_login_configured", False):
        return {"ok": False, "error": "Kite auto-login env vars not configured."}
    res = await kite_client.auto_login(force=force)
    if not res.get("ok") or not res.get("access_token"):
        return res
    today_str = today_ist_str()
    st = state if state is not None else await _load_state_cached(force_fresh=True)
    st["kite_access_token"] = res["access_token"]
    st["kite_token_date"] = today_str
    await _save_state_sync(st)
    return {**res, "date": today_str}
async def _ensure_today_token(state: dict, *, allow_auto_login: bool = False) -> tuple[str, bool]:
    token = state.get("kite_access_token", "")
    token_ready = bool(token and state.get("kite_token_date") == today_ist_str())
    if not token_ready and allow_auto_login and getattr(kite_client, "is_auto_login_configured", False):
        auto_res = await _try_auto_login_and_save(state=state, force=False)
        if auto_res.get("ok") and auto_res.get("access_token"):
            token = auto_res["access_token"]
            token_ready = True
    return token, token_ready
async def _fetch_kite_margins(access_token: str) -> dict:
    api_key = getattr(config, "KITE_API_KEY", "")
    if not api_key or not access_token:
        return {"ok": False, "available_cash": 0.0, "total_margin": 0.0, "utilised": 0.0}
    try:
        session = await _get_http_session()
        async with session.get(
            "https://api.kite.trade/user/margins/equity",
            headers=_kite_headers(access_token),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                logger.warning("Kite margins API returned HTTP %s", resp.status)
                return {"ok": False, "available_cash": 0.0, "total_margin": 0.0, "utilised": 0.0}
            payload = await resp.json()
            data = payload.get("data") or {}
            avail = data.get("available") or {}
            util = data.get("utilised") or {}
            net = float(data.get("net") or 0.0)
            live_balance = float(
                avail.get("live_balance") if avail.get("live_balance") is not None else net
            )
            debits = float(util.get("debits") or 0.0)
            return {
                "ok": True,
                "available_cash": round(max(0.0, live_balance), 2),
                "total_margin": round(max(0.0, net), 2),
                "utilised": round(max(0.0, debits), 2),
            }
    except Exception as exc:
        logger.warning("Kite margins fetch failed: %s", exc)
        return {"ok": False, "available_cash": 0.0, "total_margin": 0.0, "utilised": 0.0}
async def _get_nfo_options_by_underlying(access_token: str) -> dict:
    today_str = today_ist_str()
    if _NFO_CACHE["date"] == today_str and _NFO_CACHE["by_underlying"]:
        return _NFO_CACHE["by_underlying"]
    api_key = getattr(config, "KITE_API_KEY", "")
    if not api_key or not access_token:
        return {}
    try:
        session = await _get_http_session()
        async with session.get(
            "https://api.kite.trade/instruments/NFO",
            headers=_kite_headers(access_token),
            timeout=aiohttp.ClientTimeout(total=22),
        ) as resp:
            if resp.status != 200:
                logger.warning("Kite NFO instruments download returned HTTP %s", resp.status)
                return {}
            raw_csv = await resp.text()
    except Exception as exc:
        logger.warning("Kite NFO instruments download failed: %s", exc)
        return {}
    grouped: dict[str, list[dict]] = {}
    nearest_exp_by_name: dict[str, str] = {}
    for r in csv.DictReader(io.StringIO(raw_csv)):
        inst_type = (r.get("instrument_type") or "").strip().upper()
        if inst_type not in ("CE", "PE"):
            continue
        name = (r.get("name") or "").strip().upper()
        if name not in ("NIFTY", "BANKNIFTY", "FINNIFTY"):
            continue
        expiry = (r.get("expiry") or "").strip()
        if not expiry or expiry < today_str:
            continue
        try:
            strike = float(r.get("strike") or 0.0)
            lot_size = int(float(r.get("lot_size") or DEFAULT_LOT_SIZES.get(name, 1)))
        except ValueError:
            continue
        cur_min = nearest_exp_by_name.get(name)
        if cur_min is None or expiry < cur_min:
            nearest_exp_by_name[name] = expiry
            grouped[name] = []
        elif expiry > cur_min:
            continue
        grouped[name].append(
            {
                "tradingsymbol": (r.get("tradingsymbol") or "").strip(),
                "expiry": expiry,
                "strike": strike,
                "lot_size": lot_size,
                "instrument_type": inst_type,
            }
        )
    if grouped:
        _NFO_CACHE["date"] = today_str
        _NFO_CACHE["by_underlying"] = grouped
    return grouped
def _extract_limit_price_from_quote(q: dict) -> float | None:
    ltp = float(q.get("last_price") or 0.0)
    asks = (q.get("depth") or {}).get("sell") or []
    best_ask = float(asks[0].get("price") or 0.0) if asks and isinstance(asks[0], dict) else 0.0
    if best_ask > 0 and (ltp <= 0 or abs(best_ask - ltp) / max(ltp, 1.0) <= 0.03):
        return _round_tick(best_ask)
    return _round_tick(ltp) if ltp > 0 else None
async def _resolve_fund_matched_options(
    watchlist: list[dict],
    spot_quotes: dict,
    available_cash: float,
    access_token: str, ) -> dict[str, dict]:
    MAX_OTM_STEPS = 4
    MAX_SPREAD_PCT = 0.03
    index_items = [
        r for r in watchlist
        if str(r.get("symbol") or "").upper().strip() in INDEX_TO_NFO_NAME
    ]
    if not index_items or not access_token:
        return {}
    nfo_map = await _get_nfo_options_by_underlying(access_token)
    if not nfo_map:
        return {}
    candidates_per_sym: dict[str, list[dict]] = {}
    quote_keys: set[str] = set()
    for row in index_items:
        sym = str(row.get("symbol") or "").upper().strip()
        underlying = INDEX_TO_NFO_NAME[sym]
        opt_type = "CE" if _infer_direction(row) == "LONG" else "PE"
        spot_q = spot_quotes.get(_kite_instrument_for_symbol(sym)) or {}
        spot_ltp = float(spot_q.get("last_price") or 0.0) or (_parse_price(row.get("entry")) or 0.0)
        if spot_ltp <= 0:
            continue
        chain_sorted = sorted(
            (c for c in nfo_map.get(underlying, []) if c["instrument_type"] == opt_type),
            key=lambda c: c["strike"],
        )
        if not chain_sorted:
            continue
        atm_idx = min(range(len(chain_sorted)), key=lambda i: abs(chain_sorted[i]["strike"] - spot_ltp))
        if opt_type == "CE":
            lo = max(0, atm_idx - 1)
            hi = min(len(chain_sorted), atm_idx + MAX_OTM_STEPS + 1)
            picked = [{**chain_sorted[idx], "otm_steps": idx - atm_idx} for idx in range(lo, hi)]
        else:
            lo = max(0, atm_idx - MAX_OTM_STEPS)
            hi = min(len(chain_sorted), atm_idx + 2)
            picked = [{**chain_sorted[idx], "otm_steps": atm_idx - idx} for idx in reversed(range(lo, hi))]
        candidates_per_sym[sym] = picked
        for c in picked:
            quote_keys.add(f"NFO:{c['tradingsymbol']}")
    if not quote_keys:
        return {}
    try:
        opt_quotes = await kite_client.get_live_quotes(list(quote_keys))
    except Exception as exc:
        logger.warning("NFO option quotes batch fetch failed: %s", exc)
        return {}
    usable_cash = available_cash * 0.96
    suggestions: dict[str, dict] = {}
    for row in index_items:
        sym = str(row.get("symbol") or "").upper().strip()
        picked = candidates_per_sym.get(sym)
        if not picked:
            continue
        spot_q = spot_quotes.get(_kite_instrument_for_symbol(sym)) or {}
        spot_ltp = float(spot_q.get("last_price") or 0.0) or (_parse_price(row.get("entry")) or 0.0)
        priced: list[dict] = []
        for c in picked:
            q = opt_quotes.get(f"NFO:{c['tradingsymbol']}") or {}
            limit_px = _extract_limit_price_from_quote(q)
            if not limit_px or limit_px < 10.0:
                continue
            depth = q.get("depth") or {}
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            best_bid = float(buys[0].get("price") or 0.0) if buys and isinstance(buys[0], dict) else 0.0
            best_ask = float(sells[0].get("price") or 0.0) if sells and isinstance(sells[0], dict) else 0.0
            if best_bid > 0 and best_ask > 0 and ((best_ask - best_bid) / max(limit_px, 1.0)) > MAX_SPREAD_PCT:
                continue
            steps = int(c.get("otm_steps", 0))
            step_tag = "ATM" if steps == 0 else (f"{steps} OTM" if steps > 0 else f"{abs(steps)} ITM")
            priced.append(
                {
                    **c,
                    "step_tag": step_tag,
                    "option_ltp": round(float(q.get("last_price") or limit_px), 2),
                    "limit_price": limit_px,
                    "cost_per_lot": round(limit_px * c["lot_size"], 2),
                    "dist_from_spot": abs(c["strike"] - spot_ltp),
                    "volume": int(q.get("volume") or 0),
                    "oi": int(q.get("oi") or 0),
                }
            )
        if not priced:
            continue
        liquid = [p for p in priced if p["volume"] >= 25000 or p["oi"] >= 50000]
        pool = liquid if liquid else priced
        affordable_list = [p for p in pool if usable_cash > 0 and p["cost_per_lot"] <= usable_cash]
        if affordable_list:
            best = min(affordable_list, key=lambda p: p["dist_from_spot"])
            max_lots = max(1, int(usable_cash // best["cost_per_lot"]))
            suggestions[sym] = {
                "exchange": "NFO",
                "tradingsymbol": best["tradingsymbol"],
                "expiry": best["expiry"],
                "strike": best["strike"],
                "instrument_type": best["instrument_type"],
                "lot_size": best["lot_size"],
                "otm_steps": best["otm_steps"],
                "option_ltp": best["option_ltp"],
                "limit_price": best["limit_price"],
                "cost_per_lot": best["cost_per_lot"],
                "max_lots": max_lots,
                "affordable": True,
                "label": f"{best['step_tag']} • Liquid (Max 4 OTM)",
                "note": f"{best['step_tag']} • 1 Lot ({best['lot_size']} qty) = ₹{best['cost_per_lot']:,.0f} •Max {max_lots} lot{'s' if max_lots > 1 else ''}",
            }
        else:
            atm_contract = min(pool, key=lambda p: p["dist_from_spot"])
            shortfall = max(0.0, atm_contract["cost_per_lot"] - usable_cash)
            suggestions[sym] = {
                "exchange": "NFO",
                "tradingsymbol": atm_contract["tradingsymbol"],
                "expiry": atm_contract["expiry"],
                "strike": atm_contract["strike"],
                "instrument_type": atm_contract["instrument_type"],
                "lot_size": atm_contract["lot_size"],
                "otm_steps": atm_contract["otm_steps"],
                "option_ltp": atm_contract["option_ltp"],
                "limit_price": atm_contract["limit_price"],
                "cost_per_lot": atm_contract["cost_per_lot"],
                "max_lots": 0,
                "affordable": False,
                "label": f"{atm_contract['step_tag']} • Low Capital (Max 4 OTM)",
                "note": f"{atm_contract['step_tag']} • 1 Lot ({atm_contract['lot_size']} qty) = ₹{atm_contract['cost_per_lot']:,.0f} • Short by ₹{shortfall:,.0f}",
            }
    return suggestions
def _compute_trade_metrics(
    row: dict,
    ltp: float | None,
    opt_suggestion: dict | None,
    available_cash: float,
    total_margin: float, ) -> dict:
    entry = _parse_price(row.get("entry"))
    sl = _parse_price(row.get("sl"))
    t1 = _parse_price(row.get("t1"))
    t2 = _parse_price(row.get("t2"))
    direction = _infer_direction(row)
    try:
        conf = int(round(float(row.get("confidence", 76))))
    except (TypeError, ValueError):
        conf = 76
    prob_tier = "HIGH" if conf >= 88 else "MID"
    pct_from_entry = round(((ltp - entry) / entry) * 100.0, 2) if (ltp is not None and entry and entry > 0) else None
    risk_pts = abs(entry - sl) if (entry is not None and sl is not None) else None
    rr_t1 = round(abs(t1 - entry) / risk_pts, 2) if (risk_pts and risk_pts > 0 and t1 is not None and entry is not None) else None
    rr_t2 = round(abs(t2 - entry) / risk_pts, 2) if (risk_pts and risk_pts > 0 and t2 is not None and entry is not None) else None
    verdict = str(row.get("verdict") or "").upper()
    if not verdict:
        m = _RE_PARENS.search(str(row.get("bias") or ""))
        verdict = m.group(1).upper() if m else "APPROVED"
    zone_status = "WAIT" if "WAIT" in verdict else "ACTIVE"
    if ltp is not None and entry is not None:
        near_entry = abs((ltp - entry) / entry) <= 0.0035 if entry > 0 else False
        if direction == "LONG":
            if sl is not None and ltp <= sl:
                zone_status = "SL HIT"
            elif t2 is not None and ltp >= t2:
                zone_status = "T2 HIT"
            elif t1 is not None and ltp >= t1:
                zone_status = "T1 HIT"
            elif near_entry:
                zone_status = "NEAR ENTRY"
            elif ltp > entry:
                zone_status = "IN PROFIT"
            else:
                zone_status = "PULLBACK"
        else:
            if sl is not None and ltp >= sl:
                zone_status = "SL HIT"
            elif t2 is not None and ltp <= t2:
                zone_status = "T2 HIT"
            elif t1 is not None and ltp <= t1:
                zone_status = "T1 HIT"
            elif near_entry:
                zone_status = "NEAR ENTRY"
            elif ltp < entry:
                zone_status = "IN PROFIT"
            else:
                zone_status = "PULLBACK"
    trade_plan = opt_suggestion
    if not trade_plan and str(row.get("type", "STOCK")).upper() == "STOCK":
        ref_price = _round_tick(ltp or entry or 0.0)
        usable_mis = max(available_cash, total_margin) * 0.95
        max_qty_mis = int(math.floor((usable_mis * 4.0) / ref_price)) if (ref_price > 0 and usable_mis > 0) else 0
        trade_plan = {
            "exchange": "NSE",
            "tradingsymbol": str(row.get("symbol") or "").upper().strip(),
            "expiry": "",
            "strike": None,
            "instrument_type": "EQ",
            "lot_size": 1,
            "option_ltp": ref_price,
            "limit_price": ref_price,
            "cost_per_lot": ref_price,
            "max_lots": max_qty_mis if max_qty_mis > 0 else 1000,
            "affordable": True,
            "label": "NSE MIS",
            "note": (
                f"Limit ₹{ref_price:,.2f} • Intraday MIS capacity: up to {max_qty_mis} qty"
                if usable_mis > 0 and ref_price > 0
                else f"Limit ₹{ref_price:,.2f} • Risk-sized intraday MIS"
            ),
        }
    return {
        **row,
        "direction": direction,
        "verdict": verdict,
        "confidence": conf,
        "prob_tier": prob_tier,
        "entry_num": entry,
        "sl_num": sl,
        "t1_num": t1,
        "t2_num": t2,
        "ltp": round(ltp, 2) if ltp is not None else None,
        "pct_from_entry": pct_from_entry,
        "risk_pts": round(risk_pts, 2) if risk_pts is not None else None,
        "rr_t1": rr_t1,
        "rr_t2": rr_t2,
        "zone_status": zone_status,
        "trade_plan": trade_plan,
    }
async def _build_dashboard_payload() -> dict:
    state = await _load_state_cached()
    raw_watchlist = state.get("daily_watchlist", [])
    watchlist = [
        r for r in raw_watchlist
        if int(round(float(r.get("confidence", 76)))) >= 70
    ]
    today_str = state.get("state_date", today_ist_str())
    # Dashboard is actively opened by user -> trigger TOTP auto-login if token is missing/expired
    token, token_ready = await _ensure_today_token(state, allow_auto_login=True)
    quotes: dict = {}
    open_positions: list[dict] = []
    funds = {"ok": False, "available_cash": 0.0, "total_margin": 0.0, "utilised": 0.0}
    option_suggestions: dict[str, dict] = {}
    if token_ready:
        async def _load_kite_live(active_token: str):
            kite_client.set_access_token(active_token)
            instruments = set(config.KITE_INDEX_INSTRUMENTS.values())
            for row in watchlist:
                sym = str(row.get("symbol") or "").upper().strip()
                if sym and sym != "GIFT NIFTY":
                    instruments.add(_kite_instrument_for_symbol(sym))
            q_task = kite_client.get_live_quotes(list(instruments)) if instruments else asyncio.sleep(0, result={})
            p_task = kite_client.get_open_intraday_positions()
            f_task = _fetch_kite_margins(active_token)
            q_res, p_res, f_res = await asyncio.gather(q_task, p_task, f_task)
            return q_res or {}, p_res or [], f_res
        try:
            quotes, open_positions, funds = await _load_kite_live(token)
            # If token was invalidated mid-day (no quotes AND margins failed), re-authenticate via TOTP once
            if not quotes and not funds.get("ok") and getattr(kite_client, "is_auto_login_configured", False):
                relogin = await _try_auto_login_and_save(state=state, force=False)
                if relogin.get("ok") and relogin.get("access_token"):
                    token = relogin["access_token"]
                    quotes, open_positions, funds = await _load_kite_live(token)
                else:
                    token_ready = False
            if quotes:
                option_suggestions = await _resolve_fund_matched_options(
                    watchlist=watchlist,
                    spot_quotes=quotes,
                    available_cash=float(funds.get("available_cash") or 0.0),
                    access_token=token,
                )
        except Exception as exc:
            logger.warning("Dashboard Kite live fetch failed: %s", exc)
    indices_pulse = []
    for label, kite_sym in config.KITE_INDEX_INSTRUMENTS.items():
        q = quotes.get(kite_sym) or {}
        ltp = float(q.get("last_price") or 0.0)
        exch, k_sym = _kite_exchange_and_symbol(label)
        inst_tok = int(q.get("instrument_token") or _TOKEN_CACHE.get(label) or 0) or None
        if inst_tok:
            _TOKEN_CACHE[label] = inst_tok
        if ltp > 0:
            prev_close = float((q.get("ohlc") or {}).get("close") or ltp)
            pct = round(((ltp - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0
            indices_pulse.append(
                {
                    "name": label,
                    "ltp": round(ltp, 2),
                    "pct_change": pct,
                    "instrument_token": inst_tok,
                    "exchange": exch,
                    "kite_tradingsymbol": k_sym,
                }
            )
    avail_cash = float(funds.get("available_cash") or 0.0)
    tot_margin = float(funds.get("total_margin") or 0.0)
    last_scan_run_id = str(state.get("last_scan_run_id") or "").strip()
    latest_confirmed = max(
        (str(r.get("confirmed_at") or "").replace(" IST", "").strip() for r in watchlist),
        default="",
    )
    enriched = []
    for row in watchlist:
        sym_clean = str(row.get("symbol") or "").upper().strip()
        q_row = quotes.get(_kite_instrument_for_symbol(sym_clean)) or {}
        inst_tok = int(q_row.get("instrument_token") or _TOKEN_CACHE.get(sym_clean) or 0) or None
        if inst_tok and sym_clean:
            _TOKEN_CACHE[sym_clean] = inst_tok
        exch, k_sym = _kite_exchange_and_symbol(sym_clean)
        metrics = _compute_trade_metrics(
            row=row,
            ltp=float(q_row.get("last_price") or 0.0) or None,
            opt_suggestion=option_suggestions.get(sym_clean),
            available_cash=avail_cash,
            total_margin=tot_margin,
        )
        metrics["instrument_token"] = inst_tok
        metrics["exchange"] = exch
        metrics["kite_tradingsymbol"] = k_sym
        row_run_id = str(row.get("scan_run_id") or "").strip()
        row_conf_clean = str(row.get("confirmed_at") or "").replace(" IST", "").strip()
        metrics["confirmed_at"] = row_conf_clean
        if last_scan_run_id:
            metrics["is_fresh"] = bool(row_run_id and row_run_id == last_scan_run_id)
        else:
            metrics["is_fresh"] = bool(latest_confirmed and row_conf_clean == latest_confirmed)
        enriched.append(metrics)
    enriched.sort(key=lambda x: x.get("confidence", 0), reverse=True)
    open_pnl_total = round(sum(float(p.get("pnl") or 0.0) for p in open_positions), 2)
    now_ist = datetime.now(IST)
    session_status = _get_session_status(now_ist)
    live_enabled = bool(getattr(config, "LIVE_TRADING_ENABLED", False))
    zero_ip_ready = zero_ip_executor.is_zero_ip_configured()
    live_execution = {
        "enabled": live_enabled,
        "authenticated": bool(token_ready),
        "zero_ip_ready": zero_ip_ready,
        "market_open": bool(session_status["is_open"]),
        "can_execute": bool(live_enabled and token_ready and zero_ip_ready and session_status["is_open"]),
        "default_mode": "SIMULATION",
    }
    return {
        "date": today_str,
        "updated_at": now_ist.strftime("%I:%M:%S %p"),
        "last_scan_run_id": last_scan_run_id,
        "fresh_count": sum(1 for x in enriched if x.get("is_fresh")),
        "session_label": session_status["label"],
        "session_phase": session_status["phase"],
        "market_open": session_status["is_open"],
        "mode": state.get("mode", "SCANNER"),
        "kite_token_ready": token_ready,
        "kite_auto_login_configured": getattr(kite_client, "is_auto_login_configured", False),
        "kite_auto_login_error": getattr(kite_client, "_last_auto_login_error", ""),
        "kite_live_quotes": bool(quotes),
        "trading_mode": "LIVE_ENABLED" if live_enabled else "SIMULATION_DEFAULT",
        "live_execution": live_execution,
        "zero_ip_ready": zero_ip_ready,
        "paper_trading_enabled": True,
        "app_version": getattr(config, "APP_VERSION", ""),
        "strategy_version": getattr(config, "STRATEGY_VERSION", ""),
        "last_scan_started_at": state.get("last_scan_started_at", ""),
        "last_scan_completed_at": state.get("last_scan_completed_at", ""),
        "last_data_timestamp": state.get("last_data_timestamp", ""),
        "last_scan_summary": state.get("last_scan_summary", {}),
        "funds": funds,
        "open_pnl_total": open_pnl_total,
        "alerts_sent_today": state.get("alerts_sent_today", 0),
        "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
        "indices": indices_pulse,
        "open_positions": open_positions,
        "count": len(enriched),
        "high_count": sum(1 for x in enriched if x["prob_tier"] == "HIGH"),
        "mid_count": sum(1 for x in enriched if x["prob_tier"] == "MID"),
        "watchlist": enriched,
    }
async def _resolve_instrument_token(symbol: str, access_token: str) -> int | None:
    clean = symbol.upper().strip().split(":", 1)[-1].strip()
    if clean in _TOKEN_CACHE:
        return _TOKEN_CACHE[clean]
    kite_sym = _kite_instrument_for_symbol(clean)
    try:
        kite_client.set_access_token(access_token)
        quotes = await kite_client.get_live_quotes([kite_sym])
        tok = int(((quotes or {}).get(kite_sym) or {}).get("instrument_token") or 0)
        if tok > 0:
            _TOKEN_CACHE[clean] = tok
            return tok
    except Exception as exc:
        logger.warning("Instrument token lookup failed for %s: %s", clean, exc)
    return None
async def handle_candles(request: web.Request) -> web.Response:
    symbol = request.query.get("symbol", "NIFTY 50").strip()
    tf = request.query.get("tf", "5").strip().upper()
    interval, lookback_days = {
        "1": ("minute", 2),
        "3": ("3minute", 4),
        "5": ("5minute", 7),
        "15": ("15minute", 20),
        "30": ("30minute", 35),
        "60": ("60minute", 75),
        "D": ("day", 240),
    }.get(tf, ("5minute", 7))
    exch, k_sym = _kite_exchange_and_symbol(symbol)
    cached_tok = _TOKEN_CACHE.get(symbol.upper().strip().split(":", 1)[-1].strip())
    api_key = getattr(config, "KITE_API_KEY", "")
    if not api_key:
        return web.json_response(
            {
                "ok": False,
                "error": "KITE_API_KEY not configured.",
                "instrument_token": cached_tok,
                "exchange": exch,
                "kite_tradingsymbol": k_sym,
            }
        )
    state = await _load_state_cached()
    access_token, token_valid = await _ensure_today_token(state, allow_auto_login=True)
    if not token_valid:
        return web.json_response(
            {
                "ok": False,
                "error": "Kite login required for live NSE candles.",
                "instrument_token": cached_tok,
                "exchange": exch,
                "kite_tradingsymbol": k_sym,
            }
        )
    token = await _resolve_instrument_token(symbol, access_token)
    if not token:
        return web.json_response(
            {
                "ok": False,
                "error": f"Instrument token not found for {symbol}.",
                "instrument_token": None,
                "exchange": exch,
                "kite_tradingsymbol": k_sym,
            }
        )
    now_ist = datetime.now(IST)
    params = {
        "from": (now_ist - timedelta(days=lookback_days)).strftime("%Y-%m-%d %H:%M:%S"),
        "to": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        session = await _get_http_session()
        async with session.get(
            f"https://api.kite.trade/instruments/historical/{token}/{interval}",
            params=params,
            headers=_kite_headers(access_token),
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status != 200:
                return web.json_response({"ok": False, "error": f"Kite historical API HTTP{resp.status}"})
            payload = await resp.json()
            raw_candles = (payload.get("data") or {}).get("candles") or []
    except Exception as exc:
        logger.warning("Kite historical fetch failed for %s: %s", symbol, exc)
        return web.json_response({"ok": False, "error": "Failed to fetch Kite candles."})
    candles = []
    seen_times = set()
    is_daily = tf == "D"
    for c in raw_candles:
        if len(c) < 5:
            continue
        try:
            dt = datetime.fromisoformat(str(c[0]))
            t_val = dt.strftime("%Y-%m-%d") if is_daily else int(dt.timestamp()) + 19800
            if t_val in seen_times:
                continue
            seen_times.add(t_val)
            candles.append(
                {
                    "time": t_val,
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                }
            )
        except Exception:
            continue
    return web.json_response(
        {
            "ok": True,
            "symbol": symbol,
            "tf": tf,
            "instrument_token": token,
            "exchange": exch,
            "kite_tradingsymbol": k_sym,
            "candles": candles,
        }
    )
async def handle_manifest(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "name": "Damru Trading Workstation",
            "short_name": "Damru",
            "start_url": "/dashboard",
            "scope": "/",
            "display": "standalone",
            "background_color": "#0d1017",
            "theme_color": "#111827",
            "description": "Damru AI-assisted NSE trading workstation",
            "icons": [{"src": "/assets/damru-logo.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
        },
        headers={"Cache-Control": "no-cache"},
    )
async def handle_sw(request: web.Request) -> web.Response:
    sw_code = """
self.addEventListener("install", () => self.skipWaiting()); self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim())); self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      for (const client of clients) {
        if ("focus" in client) return client.focus();
      }
      if (self.clients.openWindow) return self.clients.openWindow("/dashboard");
    })
  ); }); """
    return web.Response(
        text=sw_code.strip(),
        content_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )
async def handle_health(request: web.Request) -> web.Response:
    state = await _load_state_cached()
    token_valid_today = bool(
        state.get("kite_access_token") and state.get("kite_token_date") == today_ist_str()
    )
    # At market open (09:05-15:30 IST, Mon-Fri), proactively auto-login even if dashboard is closed.
    # Outside market hours, stay idle and do NOT auto-login unless user opens /dashboard.
    if (
        not token_valid_today
        and _is_market_open_login_window()
        and getattr(kite_client, "is_auto_login_configured", False)
    ):
        _, token_valid_today = await _ensure_today_token(state, allow_auto_login=True)
    return web.json_response(
        {
            "status": "ok",
            "service": "damru-trading-workstation",
            "session_label": _get_session_label(),
            "session_phase": _get_session_status()["phase"],
            "market_open": _get_session_status()["is_open"],
            "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
            "mode": state.get("mode", "SCANNER"),
            "kite_token_ready_today": token_valid_today,
            "kite_auto_login_configured": getattr(kite_client, "is_auto_login_configured", False),
        "trading_mode": "LIVE_ENABLED" if getattr(config, "LIVE_TRADING_ENABLED", False) else "SIMULATION_DEFAULT",
        "live_trading_enabled": bool(getattr(config, "LIVE_TRADING_ENABLED", False)),
        "paper_trading_enabled": True,
            "app_version": getattr(config, "APP_VERSION", ""),
            "strategy_version": getattr(config, "STRATEGY_VERSION", ""),
            "ai_configured": ai_client.is_configured,
            "alerts_sent_today": state.get("alerts_sent_today", 0),
            "watchlist_count_today": len(state.get("daily_watchlist", [])),
        }
    )
async def handle_kite_login(request: web.Request) -> web.Response:
    try:
        raise web.HTTPFound(location=kite_client.get_login_url())
    except web.HTTPFound:
        raise
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=500)
async def handle_kite_auto_login(request: web.Request) -> web.Response:
    force = _bool_query(request, "force", default=True)
    redirect = _bool_query(request, "redirect", default=False)
    if not getattr(kite_client, "is_auto_login_configured", False):
        return web.json_response(
            {
                "ok": False,
                "error": "Set KITE_USER_ID, KITE_PASSWORD, and KITE_TOTP_SECRET in Render Environment Variables.",
            },
            status=400,
        )
    res = await _try_auto_login_and_save(force=force)
    if res.get("ok"):
        if redirect:
            raise web.HTTPFound(location="/dashboard")
        return web.json_response(
            {
                "ok": True,
                "user_id": res.get("user_id"),
                "date": res.get("date"),
                "message": "Kite auto-login succeeded and daily token saved to GitHub Gist.",
            }
        )
    return web.json_response({"ok": False, "error": res.get("error", "Auto-login failed.")}, status=500)
async def handle_kite_callback(request: web.Request) -> web.Response:
    request_token = request.query.get("request_token", "").strip()
    if not request_token:
        return web.Response(text="Missing request_token in callback URL.", status=400)
    try:
        session_data = await kite_client.generate_session(request_token)
        access_token = session_data.get("access_token", "")
        if not access_token:
            return web.Response(text="Failed to obtain access_token from Kite.", status=500)
        state = await _load_state_cached(force_fresh=True)
        state["kite_access_token"] = access_token
        state["kite_token_date"] = today_ist_str()
        await _save_state_sync(state)
        await send_telegram_html(
            "<b>Kite Connect Authenticated</b>\n"
            f"Daily access token saved to GitHub Gist for <b>{today_ist_str()}</b>.\n"
            "Open <code>/dashboard</code> for live Damru signals."
        )
        raise web.HTTPFound(location="/dashboard")
    except web.HTTPFound:
        raise
    except Exception as exc:
        logger.exception("Kite callback failed")
        return web.Response(text=f"Kite authentication failed: {exc}", status=500)
async def _execute_guarded_scan(
    *,
    force: bool = False,
    skip_dedup: bool = False,
    profile: str = "intraday",
    action: str = "auto", ) -> dict:
    """
    Centralized scan runner used by cron-job.org (/run), manual S button (?force=true),
    and the optional background loop:
    1. Immediately skips when Market is Closed (red dot) with zero extra calculation.
    2. Enforces `scan_interval_minutes` between scheduled runs so cron-job.org can ping
        every 1m while respecting 1m / 5m / 15m / Custom settings from dashboard.html.
    3. Serializes execution with `_SCAN_LOCK` so overlapping triggers never collide.
    """
    global _LAST_SCAN_MONO
    # Between 09:05 and 09:14 IST on weekdays, proactively authenticate Kite so token is ready at market open
    if not force and _is_market_closed():
        auto_logged_in = False
        if _is_market_open_login_window() and getattr(kite_client, "is_auto_login_configured", False):
            st = await _load_state_cached()
            _, auto_logged_in = await _ensure_today_token(st, allow_auto_login=True)
        return {
            "status": "skipped",
            "reason": "market_closed",
            "session_label": _get_session_label(),
            "kite_token_ready": auto_logged_in,
            "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
        }
    interval_sec = _SCAN_INTERVAL_MINUTES * 60
    if not force and _LAST_SCAN_MONO > 0:
        elapsed = time.monotonic() - _LAST_SCAN_MONO
        if elapsed < interval_sec:
            return {
                "status": "skipped",
                "reason": "interval_not_elapsed",
                "next_scan_in_seconds": max(1, int(round(interval_sec - elapsed))),
                "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
            }
    if _SCAN_LOCK.locked():
        return {
            "status": "skipped",
            "reason": "scan_already_running",
            "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
        }
    async with _SCAN_LOCK:
        if not force and _LAST_SCAN_MONO > 0:
            elapsed = time.monotonic() - _LAST_SCAN_MONO
            if elapsed < interval_sec:
                return {
                    "status": "skipped",
                    "reason": "interval_not_elapsed",
                    "next_scan_in_seconds": max(1, int(round(interval_sec - elapsed))),
                    "scan_interval_minutes": _SCAN_INTERVAL_MINUTES,
                }
        result = await engine.run_cycle(
            force=force, skip_dedup=skip_dedup, profile=profile, action=action
        )
        status = str(result.get("status", ""))
        if status not in ("waiting_for_kite_login", "skipped", "error"):
            _LAST_SCAN_MONO = time.monotonic()
        # Invalidate short state cache so next dashboard poll sees fresh scan results immediately
        _STATE_CACHE["ts"] = 0.0
        result.setdefault("scan_interval_minutes", _SCAN_INTERVAL_MINUTES)
        return result
async def handle_run_cycle(request: web.Request) -> web.Response:
    force = _bool_query(request, "force", default=False)
    skip_dedup = not _bool_query(request, "dedup", default=True)
    profile = request.query.get("profile", "intraday").strip().lower()
    action = request.query.get("action", "auto").strip().lower()
    if profile not in config.SCAN_PROFILES:
        return web.json_response(
            {"status": "error", "error": "profile must be scalping, intraday, swing, or positional"},
            status=400,
        )
    if action not in {"auto", "scan", "monitor"}:
        return web.json_response(
            {"status": "error", "error": "action must be auto, scan, or monitor"}, status=400
        )
    try:
        result = await _execute_guarded_scan(
            force=force, skip_dedup=skip_dedup, profile=profile, action=action
        )
        return web.json_response(result)
    except Exception as exc:
        logger.exception("Run cycle error")
        return web.json_response({"status": "error", "error": str(exc)}, status=500)
async def handle_dashboard_data(request: web.Request) -> web.Response:
    return web.json_response(await _build_dashboard_payload())
async def handle_signal_journal(request: web.Request) -> web.Response:
    state = await _load_state_cached(force_fresh=True)
    try:
        limit = max(1, min(250, int(request.query.get("limit", "100"))))
    except ValueError:
        limit = 100
    records = list(state.get("signal_journal") or [])[-limit:]
    return web.json_response(
        {
            "ok": True,
            "strategy_version": getattr(config, "STRATEGY_VERSION", ""),
            "count": len(records),
            "records": records,
        }
    )
async def handle_replay(request: web.Request) -> web.Response:
    """Run the isolated ORB research baseline against user-supplied OHLCV CSV text."""
    try:
        body = await request.json()
        csv_text = str(body.get("csv_text") or "")
        if not csv_text.strip():
            raise ValueError("Upload a CSV with timestamp,symbol,open,high,low,close,volume columns.")
        if len(csv_text.encode("utf-8")) > 1_000_000:
            raise ValueError("Replay CSV is limited to 1 MB in the dashboard.")
        def bounded(name, default, low, high):
            value = float(body.get(name, default))
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{name} must be between {low} and {high}.")
            return value
        replay_cfg = ReplayConfig(
            capital=bounded("capital", 100000, 1000, 1_000_000_000),
            risk_per_trade_pct=bounded("risk_per_trade_pct", 1.0, 0.01, 10),
            max_position_value_pct=bounded("max_position_value_pct", 25.0, 1, 100),
            opening_range_minutes=int(bounded("opening_range_minutes", 15, 1, 120)),
            reward_risk=bounded("reward_risk", 2.0, 0.25, 10),
            brokerage_per_order=bounded("brokerage_per_order", getattr(config, "PAPER_BROKERAGE_PER_ORDER", 20), 0, 10000),
            charges_bps=bounded("charges_bps", getattr(config, "ESTIMATED_COST_BPS", 12), 0, 1000),
            slippage_bps=bounded("slippage_bps", getattr(config, "PAPER_SLIPPAGE_BPS", 5), 0, 1000),
        )
        tmp_name = ""
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", suffix=".csv", delete=False) as handle:
                handle.write(csv_text)
                tmp_name = handle.name
            bars = load_bars(tmp_name)
        finally:
            if tmp_name:
                Path(tmp_name).unlink(missing_ok=True)
        trades = replay_opening_range_breakout(
            bars, replay_cfg, strategy_version=f"{getattr(config, 'STRATEGY_VERSION', 'damru')}-orb-research"
        )
        return web.json_response({
            "ok": True,
            "mode": "SIMULATION_ONLY",
            "bar_count": len(bars),
            "summary": summarize(trades),
            "trades": [asdict(t) for t in trades[:250]],
            "truncated": len(trades) > 250,
        })
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)



async def handle_place_order(request: web.Request) -> web.Response:
    """
    Places a direct Kite order routed strictly through Zero IP static IPv6.
    Fails closed with HTTP 403 whenever LIVE_TRADING_ENABLED is false.
    Returns broker order ID as SUBMITTED (never FILLED) until confirmed by Kite.
    """
    if not bool(getattr(config, "LIVE_TRADING_ENABLED", False)):
        return web.json_response(
            {
                "ok": False,
                "status": "BLOCKED",
                "error": "Live trading is disabled (LIVE_TRADING_ENABLED=false).",
            },
            status=403,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    state = await _load_state_cached()
    access_token, token_valid = await _ensure_today_token(state, allow_auto_login=True)
    if not token_valid:
        return web.json_response(
            {"ok": False, "error": "Kite login required for today before placing orders."},
            status=401,
        )

    order_type = str(body.get("order_type") or "MARKET").upper().strip()
    if order_type not in ("MARKET", "LIMIT"):
        order_type = "MARKET"
    price_val = 0.0 if order_type == "MARKET" else float(body.get("price") or 0.0)

    res = await asyncio.to_thread(
        zero_ip_executor.place_kite_direct_order,
        kite_api_key=getattr(config, "KITE_API_KEY", ""),
        access_token=access_token,
        exchange=body.get("exchange", "NSE"),
        tradingsymbol=body.get("tradingsymbol", ""),
        transaction_type=body.get("transaction_type", "BUY"),
        quantity=int(body.get("quantity", 0)),
        price=price_val,
        product=body.get("product", "MIS"),
        order_type=order_type,
    )

    if res.get("ok"):
        order_id = str(res.get("order_id") or "")
        price_label = "MARKET" if order_type == "MARKET" else f"₹{price_val:,.2f} (LIMIT)"
        await send_telegram_html(
            f"⚡ <b>Direct Kite Order Submitted (Zero IP)</b>\n"
            f"<b>{html.escape(str(body.get('transaction_type', 'BUY')))}</b> {int(body.get('quantity', 0))} × "
            f"<b>{html.escape(str(body.get('exchange', 'NSE')))}:{html.escape(str(body.get('tradingsymbol', '')))}</b> @ {price_label}\n"
            f"Status: <b>SUBMITTED</b> | Order ID: <code>{html.escape(order_id)}</code>"
        )
        return web.json_response(
            {
                "ok": True,
                "status": "SUBMITTED",
                "order_id": order_id,
                "order_type": order_type,
            },
            status=200,
        )
    return web.json_response(res, status=400)


async def handle_cancel_order(request: web.Request) -> web.Response:
    """Cancels a Kite order via Zero IP; fails closed with HTTP 403 if LIVE_TRADING_ENABLED is false."""
    if not bool(getattr(config, "LIVE_TRADING_ENABLED", False)):
        return web.json_response(
            {
                "ok": False,
                "status": "BLOCKED",
                "error": "Live trading is disabled (LIVE_TRADING_ENABLED=false).",
            },
            status=403,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON body."}, status=400)

    state = await _load_state_cached()
    access_token = state.get("kite_access_token", "")
    if not access_token or state.get("kite_token_date") != today_ist_str():
        return web.json_response({"ok": False, "error": "Kite login required."}, status=401)

    res = await asyncio.to_thread(
        zero_ip_executor.cancel_kite_direct_order,
        kite_api_key=getattr(config, "KITE_API_KEY", ""),
        access_token=access_token,
        order_id=str(body.get("order_id", "")),
    )
    if res.get("ok"):
        return web.json_response({"ok": True, "status": "CANCEL_SUBMITTED", "order_id": res.get("order_id", "")})
    return web.json_response(res, status=400)


async def handle_live_execution_status(request: web.Request) -> web.Response:
    state = await _load_state_cached()
    token, token_ready = await _ensure_today_token(
        state, allow_auto_login=bool(getattr(config, "LIVE_TRADING_ENABLED", False))
    )
    status = _get_session_status()
    enabled = bool(getattr(config, "LIVE_TRADING_ENABLED", False))
    zero_ready = zero_ip_executor.is_zero_ip_configured()
    return web.json_response({
        "ok": True,
        "enabled": enabled,
        "authenticated": bool(token and token_ready),
        "zero_ip_ready": zero_ready,
        "market_open": bool(status["is_open"]),
        "session_label": status["label"],
        "can_execute": bool(enabled and token_ready and zero_ready and status["is_open"]),
        "default_mode": "SIMULATION",
    })

async def handle_damru_logo(request: web.Request) -> web.Response:
    for candidate in ("damru-logo.png", "kite-connect-app-icon.png"):
        logo_path = BASE_DIR / candidate
        if logo_path.exists():
            return web.FileResponse(logo_path, headers={"Cache-Control": "public, max-age=86400"})
    raise web.HTTPNotFound(text="Damru logo not found")
async def handle_dashboard(request: web.Request) -> web.Response:
    if request.query.get("format") == "json":
        return web.json_response(await _build_dashboard_payload())
    if not DASHBOARD_FILE.exists():
        return web.Response(text="dashboard.html not found in project root.", status=500)
    api_key_json = json.dumps(getattr(config, "KITE_API_KEY", ""))
    html_body = _read_cached_html(DASHBOARD_FILE).replace("__KITE_API_KEY__", api_key_json)
    return web.Response(text=html_body, content_type="text/html")
async def handle_paper_page(request: web.Request) -> web.Response:
    raise web.HTTPFound(location="/dashboard#paper")
async def handle_paper_trades(request: web.Request) -> web.Response:
    if request.method == "GET":
        return web.json_response(paper_trading.list_trades())
    try:
        payload = await request.json()
        trade = paper_trading.open_trade(payload)
        return web.json_response({"ok": True, "trade": trade}, status=201)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
async def handle_paper_mark(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        prices = payload.get("prices", {})
        if not isinstance(prices, dict):
            raise ValueError("'prices' must be an object mapping symbols to prices")
        result = paper_trading.mark_prices(prices)
        return web.json_response({"ok": True, **result})
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
async def handle_paper_close(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
        trade = paper_trading.close_trade(
            request.match_info["trade_id"],
            payload.get("exit"),
            payload.get("notes", ""),
        )
        return web.json_response({"ok": True, "trade": trade})
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
async def handle_scan_frequency(request: web.Request) -> web.Response:
    global _SCAN_INTERVAL_MINUTES
    if request.method == "GET":
        state = await _load_state_cached()
        mins = _clamp_minutes(state.get("scan_interval_minutes"), _SCAN_INTERVAL_MINUTES)
        return web.json_response({"ok": True, "scan_interval_minutes": mins})
    try:
        body = await request.json()
        raw_val = body.get("minutes")
        if raw_val is None or not (1 <= int(float(raw_val)) <= 240):
            return web.json_response({"ok": False, "error": "Invalid minutes value"}, status=400)
        mins = int(float(raw_val))
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid minutes value"}, status=400)
    _SCAN_INTERVAL_MINUTES = mins
    _WAKEUP_EVENT.set()
    state = await _load_state_cached(force_fresh=True)
    state["scan_interval_minutes"] = mins
    await _save_state_sync(state)
    return web.json_response({"ok": True, "scan_interval_minutes": mins})
async def handle_test_telegram(request: web.Request) -> web.Response:
    ok = await send_telegram_html(
        "<b>Damru — Test Alert</b>\nTelegram HTML notifications are connected!"
    )
    return web.json_response({"telegram_sent": ok})
async def handle_test_ai(request: web.Request) -> web.Response:
    if not ai_client.is_configured:
        return web.json_response({"status": "error", "error": "AI client not configured"}, status=400)
    try:
        reply = await ai_client.ask(
            "Reply in one short sentence confirming the Damru AI scanner is online.",
            max_tokens=120,
        )
        if not reply or not reply.strip():
            return web.json_response(
                {"status": "error", "model": ai_client.model, "error": "The AI service returned no extractable text."},
                status=502,
            )
        return web.json_response({"status": "ok", "model": ai_client.model, "reply": reply.strip()})
    except Exception:
        logger.exception("AI test endpoint failed")
        return web.json_response(
            {"status": "error", "error": "AI test request failed. Check Render logs for details."},
            status=500,
        )
async def handle_ai_page(request: web.Request) -> web.Response:
    if not AI_CHAT_FILE.exists():
        return web.Response(text="ai_chat.html not found in project root.", status=500)
    return web.Response(text=_read_cached_html(AI_CHAT_FILE), content_type="text/html")
async def handle_ai_models(request: web.Request) -> web.Response:
    configured_models = list(getattr(config, "AI_CHAT_MODELS", []))
    seen: list[str] = []
    for m in [*configured_models, *DEFAULT_AI_MODELS]:
        if m and m not in seen:
            seen.append(m)
    return web.json_response(
        {
            "ok": True,
            "configured": ai_client.is_configured,
            "default_model": config.AI_MODEL if config.AI_MODEL in seen else seen[0],
            "models": [{"id": m, "name": m} for m in seen],
            "capabilities": {
                "web_search_models": list(getattr(config, "AI_WEB_SEARCH_MODELS", [])),
                "thinking_models": list(getattr(config, "AI_THINKING_MODELS", [])),
                "image_models": [getattr(config, "AI_IMAGE_MODEL", "Nano Banana Pro")],
                "deep_research_models": list(getattr(config, "AI_DEEP_RESEARCH_MODELS", [])),
                "thinking_levels": ["low", "medium", "high"],
                "research_levels": ["quick", "standard", "deep"],
            },
        }
    )
async def handle_ai_chat(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON payload."}, status=400)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return web.json_response({"ok": False, "error": "messages list is required."}, status=400)
    try:
        res = await ai_client.chat(
            messages=messages,
            model=body.get("model"),
            thinking_enabled=bool(body.get("thinking", False)),
            thinking_level=str(body.get("thinking_level") or "medium"),
            web_search=bool(body.get("web_search", False)),
            research_level=str(body.get("research_level") or "standard"),
            max_tokens=max(256, min(6000, int(body.get("max_tokens") or config.AI_MAX_TOKENS))),
            chat_id=body.get("chat_id"),
            session_id=body.get("session_id"),
            session_type=str(body.get("session_type") or "CHAT"),
            image_options=body.get("image_options") if isinstance(body.get("image_options"), dict)
else None,
            image_inputs=body.get("image_inputs") if isinstance(body.get("image_inputs"), list) else None,
            image_edit=bool(body.get("image_edit", False)),
        )
        return web.json_response(res, status=200 if res.get("ok") else 400)
    except Exception as exc:
        logger.exception("/api/ai/chat failed")
        return web.json_response({"ok": False, "error": str(exc)}, status=500)
# ==================== REAL-TIME KITE WEBSOCKET & LIVE PRICE HUB ====================
class PriceStreamHub:
    """
    Streams real-time NSE/NFO prices to /ws/prices clients.
    Uses Zerodha KiteTicker WebSocket when a daily token is active, with an
    automatic 2.5s Kite quote-polling fallback if KiteTicker is unavailable.
    """
    def __init__(self) -> None:
        self.clients: set[web.WebSocketResponse] = set()
        self.client_symbols: dict[web.WebSocketResponse, set[str]] = {}
        self.ticks: dict[str, dict] = {}
        self._token_to_sym: dict[int, str] = {}
        self._ticker = None
        self._ticker_token: str = ""
        self._ticker_connected: bool = False
        self._last_ticker_ts: float = 0.0
        self._poll_task: asyncio.Task | None = None
        self._disconnect_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
    def _all_subscribed_symbols(self) -> set[str]:
        syms = set(config.KITE_INDEX_INSTRUMENTS.keys())
        for sset in self.client_symbols.values():
            syms.update(sset)
        return syms
    async def broadcast_ticks(self, updates: dict[str, dict]) -> None:
        if not updates or not self.clients:
            return
        self.ticks.update(updates)
        payload = json.dumps({"type": "ticks", "ticks": updates, "ts": int(time.time() * 1000)})
        dead: list[web.WebSocketResponse] = []
        for ws in list(self.clients):
            try:
                await ws.send_str(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.remove_client(ws)
    def _stop_ticker(self) -> None:
        ticker = self._ticker
        self._ticker = None
        self._ticker_token = ""
        self._ticker_connected = False
        if ticker is None:
            return

        def _graceful_close():
            try:
                ticker.close()
            except Exception:
                pass

        try:
            from twisted.internet import reactor
            if getattr(reactor, "running", False):
                reactor.callFromThread(_graceful_close)
                return
        except Exception:
            pass
        _graceful_close()
    def _sync_ticker_subscriptions(self) -> None:
        if not self._ticker or not self._ticker_connected:
            return
        tokens = list(self._token_to_sym.keys())
        if tokens:
            try:
                self._ticker.subscribe(tokens)
                self._ticker.set_mode(self._ticker.MODE_QUOTE, tokens)
            except Exception as exc:
                logger.debug("KiteTicker subscribe skipped: %s", exc)
    def _ensure_ticker(self, access_token: str) -> None:
        api_key = getattr(config, "KITE_API_KEY", "")
        if KiteTicker is None or not api_key or not access_token:
            return
        if self._ticker is not None and self._ticker_token == access_token:
            self._sync_ticker_subscriptions()
            return
        self._stop_ticker()
        self._loop = asyncio.get_running_loop()
        kws = KiteTicker(api_key, access_token)
        self._ticker = kws
        self._ticker_token = access_token
        def on_ticks(_ws, raw_ticks):
            updates: dict[str, dict] = {}
            now_ms = int(time.time() * 1000)
            for t in raw_ticks or []:
                tok = int(t.get("instrument_token") or 0)
                sym = self._token_to_sym.get(tok)
                ltp = float(t.get("last_price") or 0.0)
                if not sym or ltp <= 0:
                    continue
                ohlc = t.get("ohlc") or {}
                prev_close = float(ohlc.get("close") or 0.0)
                pct = round(((ltp - prev_close) / prev_close) * 100.0, 2) if prev_close > 0 else float(t.get("change") or 0.0)
                updates[sym] = {
                    "ltp": round(ltp, 2),
                    "prev_close": round(prev_close, 2) if prev_close > 0 else None,
                    "pct_change": round(pct, 2),
                    "instrument_token": tok,
                    "ts": now_ms,
                    "source": "kite_ws",
                }
            if updates and self._loop and not self._loop.is_closed():
                self._last_ticker_ts = time.monotonic()
                asyncio.run_coroutine_threadsafe(self.broadcast_ticks(updates), self._loop)
        def on_connect(_ws, _resp):
            self._ticker_connected = True
            self._sync_ticker_subscriptions()
            logger.info("KiteTicker WebSocket connected (%d tokens).", len(self._token_to_sym))
        def on_close(_ws, _code, _reason):
            self._ticker_connected = False
        def on_error(_ws, _code, _reason):
            self._ticker_connected = False
        kws.on_ticks = on_ticks
        kws.on_connect = on_connect
        kws.on_close = on_close
        kws.on_error = on_error
        try:
            kws.connect(threaded=True)
        except Exception as exc:
            logger.warning("KiteTicker connect failed (using quote-poll fallback): %s", exc)
            self._stop_ticker()
    async def _poll_loop(self) -> None:
        try:
            while self.clients:
                try:
                    state = await _load_state_cached()
                    token = state.get("kite_access_token", "")
                    token_ready = bool(token and state.get("kite_token_date") == today_ist_str())
                    if token_ready:
                        kite_client.set_access_token(token)
                        syms = self._all_subscribed_symbols()
                        inst_map = {_kite_instrument_for_symbol(s): s for s in syms if s and s not in ("GIFT NIFTY", "GIFTNIFTY")}
                        # Refresh token mappings & fallback quotes when KiteTicker isn't actively ticking
                        ticker_fresh = self._ticker_connected and (time.monotonic() - self._last_ticker_ts) < 5.0
                        need_tokens = any(
                            s.upper().strip() not in _TOKEN_CACHE for s in syms if s and s not in ("GIFT NIFTY", "GIFTNIFTY")
                        )
                        if (not ticker_fresh or need_tokens) and inst_map:
                            quotes = await kite_client.get_live_quotes(list(inst_map.keys()))
                            updates: dict[str, dict] = {}
                            now_ms = int(time.time() * 1000)
                            for k_inst, orig_sym in inst_map.items():
                                q = (quotes or {}).get(k_inst) or {}
                                ltp = float(q.get("last_price") or 0.0)
                                tok = int(q.get("instrument_token") or 0)
                                if tok > 0:
                                    _TOKEN_CACHE[orig_sym.upper().strip()] = tok
                                    self._token_to_sym[tok] = orig_sym
                                if ltp > 0:
                                    prev_close = float((q.get("ohlc") or {}).get("close") or ltp)
                                    pct = round(((ltp - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0
                                    updates[orig_sym] = {
                                        "ltp": round(ltp, 2),
                                        "prev_close": round(prev_close, 2),
                                        "pct_change": pct,
                                        "instrument_token": tok or None,
                                        "ts": now_ms,
                                        "source": "kite_quote",
                                    }
                            if updates:
                                await self.broadcast_ticks(updates)
                        else:
                            for s in syms:
                                tok = _TOKEN_CACHE.get(s.upper().strip())
                                if tok:
                                    self._token_to_sym[tok] = s
                        if not _is_market_closed():
                            self._ensure_ticker(token)
                        elif self._ticker is not None:
                            self._stop_ticker()
                except Exception as exc:
                    logger.debug("PriceStreamHub poll tick error: %s", exc)
                await asyncio.sleep(15.0 if _is_market_closed() else 2.5)
        except asyncio.CancelledError:
            pass
        finally:
            self._stop_ticker()
    async def add_client(self, ws: web.WebSocketResponse) -> None:
        if self._disconnect_task and not self._disconnect_task.done():
            self._disconnect_task.cancel()
            self._disconnect_task = None
        self.clients.add(ws)
        self.client_symbols[ws] = set(config.KITE_INDEX_INSTRUMENTS.keys())
        if self.ticks:
            try:
                await ws.send_str(json.dumps({"type": "ticks", "ticks": self.ticks, "ts": int(time.time() * 1000)}))
            except Exception:
                pass
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop())
    async def set_client_symbols(self, ws: web.WebSocketResponse, symbols: list[str]) -> None:
        clean = {str(s or "").upper().strip() for s in symbols if str(s or "").strip()}
        clean.update(config.KITE_INDEX_INSTRUMENTS.keys())
        self.client_symbols[ws] = clean
        for s in clean:
            tok = _TOKEN_CACHE.get(s)
            if tok:
                self._token_to_sym[tok] = s
        self._sync_ticker_subscriptions()
    async def _delayed_disconnect(self, grace_seconds: float = 45.0) -> None:
        try:
            await asyncio.sleep(grace_seconds)
            if not self.clients:
                if self._poll_task and not self._poll_task.done():
                    self._poll_task.cancel()
                self._stop_ticker()
        except asyncio.CancelledError:
            pass
    async def remove_client(self, ws: web.WebSocketResponse) -> None:
        self.clients.discard(ws)
        self.client_symbols.pop(ws, None)
        if not self.clients:
            if self._disconnect_task is None or self._disconnect_task.done():
                self._disconnect_task = asyncio.create_task(self._delayed_disconnect(45.0))
    async def shutdown(self) -> None:
        if self._disconnect_task and not self._disconnect_task.done():
            self._disconnect_task.cancel()
            await asyncio.gather(self._disconnect_task, return_exceptions=True)
        for ws in list(self.clients):
            try:
                await ws.close()
            except Exception:
                pass
        self.clients.clear()
        self.client_symbols.clear()
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        self._stop_ticker()
price_hub = PriceStreamHub()
async def handle_ws_prices(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25.0)
    await ws.prepare(request)
    await price_hub.add_client(ws)
    try:
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if data.get("type") == "subscribe" and isinstance(data.get("symbols"), list):
                        await price_hub.set_client_symbols(ws, data["symbols"])
                except Exception:
                    pass
            elif msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                break
    finally:
        await price_hub.remove_client(ws)
    return ws
async def handle_live_price(request: web.Request) -> web.Response:
    """
    On-demand live market price fetch for Order Modal Sync/Swap and Paper Trading Close @
Market.
    Supports ?symbol=RELIANCE&exchange=NSE OR ?
symbols=RELIANCE,INFY,NFO:NIFTY26D0524500CE
    """
    raw_single = request.query.get("symbol", "").strip()
    raw_multi = request.query.get("symbols", "").strip()
    default_exch = request.query.get("exchange", "").strip().upper()
    requested: list[str] = []
    if raw_multi:
        requested.extend([s.strip() for s in raw_multi.split(",") if s.strip()])
    if raw_single:
        requested.append(raw_single)
    requested = list(dict.fromkeys(requested))
    if not requested:
        return web.json_response({"ok": False, "error": "symbol or symbols query param isrequired."}, status=400)
    state = await _load_state_cached()
    access_token, token_ready = await _ensure_today_token(state, allow_auto_login=True)
    kite_keys: dict[str, str] = {}
    for sym in requested:
        up = sym.upper().strip()
        if ":" in up:
            kite_keys[up] = up
        elif default_exch:
            kite_keys[f"{default_exch}:{up}"] = up
        else:
            kite_keys[_kite_instrument_for_symbol(up)] = up
    prices_out: dict[str, dict] = {}
    if token_ready:
        try:
            kite_client.set_access_token(access_token)
            quotes = await kite_client.get_live_quotes(list(kite_keys.keys()))
            now_ms = int(time.time() * 1000)
            for k_inst, orig in kite_keys.items():
                q = (quotes or {}).get(k_inst) or {}
                ltp = float(q.get("last_price") or 0.0)
                if ltp <= 0:
                    continue
                ohlc = q.get("ohlc") or {}
                prev_close = float(ohlc.get("close") or ltp)
                pct = round(((ltp - prev_close) / prev_close) * 100.0, 2) if prev_close else 0.0
                depth = q.get("depth") or {}
                buys = depth.get("buy") or []
                sells = depth.get("sell") or []
                bid = float(buys[0].get("price") or 0.0) if buys and isinstance(buys[0], dict) else 0.0
                ask = float(sells[0].get("price") or 0.0) if sells and isinstance(sells[0], dict) else 0.0
                tok = int(q.get("instrument_token") or 0) or None
                if tok:
                    _TOKEN_CACHE[orig] = tok
                entry = {
                    "ltp": round(ltp, 2),
                    "bid": round(bid, 2) if bid > 0 else None,
                    "ask": round(ask, 2) if ask > 0 else None,
                    "prev_close": round(prev_close, 2),
                    "pct_change": pct,
                    "instrument_token": tok,
                    "ts": now_ms,
                    "source": "kite_live",
                }
                prices_out[orig] = entry
                price_hub.ticks[orig] = entry
        except Exception as exc:
            logger.warning("handle_live_price Kite quote failed: %s", exc)
    # Fallback to latest cached WebSocket tick if Kite quote missed any symbol
    for sym in requested:
        up = sym.upper().strip()
        if up not in prices_out and up in price_hub.ticks:
            prices_out[up] = price_hub.ticks[up]
    if not prices_out:
        return web.json_response(
            {
                "ok": False,
                "error": "Live market price unavailable. Ensure Kite is logged in.",
                "prices": {},
            },
            status=200,
        )
    single_info = prices_out.get(requested[0].upper().strip()) if len(requested) == 1 else None
    return web.json_response(
        {
            "ok": True,
            "prices": prices_out,
            **(single_info or {}),
        }
    )
async def background_loop(app: web.Application):
    while True:
        try:
            if _is_market_closed():
                if _is_market_open_login_window() and getattr(kite_client, "is_auto_login_configured", False):
                    st = await _load_state_cached()
                    await _ensure_today_token(st, allow_auto_login=True)
                sleep_sec = 60.0
            else:
                await _execute_guarded_scan(force=False, skip_dedup=False)
                remaining = (_SCAN_INTERVAL_MINUTES * 60) - (time.monotonic() - _LAST_SCAN_MONO)
                sleep_sec = float(min(30.0, max(5.0, remaining)))
        except Exception as exc:
            logger.error("Background loop error: %s", exc)
            sleep_sec = 30.0
        _WAKEUP_EVENT.clear()
        try:
            await asyncio.wait_for(_WAKEUP_EVENT.wait(), timeout=sleep_sec)
        except asyncio.TimeoutError:
            pass
async def on_startup(app: web.Application):
    try:
        await _load_state_cached(force_fresh=True)
    except Exception as exc:
        logger.warning("Initial state preload skipped: %s", exc)
    if config.ENABLE_BACKGROUND_LOOP:
        app["bg_task"] = asyncio.create_task(background_loop(app))
async def on_cleanup(app: web.Application):
    task = app.get("bg_task")
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    await price_hub.shutdown()
    if _HTTP_SESSION is not None and not _HTTP_SESSION.closed:
        await _HTTP_SESSION.close()
    await ai_client.close()
def create_app() -> web.Application:
    app = web.Application(middlewares=[security_headers_middleware], client_max_size=8 * 1024 * 1024)
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/kite-login", handle_kite_login)
    app.router.add_get("/kite-auto-login", handle_kite_auto_login)
    app.router.add_get("/kite-callback", handle_kite_callback)
    app.router.add_get("/run", handle_run_cycle)
    app.router.add_get("/run-cycle", handle_run_cycle)
    app.router.add_get("/dashboard", handle_dashboard)
    app.router.add_get("/assets/damru-logo.png", handle_damru_logo)
    app.router.add_get("/paper", handle_paper_page)
    app.router.add_get("/api/paper-trades", handle_paper_trades)
    app.router.add_post("/api/paper-trades", handle_paper_trades)
    app.router.add_post("/api/paper-trades/{trade_id}/close", handle_paper_close)
    app.router.add_post("/api/paper-trades/mark", handle_paper_mark)
    app.router.add_get("/watchlist", handle_dashboard)
    app.router.add_get("/api/dashboard-data", handle_dashboard_data)
    app.router.add_get("/api/signal-journal", handle_signal_journal)
    app.router.add_post("/api/replay", handle_replay)
    app.router.add_get("/api/live-execution", handle_live_execution_status)
    app.router.add_post("/api/place-order", handle_place_order)
    app.router.add_post("/api/cancel-order", handle_cancel_order)
    app.router.add_get("/api/scan-frequency", handle_scan_frequency)
    app.router.add_post("/api/scan-frequency", handle_scan_frequency)
    app.router.add_get("/api/candles", handle_candles)
    app.router.add_get("/api/live-price", handle_live_price)
    app.router.add_get("/ws/prices", handle_ws_prices)
    app.router.add_get("/manifest.webmanifest", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/test-telegram", handle_test_telegram)
    app.router.add_get("/test-ai", handle_test_ai)
    app.router.add_get("/ai", handle_ai_page)
    app.router.add_get("/api/ai/models", handle_ai_models)
    app.router.add_post("/api/ai/chat", handle_ai_chat)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app
if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=config.PORT)



