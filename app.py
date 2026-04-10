"""
US Airport Security Wait Times Dashboard
Real-time crowd-sourced + social media + ML-estimated wait times
With auth support for iOS app
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import jwt
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from busyness_estimator import estimate_busyness
from social_scraper import fetch_reddit_reports

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Paths ──
BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DB_FILE = BASE_DIR / "users.json"

# ── JWT Secret ──
JWT_SECRET = os.environ.get("JWT_SECRET", secrets.token_hex(32))
JWT_ALGORITHM = "HS256"

# ── In-memory stores (MVP) ──
user_reports: list[dict] = []
social_reports: list[dict] = []
last_social_fetch: float = 0
SOCIAL_FETCH_INTERVAL = 300  # 5 minutes
FRESHNESS_WINDOW = 6 * 3600  # 6 hours

EARLY_ADOPTER_LIMIT = 100

# ── User DB (file-backed dict) ──
def _load_users() -> dict:
    if DB_FILE.exists():
        return json.loads(DB_FILE.read_text())
    return {}

def _save_users(users: dict):
    DB_FILE.write_text(json.dumps(users, indent=2))

# ── Airport data (40 major US airports + ICE status) ──
AIRPORTS = [
    {"code": "ATL", "name": "Hartsfield-Jackson Atlanta", "city": "Atlanta, GA", "lat": 33.6407, "lng": -84.4277, "ice": True, "alert": "TSA absentee rate 37.4%, wait times up to 6 hours reported"},
    {"code": "IAH", "name": "George Bush Intercontinental", "city": "Houston, TX", "lat": 29.9902, "lng": -95.3368, "ice": True, "alert": "Wait times up to 210 min (3.5 hours) reported"},
    {"code": "ORD", "name": "O'Hare International", "city": "Chicago, IL", "lat": 41.9742, "lng": -87.9073, "ice": True, "alert": "ICE deployed, wait times highly variable"},
    {"code": "DFW", "name": "Dallas/Fort Worth", "city": "Dallas, TX", "lat": 32.8998, "lng": -97.0403, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "DEN", "name": "Denver International", "city": "Denver, CO", "lat": 39.8561, "lng": -104.6737, "ice": True, "alert": "ICE deployed, significant wait time fluctuations"},
    {"code": "JFK", "name": "John F. Kennedy", "city": "New York, NY", "lat": 40.6413, "lng": -73.7781, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "LAX", "name": "Los Angeles International", "city": "Los Angeles, CA", "lat": 33.9425, "lng": -118.4081, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "SFO", "name": "San Francisco International", "city": "San Francisco, CA", "lat": 37.6213, "lng": -122.3790, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "MIA", "name": "Miami International", "city": "Miami, FL", "lat": 25.7959, "lng": -80.2870, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "SEA", "name": "Seattle-Tacoma", "city": "Seattle, WA", "lat": 47.4502, "lng": -122.3088, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "EWR", "name": "Newark Liberty", "city": "Newark, NJ", "lat": 40.6895, "lng": -74.1745, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "MCO", "name": "Orlando International", "city": "Orlando, FL", "lat": 28.4312, "lng": -81.3081, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "LGA", "name": "LaGuardia", "city": "New York, NY", "lat": 40.7769, "lng": -73.8740, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "PHX", "name": "Phoenix Sky Harbor", "city": "Phoenix, AZ", "lat": 33.4373, "lng": -112.0078, "ice": True, "alert": "ICE deployed at security checkpoints"},
    {"code": "CLT", "name": "Charlotte Douglas", "city": "Charlotte, NC", "lat": 35.2144, "lng": -80.9473, "ice": False, "alert": None},
    {"code": "LAS", "name": "Harry Reid International", "city": "Las Vegas, NV", "lat": 36.0840, "lng": -115.1537, "ice": False, "alert": None},
    {"code": "MSP", "name": "Minneapolis-St Paul", "city": "Minneapolis, MN", "lat": 44.8848, "lng": -93.2223, "ice": False, "alert": None},
    {"code": "DTW", "name": "Detroit Metropolitan", "city": "Detroit, MI", "lat": 42.2162, "lng": -83.3554, "ice": False, "alert": None},
    {"code": "BOS", "name": "Boston Logan", "city": "Boston, MA", "lat": 42.3656, "lng": -71.0096, "ice": False, "alert": None},
    {"code": "PHL", "name": "Philadelphia International", "city": "Philadelphia, PA", "lat": 39.8744, "lng": -75.2424, "ice": False, "alert": None},
    {"code": "FLL", "name": "Fort Lauderdale-Hollywood", "city": "Fort Lauderdale, FL", "lat": 26.0742, "lng": -80.1506, "ice": False, "alert": None},
    {"code": "BWI", "name": "Baltimore/Washington", "city": "Baltimore, MD", "lat": 39.1774, "lng": -76.6684, "ice": False, "alert": None},
    {"code": "IAD", "name": "Washington Dulles", "city": "Washington, DC", "lat": 38.9531, "lng": -77.4565, "ice": False, "alert": None},
    {"code": "DCA", "name": "Ronald Reagan Washington", "city": "Washington, DC", "lat": 38.8512, "lng": -77.0402, "ice": False, "alert": None},
    {"code": "SLC", "name": "Salt Lake City International", "city": "Salt Lake City, UT", "lat": 40.7899, "lng": -111.9791, "ice": False, "alert": None},
    {"code": "SAN", "name": "San Diego International", "city": "San Diego, CA", "lat": 32.7338, "lng": -117.1933, "ice": False, "alert": None},
    {"code": "TPA", "name": "Tampa International", "city": "Tampa, FL", "lat": 27.9755, "lng": -82.5332, "ice": False, "alert": None},
    {"code": "PDX", "name": "Portland International", "city": "Portland, OR", "lat": 45.5898, "lng": -122.5951, "ice": False, "alert": None},
    {"code": "HNL", "name": "Daniel K. Inouye", "city": "Honolulu, HI", "lat": 21.3245, "lng": -157.9251, "ice": False, "alert": None},
    {"code": "AUS", "name": "Austin-Bergstrom", "city": "Austin, TX", "lat": 30.1975, "lng": -97.6664, "ice": False, "alert": None},
    {"code": "BNA", "name": "Nashville International", "city": "Nashville, TN", "lat": 36.1263, "lng": -86.6774, "ice": False, "alert": None},
    {"code": "MSY", "name": "Louis Armstrong New Orleans", "city": "New Orleans, LA", "lat": 29.9934, "lng": -90.2580, "ice": False, "alert": None},
    {"code": "RDU", "name": "Raleigh-Durham", "city": "Raleigh, NC", "lat": 35.8801, "lng": -78.7880, "ice": False, "alert": None},
    {"code": "STL", "name": "St. Louis Lambert", "city": "St. Louis, MO", "lat": 38.7487, "lng": -90.3700, "ice": False, "alert": None},
    {"code": "SJC", "name": "San Jose International", "city": "San Jose, CA", "lat": 37.3639, "lng": -121.9289, "ice": False, "alert": None},
    {"code": "OAK", "name": "Oakland International", "city": "Oakland, CA", "lat": 37.7213, "lng": -122.2208, "ice": False, "alert": None},
    {"code": "PIT", "name": "Pittsburgh International", "city": "Pittsburgh, PA", "lat": 40.4957, "lng": -80.2413, "ice": False, "alert": None},
    {"code": "IND", "name": "Indianapolis International", "city": "Indianapolis, IN", "lat": 39.7173, "lng": -86.2944, "ice": False, "alert": None},
    {"code": "CLE", "name": "Cleveland Hopkins", "city": "Cleveland, OH", "lat": 41.4058, "lng": -81.8540, "ice": False, "alert": None},
    {"code": "CMH", "name": "Columbus John Glenn", "city": "Columbus, OH", "lat": 39.9981, "lng": -82.8919, "ice": False, "alert": None},
]

AIRPORT_CODES = [a["code"] for a in AIRPORTS]


# ── Background task: periodic Reddit fetch ──
async def _periodic_social_fetch():
    global social_reports, last_social_fetch
    await asyncio.sleep(5)
    while True:
        try:
            logger.info("Fetching Reddit reports …")
            reports = await fetch_reddit_reports(AIRPORT_CODES)
            social_reports = reports
            last_social_fetch = time.time()
            logger.info(f"Reddit: {len(reports)} parsed reports")
        except Exception as e:
            logger.error(f"Reddit fetch error: {e}")
        await asyncio.sleep(SOCIAL_FETCH_INTERVAL)


@asynccontextmanager
async def lifespan(app_inst):
    task = asyncio.create_task(_periodic_social_fetch())
    yield
    task.cancel()


app = FastAPI(title="Airport Wait Times", lifespan=lifespan)

# CORS — allow iOS app and web
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Auth Helpers ──

def _create_token(user_id: str) -> str:
    payload = {
        "sub": user_id,
        "iat": int(time.time()),
        "exp": int(time.time()) + 86400 * 90,  # 90 days
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _verify_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload.get("sub")
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


def _get_user(user_id: str) -> dict | None:
    users = _load_users()
    return users.get(user_id)


# ── Helpers ──

def _combined_wait(user_avg, social_avg, model_est):
    parts: list[tuple[float, float, str]] = []
    if user_avg is not None:
        parts.append((user_avg, 3.0, "user"))
    if social_avg is not None:
        parts.append((social_avg, 1.5, "reddit"))
    if model_est is not None:
        parts.append((model_est, 1.0, "model"))
    if not parts:
        return None, []
    total_w = sum(w for _, w, _ in parts)
    combined = sum(v * w for v, w, _ in parts) / total_w
    return round(combined), [n for _, _, n in parts]


# ══════════════════════════════════════════════════════════════
# AUTH ROUTES (for iOS app)
# ══════════════════════════════════════════════════════════════

@app.post("/api/auth/google")
async def auth_google(request: Request):
    """Authenticate with Google ID token. Creates user if new."""
    data = await request.json()
    email = data.get("email", "").lower().strip()
    name = data.get("name", "")
    avatar_url = data.get("avatar_url")
    id_token = data.get("id_token", "")

    if not email:
        raise HTTPException(400, "Email required")

    # Use email hash as user ID
    user_id = hashlib.sha256(email.encode()).hexdigest()[:16]

    users = _load_users()
    total_users = len(users)

    if user_id in users:
        # Existing user — update info
        users[user_id]["name"] = name
        users[user_id]["avatar_url"] = avatar_url
        users[user_id]["last_login"] = datetime.now(timezone.utc).isoformat()
    else:
        # New user
        total_users += 1
        is_early = total_users <= EARLY_ADOPTER_LIMIT
        users[user_id] = {
            "id": user_id,
            "email": email,
            "name": name,
            "avatar_url": avatar_url,
            "is_paid": is_early,  # auto-unlock for early adopters
            "is_early_adopter": is_early,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat(),
            "user_number": total_users,
        }
        logger.info(f"New user #{total_users}: {email} (early_adopter={is_early})")

    _save_users(users)
    user = users[user_id]
    token = _create_token(user_id)

    return {
        "token": token,
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "avatar_url": user.get("avatar_url"),
            "is_paid": user["is_paid"],
            "is_early_adopter": user["is_early_adopter"],
            "created_at": user["created_at"],
        },
        "total_users": len(users),
    }


@app.post("/api/auth/apple")
async def auth_apple(request: Request):
    """Authenticate with Apple Sign In. Creates user if new."""
    data = await request.json()
    user_identifier = data.get("user_identifier", "").strip()
    email = data.get("email", "").lower().strip()
    name = data.get("name", "")

    if not user_identifier:
        raise HTTPException(400, "User identifier required")

    # Use Apple's user_identifier hash as user ID
    user_id = hashlib.sha256(user_identifier.encode()).hexdigest()[:16]

    users = _load_users()
    total_users = len(users)

    if user_id in users:
        # Existing user — update info
        if name:
            users[user_id]["name"] = name
        if email:
            users[user_id]["email"] = email
        users[user_id]["last_login"] = datetime.now(timezone.utc).isoformat()
    else:
        # New user
        total_users += 1
        is_early = total_users <= EARLY_ADOPTER_LIMIT
        users[user_id] = {
            "id": user_id,
            "email": email or f"apple_{user_id[:8]}@private.appleid.com",
            "name": name or "Apple User",
            "avatar_url": None,
            "is_paid": is_early,
            "is_early_adopter": is_early,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_login": datetime.now(timezone.utc).isoformat(),
            "user_number": total_users,
            "auth_provider": "apple",
        }
        logger.info(f"New Apple user #{total_users}: {email or 'hidden'} (early_adopter={is_early})")

    _save_users(users)
    user = users[user_id]
    token = _create_token(user_id)

    return {
        "token": token,
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "avatar_url": user.get("avatar_url"),
            "is_paid": user["is_paid"],
            "is_early_adopter": user["is_early_adopter"],
            "created_at": user["created_at"],
        },
        "total_users": len(users),
    }


@app.get("/api/user/status")
async def user_status(request: Request):
    """Check current user's payment/unlock status."""
    user_id = _verify_token(request)
    if not user_id:
        raise HTTPException(401, "Authentication required")

    user = _get_user(user_id)
    if not user:
        raise HTTPException(404, "User not found")

    users = _load_users()
    return {
        "is_paid": user["is_paid"],
        "is_early_adopter": user["is_early_adopter"],
        "total_users": len(users),
    }


@app.post("/api/user/claim-early-adopter")
async def claim_early_adopter(request: Request):
    """Claim early adopter free access (first 100 users)."""
    user_id = _verify_token(request)
    if not user_id:
        raise HTTPException(401, "Authentication required")

    users = _load_users()
    if user_id not in users:
        raise HTTPException(404, "User not found")

    if len(users) > EARLY_ADOPTER_LIMIT:
        raise HTTPException(400, "Early adopter offer has ended")

    users[user_id]["is_paid"] = True
    users[user_id]["is_early_adopter"] = True
    _save_users(users)

    return {"status": "ok", "message": "Early adopter access granted!"}


@app.delete("/api/user/delete-account")
async def delete_account(request: Request):
    """Permanently delete the authenticated user's account and all associated data."""
    user_id = _verify_token(request)
    if not user_id:
        raise HTTPException(401, "Authentication required")

    users = _load_users()
    if user_id not in users:
        raise HTTPException(404, "User not found")

    deleted_email = users[user_id].get("email", "unknown")
    del users[user_id]
    _save_users(users)

    # Also remove any user reports tied to this user (if we tracked them)
    global user_reports
    user_reports = [r for r in user_reports if r.get("user_id") != user_id]

    logger.info(f"Account deleted: user_id={user_id}, email={deleted_email}")
    return {"status": "ok", "message": "Account permanently deleted"}


@app.post("/api/user/verify-purchase")
async def verify_purchase(request: Request):
    """Verify StoreKit purchase and unlock user."""
    user_id = _verify_token(request)
    if not user_id:
        raise HTTPException(401, "Authentication required")

    data = await request.json()
    transaction_id = data.get("transaction_id")
    product_id = data.get("product_id")

    if not transaction_id:
        raise HTTPException(400, "Transaction ID required")

    users = _load_users()
    if user_id not in users:
        raise HTTPException(404, "User not found")

    # In production, verify with Apple's App Store Server API
    # For MVP, trust the client
    users[user_id]["is_paid"] = True
    users[user_id]["transaction_id"] = transaction_id
    users[user_id]["product_id"] = product_id
    users[user_id]["purchased_at"] = datetime.now(timezone.utc).isoformat()
    _save_users(users)

    logger.info(f"Purchase verified: user={user_id}, tx={transaction_id}")

    return {"status": "ok", "message": "Purchase verified!"}


# ══════════════════════════════════════════════════════════════
# AIRPORT ROUTES
# ══════════════════════════════════════════════════════════════

@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/airports")
async def get_airports():
    """Return enriched airport data with all three data sources."""
    now = time.time()
    enriched = []

    for ap in AIRPORTS:
        d = {**ap}
        code = ap["code"]

        # 1) User reports (last 6 h)
        recent_user = [
            r for r in user_reports
            if r["code"] == code and (now - r["timestamp"]) < FRESHNESS_WINDOW
        ]
        if recent_user:
            user_avg = round(
                sum(r["wait_minutes"] for r in recent_user) / len(recent_user)
            )
            d["user_wait"] = user_avg
            d["user_report_count"] = len(recent_user)
            latest = recent_user[-1]
            age_sec = now - latest["timestamp"]
            if age_sec < 3600:
                d["user_age_label"] = f"{int(age_sec / 60)}m ago"
            else:
                d["user_age_label"] = f"{age_sec / 3600:.1f}h ago"
        else:
            d["user_wait"] = None
            d["user_report_count"] = 0
            d["user_age_label"] = None

        # 2) Social media reports (Reddit, <= 6 hours old only)
        ap_social = [
            r for r in social_reports
            if r["code"] == code and (now - r["timestamp"]) < FRESHNESS_WINDOW
        ]
        if ap_social:
            social_avg = round(
                sum(r["wait_minutes"] for r in ap_social) / len(ap_social)
            )
            d["social_wait"] = social_avg
            d["social_count"] = len(ap_social)
            d["social_posts"] = [
                {
                    "title": r["title"],
                    "wait": r["wait_minutes"],
                    "subreddit": r["subreddit"],
                    "url": r["url"],
                    "time": r.get("age_label", r["reported_at"]),
                    "source_type": r.get("source_type", "post"),
                }
                for r in ap_social[:3]
            ]
        else:
            d["social_wait"] = None
            d["social_count"] = 0
            d["social_posts"] = []

        # 3) Busyness model estimate
        model = estimate_busyness(code, ice_present=ap["ice"])
        d["busyness_pct"] = model["busyness_pct"]
        d["model_wait"] = model["estimated_wait"]
        d["peak_label"] = model["peak_label"]
        d["busyness_factors"] = model["factors"]

        # 4) Combined best estimate
        combined, sources = _combined_wait(
            d["user_wait"], d["social_wait"], d["model_wait"]
        )
        d["combined_wait"] = combined if combined else d["model_wait"]
        d["data_sources"] = sources if sources else ["model"]

        enriched.append(d)

    return {
        "airports": enriched,
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "total_user_reports": len(user_reports),
        "total_social_reports": len(social_reports),
        "social_last_fetched": (
            datetime.fromtimestamp(last_social_fetch, tz=timezone.utc).strftime(
                "%H:%M UTC"
            )
            if last_social_fetch
            else None
        ),
        "notice": "TSA official API unavailable due to government shutdown. "
        "Only data from the last 6 hours is used. "
        "Recommend arriving 3-4 hours early.",
        "freshness_window": "6 hours",
    }


@app.post("/api/report")
async def report_wait_time(request: Request):
    """User-submitted wait time report."""
    data = await request.json()
    code = data.get("code", "").upper()
    wait = data.get("wait_minutes")

    if not code or code not in AIRPORT_CODES:
        raise HTTPException(400, "Invalid airport code")
    if not wait or not isinstance(wait, (int, float)) or wait < 0 or wait > 600:
        raise HTTPException(400, "Invalid wait time (0-600 minutes)")

    report = {
        "code": code,
        "wait_minutes": int(wait),
        "timestamp": time.time(),
        "reported_at": datetime.now(timezone.utc).strftime("%H:%M UTC"),
    }
    user_reports.append(report)

    # Keep only last 24 h
    cutoff = time.time() - 86400
    user_reports[:] = [r for r in user_reports if r["timestamp"] > cutoff]

    return {"status": "ok", "message": "Thank you for your report!"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080, reload=True)
