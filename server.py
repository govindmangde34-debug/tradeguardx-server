from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import time, hmac, hashlib, requests, threading, os
from datetime import datetime, timezone

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Render Environment मधून कायमस्वरूपी माहिती घेणे
SAVED_KEY = os.environ.get("DELTA_API_KEY", "")
SAVED_SECRET = os.environ.get("DELTA_API_SECRET", "")
SAVED_LOSS = float(os.environ.get("MAX_LOSS", -7.0))       # अंदाजे ₹600 लॉस
SAVED_PROFIT = float(os.environ.get("MAX_PROFIT", 11.5))   # अंदाजे ₹1000 प्रॉफिट
SAVED_MAX_TRADES = int(os.environ.get("MAX_TRADES", 2))    # दिवसात जास्तीत जास्त 2 ट्रेड्स
SAVED_TESTNET = os.environ.get("IS_TESTNET", "false").lower() == "true"

def get_utc_date():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")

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
    "in_position": False,
    "realized_pnl": 0.0,
    "last_unrealized": 0.0,
    "logs": ["Strict Guard Active: Max 2 Trades & -₹600 (-$7) Daily Loss Limit!"] if SAVED_KEY else ["Waiting for API Key..."]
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
            return requests.get(url, headers=headers, timeout=5).json()
        elif method == "DELETE":
            return requests.delete(url, headers=headers, timeout=5).json()
        elif method == "POST":
            return requests.post(url, headers=headers, data=payload, timeout=5).json()
    except Exception as e:
        return {"error": str(e)}

def execute_kill_switch(reason="Limit Crossed"):
    add_log(f"ALERT: KILL SWITCH ({reason})! Closing all trades...")
    config["status"] = "TRIGGERED_LOCKED"
    config["is_active"] = False
    config["is_locked"] = True
    
    delta_request("DELETE", "/v2/orders/all")
    
    res = delta_request("GET", "/v2/positions/margined")
    positions = res.get("result", [])
    for pos in positions:
        size = pos.get("size", 0)
        if size != 0:
            side = "sell" if size > 0 else "buy"
            payload = f'{{"product_id": {pos["product_id"]}, "size": {abs(size)}, "side": "{side}", "order_type": "market_order"}}'
            delta_request("POST", "/v2/orders", payload)
            add_log(f"Auto-Closed Position ID {pos['product_id']}")
            
    add_log("ACCOUNT LOCKED FOR TODAY! Any new trade will be auto-closed.")

def background_watchdog():
    while True:
        # दररोज सकाळी 5:30 IST (00:00 UTC) ला नवीन दिवसासाठी ऑटो-रीसेट
        today = get_utc_date()
        if today != config["current_day"]:
            config["current_day"] = today
            config["trades_today"] = 0
            config["realized_pnl"] = 0.0
            config["last_unrealized"] = 0.0
            config["in_position"] = False
            if config["api_key"]:
                config["is_active"] = True
                config["is_locked"] = False
                config["status"] = "ACTIVE"
                add_log("New Trading Day Started! Limits & Trade Count Reset to 0.")

        if config["api_key"] and (config["is_active"] or config["is_locked"]):
            res = delta_request("GET", "/v2/positions/margined")
            positions = res.get("result", [])
            active_positions = [p for p in positions if p.get("size", 0) != 0]
            unrealized = sum(float(p.get("unrealized_pnl", 0)) for p in active_positions)

            # जर अकाउंट LOCKED असेल आणि नवीन ट्रेड घेतला तर लगेच बंद करा
            if config["is_locked"]:
                if len(active_positions) > 0:
                    add_log("BLOCKED: Trade attempted while LOCKED! Closing immediately...")
                    execute_kill_switch("Account Locked")
            
            elif config["is_active"]:
                # ट्रेड सुरू आणि बंद झाल्याची नोंद ठेवणे
                if len(active_positions) > 0:
                    if not config["in_position"]:
                        config["in_position"] = True
                        config["trades_today"] += 1
                        add_log(f"Trade #{config['trades_today']} Opened.")
                        
                        # जर 2 पेक्षा जास्त ट्रेड उघडला तर लगेच बंद करा
                        if config["trades_today"] > config["max_trades"]:
                            execute_kill_switch(f"Max {config['max_trades']} Trades Exceeded")
                            continue
                    config["last_unrealized"] = unrealized
                else:
                    if config["in_position"]:
                        config["in_position"] = False
                        config["realized_pnl"] += config["last_unrealized"]
                        config["last_unrealized"] = 0.0
                        add_log(f"Trade #{config['trades_today']} Closed. Total Daily PnL: ${config['realized_pnl']:.2f}")
                        
                        # जर दिवसाचे 2 ट्रेड्स पूर्ण झाले तर अकाउंट लॉक करा
                        if config["trades_today"] >= config["max_trades"]:
                            config["is_active"] = False
                            config["is_locked"] = True
                            config["status"] = "LOCKED (2/2 Trades Done)"
                            add_log("2/2 Trades Completed! Account LOCKED for the rest of the day.")
                            continue

                # एकूण दिवसाचा नफा-तोटा (Realized + Unrealized) तपासणे
                total_daily_pnl = config["realized_pnl"] + unrealized
                if total_daily_pnl <= config["max_loss"]:
                    execute_kill_switch(f"Daily Loss Limit Hit (${total_daily_pnl:.2f})")
                elif total_daily_pnl >= config["max_profit"]:
                    execute_kill_switch(f"Daily Profit Target Hit (${total_daily_pnl:.2f})")

        time.sleep(2)

threading.Thread(target=background_watchdog, daemon=True).start()

@app.post("/update-rules")
def update_rules(data: SetupData):
    if data.api_key:
        config["api_key"] = data.api_key
    if data.api_secret:
        config["api_secret"] = data.api_secret
    config["base_url"] = "https://deltaex.org" if data.is_testnet else "https://delta.exchange"
    config["max_loss"] = -abs(data.max_loss)
    config["max_profit"] = abs(data.max_profit)
    config["max_trades"] = data.max_trades
    config["is_active"] = True
    config["is_locked"] = False
    config["status"] = "ACTIVE"
    add_log(f"Rules Updated: Max {config['max_trades']} Trades | Loss: ${config['max_loss']} | Profit: ${config['max_profit']}")
    return {"message": "Strict Guard Active"}

@app.post("/kill-switch")
def manual_kill():
    execute_kill_switch("Manual Kill Switch")
    return {"status": "Kill switch executed"}

@app.get("/status")
def get_status():
    if not config["api_key"]:
        return {"status": config["status"], "pnl": 0.0, "trades_today": 0, "positions": [], "logs": config["logs"]}
    res = delta_request("GET", "/v2/positions/margined")
    positions = res.get("result", [])
    unrealized = sum(float(p.get("unrealized_pnl", 0)) for p in positions if p.get("size", 0) != 0)
    total_pnl = config["realized_pnl"] + unrealized
    return {
        "status": config["status"],
        "pnl": round(total_pnl, 2),
        "realized_pnl": round(config["realized_pnl"], 2),
        "trades_today": config["trades_today"],
        "positions": positions,
        "logs": config["logs"]
    }

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
