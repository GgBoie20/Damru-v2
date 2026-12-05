"""Damru configuration; credentials are supplied through environment variables."""
import os
from pathlib import Path
from dotenv import load_dotenv
load_dotenv()
def _bool(k, d=False):
    v=os.getenv(k)
    return d if v is None else v.strip().lower() in {"1","true","yes","on"}
def _int(k,d):
    try: return int(os.getenv(k,str(d)).strip())
    except (TypeError,ValueError): return d
def _float(k,d):
    try: return float(os.getenv(k,str(d)).strip())
    except (TypeError,ValueError): return d
PORT=_int("PORT",10000)
APP_VERSION=os.getenv("APP_VERSION","2.0.0").strip()
STRATEGY_VERSION=os.getenv("STRATEGY_VERSION","damru-quant-ai-v2").strip()
KITE_API_KEY=os.getenv("KITE_API_KEY","").strip(); KITE_API_SECRET=os.getenv("KITE_API_SECRET","").strip()
KITE_USER_ID=os.getenv("KITE_USER_ID","").strip(); KITE_PASSWORD=os.getenv("KITE_PASSWORD","").strip()
KITE_TOTP_SECRET="".join(os.getenv("KITE_TOTP_SECRET","").split()).upper()
KITE_AUTO_LOGIN_COOLDOWN_SECONDS=_int("KITE_AUTO_LOGIN_COOLDOWN_SECONDS",60)
LIVE_TRADING_ENABLED=_bool("LIVE_TRADING_ENABLED",False)
ZERO_IP_API_KEY=os.getenv("ZERO_IP_API_KEY","").strip(); ZERO_IP_IPV6=os.getenv("ZERO_IP_IPV6","").strip()
ZERO_IP_PROXY_URL=os.getenv("ZERO_IP_PROXY_URL","http://proxy.6.snipy.io:8000").strip()
KITE_MARKET_OPEN_LOGIN_TIME=os.getenv("KITE_MARKET_OPEN_LOGIN_TIME","09:05").strip()
TELEGRAM_BOT_TOKEN=os.getenv("TELEGRAM_BOT_TOKEN","").strip(); TELEGRAM_CHAT_ID=os.getenv("TELEGRAM_CHAT_ID","").strip()
GITHUB_TOKEN=os.getenv("GITHUB_TOKEN","").strip(); GIST_ID=os.getenv("GIST_ID","").strip(); GIST_STATE_FILENAME="kite_assistant_state.json"
DATABASE_PATH=os.getenv("DATABASE_PATH",str(Path(__file__).with_name("data")/"damru.db"))
AI_ANALYSIS_ENABLED=_bool("AI_ANALYSIS_ENABLED",True); AI_API_URL=os.getenv("AI_API_URL","").strip()
AI_BEARER_TOKEN=os.getenv("AI_BEARER_TOKEN","").strip(); AI_MASTER_KEY_B64=os.getenv("AI_MASTER_KEY_B64","").strip().strip('"')
AI_MODEL=os.getenv("AI_MODEL","Gemini 4 Hydrogen").strip().strip('"'); AI_UGDN_ID=os.getenv("AI_UGDN_ID","").strip(); AI_USER_ID=os.getenv("AI_USER_ID","").strip()
AI_WEB_SEARCH=_bool("AI_WEB_SEARCH",False); AI_MAX_TOKENS=_int("AI_MAX_TOKENS",2500); AI_TIMEOUT_SECONDS=_float("AI_TIMEOUT_SECONDS",50.0)
AI_CHAT_MODELS=["Gemini 4 Hydrogen","Gemini 4 Argon","Gemini 3.1 Pro","GPT 6.2 Astra","Opus 5.5 Fast","Claude Sonnet 5.5","Grok 4.7","Kimi K3.1 Pro","Nano Banana Pro"]
AI_IMAGE_MODEL=os.getenv("AI_IMAGE_MODEL","Nano Banana Pro").strip().strip('"'); AI_THINKING_BUDGET=_int("AI_THINKING_BUDGET",2048)
# Conservative capability defaults: broaden only after the upstream provider is verified.
AI_WEB_SEARCH_MODELS=["Gemini 4 Hydrogen"]
AI_THINKING_MODELS=[m for m in AI_CHAT_MODELS if m not in {"Grok 4.7", AI_IMAGE_MODEL}]
AI_DEEP_RESEARCH_MODELS=["Gemini 4 Hydrogen", "Gemini 4 Argon"]
CHARTINK_REFERER_URL=os.getenv("CHARTINK_REFERER_URL","https://chartink.com/screener/t1-1102396").strip(); CHARTINK_SCAN_CLAUSE=os.getenv("CHARTINK_SCAN_CLAUSE","").strip()
MARKET_HOURS_ONLY=_bool("MARKET_HOURS_ONLY",True); ENABLE_BACKGROUND_LOOP=_bool("ENABLE_BACKGROUND_LOOP",False); SCHEDULER_AUTO_START=_bool("SCHEDULER_AUTO_START",False)
SCAN_INTERVAL_SECONDS=_int("SCAN_INTERVAL_SECONDS",300); MIN_SCAN_INTERVAL_SECONDS=_int("MIN_SCAN_INTERVAL_SECONDS",60); MAX_SCAN_INTERVAL_SECONDS=_int("MAX_SCAN_INTERVAL_SECONDS",86400)
DATA_STALE_AFTER_SECONDS=_int("DATA_STALE_AFTER_SECONDS",900); SCAN_RETRY_LIMIT=_int("SCAN_RETRY_LIMIT",2); SCAN_RETRY_BASE_SECONDS=_float("SCAN_RETRY_BASE_SECONDS",2.0); CRITICAL_FAILURE_LIMIT=_int("CRITICAL_FAILURE_LIMIT",5)
DEFAULT_CANDLE_TIMEFRAME=os.getenv("DEFAULT_CANDLE_TIMEFRAME","5minute").strip(); AI_FREQUENCY=os.getenv("AI_FREQUENCY","every_scan").strip(); DASHBOARD_REFRESH_SECONDS=_int("DASHBOARD_REFRESH_SECONDS",20)
MAX_ALERTS_PER_DAY=_int("MAX_ALERTS_PER_DAY",15); MIDDAY_CHOP_START=os.getenv("MIDDAY_CHOP_START","11:30").strip(); MIDDAY_CHOP_END=os.getenv("MIDDAY_CHOP_END","13:15").strip()
POSITION_ALERT_COOLDOWN_SECONDS=_int("POSITION_ALERT_COOLDOWN_SECONDS",300); SETUP_COOLDOWN_MINUTES=_int("SETUP_COOLDOWN_MINUTES",45)
QUANT_SHORTLIST_LIMIT=_int("QUANT_SHORTLIST_LIMIT",12); DEEP_ANALYSIS_LIMIT=_int("DEEP_ANALYSIS_LIMIT",8); AI_RANK_LIMIT=_int("AI_RANK_LIMIT",5)
MAX_RISK_PER_TRADE_PCT=_float("MAX_RISK_PER_TRADE_PCT",1.0); MAX_OPEN_RISK_PCT=_float("MAX_OPEN_RISK_PCT",2.5); MAX_DAILY_LOSS_PCT=_float("MAX_DAILY_LOSS_PCT",3.0)
MAX_TRADES_PER_DAY=_int("MAX_TRADES_PER_DAY",6); MAX_SIMULTANEOUS_TRADES=_int("MAX_SIMULTANEOUS_TRADES",3); MIN_RISK_REWARD=_float("MIN_RISK_REWARD",1.4)
MAX_OPTION_SPREAD_PCT=_float("MAX_OPTION_SPREAD_PCT",3.0); MIN_OPTION_VOLUME=_int("MIN_OPTION_VOLUME",25000); MIN_OPTION_OI=_int("MIN_OPTION_OI",50000)
SCANNER_CAPITAL=_float("SCANNER_CAPITAL",100000.0); SCANNER_DAILY_PNL=_float("SCANNER_DAILY_PNL",0.0); SCANNER_OPEN_RISK=_float("SCANNER_OPEN_RISK",0.0)
SCANNER_OPEN_TRADES=_int("SCANNER_OPEN_TRADES",0); SCANNER_TRADES_TODAY=_int("SCANNER_TRADES_TODAY",0); MAX_POSITION_VALUE_PCT=_float("MAX_POSITION_VALUE_PCT",25.0)
ESTIMATED_COST_BPS=_float("ESTIMATED_COST_BPS",12.0); RISK_SLIPPAGE_BPS=_float("RISK_SLIPPAGE_BPS",5.0); SIGNAL_JOURNAL_LIMIT=_int("SIGNAL_JOURNAL_LIMIT",250)
EQUITY_PNL_MILESTONE_PCT=_float("EQUITY_PNL_MILESTONE_PCT",1.0); EQUITY_PEAK_MIN_PCT=_float("EQUITY_PEAK_MIN_PCT",1.5); EQUITY_PULLBACK_WARN_PCT=_float("EQUITY_PULLBACK_WARN_PCT",0.8)
FNO_PNL_MILESTONE_PCT=_float("FNO_PNL_MILESTONE_PCT",5.0); FNO_PEAK_MIN_PCT=_float("FNO_PEAK_MIN_PCT",8.0); FNO_PULLBACK_WARN_PCT=_float("FNO_PULLBACK_WARN_PCT",3.5)
KITE_INDEX_INSTRUMENTS={"NIFTY 50":"NSE:NIFTY 50","BANK NIFTY":"NSE:NIFTY BANK","FINNIFTY":"NSE:NIFTY FIN SERVICE","SENSEX":"BSE:SENSEX"}
DEFAULT_WATCHLIST_SYMBOLS=["RELIANCE","HDFCBANK","ICICIBANK","INFY","TCS","SBIN","AXISBANK","TATAMOTORS"]
SCAN_PROFILES={"scalping":{"primary":"1minute,5minute","context":"15minute,60minute","horizon":"minutes"},"intraday":{"primary":"5minute,15minute","context":"60minute,day","horizon":"same_day"},"swing":{"primary":"15minute,60minute,day","context":"week","horizon":"days_to_weeks"},"positional":{"primary":"day,week","context":"month","horizon":"weeks_to_months"}}
PAPER_BROKERAGE_PER_ORDER=_float("PAPER_BROKERAGE_PER_ORDER",20.0); PAPER_SLIPPAGE_BPS=_float("PAPER_SLIPPAGE_BPS",5.0)



