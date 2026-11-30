from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import time, hmac, hashlib, requests, threading, os

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

config = {
    "api_key": "",
    "api_secret": "",
    "base_url": "https://delta.exchange",
    "max_loss": -50.0,
    "max_profit": 100.0,
    "is_active": False,
    "is_locked": False,
    "status": "IDLE",
    "logs": ["Cloud Server Ready. Waiting for API Key..."]
}

class SetupData(BaseModel):
    api_key: str
    api_secret: str
    is_testnet: bool
    max_loss: float
    max_profit: float
    max_trades: int = 5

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

def execute_kill_switch():
    add_log("ALERT: KILL SWITCH ACTIVATED! Closing all trades...")
    config["status"] = "TRIGGERED_LOCKED"
    config["is_active"] = False
    config["is_locked"] = True
    
    # 1. Sarva open orders cancel kara
    delta_request("DELETE", "/v2/orders/all")
    
    # 2. Sarva open positions market rate var close kara
    res = delta_request("GET", "/v2/positions/margined")
    positions = res.get("result", [])
    for pos in positions:
        size = pos.get("size", 0)
        if size != 0:
            side = "sell" if size > 0 else "buy"
            payload = f'{{"product_id": {pos["product_id"]}, "size": {abs(size)}, "side": "{side}", "order_type": "market_order"}}'
            delta_request("POST", "/v2/orders", payload)
            add_log(f"Closed Position ID {pos['product_id']}")
            
    add_log("Account Locked! Mobile & Web trades will be auto-closed.")

# 24/7 Background Watchdog (App band asla tari chalu rahate)
def background_watchdog():
    while True:
        if config["api_key"] and (config["is_active"] or config["is_locked"]):
            res = delta_request("GET", "/v2/positions/margined")
            positions = res.get("result", [])
            
            # Jar account LOCKED asel ani mobile varun navin trade ghetla tar lagach band kara
            if config["is_locked"]:
                for pos in positions:
                    if pos.get("size", 0) != 0:
                        add_log("BLOCKED: New trade detected while locked! Auto-closing...")
                        execute_kill_switch()
            
            # Jar Guard ACTIVE asel tar PnL check kara
            elif config["is_active"]:
                pnl = sum(float(p.get("unrealized_pnl", 0)) for p in positions)
                if pnl <= config["max_loss"]:
                    add_log(f"Max Loss Hit (${pnl:.2f}). Triggering Kill Switch.")
                    execute_kill_switch()
                elif pnl >= config["max_profit"]:
                    add_log(f"Profit Target Hit (${pnl:.2f}). Locking Profit.")
                    execute_kill_switch()
        time.sleep(2)

threading.Thread(target=background_watchdog, daemon=True).start()

@app.post("/update-rules")
def update_rules(data: SetupData):
    config["api_key"] = data.api_key
    config["api_secret"] = data.api_secret
    config["base_url"] = "https://deltaex.org" if data.is_testnet else "https://delta.exchange"
    config["max_loss"] = -abs(data.max_loss)
    config["max_profit"] = abs(data.max_profit)
    config["is_active"] = True
    config["is_locked"] = False
    config["status"] = "ACTIVE"
    add_log(f"Guard Started! Loss Limit: ${config['max_loss']} | Profit Target: ${config['max_profit']}")
    return {"message": "Guard Active"}

@app.post("/kill-switch")
def manual_kill():
    execute_kill_switch()
    return {"status": "Kill switch executed"}

@app.get("/status")
def get_status():
    if not config["api_key"]:
        return {"status": config["status"], "pnl": 0.0, "positions": [], "logs": config["logs"]}
    res = delta_request("GET", "/v2/positions/margined")
    positions = res.get("result", [])
    pnl = sum(float(p.get("unrealized_pnl", 0)) for p in positions)
    return {
        "status": config["status"],
        "pnl": round(pnl, 2),
        "positions": positions,
        "logs": config["logs"]
    }

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
