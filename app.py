"""
Zone Inspect — visual zone-based inspection system.

Workflow:
  1. Upload a reference image of the assembly
  2. Define inspection zones (rectangles)
  3. Upload zone photos one by one — the system matches each photo to a zone
  4. All zones checked → done
"""

# Load .env before any other imports that use os.environ
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv not installed — env vars must be set externally

import io
import qrcode
import secrets
import os as _os
import json
import uuid
import base64
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, Response, request, jsonify, render_template, send_file, make_response, redirect
from skimage.metrics import structural_similarity as ssim
from auto_blend import auto_blend_images, detect_codes
import r2_storage as r2
import recipes as recipes_mod

# ─── MongoDB ──────────────────────────────────────────────────────────────────
# MongoClient connects lazily and reconnects on its own, so availability is
# decided by configuration, not by a one-shot check at startup: a transient
# Atlas/network failure during boot must not leave the app without a DB until
# the next restart. Requests made during an outage fail; later ones recover.
try:
    from pymongo import MongoClient
    _MONGO_URI = _os.environ.get("MONGODB_URI", "")
    if _MONGO_URI:
        _mongo = MongoClient(_MONGO_URI, serverSelectionTimeoutMS=5000)
        _mongo_db = _mongo.get_default_database()
        _results_col = _mongo_db["inspection_results"]
        _templates_col = _mongo_db["templates"]
        _versions_col = _mongo_db["recipe_versions"]
        _samples_col = _mongo_db["samples"]
        MONGO_AVAILABLE = True
        try:
            _results_col.create_index("timestamp", unique=False)
            _results_col.create_index("result_id", unique=True)
            _templates_col.create_index("id", unique=True)
            _versions_col.create_index([("recipe_id", 1), ("version", 1)],
                                       unique=True)
            _samples_col.create_index("id", unique=True)
            _samples_col.create_index("recipe_id")
            print(f"🍃 MongoDB: connected to {_mongo_db.name}", flush=True)
        except Exception as _e:
            print(f"⚠️  MongoDB not reachable at startup ({_e}) — "
                  "will keep retrying on each request", flush=True)
    else:
        MONGO_AVAILABLE = False
        print("⚠️  MONGODB_URI not set — results stored in R2 only")
except ImportError:
    MONGO_AVAILABLE = False
    print("⚠️  pymongo not installed — results stored in R2 only")

# ─── Neural Engine (optional, graceful fallback to OpenCV) ────────────────────
try:
    from nn_engine import (match_score_nn, analyze_defects_nn,
                           locate_and_extract_nn, similarity_nn,
                           similarity_nn_batch, similarity_nn_from_feats,
                           similarity_nn_cached, reference_features,
                           reference_sift, defect_preprocess,
                           estimate_homography,
                           extract_features, extract_features_batch,
                           align_photo_to_ref, NN_DEVICE,
                           find_weights, WeightsError)
    import calibration as calibration_mod
    NN_AVAILABLE = True
except ImportError:
    NN_AVAILABLE = False

# ─── Config ───────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
TEMPLATE_DIR = BASE_DIR / "saved_templates"

UPLOAD_DIR.mkdir(exist_ok=True)
TEMPLATE_DIR.mkdir(exist_ok=True)

# Очистка uploads при старте (шаблоны не трогаем)
for f in UPLOAD_DIR.iterdir():
    if f.is_file():
        f.unlink()

ALLOWED_EXT = {"png", "jpg", "jpeg", "bmp", "webp"}

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["MAX_CONTENT_LENGTH"] = int(
    _os.environ.get("MAX_UPLOAD_MB", 128)) * 1024 * 1024
app.secret_key = _os.environ.get("FLASK_SECRET") or secrets.token_hex(32)
if not _os.environ.get("FLASK_SECRET"):
    print("⚠️  FLASK_SECRET not set — sessions will reset on restart")

app.config["BASE_URL"] = _os.environ.get("BASE_URL", "")
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

# Cache-bust: меняется при каждом рестарте → браузер всегда грузит свежие файлы
_CACHE_BUST = str(int(time.time()))


@app.context_processor
def _inject_cache_bust():
    return dict(v=_CACHE_BUST)


# The model itself loads on the first check; verify its weights file now so a
# missing or damaged file shows up at startup (log + /healthz), not mid-shift.
NN_WEIGHTS_ERROR = None
if NN_AVAILABLE:
    try:
        find_weights()
        print(f"🧠 Neural engine: ON ({NN_DEVICE})")
    except WeightsError as _e:
        NN_WEIGHTS_ERROR = str(_e)
        print(f"❌ Neural engine: zone checks will fail — {_e}")
else:
    print("⚙️  Neural engine: OFF — using OpenCV fallback")

# ─── In-memory session store ─────────────────────────────────────────────────
# session_id → { "ref_path": Path, "ref_img": ndarray, "zones": [...], "checked": {...} }
sessions: dict[str, dict] = {}

# mobile_token → {"sid": session_id, "ts": last_bound}
# Authoritative copy lives in memory (single gunicorn worker); the file only
# lets phones survive a service restart without re-scanning the QR code.
_MOBILE_TOKENS_PATH = BASE_DIR / ".mobile_tokens.json"
_MOBILE_TOKENS_LOCK = threading.Lock()
_MOBILE_TOKEN_TTL = 7 * 86400


def _read_mobile_tokens_file() -> dict:
    try:
        with open(_MOBILE_TOKENS_PATH) as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    now = time.time()
    tokens = {}
    for t, v in raw.items():
        if isinstance(v, str):  # legacy format: token → sid
            v = {"sid": v, "ts": now}
        if isinstance(v, dict) and (v.get("sid") or v.get("recipe")
                                    or v.get("mode") == "station_cam"):
            tokens[t] = v
    return tokens


_mobile_tokens: dict[str, dict] = _read_mobile_tokens_file()


def _persist_mobile_tokens():
    """Write tokens atomically (tmp + rename). Caller holds the lock."""
    now = time.time()
    for t in [t for t, v in _mobile_tokens.items()
              if now - v.get("ts", 0) > _MOBILE_TOKEN_TTL]:
        del _mobile_tokens[t]
    tmp = _MOBILE_TOKENS_PATH.with_suffix(".tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(_mobile_tokens, f)
        _os.replace(tmp, _MOBILE_TOKENS_PATH)
    except OSError:
        pass


def _get_token_session(token: str) -> str | None:
    """Get session_id for a mobile token."""
    entry = _mobile_tokens.get(token)
    return entry.get("sid") if entry else None


def _bind_token(token: str, sid: str):
    """Point a mobile token at a session. Caller holds the lock."""
    _mobile_tokens[token] = {"sid": sid, "ts": time.time()}
    _persist_mobile_tokens()


# session_id → list of uploaded photo blobs (bytes) from mobile
mobile_photos: dict[str, list[dict]] = {}   # sid → check results of phone photos, not yet shown on the desktop

# Thread pool for background R2 uploads (non-blocking save)
_r2_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="r2")
# r2.append_line is download + append + upload: serialize to not lose lines
_r2_append_lock = threading.Lock()

# ─── Session TTL cleanup (60 min) ────────────────────────────────────────────
SESSION_TTL = 1800  # seconds (30 min)


def _cleanup_sessions():
    """Remove sessions inactive for more than SESSION_TTL."""
    import gc
    import ctypes
    try:
        _libc = ctypes.CDLL("libc.so.6")
        _malloc_trim = _libc.malloc_trim
    except (OSError, AttributeError):
        _malloc_trim = None  # macOS / non-glibc
    while True:
        time.sleep(120)  # check every 2 min
        now = time.time()
        expired = [sid for sid, s in sessions.items()
                   if now - s.get("_last_active", s.get("_created", 0))
                   > s.get("_ttl", SESSION_TTL)]
        for sid in expired:
            sessions.pop(sid, None)
            _save_locks.pop(sid, None)
            # Clean mobile photos for this session
            mobile_photos.pop(sid, None)
            # Mobile tokens are kept (they expire by TTL): the desktop can
            # rebind its token to a fresh session so the phone keeps working.
        if expired:
            gc.collect()
            if _malloc_trim:
                _malloc_trim(0)  # return freed memory to OS
        try:
            _cleanup_station_cams()
        except Exception:
            pass
        # Purge stale login attempts / lockouts
        cutoff = now - 3600
        for ip in list(_login_attempts):
            _login_attempts[ip] = [
                t for t in _login_attempts[ip] if t > cutoff]
            if not _login_attempts[ip]:
                del _login_attempts[ip]
        for ip in list(_login_lockouts):
            if _login_lockouts[ip] < now:
                del _login_lockouts[ip]
        # Log memory usage summary
        n_sess = len(sessions)
        n_photos = sum(len(v) for v in mobile_photos.values())
        n_checked = sum(len(s.get("checked", {})) for s in sessions.values())
        if n_sess or expired:
            import logging
            logging.getLogger(__name__).info(
                "Sessions: %d active, %d expired | checked zones in mem: %d | mobile photos queued: %d",
                n_sess, len(expired), n_checked, n_photos)


_cleanup_thread = threading.Thread(target=_cleanup_sessions, daemon=True)
_cleanup_thread.start()

# ─── Auth: access key system ─────────────────────────────────────────────────
AUTH_KEYS_PATH = BASE_DIR / "auth_keys.json"
AUTH_COOKIE = "pcb_auth_key"
AUTH_COOKIE_MAX_AGE = 30 * 86400  # 30 days

# ─── Brute-force protection ──────────────────────────────────────────────────
# Keys are ~95-bit random strings, so this only throttles noise. Kept mild:
# a factory floor often shares one public IP, and a lockout hits every station.
_LOGIN_MAX_ATTEMPTS = 10      # per window
_LOGIN_WINDOW = 60            # seconds
_LOGIN_LOCKOUT = 120          # seconds after exceeding limit
_login_attempts: dict[str, list[float]] = {}  # ip -> [timestamps]
_login_lockouts: dict[str, float] = {}        # ip -> lockout_until


def _client_ip() -> str:
    """Real client IP. Behind the local nginx, trust its X-Real-IP (nginx
    resolves the Cloudflare CF-Connecting-IP via the realip module)."""
    addr = request.remote_addr or "unknown"
    if addr in ("127.0.0.1", "::1"):
        return request.headers.get("X-Real-IP", addr)
    return addr


def _load_auth_keys() -> dict:
    """Load auth_keys.json (users + api_keys)."""
    if AUTH_KEYS_PATH.exists():
        with open(AUTH_KEYS_PATH) as f:
            return json.load(f)
    return {}


def _check_auth():
    """Return username if valid auth, else None.
    Sets request.auth_scope = 'full' | 'read'.
    Sets request.auth_role  = 'admin' | 'lead' | 'operator' | 'api'.
    Sets request.auth_group = group string | None (admin).
    """
    key = request.cookies.get(AUTH_COOKIE) or request.headers.get("X-Auth-Key")
    if not key:
        return None
    data = _load_auth_keys()
    # Regular user key
    entry = data.get("users", {}).get(key)
    if entry:
        request.auth_scope = "full"
        request.auth_role = entry.get("role", "operator")
        request.auth_group = entry.get("group")  # None for admin
        return entry["name"]
    # API key (apk_ prefix)
    api_entry = data.get("api_keys", {}).get(key)
    if api_entry:
        request.auth_scope = api_entry.get("scope", "read")
        request.auth_role = "api"
        request.auth_group = api_entry.get("group")  # None = all groups
        return f"api:{api_entry['name']}"
    return None


# Routes that don't require auth
_PUBLIC_PREFIXES = ("/login", "/static/", "/api/mobile/",
                    "/mobile", "/doc", "/license", "/healthz",
                    "/robots.txt", "/sitemap.xml")


def _require_read_scope():
    """Return 403 JSON if current auth lacks read scope."""
    scope = getattr(request, "auth_scope", "full")
    if scope not in ("read", "station", "full"):
        return jsonify({"error": "Forbidden: insufficient scope"}), 403
    return None


def _require_full_scope():
    """Return 403 JSON if current auth is read-only (API key)."""
    scope = getattr(request, "auth_scope", "full")
    if scope != "full":
        return jsonify({"error": "Forbidden: read-only API key"}), 403
    return None


def _require_lead_or_admin():
    """Return 403 JSON if current user is not admin or lead."""
    role = getattr(request, "auth_role", "")
    if role not in ("admin", "lead"):
        return jsonify({"error": "Forbidden: requires admin or lead role"}), 403
    return None


def _group_filter(field: str = "group", shared: bool = False) -> dict:
    """Return MongoDB filter dict restricting by group.
    Admin/API see everything; operators see own group.
    shared=True also includes records with empty/missing group (shared).
    """
    grp = getattr(request, "auth_group", None)
    if grp is None:
        return {}
    if shared:
        return {"$or": [{field: grp}, {field: {"$exists": False}}, {field: ""}]}
    return {field: grp}


@app.before_request
def _require_auth():
    path = request.path
    # Public routes — no auth needed
    for prefix in _PUBLIC_PREFIXES:
        if path.startswith(prefix):
            return None
    # Check auth
    user = _check_auth()
    if not user:
        # API calls get 401 JSON, browsers get redirect
        if request.path.startswith("/api/"):
            return jsonify({"error": "Unauthorized"}), 401
        if path.startswith("/r/"):       # come back to the result after login
            from urllib.parse import quote
            return redirect("/login?next=" + quote(path, safe="/"))
        return redirect("/login")
    # Tag request with user
    request.auth_user = user
    # Read-only API keys can only access /api/v1/ GET routes
    scope = getattr(request, "auth_scope", "full")
    if scope == "read":
        if path.startswith("/api/v1/") and request.method == "GET":
            return None
        return jsonify({"error": "Forbidden: read-only API key"}), 403
    # Station keys (a robot) run inspections through /api/v1/station/ and read
    # like a read-only key; nothing else.
    if scope == "station":
        if path.startswith("/api/v1/station/") or (
                path.startswith("/api/v1/") and request.method == "GET"):
            return None
        return jsonify({"error": "Forbidden: station API key"}), 403


@app.after_request
def _no_cache(resp):
    # Никакого кеширования — всегда свежие данные
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    # Security headers
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
    resp.headers["X-XSS-Protection"] = "1; mode=block"
    return resp


@app.route("/login", methods=["GET"])
def login_page():
    return render_template("login.html")


@app.route("/login", methods=["POST"])
def login_submit():
    ip = _client_ip()
    now = time.time()

    # Check lockout
    locked_until = _login_lockouts.get(ip, 0)
    if now < locked_until:
        remaining = int(locked_until - now)
        return jsonify({"error": f"Too many attempts. Retry in {remaining}s"}), 429

    data = request.get_json(silent=True) or {}
    key = data.get("key", "").strip()
    keys = _load_auth_keys()
    entry = keys.get("users", {}).get(key)
    if not entry:
        # Record failed attempt
        attempts = _login_attempts.setdefault(ip, [])
        attempts.append(now)
        # Trim old attempts outside the window
        attempts[:] = [t for t in attempts if now - t < _LOGIN_WINDOW]
        if len(attempts) >= _LOGIN_MAX_ATTEMPTS:
            _login_lockouts[ip] = now + _LOGIN_LOCKOUT
            _login_attempts.pop(ip, None)
            app.logger.warning("Login brute-force lockout: ip=%s", ip)
            return jsonify({"error": f"Too many attempts. Retry in {_LOGIN_LOCKOUT}s"}), 429
        return jsonify({"error": "Invalid access key"}), 403

    # Success — clear attempts
    _login_attempts.pop(ip, None)
    _login_lockouts.pop(ip, None)
    resp = jsonify({"status": "ok", "user": entry["name"]})
    resp.set_cookie(AUTH_COOKIE, key, max_age=AUTH_COOKIE_MAX_AGE,
                    httponly=True, samesite="Lax")
    return resp


@app.route("/logout")
def logout():
    resp = redirect("/login")
    resp.delete_cookie(AUTH_COOKIE)
    return resp


@app.route("/healthz")
def healthz():
    """Liveness + dependency check for external uptime monitoring.
    503 when a configured dependency is down (e.g. MongoDB unreachable)."""
    checks = {"nn": NN_AVAILABLE}
    healthy = True
    if NN_WEIGHTS_ERROR:
        checks["nn_weights"] = "missing or invalid"
        healthy = False
    if _os.environ.get("MONGODB_URI"):
        try:
            _mongo.admin.command("ping")
            checks["mongo"] = "ok"
        except Exception:
            checks["mongo"] = "down"
            healthy = False
    else:
        checks["mongo"] = "not configured"
    return jsonify({"status": "ok" if healthy else "degraded",
                    **checks}), 200 if healthy else 503


@app.route("/doc")
def doc_page():
    return render_template("doc.html")


@app.route("/license")
def license_page():
    license_path = BASE_DIR / "LICENSE"
    if not license_path.exists():
        return "LICENSE file not found", 404
    return send_file(license_path, mimetype="text/plain")


@app.route("/robots.txt")
def robots_txt():
    base = app.config["BASE_URL"] or request.host_url.rstrip("/")
    lines = [
        "User-agent: *",
        "Allow: /doc",
        "Allow: /login",
        "Allow: /license",
        "Disallow: /api/",
        "Disallow: /uploads/",
        "Disallow: /static/",
        "",
        f"Sitemap: {base}/sitemap.xml",
    ]
    resp = make_response("\n".join(lines), 200)
    resp.headers["Content-Type"] = "text/plain"
    return resp


@app.route("/sitemap.xml")
def sitemap_xml():
    base = app.config["BASE_URL"] or request.host_url.rstrip("/")
    urls = [
        (f"{base}/doc", "monthly", "0.8"),
        (f"{base}/login", "yearly", "0.3"),
        (f"{base}/license", "yearly", "0.1"),
    ]
    xml_parts = ['<?xml version="1.0" encoding="UTF-8"?>',
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, freq, prio in urls:
        xml_parts.append(f"  <url><loc>{loc}</loc>"
                         f"<changefreq>{freq}</changefreq>"
                         f"<priority>{prio}</priority></url>")
    xml_parts.append("</urlset>")
    resp = make_response("\n".join(xml_parts), 200)
    resp.headers["Content-Type"] = "application/xml"
    return resp


# ─── Helpers ──────────────────────────────────────────────────────────────────
def _allowed(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXT


def _save_upload(file_storage) -> Path:
    ext = file_storage.filename.rsplit(".", 1)[1].lower()
    safe_name = f"{uuid.uuid4().hex}.{ext}"
    path = UPLOAD_DIR / safe_name
    file_storage.save(str(path))
    return path


def _img_to_b64(img: np.ndarray) -> str:
    """BGR numpy → base64 JPEG."""
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return base64.b64encode(buf.tobytes()).decode()


def _file_to_b64(path: Path) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def _crop_zone(img: np.ndarray, zone: dict) -> np.ndarray:
    """Вырезаем зону из изображения по нормализованным координатам (0..1)."""
    h, w = img.shape[:2]
    x1 = int(zone["x"] * w)
    y1 = int(zone["y"] * h)
    x2 = int((zone["x"] + zone["w"]) * w)
    y2 = int((zone["y"] + zone["h"]) * h)
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    return img[y1:y2, x1:x2]


def _precompute_anchor_crops(sid, ref_img, zones):
    """Crop square patches around per-zone anchor points for template matching on mobile."""
    h, w = ref_img.shape[:2]
    patch_frac = 0.08  # 8% of image dimension
    patch_sz = int(max(h, w) * patch_frac)
    half = patch_sz // 2
    all_crops = {}  # {zone_index: [crop1, crop2]}
    for zi, zone in enumerate(zones):
        zone_anchors = zone.get("anchors", [])
        if not zone_anchors:
            continue
        crops = []
        for a in zone_anchors[:2]:
            cx = int(a["x"] * w)
            cy = int(a["y"] * h)
            x1 = max(0, cx - half)
            y1 = max(0, cy - half)
            x2 = min(w, cx + half)
            y2 = min(h, cy + half)
            crop = ref_img[y1:y2, x1:x2]
            if crop.size > 0:
                crop = cv2.resize(crop, (96, 96))
            crops.append(crop)
        all_crops[zi] = crops
    sessions[sid]["_anchor_crops"] = all_crops


def _normalize_lighting(img: np.ndarray) -> np.ndarray:
    """
    Нормализация освещения: CLAHE в LAB-пространстве.
    Убирает влияние бликов и неравномерного освещения.
    """
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    l = clahe.apply(l)
    lab = cv2.merge([l, a, b])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _glare_mask(gray: np.ndarray, threshold: int = 220) -> np.ndarray:
    """
    Маска бликов — яркие пятна, которые нужно исключить из анализа.
    Возвращает маску: 255 = нормальный пиксель, 0 = блик.
    """
    _, bright = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY)
    # Расширяем область блика чтобы захватить ореол
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    bright = cv2.dilate(bright, kernel, iterations=1)
    return cv2.bitwise_not(bright)


def _match_score(zone_crop: np.ndarray, photo: np.ndarray) -> float:
    """
    Скор определения: насколько зона присутствует в фото.
    Neural engine (EfficientNet-B4) при наличии, иначе OpenCV fallback.
    """
    if NN_AVAILABLE:
        return match_score_nn(zone_crop, photo)

    # ── OpenCV fallback ──────────────────────────────────────────────────
    # Нормализуем освещение перед всеми операциями
    zone_n = _normalize_lighting(zone_crop)
    photo_n = _normalize_lighting(photo)
    ref_gray = cv2.cvtColor(zone_n, cv2.COLOR_BGR2GRAY)
    photo_gray = cv2.cvtColor(photo_n, cv2.COLOR_BGR2GRAY)

    # 1. Multi-scale template matching: ищем зону в фото на разных масштабах
    best_tmpl = 0.0
    rh, rw = ref_gray.shape[:2]
    ph, pw = photo_gray.shape[:2]
    for scale in [0.5, 0.7, 0.85, 1.0, 1.2, 1.5, 2.0]:
        tw = int(rw * scale)
        th = int(rh * scale)
        if tw >= pw or th >= ph or tw < 16 or th < 16:
            continue
        tmpl = cv2.resize(ref_gray, (tw, th))
        res = cv2.matchTemplate(photo_gray, tmpl, cv2.TM_CCOEFF_NORMED)
        best_tmpl = max(best_tmpl, float(res.max()))

    # 2. SIFT feature matching
    sift = cv2.SIFT_create(nfeatures=1500)
    kp1, des1 = sift.detectAndCompute(ref_gray, None)
    kp2, des2 = sift.detectAndCompute(photo_gray, None)
    sift_score = 0.0
    if des1 is not None and des2 is not None and len(des1) > 4 and len(des2) > 4:
        bf = cv2.BFMatcher(cv2.NORM_L2)
        matches = bf.knnMatch(des1, des2, k=2)
        good = [m for m_pair in matches if len(m_pair) == 2
                for m, n in [m_pair] if m.distance < 0.7 * n.distance]
        sift_score = min(len(good) / max(len(kp1), 1), 1.0)

    # 3. Histogram correlation (на нормализованных изображениях)
    hist_a = cv2.calcHist([zone_n], [0, 1, 2], None,
                          [32, 32, 32], [0, 256] * 3)
    hist_b = cv2.calcHist([photo_n], [0, 1, 2], None,
                          [32, 32, 32], [0, 256] * 3)
    cv2.normalize(hist_a, hist_a)
    cv2.normalize(hist_b, hist_b)
    hist_corr = max(cv2.compareHist(hist_a, hist_b, cv2.HISTCMP_CORREL), 0)

    # 4. Edge-based matching (устойчиво к бликам — края не зависят от яркости)
    ref_edges = cv2.Canny(ref_gray, 50, 150)
    photo_edges = cv2.Canny(photo_gray, 50, 150)
    edge_score = 0.0
    for scale in [0.7, 0.85, 1.0, 1.2, 1.5]:
        tw = int(rw * scale)
        th = int(rh * scale)
        if tw >= pw or th >= ph or tw < 16 or th < 16:
            continue
        tmpl_e = cv2.resize(ref_edges, (tw, th))
        res_e = cv2.matchTemplate(photo_edges, tmpl_e, cv2.TM_CCOEFF_NORMED)
        edge_score = max(edge_score, float(res_e.max()))

    score = 0.30 * best_tmpl + 0.25 * sift_score + \
        0.15 * hist_corr + 0.30 * edge_score
    return round(score, 4)


def _try_global_alignment_cv(ref_img, photo, zone):
    """
    OpenCV fallback: глобальное выравнивание фото с референсом через SIFT,
    затем кроп по координатам зоны.
    """
    warped = _try_global_align_full(ref_img, photo)
    if warped is None:
        return None

    rh, rw = ref_img.shape[:2]
    x = int(zone["x"] * rw)
    y = int(zone["y"] * rh)
    w = int(zone["w"] * rw)
    h = int(zone["h"] * rh)
    x = max(0, min(x, rw - 1))
    y = max(0, min(y, rh - 1))
    w = max(1, min(w, rw - x))
    h = max(1, min(h, rh - y))

    cropped = warped[y:y + h, x:x + w]
    if cropped.size == 0:
        return None
    return cropped


def _try_global_align_full(ref_img, photo):
    """
    Глобальное SIFT-выравнивание: warp фото в координаты ref_img.
    Возвращает полное warped фото или None.
    """
    MAX_DIM = 1200
    rh, rw = ref_img.shape[:2]
    ph, pw = photo.shape[:2]

    r_scale = min(1.0, MAX_DIM / max(rh, rw))
    p_scale = min(1.0, MAX_DIM / max(ph, pw))

    ref_sm = cv2.resize(ref_img, None, fx=r_scale, fy=r_scale)
    photo_sm = cv2.resize(photo, None, fx=p_scale, fy=p_scale)

    ref_gray = cv2.cvtColor(_normalize_lighting(ref_sm), cv2.COLOR_BGR2GRAY)
    photo_gray = cv2.cvtColor(
        _normalize_lighting(photo_sm), cv2.COLOR_BGR2GRAY)

    sift = cv2.SIFT_create(nfeatures=5000)
    kp1, des1 = sift.detectAndCompute(ref_gray, None)
    kp2, des2 = sift.detectAndCompute(photo_gray, None)

    if des1 is None or des2 is None or len(des1) < 10 or len(des2) < 10:
        return None

    index_params = dict(algorithm=1, trees=5)
    search_params = dict(checks=50)
    cv2.setRNGSeed(0)  # deterministic kd-trees (see nn_engine.flann_knn)
    flann = cv2.FlannBasedMatcher(index_params, search_params)
    matches = flann.knnMatch(des2, des1, k=2)
    good = [m for m_pair in matches if len(m_pair) == 2
            for m, n in [m_pair] if m.distance < 0.7 * n.distance]

    if len(good) < 15:
        return None

    src_pts = np.float32([kp2[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst_pts = np.float32([kp1[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    M, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, 5.0)

    if M is None:
        return None
    inlier_ratio = float(mask.sum()) / len(mask)
    if inlier_ratio < 0.25:
        return None

    S_photo = np.diag([p_scale, p_scale, 1.0])
    S_ref_inv = np.diag([1.0 / r_scale, 1.0 / r_scale, 1.0])
    M_full = S_ref_inv @ M @ S_photo

    return cv2.warpPerspective(photo, M_full, (rw, rh))


def _locate_and_extract(zone_crop: np.ndarray, photo: np.ndarray,
                        ref_img: np.ndarray = None, zone: dict = None):
    """
    Найти зону внутри фото и извлечь выровненный фрагмент.
    Neural engine при наличии, иначе OpenCV fallback.
    Возвращает (extracted_region, method: str).
    """
    if NN_AVAILABLE:
        return locate_and_extract_nn(zone_crop, photo, ref_img, zone)

    # ── OpenCV fallback ──────────────────────────────────────────────────
    # Strategy A: global alignment (if ref_img and zone provided)
    if ref_img is not None and zone is not None:
        warped = _try_global_alignment_cv(ref_img, photo, zone)
        if warped is not None:
            zh, zw = zone_crop.shape[:2]
            return cv2.resize(warped, (zw, zh)), "global_homography"

    zone_n = _normalize_lighting(zone_crop)
    photo_n = _normalize_lighting(photo)
    ref_gray = cv2.cvtColor(zone_n, cv2.COLOR_BGR2GRAY)
    photo_gray = cv2.cvtColor(photo_n, cv2.COLOR_BGR2GRAY)

    # Попробуем SIFT + Homography для точного выравнивания
    sift = cv2.SIFT_create(nfeatures=2000)
    kp1, des1 = sift.detectAndCompute(ref_gray, None)
    kp2, des2 = sift.detectAndCompute(photo_gray, None)

    if des1 is not None and des2 is not None and len(des1) > 6 and len(des2) > 6:
        bf = cv2.BFMatcher(cv2.NORM_L2)
        matches = bf.knnMatch(des1, des2, k=2)
        good = [m for m_pair in matches if len(m_pair) == 2
                for m, n in [m_pair] if m.distance < 0.7 * n.distance]

        if len(good) >= 8:
            src_pts = np.float32(
                [kp1[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
            dst_pts = np.float32(
                [kp2[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
            M, mask = cv2.findHomography(dst_pts, src_pts, cv2.RANSAC, 5.0)
            if M is not None:
                h, w = zone_crop.shape[:2]
                warped = cv2.warpPerspective(photo, M, (w, h))
                return warped, True

    # Fallback: multi-scale template matching + crop (на нормализованных)
    rh, rw = ref_gray.shape[:2]
    ph, pw = photo_gray.shape[:2]
    best_val, best_loc, best_scale = 0.0, (0, 0), 1.0
    for scale in [0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.5, 2.0]:
        tw = int(rw * scale)
        th = int(rh * scale)
        if tw >= pw or th >= ph or tw < 16 or th < 16:
            continue
        tmpl = cv2.resize(ref_gray, (tw, th))
        res = cv2.matchTemplate(photo_gray, tmpl, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if max_val > best_val:
            best_val, best_loc, best_scale = max_val, max_loc, scale

    # Вырезаем найденную область и ресайзим до размера зоны
    tw = int(rw * best_scale)
    th = int(rh * best_scale)
    x, y = best_loc
    crop = photo[y:y + th, x:x + tw]
    if crop.size == 0:
        return cv2.resize(photo, (rw, rh)), False
    return cv2.resize(crop, (rw, rh)), False


def _analyze_defects(zone_crop: np.ndarray, extracted: np.ndarray,
                     extract_nn_score: float = 0.0,
                     strict: bool = False,
                     zone_feats=None, extracted_feats=None,
                     thr=None) -> dict:
    """
    Детекция дефектов: структурное сравнение при наличии neural engine,
    иначе classical (CLAHE + SSIM + edge diff).
    strict=True: подзоны — жёсткие пороги.
    thr: снимок порогов inspection_config.thresholds() для этого запроса.
    """
    if NN_AVAILABLE:
        return analyze_defects_nn(zone_crop, extracted, extract_nn_score,
                                  strict=strict,
                                  zone_feats=zone_feats,
                                  extracted_feats=extracted_feats,
                                  thr=thr)

    # ── OpenCV fallback ──────────────────────────────────────────────────
    size = (256, 256)
    # Нормализуем освещение ДО ресайза для лучшего качества
    a_norm = _normalize_lighting(zone_crop)
    b_norm = _normalize_lighting(extracted)
    a = cv2.resize(a_norm, size)
    b = cv2.resize(b_norm, size)
    a_gray = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
    b_gray = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)

    # Создаём маски бликов — исключаем их из анализа
    a_orig_resized = cv2.resize(zone_crop, size)
    b_orig_resized = cv2.resize(extracted, size)
    a_orig_gray = cv2.cvtColor(a_orig_resized, cv2.COLOR_BGR2GRAY)
    b_orig_gray = cv2.cvtColor(b_orig_resized, cv2.COLOR_BGR2GRAY)
    mask_a = _glare_mask(a_orig_gray)
    mask_b = _glare_mask(b_orig_gray)
    # Общая маска: исключаем блики с обоих изображений
    valid_mask = cv2.bitwise_and(mask_a, mask_b)
    valid_pixels = cv2.countNonZero(valid_mask)
    total_area = size[0] * size[1]

    # SSIM с картой (на нормализованных данных)
    ssim_val, ssim_map = ssim(a_gray, b_gray, data_range=255, full=True)
    ssim_val = float(ssim_val)

    # Абсолютная разница (на нормализованных)
    diff = cv2.absdiff(a, b)
    diff_gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY)

    # Разница по краям — устойчива к освещению
    edges_a = cv2.Canny(a_gray, 40, 120)
    edges_b = cv2.Canny(b_gray, 40, 120)
    edge_diff = cv2.absdiff(edges_a, edges_b)

    # Комбинируем: diff_gray + edge_diff для более надёжного порога
    combined_diff = cv2.addWeighted(diff_gray, 0.6, edge_diff, 0.4, 0)

    # Адаптивный порог (устойчивее к неравномерному освещению)
    thresh_adapt = cv2.adaptiveThreshold(
        combined_diff, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY, 21, -15
    )
    # Также фиксированный порог на нормализованных данных
    _, thresh_fixed = cv2.threshold(combined_diff, 35, 255, cv2.THRESH_BINARY)
    # Пересечение: только то, что оба метода считают дефектом
    thresh = cv2.bitwise_and(thresh_adapt, thresh_fixed)

    # Исключаем области бликов из карты дефектов
    thresh = cv2.bitwise_and(thresh, valid_mask)

    # Морфология — убрать шум
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    thresh = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)
    thresh = cv2.morphologyEx(thresh, cv2.MORPH_DILATE, kernel, iterations=1)

    # Контуры дефектов
    contours, _ = cv2.findContours(
        thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    defect_areas = [cv2.contourArea(c)
                    for c in contours if cv2.contourArea(c) > 50]
    total_defect_area = sum(defect_areas)
    # Считаем процент только от валидных пикселей (без бликов)
    effective_area = max(valid_pixels, 1)
    defect_pct = round(total_defect_area / effective_area * 100, 2)

    # Визуализация: показываем оригинал, не нормализованный
    vis = cv2.resize(b_orig_resized, size)

    # Heatmap разницы (на нормализованных, без бликов)
    diff_masked = cv2.bitwise_and(diff_gray, valid_mask)
    heatmap = cv2.applyColorMap(diff_masked, cv2.COLORMAP_JET)
    overlay = cv2.addWeighted(cv2.resize(
        b_orig_resized, size), 0.6, heatmap, 0.4, 0)

    # Пороги вердикта (строгие для подзон)
    ok_thr = 1.5 if strict else 2.5
    warn_thr = 5.0 if strict else 8.0

    if defect_pct < ok_thr:
        verdict = "OK ✅ — there are no significant differences"
        status = "ok"
    elif defect_pct < warn_thr:
        verdict = "Warning ⚠️ — minor differences detected"
        status = "warn"
    else:
        verdict = "Defect ❌ — significant differences detected"
        status = "defect"

    # Всегда рисуем контуры дефектов (для ok — полупрозрачно)
    big_contours = [c for c in contours if cv2.contourArea(c) > 50]
    if big_contours:
        glare_inv = cv2.bitwise_not(valid_mask)
        glare_overlay = vis.copy()
        glare_overlay[glare_inv > 0] = (255, 200, 50)
        w = 0.7 if status != "ok" else 0.85
        vis = cv2.addWeighted(vis, w, glare_overlay, 1.0 - w, 0)
        color = (0, 0, 255) if status != "ok" else (0, 100, 255)
        thick = 2 if status != "ok" else 1
        cv2.drawContours(vis, big_contours, -1, color, thick)

    return {
        "ssim": round(ssim_val, 4),
        "defect_pct": defect_pct,
        "defect_count": len(defect_areas),
        "verdict": verdict,
        "status": status,
        "vis_defects_b64": _img_to_b64(vis),
        "vis_heatmap_b64": _img_to_b64(overlay),
        "extracted_b64": _img_to_b64(b),
        "reference_b64": _img_to_b64(cv2.resize(zone_crop, size)),
    }


# ─── Routes ───────────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html",
                           auth_user=getattr(request, "auth_user", ""),
                           auth_role=getattr(request, "auth_role", ""),
                           auth_group=getattr(request, "auth_group", "") or "")


@app.route("/api/auto_blend", methods=["POST"])
def api_auto_blend():
    """Принять несколько изображений, автоматически выровнять и усреднить."""
    # Ad-hoc references/zones are recipe authoring: lead/admin only.
    # Operators inspect with published recipes (load_template).
    err = _require_lead_or_admin()
    if err:
        return err
    files = request.files.getlist("images")
    if len(files) < 2:
        return jsonify({"error": "At least 2 images required"}), 400

    images = []
    for f in files:
        if not f or not _allowed(f.filename):
            continue
        data = np.frombuffer(f.read(), np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if img is not None:
            images.append(img)

    if len(images) < 2:
        return jsonify({"error": "Failed to read images (at least 2 required)"}), 400

    result, logs = auto_blend_images(images)
    if result is None:
        return jsonify({"error": "Failed to align images", "log": logs}), 422

    return jsonify({
        "image_b64": _img_to_b64(result),
        "width": result.shape[1],
        "height": result.shape[0],
        "log": logs,
    })


@app.route("/api/session", methods=["POST"])
def create_session():
    """Шаг 1: Загрузить изображение платы (одно или склеенное на клиенте) → session_id."""
    # Ad-hoc references/zones are recipe authoring: lead/admin only.
    # Operators inspect with published recipes (load_template).
    err = _require_lead_or_admin()
    if err:
        return err
    # Accept 'image' (single/stitched) or 'images' (multi, backward compat)
    file = request.files.get("image")
    if not file:
        files = request.files.getlist("images")
        file = files[0] if files else None
    if not file or not _allowed(file.filename):
        return jsonify({"error": "File not found or unsupported format"}), 400

    img_path = _save_upload(file)
    ref_img = cv2.imread(str(img_path))
    if ref_img is None:
        return jsonify({"error": "Failed to open image"}), 400

    sid = uuid.uuid4().hex[:12]
    sessions[sid] = {
        "ref_path": img_path,
        "ref_img": ref_img,
        "zones": [],
        "checked": {},
        "operator": _check_auth() or "",
        "group": getattr(request, "auth_group", "") or "",
        "_created": time.time(),
        "_last_active": time.time(),
    }

    h, w = ref_img.shape[:2]
    return jsonify({
        "session_id": sid,
        "image_b64": _file_to_b64(img_path),
        "width": w,
        "height": h,
    })


@app.route("/api/session/<sid>/zones", methods=["POST"])
def set_zones(sid):
    """Шаг 2: Задать зоны контроля. Body: { zones: [{x,y,w,h,label},...] } — нормализованные 0..1."""
    # Ad-hoc references/zones are recipe authoring: lead/admin only.
    # Operators inspect with published recipes (load_template).
    err = _require_lead_or_admin()
    if err:
        return err
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404

    data = request.get_json(silent=True)
    if not data or "zones" not in data:
        return jsonify({"error": "JSON with 'zones' field required"}), 400

    zones = data["zones"]
    if not isinstance(zones, list) or len(zones) == 0:
        return jsonify({"error": "Zone list is empty"}), 400

    for i, z in enumerate(zones):
        for key in ("x", "y", "w", "h"):
            if key not in z:
                return jsonify({"error": f"Zone {i}: missing '{key}'"}), 400
        if "label" not in z:
            z["label"] = f"Zone {i + 1}"
        # Validate subzones (coords relative to parent zone 0..1)
        subzones = z.get("subzones", [])
        if not isinstance(subzones, list):
            subzones = []
        for j, sz in enumerate(subzones):
            for key in ("x", "y", "w", "h"):
                if key not in sz:
                    return jsonify({"error": f"Zone {i}, subzone {j}: missing '{key}'"}), 400
            if "label" not in sz:
                sz["label"] = f"Subzone {j + 1}"
            # Optional per-subzone sensitivity override (0..2 or null)
            if "sensitivity" in sz and sz["sensitivity"] is not None:
                try:
                    sz["sensitivity"] = max(
                        0.0, min(2.0, float(sz["sensitivity"])))
                except (ValueError, TypeError):
                    sz.pop("sensitivity", None)
        z["subzones"] = subzones

    sessions[sid]["zones"] = zones
    sessions[sid]["checked"] = {}

    # Pre-compute per-zone anchor crops for template matching on mobile
    ref_img = sessions[sid]["ref_img"]
    _precompute_anchor_crops(sid, ref_img, zones)

    zone_previews = []
    for z in zones:
        crop = _crop_zone(ref_img, z)
        zone_previews.append(_img_to_b64(crop))

    return jsonify({"status": "ok", "count": len(zones), "previews": zone_previews})


def _serial_of_recipe(s: dict, codes: list):
    """Which of the codes read is this board's serial: (code, None), or
    (None, message) when the recipe has a serial mask and no code starts with
    it — another product, or the wrong recipe; such a board is not started
    (owner's decision, 2026-12-03: a robot run took a board of another
    product through the recipe). Without a mask: the first code with data."""
    mask = (s.get("barcode_mask") or "").strip()
    if not mask:
        return next((c for c in codes if c["data"]), codes[0]), None
    best = next((c for c in codes if (c["data"] or "").startswith(mask)), None)
    if best:
        return best, None
    read = next((c["data"] for c in codes if c["data"]), "") or "unreadable"
    return None, (f"The code read ({read}) does not start with {mask}, as serials of "
                  "this recipe do: another board, or the wrong recipe")


def _wrong_board(message: str, codes: list):
    return jsonify({"error": message, "wrong_board": True,
                    "all_codes": [{"type": c["type"], "data": c["data"]} for c in codes]}), 422


@app.route("/api/session/<sid>/serial", methods=["POST"])
def set_serial(sid):
    """Загрузить фото серийного номера — распознать штрих-код/QR."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404

    file = request.files.get("photo")
    if not file or not _allowed(file.filename):
        return jsonify({"error": "File not found"}), 400

    data = np.frombuffer(file.read(), np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        return jsonify({"error": "Failed to read image"}), 400

    codes = detect_codes(img)
    if not codes:
        return jsonify({"error": "Code not found. Try photographing closer or sharper."}), 422

    best, wrong = _serial_of_recipe(sessions[sid], codes)
    if wrong:
        return _wrong_board(wrong, codes)
    serial = best["data"] or "unrecognized"
    sessions[sid]["serial"] = serial
    sessions[sid]["serial_type"] = best["type"]
    sessions[sid].pop("_saved_board", None)        # a serial starts a board

    return jsonify({
        "serial": serial,
        "type": best["type"],
        "all_codes": [{"type": c["type"], "data": c["data"]} for c in codes],
    })


@app.route("/api/session/<sid>/check", methods=["POST"])
def check_zone(sid):
    """Шаг 3: Загрузить фото зоны → система ищет, какой зоне оно соответствует."""
    import traceback
    try:
        with _check_slots:
            return _check_zone_impl(sid)
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Internal error: {e}"}), 500


def _ref_cache(s: dict) -> dict:
    """Per-session cache of reference-side features. The reference image and
    zones are constant between photos, so their SIFT / CNN features are
    computed once instead of on every check. Reset when zones change."""
    key = json.dumps(s["zones"], sort_keys=True, default=str)
    c = s.get("_ref_cache")
    if c is None or c["key"] != key:
        c = s["_ref_cache"] = {"key": key, "zone": {}, "zone_pre": {},
                               "sub": {}}
    return c


def _cached_ref_feats(store: dict, crops: dict, preprocess=None) -> list:
    """Features for crops {key: image}, computing only the missing ones
    (in one batch). Returns them in crops' order."""
    missing = [k for k in crops if k not in store]
    if missing:
        feats = reference_features([crops[k] for k in missing], preprocess)
        store.update(zip(missing, feats))
    return [store[k] for k in crops]


_calib_models: dict[tuple, dict] = {}   # (recipe id, version) → {zone: ZoneModel}
_calib_models_lock = threading.Lock()


def _zone_models(s: dict) -> dict:
    key = (s.get("template_id"), s.get("template_version"))
    with _calib_models_lock:
        hit = _calib_models.get(key)
    if hit is not None:
        return hit
    ref_wh = (s["ref_img"].shape[1], s["ref_img"].shape[0])
    models = {}
    for zc in s["calibration"]["zones"]:
        data = r2.download_bytes(zc["bank_key"])
        if data:
            models[zc["zone"]] = calibration_mod.ZoneModel(s["zones"][zc["zone"]], ref_wh, zc, data)
    with _calib_models_lock:
        if len(_calib_models) > 8:
            _calib_models.clear()
        _calib_models[key] = models
    return models


def _vis_calibrated(crop, nmap, t_ok, t_def, size=(256, 256)):
    """Heatmap and outlined-deviation images in the legacy result format."""
    base = cv2.resize(crop, size)
    norm = np.clip(nmap / max(t_def, 1e-6), 0, 1.5) / 1.5
    hm = cv2.applyColorMap((norm * 255).astype(np.uint8), cv2.COLORMAP_JET)
    hm = cv2.resize(hm, size, interpolation=cv2.INTER_LINEAR)
    heat = cv2.addWeighted(base, 0.55, hm, 0.45, 0)
    mask = cv2.resize((nmap > t_ok).astype(np.uint8) * 255, size, interpolation=cv2.INTER_NEAREST)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = base.copy()
    if contours:
        red = np.zeros_like(out)
        red[:, :, 2] = mask
        out = cv2.addWeighted(out, 1.0, red, 0.35, 0)
        cv2.drawContours(out, contours, -1, (0, 0, 255), 2)
    return nn_b64(out), nn_b64(heat), len(contours)


def _deviation_polys(nmap, t_ok, grid: int = 256) -> list:
    """Outlines of the areas over the limit, as fractions of the zone picture:
    plain lists, to draw them later on the photo the zone was found in."""
    mask = cv2.resize((nmap > t_ok).astype(np.uint8) * 255, (grid, grid), interpolation=cv2.INTER_NEAREST)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    return [[[round(float(x) / grid, 4), round(float(y) / grid, 4)] for x, y in c.reshape(-1, 2)]
            for c in contours[:40]]


def nn_b64(img):
    _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return base64.b64encode(buf.tobytes()).decode()


def _zone_quad_in_photo(H, zone: dict, ref_shape, photo_shape):
    """Where the zone is in the photo: its four corners as fractions of the
    photo's width and height (they may lie a little outside 0..1). H maps
    photo → reference. None when it cannot be computed."""
    try:
        rh, rw = ref_shape[:2]
        ph, pw = photo_shape[:2]
        x, y, w, h = zone["x"] * rw, zone["y"] * rh, zone["w"] * rw, zone["h"] * rh
        corners = np.float32([[x, y], [x + w, y], [x + w, y + h], [x, y + h]]).reshape(-1, 1, 2)
        quad = cv2.perspectiveTransform(corners, np.linalg.inv(np.asarray(H, np.float64))).reshape(-1, 2)
        if not np.isfinite(quad).all():
            return None
        return [[round(float(px) / pw, 4), round(float(py) / ph, 4)] for px, py in quad]
    except Exception:
        return None


_MARK_COLOURS = {"ok": (80, 200, 80), "warn": (40, 190, 230), "defect": (80, 80, 255)}   # BGR


def _marked_photo(data: bytes, quad, status: str, label: str = "") -> bytes:
    """The photo with the inspected zone outlined, so that it is clear what
    was looked at in it. The stored photo itself stays clean."""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None or not quad or len(quad) != 4:
        return data
    h, w = img.shape[:2]
    pts = np.int32([[round(px * w), round(py * h)] for px, py in quad]).reshape(-1, 1, 2)
    t = max(2, round(max(h, w) / 400))
    cv2.polylines(img, [pts], True, (0, 0, 0), t + 4, cv2.LINE_AA)            # dark halo
    cv2.polylines(img, [pts], True, _MARK_COLOURS.get(status, (255, 255, 255)), t, cv2.LINE_AA)
    if label:
        scale = max(h, w) / 1300
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, scale, t)
        x0 = int(min(max(pts[:, 0, 0].min(), 4), max(4, w - tw - 8)))
        y0 = int(pts[:, 0, 1].min()) - 8
        if y0 - th < 4:                              # no room above: put it inside the top edge
            y0 = int(pts[:, 0, 1].min()) + th + 10
        cv2.rectangle(img, (x0 - 4, y0 - th - 6), (x0 + tw + 4, y0 + 6), (0, 0, 0), -1)
        cv2.putText(img, label, (x0, y0), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), t, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return buf.tobytes() if ok else data


_ZONE_VIEW_MAX = 640      # px, long side of the zone pictures kept with a result


def _view_size(img) -> tuple[int, int]:
    """(width, height) for a saved zone picture: own proportions, limited size."""
    h, w = img.shape[:2]
    k = min(_ZONE_VIEW_MAX / max(h, w, 1), 1.0)
    return max(1, int(round(w * k))), max(1, int(round(h * k)))


def _zone_rank(s: dict, zi: int) -> int:
    """Which zone a photo belongs to when several are in the frame:
    0 = not shot yet, 1 = shot with a warning or defect (a retake), 2 = OK.
    A zone that was already shot must not win over one that was not — the
    operator has moved on to the next zone."""
    info = s["checked"].get(zi)
    if info is None:
        return 0
    return 2 if (info.get("defect_info") or {}).get("status") == "ok" else 1


def _check_zone_calibrated(s: dict, photo, from_mobile: bool, photo_path,
                           expected_zone: int | None = None, strict_zone: bool = False):
    """Inspection with the recipe's model of normal variation. The zone is
    found by geometry (homography + coverage); the response has the same
    shape as the reference-comparison path, so the screens are unchanged.
    expected_zone: the zone the phone shows as current; it wins when it is
    in the frame. strict_zone: check expected_zone or nothing (a station says
    which zone a photo is of; another zone in the frame is not a result)."""
    ref_img, zones = s["ref_img"], s["zones"]
    if s.get("_ref_sift") is None:
        s["_ref_sift"] = reference_sift(ref_img)
    H, _info = estimate_homography(ref_img, photo, ref_sift=s["_ref_sift"])
    if from_mobile:
        photo_b64 = base64.b64encode(cv2.imencode(".jpg", photo)[1].tobytes()).decode()
    else:
        photo_b64 = _file_to_b64(photo_path)
    models = _zone_models(s)
    shares = [0.0] * len(zones)
    if H is not None:
        for zi, m in models.items():
            _, shares[zi] = m.geom.coverage(photo.shape, H)
    cands = [zi for zi in models if shares[zi] >= calibration_mod.ZONE_COVERAGE_MIN]
    cands.sort(key=lambda zi: (zi != expected_zone, _zone_rank(s, zi), -shares[zi]))
    if strict_zone:
        cands = [zi for zi in cands if zi == expected_zone]
    res = models[cands[0]].inspect(photo, H) if cands else None
    best = cands[0] if cands else (int(np.argmax(shares)) if shares else 0)
    if strict_zone and not cands:
        best = expected_zone
    result = {
        "matched": res is not None,
        "best_zone_index": best,
        "best_zone_label": zones[best]["label"] if zones else "",
        "best_score": round(shares[best], 4) if shares else 0.0,
        "all_scores": [round(x, 4) for x in shares],
        "photo_b64": photo_b64,
        "mode": "calibrated",
    }
    if strict_zone and H is not None and expected_zone is not None:
        # A station is told where its zone is in the frame even when the photo
        # was not accepted: that is when it has to move the camera.
        result["zone_quad"] = _zone_quad_in_photo(H, zones[expected_zone], ref_img.shape, photo.shape)
    if res is None:
        # Why no zone was checked — for the operator's hint and for diagnostics
        result["align"] = {k: v for k, v in (_info or {}).items()}
        if H is None:
            result["why"] = "not_aligned"
        else:
            result["why"] = "partly_in_frame"
            result["partly"] = {"zone": zones[best]["label"] if zones else "",
                                "share": round(shares[best], 2) if shares else 0.0}
    if res is not None:
        verdict = {"ok": "OK ✅ — within the normal variation of the good samples",
                   "warn": "Warning ⚠️ — unusual area, check it",
                   "defect": "Defect ❌ — outside the normal variation"}[res["status"]]
        presence = res.get("presence")
        if presence and presence["status"] == "defect":
            verdict = ("Defect ❌ — a part is missing: the zone looks like the defect samples marked Missing"
                       if presence.get("type") == "missing" else
                       "Defect ❌ — the zone looks like the defect samples of this recipe")
        view_dev = res.get("view_dev")
        off_angle = view_dev is not None and view_dev > calibration_mod.VIEW_DEVIATION_MAX
        result["view_dev"] = view_dev
        vis_def, vis_heat, n_regions = _vis_calibrated(res["crop"], res["map"], res["t_ok"], res["t_def"])
        sub_results = []
        gh, gw = res["map"].shape
        for sr, (ys, xs) in zip(res["subzones"], models[best].geom.subzone_slices()):
            sz = zones[best]["subzones"][sr["index"]]
            ch, cw = res["crop"].shape[:2]
            sub_crop = res["crop"][int(sz["y"] * ch):int((sz["y"] + sz["h"]) * ch) or 1,
                                   int(sz["x"] * cw):int((sz["x"] + sz["w"]) * cw) or 1]
            sd, shm, _ = _vis_calibrated(sub_crop, res["map"][ys, xs], sr["t_ok"], sr["t_def"])
            ref_crop = _crop_zone(_crop_zone(ref_img, zones[best]), sz)
            sub_results.append({
                "index": sr["index"], "label": sr["label"], "sensitivity": None,
                "status": sr["status"],
                "verdict": f"{sr['status'].upper()} — score {sr['score']:.2f} (limit {sr['t_ok']:.2f})",
                "defect_pct": round(100.0 * float((res["map"][ys, xs] > sr["t_ok"]).mean()), 2),
                "ssim": round(sr["score"], 3),
                "vis_defects_b64": sd, "vis_heatmap_b64": shm,
                "extracted_b64": nn_b64(cv2.resize(sub_crop, (256, 256))),
                "reference_b64": nn_b64(cv2.resize(ref_crop, (256, 256))) if ref_crop.size else "",
                "anomaly": {"score": sr["score"], "t_ok": sr["t_ok"], "t_def": sr["t_def"]},
            })
        status = res["status"]
        rank = {"ok": 0, "warn": 1, "defect": 2}
        for sr in sub_results:
            if rank[sr["status"]] > rank[status]:
                status = sr["status"]
        if status != res["status"]:
            # The zone as a whole is fine, a subzone is not: say what the status
            # says. (It used to read "OK ✅ … (subzone: S1)" under a warning.)
            names = ", ".join(sr["label"] for sr in sub_results if sr["status"] == status)
            verdict = {"warn": f"Warning ⚠️ — subzone {names}: unusual area, check it",
                       "defect": f"Defect ❌ — subzone {names}: outside the normal variation"}[status]
        if off_angle and status != "ok":
            verdict += (f" · photo taken from an unusual angle ({view_dev:.0f}° from the recipe's samples)"
                        " — retake it the usual way")
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        # What was actually compared, in the zone's own proportions — kept with
        # the saved result so a person can see it later (the /r/<id> page).
        vw, vh = _view_size(res["crop"])
        view_def, _, _ = _vis_calibrated(res["crop"], res["map"], res["t_ok"], res["t_def"],
                                         size=(vw, vh))
        s["checked"][best] = {
            "own_status": res["status"],        # the zone itself, before subzones raise it
            "photo_quad": _zone_quad_in_photo(H, zones[best], ref_img.shape, photo.shape),
            "zone_extracted_b64": nn_b64(cv2.resize(res["crop"], (vw, vh))),
            "zone_defects_b64": view_def,
            "defect_polys": _deviation_polys(res["map"], res["t_ok"]),
            "score": result["best_score"], "photo_b64": photo_b64,
            "checked_at": _dt.now(_tz(_td(hours=8))).strftime("%Y-%m-%dT%H:%M:%S.%f"),
            "operator": s.get("station") or _check_auth() or s.get("operator", ""),
            "zone_sensitivity": None, "subzone_sensitivity": None,
            "defect_info": {"status": status, "defect_pct": res["area_pct"], "verdict": verdict},
            "subzone_results": sub_results,
            "anomaly": {"score": res["score"], "t_ok": res["t_ok"], "t_def": res["t_def"],
                        "mode": "calibrated", **({"presence": presence} if presence else {})},
        }
        result["defect"] = {
            "status": status, "verdict": verdict,
            "ssim": round(res["score"], 3), "defect_pct": res["area_pct"],
            "defect_count": n_regions,
            "vis_defects_b64": vis_def, "vis_heatmap_b64": vis_heat,
            "extracted_b64": nn_b64(cv2.resize(res["crop"], (256, 256))),
            "zone_sensitivity": None, "subzone_sensitivity": None,
            "anomaly": {"score": res["score"], "t_ok": res["t_ok"], "t_def": res["t_def"],
                        **({"presence": presence} if presence else {})},
        }
        if sub_results:
            result["defect"]["subzones"] = sub_results
        resaved = _resave_retaken_zone(s, best)
        if resaved:
            result["resaved"] = resaved
    total = len(zones)
    done = len(s["checked"])
    result["progress"] = {"done": done, "total": total, "complete": done >= total}
    result["checked_zones"] = list(s["checked"].keys())
    return jsonify(result)


# Zone checks are CPU-bound (SIFT + CNN, each using several cores): running
# more than about one per physical core at a time only makes all of them
# slower. Extra requests wait here; the web threads stay free for the light
# requests (polling, serial, hints). Load test, 8 stations: p90 2.65 s with 4
# threads and no limit, 3.82 s with 8 threads and no limit.
CHECK_CONCURRENCY = int(_os.environ.get("CHECK_CONCURRENCY", "2"))
_check_slots = threading.BoundedSemaphore(CHECK_CONCURRENCY)


def _check_zone_impl(sid, photo_img=None, sens_override=None, expected_zone=None,
                     strict_zone=False):
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404

    s = sessions[sid]
    s["_last_active"] = time.time()
    if not s["zones"]:
        return jsonify({"error": "Zones not defined"}), 400

    # ─── Sensitivity ───────────────────────────────────────────────────────
    # Strictness belongs to the recipe. Values sent by the client are only
    # honoured from lead/admin (trial runs, ad-hoc sessions); operators always
    # inspect with the recipe's settings.
    # Thresholds are computed per request (never written to the shared
    # inspection_config module — requests run concurrently in threads).
    import inspection_config as _cfg
    zone_sens = s.get("zone_sensitivity")
    subzone_sens = s.get("subzone_sensitivity")
    if sens_override:     # set by a lead/admin desktop for photos from its phone
        zone_sens, subzone_sens = sens_override
    if getattr(request, "auth_role", "") in ("admin", "lead"):
        # Form data first (desktop upload), then query args (mobile path)
        try:
            zs = request.form.get("zone_sensitivity") or request.args.get(
                "zone_sensitivity")
            if zs is not None:
                zone_sens = max(0.0, min(2.0, float(zs)))
        except (ValueError, TypeError):
            pass
        try:
            ss = request.form.get("subzone_sensitivity") or request.args.get(
                "subzone_sensitivity")
            if ss is not None:
                subzone_sens = max(0.0, min(2.0, float(ss)))
        except (ValueError, TypeError):
            pass
    if zone_sens is None:
        zone_sens = _cfg.ZONE_SENSITIVITY
    if subzone_sens is None:
        subzone_sens = _cfg.SUBZONE_SENSITIVITY
    thr = _cfg.thresholds(zone_sens, subzone_sens)

    if photo_img is not None:
        photo = photo_img
    else:
        if "photo" not in request.files:
            return jsonify({"error": "File 'photo' not found"}), 400

        file = request.files["photo"]
        if not file or not _allowed(file.filename):
            return jsonify({"error": "Unsupported file format"}), 400

        photo_path = _save_upload(file)
        photo = cv2.imread(str(photo_path))
        if photo is None:
            return jsonify({"error": "Failed to open photo"}), 400

    if s.get("calibration") and NN_AVAILABLE:
        return _check_zone_calibrated(s, photo, photo_img is not None,
                                      None if photo_img is not None else photo_path,
                                      expected_zone=expected_zone, strict_zone=strict_zone)

    ref_img = s["ref_img"]
    zones = s["zones"]

    # ═══════════════════════════════════════════════════════════════════════
    # Оптимизированный пайплайн:
    #   1. Глобальное выравнивание ОДИН РАЗ (SIFT — дорого, но только 1×)
    #   2. Кроп зон из warped фото (мгновенно)
    #   3. SSIM pre-filter → top кандидаты
    #   4. NN scoring только для top-3 кандидатов
    #   5. Лучший → анализ дефектов
    # ═══════════════════════════════════════════════════════════════════════

    # STEP 1: Global alignment ONCE
    warped = None
    M_align = None          # photo → reference, kept to show where the zone is in the photo
    if NN_AVAILABLE:
        if s.get("_ref_sift") is None:
            s["_ref_sift"] = reference_sift(ref_img)
        M_align, _ = estimate_homography(ref_img, photo, ref_sift=s["_ref_sift"])
        if M_align is not None:      # same as align_photo_to_ref
            warped = cv2.warpPerspective(photo, M_align, (ref_img.shape[1], ref_img.shape[0]))
    else:
        warped = _try_global_align_full(ref_img, photo)

    if warped is None:
        pass  # print("   ⚠️ Global alignment failed — per-zone fallback")

    # STEP 2: Extract each zone + quick SSIM ranking
    candidates = []
    for i, z in enumerate(zones):
        crop = _crop_zone(ref_img, z)
        if crop.size == 0:
            candidates.append({"idx": i, "ssim_quick": 0.0,
                              "extracted": None, "method": None})
            continue

        zh, zw = crop.shape[:2]
        extracted = None
        method = None

        if warped is not None:
            raw = _crop_zone(warped, z)
            if raw.size > 0:
                gray_raw = cv2.cvtColor(raw, cv2.COLOR_BGR2GRAY)
                black_ratio = (gray_raw < 5).sum() / gray_raw.size
                if black_ratio <= 0.15:
                    extracted = cv2.resize(raw, (zw, zh))
                    method = "global_homography"

        if extracted is None and warped is None:
            # Slow fallback: per-zone localization — only when global
            # alignment failed. With a valid homography a black crop just
            # means "this zone is outside the photo"; searching for it
            # anyway cost ~1 s per zone and never produced a winning match.
            # ref_img/zone are not passed: global alignment was already
            # tried (identically) in step 1.
            extracted, method = _locate_and_extract(crop, photo)
        if extracted is None:
            candidates.append({"idx": i, "ssim_quick": 0.0,
                              "extracted": None, "method": None})
            continue

        # Quick SSIM for ranking (near-instant)
        a_g = cv2.cvtColor(cv2.resize(crop, (128, 128)), cv2.COLOR_BGR2GRAY)
        b_g = cv2.cvtColor(cv2.resize(extracted, (128, 128)),
                           cv2.COLOR_BGR2GRAY)
        ssim_quick = float(ssim(a_g, b_g, data_range=255))

        candidates.append({"idx": i, "ssim_quick": ssim_quick,
                          "extracted": extracted, "method": method})

    # STEP 3: NN scoring only for top candidates (saves EfficientNet passes)
    valid = [c for c in candidates if c["extracted"] is not None]
    valid.sort(key=lambda c: c["ssim_quick"], reverse=True)

    TOP_N = min(3, len(valid))
    top_candidates = valid[:TOP_N]
    rc = _ref_cache(s) if NN_AVAILABLE else None
    if NN_AVAILABLE and top_candidates:
        # One forward pass for the photo crops; reference side from cache
        crops = {}
        for c in top_candidates:
            c["_crop"] = crops[c["idx"]] = _crop_zone(ref_img, zones[c["idx"]])
        batch_scores = similarity_nn_cached(
            _cached_ref_feats(rc["zone"], crops),
            [c["extracted"] for c in top_candidates])
        for c, sc in zip(top_candidates, batch_scores):
            c["score"] = sc
    else:
        for c in top_candidates:
            crop = _crop_zone(ref_img, zones[c["idx"]])
            c["_crop"] = crop
            c["score"] = c["ssim_quick"]

    for c in valid[TOP_N:]:
        c["score"] = c["ssim_quick"] * 0.5
    for c in candidates:
        if "score" not in c:
            c["score"] = 0.0

    # STEP 4: Best candidate (skip zones already checked OK)
    ok_zones = {idx for idx, info in s["checked"].items()
                if (info.get("defect_info") or {}).get("status") == "ok"}
    if strict_zone:
        ok_zones = set()        # the station names the zone, an OK one included
    scores = [0.0] * len(zones)
    for c in candidates:
        scores[c["idx"]] = c["score"]

    active = [c for c in candidates if c["idx"] not in ok_zones]
    if not active:
        active = candidates  # fallback: all zones rechecked

    THRESHOLD = 0.55
    best = max(active, key=lambda c: c["score"])
    # Several zones can be in one photo. Among those that match, the zone the
    # phone shows as current wins, then zones not shot yet, then retakes.
    matching = [c for c in active
                if c["score"] >= THRESHOLD and c["extracted"] is not None]
    if matching:
        best = min(matching, key=lambda c: (c["idx"] != expected_zone,
                                            _zone_rank(s, c["idx"]), -c["score"]))
    best_score = best["score"]
    matched = best_score >= THRESHOLD and best["extracted"] is not None
    if strict_zone and best["idx"] != expected_zone:
        matched = False

    if photo_img is not None:
        # Mobile photo — encode from memory
        _, buf = cv2.imencode(".jpg", photo)
        photo_b64 = base64.b64encode(buf.tobytes()).decode()
    else:
        photo_b64 = _file_to_b64(photo_path)

    defect_info = None
    subzone_results = []
    if matched:
        best_crop = best.get("_crop") if best.get(
            "_crop") is not None else _crop_zone(ref_img, zones[best["idx"]])
        extracted = best["extracted"]

        # Pre-extract features for subzones in batch (saves 2 NN passes per subzone)
        subzones = zones[best["idx"]].get("subzones", [])
        sz_pairs = []  # (idx, sz_ref, sz_ext)
        for szi, sz in enumerate(subzones):
            sz_ref = _crop_zone(best_crop, sz)
            sz_ext = _crop_zone(extracted, sz)
            if sz_ref.size == 0 or sz_ext.size == 0:
                continue
            sh, sw = sz_ref.shape[:2]
            sz_ext = cv2.resize(sz_ext, (sw, sh))
            sz_pairs.append((szi, sz, sz_ref, sz_ext))

        if NN_AVAILABLE and sz_pairs:
            # Batch: features for all subzone crops of the photo at once;
            # reference subzone features from the session cache
            ref_feats = _cached_ref_feats(
                rc["sub"], {(best["idx"], szi): sz_ref
                            for szi, _, sz_ref, _ in sz_pairs})
            ext_feats = extract_features_batch(
                [sz_ext for _, _, _, sz_ext in sz_pairs])
            for pi, (szi, sz, sz_ref, sz_ext) in enumerate(sz_pairs):
                # Per-subzone sensitivity override
                _sz_sens = sz.get("sensitivity")
                sz_thr = (_cfg.thresholds(zone_sens, _sz_sens)
                          if _sz_sens is not None else thr)
                zf = ref_feats[pi]
                ef = ext_feats[pi]
                sz_defect = _analyze_defects(
                    sz_ref, sz_ext, best_score, strict=True,
                    zone_feats=zf, extracted_feats=ef, thr=sz_thr)
                subzone_results.append({
                    "index": szi,
                    "label": sz.get("label", f"Subzone {szi + 1}"),
                    "sensitivity": _sz_sens,
                    "status": sz_defect["status"],
                    "verdict": sz_defect["verdict"],
                    "defect_pct": sz_defect["defect_pct"],
                    "ssim": sz_defect["ssim"],
                    "vis_defects_b64": sz_defect["vis_defects_b64"],
                    "vis_heatmap_b64": sz_defect["vis_heatmap_b64"],
                    "extracted_b64": sz_defect["extracted_b64"],
                    "reference_b64": sz_defect["reference_b64"],
                })
        else:
            for szi, sz, sz_ref, sz_ext in sz_pairs:
                # Per-subzone sensitivity override
                _sz_sens = sz.get("sensitivity")
                sz_thr = (_cfg.thresholds(zone_sens, _sz_sens)
                          if _sz_sens is not None else thr)
                sz_defect = _analyze_defects(sz_ref, sz_ext, best_score,
                                             strict=True, thr=sz_thr)
                subzone_results.append({
                    "index": szi,
                    "label": sz.get("label", f"Subzone {szi + 1}"),
                    "sensitivity": _sz_sens,
                    "status": sz_defect["status"],
                    "verdict": sz_defect["verdict"],
                    "defect_pct": sz_defect["defect_pct"],
                    "ssim": sz_defect["ssim"],
                    "vis_defects_b64": sz_defect["vis_defects_b64"],
                    "vis_heatmap_b64": sz_defect["vis_heatmap_b64"],
                    "extracted_b64": sz_defect["extracted_b64"],
                    "reference_b64": sz_defect["reference_b64"],
                })

        zone_feats = None
        if NN_AVAILABLE:
            zone_feats = _cached_ref_feats(
                rc["zone_pre"], {best["idx"]: best_crop},
                preprocess=defect_preprocess)[0]
        defect_info = _analyze_defects(best_crop, extracted, best_score,
                                       zone_feats=zone_feats, thr=thr)

        own_status = defect_info["status"]      # the zone itself, before subzones raise it
        # Итоговый статус зоны = худший из (зона, подзоны)
        if subzone_results:
            worst = defect_info["status"]
            status_rank = {"ok": 0, "warn": 1, "defect": 2}
            for sr in subzone_results:
                if status_rank.get(sr["status"], 0) > status_rank.get(worst, 0):
                    worst = sr["status"]
            if worst != defect_info["status"]:
                defect_info["status"] = worst
                bad_sz = next(sr for sr in subzone_results
                              if sr["status"] == worst)
                defect_info["verdict"] = (
                    f"{bad_sz['verdict']} "
                    f"(subzone: {bad_sz['label']})")

        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        _tz8 = _tz(_td(hours=8))
        s["checked"][best["idx"]] = {
            "own_status": own_status,
            "photo_quad": (_zone_quad_in_photo(M_align, zones[best["idx"]], ref_img.shape, photo.shape)
                           if M_align is not None and best.get("method") == "global_homography" else None),
            # what was compared: the zone cut out of the photo, and the differences found
            "zone_extracted_b64": nn_b64(cv2.resize(extracted, _view_size(extracted))),
            "zone_defects_b64": defect_info.get("vis_defects_b64"),
            "score": best_score,
            "photo_b64": photo_b64,
            "checked_at": _dt.now(_tz8).strftime("%Y-%m-%dT%H:%M:%S.%f"),
            "operator": s.get("station") or _check_auth() or s.get("operator", ""),
            "zone_sensitivity": zone_sens,
            "subzone_sensitivity": subzone_sens,
            "defect_info": {
                "status": defect_info["status"],
                "defect_pct": defect_info["defect_pct"],
                "verdict": defect_info["verdict"],
            },
            "subzone_results": subzone_results,
        }

    resaved = _resave_retaken_zone(s, best["idx"]) if matched else None
    total = len(zones)
    done = len(s["checked"])

    result = {
        **({"resaved": resaved} if resaved else {}),
        "matched": matched,
        "best_zone_index": best["idx"],
        "best_zone_label": zones[best["idx"]]["label"],
        "best_score": best_score,
        "all_scores": scores,
        "photo_b64": photo_b64,
        "progress": {"done": done, "total": total, "complete": done >= total},
        "checked_zones": list(s["checked"].keys()),
    }

    if defect_info:
        result["defect"] = {
            "status": defect_info["status"],
            "verdict": defect_info["verdict"],
            "ssim": defect_info["ssim"],
            "defect_pct": defect_info["defect_pct"],
            "defect_count": defect_info["defect_count"],
            "vis_defects_b64": defect_info["vis_defects_b64"],
            "vis_heatmap_b64": defect_info["vis_heatmap_b64"],
            "extracted_b64": defect_info["extracted_b64"],
            "zone_sensitivity": zone_sens,
            "subzone_sensitivity": subzone_sens,
        }
        if subzone_results:
            result["defect"]["subzones"] = subzone_results

    return jsonify(result)


@app.route("/api/session/<sid>/status", methods=["GET"])
def session_status(sid):
    """Текущий прогресс сессии."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    s = sessions[sid]
    return jsonify({
        "zones": [z["label"] for z in s["zones"]],
        "checked": {str(k): v["score"] for k, v in s["checked"].items()},
        "progress": {
            "done": len(s["checked"]),
            "total": len(s["zones"]),
            "complete": len(s["checked"]) >= len(s["zones"]),
        },
    })


@app.route("/api/session/<sid>/auto_accept", methods=["POST"])
def set_auto_accept(sid):
    """Store auto-accept flag so mobile companion knows whether to auto-advance."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    data = request.get_json(silent=True) or {}
    sessions[sid]["_auto_accept"] = bool(data.get("auto_accept", True))
    return jsonify({"status": "ok"})


NEW_BOARD_GRACE = 15.0     # s: the desktop starts its new board 3 s after the last zone


@app.route("/api/session/<sid>/reset", methods=["POST"])
def reset_session(sid):
    """Сбросить проверку (зоны остаются)."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    # The phone has just saved the board and moved on to the next one; this
    # page's own "new board" follows a few seconds later. By then the operator
    # may have scanned the next serial — it must not be wiped.
    if time.time() - sessions[sid].get("_advanced_at", 0) < NEW_BOARD_GRACE:
        sessions[sid].pop("_advanced_at", None)
        return jsonify({"status": "ok", "already_advanced": True})
    sessions[sid]["checked"] = {}
    sessions[sid].pop("serial", None)
    sessions[sid].pop("serial_type", None)
    sessions[sid].pop("_saved_board", None)
    # Increment board sequence so mobile detects new-board transition
    sessions[sid]["_board_seq"] = sessions[sid].get("_board_seq", 0) + 1
    return jsonify({"status": "ok"})


@app.route("/api/session/<sid>/retry_failed", methods=["POST"])
def session_retry_failed(sid):
    """Clear only non-OK zones so they can be rescanned (no board_seq bump)."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    checked = sessions[sid].get("checked", {})
    cleared = []
    for key in list(checked.keys()):
        info = checked[key]
        di = info.get("defect_info", {}) if isinstance(info, dict) else {}
        if di.get("status") != "ok":
            del checked[key]
            cleared.append(key)
    n = len(cleared) or (_retry_saved_board(sessions[sid]) if not checked else 0)
    return jsonify({"status": "ok", "cleared": n})


RESULTS_DIR = BASE_DIR / "inspection_results"
RESULTS_DIR.mkdir(exist_ok=True)


# ─── Shared: save inspection record (MongoDB + R2 images) ─────────────────────

def _zone_record(s, i, z, prefix, _uploads, user_decisions, user_sub_decisions):
    """One zone of a saved result, built from the session's last check of it.
    Its images are queued in _uploads as (path, bytes, content type)."""
    info = s["checked"].get(i, {})
    di = info.get("defect_info", {})
    zone_rec = {
        "label": z["label"],
        "status": di.get("status", "unchecked"),
        "score": info.get("score", 0),
        "defect_pct": di.get("defect_pct", 0),
        "checked_at": info.get("checked_at", ""),
        "operator": info.get("operator", s.get("operator", "")),
        "zone_sensitivity": info.get("zone_sensitivity"),
        "subzone_sensitivity": info.get("subzone_sensitivity"),
    }
    if info.get("anomaly"):
        zone_rec["anomaly"] = info["anomaly"]
    if di.get("verdict"):
        zone_rec["verdict"] = di["verdict"]
    if info.get("own_status"):
        zone_rec["own_status"] = info["own_status"]
    if info.get("photo_quad"):
        zone_rec["photo_quad"] = info["photo_quad"]
    for field, b64_key, suffix in (("image_extracted", "zone_extracted_b64", "extracted"),
                                   ("image_defects", "zone_defects_b64", "defects")):
        if info.get(b64_key):
            fname = f"zone_{i}_{suffix}.jpg"
            _uploads.append((prefix + fname, base64.b64decode(info[b64_key]), "image/jpeg"))
            zone_rec[field] = fname
    # User decision override
    if i in user_decisions:
        zone_rec["user_decision"] = user_decisions[i]
    # Queue zone photo for R2 upload
    photo_b64 = info.get("photo_b64")
    if photo_b64:
        _uploads.append((prefix + f"zone_{i}.jpg",
                         base64.b64decode(photo_b64), "image/jpeg"))
        zone_rec["image"] = f"zone_{i}.jpg"

    # Queue subzone images for R2 upload and store subzone metadata
    sz_results = info.get("subzone_results", [])
    if sz_results:
        sz_recs = []
        for szi, sr in enumerate(sz_results):
            sz_rec = {
                "label": sr.get("label", f"S{szi+1}"),
                "status": sr.get("status", "unchecked"),
                "defect_pct": sr.get("defect_pct", 0),
                "ssim": sr.get("ssim", 0),
            }
            vis_b64 = sr.get("vis_defects_b64")
            if vis_b64:
                fname = f"zone_{i}_sub_{szi}_defects.jpg"
                _uploads.append((prefix + fname,
                                 base64.b64decode(vis_b64), "image/jpeg"))
                sz_rec["image_defects"] = fname
            heat_b64 = sr.get("vis_heatmap_b64")
            if heat_b64:
                fname = f"zone_{i}_sub_{szi}_heatmap.jpg"
                _uploads.append((prefix + fname,
                                 base64.b64decode(heat_b64), "image/jpeg"))
                sz_rec["image_heatmap"] = fname
            ext_b64 = sr.get("extracted_b64")
            if ext_b64:
                fname = f"zone_{i}_sub_{szi}_extracted.jpg"
                _uploads.append((prefix + fname,
                                 base64.b64decode(ext_b64), "image/jpeg"))
                sz_rec["image_extracted"] = fname
            ref_b64 = sr.get("reference_b64")
            if ref_b64:
                fname = f"zone_{i}_sub_{szi}_reference.jpg"
                _uploads.append((prefix + fname,
                                 base64.b64decode(ref_b64), "image/jpeg"))
                sz_rec["image_reference"] = fname
            # User sub-decision override
            if i in user_sub_decisions and szi in user_sub_decisions[i]:
                sz_rec["user_decision"] = user_sub_decisions[i][szi]
            sz_recs.append(sz_rec)
        zone_rec["subzones"] = sz_recs

    return zone_rec


RETAKE_WINDOW = 600.0      # seconds after saving in which a retake still belongs to that board


def _r2_upload_all(_uploads):
    """Fire the queued R2 uploads in parallel (non-blocking)."""
    def _do_upload(path, data, ct):
        try:
            if ct is None:
                with _r2_append_lock:
                    r2.append_line(path, data.decode())
            else:
                r2.upload_bytes(path, data, ct)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("R2 upload failed: %s", path)
    for u in _uploads:
        _r2_pool.submit(_do_upload, *u)


def _saved_board_doc(s):
    """The saved result the session is still on (see _resave_retaken_zone), or
    None: nothing saved yet, a new board has begun, or the retake window is over."""
    rid = s.get("_saved_board")
    if not rid or not MONGO_AVAILABLE:
        return None
    if time.time() - s.get("_saved_at", 0) > RETAKE_WINDOW:
        s.pop("_saved_board", None)
        return None
    doc = _results_col.find_one({"result_id": rid})
    zones = (doc or {}).get("zones") or []
    if (not doc or len(zones) != len(s["zones"]) or doc.get("serial", "") != s.get("serial", "")
            or any(z.get("label") != sz["label"] for z, sz in zip(zones, s["zones"]))):
        s.pop("_saved_board", None)         # not the same board any more
        return None
    return doc


def _retry_saved_board(s) -> int:
    """"Retry failed" after the board was saved: the zones that are not OK in
    the saved result are shown to the phone as waiting for a new photo."""
    doc = _saved_board_doc(s)
    if not doc:
        return 0
    s["_retake"] = {i for i, z in enumerate(doc["zones"]) if _zone_effective_status(z) != "ok"}
    return len(s["_retake"])


def _resave_retaken_zone(s, zi):
    """A zone photographed again after its board was saved replaces that zone
    in the saved result.

    Saving empties the session's checks, so without this a retake ("Retry
    failed", or simply shooting the zone again) stayed in the session and the
    protocol kept the first photo and its WARN. Only a zone that is not OK in
    the saved result is replaced, and only while the session is still on that
    board: a new serial, a reset or the phone moving on end it.
    Returns {"result_id", "overall"} or None."""
    if zi not in s.get("checked", {}):
        return None
    doc = _saved_board_doc(s)
    if not doc:
        return None
    rid = doc["result_id"]
    zones = doc["zones"]
    before = _zone_effective_status(zones[zi])
    if before == "ok":
        # Already OK in the saved result: that photo stays. The new one is not
        # kept in the session either, or moving on would save this one zone as
        # a second record of the same board.
        del s["checked"][zi]
        return None
    _uploads = []
    zones[zi] = _zone_record(s, zi, s["zones"][zi], f"results/{rid}/", _uploads, {}, {})
    overall = "ok"
    for z in zones:
        eff = _zone_effective_status(z)
        if eff == "defect":
            overall = "defect"
        elif eff == "warn" and overall == "ok":
            overall = "warn"
    from datetime import datetime, timezone
    _results_col.update_one({"result_id": rid}, {
        "$set": {"zones": zones, "overall_status": overall,
                 "zones_checked": sum(1 for z in zones if z.get("status") != "unchecked")},
        "$push": {"decision_log": {
            "at": datetime.now(timezone.utc).isoformat(),
            "by": zones[zi].get("operator", ""),
            "retaken_zone": zones[zi]["label"],
            "previous_zone_status": before,
            "zone_status": _zone_effective_status(zones[zi]),
            "previous_overall": doc.get("overall_status"),
            "overall": overall,
        }},
    })
    _r2_upload_all(_uploads)
    del s["checked"][zi]                    # it lives in the saved result now
    s.get("_retake", set()).discard(zi)
    s["_last_saved"] = {"overall": overall, "result_id": rid}
    return {"result_id": rid, "overall": overall, "zone": zi}


def _save_inspection_record(s, sid, user_decisions=None, user_sub_decisions=None):
    """Build record from session, save metadata to MongoDB, images to R2.
    Returns (record dict, result_id)."""
    if user_decisions is None:
        user_decisions = {}
    if user_sub_decisions is None:
        user_sub_decisions = {}
    from datetime import datetime, timezone, timedelta
    _tz8 = timezone(timedelta(hours=8))
    ts = datetime.now(_tz8)
    # Date + random suffix: a long-lived session must never produce the same
    # id twice (a repeat would overwrite an earlier board's record + images).
    rid = f"{sid[:8]}_{ts:%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:4]}"
    prefix = f"results/{rid}/"

    record = {
        "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.%f"),
        "result_id": rid,
        "session_id": sid,
        "template_id": s.get("template_id", ""),
        "template_name": s.get("template_name", ""),
        "recipe_version": s.get("template_version"),
        "recipe_trial": bool(s.get("template_trial")),
        "barcode_mask": s.get("barcode_mask", ""),
        "serial": s.get("serial", ""),
        "serial_type": s.get("serial_type", ""),
        "operator": s.get("operator", ""),
        **({"station": s["station"]} if s.get("station") else {}),
        # The group of whoever opened the session. The phone saves a board too
        # (all zones OK), and its requests carry no login: taking the group
        # from the request left such results without one — invisible to the
        # line's own people and to its API key.
        "group": (s["group"] if "group" in s
                  else getattr(request, "auth_group", "") or ""),
        "zones_total": len(s["zones"]),
        "zones_checked": len(s["checked"]),
        "zones": [],
        "overall_status": "ok",
    }
    # (path, data_bytes, content_type) — queued for parallel R2 upload
    _uploads = []
    for i, z in enumerate(s["zones"]):
        zone_rec = _zone_record(s, i, z, prefix, _uploads, user_decisions, user_sub_decisions)
        record["zones"].append(zone_rec)
        effective = _zone_effective_status(zone_rec)
        if effective == "defect":
            record["overall_status"] = "defect"
        elif effective == "warn" and record["overall_status"] == "ok":
            record["overall_status"] = "warn"

    # Queue reference crop per zone for R2 upload
    ref_img = s.get("ref_img")
    if ref_img is not None:
        for i, z in enumerate(s["zones"]):
            crop = _crop_zone(ref_img, z)
            if crop is not None:
                _, buf = cv2.imencode(
                    ".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 90])
                _uploads.append(
                    (prefix + f"ref_{i}.jpg", buf.tobytes(), "image/jpeg"))

    # Save metadata: MongoDB (primary) with R2 fallback
    if MONGO_AVAILABLE:
        _results_col.insert_one(dict(record))  # copy: insert_one adds _id
    else:
        r2.upload_json(prefix + "meta.json", record)

    # Append to daily log (R2)
    day = ts.strftime("%Y-%m-%d")
    _uploads.append((f"logs/log_{day}.jsonl",
                     json.dumps(record, ensure_ascii=False).encode(), None))

    _r2_upload_all(_uploads)

    s["_last_saved"] = {"overall": record["overall_status"], "result_id": rid}
    s["_saved_board"] = rid         # a retake of a non-OK zone goes into this record
    s["_saved_at"] = time.time()
    s["_retake"] = set()
    return record, rid


_save_locks: dict[str, threading.Lock] = {}


def _save_lock(sid):
    """One save at a time per session. The page and the phone both save a
    board (and a button can be pressed twice): two requests that arrive
    together both saw the checked zones and wrote the same board twice."""
    return _save_locks.setdefault(sid, threading.Lock())


@app.route("/api/session/<sid>/save_result", methods=["POST"])
def save_result(sid):
    """Save inspection result."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    with _save_lock(sid):
        return _save_result_locked(sid)


def _save_result_locked(sid):
    if not sessions[sid].get("checked"):
        # Nothing to save. When all zones are OK the phone saves the board and
        # moves on (mobile_skip_board) before this page asks to save it: saving
        # again would add an empty record without a serial. Answer with the
        # record that was just saved, so later decisions go to it.
        last = sessions[sid].get("_last_saved")
        if last:
            return jsonify({"status": "ok", "already_saved": True, **last})
        return jsonify({"status": "ok", "already_saved": True, "overall": None,
                        "result_id": None})
    user_decisions = {}
    user_sub_decisions = {}
    if request.is_json and request.json:
        raw = request.json.get("user_decisions", {})
        allowed = {"ok", "warn", "defect"}
        for k, v in raw.items():
            if str(v) in allowed:
                user_decisions[int(k)] = str(v)
        raw_sub = request.json.get("user_sub_decisions", {})
        for zk, subs in raw_sub.items():
            zi = int(zk)
            user_sub_decisions[zi] = {}
            for sk, sv in subs.items():
                if str(sv) in allowed:
                    user_sub_decisions[zi][int(sk)] = str(sv)
    else:
        app.logger.info(
            "[SAVE_RESULT] No JSON body received, is_json=%s", request.is_json)
    app.logger.info("[SAVE_RESULT] sid=%s user_decisions=%s user_sub_decisions=%s",
                    sid[:8], user_decisions, user_sub_decisions)
    record, rid = _save_inspection_record(
        sessions[sid], sid, user_decisions=user_decisions,
        user_sub_decisions=user_sub_decisions)
    # Free heavy in-memory blobs — images already persisted to R2/MongoDB
    sessions[sid]["checked"] = {}
    mobile_photos.pop(sid, None)
    return jsonify({"status": "ok", "overall": record["overall_status"], "result_id": rid})


@app.route("/api/session/<sid>/update_result", methods=["POST"])
def update_result(sid):
    """Update user decisions on an existing saved result (in-place)."""
    if not request.is_json or not request.json:
        return jsonify({"error": "JSON body required"}), 400
    rid = request.json.get("result_id")
    if not rid:
        return jsonify({"error": "result_id required"}), 400
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503

    q = {"result_id": rid}
    q.update(_group_filter())
    existing = _results_col.find_one(q)
    if not existing:
        return jsonify({"error": "Record not found"}), 404

    allowed = {"ok", "warn", "defect"}
    raw = request.json.get("user_decisions", {})
    user_decisions = {}
    for k, v in raw.items():
        if str(v) in allowed:
            user_decisions[int(k)] = str(v)
    raw_sub = request.json.get("user_sub_decisions", {})
    user_sub_decisions = {}
    for zk, subs in raw_sub.items():
        zi = int(zk)
        user_sub_decisions[zi] = {}
        for sk, sv in subs.items():
            if str(sv) in allowed:
                user_sub_decisions[zi][int(sk)] = str(sv)
    app.logger.info("[UPDATE_RESULT] rid=%s user_decisions=%s user_sub_decisions=%s",
                    rid, user_decisions, user_sub_decisions)

    # Update zones in-place
    zones = existing.get("zones", [])
    overall = "ok"
    status_rank = {"ok": 0, "warn": 1, "defect": 2}
    for i, z in enumerate(zones):
        if i in user_decisions:
            z["user_decision"] = user_decisions[i]
        elif "user_decision" in z:
            del z["user_decision"]
        # Update subzone decisions
        for si, sz in enumerate(z.get("subzones", [])):
            if i in user_sub_decisions and si in user_sub_decisions[i]:
                sz["user_decision"] = user_sub_decisions[i][si]
            elif "user_decision" in sz:
                del sz["user_decision"]
        # Recompute zone effective status:
        eff = _zone_effective_status(z)
        if eff == "defect":
            overall = "defect"
        elif eff == "warn" and overall == "ok":
            overall = "warn"

    from datetime import datetime, timezone
    _results_col.update_one({"result_id": rid}, {
        "$set": {"zones": zones, "overall_status": overall},
        "$push": {"decision_log": {
            "at": datetime.now(timezone.utc).isoformat(),
            "by": getattr(request, "auth_user", ""),
            "previous_overall": existing.get("overall_status"),
            "overall": overall,
            "user_decisions": {str(k): v for k, v in user_decisions.items()},
            "user_sub_decisions": {
                str(z): {str(k): v for k, v in subs.items()}
                for z, subs in user_sub_decisions.items()},
        }},
    })
    return jsonify({"status": "ok", "overall": overall, "result_id": rid})


def _result_visible(rid: str) -> bool:
    """May the current user or API key see this saved result? Images are
    stored by result id, so the image routes ask this before serving one."""
    grp_f = _group_filter()
    if not grp_f:                      # admin, or an API key without a group
        return True
    if MONGO_AVAILABLE:
        q = {"result_id": rid}
        q.update(grp_f)
        return _results_col.find_one(q, {"_id": 1}) is not None
    meta = r2.download_json(f"results/{rid}/meta.json") or {}
    return meta.get("group") == grp_f.get("group")


# ─── External API v1 (read-only, for integrations) ───────────────────────────

@app.route("/api/v1/results")
def api_v1_list_results():
    """External API: list inspection results with date/serial/template filters.
    Auth: X-Auth-Key header with an apk_ key (read scope).
    Query params: from, to (ISO dates), serial, template, operator, limit, offset.
    """
    import re as _re
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503

    limit = request.args.get("limit", 50, type=int)
    offset = request.args.get("offset", 0, type=int)
    limit = min(limit, 500)

    conditions = []
    # Date range filter
    date_from = request.args.get("from", "").strip()
    date_to = request.args.get("to", "").strip()
    if date_from:
        conditions.append({"timestamp": {"$gte": date_from}})
    if date_to:
        # Include the whole day
        if len(date_to) == 10:
            date_to += "T23:59:59.999999"
        conditions.append({"timestamp": {"$lte": date_to}})

    # Field filters (support * wildcard)
    for param, field in [("serial", "serial"), ("template", "template_name"),
                         ("operator", "operator"), ("status", "overall_status")]:
        val = request.args.get(param, "").strip()
        if val and val != "*":
            segments = val.split("*")
            pattern = ".*".join(_re.escape(s) for s in segments)
            conditions.append({field: {"$regex": pattern, "$options": "i"}})

    # Group filter (API keys with no group see everything)
    grp_f = _group_filter()
    if grp_f:
        conditions.append(grp_f)

    mongo_filter = {"$and": conditions} if len(conditions) > 1 else (
        conditions[0] if conditions else {})

    total = _results_col.count_documents(mongo_filter)
    cursor = (_results_col.find(mongo_filter, {"_id": 0})
              .sort("timestamp", -1).skip(offset).limit(limit))
    results = []
    for doc in cursor:
        rid = doc.get("result_id", "")
        # Enrich zone image fields with URL paths
        for z in doc.get("zones", []):
            if z.get("image"):
                z["image_url"] = f"/api/v1/results/{rid}/images/{z['image']}"
            for sz in z.get("subzones", []):
                for img_field in ("image_defects", "image_heatmap",
                                  "image_extracted", "image_reference"):
                    if sz.get(img_field):
                        sz[f"{img_field}_url"] = (
                            f"/api/v1/results/{rid}/images/{sz[img_field]}")
        results.append(doc)
    return jsonify({"total": total, "limit": limit, "offset": offset,
                    "results": results})


@app.route("/api/v1/results/<rid>")
def api_v1_get_result(rid):
    """External API: get a single inspection result by result_id.
    Optional ?images=base64 to inline images as data URIs."""
    import re as _re
    import base64
    if not _re.match(r'^[a-zA-Z0-9_\-]+$', rid):
        return jsonify({"error": "invalid result_id"}), 400
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503

    q = {"result_id": rid}
    q.update(_group_filter())
    doc = _results_col.find_one(q, {"_id": 0})
    if not doc:
        return jsonify({"error": "not found"}), 404

    inline = request.args.get("images", "").lower() == "base64"
    for z in doc.get("zones", []):
        if z.get("image"):
            if inline:
                data = r2.download_bytes(f"results/{rid}/{z['image']}")
                z["image_base64"] = base64.b64encode(
                    data).decode() if data else None
            z["image_url"] = f"/api/v1/results/{rid}/images/{z['image']}"
        for sz in z.get("subzones", []):
            for img_field in ("image_defects", "image_heatmap",
                              "image_extracted", "image_reference"):
                fname = sz.get(img_field)
                if fname:
                    if inline:
                        data = r2.download_bytes(f"results/{rid}/{fname}")
                        sz[f"{img_field}_base64"] = (
                            base64.b64encode(data).decode() if data else None)
                    sz[f"{img_field}_url"] = (
                        f"/api/v1/results/{rid}/images/{fname}")
    return jsonify(doc)


@app.route("/api/v1/results/<rid>/images/<fname>")
def api_v1_result_image(rid, fname):
    """External API: serve a result image from R2."""
    import re
    if (not re.match(r'^[a-zA-Z0-9_\-]+$', rid)
            or not re.match(r'^[a-zA-Z0-9_\-]+\.jpg$', fname)):
        return jsonify({"error": "invalid"}), 400
    if not _result_visible(rid):       # same answer as for a missing image
        return jsonify({"error": "not found"}), 404
    data = r2.download_bytes(f"results/{rid}/{fname}")
    if not data:
        return jsonify({"error": "not found"}), 404
    return send_file(io.BytesIO(data), mimetype="image/jpeg")


# ─── Verdict by serial number (for a line system that cannot call us back) ───
# The line system runs a small script with the scanned serial at the end of an
# operation (integrations/windows/zi_check.py); the script asks for the verdict
# of the latest inspection of that board and turns it into an exit code.

def _zone_own_status(z: dict):
    """What the zone as a whole was calculated to be, before its subzones
    could raise it. Stored since 2026-12; for older calibrated results it is
    recomputed from the saved score and limits; None when unknown."""
    if z.get("own_status"):
        return z["own_status"]
    a = z.get("anomaly") or {}
    if all(isinstance(a.get(k), (int, float)) for k in ("score", "t_ok", "t_def")):
        return "ok" if a["score"] <= a["t_ok"] else "warn" if a["score"] <= a["t_def"] else "defect"
    return None


def _zone_effective_status(z: dict) -> str:
    """ok | warn | defect | unchecked — the status a zone ends up with.
    The operator's decision on the zone wins. Otherwise it is the worse of
    the zone's own calculated status and its subzones (each with the
    operator's decision, if any). A subzone decision clears that subzone only:
    a deviation elsewhere in the zone still needs a decision on the zone.
    (Until 2026-12 a zone with subzones took the subzones' status alone, so a
    zone-level warning or defect outside them was saved as OK.)"""
    if z.get("user_decision"):
        return z["user_decision"]
    subs = z.get("subzones") or []
    if not subs:
        return z.get("status") or "unchecked"
    rank = {"ok": 0, "warn": 1, "defect": 2}
    worst = max(rank.get(sz.get("user_decision") or sz.get("status"), 0) for sz in subs)
    # own is None only for old reference-comparison results: there the subzones decide, as before
    worst = max(worst, rank.get(_zone_own_status(z), 0))
    return ("ok", "warn", "defect")[worst]


def _verdict_from_record(doc: dict) -> dict:
    """Pass only when every zone of the recipe was checked and is OK.
    reason: ok | defect | incomplete | warn (the first that applies)."""
    zones = doc.get("zones") or []
    problems = []
    for z in zones:
        st = _zone_effective_status(z)
        if st != "ok":
            problems.append({"label": z.get("label", ""), "status": st})
    statuses = {p["status"] for p in problems}
    overall = doc.get("overall_status")
    total = doc.get("zones_total", len(zones))
    checked = doc.get("zones_checked", len(zones))
    if "defect" in statuses or overall == "defect":
        reason = "defect"
    elif not zones or "unchecked" in statuses or checked < total:
        reason = "incomplete"
    elif "warn" in statuses or overall == "warn":
        reason = "warn"
    elif problems or overall != "ok":
        reason = "incomplete"          # unknown status: never report a pass
    else:
        reason = "ok"
    return {"verdict": "pass" if reason == "ok" else "fail",
            "reason": reason, "problem_zones": problems,
            "zones_total": total, "zones_checked": checked}


def _gate_verdict(doc: dict) -> dict:
    """_verdict_from_record as the line system gets it: an OK from a trial
    recipe is not a pass. A trial recipe went to the line with fewer samples
    than required, so nobody has shown that it catches defects (owner's
    decision, 2026-12-01, after a trial version passed boards with planted
    defects). The inspection itself is still reported."""
    out = _verdict_from_record(doc)
    if doc.get("recipe_trial") and out["verdict"] == "pass":
        out.update(verdict="fail", reason="trial")
    return out


VERDICT_HISTORY_MAX = 50       # inspections of one serial listed in a verdict answer


def _gate_history_row(doc: dict, base: str) -> dict:
    v = _gate_verdict(doc)
    rid = doc.get("result_id", "")
    return {"result_id": rid, "timestamp": doc.get("timestamp", ""),
            "verdict": v["verdict"], "reason": v["reason"],
            "problem_zones": [p["label"] for p in v["problem_zones"]],
            "zones_total": v["zones_total"], "zones_checked": v["zones_checked"],
            "template": doc.get("template_name", ""),
            "recipe_version": doc.get("recipe_version"),
            "recipe_trial": bool(doc.get("recipe_trial")),
            "operator": doc.get("operator", ""),
            "url": f"{base}/r/{rid}"}


def _gate_details(doc: dict) -> dict:
    """The engineering view of one saved result for the line system's log:
    every zone with its score against its limit, what the known-defect check
    said, what a person decided and what was photographed again."""
    log = doc.get("decision_log") or []
    retakes = {}
    for e in log:
        if e.get("retaken_zone"):
            retakes[e["retaken_zone"]] = retakes.get(e["retaken_zone"], 0) + 1
    zones, stamps, decided = [], [], []
    for i, z in enumerate(doc.get("zones") or []):
        a = z.get("anomaly") or {}
        known = a.get("presence") or {}
        calculated = z.get("status", "unchecked")
        effective = _zone_effective_status(z)
        subs = [{"label": sz.get("label", ""), "status": sz.get("status", ""),
                 **({"decision": sz["user_decision"]} if sz.get("user_decision") else {})}
                for sz in z.get("subzones") or []
                if sz.get("status") not in (None, "ok") or sz.get("user_decision")]
        row = {"index": i + 1, "label": z.get("label", ""), "status": effective,
               "calculated": calculated}
        if a.get("t_ok"):
            row.update(score=round(a.get("score", 0), 3), limit=round(a["t_ok"], 3),
                       defect_limit=round(a.get("t_def", 0), 3),
                       # share of the OK limit used: 100% = at the limit
                       load_pct=round(100.0 * a.get("score", 0) / a["t_ok"]))
        if known:
            # "missing"/"present" are how results saved before 2026-12-02 named it
            hit = known.get("status") in ("defect", "missing")
            row["known_defect"] = {"hit": hit, "score": known.get("score"),
                                   **({"type": known.get("type") or "missing"} if hit else {})}
        if z.get("user_decision"):
            row["decision"] = z["user_decision"]
            decided.append(row["label"])
        elif any(s.get("decision") for s in subs):
            decided.append(row["label"])
        if subs:
            row["subzones"] = subs
        if retakes.get(row["label"]):
            row["retakes"] = retakes[row["label"]]
        if z.get("checked_at"):
            stamps.append(z["checked_at"])
        zones.append(row)
    out = {"zones": zones, "decided_by_person": decided, "retaken": retakes,
           "changes_after_saving": len(log)}
    if log:
        out["last_change"] = {"at": log[-1].get("at", ""), "by": log[-1].get("by", "")}
    loaded = [z for z in zones if "load_pct" in z and z["calculated"] != "unchecked"]
    if loaded:
        worst = max(loaded, key=lambda z: z["load_pct"])
        out["closest_to_limit"] = {"label": worst["label"], "load_pct": worst["load_pct"]}
    if len(stamps) > 1:
        from datetime import datetime
        try:
            ts = sorted(datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S") for t in stamps)
            out["shooting_seconds"] = int((ts[-1] - ts[0]).total_seconds())
        except ValueError:
            pass
    return out


def _public_base_url() -> str:
    configured = app.config.get("BASE_URL", "")
    if configured:
        return configured.rstrip("/")
    host = request.headers.get("X-Forwarded-Host", request.host)
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    return f"{scheme}://{host}"


def _gate_answer(serial: str, template: str = "", max_age: float | None = None) -> dict:
    """What /api/v1/verdict answers for one serial, with the rights of whoever asks."""
    import re as _re
    from datetime import datetime, timezone, timedelta

    def _exact(value):
        return {"$regex": f"^{_re.escape(value)}$", "$options": "i"}

    conditions = [{"serial": _exact(serial)}]
    everything = list(conditions)       # for the history: no recipe / age filter
    if template:
        conditions.append({"template_name": _exact(template)})
    if max_age is not None:
        # Result timestamps are stored as UTC+8 wall-clock strings.
        cutoff = datetime.now(timezone(timedelta(hours=8))) - timedelta(hours=max_age)
        conditions.append(
            {"timestamp": {"$gte": cutoff.strftime("%Y-%m-%dT%H:%M:%S.%f")}})
    grp_f = _group_filter()
    if grp_f:
        conditions.append(grp_f)
        everything.append(grp_f)
    mongo_filter = {"$and": conditions}

    out = {"serial": serial, "verdict": "not_inspected", "reason": "not_found",
           "inspections": 0}
    # "unrecognized" is what a result gets when no code was read off the board.
    if not serial or serial.lower() == "unrecognized":
        return out
    doc = _results_col.find_one(mongo_filter, {"_id": 0},
                                sort=[("timestamp", -1)])
    if not doc:
        return out
    rid = doc.get("result_id", "")
    base = _public_base_url()
    out.update(_gate_verdict(doc))
    history = [_gate_history_row(d, base) for d in _results_col.find(
        {"$and": everything}, {"_id": 0}).sort("timestamp", -1).limit(VERDICT_HISTORY_MAX)]
    for h in history:
        h["counted"] = h["result_id"] == rid
    now8 = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
    try:
        age_h = round((now8 - datetime.strptime(doc.get("timestamp", "")[:19],
                                                "%Y-%m-%dT%H:%M:%S")).total_seconds() / 3600, 2)
    except ValueError:
        age_h = None
    out.update({
        "age_hours": age_h,
        "details": _gate_details(doc),
        "history": history,
        "history_total": _results_col.count_documents({"$and": everything}),
        "serial": doc.get("serial", serial),
        "inspections": _results_col.count_documents(mongo_filter),
        "result_id": rid,
        "timestamp": doc.get("timestamp", ""),
        "template": doc.get("template_name", ""),
        "recipe_version": doc.get("recipe_version"),
        "recipe_trial": bool(doc.get("recipe_trial")),
        "operator": doc.get("operator", ""),
        "url": f"{base}/r/{rid}",
    })
    return out


@app.route("/api/v1/verdict")
def api_v1_verdict():
    """External API: verdict of the LATEST inspection of one serial number.
    Query: serial (required, exact match, case-insensitive),
           template (optional, exact recipe name),
           max_age_hours (optional, ignore older inspections).
    Always 200 when the question could be answered:
      verdict = pass | fail | not_inspected.
    With an inspection found the answer also carries `details` (every zone of
    that inspection: score against limit, known-defect check, decisions,
    retakes) and `history`: every inspection of this serial the key may see,
    newest first, whatever the recipe or age (`counted` marks the one the
    verdict is about)."""
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503
    serial = request.args.get("serial", "").strip()
    if not serial or len(serial) > 200:
        return jsonify({"error": "serial is required"}), 400
    max_age = request.args.get("max_age_hours", type=float)
    if max_age is not None and max_age <= 0:
        return jsonify({"error": "max_age_hours must be positive"}), 400
    return jsonify(_gate_answer(serial, request.args.get("template", "").strip(), max_age))


# ─── Station API: a robot (or any program) runs inspections ──────────────────
# recipe → [ serial photo → zone photos → finish ] → next board. The station
# asks, the server answers; a zone's verdict comes back in the answer to its
# photo. Keys with scope "station" (auth_keys.json, api_keys) may use it.
STATION_TTL = 3600             # an idle station session lives an hour
# Version of the station API, in the X-Station-Api header of every station
# answer and in "api" of session and state. 1 (no header): the six requests and
# the phone camera. 2: pictures (image, zone_image), zone try, zone reference,
# shot with max.
STATION_API = 2
STATION_IMAGE_SIDE = 1280      # px, long side of a picture given to a station
STATION_IMAGE_BYTES = 300_000  # and its size at most
STATION_IMAGES_KEEP = 20       # pictures a session keeps, newest
STATION_IMAGE_TTL = 600.0      # seconds a picture can be fetched


@app.after_request
def _station_api_header(resp):
    if request.path.startswith("/api/v1/station/"):
        resp.headers["X-Station-Api"] = str(STATION_API)
    return resp


def _station_error(code: str, message: str, http: int):
    return jsonify({"error": code, "message": message}), http


def _station_guard():
    if getattr(request, "auth_scope", "full") not in ("station", "full"):
        return _station_error("forbidden", "A station key is required", 403)
    return None


def _station_session(sid):
    """(session, None) or (None, error). A key sees its own group's sessions."""
    s = sessions.get(sid)
    grp = getattr(request, "auth_group", None)
    if not s or not s.get("station") or (grp is not None and s.get("group") != grp):
        return None, _station_error(
            "session_not_found",
            "No such station session (the server restarted or the session "
            "was idle too long): open a new one", 404)
    s["_last_active"] = time.time()
    return s, None


def _station_progress(s) -> dict:
    checked = sorted(i + 1 for i in s["checked"])
    return {"checked": checked,
            "remaining": [n for n in range(1, len(s["zones"]) + 1) if n not in checked]}


def _station_zone_row(s, i: int) -> dict:
    """One zone of the board in work, as the station sees it."""
    row = {"n": i + 1, "label": s["zones"][i].get("label", ""), "status": None}
    info = s["checked"].get(i)
    if info:
        a = info.get("anomaly") or {}
        row.update(status=(info.get("defect_info") or {}).get("status"),
                   verdict=(info.get("defect_info") or {}).get("verdict"),
                   score=a.get("score"), limit=a.get("t_ok"))
    return row


def _station_jpeg(img, side: int = STATION_IMAGE_SIDE, limit: int = STATION_IMAGE_BYTES) -> bytes:
    """The picture as a JPEG no longer than `side` and no heavier than `limit`."""
    h, w = img.shape[:2]
    if max(h, w) > side:
        k = side / max(h, w)
        img = cv2.resize(img, (max(1, round(w * k)), max(1, round(h * k))), interpolation=cv2.INTER_AREA)
    for q in (82, 72, 62, 50, 38):
        data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])[1].tobytes()
        if len(data) <= limit:
            break
    return data


def _station_keep_image(s, sid: str, data: bytes) -> str:
    """Keep a picture for the station to fetch; the answer carries its address.
    Memory only: the newest few of the session, for a few minutes."""
    with _station_images_lock:
        kept = s.setdefault("_st_images", {})
        s["_st_image_seq"] = i = s.get("_st_image_seq", 0) + 1
        kept[i] = (data, time.time())
        now = time.time()
        for old in [k for k, (_, at) in kept.items() if now - at > STATION_IMAGE_TTL]:
            del kept[old]
        for old in sorted(kept)[:-STATION_IMAGES_KEEP]:
            del kept[old]
    return f"{_public_base_url()}/api/v1/station/{sid}/image/{i}.jpg"


_station_images_lock = threading.Lock()


def _station_frame_image(img, quad=None, status: str = "", polys=None) -> bytes:
    """The frame a decision was made on, made small. With the zone outlined in
    the colour of its status and the areas over the limit outlined in red."""
    h, w = img.shape[:2]
    if max(h, w) > STATION_IMAGE_SIDE:
        k = STATION_IMAGE_SIDE / max(h, w)
        img = cv2.resize(img, (max(1, round(w * k)), max(1, round(h * k))), interpolation=cv2.INTER_AREA)
    else:
        img = img.copy()
    h, w = img.shape[:2]
    if quad and len(quad) == 4:
        pts = np.float32([[px * w, py * h] for px, py in quad])
        t = max(2, round(max(h, w) / 400))
        if polys:
            try:
                M = cv2.getPerspectiveTransform(np.float32([[0, 0], [1, 0], [1, 1], [0, 1]]), pts)
                lines = [np.int32(cv2.perspectiveTransform(np.float32(p).reshape(-1, 1, 2), M))
                         for p in polys if len(p) >= 3]
                cv2.polylines(img, lines, True, (0, 0, 255), max(1, t - 1), cv2.LINE_AA)
            except cv2.error:
                pass
        box = np.int32(pts).reshape(-1, 1, 2)
        cv2.polylines(img, [box], True, (0, 0, 0), t + 4, cv2.LINE_AA)
        cv2.polylines(img, [box], True, _MARK_COLOURS.get(status, (255, 255, 255)), t, cv2.LINE_AA)
    return _station_jpeg(img)


def _station_fit(data: dict, quad, n: int, shape):
    """How the frame sits on zone n: where the zone is in the frame, how much
    of it is there, how it is turned. None when nothing is known (a recipe
    without calibration whose photo did not match)."""
    calibrated = data.get("mode") == "calibrated"
    if not quad:
        if not calibrated:
            return None
        return {"aligned": False, "coverage": None, "center": None, "offset": None, "size": None,
                "rotation_deg": None, "view_deviation_deg": None, "quad": None}
    h, w = shape[:2]
    q = np.float64(quad)
    cx, cy = float(q[:, 0].mean()), float(q[:, 1].mean())
    top = (q[1] - q[0]) * (w, h)                      # the zone's top edge, in pixels
    scores = data.get("all_scores") or []
    view = data.get("view_dev")
    return {
        "aligned": True,
        "coverage": scores[n - 1] if calibrated and len(scores) >= n else None,
        "center": [round(cx, 4), round(cy, 4)],
        "offset": [round(cx - 0.5, 4), round(cy - 0.5, 4)],
        "size": [round(float(q[:, 0].max() - q[:, 0].min()), 4),
                 round(float(q[:, 1].max() - q[:, 1].min()), 4)],
        "rotation_deg": round(float(np.degrees(np.arctan2(top[1], top[0]))), 1),
        "view_deviation_deg": round(float(view), 1) if view is not None else None,
        "quad": [[round(float(x), 4), round(float(y), 4)] for x, y in q],
    }


def _station_fit_size(s, img):
    """A frame much larger than the reference is made smaller before a check."""
    ref_h, ref_w = s["ref_img"].shape[:2]
    h, w = img.shape[:2]
    max_dim = max(ref_h, ref_w) * 2
    if max(h, w) > max_dim:
        k = max_dim / max(h, w)
        img = cv2.resize(img, (int(w * k), int(h * k)))
    return img


def _station_check(s, sid: str, n: int, img, dry: bool):
    """Check the picture as zone n: (data, info, None) or (None, None, error).
    info is the zone's entry of the board. dry: the board in work is not
    touched and nothing is saved — the check runs on a copy of the session
    that has no board (so it can never reach a saved result either)."""
    target, tmp = sid, None
    if dry:
        if NN_AVAILABLE and s.get("_ref_sift") is None:
            s["_ref_sift"] = reference_sift(s["ref_img"])     # computed once, for the real session
        shadow = dict(s)
        shadow["checked"] = {}
        for k in ("_saved_board", "_saved_at", "_retake", "_board", "serial", "serial_type",
                  "_st_images"):
            shadow.pop(k, None)
        target = tmp = "try-" + secrets.token_hex(8)
        sessions[tmp] = shadow
    try:
        with _check_slots:
            out = _check_zone_impl(target, photo_img=img, expected_zone=n - 1, strict_zone=True)
        info = sessions[target]["checked"].get(n - 1)
    except Exception:
        app.logger.exception("Station photo check failed")
        return None, None, _station_error(
            "check_failed", "The check failed on the server: send the photo again", 500)
    finally:
        if tmp:
            sessions.pop(tmp, None)
            _save_locks.pop(tmp, None)
    resp, code = out if isinstance(out, tuple) else (out, 200)
    data = resp.get_json()
    if code != 200:
        return None, None, _station_error("check_failed", data.get("error", "Check failed"), code)
    return data, (info if data.get("matched") else None), None


def _station_zone_answer(s, sid: str, n: int, img, data: dict, info, dry: bool) -> dict:
    """The answer of zone/<n> and zone/<n>/try: the same fields from the same
    check; try adds how the frame fits the zone."""
    label = s["zones"][n - 1].get("label", "")
    quad = (info or {}).get("photo_quad") or data.get("zone_quad")
    out = {"zone": n, "label": label}
    if info is None:
        hint = _unmatched_hint(data, img)
        if not dry:
            _keep_unmatched(s, img, n - 1, data, hint)
        out.update(status="not_matched",
                   verdict=hint or "The photo does not show this zone as the reference does")
        status = ""
    else:
        d, a = info.get("defect_info") or {}, info.get("anomaly") or {}
        status = d.get("status")
        known = a.get("presence")
        subs = info.get("subzone_results") or []
        out.update(status=status, verdict=d.get("verdict"), score=a.get("score"), limit=a.get("t_ok"),
                   **({"known_defect": known} if known else {}),
                   **({"subzones": [{"label": z.get("label", ""), "status": z.get("status")}
                                    for z in subs]} if subs else {}))
    if dry:
        out["fit"] = _station_fit(data, quad, n, img.shape)
    out["image"] = _station_keep_image(
        s, sid, _station_frame_image(img, quad, status, (info or {}).get("defect_polys")))
    if info and info.get("zone_defects_b64"):
        out["zone_image"] = _station_keep_image(s, sid, base64.b64decode(info["zone_defects_b64"]))
    if not dry:
        out.update(_station_progress(s))
    return out


def _station_previous(s, serial: str) -> dict:
    """Earlier saved inspections of this serial that the session's group sees."""
    if not MONGO_AVAILABLE:
        return {"count": 0, "last": None}
    q = {"serial": serial}
    if s.get("group"):
        q["group"] = s["group"]
    last = _results_col.find_one(q, {"_id": 0}, sort=[("timestamp", -1)])
    return {"count": _results_col.count_documents(q),
            "last": _gate_verdict(last)["verdict"] if last else None}


# ─── Station camera: a phone takes the station's pictures ────────────────────
# The phone opens /mobile/station?token=…, keeps one request waiting on the
# server ("need a frame?") and answers it with a JPEG when a station asks for
# a shot. The page knows nothing of recipes or zones. Frames live in memory
# only, until the station takes them: never on disk, never in R2.
CAM_ONLINE_GAP = 3.0           # seconds without the phone asking → offline
CAM_WAIT_MAX = 15.0            # the phone's waiting request is answered at least this often
CAM_SHOT_DEFAULT, CAM_SHOT_MAX = 10.0, 20.0
CAM_FRAME_KEEP = 30.0          # a frame nobody took is dropped after this
CAM_MAX_SIDE = (320, 1920)     # what "max" of a shot may ask for
_station_cams: dict[str, dict] = {}
_station_cams_lock = threading.Lock()


class _CamError(Exception):
    def __init__(self, code, message, http):
        Exception.__init__(self, message)
        self.code, self.message, self.http = code, message, http

    def response(self):
        return _station_error(self.code, self.message, self.http)


def _cam_entry(token: str):
    """The token's record when it is a station camera, else None."""
    e = _mobile_tokens.get(token)
    return e if e and e.get("mode") == "station_cam" else None


def _cam_state(token: str) -> dict:
    with _station_cams_lock:
        st = _station_cams.get(token)
        if st is None:
            st = _station_cams[token] = {
                "want": 0, "have": 0, "frame": None, "frame_at": 0.0, "seen": 0.0,
                "waiting": 0, "busy": False, "shots": 0, "last_shot": None, "size": None,
                "max": None,
                "cond": threading.Condition()}
        return st


def _cam_online(st: dict) -> bool:
    return st["waiting"] > 0 or time.time() - st["seen"] < CAM_ONLINE_GAP


def _cam_for_key(token: str):
    """(entry, state) of a camera the request's key may use, or raises."""
    e = _cam_entry(token)
    grp = getattr(request, "auth_group", None)
    if not e or (grp is not None and (e.get("group") or "") != grp):
        raise _CamError("camera_not_found",
                        "No such station camera for this key: pair the phone again", 404)
    return e, _cam_state(token)


def _camera_frame(token: str, timeout: float = CAM_SHOT_DEFAULT, max_side: int | None = None):
    """Ask the phone for a frame and wait for it: (jpeg bytes, seq). The one
    place a frame is taken — the shot request and board/zone with camera=.
    max_side: the phone is asked for a smaller frame (a preview: it comes
    faster); a frame for inspection is always asked for in full."""
    e, st = _cam_for_key(token)
    cond = st["cond"]
    with cond:
        if not _cam_online(st):
            raise _CamError("camera_offline",
                            "The phone is not connected: open the camera page on it "
                            "(screen on, Safari in front)", 409)
        if st["busy"]:
            raise _CamError("camera_busy", "Another shot is being taken with this camera", 409)
        st["busy"] = True
        st["want"] += 1
        seq = st["want"]
        st["max"] = max_side
        st["frame"] = None
        cond.notify_all()                    # wake the phone's waiting request
        deadline = time.time() + timeout
        try:
            while st["have"] < seq:
                left = deadline - time.time()
                if left <= 0:
                    break
                cond.wait(left)
            frame = st["frame"] if st["have"] == seq else None
            st["frame"] = None
            st["have"] = seq                 # a late frame of this number is refused
        finally:
            st["busy"] = False
    if frame is None:
        raise _CamError("camera_timeout",
                        "The phone is connected but sent no frame in time", 504)
    from datetime import datetime, timezone, timedelta
    st["shots"] += 1
    st["last_shot"] = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S")
    if time.time() - e.get("ts", 0) > 3600:  # a working station keeps its link alive
        with _MOBILE_TOKENS_LOCK:
            e["ts"] = time.time()
            _persist_mobile_tokens()
    if max_side:
        # A phone page opened before this was added still sends the full frame.
        img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
        if img is not None and max(img.shape[:2]) > max_side:
            frame = _station_jpeg(img, max_side)
    return frame, seq


def _cam_qr(url: str) -> list:
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    return ["".join("1" if c else "0" for c in row) for row in qr.get_matrix()]


def _cam_qr_text(rows: list) -> str:
    """The QR for a terminal: two matrix rows per line of half blocks, dark
    modules drawn light (terminals are mostly dark; phones read both)."""
    if len(rows) % 2:
        rows = rows + ["0" * len(rows[0])]
    glyph = {("0", "0"): "█", ("0", "1"): "▀", ("1", "0"): "▄", ("1", "1"): " "}
    return "\n".join("".join(glyph[(a, b)] for a, b in zip(rows[i], rows[i + 1]))
                     for i in range(0, len(rows), 2))


def _cam_public(token: str, e: dict, st: dict) -> dict:
    url = f"{_public_base_url()}/mobile/station?token={token}"
    return {"token": token, "station": e.get("station", ""), "url": url,
            "online": _cam_online(st), "shots": st["shots"], "last_shot": st["last_shot"],
            "frame_size": st["size"]}


@app.route("/api/v1/station/camera", methods=["POST"])
def station_camera_pair():
    """Link for the phone that is this station's camera:
    {"station": name, "new": true to replace the link}."""
    err = _station_guard()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    station = " ".join(str(body.get("station") or request.form.get("station") or "").split())[:40]
    if not station:
        return _station_error("bad_request", "station (the name of the station) is required", 400)
    grp = getattr(request, "auth_group", "") or ""
    new = body.get("new") in (True, 1, "1", "true") or request.form.get("new") in ("1", "true")
    with _MOBILE_TOKENS_LOCK:
        token = next((t for t, v in _mobile_tokens.items()
                      if v.get("mode") == "station_cam" and v.get("station") == station
                      and (v.get("group") or "") == grp), None)
        if token and new:
            del _mobile_tokens[token]
            with _station_cams_lock:
                old = _station_cams.pop(token, None)
            if old:
                with old["cond"]:
                    old["cond"].notify_all()
            token = None
        if not token:
            token = secrets.token_urlsafe(16)
        _mobile_tokens[token] = {"sid": None, "mode": "station_cam", "station": station,
                                 "group": grp, "ts": time.time()}
        _persist_mobile_tokens()
    e = _mobile_tokens[token]
    out = _cam_public(token, e, _cam_state(token))
    out["qr"] = _cam_qr(out["url"])
    return jsonify(out)


@app.route("/api/v1/station/camera/<token>", methods=["GET"])
def station_camera_status(token):
    """Is the phone connected, how many frames it gave. Changes nothing."""
    try:
        e, st = _cam_for_key(token)
    except _CamError as ex:
        return ex.response()
    return jsonify(_cam_public(token, e, st))


@app.route("/api/v1/station/camera/<token>/qr", methods=["GET"])
def station_camera_qr(token):
    """The phone link and its QR as text, for a terminal (curl)."""
    try:
        e, st = _cam_for_key(token)
    except _CamError as ex:
        return ex.response()
    url = _cam_public(token, e, st)["url"]
    return Response(f"{_cam_qr_text(_cam_qr(url))}\n{url}\n", mimetype="text/plain; charset=utf-8")


@app.route("/api/v1/station/camera/<token>/shot", methods=["POST"])
def station_camera_shot(token):
    """Take a frame with the phone and answer with it (image/jpeg)."""
    err = _station_guard()
    if err:
        return err
    timeout = request.values.get("timeout", type=float) or CAM_SHOT_DEFAULT
    max_side = None
    if request.values.get("max") not in (None, ""):
        max_side = request.values.get("max", type=int)
        if max_side is None or not CAM_MAX_SIDE[0] <= max_side <= CAM_MAX_SIDE[1]:
            return _station_error(
                "bad_request", f"max is the long side in pixels, {CAM_MAX_SIDE[0]}..{CAM_MAX_SIDE[1]}", 400)
    try:
        frame, seq = _camera_frame(token, max(0.05, min(timeout, CAM_SHOT_MAX)), max_side)
    except _CamError as ex:
        return ex.response()
    return Response(frame, mimetype="image/jpeg", headers={"X-Shot-Seq": str(seq)})


@app.route("/mobile/station")
def station_camera_page():
    resp = make_response(render_template("station_camera.html"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/mobile/<token>/cam", methods=["GET"])
def station_camera_poll(token):
    """The phone asks whether a frame is needed. With wait=N the answer is
    held up to N seconds until one is — no busy polling."""
    e = _cam_entry(token)
    if not e:
        return jsonify({"error": "Invalid link"}), 404
    st = _cam_state(token)
    wait = max(0.0, min(request.args.get("wait", default=0.0, type=float), CAM_WAIT_MAX))
    cond = st["cond"]
    with cond:
        st["seen"] = time.time()
        if st["frame"] is not None and time.time() - st["frame_at"] > CAM_FRAME_KEEP:
            st["frame"] = None
        st["waiting"] += 1
        try:
            deadline = time.time() + wait
            while st["want"] <= st["have"] and _mobile_tokens.get(token) is e:
                left = deadline - time.time()
                if left <= 0:
                    break
                cond.wait(left)
        finally:
            st["waiting"] -= 1
            st["seen"] = time.time()
        shot = st["want"] if st["want"] > st["have"] else 0
    if _mobile_tokens.get(token) is not e:          # the link was replaced meanwhile
        return jsonify({"error": "Invalid link"}), 404
    return jsonify({"station": e.get("station", ""), "shot": shot,
                    "max": st.get("max") if shot else None})


@app.route("/api/mobile/<token>/cam/<int:seq>", methods=["POST"])
def station_camera_frame(token, seq):
    """The phone's frame for shot number seq."""
    e = _cam_entry(token)
    if not e:
        return jsonify({"error": "Invalid link"}), 404
    st = _cam_state(token)
    file = request.files.get("photo")
    data = file.read() if file else b""
    if data[:2] != b"\xff\xd8":
        return jsonify({"error": "A JPEG in field 'photo' is expected"}), 400
    cond = st["cond"]
    with cond:
        st["seen"] = time.time()
        if seq != st["want"] or st["have"] >= st["want"]:
            return jsonify({"error": "This frame is not expected (too late, or sent twice)"}), 409
        st["frame"], st["frame_at"], st["have"] = data, time.time(), seq
        w, h = request.form.get("w", type=int), request.form.get("h", type=int)
        if w and h:
            st["size"] = [w, h]
        cond.notify_all()
    return jsonify({"status": "ok", "shot": seq})


def _cleanup_station_cams():
    """Frames nobody took, and the state of links that are gone."""
    now = time.time()
    with _station_cams_lock:
        items = list(_station_cams.items())
    for token, st in items:
        with st["cond"]:
            if st["frame"] is not None and now - st["frame_at"] > CAM_FRAME_KEEP:
                st["frame"] = None
        if _cam_entry(token) is None and not st["busy"] and st["waiting"] == 0:
            with _station_cams_lock:
                _station_cams.pop(token, None)


def _station_photo(s):
    """The picture of a board/zone request: the uploaded 'photo', or — with
    camera=<token> and no file — a frame taken with the station's phone now.
    Returns (image, None) or (None, error response)."""
    file = request.files.get("photo")
    if file:
        raw = file.read()
    else:
        cam = request.values.get("camera") or (request.get_json(silent=True) or {}).get("camera")
        if not cam:
            return None, _station_error(
                "bad_photo", "Send the picture in field 'photo', or camera=<token> "
                "to take it with the station's phone", 422)
        try:
            e, _ = _cam_for_key(cam)
            if e.get("station") != s.get("station"):
                raise _CamError("camera_not_found",
                                f"This camera is paired with station {e.get('station')}, "
                                f"the session belongs to {s.get('station')}", 404)
            timeout = request.values.get("timeout", type=float) or CAM_SHOT_DEFAULT
            raw, _ = _camera_frame(cam, max(0.05, min(timeout, CAM_SHOT_MAX)))
        except _CamError as ex:
            return None, ex.response()
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR) if raw else None
    if img is None:
        return None, _station_error("bad_photo", "Field 'photo' must be an image (JPEG or PNG)", 422)
    return img, None


@app.route("/api/v1/station/session", methods=["POST"])
def station_open():
    """Load a recipe: {"recipe": name | "recipe_id": id, "station": name}."""
    err = _station_guard()
    if err:
        return err
    if not MONGO_AVAILABLE:
        return _station_error("unavailable", "MongoDB unavailable", 503)
    body = request.get_json(silent=True) or {}
    station = " ".join(str(body.get("station") or "").split())[:40]
    if not station:
        return _station_error("bad_request", "station (a name for this station) is required", 400)
    q = _group_filter(shared=True)
    if body.get("recipe_id"):
        q["id"] = str(body["recipe_id"])
    elif body.get("recipe"):
        q["name"] = str(body["recipe"])
    else:
        return _station_error("bad_request", "recipe (name) or recipe_id is required", 400)
    found = [d for d in _templates_col.find(q, {"_id": 0}) if d.get("zones")]
    if not found:
        return _station_error("recipe_not_found",
                              "No published recipe with this name for this key", 404)
    if len(found) > 1:
        return _station_error("recipe_ambiguous",
                              "Several recipes have this name: use recipe_id "
                              + ", ".join(d["id"] for d in found), 409)
    meta = found[0]
    grp = getattr(request, "auth_group", "") or ""
    # One session per station name: a station that opens again (its program
    # restarted) replaces its old session, a board in work there is dropped.
    for old, o in list(sessions.items()):
        if o.get("station") == station and (o.get("group") or "") == grp:
            sessions.pop(old, None)
            _save_locks.pop(old, None)
    sid, err = _open_recipe_session(meta["id"], meta)
    if err:
        return _station_error("unavailable", "The recipe's reference image could not be read", 503)
    s = sessions[sid]
    s.update(station=station, operator=station, group=grp, _ttl=STATION_TTL,
             _board=None, _station_key=getattr(request, "auth_user", ""))
    return jsonify({
        "api": STATION_API,
        "session": sid, "station": station,
        "recipe": {"id": meta["id"], "name": meta["name"],
                   "version": s["template_version"], "trial": s["template_trial"]},
        "serial_mask": s.get("barcode_mask", ""),
        "zones": [{"n": i + 1, "label": z.get("label", ""),
                   "box": [round(float(z[k]), 5) for k in ("x", "y", "w", "h")]}
                  for i, z in enumerate(s["zones"])],
        "reference_url": f"{_public_base_url()}/api/v1/station/{sid}/reference.jpg",
        "session_ttl_seconds": STATION_TTL,
    })


@app.route("/api/v1/station/<sid>/reference.jpg")
def station_reference(sid):
    s, err = _station_session(sid)
    if err:
        return err
    return Response(s["ref_path"].read_bytes(), mimetype="image/jpeg")


@app.route("/api/v1/station/<sid>", methods=["GET"])
def station_state(sid):
    """State of the inspection in work. Changes nothing."""
    s, err = _station_session(sid)
    if err:
        return err
    board = s.get("_board")
    rank = {"ok": 0, "warn": 1, "defect": 2}
    seen = [(i.get("defect_info") or {}).get("status") for i in s["checked"].values()]
    seen = [x for x in seen if x in rank]
    return jsonify({
        "api": STATION_API,
        "session": sid, "station": s["station"],
        "state": "board" if board else "idle",
        "serial": board["serial"] if board else None,
        "board_started": board["started"] if board else None,
        "recipe": {"id": s.get("template_id"), "name": s.get("template_name"),
                   "version": s.get("template_version"), "trial": bool(s.get("template_trial"))},
        "zones": [_station_zone_row(s, i) for i in range(len(s["zones"]))] if board else
                 [{"n": i + 1, "label": z.get("label", ""), "status": None}
                  for i, z in enumerate(s["zones"])],
        **(_station_progress(s) if board else
           {"checked": [], "remaining": list(range(1, len(s["zones"]) + 1))}),
        "overall_so_far": max(seen, key=rank.get) if (board and seen) else None,
        "last_result": s.get("_station_last"),
    })


@app.route("/api/v1/station/<sid>/board", methods=["POST"])
def station_board(sid):
    """Start a board: a photo of its code, read here."""
    err = _station_guard()
    if err:
        return err
    s, err = _station_session(sid)
    if err:
        return err
    if s.get("_board"):
        return _station_error(
            "board_open", f"Board {s['_board']['serial']} is not finished: finish or abort it first", 409)
    live = _templates_col.find_one({"id": s["template_id"]}, {"active_version": 1, "version": 1}) \
        if MONGO_AVAILABLE else None
    live_v = (live or {}).get("active_version") or (live or {}).get("version")
    if not live or live_v != s["template_version"]:
        return _station_error(
            "recipe_changed", "Another version of the recipe is on the line now: open the session again", 409)
    img, err = _station_photo(s)
    if err:
        return err
    codes = [c for c in detect_codes(img, quick=False) if c.get("data")]
    image = _station_keep_image(s, sid, _station_frame_image(img))
    if not codes:
        return jsonify({"error": "code_not_found", "image": image,
                        "message": "No readable code in the photo: closer, sharper, less glare"}), 422
    best, wrong = _serial_of_recipe(s, codes)
    if wrong:
        return jsonify({
            "error": "wrong_board", "message": wrong, "image": image,
            "all_codes": [{"type": c["type"], "data": c["data"]} for c in codes]}), 422
    from datetime import datetime, timezone, timedelta
    s["serial"], s["serial_type"] = best["data"], best["type"]
    s["checked"] = {}
    s.pop("_saved_board", None)
    s["_finished"] = False
    s["_board"] = {"serial": best["data"],
                   "started": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S")}
    return jsonify({
        "serial": best["data"], "type": best["type"],
        "all_codes": [{"type": c["type"], "data": c["data"]} for c in codes],
        "previous": _station_previous(s, best["data"]),
        "image": image,
        **_station_progress(s),
    })


@app.route("/api/v1/station/<sid>/zone/<int:n>", methods=["POST"])
def station_zone(sid, n):
    """A photo of zone n: checked now, the verdict is the answer. The photo is
    checked as zone n or not at all; sent again, it replaces the zone."""
    err = _station_guard()
    if err:
        return err
    s, err = _station_session(sid)
    if err:
        return err
    if not s.get("_board"):
        return _station_error("no_board", "No board in work: send the serial photo first", 409)
    if not 1 <= n <= len(s["zones"]):
        return _station_error("zone_not_found", f"The recipe has zones 1..{len(s['zones'])}", 404)
    img, err = _station_photo(s)
    if err:
        return err
    img = _station_fit_size(s, img)
    data, info, err = _station_check(s, sid, n, img, dry=False)
    if err:
        return err
    return jsonify(_station_zone_answer(s, sid, n, img, data, info, dry=False))


@app.route("/api/v1/station/<sid>/zone/<int:n>/try", methods=["POST"])
def station_zone_try(sid, n):
    """Does this frame show zone n as the recipe expects? The same check as
    zone/<n>, and how the frame sits on the zone — but no board is needed and
    nothing is written: for teaching the camera positions."""
    err = _station_guard()
    if err:
        return err
    s, err = _station_session(sid)
    if err:
        return err
    if not 1 <= n <= len(s["zones"]):
        return _station_error("zone_not_found", f"The recipe has zones 1..{len(s['zones'])}", 404)
    img, err = _station_photo(s)
    if err:
        return err
    img = _station_fit_size(s, img)
    data, info, err = _station_check(s, sid, n, img, dry=True)
    if err:
        return err
    return jsonify(_station_zone_answer(s, sid, n, img, data, info, dry=True))


@app.route("/api/v1/station/<sid>/zone/<int:n>/reference.jpg")
def station_zone_reference(sid, n):
    """Zone n cut out of the reference: what the zone picture is compared to."""
    s, err = _station_session(sid)
    if err:
        return err
    if not 1 <= n <= len(s["zones"]):
        return _station_error("zone_not_found", f"The recipe has zones 1..{len(s['zones'])}", 404)
    crop = _crop_zone(s["ref_img"], s["zones"][n - 1])
    if crop.size == 0:
        return _station_error("zone_not_found", "This zone lies outside the reference", 404)
    return Response(_station_jpeg(crop), mimetype="image/jpeg")


@app.route("/api/v1/station/<sid>/image/<int:i>.jpg")
def station_image(sid, i):
    """A picture named in an answer of this session (image, zone_image)."""
    s, err = _station_session(sid)
    if err:
        return err
    hit = (s.get("_st_images") or {}).get(i)
    if not hit or time.time() - hit[1] > STATION_IMAGE_TTL:
        return _station_error(
            "image_gone", "This picture is no longer kept: the session keeps its newest "
            f"{STATION_IMAGES_KEEP} for {int(STATION_IMAGE_TTL // 60)} minutes", 404)
    return Response(hit[0], mimetype="image/jpeg")


@app.route("/api/v1/station/<sid>/finish", methods=["POST"])
def station_finish(sid):
    """The board is done: save it. Sent again, answers with the same record."""
    err = _station_guard()
    if err:
        return err
    s, err = _station_session(sid)
    if err:
        return err
    with _save_lock(sid):
        if not s.get("_board"):
            if s.get("_finished") and s.get("_station_last"):
                return jsonify({**s["_station_last"], "repeated": True})
            return _station_error("no_board", "No board in work: send the serial photo first", 409)
        if not s["checked"]:
            return _station_error(
                "no_zones", "No zone of this board was checked: send zone photos, or abort the board", 409)
        record, rid = _save_inspection_record(s, sid)
        v = _gate_verdict(record)
        out = {"result_id": rid, "serial": record["serial"],
               "overall": record["overall_status"],
               "verdict": v["verdict"], "reason": v["reason"],
               "problem_zones": v["problem_zones"],
               "zones_checked": v["zones_checked"], "zones_total": v["zones_total"],
               "timestamp": record["timestamp"],
               "url": f"{_public_base_url()}/r/{rid}"}
        s["checked"] = {}
        s["_board"] = None
        s["_finished"] = True
        s["_station_last"] = out
        for k in ("serial", "serial_type", "_saved_board"):
            s.pop(k, None)
    return jsonify(out)


@app.route("/api/v1/station/<sid>/abort", methods=["POST"])
def station_abort(sid):
    """Drop the board in work: nothing is saved."""
    err = _station_guard()
    if err:
        return err
    s, err = _station_session(sid)
    if err:
        return err
    with _save_lock(sid):
        dropped = (s.get("_board") or {}).get("serial")
        s["checked"] = {}
        s["_board"] = None
        s["_finished"] = False
        for k in ("serial", "serial_type", "_saved_board"):
            s.pop(k, None)
    return jsonify({"status": "ok", "state": "idle", "aborted": dropped})


_gate_script = None


def _gate_output_text(serial: str):
    """The text the line system would log for this serial right now, made by
    the station script itself (integrations/windows/zi_check.py), so the page
    can never show a different wording. None when the script is not installed
    next to the app."""
    global _gate_script
    if _gate_script is None:
        import importlib.util
        path = BASE_DIR / "integrations" / "windows" / "zi_check.py"
        try:
            spec = importlib.util.spec_from_file_location("zi_check_station", path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _gate_script = mod if hasattr(mod, "render") else False
        except Exception:
            app.logger.warning("Station script not available at %s", path)
            _gate_script = False
    if not _gate_script:
        return None
    try:
        text, _code = _gate_script.render(serial, _gate_answer(serial), {
            "details": True, "history": _gate_script.HISTORY_DEFAULT, "station": False})
        return text
    except Exception:
        app.logger.exception("Could not render the line-system output")
        return None


@app.route("/r/<rid>")
def result_page(rid):
    """Read-only page of one saved result — the link written to the line
    system's log. Needs a normal login (operator / lead / admin)."""
    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_\-]+$', rid):
        return "Invalid result id", 400
    if not MONGO_AVAILABLE:
        return "Database unavailable", 503
    q = {"result_id": rid}
    q.update(_group_filter())
    doc = _results_col.find_one(q, {"_id": 0})
    if not doc:
        return "Result not found", 404
    def img(name):
        return f"/api/results/{rid}/image/{name}" if name else ""

    # Where the zones are on the board: geometry of the recipe version that was used
    vdoc = None
    if doc.get("template_id") and doc.get("recipe_version") is not None:
        vdoc = _version_doc(doc["template_id"], doc["recipe_version"])
    vzones = (vdoc or {}).get("zones") or []
    rw, rh = (vdoc or {}).get("ref_size") or (0, 0)
    board = None
    if vdoc and vdoc.get("ref_image") and rw and rh and len(vzones) == len(doc.get("zones") or []):
        board = {"image": f"/r/{rid}/board.jpg", "w": rw, "h": rh}

    zones = []
    for i, z in enumerate(doc.get("zones") or []):
        status = _zone_effective_status(z)
        box = vzones[i] if board else None
        subs = []
        for sz in z.get("subzones") or []:
            subs.append({
                "label": sz.get("label", ""),
                "status": sz.get("user_decision") or sz.get("status", "unchecked"),
                "calculated": sz.get("status", "unchecked"),
                "decided": bool(sz.get("user_decision")),
                "reference": img(sz.get("image_reference")),
                "extracted": img(sz.get("image_extracted")),
                "defects": img(sz.get("image_defects")),
            })
        zones.append({
            "n": i + 1,
            "label": z.get("label", ""),
            "status": status,
            "calculated": z.get("status", "unchecked"),
            "decided": bool(z.get("user_decision")),
            "verdict": z.get("verdict", ""),
            "checked": bool(z.get("image")),
            "photo": (img(z.get("image")) + ("?mark=1" if z.get("photo_quad") else "")
                      if z.get("image") else ""),
            "reference": img(f"ref_{i}.jpg"),
            "extracted": img(z.get("image_extracted")),
            "defects": img(z.get("image_defects")),
            # the three pictures of a zone are shown in the zone's own proportions
            "ratio": (f"{max(1, round(box['w'] * rw))} / {max(1, round(box['h'] * rh))}"
                      if box else ""),
            "box": ({"x": box["x"] * rw, "y": box["y"] * rh,
                     "w": box["w"] * rw, "h": box["h"] * rh} if box else None),
            "subzones": subs,
        })
    return render_template("result.html", r=doc, zones=zones, board=board,
                           v=_verdict_from_record(doc),
                           gate_text=_gate_output_text((doc.get("serial") or "").strip()))


@app.route("/r/<rid>/board.jpg")
def result_board_image(rid):
    """The reference image of the recipe version a result was inspected with
    (the result page draws the zones over it)."""
    import re as _re
    if not _re.match(r'^[a-zA-Z0-9_\-]+$', rid) or not MONGO_AVAILABLE:
        return jsonify({"error": "not found"}), 404
    q = {"result_id": rid}
    q.update(_group_filter())
    doc = _results_col.find_one(q, {"_id": 0, "template_id": 1, "recipe_version": 1})
    vdoc = (_version_doc(doc["template_id"], doc["recipe_version"])
            if doc and doc.get("template_id") and doc.get("recipe_version") is not None else None)
    data = (r2.download_bytes(recipes_mod.ref_key(doc["template_id"], vdoc["ref_image"]))
            if vdoc and vdoc.get("ref_image") else None)
    ref = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    if ref is None:
        return jsonify({"error": "not found"}), 404
    k = min(1400 / max(ref.shape[:2]), 1.0)
    if k < 1:
        ref = cv2.resize(ref, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", ref, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return send_file(io.BytesIO(buf.tobytes()), mimetype="image/jpeg")


# ─── Internal results API (operators, full scope) ────────────────────────────

@app.route("/api/results")
def list_results():
    """List saved inspection results (most recent first).
    Supports ?limit=N&offset=M for pagination and ?q= for search.
    Search query parts separated by / filter: serial / template / operator."""
    import re as _re
    limit = request.args.get("limit", type=int)
    offset = request.args.get("offset", 0, type=int)
    search = (request.args.get("q") or "").strip()
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503

    mongo_filter = {}
    grp_f = _group_filter()
    if search:
        parts = [p.strip() for p in search.split("/")]
        conditions = []
        # Part 1 -> serial, Part 2 -> template_name, Part 3 -> operator
        field_map = ["serial", "template_name", "operator"]
        for i, part in enumerate(parts):
            if not part or part == "*":
                continue
            # Convert wildcard * to .* while escaping the rest
            segments = part.split("*")
            escaped = ".*".join(_re.escape(s) for s in segments)
            if i < len(field_map):
                conditions.append(
                    {field_map[i]: {"$regex": escaped, "$options": "i"}})
            else:
                # Extra parts -> search zones labels
                conditions.append(
                    {"zones.label": {"$regex": escaped, "$options": "i"}})
        if grp_f:
            conditions.append(grp_f)
        if conditions:
            mongo_filter = {"$and": conditions} if len(
                conditions) > 1 else conditions[0]
    elif grp_f:
        mongo_filter = grp_f

    total = _results_col.count_documents(mongo_filter)
    cursor = _results_col.find(mongo_filter, {"_id": 0}).sort("timestamp", -1)
    if offset:
        cursor = cursor.skip(offset)
    if limit:
        cursor = cursor.limit(limit)
    results = list(cursor)
    return jsonify({"results": results, "total": total})


@app.route("/api/results", methods=["DELETE"])
def clear_results():
    """Delete all saved inspection results (admin only)."""
    if getattr(request, "auth_role", "") != "admin":
        return jsonify({"error": "Admin only"}), 403
    deleted = 0
    if MONGO_AVAILABLE:
        res = _results_col.delete_many({})
        deleted = res.deleted_count
    count = r2.delete_prefix("results/")
    return jsonify({"deleted": deleted or count})


@app.route("/api/results/<rid>/image/<fname>")
def result_image(rid, fname):
    """Serve a saved result image from R2."""
    import re
    if not re.match(r'^[a-zA-Z0-9_\-]+$', rid) or not re.match(r'^[a-zA-Z0-9_\-]+\.jpg$', fname):
        return jsonify({"error": "invalid"}), 400
    if not _result_visible(rid):       # same answer as for a missing image
        return jsonify({"error": "not found"}), 404
    data = r2.download_bytes(f"results/{rid}/{fname}")
    if not data:
        return jsonify({"error": "not found"}), 404
    if request.args.get("mark"):       # the whole photo with the inspected zone outlined
        data = _mark_result_photo(rid, fname, data)
    resp = send_file(io.BytesIO(data), mimetype="image/jpeg")
    return resp


def _mark_result_photo(rid: str, fname: str, data: bytes) -> bytes:
    import re
    m = re.match(r'^zone_(\d+)\.jpg$', fname)
    doc = _results_col.find_one({"result_id": rid}, {"_id": 0, "zones": 1}) if m and MONGO_AVAILABLE else None
    zones = (doc or {}).get("zones") or []
    i = int(m.group(1)) if m else -1
    if not 0 <= i < len(zones) or not zones[i].get("photo_quad"):
        return data                    # saved before zone positions were kept
    z = zones[i]
    return _marked_photo(data, z["photo_quad"], _zone_effective_status(z), z.get("label", ""))


# ─── Recipes (templates collection + recipe_versions + samples) ──────────────
# Operators read the recipe document, whose top-level fields mirror the ACTIVE
# version (see recipes.py). Recipe Studio (lead/admin) edits drafts in
# recipe_versions and collects samples; publishing makes a draft active.

def _r2_tpl_prefix(tid: str) -> str:
    return f"templates/{tid}/"


def _recipe_or_404(tid: str):
    q = {"id": tid}
    q.update(_group_filter())
    doc = _templates_col.find_one(q, {"_id": 0})
    if doc:
        recipes_mod.migrate_template(doc, _versions_col)
    return doc


def _studio_guard():
    """Common checks for Recipe Studio routes: lead/admin + MongoDB."""
    err = _require_lead_or_admin()
    if err:
        return err
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503
    return None


@app.route("/api/templates", methods=["GET"])
def list_templates():
    """Recipes available for inspection: those with an active version.
    A recipe without a group is shared: every group may inspect with it
    (editing it in Studio stays with admins)."""
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503
    q = _group_filter(shared=True)
    docs = _templates_col.find(q, {"_id": 0, "id": 1, "name": 1, "zones": 1,
                                   "created": 1, "barcode_mask": 1, "version": 1,
                                   "group": 1, "active_version": 1,
                                   "versions": 1, "trial": 1})
    templates = []
    for d in docs:
        if not d.get("zones"):
            continue  # recipe created in Studio, never published
        templates.append({
            "id": d["id"],
            "name": d["name"],
            "zone_count": len(d.get("zones", [])),
            "created": d.get("created", ""),
            "barcode_mask": d.get("barcode_mask", ""),
            "version": d.get("active_version") or d.get("version", 1),
            "trial": bool(d.get("trial")),
            "group": d.get("group", ""),
        })
    templates.sort(key=lambda t: t.get("created", ""))
    return jsonify({"templates": templates})


def _open_recipe_session(tid, meta):
    """A session that inspects with the published version of a recipe.
    Returns (sid, None) or (None, error response)."""
    ref_bytes = r2.download_bytes(recipes_mod.ref_key(tid, meta["ref_image"]))
    if not ref_bytes:
        return None, (jsonify({"error": "Failed to open template reference"}), 500)

    ref_img = cv2.imdecode(np.frombuffer(
        ref_bytes, np.uint8), cv2.IMREAD_COLOR)
    if ref_img is None:
        return None, (jsonify({"error": "Failed to decode reference"}), 500)

    zones = meta["zones"]
    if meta.get("anchors") and not any(z.get("anchors") for z in zones):
        zones[0]["anchors"] = meta["anchors"][:2]

    # Save ref image to temp file for session (needed by other code paths)
    tmp_ref = UPLOAD_DIR / f"{tid}_ref.jpg"
    tmp_ref.write_bytes(ref_bytes)

    version = meta.get("active_version") or meta.get("version", 1)
    sid = uuid.uuid4().hex[:12]
    sessions[sid] = {
        "ref_path": tmp_ref,
        "ref_img": ref_img,
        "zones": zones,
        "checked": {},
        "template_id": tid,
        "template_name": meta["name"],
        "template_version": version,
        "template_trial": bool(meta.get("trial")),
        "group": getattr(request, "auth_group", "") or "",
        "barcode_mask": meta.get("barcode_mask", ""),
        # Calibrated recipes inspect with their model of normal variation
        "calibration": meta.get("calibration"),
        # Strictness comes from the recipe (None → config defaults)
        "zone_sensitivity": meta.get("zone_sensitivity"),
        "subzone_sensitivity": meta.get("subzone_sensitivity"),
        "operator": _check_auth() or "",
        "_created": time.time(),
        "_last_active": time.time(),
    }
    _precompute_anchor_crops(sid, ref_img, zones)
    return sid, None


@app.route("/api/templates/<tid>", methods=["GET"])
def load_template(tid):
    """Загрузить активную версию рецепта → создать сессию с готовыми зонами."""
    if not MONGO_AVAILABLE:
        return jsonify({"error": "MongoDB unavailable"}), 503
    q = {"id": tid}
    q.update(_group_filter(shared=True))
    meta = _templates_col.find_one(q, {"_id": 0})
    if not meta or not meta.get("zones"):
        return jsonify({"error": "Template not found"}), 404

    sid, err = _open_recipe_session(tid, meta)
    if err:
        return err
    s_new = sessions[sid]
    ref_img, zones, version = s_new["ref_img"], s_new["zones"], s_new["template_version"]
    ref_bytes = s_new["ref_path"].read_bytes()

    zone_previews = []
    for z in zones:
        crop = _crop_zone(ref_img, z)
        zone_previews.append(_img_to_b64(crop))

    h, w = ref_img.shape[:2]
    ref_b64 = base64.b64encode(ref_bytes).decode()
    return jsonify({
        "session_id": sid,
        "template_name": meta["name"],
        "barcode_mask": meta.get("barcode_mask", ""),
        "version": version,
        "trial": bool(meta.get("trial")),
        "operator_notes": meta.get("operator_notes", ""),
        "image_b64": ref_b64,
        "width": w,
        "height": h,
        "zones": zones,
        "previews": zone_previews,
    })


@app.route("/api/templates/<tid>", methods=["DELETE"])
def delete_template(tid):
    """Delete a recipe with all versions, samples and images (lead/admin)."""
    err = _studio_guard()
    if err:
        return err
    q = {"id": tid}
    q.update(_group_filter())
    res = _templates_col.delete_one(q)
    if res.deleted_count == 0:
        return jsonify({"error": "Template not found"}), 404
    _versions_col.delete_many({"recipe_id": tid})
    _samples_col.delete_many({"recipe_id": tid})
    r2.delete_prefix(_r2_tpl_prefix(tid))
    r2.delete_prefix(f"samples/{tid}/")
    return jsonify({"status": "ok"})


# ─── Recipe Studio API ───────────────────────────────────────────────────────

_studio_refs: dict[tuple, tuple] = {}   # (tid, ref_image) → (img, sift)
_studio_ref_lock = threading.Lock()


def _reference(tid: str, ref_image: str):
    """Decoded reference image (+ SIFT when the NN engine is available),
    cached: alignment of every sample needs it."""
    key = (tid, ref_image)
    with _studio_ref_lock:
        hit = _studio_refs.get(key)
    if hit:
        return hit
    data = r2.download_bytes(recipes_mod.ref_key(tid, ref_image))
    if not data:
        return None, None
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    sift = reference_sift(img) if NN_AVAILABLE and img is not None else None
    with _studio_ref_lock:
        if len(_studio_refs) > 16:
            _studio_refs.clear()
        _studio_refs[key] = (img, sift)
    return img, sift


def _version_doc(tid: str, version: int):
    return _versions_col.find_one({"recipe_id": tid, "version": version},
                                  {"_id": 0})


def _draft_of(tid: str):
    return _versions_col.find_one({"recipe_id": tid,
                                   "status": recipes_mod.STATUS_DRAFT},
                                  {"_id": 0})


def _derived_samples(tid: str, version: dict, kind: str | None = None):
    q = {"recipe_id": tid}
    if kind:
        q["kind"] = kind
    docs = _samples_col.find(q, {"_id": 0}).sort("uploaded_at", 1)
    return [recipes_mod.derive_sample(d, version) for d in docs]


def _calib_state(draft: dict, samples: list) -> dict:
    cal = draft.get("calibration")
    if not cal:
        return {"present": False, "fresh": False}
    return {"present": True,
            "fresh": cal.get("fingerprint") == calibration_mod.fingerprint(draft, samples),
            "missed": cal.get("missed", 0), "missed_detail": cal.get("missed_detail", []),
            "view_outliers": len({sp["sample_id"] for z in cal.get("zones", [])
                                  for sp in z.get("suspects", []) if (sp.get("view_dev") or 0)
                                  > calibration_mod.VIEW_DEVIATION_MAX}),
            "skipped": cal.get("skipped", []),
            "margin": cal.get("margin"), "created_at": cal.get("created_at")}


def _draft_state(tid: str, draft: dict) -> dict:
    samples = _derived_samples(tid, draft)
    summary = recipes_mod.sample_summary(draft, samples)
    cstate = _calib_state(draft, samples) if NN_AVAILABLE else None
    return {"summary": summary, "calibration_state": cstate,
            "check": recipes_mod.publish_check(draft, summary, cstate)}


@app.route("/studio")
def studio_page():
    if getattr(request, "auth_role", "") not in ("admin", "lead"):
        return redirect("/")
    return render_template("studio.html",
                           auth_user=getattr(request, "auth_user", ""),
                           auth_role=getattr(request, "auth_role", ""),
                           auth_group=getattr(request, "auth_group", "") or "")


@app.route("/api/recipes", methods=["GET"])
def studio_list_recipes():
    err = _studio_guard()
    if err:
        return err
    out = []
    # Full documents: migration needs the embedded `versions` history
    for doc in _templates_col.find(_group_filter(), {"_id": 0}):
        recipes_mod.migrate_template(doc, _versions_col)
        draft = _draft_of(doc["id"])
        counts = {"good": 0, "defect": 0}
        for row in _samples_col.aggregate([
                {"$match": {"recipe_id": doc["id"], "excluded": {"$ne": True}}},
                {"$group": {"_id": "$kind", "n": {"$sum": 1}}}]):
            counts[row["_id"]] = row["n"]
        out.append({
            "id": doc["id"], "name": doc.get("name", ""),
            "group": doc.get("group", ""),
            "barcode_mask": doc.get("barcode_mask", ""),
            "active_version": doc.get("active_version") if doc.get("zones") else None,
            "draft_version": draft["version"] if draft else None,
            "zone_count": len((draft or doc).get("zones", [])),
            "samples": counts,
            "updated": doc.get("updated") or doc.get("created", ""),
        })
    out.sort(key=lambda r: r["name"].lower())
    return jsonify({"recipes": out})


@app.route("/api/recipes", methods=["POST"])
def studio_create_recipe():
    """New recipe: header document + draft v1 (nothing visible to operators)."""
    err = _studio_guard()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Recipe name is required"}), 400
    role = getattr(request, "auth_role", "")
    group = ((data.get("group") or "").strip() if role == "admin"
             else (getattr(request, "auth_group", "") or ""))
    tid = uuid.uuid4().hex[:10]
    user = getattr(request, "auth_user", "")
    _templates_col.insert_one({
        "id": tid, "name": name, "group": group,
        "barcode_mask": (data.get("barcode_mask") or "").strip(),
        "created": recipes_mod.now_iso(), "created_by": user,
        "active_version": None, "version": None, "zones": [],
    })
    draft = recipes_mod.new_draft(tid, 1, {
        "name": name, "barcode_mask": (data.get("barcode_mask") or "").strip(),
        "shooting_plan": data.get("shooting_plan") or "zones",
        "operator_notes": data.get("operator_notes") or "",
    }, user)
    draft["parent"] = None
    _versions_col.insert_one(draft)
    return jsonify({"status": "ok", "recipe_id": tid, "version": 1})


@app.route("/api/recipes/<tid>", methods=["GET"])
def studio_get_recipe(tid):
    err = _studio_guard()
    if err:
        return err
    doc = _recipe_or_404(tid)
    if not doc:
        return jsonify({"error": "Recipe not found"}), 404
    versions = list(_versions_col.find(
        {"recipe_id": tid},
        {"_id": 0, "version": 1, "status": 1, "created_at": 1, "created_by": 1,
         "published_at": 1, "published_by": 1, "migrated": 1,
         "published_forced": 1, "published_accepted": 1, "published_trial": 1,
         "ref_shared_legacy": 1}).sort("version", -1))
    draft = _draft_of(tid)
    return jsonify({
        "id": tid, "name": doc.get("name", ""), "group": doc.get("group", ""),
        "barcode_mask": doc.get("barcode_mask", ""),
        "active_version": doc.get("active_version") if doc.get("zones") else None,
        "draft_version": draft["version"] if draft else None,
        "versions": versions,
    })


def _live_version(tid: str):
    return _versions_col.find_one({"recipe_id": tid, "status": recipes_mod.STATUS_ACTIVE}, {"_id": 0})


@app.route("/api/recipes/<tid>/live", methods=["GET"])
def studio_live_summary(tid):
    """What is on the line now: zones, what calibration knows about each,
    and how boards inspected with this version came out."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    ver = _live_version(tid)
    if not ver:
        return jsonify({"error": "Nothing is published"}), 404
    cal = {z["zone"]: z for z in (ver.get("calibration") or {}).get("zones", [])}
    zones = []
    for i, z in enumerate(ver.get("zones", [])):
        c = cal.get(i)
        zones.append({
            "label": z.get("label", f"Zone {i + 1}"),
            "x": z["x"], "y": z["y"], "w": z["w"], "h": z["h"],
            "subzones": [{"label": sz.get("label", f"S{j + 1}"), "critical": bool(sz.get("critical"))}
                         for j, sz in enumerate(z.get("subzones") or [])],
            "calibrated": bool(c),
            "n_good": c["n_good"] if c else 0,
            "n_defects": len(c["defects"]) if c else 0,
            "caught": c.get("caught", 0) if c else 0,
            "t_ok": c.get("t_ok") if c else None,
            "presence": calibration_mod.presence_on(c.get("presence")) if c and c.get("presence") else None,
        })
    line = {"total": 0, "ok": 0, "warn": 0, "defect": 0, "last": None}
    for row in _results_col.aggregate([
            {"$match": {"template_id": tid, "recipe_version": ver["version"]}},
            {"$group": {"_id": "$overall_status", "n": {"$sum": 1}, "last": {"$max": "$timestamp"}}}]):
        if row["_id"] in ("ok", "warn", "defect"):
            line[row["_id"]] = row["n"]
        line["total"] += row["n"]
        line["last"] = max(line["last"] or "", row.get("last") or "") or None
    return jsonify({
        "version": ver["version"], "published_at": ver.get("published_at"),
        "published_by": ver.get("published_by"), "trial": bool(ver.get("published_trial")),
        "has_reference": bool(ver.get("ref_image")), "ref_size": ver.get("ref_size"),
        "zones": zones, "line": line,
    })


@app.route("/api/recipes/<tid>/live/ref.jpg")
def studio_live_reference(tid):
    err = _studio_guard()
    if err:
        return err
    ver = _live_version(tid) if _recipe_or_404(tid) else None
    data = (r2.download_bytes(recipes_mod.ref_key(tid, ver["ref_image"]))
            if ver and ver.get("ref_image") else None)
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
    if img is None:
        return jsonify({"error": "not found"}), 404
    scale = 1400 / max(img.shape[:2])
    if scale < 1:
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1]
    resp = send_file(io.BytesIO(buf.tobytes()), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=300"
    return resp


@app.route("/api/recipes/<tid>/draft", methods=["POST"])
def studio_open_draft(tid):
    """Open a draft: copy of the active version (or of `from_version`)."""
    err = _studio_guard()
    if err:
        return err
    doc = _recipe_or_404(tid)
    if not doc:
        return jsonify({"error": "Recipe not found"}), 404
    existing = _draft_of(tid)
    if existing:
        return jsonify({"status": "ok", "version": existing["version"],
                        "existing": True})
    data = request.get_json(silent=True) or {}
    src_v = data.get("from_version") or doc.get("active_version")
    base = _version_doc(tid, src_v) if src_v else None
    if base is None:
        return jsonify({"error": "Nothing to copy: recipe has no published version"}), 400
    last = _versions_col.find_one({"recipe_id": tid}, sort=[("version", -1)])
    new_v = last["version"] + 1
    draft = recipes_mod.new_draft(tid, new_v, base,
                                  getattr(request, "auth_user", ""))
    if not draft.get("ref_size") and draft.get("ref_image"):
        img, _ = _reference(tid, draft["ref_image"])
        if img is not None:
            draft["ref_size"] = [img.shape[1], img.shape[0]]
            if not draft.get("ref_quality"):
                draft["ref_quality"] = recipes_mod.photo_quality(img)
    _versions_col.insert_one(draft)
    return jsonify({"status": "ok", "version": new_v, "existing": False})


@app.route("/api/recipes/<tid>/draft", methods=["GET"])
def studio_get_draft(tid):
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    out = dict(draft)
    out["image_b64"] = None
    if draft.get("ref_image"):
        data = r2.download_bytes(recipes_mod.ref_key(tid, draft["ref_image"]))
        if data:
            out["image_b64"] = base64.b64encode(data).decode()
    out.update(_draft_state(tid, draft))
    return jsonify(out)


@app.route("/api/recipes/<tid>/draft/state", methods=["GET"])
def studio_draft_state(tid):
    """Sample summary + publish check only (cheap; polled while capturing)."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    return jsonify(_draft_state(tid, draft))


_DRAFT_FIELDS = ("name", "barcode_mask", "zones", "shooting_plan",
                 "operator_notes", "zone_sensitivity", "subzone_sensitivity")


@app.route("/api/recipes/<tid>/draft", methods=["PUT"])
def studio_update_draft(tid):
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    data = request.get_json(silent=True) or {}
    upd = {}
    for k in _DRAFT_FIELDS:
        if k not in data:
            continue
        v = data[k]
        if k in ("zone_sensitivity", "subzone_sensitivity") and v is not None:
            try:
                v = max(0.0, min(2.0, float(v)))
            except (TypeError, ValueError):
                return jsonify({"error": f"{k} must be a number 0..2"}), 400
        if k == "shooting_plan" and v not in ("zones", "board"):
            return jsonify({"error": "shooting_plan must be 'zones' or 'board'"}), 400
        if k == "zones":
            zerr = _validate_zones(v)
            if zerr:
                return jsonify({"error": zerr}), 400
        if k in ("name", "barcode_mask", "operator_notes") and isinstance(v, str):
            v = v.strip()
        upd[k] = v
    if "name" in upd and not upd["name"]:
        return jsonify({"error": "Recipe name is required"}), 400
    if upd:
        upd["updated_at"] = recipes_mod.now_iso()
        _versions_col.update_one({"recipe_id": tid, "version": draft["version"]},
                                 {"$set": upd})
    draft.update(upd)
    return jsonify({"status": "ok", **_draft_state(tid, draft)})


def _validate_zones(zones) -> str | None:
    if not isinstance(zones, list):
        return "zones must be a list"
    for i, z in enumerate(zones):
        for k in ("x", "y", "w", "h"):
            if not isinstance(z.get(k), (int, float)):
                return f"Zone {i + 1}: missing '{k}'"
        if z["w"] <= 0 or z["h"] <= 0:
            return f"Zone {i + 1}: empty rectangle"
        for j, sz in enumerate(z.get("subzones") or []):
            for k in ("x", "y", "w", "h"):
                if not isinstance(sz.get(k), (int, float)):
                    return f"Zone {i + 1}, subzone {j + 1}: missing '{k}'"
    return None


@app.route("/api/recipes/<tid>/draft", methods=["DELETE"])
def studio_discard_draft(tid):
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    doc = _templates_col.find_one({"id": tid}, {"_id": 0, "zones": 1})
    if not doc.get("zones"):
        return jsonify({"error": "This is the only version of a new recipe; delete the recipe instead"}), 400
    _versions_col.delete_one({"recipe_id": tid, "version": draft["version"]})
    r2.delete_prefix(f"{_r2_tpl_prefix(tid)}v{draft['version']}/")
    return jsonify({"status": "ok"})


@app.route("/api/recipes/<tid>/draft/reference", methods=["POST"])
def studio_upload_reference(tid):
    """Reference image for the draft, with a quality check. Accepts one
    image (`image`) or a blended image from the auto-blend tool."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    f = request.files.get("image")
    if not f or not _allowed(f.filename):
        return jsonify({"error": "Upload a JPG/PNG image"}), 400
    data = f.read()
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return jsonify({"error": "Failed to read image"}), 400
    quality = recipes_mod.photo_quality(img)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    ref_image = f"v{draft['version']}/ref.jpg"
    r2.upload_bytes(recipes_mod.ref_key(tid, ref_image), buf.tobytes(), "image/jpeg")
    with _studio_ref_lock:
        _studio_refs.pop((tid, ref_image), None)
    upd = {"ref_image": ref_image, "ref_size": [img.shape[1], img.shape[0]],
           "ref_quality": quality, "ref_shared_legacy": False,
           "updated_at": recipes_mod.now_iso()}
    _versions_col.update_one({"recipe_id": tid, "version": draft["version"]},
                             {"$set": upd})
    draft.update(upd)
    return jsonify({"status": "ok", "quality": quality,
                    "width": img.shape[1], "height": img.shape[0],
                    "image_b64": base64.b64encode(buf.tobytes()).decode(),
                    **_draft_state(tid, draft)})


@app.route("/api/recipes/<tid>/publish", methods=["POST"])
def studio_publish(tid):
    """Make the draft the active version. Blocked while publish_check has
    blockers; an admin may override with {"force": true}. Defect samples the
    calibration does not catch (check.needs_ack) must be accepted with
    {"accept_missed": true, "reason": "..."}; the reason is kept on the version."""
    err = _studio_guard()
    if err:
        return err
    doc = _recipe_or_404(tid)
    if not doc:
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    state = _draft_state(tid, draft)
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force")) and getattr(request, "auth_role", "") == "admin"
    check = state["check"]
    trial = None
    if not check["ok"]:
        trial_reason = str(body.get("trial_reason") or "").strip()
        if body.get("trial") and check.get("trial_ok"):
            # Only samples are missing: a lead may put it on the line as a trial
            if len(trial_reason) < 5:
                return jsonify({"error": "Give a reason to publish a trial version",
                                **state}), 409
            trial = {"reason": trial_reason[:500], "unmet": check["shortfalls"]}
        elif not force:
            return jsonify({"error": "Recipe is not ready to publish",
                            **state}), 409
    accepted = None
    if state["check"].get("needs_ack"):
        reason = str(body.get("reason") or "").strip()
        if not body.get("accept_missed") or len(reason) < 5:
            return jsonify({"error": "Some defect samples are not caught: accept this and give a reason to publish",
                            **state}), 409
        accepted = {"missed": state["check"]["needs_ack"], "reason": reason[:500]}
    _activate(tid, draft, forced=not check["ok"] and trial is None,
              accepted=accepted, trial=trial)
    return jsonify({"status": "ok", "version": draft["version"],
                    "trial": trial is not None})


def _activate(tid: str, version: dict, forced: bool = False,
              accepted: dict | None = None, trial: dict | None = None):
    """trial = {"reason", "unmet"}: on the line with fewer samples than required."""
    user = getattr(request, "auth_user", "")
    _versions_col.update_many({"recipe_id": tid,
                               "status": recipes_mod.STATUS_ACTIVE},
                              {"$set": {"status": recipes_mod.STATUS_ARCHIVED}})
    _versions_col.update_one(
        {"recipe_id": tid, "version": version["version"]},
        {"$set": {"status": recipes_mod.STATUS_ACTIVE,
                  "published_at": recipes_mod.now_iso(),
                  "published_by": user, "published_forced": forced,
                  "published_accepted": accepted, "published_trial": trial}})
    upd = recipes_mod.mirror_update(version)
    upd["trial"] = trial is not None       # shown to operators, kept with results
    _templates_col.update_one({"id": tid}, {"$set": upd})


@app.route("/api/recipes/<tid>/rollback/<int:ver>", methods=["POST"])
def studio_rollback(tid, ver):
    """Put an archived version back on the line."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    v = _version_doc(tid, ver)
    if not v or v["status"] != recipes_mod.STATUS_ARCHIVED:
        return jsonify({"error": f"v{ver} is not an archived version"}), 404
    # It goes back on the line as it was published: trial stays trial.
    _activate(tid, v, forced=bool(v.get("published_forced")),
              accepted=v.get("published_accepted"), trial=v.get("published_trial"))
    return jsonify({"status": "ok", "version": ver})


# ─── Calibration ─────────────────────────────────────────────────────────────

_calib_jobs: dict[str, dict] = {}     # recipe id → {state, message, ...}
_calib_jobs_lock = threading.Lock()


def _run_calibration(tid: str, user: str):
    job = _calib_jobs[tid]
    try:
        draft = _draft_of(tid)
        samples = _derived_samples(tid, draft)

        def load_photo(sm):
            data = r2.download_bytes(sm["photo_key"])
            return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

        def progress(msg, frac=None):
            job["message"] = msg
            if frac is not None:
                job["progress"] = round(frac * 0.95, 3)     # the rest is saving

        old = draft.get("calibration") or {}
        cal, blobs = calibration_mod.calibrate(
            draft, samples, load_photo, progress,
            margin=old.get("margin") or calibration_mod.MARGIN_DEFAULT,
            # limits chosen per zone survive recalibration (same zone index)
            zone_margins={z["zone"]: z["margin"] for z in old.get("zones", []) if z.get("margin")},
            # the lead's choice for the known-defect check survives a recalibration
            # (a check that was working before the switch existed counts as on)
            known_defects={z["zone"]: calibration_mod.presence_on(z["presence"])
                           for z in old.get("zones", [])
                           if z.get("presence") and ("enabled" in z["presence"] or z["presence"].get("active"))})
        job.update(message="Saving the model", progress=0.95)
        for z in cal["zones"]:
            key = f"{_r2_tpl_prefix(tid)}v{draft['version']}/calib/zone_{z['zone']}.npz"
            r2.upload_bytes(key, blobs[z["zone"]], "application/octet-stream")
            z["bank_key"] = key
        cal["fingerprint"] = calibration_mod.fingerprint(draft, samples)
        cal["created_at"] = recipes_mod.now_iso()
        cal["created_by"] = user
        _versions_col.update_one({"recipe_id": tid, "version": draft["version"]},
                                 {"$set": {"calibration": cal}})
        job.update(state="done", message="Calibration finished", progress=1.0, finished=time.time())
    except Exception as e:  # report to the UI, keep the service alive
        app.logger.exception("Calibration failed for %s", tid)
        job.update(state="error", message=f"Calibration failed: {e}", finished=time.time())


@app.route("/api/recipes/<tid>/calibrate", methods=["POST"])
def studio_calibrate(tid):
    """Start calibration of the draft in the background."""
    err = _studio_guard()
    if err:
        return err
    if not NN_AVAILABLE:
        return jsonify({"error": "Neural engine unavailable"}), 503
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    if not draft.get("ref_image") or not draft.get("zones"):
        return jsonify({"error": "Add a reference and zones first"}), 400
    with _calib_jobs_lock:
        job = _calib_jobs.get(tid)
        if job and job["state"] == "running":
            return jsonify({"status": "running", "job": job}), 202
        _calib_jobs[tid] = job = {"state": "running", "message": "Starting",
                                  "progress": 0.0, "started": time.time()}
    threading.Thread(target=_run_calibration,
                     args=(tid, getattr(request, "auth_user", "")),
                     daemon=True, name=f"calib-{tid}").start()
    return jsonify({"status": "started", "job": job}), 202


@app.route("/api/recipes/<tid>/calibrate", methods=["GET"])
def studio_calibration_status(tid):
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    job = _calib_jobs.get(tid)
    if job:   # server-side elapsed time, so client clock skew doesn't matter
        job = dict(job, elapsed=round((job.get("finished") or time.time()) - job["started"], 1))
    if request.args.get("job"):      # progress polling: job only, no report
        return jsonify({"job": job})
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    state = _draft_state(tid, draft)
    return jsonify({"job": job, "calibration": draft.get("calibration"),
                    "margin_range": calibration_mod.MARGIN_RANGE,
                    "defect_band": calibration_mod.DEFECT_BAND, **state})


@app.route("/api/recipes/<tid>/draft/calibration", methods=["PUT"])
def studio_set_strictness(tid):
    """Change the OK limits of an existing calibration:
    {"zones": {"<zone index>": OK limit}} per zone, or {"margin": m} for all;
    {"known_defects": {"<zone index>": bool}} switches that check per zone."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft or not draft.get("calibration"):
        return jsonify({"error": "Calibrate first"}), 404
    body = request.get_json(silent=True) or {}
    cal = draft["calibration"]
    try:
        if "zones" in body or "known_defects" in body:
            worst = {z["zone"]: max(z["good_scores"]) for z in cal["zones"] if z["good_scores"]}
            zone_margins = {int(k): float(v) / worst[int(k)] for k, v in (body.get("zones") or {}).items()
                            if int(k) in worst and worst[int(k)] > 0}
            cal = calibration_mod.apply_margin(
                cal, zone_margins=zone_margins,
                known_defects={int(k): bool(v) for k, v in (body.get("known_defects") or {}).items()})
        else:
            cal = calibration_mod.apply_margin(cal, float(body.get("margin")))
    except (TypeError, ValueError, AttributeError):
        return jsonify({"error": "OK limits must be numbers"}), 400
    _versions_col.update_one({"recipe_id": tid, "version": draft["version"]},
                             {"$set": {"calibration": cal}})
    draft["calibration"] = cal
    return jsonify({"status": "ok", "calibration": cal, **_draft_state(tid, draft)})


# ─── Samples ─────────────────────────────────────────────────────────────────

def _align_sample(tid: str, version: dict, img) -> dict:
    """Homography of a sample photo onto the version's reference."""
    if not version.get("ref_image"):
        return {"ref_image": None, "H": None, "reason": "no reference yet"}
    ref, sift = _reference(tid, version["ref_image"])
    if ref is None:
        return {"ref_image": version["ref_image"], "H": None,
                "reason": "reference missing"}
    if not NN_AVAILABLE:
        return {"ref_image": version["ref_image"], "H": None,
                "reason": "alignment engine unavailable"}
    M, info = estimate_homography(ref, img, ref_sift=sift)
    return {"ref_image": version["ref_image"],
            "H": M.tolist() if M is not None else None, **info}


def _store_sample(tid: str, version: dict, data: bytes, kind: str,
                  device: str, board: str, source: str, extra: dict | None = None) -> dict:
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Failed to read image")
    sid = uuid.uuid4().hex[:12]
    key = f"samples/{tid}/{sid}.jpg"
    r2.upload_bytes(key, data, "image/jpeg")
    doc = {
        "id": sid, "recipe_id": tid, "kind": kind, "photo_key": key,
        "width": img.shape[1], "height": img.shape[0],
        "device": (device or "").strip()[:60] or None,
        "board": (board or "").strip()[:30] or None,
        "source": source,
        "uploaded_by": getattr(request, "auth_user", "") or source,
        "uploaded_at": recipes_mod.now_iso(),
        "quality": recipes_mod.photo_quality(img),
        "align": _align_sample(tid, version, img),
        "defects": [], "excluded": False,
    }
    doc.update(extra or {})
    _samples_col.insert_one(dict(doc))
    return recipes_mod.derive_sample(doc, version)


def _sample_kind(value) -> str | None:
    return value if value in ("good", "defect") else None


@app.route("/api/recipes/<tid>/samples", methods=["POST"])
def studio_add_samples(tid):
    """Upload one or more sample photos (field `photo`, repeatable)."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "Open a draft first"}), 404
    kind = _sample_kind(request.form.get("kind"))
    if not kind:
        return jsonify({"error": "kind must be 'good' or 'defect'"}), 400
    files = request.files.getlist("photo")
    if not files:
        return jsonify({"error": "No photos"}), 400
    added = []
    for f in files:
        if not _allowed(f.filename or "x.jpg"):
            continue
        try:
            added.append(_store_sample(tid, draft, f.read(), kind,
                                       request.form.get("device", ""),
                                       request.form.get("board", ""),
                                       "upload"))
        except ValueError as e:
            added.append({"error": str(e), "filename": f.filename})
    return jsonify({"samples": added, **_draft_state(tid, draft)})


@app.route("/api/recipes/<tid>/samples", methods=["GET"])
def studio_list_samples(tid):
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    version = draft or _version_doc(tid, _templates_col.find_one(
        {"id": tid}, {"active_version": 1}).get("active_version"))
    if not version:
        return jsonify({"samples": []})
    kind = _sample_kind(request.args.get("kind"))
    return jsonify({"samples": _derived_samples(tid, version, kind)})


# ─── Samples from the line ───────────────────────────────────────────────────
# Zone photos of saved inspections where the zone ended up OK — calculated so,
# or accepted by the operator — can be added to the draft as good samples.
# This is how a recipe published with few samples learns what normal looks
# like on the line. A lead adds them: a wrongly accepted defect would
# otherwise be learned as normal.

LINE_SAMPLES_MAX = 60       # per request: each photo is aligned on arrival


def _line_kind(value) -> str:
    return "defect" if value == "defect" else "good"


def _line_cleared_key(kind: str) -> str:
    # each list has its own "Clear the list" mark
    return "line_cleared_until" if kind == "good" else "line_cleared_until_defect"


def _line_candidates(tid: str, draft: dict, kind: str = "good") -> list[dict]:
    """Zone photos of saved inspections that can become samples.
    good: the zone ended up OK. defect: any inspected zone — the photo to add
    is often the one the recipe judged OK although the board had a defect."""
    zones = draft.get("zones") or []
    taken = {(s["line"]["result_id"], s["line"]["zone"])
             for s in _samples_col.find({"recipe_id": tid, "line": {"$exists": True}},
                                        {"_id": 0, "line": 1})}
    versions = {}                  # version number → its zones, as inspected
    out = []
    for r in _results_col.find({"template_id": tid}, {"_id": 0}).sort("timestamp", -1):
        ver = r.get("recipe_version")
        if ver not in versions:
            vdoc = _version_doc(tid, ver) if ver is not None else None
            versions[ver] = (vdoc or {}).get("zones") or []
        vzones = versions[ver]
        for i, z in enumerate(r.get("zones") or []):
            effective = _zone_effective_status(z)
            if (z.get("image") != f"zone_{i}.jpg" or i >= len(vzones)
                    or effective not in (("ok",) if kind == "good" else ("ok", "warn", "defect"))):
                continue
            box = {k: vzones[i][k] for k in ("x", "y", "w", "h")}
            # the zone of the draft this photo would count for, if it still exists
            match = next((j for j, dz in enumerate(zones)
                          if recipes_mod.box_iou(dz, box) >= recipes_mod.ONLY_ZONE_MIN_IOU), None)
            calculated = z.get("status", "unchecked")
            sub_decided = any(sz.get("user_decision") for sz in z.get("subzones") or [])
            out.append({
                "result_id": r["result_id"], "zone": i, "box": box,
                "zone_label": zones[match]["label"] if match is not None else z.get("label", ""),
                "draft_zone": match,
                "serial": r.get("serial", ""), "operator": r.get("operator", ""),
                "timestamp": r.get("timestamp", ""), "recipe_version": ver,
                "calculated": calculated, "effective": effective,
                "accepted_by_operator": effective == "ok" and (
                    bool(z.get("user_decision")) or (sub_decided and calculated != "ok")),
                # the operator said "not OK" (whatever was calculated)
                "marked_defect": effective != "ok" and (
                    z.get("user_decision") in ("warn", "defect")
                    or any(sz.get("user_decision") in ("warn", "defect") for sz in z.get("subzones") or [])),
                "image": (f"/api/recipes/{tid}/line_samples/image?result_id={r['result_id']}&zone={i}"
                          + ("&mark=1" if z.get("photo_quad") else "")),
                "image_file": z["image"],
                "added": (r["result_id"], i) in taken,
            })
    return out


@app.route("/api/recipes/<tid>/line_samples", methods=["GET"])
def studio_line_candidates(tid):
    """Zone photos from saved inspections that can become good samples, or
    with ?kind=defect defect samples.
    Each has `new` (inspected with the version that is live now) and `cleared`
    (hidden by "Clear the list" — kept, only not offered by default)."""
    err = _studio_guard()
    if err:
        return err
    doc = _recipe_or_404(tid)
    if not doc:
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    return jsonify(_line_state(tid, doc, draft, _line_kind(request.args.get("kind"))))


def _line_state(tid: str, doc: dict, draft: dict, kind: str = "good") -> dict:
    cleared_until = doc.get(_line_cleared_key(kind)) or ""
    live = doc.get("active_version")
    cands = [c for c in _line_candidates(tid, draft, kind) if c["draft_zone"] is not None]
    for c in cands:
        c.pop("box"), c.pop("image_file")
        c["new"] = live is not None and c["recipe_version"] == live
        c["cleared"] = bool(cleared_until) and c["timestamp"] <= cleared_until
    offered = [c for c in cands if not c["added"] and not c["cleared"]]
    return {"candidates": cands, "kind": kind,
            # "new" keeps its old meaning for older pages: how many can be added
            "new": len(offered),
            "offered": len(offered),
            "cleared": sum(1 for c in cands if c["cleared"] and not c["added"]),
            "live_version": live,
            "cleared_until": cleared_until,
            "max_per_request": LINE_SAMPLES_MAX}


@app.route("/api/recipes/<tid>/line_samples/clear", methods=["POST"])
def studio_clear_line_candidates(tid):
    """"Clear the list": stop offering the line photos that are offered now.
    Shared by everyone who edits the recipe. Nothing is deleted — saved
    inspections and samples stay; {"restore": true} offers them again."""
    err = _studio_guard()
    if err:
        return err
    doc = _recipe_or_404(tid)
    if not doc:
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    body = request.get_json(silent=True) or {}
    kind = _line_kind(body.get("kind"))
    key = _line_cleared_key(kind)
    if body.get("restore"):
        until = ""
    else:
        stamps = [c["timestamp"] for c in _line_candidates(tid, draft, kind)
                  if c["draft_zone"] is not None and not c["added"]]
        until = max(stamps + [doc.get(key) or ""])
    _templates_col.update_one({"id": tid}, {"$set": {
        key: until,
        "line_cleared_by": getattr(request, "auth_user", ""),
        "line_cleared_at": recipes_mod.now_iso()}})
    doc[key] = until
    return jsonify({"status": "ok", **_line_state(tid, doc, draft, kind)})


@app.route("/api/recipes/<tid>/line_samples/image")
def studio_line_candidate_image(tid):
    """Photo of one candidate. Access follows the recipe, not the group of
    whoever saved the inspection."""
    import re
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    rid = request.args.get("result_id", "")
    zone = request.args.get("zone", type=int)
    if not re.match(r'^[a-zA-Z0-9_\-]+$', rid) or zone is None or zone < 0:
        return jsonify({"error": "invalid"}), 400
    if not _results_col.find_one({"result_id": rid, "template_id": tid}, {"_id": 1}):
        return jsonify({"error": "not found"}), 404
    data = r2.download_bytes(f"results/{rid}/zone_{zone}.jpg")
    if not data:
        return jsonify({"error": "not found"}), 404
    if request.args.get("mark"):
        data = _mark_result_photo(rid, f"zone_{zone}.jpg", data)
    return send_file(io.BytesIO(data), mimetype="image/jpeg")


@app.route("/api/recipes/<tid>/line_samples", methods=["POST"])
def studio_add_line_samples(tid):
    """Add the chosen line photos to the draft as good samples, or with
    "kind": "defect" as defect samples (to be labelled afterwards).
    Body: {"items": [{"result_id": ..., "zone": N}, ...], "kind": "good"}."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    body = request.get_json(silent=True) or {}
    kind = _line_kind(body.get("kind"))
    wanted = {(str(it.get("result_id")), it.get("zone")) for it in body.get("items") or []
              if isinstance(it, dict)}
    if not wanted:
        return jsonify({"error": "Nothing selected"}), 400
    chosen = [c for c in _line_candidates(tid, draft, kind)
              if (c["result_id"], c["zone"]) in wanted
              and c["draft_zone"] is not None and not c["added"]]
    left = max(0, len(chosen) - LINE_SAMPLES_MAX)
    added = unaligned = missing = 0
    for c in chosen[:LINE_SAMPLES_MAX]:
        data = r2.download_bytes(f"results/{c['result_id']}/{c['image_file']}")
        if not data:
            missing += 1
            continue
        try:
            board = "" if c["serial"].lower() == "unrecognized" else c["serial"]
            s = _store_sample(tid, draft, data, kind, "", board, "line", extra={
                "only_zones": [c["box"]],
                "line": {"result_id": c["result_id"], "zone": c["zone"],
                         "serial": c["serial"], "operator": c["operator"],
                         "inspected_at": c["timestamp"], "calculated": c["calculated"],
                         "effective": c["effective"],
                         "accepted_by_operator": c["accepted_by_operator"]}})
        except ValueError:
            missing += 1
            continue
        added += 1
        unaligned += not s["aligned"]
    return jsonify({"status": "ok", "added": added, "not_aligned": unaligned,
                    "missing": missing, "left": left, **_draft_state(tid, draft)})


def _sample_or_404(sample_id: str):
    s = _samples_col.find_one({"id": sample_id}, {"_id": 0})
    if not s or not _recipe_or_404(s["recipe_id"]):
        return None
    return s


@app.route("/api/samples/<sample_id>/image")
def studio_sample_image(sample_id):
    err = _studio_guard()
    if err:
        return err
    s = _sample_or_404(sample_id)
    if not s:
        return jsonify({"error": "not found"}), 404
    data = r2.download_bytes(s["photo_key"])
    if not data:
        return jsonify({"error": "not found"}), 404
    size = {"thumb": 360.0, "view": 1600.0}.get(request.args.get("size"))
    if size:
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        scale = size / max(img.shape[:2])
        if scale < 1:
            img = cv2.resize(img, None, fx=scale, fy=scale,
                             interpolation=cv2.INTER_AREA)
        data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])[1].tobytes()
    resp = send_file(io.BytesIO(data), mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.route("/api/samples/<sample_id>/aligned")
def studio_sample_aligned(sample_id):
    """Sample warped onto the draft reference — used to draw defect boxes in
    reference coordinates. ?zone=<i> returns that zone (with some margin), as
    the calibration sees it; ?size=thumb a small version."""
    err = _studio_guard()
    if err:
        return err
    s = _sample_or_404(sample_id)
    if not s:
        return jsonify({"error": "not found"}), 404
    version = _draft_of(s["recipe_id"])
    if not version:
        return jsonify({"error": "No draft"}), 404
    d = recipes_mod.derive_sample(s, version)
    if not d["aligned"]:
        return jsonify({"error": "Sample is not aligned to the current reference"}), 409
    data = r2.download_bytes(s["photo_key"])
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    rw, rh = version["ref_size"]
    H = np.asarray(s["align"]["H"], np.float64)
    zi = request.args.get("zone", type=int)
    if zi is not None and 0 <= zi < len(version.get("zones", [])):
        z = version["zones"][zi]
        pad = 0.1
        x1, y1 = int((z["x"] - z["w"] * pad) * rw), int((z["y"] - z["h"] * pad) * rh)
        w, h = int(z["w"] * (1 + 2 * pad) * rw), int(z["h"] * (1 + 2 * pad) * rh)
        T = np.array([[1, 0, -x1], [0, 1, -y1], [0, 0, 1]], np.float64)
        warped = cv2.warpPerspective(img, T @ H, (w, h))
        cv2.rectangle(warped, (int(z["w"] * pad * rw), int(z["h"] * pad * rh)),
                      (int(z["w"] * (1 + pad) * rw), int(z["h"] * (1 + pad) * rh)), (0, 200, 255), 3)
    else:
        warped = cv2.warpPerspective(img, H, (rw, rh))
    limit = 240.0 if request.args.get("size") == "thumb" else 1600.0
    scale = limit / max(warped.shape[:2])
    if scale < 1:
        warped = cv2.resize(warped, None, fx=scale, fy=scale,
                            interpolation=cv2.INTER_AREA)
    buf = cv2.imencode(".jpg", warped, [cv2.IMWRITE_JPEG_QUALITY, 88])[1]
    return send_file(io.BytesIO(buf.tobytes()), mimetype="image/jpeg")


@app.route("/api/samples/<sample_id>", methods=["PATCH"])
def studio_update_sample(sample_id):
    """Exclude/include, move between good and defect, set board/device,
    or replace defect labels: [{box:{x,y,w,h}, type}] in reference coords."""
    err = _studio_guard()
    if err:
        return err
    s = _sample_or_404(sample_id)
    if not s:
        return jsonify({"error": "not found"}), 404
    data = request.get_json(silent=True) or {}
    upd = {}
    if "excluded" in data:
        upd["excluded"] = bool(data["excluded"])
    if "kind" in data:
        kind = _sample_kind(data["kind"])
        if not kind:
            return jsonify({"error": "kind must be 'good' or 'defect'"}), 400
        upd["kind"] = kind
        if kind == "good":
            upd["defects"] = []
    for k in ("device", "board"):
        if k in data:
            upd[k] = (data[k] or "").strip()[:60] or None
    if "defects" in data:
        defects = []
        for d in data["defects"] or []:
            box = d.get("box") or {}
            try:
                box = {k: float(box[k]) for k in ("x", "y", "w", "h")}
            except (KeyError, TypeError, ValueError):
                return jsonify({"error": "Each defect needs box {x,y,w,h}"}), 400
            if not (0 <= box["x"] <= 1 and 0 <= box["y"] <= 1
                    and box["w"] > 0 and box["h"] > 0):
                return jsonify({"error": "Defect box must be inside the image"}), 400
            dtype = d.get("type") if d.get("type") in recipes_mod.DEFECT_TYPES else "other"
            defects.append({"box": box, "type": dtype,
                            "note": (d.get("note") or "")[:200]})
        upd["defects"] = defects
        if defects:
            upd["kind"] = "defect"
    if upd:
        _samples_col.update_one({"id": sample_id}, {"$set": upd})
    s.update(upd)
    version = _draft_of(s["recipe_id"])
    out = recipes_mod.derive_sample(s, version) if version else s
    state = _draft_state(s["recipe_id"], version) if version else {}
    return jsonify({"sample": out, **state})


@app.route("/api/samples/<sample_id>", methods=["DELETE"])
def studio_delete_sample(sample_id):
    err = _studio_guard()
    if err:
        return err
    s = _sample_or_404(sample_id)
    if not s:
        return jsonify({"error": "not found"}), 404
    _samples_col.delete_one({"id": sample_id})
    r2.delete_key(s["photo_key"])
    return jsonify({"status": "ok"})


@app.route("/api/recipes/<tid>/samples/realign", methods=["POST"])
def studio_realign_samples(tid):
    """Align again the samples made against an older reference image and the
    ones that could not be aligned (the alignment may have improved since)."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    draft = _draft_of(tid)
    if not draft:
        return jsonify({"error": "No draft"}), 404
    n = 0
    for s in _samples_col.find({"recipe_id": tid}, {"_id": 0}):
        align = s.get("align") or {}
        if align.get("ref_image") == draft.get("ref_image") and align.get("H"):
            continue
        data = r2.download_bytes(s["photo_key"])
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
        if img is None:
            continue
        _samples_col.update_one({"id": s["id"]},
                                {"$set": {"align": _align_sample(tid, draft, img)}})
        n += 1
    return jsonify({"status": "ok", "realigned": n, **_draft_state(tid, draft)})


# ─── Sample capture from a phone ─────────────────────────────────────────────

@app.route("/api/recipes/<tid>/sample_qr", methods=["POST"])
def studio_sample_qr(tid):
    """QR for the phone page in sample mode, bound to this recipe's draft."""
    err = _studio_guard()
    if err:
        return err
    if not _recipe_or_404(tid):
        return jsonify({"error": "Recipe not found"}), 404
    if not _draft_of(tid):
        return jsonify({"error": "Open a draft first"}), 404
    user = getattr(request, "auth_user", "")
    with _MOBILE_TOKENS_LOCK:
        token = next((t for t, v in _mobile_tokens.items()
                      if v.get("recipe") == tid and v.get("user") == user), None)
        token = token or secrets.token_urlsafe(16)
        _mobile_tokens[token] = {"sid": None, "recipe": tid, "user": user,
                                 "mode": "samples", "ts": time.time()}
        _persist_mobile_tokens()
    base = app.config.get("BASE_URL", "").rstrip("/") or request.host_url.rstrip("/")
    url = f"{base}/mobile/samples?token={token}"
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_M,
                       box_size=8, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="white", back_color="#1a1a2e").save(buf, format="PNG")
    return jsonify({"qr_b64": base64.b64encode(buf.getvalue()).decode(),
                    "url": url, "token": token})


def _sample_token(token: str):
    entry = _mobile_tokens.get(token)
    if not entry or entry.get("mode") != "samples":
        return None, None
    draft = _draft_of(entry["recipe"]) if MONGO_AVAILABLE else None
    return entry, draft


@app.route("/mobile/samples")
def mobile_samples_page():
    resp = make_response(render_template("mobile_samples.html"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


_NO_DRAFT_MSG = ("This recipe has no open draft. Open a draft in Recipe "
                 "Studio, then scan the new QR code.")


@app.route("/api/mobile/<token>/sample_status")
def mobile_sample_status(token):
    entry, draft = _sample_token(token)
    if not entry:
        return jsonify({"error": "Invalid or expired link"}), 404
    if not draft:
        return jsonify({"error": _NO_DRAFT_MSG}), 409
    doc = _templates_col.find_one({"id": entry["recipe"]}, {"_id": 0, "name": 1})
    state = _draft_state(entry["recipe"], draft)
    return jsonify({"recipe": doc.get("name", "") if doc else "",
                    "version": draft["version"],
                    "has_reference": bool(draft.get("ref_image")),
                    "summary": state["summary"],
                    "min_good": recipes_mod.MIN_GOOD_PER_ZONE,
                    "min_defect": recipes_mod.MIN_DEFECT_PER_ZONE})


# ─── Live viewpoint hint (phone viewfinder) ──────────────────────────────────
# The phone sends a small frame 2–3 times a second while framing a zone; the
# answer says which zones are fully in the frame and, per zone, how far the
# viewpoint is from the typical viewpoint of the good samples and which way to
# move the phone. Only a hint: capturing is never blocked.

def _guide_frame():
    f = request.files.get("photo")
    if not f:
        return None
    img = cv2.imdecode(np.frombuffer(f.read(), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    k = 640.0 / max(img.shape[:2])      # enough for a viewpoint estimate within ~1°
    return cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA) if k < 1 else img


# Hints are capped server-wide: one at a time and at most one start every
# GUIDE_SPACING s (≈ 30 % of one core; measured: a zone check takes 0.98 s
# instead of 0.8 s with any number of phones framing). With several phones
# framing at once the hints get less frequent instead of slowing down inspections.
GUIDE_SPACING = 0.6
_guide_lock = threading.Lock()
_guide_state = {"busy": False, "last": 0.0}


def _guide_take() -> bool:
    with _guide_lock:
        now = time.time()
        if _guide_state["busy"] or now - _guide_state["last"] < GUIDE_SPACING:
            return False
        _guide_state.update(busy=True, last=now)
        return True


def _guide_release():
    with _guide_lock:
        _guide_state["busy"] = False


def _guide(ref_img, ref_sift, zones, views, frame) -> dict:
    """Caller holds the slot (_guide_take); released here."""
    try:
        # The hint must recognise what the check itself will recognise: with the
        # strict test alone it told operators to step back from shots that are
        # fine. Measured on real frames: 180 ms median instead of 146 ms.
        H, _ = estimate_homography(ref_img, frame, ref_sift, nfeatures=1500)
    finally:
        _guide_release()
    if H is None:
        return {"aligned": False, "zones": []}
    wh = (frame.shape[1], frame.shape[0])
    ref_wh = (ref_img.shape[1], ref_img.shape[0])
    out = []
    for zi, in_frame in enumerate(recipes_mod.zone_visibility(H, wh, ref_wh, zones)):
        hint = calibration_mod.view_hint(H, wh, ref_wh, zones[zi], views[zi]) if in_frame and views.get(zi) else None
        out.append({"zone": zi, "label": zones[zi].get("label", f"Zone {zi + 1}"), "in_frame": in_frame,
                    "view_dev": hint[0] if hint else None, "move": hint[1] if hint else None})
    return {"aligned": True, "zones": out,
            "limits": [calibration_mod.VIEW_GOOD, calibration_mod.VIEW_DEVIATION_MAX]}


@app.route("/api/mobile/<token>/guide", methods=["POST"])
def mobile_guide(token):
    """Viewpoint hint for the inspection phone (typical viewpoint from the
    recipe's calibration)."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid link"}), 404
    if not NN_AVAILABLE:
        return jsonify({"aligned": False, "zones": []})
    if not _guide_take():
        return jsonify({"busy": True})
    frame = _guide_frame()
    if frame is None:
        _guide_release()
        return jsonify({"error": "Photo not found"}), 400
    s = sessions[sid]
    if s.get("_ref_sift") is None:
        s["_ref_sift"] = reference_sift(s["ref_img"])
    views = {zc["zone"]: zc["view"] for zc in (s.get("calibration") or {}).get("zones", []) if zc.get("view")}
    return jsonify(_guide(s["ref_img"], s["_ref_sift"], s["zones"], views, frame))


_guide_views: dict[tuple, tuple] = {}     # (recipe, draft version) → (time, views)


@app.route("/api/mobile/<token>/sample_guide", methods=["POST"])
def mobile_sample_guide(token):
    """Viewpoint hint for the lead's phone while collecting samples (typical
    viewpoint from the good samples taken so far)."""
    entry, draft = _sample_token(token)
    if not entry:
        return jsonify({"error": "Invalid or expired link"}), 404
    if not draft or not draft.get("ref_image") or not NN_AVAILABLE:
        return jsonify({"aligned": False, "zones": []})
    tid = entry["recipe"]
    key = (tid, draft["version"])
    hit = _guide_views.get(key)
    if not hit or time.time() - hit[0] > 15:       # new samples change the typical viewpoint
        hit = (time.time(), calibration_mod.typical_views(draft, _derived_samples(tid, draft)))
        if len(_guide_views) > 50:
            _guide_views.clear()
        _guide_views[key] = hit
    ref, sift = _reference(tid, draft["ref_image"])
    if ref is None or sift is None:
        return jsonify({"aligned": False, "zones": []})
    if not _guide_take():
        return jsonify({"busy": True})
    frame = _guide_frame()
    if frame is None:
        _guide_release()
        return jsonify({"error": "Photo not found"}), 400
    return jsonify(_guide(ref, sift, draft.get("zones", []), hit[1], frame))


@app.route("/api/mobile/<token>/sample", methods=["POST"])
def mobile_add_sample(token):
    entry, draft = _sample_token(token)
    if not entry:
        return jsonify({"error": "Invalid or expired link"}), 404
    if not draft:
        return jsonify({"error": _NO_DRAFT_MSG}), 409
    kind = _sample_kind(request.form.get("kind"))
    f = request.files.get("photo")
    if not kind or not f:
        return jsonify({"error": "kind and photo are required"}), 400
    try:
        s = _store_sample(entry["recipe"], draft, f.read(), kind,
                          request.form.get("device", ""),
                          request.form.get("board", ""), "phone")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    _samples_col.update_one({"id": s["id"]},
                            {"$set": {"uploaded_by": entry.get("user", "phone")}})
    return jsonify({"sample": {k: s[k] for k in ("id", "kind", "quality",
                                                 "aligned", "visible_zones")},
                    "summary": _draft_state(entry["recipe"], draft)["summary"]})


# ─── Mobile Camera ────────────────────────────────────────────────────────────

@app.route("/api/session/<sid>/mobile_qr", methods=["POST"])
def generate_mobile_qr(sid):
    """Сгенерировать QR-код для мобильной камеры."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404

    # Each desktop station owns its token. When the station starts a new
    # session it sends its previous token back, and only that token is
    # rebound — so its phone keeps working and other stations' phones are
    # never redirected to this session.
    data = request.get_json(silent=True) or {}
    prev = data.get("prev_token")
    with _MOBILE_TOKENS_LOCK:
        existing = next((t for t, v in _mobile_tokens.items()
                         if v.get("sid") == sid), None)
        if existing:
            token = existing
        elif isinstance(prev, str) and prev in _mobile_tokens and (
                _mobile_tokens[prev].get("mode") not in ("samples", "station_cam")) and (
                _mobile_tokens[prev].get("sid") not in sessions
                or sessions[_mobile_tokens[prev]["sid"]].get("operator")
                == sessions[sid].get("operator")):
            token = prev
        else:
            token = secrets.token_urlsafe(16)
        _bind_token(token, sid)

    if sid not in mobile_photos:
        mobile_photos[sid] = []

    # Build public URL — prefer BASE_URL env, then X-Forwarded headers
    configured_url = app.config.get("BASE_URL", "")
    if configured_url:
        base_url = configured_url.rstrip("/")
    else:
        host = request.headers.get("X-Forwarded-Host", request.host)
        scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
        base_url = f"{scheme}://{host}"

    url = f"{base_url}/mobile?token={token}"

    # Generate QR as base64 PNG
    qr = qrcode.QRCode(
        version=1, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="white", back_color="#1a1a2e")
    buf = io.BytesIO()
    qr_img.save(buf, format="PNG")
    qr_b64 = base64.b64encode(buf.getvalue()).decode()

    return jsonify({
        "qr_b64": qr_b64,
        "url": url,
        "token": token,
    })


@app.route("/mobile")
def mobile_camera_page():
    """Serve the mobile camera page."""
    resp = make_response(render_template("mobile_camera.html"))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@app.route("/api/mobile/<token>/info")
def mobile_info(token):
    """Get session info for a mobile token."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid link"}), 404

    sess = sessions[sid]
    zones = sess.get("zones", [])
    checked = sess.get("checked", {})
    # Saving empties the session's checks. While the session is still on the
    # saved board, the phone is shown that board (from the saved result), not
    # ten unchecked zones: so a retaken zone turns OK there, and the board is
    # finished when nothing is left to retake.
    saved = _saved_board_doc(sess) if not checked else None
    retake = sess.get("_retake", set()) if saved else set()
    # Build per-zone info with anchors and status
    zones_info = []
    has_issues = False
    for i, z in enumerate(zones):
        if saved:
            is_checked = i not in retake
            status = _zone_effective_status(saved["zones"][i]) if is_checked else "unchecked"
            is_checked = is_checked and status != "unchecked"
        else:
            is_checked = i in checked or str(i) in checked
            info = checked.get(i, checked.get(str(i), {}))
            di = info.get("defect_info", {}) if isinstance(info, dict) else {}
            status = di.get("status", "unchecked") if is_checked else "unchecked"
        if status in ("warn", "defect"):
            has_issues = True
        zones_info.append({
            "label": z.get("label", f"Zone {i+1}"),
            "anchors": z.get("anchors", []),
            "checked": is_checked,
            "status": status,
        })
    # Determine inspection state
    n_checked = sum(1 for z in zones_info if z["checked"]) if saved else len(checked)
    all_checked = n_checked >= len(zones) and len(zones) > 0
    auto_accept = sess.get("_auto_accept", True)
    if not all_checked:
        inspection_state = "scanning"
    elif has_issues:
        inspection_state = "waiting_decision"
    elif not auto_accept:
        inspection_state = "waiting_decision"
    else:
        inspection_state = "complete"
    return jsonify({
        "session_id": sid,
        "serial": sess.get("serial", ""),
        "zones_total": len(zones),
        "zones_checked": n_checked,
        "zones": zones_info,
        "saved_result": saved["result_id"] if saved else None,
        "inspection_state": inspection_state,
        "board_seq": sess.get("_board_seq", 0),
    })


@app.route("/api/mobile/<token>/detect_anchors", methods=["POST"])
def mobile_detect_anchors(token):
    """Detect anchor points in a camera frame via multi-scale template matching."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "invalid"}), 404

    sess = sessions[sid]
    zone_index = request.form.get("zone_index", type=int)
    all_crops = sess.get("_anchor_crops", {})
    if zone_index is None or zone_index not in all_crops:
        return jsonify({"anchors": []})
    crops = all_crops[zone_index]
    if not crops:
        return jsonify({"anchors": []})

    file = request.files.get("photo")
    if not file:
        return jsonify({"anchors": []})

    data = np.frombuffer(file.read(), np.uint8)
    frame = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if frame is None:
        return jsonify({"anchors": []})

    # Downscale frame for speed
    fh, fw = frame.shape[:2]
    max_dim = 640
    f_scale = min(max_dim / max(fh, fw), 1.0)
    if f_scale < 1.0:
        frame_small = cv2.resize(frame, None, fx=f_scale, fy=f_scale)
    else:
        frame_small = frame

    frame_gray = cv2.cvtColor(frame_small, cv2.COLOR_BGR2GRAY)
    sfh, sfw = frame_gray.shape[:2]

    found = []
    for i, crop in enumerate(crops):
        if crop is None or crop.size == 0:
            found.append(None)
            continue
        crop_gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        best_val, best_cx, best_cy = 0.0, 0.5, 0.5
        # Multi-scale search
        for scale in [0.3, 0.5, 0.7, 0.9, 1.1, 1.4, 1.8]:
            tw = int(crop_gray.shape[1] * scale)
            th = int(crop_gray.shape[0] * scale)
            if tw < 16 or th < 16 or tw >= sfw or th >= sfh:
                continue
            tmpl = cv2.resize(crop_gray, (tw, th))
            res = cv2.matchTemplate(frame_gray, tmpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val > best_val:
                best_val = max_val
                best_cx = (max_loc[0] + tw / 2) / sfw
                best_cy = (max_loc[1] + th / 2) / sfh
        if best_val > 0.35:
            found.append({"x": round(best_cx, 4), "y": round(best_cy, 4),
                          "score": round(best_val, 3)})
        else:
            found.append(None)

    return jsonify({"anchors": found})


@app.route("/api/mobile/<token>/serial", methods=["POST"])
def mobile_serial(token):
    """Serial number from the phone: a photo to read on the server, or
    {"code", "code_type"} already read on the phone (BarcodeDetector / zxing-wasm)."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid link"}), 404

    code = (request.form.get("code") or "").strip()
    if code:
        if len(code) > 200:
            return jsonify({"error": "Code too long"}), 400
        code_type = (request.form.get("code_type") or "barcode").strip()[:40]
        typed = [{"type": code_type, "data": code}]
        _, wrong = _serial_of_recipe(sessions[sid], typed)
        if wrong:
            return _wrong_board(wrong, typed)
        sessions[sid]["serial"] = code
        sessions[sid]["serial_type"] = code_type
        sessions[sid].pop("_saved_board", None)
        return jsonify({"serial": code, "type": code_type})

    file = request.files.get("photo")
    if not file:
        return jsonify({"error": "Photo not found"}), 400

    data = np.frombuffer(file.read(), np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        return jsonify({"error": "Failed to read image"}), 400

    codes = detect_codes(img, quick=False)
    if not codes:
        return jsonify({"error": "Code not found. Try closer or sharper."}), 422

    best, wrong = _serial_of_recipe(sessions[sid], codes)
    if wrong:
        return _wrong_board(wrong, codes)
    serial = best["data"] or "unrecognized"
    sessions[sid]["serial"] = serial
    sessions[sid]["serial_type"] = best["type"]
    sessions[sid].pop("_saved_board", None)

    return jsonify({"serial": serial, "type": best["type"]})


@app.route("/api/mobile/<token>/retry_failed", methods=["POST"])
def mobile_retry_failed(token):
    """Clear non-OK zones from checked so they can be rescanned."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid link"}), 404

    sess = sessions[sid]
    checked = sess.get("checked", {})
    cleared = []
    for key in list(checked.keys()):
        info = checked[key]
        di = info.get("defect_info", {}) if isinstance(info, dict) else {}
        if di.get("status") != "ok":
            del checked[key]
            cleared.append(key)
    n = len(cleared) or (_retry_saved_board(sess) if not checked else 0)
    return jsonify({"status": "ok", "cleared": n})


@app.route("/api/mobile/<token>/skip", methods=["POST"])
def mobile_skip_board(token):
    """Save current result and clear session for next board."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "invalid"}), 404

    s = sessions[sid]
    # Save result if any zones were checked
    saved = False
    with _save_lock(sid):
        if s.get("checked"):
            _save_inspection_record(s, sid)
            saved = True
        # Clear checked zones + serial for next board
        s["checked"] = {}
    s.pop("serial", None)
    s.pop("serial_type", None)
    s.pop("_saved_board", None)

    # Increment board sequence so mobile can detect skip reliably
    s["_board_seq"] = s.get("_board_seq", 0) + 1
    s["_advanced_at"] = time.time()

    return jsonify({"status": "ok", "saved": saved})


UNMATCHED_KEEP = 60        # photos per recipe kept for diagnostics


def _unmatched_hint(data: dict, img) -> str:
    """One sentence for the operator: why this photo was not checked and what
    to do. English, shown on the phone."""
    quality = recipes_mod.photo_quality(img)
    blurry = any(i.startswith(("Blurry", "Slightly soft")) for i in quality.get("issues", []))
    why = data.get("why")
    if why == "partly_in_frame":
        p = data.get("partly") or {}
        return (f"{p.get('zone') or 'The zone'} is only {round(100 * p.get('share', 0))}% in the frame — "
                "move back a little so the whole zone is visible")
    if blurry:
        return "The photo is blurry — hold the phone steady, let it focus (not too close) and retake"
    if why == "not_aligned":
        return ("Could not find this place on the board — show a bit more of the board "
                "around the zone and retake")
    return "No zone recognised — retake"


def _keep_unmatched(s: dict, img, expected, data: dict, hint: str):
    """Keep a copy of a phone photo that matched no zone, with the reason, so
    that such cases can be studied (R2: debug/unmatched/<recipe>/). The newest
    UNMATCHED_KEEP per recipe are kept."""
    try:
        from datetime import datetime, timezone
        tid = s.get("template_id") or "adhoc"
        prefix = f"debug/unmatched/{tid}/"
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "_" + uuid.uuid4().hex[:6]
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        meta = {"recipe": tid, "recipe_version": s.get("template_version"),
                "expected_zone": expected, "why": data.get("why"), "hint": hint,
                "align": data.get("align"), "partly": data.get("partly"),
                "zone_shares": data.get("all_scores"), "mode": data.get("mode", "reference"),
                "size": [img.shape[1], img.shape[0]],
                "quality": recipes_mod.photo_quality(img),
                "serial": s.get("serial", ""), "operator": s.get("operator", "")}

        def store():
            try:
                r2.upload_bytes(prefix + name + ".jpg", buf.tobytes(), "image/jpeg")
                r2.upload_json(prefix + name + ".json", meta)
                keys = sorted(k for k in r2.list_keys(prefix) if k.endswith(".jpg"))
                for old in keys[:-UNMATCHED_KEEP]:
                    r2.delete_key(old)
                    r2.delete_key(old[:-4] + ".json")
            except Exception:
                app.logger.exception("Could not keep an unmatched photo")
        _r2_pool.submit(store)
    except Exception:
        app.logger.exception("Could not keep an unmatched photo")


@app.route("/api/mobile/<token>/zone_photo", methods=["POST"])
def mobile_zone_photo(token):
    """Zone photo from the phone: checked right away. The verdict goes back to
    the phone in the response; the full result is queued for the desktop,
    which shows it on its next poll."""
    sid = _get_token_session(token)
    if not sid or sid not in sessions:
        return jsonify({"error": "Invalid link"}), 404

    file = request.files.get("photo")
    if not file:
        return jsonify({"error": "Photo not found"}), 400
    img = cv2.imdecode(np.frombuffer(file.read(), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return jsonify({"error": "Failed to read image"}), 400
    s = sessions[sid]
    # Downscale large phone photos (up to 2× the reference) to speed up SIFT
    ref_h, ref_w = s["ref_img"].shape[:2]
    h, w = img.shape[:2]
    max_dim = max(ref_h, ref_w) * 2
    if max(h, w) > max_dim:
        k = max_dim / max(h, w)
        img = cv2.resize(img, (int(w * k), int(h * k)))
    # The zone the phone shows as current (optional; older pages do not send it)
    expected = request.form.get("zone_index", type=int)
    if expected is not None and not 0 <= expected < len(s["zones"]):
        expected = None
    try:
        with _check_slots:
            out = _check_zone_impl(sid, photo_img=img, sens_override=s.get("_mobile_sens"),
                                   expected_zone=expected)
    except Exception as e:
        app.logger.exception("Phone photo check failed")
        return jsonify({"error": f"Internal error: {e}"}), 500
    resp, code = out if isinstance(out, tuple) else (out, 200)
    data = resp.get_json()
    if code != 200:
        return jsonify({"error": data.get("error", "Check failed")}), code
    hint = None
    if not data.get("matched"):
        hint = _unmatched_hint(data, img)
        _keep_unmatched(s, img, expected, data, hint)
    queue = mobile_photos.setdefault(sid, [])
    queue.append(data)
    while len(queue) > 30:      # desktop not polling: keep memory bounded
        queue.pop(0)
    defect = data.get("defect") or {}
    return jsonify({"status": "ok", "matched": data.get("matched"), "hint": hint,
                    "zone": data.get("best_zone_label"),
                    "result": defect.get("status"), "verdict": defect.get("verdict"),
                    "checked_zones": data.get("checked_zones", []),
                    "view_dev": data.get("view_dev")})


@app.route("/api/session/<sid>/mobile_photos", methods=["GET"])
def get_mobile_photos(sid):
    """Desktop polls this for phone results and the serial. A lead/admin
    desktop passes its strictness override, applied to the phone's photos."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404
    if getattr(request, "auth_role", "") in ("admin", "lead"):
        try:
            zs, ss = request.args.get("zone_sensitivity"), request.args.get("subzone_sensitivity")
            sessions[sid]["_mobile_sens"] = ((max(0.0, min(2.0, float(zs))), max(0.0, min(2.0, float(ss))))
                                             if zs is not None and ss is not None else None)
        except (TypeError, ValueError):
            pass

    photos = mobile_photos.get(sid, [])
    serial = sessions[sid].get("serial", "")
    serial_type = sessions[sid].get("serial_type", "")

    return jsonify({
        "count": len(photos),
        "serial": serial,
        "serial_type": serial_type,
    })


@app.route("/api/session/<sid>/mobile_photos/next", methods=["POST"])
def pop_mobile_photo(sid):
    """Desktop takes the next phone result (FIFO), already checked on upload."""
    if sid not in sessions:
        return jsonify({"error": "Session not found"}), 404

    photos = mobile_photos.get(sid, [])
    if not photos:
        return jsonify({"error": "No photos in queue"}), 404
    return jsonify(photos.pop(0))


# ─── R2 diagnostics ───────────────────────────────────────────────────────

@app.route("/api/r2/status")
def r2_status():
    """Check R2 connectivity and list object counts (admin only)."""
    if getattr(request, "auth_role", "") != "admin":
        return jsonify({"error": "Admin only"}), 403
    try:
        tpl_keys = r2.list_keys("templates/")
        res_keys = r2.list_keys("results/")
        log_keys = r2.list_keys("logs/")
        return jsonify({
            "status": "connected",
            "templates_objects": len(tpl_keys),
            "results_objects": len(res_keys),
            "logs_objects": len(log_keys),
        })
    except Exception:
        app.logger.exception("R2 status check failed")
        return jsonify({"status": "error"}), 500


# ─── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import logging as _logging
    _logging.getLogger("werkzeug").setLevel(_logging.WARNING)
    _port = int(_os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=_port, debug=False)
