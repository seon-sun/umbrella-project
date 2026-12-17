import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from functools import wraps
from urllib.parse import urlparse

import psycopg2
import psycopg2.extras
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from flask import (Flask, request, render_template_string, redirect, send_file,
                   jsonify, session, make_response)

KST = timezone(timedelta(hours=9))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

UMBRELLA_COUNT = 30
MAX_RENT_PER_STUDENT = 2
RENT_DAYS = 5            # 반납 기한 (대여일로부터)
MAX_NAME_LEN = 20

# ------------------
# 설정 (모두 환경변수)
#   DATABASE_URL      : PostgreSQL 접속 주소
#   SECRET_KEY        : 세션 서명 키 (없으면 재시작마다 관리자 재로그인 필요)
#   ADMIN_PASSWORD    : 관리자 비밀번호 (없으면 관리자 로그인 불가)
#   VAPID_PRIVATE_KEY : 웹 푸시 개인키 (없으면 푸시 비활성화)
#   DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID : 디스코드 알림 (없으면 비활성화)
# ------------------
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
if not os.environ.get("SECRET_KEY"):
    print("[경고] SECRET_KEY 환경변수 없음: 서버 재시작 시 관리자 로그인이 풀립니다.")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


def _load_easter_egg_students():
    """EASTER_EGG_STUDENTS="2024304001:홍길동,2024304002:김철수" → {(학번, 이름), ...}"""
    result = set()
    for entry in os.environ.get("EASTER_EGG_STUDENTS", "").split(","):
        sid, _, name = entry.strip().partition(":")
        if sid.strip() and name.strip():
            result.add((sid.strip(), name.strip()))
    return result


# 이스터에그(동백꽃잎) 대상. 명단은 서버에만 두고 화면에는 일치 여부만 보냄
EASTER_EGG_STUDENTS = _load_easter_egg_students()
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:admin@dongbaek.com")


def _b64url_decode(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64url_encode(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _load_vapid():
    raw = os.environ.get("VAPID_PRIVATE_KEY")
    if not raw:
        print("[Push] VAPID_PRIVATE_KEY 환경변수 없음: 푸시 알림 비활성화")
        return None, None
    key = ec.derive_private_key(int.from_bytes(_b64url_decode(raw), "big"), ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962,
                                        serialization.PublicFormat.UncompressedPoint)
    return key, _b64url_encode(pub)


VAPID_PRIVATE, VAPID_PUBLIC_KEY = _load_vapid()


# ------------------
# DB
# ------------------
def get_db():
    return psycopg2.connect(os.environ["DATABASE_URL"])


def init_db():
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS umbrellas (
                id INTEGER PRIMARY KEY,
                status TEXT DEFAULT 'available',
                student_id TEXT,
                student_name TEXT,
                rented_at TIMESTAMP
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                endpoint TEXT PRIMARY KEY,
                subscription JSONB NOT NULL,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS app_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        cur.execute("SELECT COUNT(*) FROM umbrellas")
        if cur.fetchone()[0] == 0:
            for i in range(1, UMBRELLA_COUNT + 1):
                cur.execute("INSERT INTO umbrellas (id) VALUES (%s)", (i,))
        conn.commit()
    finally:
        conn.close()


init_db()


# ------------------
# 메모리 캐시 (폴링 부하 감소용. gunicorn 워커 1개 기준)
# ------------------
_umbrella_cache = None


def refresh_cache():
    global _umbrella_cache
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT id, status, student_id, student_name, rented_at FROM umbrellas ORDER BY id")
        _umbrella_cache = [dict(u) for u in cur.fetchall()]
    finally:
        conn.close()


def get_cache():
    if _umbrella_cache is None:
        refresh_cache()
    return _umbrella_cache


def public_umbrellas(student_id=None, student_name=None):
    """학생 화면용: 개인정보 없이 상태만. 입력한 본인 것이면 mine=True."""
    result = []
    for u in get_cache():
        mine = bool(student_id and student_name
                    and u["status"] == "rented"
                    and u["student_id"] == student_id
                    and u["student_name"] == student_name)
        result.append({"id": u["id"], "status": u["status"], "mine": mine})
    return result


def admin_umbrellas():
    result = []
    for u in get_cache():
        rented_at = u.get("rented_at")
        result.append({
            "id": u["id"],
            "status": u["status"],
            "student_id": u["student_id"],
            "student_name": u["student_name"],
            "rented_at": _to_kst(rented_at).strftime("%m/%d") if rented_at else None,
        })
    return result


# ------------------
# 공통 유틸
# ------------------
def _to_kst(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def valid_student_id(sid):
    return bool(re.fullmatch(r"\d{4}304\d{3}", sid))


def _parse_id(value):
    try:
        uid = int(value)
    except (TypeError, ValueError):
        return None
    return uid if uid > 0 else None


def run_in_background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


def notify(discord_msg=None, push_title=None, push_body=None):
    """알림은 응답을 막지 않도록 백그라운드에서 전송."""
    def _run():
        if discord_msg:
            send_discord(discord_msg)
        if push_title:
            send_push_notification(push_title, push_body or "")
    run_in_background(_run)


def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


# ------------------
# 관리자 인증 (세션)
# ------------------
def is_admin():
    return session.get("admin") is True


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_admin():
            return jsonify({"ok": False, "msg": "인증 필요"}), 401
        return fn(*args, **kwargs)
    return wrapper


# ------------------
# 디스코드 알림
# ------------------
def send_discord(msg):
    token = os.environ.get("DISCORD_BOT_TOKEN")
    channel_id = os.environ.get("DISCORD_CHANNEL_ID")
    if not token or not channel_id:
        print("[Discord] 환경변수 없음")
        return
    try:
        res = requests.post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
            json={"content": msg},
            timeout=5,
        )
        if res.status_code >= 300:
            print(f"[Discord] {res.status_code} / {res.text}")
    except Exception as e:
        print(f"[Discord] 실패: {e}")


# ------------------
# 웹 푸시 (RFC 8291 aes128gcm + VAPID)
# ------------------
def send_push_notification(title, body):
    if VAPID_PRIVATE is None:
        return
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT endpoint, subscription FROM push_subscriptions")
        rows = cur.fetchall()
    finally:
        conn.close()

    dead_endpoints = []
    for endpoint, sub in rows:
        if isinstance(sub, str):
            sub = json.loads(sub)
        try:
            _do_push(sub, title, body)
        except urllib.error.HTTPError as e:
            print(f"[Push] HTTP {e.code}: {endpoint[:60]}")
            # 만료/무효 구독만 삭제 (일시적 오류는 유지)
            if e.code in (400, 401, 403, 404, 410):
                dead_endpoints.append(endpoint)
        except Exception as e:
            print(f"[Push] 실패: {e}")

    if dead_endpoints:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM push_subscriptions WHERE endpoint = ANY(%s)", (dead_endpoints,))
            conn.commit()
        finally:
            conn.close()


def _hkdf(salt, ikm, info, length):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    t, okm = b"", b""
    for i in range(1, -(-length // 32) + 1):
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        okm += t
    return okm[:length]


def _vapid_auth_header(endpoint):
    parsed = urlparse(endpoint)
    header = _b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = _b64url_encode(json.dumps({
        "aud": f"{parsed.scheme}://{parsed.netloc}",
        "exp": int(time.time()) + 43200,
        "sub": VAPID_SUBJECT,
    }).encode())
    signing_input = f"{header}.{claims}".encode()
    r, s = decode_dss_signature(VAPID_PRIVATE.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    sig = _b64url_encode(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={signing_input.decode()}.{sig},k={VAPID_PUBLIC_KEY}"


def _do_push(sub, title, body):
    endpoint = sub["endpoint"]
    payload = json.dumps({"title": title, "body": body, "icon": "/static/icon-192.png"}).encode()

    receiver_pub_bytes = _b64url_decode(sub["keys"]["p256dh"])
    auth_secret = _b64url_decode(sub["keys"]["auth"])

    # ECDH
    sender_key = ec.generate_private_key(ec.SECP256R1())
    receiver_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver_pub_bytes)
    shared_secret = sender_key.exchange(ec.ECDH(), receiver_pub)
    sender_pub_bytes = sender_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)

    # 키 유도 & 암호화
    salt = os.urandom(16)
    ikm = _hkdf(auth_secret, shared_secret,
                b"WebPush: info\x00" + receiver_pub_bytes + sender_pub_bytes, 32)
    key = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    encrypted = AESGCM(key).encrypt(nonce, payload + b"\x02", None)

    record_size = struct.pack(">I", len(encrypted) + 16)
    content = salt + record_size + bytes([len(sender_pub_bytes)]) + sender_pub_bytes + encrypted

    req = urllib.request.Request(endpoint, data=content, method="POST", headers={
        "Content-Type": "application/octet-stream",
        "Content-Encoding": "aes128gcm",
        "Authorization": _vapid_auth_header(endpoint),
        "TTL": "86400",
    })
    urllib.request.urlopen(req, timeout=5)


# ------------------
# 연체 알림 (UptimeRobot이 /health 호출 → 매일 KST 09:30 이후 1회)
# ------------------
def claim_daily_job(job_key, today):
    """오늘 처음 호출된 경우에만 True. DB에 기록하므로 재시작/다중 워커에도 1회만 실행."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO app_state (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            WHERE app_state.value IS DISTINCT FROM EXCLUDED.value
            RETURNING key
        """, (job_key, today))
        claimed = cur.fetchone() is not None
        conn.commit()
        return claimed
    finally:
        conn.close()


def overdue_days_of(rented_kst, today):
    """대여일 기준 반납 기한(RENT_DAYS일)을 며칠 넘겼는지. 1 이상이면 연체."""
    return (today - rented_kst.date()).days - RENT_DAYS


def is_overdue(rented_at):
    return overdue_days_of(_to_kst(rented_at), datetime.now(KST).date()) >= 1


def check_overdue():
    today = datetime.now(KST).date()
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT id, student_name, student_id, rented_at
            FROM umbrellas
            WHERE status='rented' AND rented_at IS NOT NULL
            ORDER BY id
        """)
        rows = cur.fetchall()
    finally:
        conn.close()

    for row in rows:
        rented_kst = _to_kst(row["rented_at"])
        overdue_days = overdue_days_of(rented_kst, today)
        if overdue_days >= 1:
            send_discord(f"⚠️ [연체 {overdue_days}일차] {row['student_name']} / {row['student_id']} → "
                         f"{row['id']}번 우산 (대여일: {rented_kst.strftime('%Y-%m-%d')})")
            send_push_notification(f"⚠️ 연체 {overdue_days}일차",
                                   f"{row['student_name']} / {row['id']}번 우산 "
                                   f"(대여일: {rented_kst.strftime('%m/%d')})")


@app.route("/health")
def health():
    now = datetime.now(KST)
    if now >= now.replace(hour=9, minute=30, second=0, microsecond=0):
        try:
            if claim_daily_job("last_overdue_check", now.strftime("%Y-%m-%d")):
                run_in_background(check_overdue)
        except Exception as e:
            print(f"[Overdue] 실패: {e}")
    return "OK", 200


# ------------------
# 정적 파일
# ------------------
@app.route("/static/manifest.json")
def serve_manifest():
    return send_file(os.path.join(BASE_DIR, "manifest.json"), mimetype="application/manifest+json")


@app.route("/static/icon-192.png")
def serve_icon192():
    return send_file(os.path.join(BASE_DIR, "icon-192.png"), mimetype="image/png")


@app.route("/static/icon-512.png")
def serve_icon512():
    return send_file(os.path.join(BASE_DIR, "icon-512.png"), mimetype="image/png")


@app.route("/sw.js")
def serve_sw():
    resp = send_file(os.path.join(BASE_DIR, "sw.js"), mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    return no_cache(resp)


# ------------------
# 푸시 구독 (관리자만)
# ------------------
@app.route("/push/vapid-public-key")
def vapid_public_key():
    if not VAPID_PUBLIC_KEY:
        return "", 503
    return VAPID_PUBLIC_KEY, 200, {"Content-Type": "text/plain"}


@app.route("/push/subscribe", methods=["POST"])
@admin_required
def push_subscribe():
    sub = request.get_json(silent=True) or {}
    endpoint = sub.get("endpoint", "")
    keys = sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        return jsonify({"ok": False}), 400
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO push_subscriptions (endpoint, subscription)
            VALUES (%s, %s)
            ON CONFLICT (endpoint) DO UPDATE SET subscription = EXCLUDED.subscription
        """, (endpoint, json.dumps(sub)))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# ------------------
# 학생 화면 입장 토큰 (QR로 들어올 때 발급, 5분 미사용 시 폐기)
#   - 서버 메모리에만 보관 → DB 부하 없음. 서버 재시작 시 모두 사라짐(QR 다시 찍으면 됨)
#   - 폐기된 토큰으로는 새로고침해도 잠금 화면만 나오고, 대여/반납도 거부됨
# ------------------
PAGE_IDLE_SEC = 5 * 60
MAX_PAGE_TOKENS = 5000          # 주소를 대량으로 열어 메모리를 채우는 것 방지
_page_tokens = {}               # token -> [만료 시각(time.time()), 화면이 실제로 동작했는지]
_page_tokens_lock = threading.Lock()
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,64}")


def _prune_page_tokens(now):
    """만료 토큰 삭제. 그래도 상한을 넘으면 '화면이 한 번도 동작하지 않은' 토큰부터 버림.
    → 누가 주소만 대량으로 열어도 실제 사용 중인 학생의 토큰은 밀려나지 않음. (lock 안에서 호출)"""
    for t in [t for t, (exp, _) in _page_tokens.items() if exp <= now]:
        del _page_tokens[t]
    target = MAX_PAGE_TOKENS - MAX_PAGE_TOKENS // 10   # 한 번 정리할 때 여유분 확보
    if len(_page_tokens) > target:
        # 미사용 먼저, 그 안에서는 만료가 임박한 순
        victims = sorted(_page_tokens.items(), key=lambda kv: (kv[1][1], kv[1][0]))
        for t, _ in victims[:len(_page_tokens) - target]:
            del _page_tokens[t]


def issue_page_token():
    token = secrets.token_urlsafe(24)
    now = time.time()
    with _page_tokens_lock:
        if len(_page_tokens) >= MAX_PAGE_TOKENS:
            _prune_page_tokens(now)
        _page_tokens[token] = [now + PAGE_IDLE_SEC, False]
    return token


def check_page_token(token, touch=False, used=False):
    """유효하면 True.
    touch=True: 사용자가 조작한 것으로 보고 만료를 5분 연장.
    used=True: 화면의 스크립트가 서버와 통신함(실제 사용 중인 화면)으로 표시."""
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return False
    now = time.time()
    with _page_tokens_lock:
        entry = _page_tokens.get(token)
        if entry is None or entry[0] <= now:
            _page_tokens.pop(token, None)
            return False
        if touch:
            entry[0] = now + PAGE_IDLE_SEC
        if used:
            entry[1] = True
        return True


def revoke_page_token(token):
    if isinstance(token, str):
        with _page_tokens_lock:
            _page_tokens.pop(token, None)


def _expired_response():
    return jsonify({"ok": False, "expired": True, "msg": "QR 코드를 다시 찍어 주세요."}), 401


# ------------------
# 학생: 상태 조회 / 대여 / 반납
# ------------------
def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _student_inputs(data):
    sid = str(data.get("student_id") or "").strip()
    name = str(data.get("student_name") or "").strip()
    return sid, name


@app.route("/u/expire", methods=["POST"])
def umbrella_expire():
    # 화면이 잠길 때 브라우저가 알려줌 → 바로 폐기해서 새로고침으로 다시 못 들어오게
    revoke_page_token(_json_body().get("t"))
    return "", 204


@app.route("/u/status", methods=["POST"])
def umbrella_status():
    # 본인 학번/이름을 보내면 본인 대여 우산에 mine=True 표시 (개인정보는 응답에 포함 안 함)
    data = _json_body()
    # active: 마지막 요청 이후 사용자가 화면을 조작했는지 (자동 새로고침만으로는 연장 안 됨)
    if not check_page_token(data.get("t"), touch=data.get("active") is True, used=True):
        return _expired_response()
    sid, name = _student_inputs(data)
    if not (valid_student_id(sid) and name):
        sid, name = None, None
    return no_cache(jsonify({
        "umbrellas": public_umbrellas(sid, name),
        "special": (sid, name) in EASTER_EGG_STUDENTS,
    }))


@app.route("/u/action", methods=["POST"])
def umbrella_action():
    data = _json_body()
    if not check_page_token(data.get("t"), touch=True, used=True):
        return _expired_response()
    action = data.get("action")
    uid = _parse_id(data.get("id"))
    student_id, student_name = _student_inputs(data)

    if not valid_student_id(student_id) or not student_name or len(student_name) > MAX_NAME_LEN:
        return jsonify({"ok": False, "msg": "학번 또는 이름이 올바르지 않습니다."}), 400
    if uid is None:
        return jsonify({"ok": False, "msg": "우산 번호가 올바르지 않습니다."}), 400

    conn = get_db()
    try:
        cur = conn.cursor()
        if action == "rent":
            # 상태 확인과 변경을 한 문장으로 처리 → 동시에 눌러도 한 명만 성공
            cur.execute("""
                UPDATE umbrellas
                SET status='rented', student_id=%s, student_name=%s, rented_at=%s
                WHERE id=%s AND status='available'
                  AND (SELECT COUNT(*) FROM umbrellas WHERE student_id=%s) < %s
            """, (student_id, student_name, datetime.now(timezone.utc).replace(tzinfo=None),
                  uid, student_id, MAX_RENT_PER_STUDENT))
            if cur.rowcount == 0:
                conn.rollback()
                cur.execute("SELECT COUNT(*) FROM umbrellas WHERE student_id=%s", (student_id,))
                if cur.fetchone()[0] >= MAX_RENT_PER_STUDENT:
                    msg = f"한 사람당 {MAX_RENT_PER_STUDENT}개까지만 빌릴 수 있습니다."
                else:
                    msg = "이미 누가 빌렸거나 빌릴 수 없는 우산입니다."
                return jsonify({"ok": False, "msg": msg})
            conn.commit()
            refresh_cache()
            notify(f"🟢 [대여] {student_name} / {student_id} → {uid}번 우산",
                   "🌂 우산 대여", f"{student_name} / {uid}번 우산 대여")
            return jsonify({"ok": True, "msg": f"{uid}번 우산을 빌렸습니다."})

        if action == "return":
            # 반납 전 대여 시각도 함께 받아 옴 (이스터에그: 제때 반납했는지 판단)
            cur.execute("""
                WITH old AS (
                    SELECT id, rented_at FROM umbrellas
                    WHERE id=%s AND status='rented' AND student_id=%s AND student_name=%s
                    FOR UPDATE
                )
                UPDATE umbrellas u
                SET status='available', student_id=NULL, student_name=NULL, rented_at=NULL
                FROM old WHERE u.id = old.id
                RETURNING old.rented_at
            """, (uid, student_id, student_name))
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                return jsonify({"ok": False, "msg": "본인이 대여한 우산만 반납 가능합니다."})
            conn.commit()
            refresh_cache()
            notify(f"🔴 [반납] {student_name} / {student_id} → {uid}번 우산",
                   "🌂 우산 반납", f"{student_name} / {uid}번 우산 반납")
            # 이스터에그 대상자가 반납 기한 안에 돌려주면 동백 한 송이 (응답엔 여부만 담음)
            bloom = ((student_id, student_name) in EASTER_EGG_STUDENTS
                     and (row[0] is None or not is_overdue(row[0])))
            return jsonify({"ok": True, "msg": f"{uid}번 우산을 반납했습니다.", "bloom": bloom})

        return jsonify({"ok": False, "msg": "알 수 없는 요청"}), 400
    finally:
        conn.close()


# ------------------
# 관리자: 로그인 / 상태 / 처리
# ------------------
_login_failures = {}      # ip -> [실패 시각, ...]
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SEC = 600


def _client_ip():
    # Render는 프록시 뒤에서 동작 → X-Forwarded-For 첫 값이 실제 IP
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()


@app.route("/admin/login", methods=["POST"])
def admin_login():
    ip = _client_ip()
    now = time.time()
    recent = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
    if len(recent) >= LOGIN_MAX_FAILURES:
        return redirect("/admin?error=locked")

    password = request.form.get("password", "")
    if ADMIN_PASSWORD and hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode()):
        _login_failures.pop(ip, None)
        session.clear()
        session.permanent = True
        session["admin"] = True
        return redirect("/admin")
    _login_failures[ip] = recent + [now]
    return redirect("/admin?error=1")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.clear()
    return redirect("/admin")


@app.route("/admin/status")
@admin_required
def admin_status():
    return no_cache(jsonify({"umbrellas": admin_umbrellas()}))


@app.route("/admin/action", methods=["POST"])
@admin_required
def admin_action():
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    uid = _parse_id(data.get("id"))
    if uid is None:
        return jsonify({"ok": False, "msg": "우산 번호가 올바르지 않습니다."}), 400

    status = {"broken": "broken", "recover": "available"}.get(action)
    if status is None:
        return jsonify({"ok": False, "msg": "알 수 없는 요청"}), 400

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            UPDATE umbrellas
            SET status=%s, student_id=NULL, student_name=NULL, rented_at=NULL
            WHERE id=%s
        """, (status, uid))
        if cur.rowcount == 0:
            conn.rollback()
            return jsonify({"ok": False, "msg": "없는 우산입니다."}), 404
        conn.commit()
    finally:
        conn.close()

    refresh_cache()
    notify(f"🟡 [분실/고장] {uid}번 우산" if action == "broken" else f"✅ [복구] {uid}번 우산")
    return jsonify({"ok": True})


# ------------------
# 페이지: 학생
# ------------------
STUDENT_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#FBFBF8">
<meta name="referrer" content="same-origin"><!-- 주소의 입장 토큰이 외부(폰트 서버 등)로 전달되지 않게 -->
<title>국어국문학과 우산 대여 사업</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Gowun+Batang:wght@400;700&family=IBM+Plex+Sans+KR:wght@400;500;600&display=swap" rel="stylesheet">
<style>
:root {
  --paper: #FBFBF8;
  --line: #BFD3C6;      /* 원고지 줄 */
  --line-soft: #E3ECE6;
  --ink: #1C2420;
  --muted: #6E7972;
  --leaf: #2E5A45;      /* 동백잎 */
  --camellia: #BE1E3A;  /* 동백꽃 */
  --serif: 'Gowun Batang', serif;
  --sans: 'IBM Plex Sans KR', system-ui, sans-serif;
  --gutter-l: max(20px, env(safe-area-inset-left));   /* 노치/펀치홀 기기 가로 모드 대응 */
  --gutter-r: max(20px, env(safe-area-inset-right));
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html { -webkit-text-size-adjust: 100%; text-size-adjust: 100%; }
body { font-family: var(--sans); font-size: 16px; line-height: 1.55; background: var(--paper); color: var(--ink); word-break: keep-all; overflow-wrap: break-word; }
.page {
  max-width: 440px; margin: 0 auto; min-height: 100vh; min-height: 100dvh; display: flex; flex-direction: column;
  padding: calc(20px + env(safe-area-inset-top)) var(--gutter-r) 0 var(--gutter-l);
}

/* 제목: 원고지 칸에 쓴 글씨 */
/* 칸 크기는 본문 폭의 1/8 → 어떤 기기 폭에서도 우산 칸과 양 끝이 맞음 */
.manuscript { display: grid; gap: 5px; margin-bottom: 14px; container-type: inline-size; position: relative; }
.manuscript .row { display: grid; grid-template-columns: repeat(8, 1fr); border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); }
.manuscript .row span {
  aspect-ratio: 1; border-right: 1px solid var(--line);
  display: flex; align-items: center; justify-content: center;
  font-family: var(--serif); font-weight: 700; line-height: 1;
  font-size: 22px; font-size: calc(100cqi / 8 * 0.56);
  animation: ink-in 0.6s ease-out calc(var(--i, 0) * 70ms) both;
}
.manuscript .row span:first-child { border-left: 1px solid var(--line); }
@keyframes ink-in { from { opacity: 0; filter: blur(4px); transform: scale(1.18); } to { opacity: 1; filter: none; transform: none; } }

.lead { color: var(--muted); font-size: 0.9375rem; margin-bottom: 18px; }

/* 입력 */
.fields { display: grid; grid-template-columns: 2fr 3fr; gap: 12px; margin-bottom: 20px; }
.field label { display: block; font-size: 0.8125rem; font-weight: 600; margin-bottom: 6px; }
.field input {
  width: 100%; height: 44px; padding: 0 2px; border: 0; border-bottom: 1.5px solid var(--line);
  background: transparent; font-family: var(--serif); font-size: 1.25rem; color: var(--ink); border-radius: 0;
  transition: border-color 0.2s;
}
.field input::placeholder { color: #B4BDB7; font-family: var(--sans); font-size: 0.9375rem; }
.field input:focus { outline: none; border-bottom-color: var(--leaf); }
.field input[aria-invalid="true"] { border-bottom-color: var(--camellia); }

/* 우산 칸 */
.count { font-size: 0.9375rem; margin-bottom: 10px; }
.count b { font-family: var(--serif); font-size: 1.375rem; font-weight: 700; color: var(--leaf); margin: 0 2px; }
.grid { display: grid; grid-template-columns: repeat(6, 1fr); row-gap: 8px; }
.cell {
  aspect-ratio: 1; border: 0; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); border-right: 1px solid var(--line);
  background: transparent; color: var(--ink); cursor: pointer;
  font-family: var(--serif); font-size: 1.25rem; font-weight: 700;
  -webkit-tap-highlight-color: transparent; transition: background-color 0.15s, color 0.15s;
}
.cell:nth-child(6n + 1) { border-left: 1px solid var(--line); }
.cell[data-state="available"]:hover { background: var(--line-soft); }
.cell[data-state="rented"] { background: var(--line-soft); color: #A9B4AD; cursor: default; font-weight: 400; }
.cell[data-state="broken"] {
  color: #A9B4AD; cursor: default; font-weight: 400;
  background: linear-gradient(to top right, transparent calc(50% - 0.75px), #C9D3CD calc(50% - 0.75px), #C9D3CD calc(50% + 0.75px), transparent calc(50% + 0.75px));
}
.cell[data-state="mine"] { background: var(--camellia); color: #fff; }
.cell.is-selected { box-shadow: inset 0 0 0 2.5px var(--ink); }
.cell[data-state="mine"].is-selected { box-shadow: inset 0 0 0 2.5px var(--camellia), inset 0 0 0 4.5px #fff; }
.cell:focus-visible { outline: 2.5px solid var(--leaf); outline-offset: 2px; position: relative; z-index: 1; }

.legend { display: grid; grid-template-columns: 1fr 1fr; gap: 6px 16px; margin: 14px 0 28px; font-size: 0.8125rem; color: var(--muted); list-style: none; }
.legend li { display: flex; align-items: center; gap: 6px; }
.legend i { width: 12px; height: 12px; border: 1px solid var(--line); display: inline-block; }
.legend .sw-rented { background: var(--line-soft); }
.legend .sw-mine { background: var(--camellia); border-color: var(--camellia); }
.legend .sw-broken { background: linear-gradient(to top right, transparent 45%, #C9D3CD 45%, #C9D3CD 55%, transparent 55%); }

/* 안내 */
.rules { margin: 0 0 22px; padding: 12px 8px 12px 14px; border-left: 2px solid var(--camellia); background: #F6F8F6; list-style: none; display: grid; gap: 6px; }
.rules li { font-size: 0.8125rem; color: var(--muted); padding-left: 14px; position: relative; }
.rules li::before { content: ""; position: absolute; left: 0; top: 0.6em; width: 5px; height: 5px; background: var(--line); }
.rules strong { color: var(--ink); font-weight: 600; }

/* 하단 동작 바 */
.bar {
  position: sticky; bottom: 0; margin: auto calc(-1 * var(--gutter-r)) 0 calc(-1 * var(--gutter-l));
  padding: 12px var(--gutter-r) calc(12px + env(safe-area-inset-bottom)) var(--gutter-l);  /* 아이폰 홈 바 영역 피함 */
  background: rgba(251, 251, 248, 0.94); backdrop-filter: blur(8px); -webkit-backdrop-filter: blur(8px);
  border-top: 1px solid var(--line); display: flex; align-items: center; gap: 12px; min-height: 72px;
}
.bar-text { flex: 1; min-width: 0; }
.bar-title { font-family: var(--serif); font-size: 1.125rem; font-weight: 700; }
.bar-note { font-size: 0.8125rem; color: var(--muted); min-height: 1.2em; }
.bar-note[data-tone="ok"] { color: var(--leaf); font-weight: 500; }
.bar-note[data-tone="err"] { color: var(--camellia); font-weight: 500; }
.bar-btn {
  height: 48px; padding: 0 24px; border: 0; border-radius: 4px; background: var(--leaf); color: #fff;
  font-family: var(--sans); font-size: 1rem; font-weight: 600; cursor: pointer; white-space: nowrap;
}
.bar-btn[data-mode="return"] { background: var(--camellia); }
.bar-btn:disabled { background: #C9D3CD; cursor: not-allowed; }
.bar-btn[hidden] { display: none; }
.bar-btn:focus-visible { outline: 2.5px solid var(--ink); outline-offset: 2px; }

/* 오래 사용하지 않았을 때 재시작 화면 */
.idle {
  position: fixed; inset: 0; z-index: 60; display: flex; align-items: center; justify-content: center; padding: 24px;
  background: var(--paper);
}
.idle[hidden] { display: none; }
.idle-box { width: 100%; max-width: 320px; padding: 28px 8px; text-align: center; border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); }
.idle-title { font-family: var(--serif); font-size: 1.25rem; font-weight: 700; margin-bottom: 8px; }
.idle-box:focus { outline: none; }
.idle-text { font-size: 0.875rem; color: var(--muted); }

/* 이스터에그: 동백 */
.petal-layer { position: fixed; inset: 0; pointer-events: none; overflow: hidden; z-index: 50; perspective: 700px; }
.petal { position: absolute; top: -70px; left: var(--x); width: var(--size); animation: petal-fall var(--dur) cubic-bezier(0.32, 0.08, 0.58, 1) var(--delay) both; }
.petal-sway { animation: petal-sway var(--sway) ease-in-out var(--delay) infinite alternate; }
.petal svg { display: block; width: 100%; height: auto; overflow: visible; animation: petal-spin var(--spin) linear infinite; }
.petal.is-near { filter: blur(1.8px); }
.petal.is-far { filter: blur(0.5px) saturate(0.8); opacity: 0.7; }
.petal.is-flower svg { animation-name: flower-spin; }
@keyframes petal-fall {
  0% { transform: translate3d(0, 0, 0); opacity: 0; }
  5% { opacity: 1; }
  100% { transform: translate3d(var(--dx), calc(100vh + 140px), 0); opacity: 1; }
}
@keyframes petal-sway { from { transform: translateX(calc(var(--amp) * -1)); } to { transform: translateX(var(--amp)); } }
@keyframes petal-spin {
  from { transform: rotate(var(--r0)) rotate3d(var(--ax), 1, 0.25, 0deg); }
  to { transform: rotate(var(--r0)) rotate3d(var(--ax), 1, 0.25, 360deg); }
}
@keyframes flower-spin {
  from { transform: rotate(var(--r0)) rotateX(20deg); }
  to { transform: rotate(calc(var(--r0) + 220deg)) rotateX(35deg); }
}

/* 세로가 짧은 폰(아이폰 SE, 소형 안드로이드, 브라우저 주소창이 큰 경우): 우산 칸이 더 빨리 보이게 */
@media (max-height: 740px) {
  .page { padding-top: calc(12px + env(safe-area-inset-top)); }
  .manuscript { gap: 4px; margin-bottom: 10px; }
  .manuscript .row span, .seal-slot { aspect-ratio: 5 / 4; }
  .lead { font-size: 0.875rem; margin-bottom: 12px; }
  .field label { margin-bottom: 2px; }
  .fields { margin-bottom: 14px; }
  .rules { margin-bottom: 16px; padding-top: 9px; padding-bottom: 9px; gap: 3px; }
  .count { margin-bottom: 8px; }
}
/* 아주 좁은 폰(갤럭시 폴드 커버 화면 등) */
@media (max-width: 350px) {
  .fields { gap: 10px; }
  .legend { gap: 6px 10px; }
}

/* 이스터에그: 첫 줄 마지막 빈칸에 찍히는 낙관(도장). 누르면 꽃잎이 다시 흩날림 */
.seal-slot {
  position: absolute; top: 0; right: 0; width: calc(100cqi / 8); aspect-ratio: 1;
  display: flex; align-items: center; justify-content: center;
}
.seal-slot[hidden] { display: none; }
.seal {
  width: 80%; aspect-ratio: 1; border: 0; border-radius: 3px; padding: 0; cursor: pointer;
  background: var(--camellia); color: #FBEFEF; mix-blend-mode: multiply;
  box-shadow: inset 0 0 0 1.5px rgba(251, 239, 239, 0.55), inset 0 0 6px rgba(80, 0, 15, 0.35);
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  font-family: var(--serif); font-weight: 700; font-size: calc(100cqi / 8 * 0.3); line-height: 1.02;
  transform: rotate(-6deg); -webkit-tap-highlight-color: transparent;
}
.seal.is-stamping { animation: seal-stamp 0.55s cubic-bezier(0.2, 0.9, 0.3, 1.2) both; }
.seal:active { transform: rotate(-6deg) scale(0.92); }
.seal:focus-visible { outline: 2.5px solid var(--leaf); outline-offset: 3px; }
@keyframes seal-stamp {
  0% { opacity: 0; transform: rotate(-14deg) scale(1.9); filter: blur(2px); }
  55% { opacity: 1; transform: rotate(-5deg) scale(0.9); filter: none; }
  100% { opacity: 1; transform: rotate(-6deg) scale(1); }
}
/* 이스터에그: 제때 반납하면 그 우산 칸에 동백 한 송이가 떨어짐 */
.drop-flower {
  position: fixed; z-index: 50; pointer-events: none;
  animation: flower-drop 2.6s cubic-bezier(0.35, 0.1, 0.4, 1) both;
}
.drop-flower svg { display: block; width: 100%; height: 100%; }
@keyframes flower-drop {
  0% { opacity: 0; transform: translateY(-140px) rotate(-70deg) scale(0.85); }
  12% { opacity: 1; }
  45% { transform: translateY(0) rotate(8deg) scale(1); }
  52% { transform: translateY(-6px) rotate(4deg) scale(1); }
  60% { transform: translateY(0) rotate(0) scale(1); }
  82% { opacity: 1; transform: translateY(0) rotate(0) scale(1); }
  100% { opacity: 0; transform: translateY(4px) rotate(0) scale(0.96); }
}

@media (prefers-reduced-motion: reduce) {
  .manuscript .row span { animation: none; }
  .petal-layer, .drop-flower { display: none; }
  .seal.is-stamping { animation: none; }
}
</style>
</head>
<body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true" focusable="false">
  <defs>
    <radialGradient id="petalFill" cx="50%" cy="100%" r="100%">
      <stop offset="0" stop-color="#6E0820"/>
      <stop offset="0.4" stop-color="#B81836"/>
      <stop offset="0.8" stop-color="#D93453"/>
      <stop offset="1" stop-color="#EC6A82"/>
    </radialGradient>
    <linearGradient id="petalSheen" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#fff" stop-opacity="0.38"/>
      <stop offset="0.45" stop-color="#fff" stop-opacity="0"/>
    </linearGradient>
    <path id="petalPath" d="M20 43 C 8 36, 1 24, 3 13 C 5 4, 13 1, 20 6 C 27 1, 35 4, 37 13 C 39 24, 32 36, 20 43 Z"/>
    <symbol id="petal" viewBox="0 0 40 44">
      <use href="#petalPath" fill="url(#petalFill)"/>
      <use href="#petalPath" fill="url(#petalSheen)"/>
      <path d="M20 40 C 19.5 30, 19.5 18, 20 9 M20 33 C 15 27, 11 21, 8.5 14 M20 33 C 25 27, 29 21, 31.5 14" fill="none" stroke="#5A0618" stroke-opacity="0.2" stroke-width="0.8" stroke-linecap="round"/>
    </symbol>
    <symbol id="camellia" viewBox="-48 -48 96 96">
      <g transform="scale(1.02)">
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(0) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(72) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(144) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(216) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(288) translate(-20 -44)"/>
      </g>
      <g transform="scale(0.62)" opacity="0.95">
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(36) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(108) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(180) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(252) translate(-20 -44)"/>
        <use href="#petalPath" fill="url(#petalFill)" transform="rotate(324) translate(-20 -44)"/>
      </g>
      <circle r="10" fill="#F4E3A1"/>
      <g fill="#E3A812">
        <circle cx="0" cy="-7" r="2.2"/><circle cx="6.7" cy="-2.2" r="2.2"/><circle cx="4.1" cy="5.7" r="2.2"/>
        <circle cx="-4.1" cy="5.7" r="2.2"/><circle cx="-6.7" cy="-2.2" r="2.2"/><circle cx="0" cy="0" r="2.4"/>
      </g>
    </symbol>
  </defs>
</svg>

<main class="page">
  <h1 class="manuscript" aria-label="국어국문학과 우산 대여 사업">
    <span class="row" aria-hidden="true"><span style="--i:0">국</span><span style="--i:1">어</span><span style="--i:2">국</span><span style="--i:3">문</span><span style="--i:4">학</span><span style="--i:5">과</span><span></span><span></span></span>
    <span class="row" aria-hidden="true"><span style="--i:6">우</span><span style="--i:7">산</span><span></span><span style="--i:8">대</span><span style="--i:9">여</span><span></span><span style="--i:10">사</span><span style="--i:11">업</span></span>
    <span class="seal-slot" id="sealSlot" hidden><button type="button" class="seal" id="seal" aria-label="동백꽃 다시 보기"><span aria-hidden="true">冬</span><span aria-hidden="true">柏</span></button></span>
  </h1>
  <p class="lead">이름과 학번을 입력하고 우산을 고른 후, 대여/반납을 진행해주세요.</p>

  <div class="fields">
    <div class="field">
      <label for="student_name">이름</label>
      <input type="text" id="student_name" placeholder="홍길동" maxlength="{{ max_name_len }}" autocomplete="name">
    </div>
    <div class="field">
      <label for="student_id">학번</label>
      <input type="text" id="student_id" placeholder="10자리" inputmode="numeric" maxlength="10" autocomplete="off">
    </div>
  </div>

  <ul class="rules" aria-label="이용 안내">
    <li><strong>국어국문학과 재학생과 휴학생</strong>만 이용할 수 있습니다.</li>
    <li>반납 기한은 빌린 날로부터 <strong>{{ rent_days }}일</strong>입니다.</li>
    <li>분실, 파손, 기한 내 미반납 시 <strong>부담금</strong>이 청구될 수 있습니다.</li>
  </ul>

  <p class="count">빌릴 수 있는 우산 <b id="availCount">0</b>개</p>
  <div class="grid" id="grid" role="group" aria-label="우산 목록"></div>
  <ul class="legend">
    <li><i></i>빌릴 수 있음</li>
    <li><i class="sw-rented"></i>대여 중</li>
    <li><i class="sw-mine"></i>내가 빌린 우산</li>
    <li><i class="sw-broken"></i>분실/고장</li>
  </ul>

  <div class="bar">
    <div class="bar-text">
      <div class="bar-title" id="barTitle">우산을 고르세요</div>
      <div class="bar-note" id="barNote" role="status" aria-live="polite"></div>
    </div>
    <button class="bar-btn" id="barBtn" type="button" hidden>빌리기</button>
  </div>
</main>

<div class="idle" id="idle" role="dialog" aria-modal="true" aria-labelledby="idleTitle" aria-describedby="idleText" hidden>
  <div class="idle-box" id="idleBox" tabindex="-1">
    <p class="idle-title" id="idleTitle">QR 코드를 다시 찍어 주세요</p>
    <p class="idle-text" id="idleText">5분 동안 사용하지 않아, 개인정보 보호를 위해<br>입력한 이름과 학번을 지웠습니다.</p>
  </div>
</div>

<script>
const POLL_MS = 3000;
const $ = id => document.getElementById(id);
const gridEl = $('grid'), sidInput = $('student_id'), nameInput = $('student_name');
const barTitle = $('barTitle'), barNote = $('barNote'), barBtn = $('barBtn'), availEl = $('availCount');

const PAGE_TOKEN = {{ token | tojson }};   // QR로 들어올 때 받은 입장 토큰 (폐기되면 null)
const START_LOCKED = {{ locked | tojson }};
let umbrellas = {{ umbrellas | tojson }};
let selectedId = null;
let busy = false;
let flash = null;          // 대여/반납 결과 메시지 { text, tone }
let flashTimer = null;

const STATE_LABEL = { available: '빌릴 수 있음', rented: '대여 중', mine: '내가 빌린 우산', broken: '분실/고장' };

function getInputs() { return { sid: sidInput.value.trim(), name: nameInput.value.trim() }; }
function validSid(sid) { return /^[0-9]{4}304[0-9]{3}$/.test(sid); }
function isValid() { const { sid, name } = getInputs(); return validSid(sid) && name.length > 0; }
function cellState(u) { return u.status === 'rented' ? (u.mine ? 'mine' : 'rented') : u.status; }
function selectable(u) { const s = cellState(u); return s === 'available' || s === 'mine'; }
function selected() { return umbrellas.find(u => u.id === selectedId); }

function renderGrid() {
  umbrellas.forEach(u => {
    let cell = $('u-' + u.id);
    if (!cell) {
      cell = document.createElement('button');
      cell.type = 'button';
      cell.id = 'u-' + u.id;
      cell.className = 'cell';
      cell.textContent = u.id;
      cell.addEventListener('click', () => select(u.id));
      gridEl.appendChild(cell);
    }
    const state = cellState(u);
    cell.dataset.state = state;
    cell.disabled = !selectable(u);
    cell.classList.toggle('is-selected', u.id === selectedId);
    cell.setAttribute('aria-pressed', u.id === selectedId ? 'true' : 'false');
    cell.setAttribute('aria-label', u.id + '번 우산, ' + STATE_LABEL[state]);
  });
  availEl.textContent = umbrellas.filter(u => u.status === 'available').length;
}

function inputProblem() {
  const { sid, name } = getInputs();
  if (!name) return '이름을 입력하세요';
  if (!sid) return '학번을 입력하세요';
  if (!validSid(sid)) return '학번 10자리를 확인하세요';
  return '';
}

function renderBar() {
  const sel = selected();
  const problem = inputProblem();
  const { sid } = getInputs();
  sidInput.setAttribute('aria-invalid', sid.length === 10 && !validSid(sid) ? 'true' : 'false');

  if (sel) {
    const mode = cellState(sel) === 'mine' ? 'return' : 'rent';
    barTitle.textContent = sel.id + '번 우산';
    barBtn.hidden = false;
    barBtn.dataset.mode = mode;
    barBtn.textContent = busy ? '처리 중' : (mode === 'return' ? '반납하기' : '빌리기');
    barBtn.disabled = busy || !!problem;
  } else {
    barTitle.textContent = '우산을 고르세요';
    barBtn.hidden = true;
  }

  if (flash) {
    barNote.textContent = flash.text;
    barNote.dataset.tone = flash.tone;
  } else {
    barNote.textContent = sel ? problem : '';
    barNote.dataset.tone = '';
  }
}

function update() {
  const sel = selected();
  if (sel && !selectable(sel)) selectedId = null;
  renderGrid();
  renderBar();
}

function select(id) {
  selectedId = selectedId === id ? null : id;
  flash = null;
  update();
}

function showFlash(text, tone) {
  flash = { text, tone };
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => { flash = null; renderBar(); }, 4000);
}

async function refresh() {
  if (expired) return;
  try {
    const { sid, name } = getInputs();
    const active = activeSinceSync;
    activeSinceSync = false;
    const res = await fetch('/u/status', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ t: PAGE_TOKEN, active, student_id: sid, student_name: name })
    });
    const data = await res.json();
    if (expired) return;  // 기다리는 사이 만료됐으면 무시
    if (data.expired) { expire(EXPIRED_TEXT); return; }  // 서버에서 토큰이 폐기됨 (서버 재시작 등)
    umbrellas = data.umbrellas;
    update();
    handleSpecial(data.special, sid + '|' + name);
  } catch (e) {}
}

barBtn.addEventListener('click', async () => {
  const sel = selected();
  if (!sel || busy || !isValid()) return;
  const action = barBtn.dataset.mode;
  const { sid, name } = getInputs();
  busy = true;
  renderBar();
  let tokenExpired = false;
  try {
    const res = await fetch('/u/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ t: PAGE_TOKEN, action, id: sel.id, student_id: sid, student_name: name })
    });
    const data = await res.json();
    tokenExpired = !!data.expired;
    showFlash(data.msg || '', data.ok ? 'ok' : 'err');
    if (data.ok) selectedId = null;
    if (data.ok && data.bloom) dropFlower(sel.id);
  } catch (e) {
    showFlash('연결이 끊겼습니다. 다시 시도하세요.', 'err');
  }
  busy = false;
  if (tokenExpired) { expire(EXPIRED_TEXT); return; }
  await refresh();
});

let inputTimer = null;
function onInput() {
  flash = null;
  renderBar();
  clearTimeout(inputTimer);
  inputTimer = setTimeout(refresh, 400);  // 입력이 바뀌면 본인 우산 여부 다시 확인
}
sidInput.addEventListener('input', onInput);
nameInput.addEventListener('input', onInput);

// ---- 이스터에그: 특정 학번+이름이면 동백이 흩날림 ----
let specialKey = null;  // 이미 보여준 입력값 (같은 입력에 반복 재생 방지)

const sealSlot = $('sealSlot'), sealBtn = $('seal');

// 그날 첫 번째일 때만 꽃잎이 흩날림. 이 기기에는 '마지막으로 본 날짜'만 저장 (이름/학번은 저장 안 함)
const BLOOM_DAY_KEY = 'camellia-bloom-day';
function todayStr() {
  const d = new Date();
  return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate();
}
function firstBloomToday() {
  try {
    if (localStorage.getItem(BLOOM_DAY_KEY) === todayStr()) return false;
    localStorage.setItem(BLOOM_DAY_KEY, todayStr());
  } catch (e) {}  // 저장소를 못 쓰는 브라우저면 매번 첫 번째로 취급
  return true;
}

function showSeal() {
  sealSlot.hidden = false;
  sealBtn.classList.remove('is-stamping');
  void sealBtn.offsetWidth;  // 애니메이션 다시 시작
  sealBtn.classList.add('is-stamping');
}
function hideSeal() {
  sealSlot.hidden = true;
  sealBtn.classList.remove('is-stamping');
}
sealBtn.addEventListener('click', () => bloom());

function handleSpecial(special, key) {
  if (!special) {
    specialKey = null;
    hideSeal();
    return;
  }
  if (specialKey === key) return;
  specialKey = key;
  if (firstBloomToday()) {
    bloom();
    setTimeout(() => { if (specialKey === key) showSeal(); }, 2600);  // 꽃잎이 내려앉을 즈음 낙관
  } else {
    showSeal();
  }
}

// 제때 반납한 우산 칸에 동백 한 송이
function dropFlower(uid) {
  const cell = $('u-' + uid);
  if (!cell) return;
  const r = cell.getBoundingClientRect();
  const size = r.width * 0.78;
  const f = document.createElement('div');
  f.className = 'drop-flower';
  f.style.left = (r.left + (r.width - size) / 2) + 'px';
  f.style.top = (r.top + (r.height - size) / 2) + 'px';
  f.style.width = size + 'px';
  f.style.height = size + 'px';
  f.appendChild(makeSymbol('camellia', '0 0 96 96'));
  f.addEventListener('animationend', () => f.remove());
  document.body.appendChild(f);
}

const SVG_NS = 'http://www.w3.org/2000/svg';
function rand(min, max) { return min + Math.random() * (max - min); }

function makeSymbol(id, viewBox) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', viewBox);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(SVG_NS, 'use');
  use.setAttribute('href', '#' + id);
  svg.appendChild(use);
  return svg;
}

function spawn(layer, opts) {
  const p = document.createElement('div');
  p.className = 'petal' + (opts.cls ? ' ' + opts.cls : '');
  const vars = {
    '--x': rand(-8, 100) + 'vw',
    '--dx': rand(-60, 180) + 'px',           // 바람은 대체로 오른쪽으로
    '--size': opts.size + 'px',
    '--dur': opts.dur + 's',
    '--delay': rand(0, opts.spread) + 's',
    '--sway': rand(1.4, 2.8) + 's',
    '--amp': rand(10, 34) + 'px',
    '--spin': rand(2.2, 4.8) + 's',
    '--r0': rand(0, 360) + 'deg',
    '--ax': rand(-1, 1).toFixed(2)
  };
  Object.entries(vars).forEach(([k, v]) => p.style.setProperty(k, v));
  const sway = document.createElement('div');
  sway.className = 'petal-sway';
  sway.appendChild(opts.flower ? makeSymbol('camellia', '0 0 96 96') : makeSymbol('petal', '0 0 40 44'));
  p.appendChild(sway);
  p.addEventListener('animationend', e => { if (e.target === p) p.remove(); });
  layer.appendChild(p);
}

function bloom() {
  let layer = document.querySelector('.petal-layer');
  if (!layer) {
    layer = document.createElement('div');
    layer.className = 'petal-layer';
    document.body.appendChild(layer);
  }
  for (let i = 0; i < 40; i++) {
    const r = Math.random();
    if (r < 0.2) spawn(layer, { cls: 'is-near', size: rand(26, 36), dur: rand(4.2, 5.8), spread: 3.5 });
    else if (r < 0.45) spawn(layer, { cls: 'is-far', size: rand(9, 13), dur: rand(8, 11), spread: 4.5 });
    else spawn(layer, { size: rand(14, 22), dur: rand(6, 8.5), spread: 4 });
  }
  // 동백은 꽃째로 떨어진다
  for (let i = 0; i < 3; i++) {
    spawn(layer, { cls: 'is-flower', flower: true, size: rand(40, 52), dur: rand(6.5, 8), spread: 2.5 });
  }
}

// ---- 5분 동안 조작이 없으면 입력을 지우고 화면을 잠금 (개인정보 보호) ----
// 다시 쓰려면 QR을 다시 찍어 페이지를 새로 열어야 함
// 이름/학번은 메모리에만 있고 브라우저 저장소에는 남기지 않음
const IDLE_MS = 5 * 60 * 1000;
const idleEl = $('idle'), mainEl = document.querySelector('main');
let lastActivity = Date.now();
let activeSinceSync = false;   // 마지막 서버 요청 이후 조작이 있었는지 → 서버 토큰 만료 연장
let expired = false;
let pollTimer = null;

function startPolling() {
  clearInterval(pollTimer);
  pollTimer = setInterval(refresh, POLL_MS);
}

function markActive() {
  if (expired) return;
  lastActivity = Date.now();
  activeSinceSync = true;
}
['pointerdown', 'keydown', 'input', 'scroll', 'touchstart'].forEach(ev =>
  window.addEventListener(ev, markActive, { passive: true, capture: true }));

// 5분 미사용이 아니라 접속 자체가 만료된 경우(새로고침, 서버 재시작 등)에 쓰는 문구
const EXPIRED_TEXT = '접속이 만료되어, 개인정보 보호를 위해 입력한 이름과 학번을 지웠습니다.';

function expire(text) {
  if (expired) return;
  if (busy && !text) return;  // 대여/반납 처리 중이면 끝난 뒤에 다시 확인
  expired = true;
  if (text) $('idleText').textContent = text;
  clearInterval(pollTimer);
  clearTimeout(inputTimer);
  nameInput.value = '';
  sidInput.value = '';
  selectedId = null;
  flash = null;
  specialKey = null;
  hideSeal();
  update();
  const petals = document.querySelector('.petal-layer');
  if (petals) petals.remove();
  document.querySelectorAll('.drop-flower').forEach(f => f.remove());
  mainEl.inert = true;
  idleEl.hidden = false;
  $('idleBox').focus();
  // 서버에도 알려 토큰을 바로 폐기 → 새로고침해도 다시 못 들어옴
  if (PAGE_TOKEN) {
    fetch('/u/expire', {
      method: 'POST', keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ t: PAGE_TOKEN })
    }).catch(() => {});
  }
}

function checkIdle() {
  if (!expired && Date.now() - lastActivity >= IDLE_MS) expire();
}
setInterval(checkIdle, 15000);
// 휴대폰 화면이 꺼졌다 켜지면 타이머가 늦게 돌 수 있어 바로 확인
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkIdle(); });
// 뒤로가기로 브라우저가 저장해 둔 화면을 되살린 경우에도 확인
window.addEventListener('pageshow', e => { if (e.persisted) { checkIdle(); refresh(); } });

if (START_LOCKED) {
  // 폐기된 토큰으로 새로고침/재접속 → 처음부터 잠금 화면
  expire(EXPIRED_TEXT);
} else {
  update();
  startPolling();
}
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return redirect("/u/all")


@app.route("/u/all")
def all_umbrellas():
    token = request.args.get("t")
    if token is None:
        # QR로 처음 들어옴 → 새 입장 토큰을 붙인 주소로 이동
        return no_cache(redirect("/u/all?t=" + issue_page_token(), code=302))
    # 새로고침도 사용자 조작으로 보고 연장. 폐기·만료된 토큰이면 잠금 화면만 보여줌
    locked = not check_page_token(token, touch=True)
    return no_cache(make_response(render_template_string(
        STUDENT_HTML,
        umbrellas=[] if locked else public_umbrellas(),
        token=None if locked else token,
        locked=locked,
        rent_days=RENT_DAYS,
        max_name_len=MAX_NAME_LEN,
    )))


# ------------------
# 페이지: 관리자
# ------------------
ADMIN_HEAD = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#4a90e2">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="우산관리">
<link rel="manifest" href="/static/manifest.json">
<link rel="apple-touch-icon" href="/static/icon-192.png">
<title>우산 관리자</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: 'Segoe UI', Arial, sans-serif; background: #f5f6fa; color: #333; }
.wrap { max-width: 700px; margin: 40px auto; background: #fff; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,0.08); padding: 32px; }
.top { display: flex; align-items: center; justify-content: space-between; margin-bottom: 24px; }
h1 { font-size: 22px; font-weight: 700; }
.umbrella-list { display: flex; flex-direction: column; gap: 8px; }
.umbrella-item { display: flex; align-items: center; justify-content: space-between; padding: 10px 14px; border-radius: 8px; background: #f9f9f9; border: 1px solid #eee; }
.umbrella-item .label { font-size: 14px; font-weight: 500; }
.umbrella-item .info { font-size: 13px; color: #555; margin-left: 8px; }
.btn-broken, .btn-recover, .btn-plain { padding: 6px 14px; background: #fff; border-radius: 6px; font-size: 13px; cursor: pointer; white-space: nowrap; }
.btn-broken { color: #e74c3c; border: 1px solid #e74c3c; }
.btn-broken:hover { background: #e74c3c; color: #fff; }
.btn-recover { color: #27ae60; border: 1px solid #27ae60; }
.btn-recover:hover { background: #27ae60; color: #fff; }
.btn-plain { color: #666; border: 1px solid #ccc; }
button:disabled { opacity: 0.4; cursor: not-allowed; }
.login input { width: 100%; padding: 12px 14px; border: 1px solid #ddd; border-radius: 8px; font-size: 16px; margin-bottom: 12px; }
.login button { width: 100%; padding: 12px; background: #4a90e2; color: #fff; border: none; border-radius: 8px; font-size: 16px; cursor: pointer; }
.error { color: #e74c3c; font-size: 13px; margin-bottom: 12px; }
@media (max-width: 768px) {
  .wrap { margin: 0; border-radius: 0; box-shadow: none; padding: 20px; }
  .btn-broken, .btn-recover { font-size: 12px; padding: 5px 10px; }
}
</style>
</head>
<body>
"""

ADMIN_LOGIN_HTML = ADMIN_HEAD + """
<div class="wrap login">
  <h1 style="margin-bottom:20px;">🔧 관리자 로그인</h1>
  {% if not configured %}<p class="error">ADMIN_PASSWORD 환경변수가 설정되지 않았습니다.</p>{% endif %}
  {% if error == 'locked' %}<p class="error">로그인 시도가 너무 많습니다. 10분 후 다시 시도해주세요.</p>
  {% elif error %}<p class="error">비밀번호가 올바르지 않습니다.</p>{% endif %}
  <form method="post" action="/admin/login">
    <input type="password" name="password" placeholder="비밀번호" autocomplete="current-password" autofocus>
    <button type="submit">로그인</button>
  </form>
</div>
</body>
</html>
"""

ADMIN_HTML = ADMIN_HEAD + """
<div class="wrap">
  <div class="top">
    <h1>🔧 관리자 페이지</h1>
    <form method="post" action="/admin/logout"><button class="btn-plain" type="submit">로그아웃</button></form>
  </div>
  <div class="umbrella-list" id="list"></div>
</div>
<script>
const INITIAL = {{ umbrellas | tojson }};
const POLL_MS = 3000;
const listEl = document.getElementById('list');

function infoText(u) {
  if (u.status === 'rented') {
    return '🔴 ' + (u.student_name || '') + ' / ' + (u.student_id || '') + (u.rented_at ? ' (' + u.rented_at + ')' : '');
  }
  return u.status === 'broken' ? '🟡 분실/고장' : '🟢 사용 가능';
}

function ensureItem(id) {
  let item = document.getElementById('item-' + id);
  if (item) return item;
  item = document.createElement('div');
  item.className = 'umbrella-item';
  item.id = 'item-' + id;
  const left = document.createElement('div');
  const label = document.createElement('span');
  label.className = 'label';
  label.textContent = id + '번 우산';
  const info = document.createElement('span');
  info.className = 'info';
  left.append(label, info);
  const btns = document.createElement('div');
  btns.className = 'btns';
  item.append(left, btns);
  listEl.appendChild(item);
  return item;
}

function render(umbrellas) {
  umbrellas.forEach(u => {
    const item = ensureItem(u.id);
    const key = [u.status, u.student_id, u.student_name, u.rented_at].join('|');
    if (item.dataset.key === key) return;
    item.dataset.key = key;
    item.querySelector('.info').textContent = infoText(u);
    const b = document.createElement('button');
    const action = u.status === 'broken' ? 'recover' : 'broken';
    b.className = action === 'recover' ? 'btn-recover' : 'btn-broken';
    b.textContent = action === 'recover' ? '복구' : '분실/고장 처리';
    b.onclick = () => doAction(u.id, action, b);
    item.querySelector('.btns').replaceChildren(b);
  });
}

async function refresh() {
  try {
    const res = await fetch('/admin/status');
    if (res.status === 401) { location.reload(); return; }
    render((await res.json()).umbrellas);
  } catch (e) {}
}

async function doAction(id, action, btn) {
  if (action === 'broken' && !confirm(id + '번 우산을 분실/고장 처리할까요?')) return;
  btn.disabled = true;
  try {
    const res = await fetch('/admin/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, action })
    });
    if (!res.ok) alert('처리 실패');
  } catch (e) {
    alert('네트워크 오류');
  }
  btn.disabled = false;
  await refresh();
}

render(INITIAL);
setInterval(refresh, POLL_MS);

// PWA + 푸시 구독
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' }).then(async reg => {
    reg.update();
    if (!('PushManager' in window)) return;
    if (await Notification.requestPermission() !== 'granted') return;
    try {
      const vapidRes = await fetch('/push/vapid-public-key');
      if (!vapidRes.ok) return;  // 서버에 푸시 키 미설정
      const vapidKey = await vapidRes.text();
      const base64 = (vapidKey + '='.repeat((4 - vapidKey.length % 4) % 4)).replace(/-/g, '+').replace(/_/g, '/');
      const keyArray = Uint8Array.from(atob(base64), c => c.charCodeAt(0));

      // 키가 바뀌었을 수 있으므로 기존 구독 해제 후 재구독
      const existing = await reg.pushManager.getSubscription();
      if (existing) await existing.unsubscribe();
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyArray });
      await fetch('/push/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(sub.toJSON())
      });
    } catch (e) {
      console.log('[Push] 구독 실패:', e);
    }
  }).catch(e => console.log('[SW] 등록 실패:', e));
}
</script>
</body>
</html>
"""


@app.route("/admin")
def admin_page():
    if not is_admin():
        html = render_template_string(ADMIN_LOGIN_HTML,
                                      error=request.args.get("error"),
                                      configured=bool(ADMIN_PASSWORD))
    else:
        html = render_template_string(ADMIN_HTML, umbrellas=admin_umbrellas())
    return no_cache(make_response(html))


# ------------------
if __name__ == "__main__":
    app.run(debug=True)
