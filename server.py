from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import time, hmac, hashlib, requests, threading, os, json
from datetime import datetime, timezone

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SAVED_KEY = os.environ.get("DELTA_API_KEY", "")
SAVED_SECRET = os.environ.get("DELTA_API_SECRET", "")
SAVED_LOSS = float(os.environ.get("MAX_LOSS", -7.0))
SAVED_PROFIT = float(os.environ.get("MAX_PROFIT", 11.5))
SAVED_MAX_TRADES = int(os.environ.get("MAX_TRADES", 2))
SAVED_TESTNET = os.environ.get("IS_TESTNET", "false").lower() == "true"

JOURNAL_FILE = "journal_history.json"

def get_utc_date():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

def get_today_start_micros():
    now = datetime.now(timezone.utc)
    start_of_day = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
    return int(start_of_day.timestamp() * 1_000_000)

def load_journal():
    if os.path.exists(JOURNAL_FILE):
        try:
            with open(JOURNAL_FILE, "r") as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_journal(journal_data):
    try:
        with open(JOURNAL_FILE, "w") as f:
            json.dump(journal_data, f)
    except:
        pass

journal_db = load_journal()

config = {
    "api_key": SAVED_KEY,
    "api_secret": SAVED_SECRET,
    "base_url": "https://deltaex.org" if SAVED_TESTNET else "https://delta.exchange",
    "max_loss": -abs(SAVED_LOSS),
    "max_profit": abs(SAVED_PROFIT),
    "max_trades": SAVED_MAX_TRADES,
    "is_active": True if SAVED_KEY else False,
    "is_locked": False,
    "status": "ACTIVE" if SAVED_KEY else "IDLE",
    "current_day": get_utc_date(),
    "trades_today": 0,
    "realized_pnl": 0.0,
    "unrealized_pnl": 0.0,
    "trade_list": [],
    "live_positions": [],
    "logs": ["Live Position & Trade Tracker Connected!"] if SAVED_KEY else ["Waiting for API Key..."]
}

class SetupData(BaseModel):
    api_key: str
    api_secret: str
    is_testnet: bool
    max_loss: float
    max_profit: float
    max_trades: int = 2

def add_log(msg):
    ts = time.strftime("%H:%M:%S")
    config["logs"].insert(0, f"[{ts}] {msg}")
    config["logs"] = config["logs"][:50]

def delta_request(method, path, payload=""):
    if not config["api_key"]:
        return {}
    ts = str(int(time.time()))
    msg = f"{method}{ts}{path}{payload}"
    sig = hmac.new(config["api_secret"].encode(), msg.encode(), hashlib.sha256).hexdigest()
    headers = {
        "api-key": config["api_key"],
        "timestamp": ts,
        "signature": sig,
        "Content-Type": "application/json"
    }
    url = config["base_url"] + path
    try:
        if method == "GET":
            return requests.get(url, headers=headers, timeout=6).json()
        elif method == "DELETE":
            return requests.delete(url, headers=headers, timeout=6).json()
        elif method == "POST":
            return requests.post(url, headers=headers, data=payload, timeout=6).json()
    except Exception as e:
        return {"error": str(e)}

def fetch_live_data():
    if not config["api_key"]:
        return
    
    # १. सर्व Live Open Positions आणणे
    pos_res = delta_request("GET", "/v2/positions/margined")
    raw_positions = pos_res.get("result", [])
    if not isinstance(raw_positions, list):
        raw_positions = []
        
    active_pos = []
    total_unrealized = 0.0
    for p in raw_positions:
        size = float(p.get("size", 0))
        if size != 0:
            upnl = float(p.get("unrealized_pnl", 0))
            total_unrealized += upnl
            active_pos.append({
                "product_id": p.get("product_id"),
                "symbol": p.get("product_symbol", f"ID-{p.get('product_id')}"),
                "side": "LONG" if size > 0 else "SHORT",
                "size": abs(size),
                "entry_price": round(float(p.get("entry_price", 0)), 2),
                "mark_price": round(float(p.get("mark_price", 0)), 2),
                "pnl_usd": round(upnl, 2),
                "pnl_inr": round(upnl * 86, 0)
            })
    config["live_positions"] = active_pos
    config["unrealized_pnl"] = round(total_unrealized, 2)

    # २. आज दिवसभरात झालेल्या सर्व ट्रेड्सची यादी (Fills) थेट Delta मधून आणणे
    start_ts = get_today_start_micros()
    fills_res = delta_request("GET", f"/v2/fills?start_time={start_ts}")
    fills = fills_res.get("result", [])
    if isinstance(fills, list):
        # फक्त नवीन पोझिशन उघडलेल्या किंवा बंद झालेल्या ऑर्डर्स मोजणे
        unique_orders = {}
        today_realized = 0.0
        for f in fills:
            oid = f.get("order_id")
            rpnl = float(f.get("realized_pnl", 0))
            today_realized += rpnl
            if oid not in unique_orders:
                unique_orders[oid] = {
                    "trade_no": len(unique_orders) + 1,
                    "symbol": f.get("product_symbol", "CRYPTO"),
                    "side": f.get("side", "").upper(),
                    "size": f.get("size", 0),
                    "price": round(float(f.get("price", 0)), 2),
                    "pnl_usd": round(rpnl, 2),
                    "pnl_inr": round(rpnl * 86, 0),
                    "time": f.get("created_at", "")[11:19]
                }
        
        # २ ऑर्डर्स (Buy + Sell) मिळून १ पूर्ण ट्रेड होतो; किंवा उघडलेल्या ऑर्डर्सची संख्या मोजणे
        entry_trades = [o for o in unique_orders.values() if o["pnl_usd"] == 0]
        closed_trades = [o for o in unique_orders.values() if o["pnl_usd"] != 0]
        
        config["trades_today"] = max(len(entry_trades), len(closed_trades))
        config["realized_pnl"] = round(today_realized, 2)
        config["trade_list"] = list(unique_orders.values())

def update_today_journal():
    today = config["current_day"]
    total_pnl = round(config["realized_pnl"] + config["unrealized_pnl"], 2)
    journal_db[today] = {
        "date": today,
        "trades": config["trades_today"],
        "pnl_usd": total_pnl,
        "pnl_inr": round(total_pnl * 86, 0),
        "status": config["status"],
        "trade_details": config["trade_list"]
    }
    save_journal(journal_db)

def execute_kill_switch(reason="Limit Crossed"):
    add_log(f"ALERT: KILL SWITCH ({reason})! Closing all trades...")
    config["status"] = "TRIGGERED_LOCKED"
    config["is_active"] = False
    config["is_locked"] = True
    
    delta_request("DELETE", "/v2/orders/all")
    
    res = delta_request("GET", "/v2/positions/margined")
    positions = res.get("result", [])
    if isinstance(positions, list):
        for pos in positions:
            size = float(pos.get("size", 0))
            if size != 0:
                side = "sell" if size > 0 else "buy"
                payload = f'{{"product_id": {pos["product_id"]}, "size": {abs(int(size))}, "side": "{side}", "order_type": "market_order"}}'
                delta_request("POST", "/v2/orders", payload)
                add_log(f"Auto-Closed {pos.get('product_symbol', pos['product_id'])}")
            
    update_today_journal()
    add_log("ACCOUNT LOCKED FOR TODAY!")

def background_watchdog():
    while True:
        today = get_utc_date()
        if today != config["current_day"]:
            update_today_journal()
            config["current_day"] = today
            config["trades_today"] = 0
            config["realized_pnl"] = 0.0
            config["unrealized_pnl"] = 0.0
            config["trade_list"] = []
            config["live_positions"] = []
            if config["api_key"]:
                config["is_active"] = True
                config["is_locked"] = False
                config["status"] = "ACTIVE"
                add_log("New Trading Day Started! Limits Reset.")

        if config["api_key"] and (config["is_active"] or config["is_locked"]):
            fetch_live_data()
            update_today_journal()

            if config["is_locked"]:
                if len(config["live_positions"]) > 0:
                    add_log("BLOCKED: Trade attempted while LOCKED! Closing immediately...")
                    execute_kill_switch("Account Locked")
            
            elif config["is_active"]:
                # जर २ पेक्षा जास्त ट्रेड्स घेतले तर लगेच बंद करा
                if config["trades_today"] > config["max_trades"]:
                    execute_kill_switch(f"Max {config['max_trades']} Trades Exceeded")
                elif config["trades_today"] >= config["max_trades"] and len(config["live_positions"]) == 0:
                    config["is_active"] = False
                    config["is_locked"] = True
                    config["status"] = "LOCKED (2/2 Trades Done)"
                    update_today_journal()
                    add_log("2/2 Trades Completed! Account LOCKED.")

                total_daily_pnl = config["realized_pnl"] + config["unrealized_pnl"]
                if total_daily_pnl <= config["max_loss"]:
                    execute_kill_switch(f"Daily Loss Limit Hit (${total_daily_pnl:.2f})")
                elif total_daily_pnl >= config["max_profit"]:
                    execute_kill_switch(f"Daily Profit Target Hit (${total_daily_pnl:.2f})")

        time.sleep(3)

threading.Thread(target=background_watchdog, daemon=True).start()

@app.post("/update-rules")
def update_rules(data: SetupData):
    if data.api_key: config["api_key"] = data.api_key
    if data.api_secret: config["api_secret"] = data.api_secret
    config["base_url"] = "https://deltaex.org" if data.is_testnet else "https://delta.exchange"
    config["max_loss"] = -abs(data.max_loss)
    config["max_profit"] = abs(data.max_profit)
    config["max_trades"] = data.max_trades
    config["is_active"] = True
    config["is_locked"] = False
    config["status"] = "ACTIVE"
