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
        overdue_days = (today - rented_kst.date()).days - RENT_DAYS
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
# 학생: 상태 조회 / 대여 / 반납
# ------------------
def _student_inputs(data):
    sid = str(data.get("student_id") or "").strip()
    name = str(data.get("student_name") or "").strip()
    return sid, name


@app.route("/u/status", methods=["GET", "POST"])
def umbrella_status():
    # POST로 본인 학번/이름을 보내면 본인 대여 우산에 mine=True 표시 (개인정보는 응답에 포함 안 함)
    data = (request.get_json(silent=True) or {}) if request.method == "POST" else {}
    sid, name = _student_inputs(data)
    if not (valid_student_id(sid) and name):
        sid, name = None, None
    return no_cache(jsonify({"umbrellas": public_umbrellas(sid, name)}))


@app.route("/u/action", methods=["POST"])
def umbrella_action():
    data = request.get_json(silent=True) or {}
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
                    msg = f"더 이상 대여 불가 ({MAX_RENT_PER_STUDENT}개 제한)"
                else:
                    msg = "이미 대여 중이거나 대여할 수 없는 우산입니다."
                return jsonify({"ok": False, "msg": msg})
            conn.commit()
            refresh_cache()
            notify(f"🟢 [대여] {student_name} / {student_id} → {uid}번 우산",
                   "🌂 우산 대여", f"{student_name} / {uid}번 우산 대여")
            return jsonify({"ok": True, "msg": f"{uid}번 우산 대여 완료"})

        if action == "return":
            cur.execute("""
                UPDATE umbrellas
                SET status='available', student_id=NULL, student_name=NULL, rented_at=NULL
                WHERE id=%s AND status='rented' AND student_id=%s AND student_name=%s
            """, (uid, student_id, student_name))
            if cur.rowcount == 0:
                conn.rollback()
                return jsonify({"ok": False, "msg": "본인이 대여한 우산만 반납 가능합니다."})
            conn.commit()
            refresh_cache()
            notify(f"🔴 [반납] {student_name} / {student_id} → {uid}번 우산",
                   "🌂 우산 반납", f"{student_name} / {uid}번 우산 반납")
            return jsonify({"ok": True, "msg": f"{uid}번 우산 반납 완료"})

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
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>동백 우산 대여</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Noto+Sans+KR:wght@400;500;700&display=swap');
* { box-sizing: border-box; margin: 0; padding: 0; }
html { font-size: 18px; }
html, body { width: 100%; overflow-x: hidden; }
body { font-family: 'Noto Sans KR', sans-serif; background: #fff; color: #222; -webkit-text-size-adjust: none; text-size-adjust: none; }
.wrap { width: 100%; background: #fff; min-height: 100vh; padding: 24px 16px 40px; }
h1 { font-size: 1.5rem; font-weight: 700; margin-bottom: 6px; }
.subtitle { font-size: 0.85rem; color: #888; margin-bottom: 20px; }
.input-row { display: flex; flex-direction: column; gap: 10px; margin-bottom: 8px; }
.input-row input { width: 100%; padding: 14px 16px; border: 1.5px solid #ddd; border-radius: 10px; font-size: 1rem; outline: none; transition: border 0.2s; font-family: 'Noto Sans KR', sans-serif; }
.input-row input:focus { border-color: #4a90e2; }
.hint { font-size: 0.78rem; color: #aaa; margin-bottom: 14px; }
.notice-box { background: #f8f9fb; border: 1.5px solid #dce1ea; border-radius: 10px; padding: 14px 16px; margin-bottom: 20px; }
.notice-box .notice-title { font-size: 0.82rem; font-weight: 700; color: #555; margin-bottom: 8px; letter-spacing: 0.3px; }
.notice-box ol { padding-left: 18px; display: flex; flex-direction: column; gap: 6px; }
.notice-box ol li { font-size: 0.8rem; color: #666; line-height: 1.5; }
.msg { font-size: 0.85rem; color: #e74c3c; min-height: 20px; margin-bottom: 16px; font-weight: 500; }
.umbrella-list { display: flex; flex-direction: column; gap: 10px; margin-top: 16px; }
.umbrella-item { display: flex; align-items: center; justify-content: space-between; padding: 14px 16px; border-radius: 12px; background: #f8f9fb; border: 1.5px solid #eee; }
.umbrella-item .label { font-size: 1rem; font-weight: 600; }
.umbrella-item .status { font-size: 0.85rem; color: #888; margin-left: 8px; }
.btn-rent { padding: 12px 18px; background: #4a90e2; color: #fff; border: none; border-radius: 8px; font-size: 0.9rem; font-weight: 600; cursor: pointer; min-width: 72px; font-family: 'Noto Sans KR', sans-serif; }
.btn-rent:disabled { background: #c8d6e5; cursor: not-allowed; }
.btn-return { padding: 12px 18px; background: #fff; color: #e74c3c; border: 1.5px solid #e74c3c; border-radius: 8px; font-size: 0.9rem; font-weight: 600; cursor: pointer; min-width: 72px; font-family: 'Noto Sans KR', sans-serif; }
.btn-return:disabled { color: #ccc; border-color: #ddd; cursor: not-allowed; }
</style>
</head>
<body>
<div class="wrap">
  <h1>🌂 동백 우산 대여</h1>
  <div class="subtitle">이름과 학번을 입력 후 대여/반납해주세요</div>
  <p class="msg" id="msgBox"></p>
  <div class="input-row">
    <input type="text" id="student_name" placeholder="이름" maxlength="{{ max_name_len }}" autocomplete="name">
    <input type="text" id="student_id" placeholder="학번 (10자리)" inputmode="numeric" maxlength="10">
  </div>
  <div class="hint">학번 형식: 10자리 숫자</div>
  <div class="notice-box">
    <div class="notice-title">📢 공지사항📢</div>
    <ol>
      <li>본 사업은 <strong>국어국문학과 재학생 및 휴학생</strong>만<br>참여 가능합니다.</li>
      <li>반납 기한은 대여일로부터 <strong>{{ rent_days }}일</strong>입니다.</li>
      <li>기한 내 미반납 시, 분실, 파손 시 <strong>부담금</strong>이<br>청구될 수 있습니다.</li>
    </ol>
  </div>
  <div class="umbrella-list" id="list"></div>
</div>

<script>
const INITIAL = {{ umbrellas | tojson }};
const POLL_MS = 3000;
const STATUS_LABEL = { available: '🟢 사용 가능', broken: '🟡 분실/고장', rented: '🔴 대여 중' };

const listEl = document.getElementById('list');
const sidInput = document.getElementById('student_id');
const nameInput = document.getElementById('student_name');
const msgBox = document.getElementById('msgBox');

function getInputs() {
  return { sid: sidInput.value.trim(), name: nameInput.value.trim() };
}
function isValid() {
  const { sid, name } = getInputs();
  return /^\\d{4}304\\d{3}$/.test(sid) && name.length > 0;
}

// 항목 생성 (텍스트는 모두 textContent로 → HTML 주입 불가)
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
  const status = document.createElement('span');
  status.className = 'status';
  left.append(label, status);
  const btns = document.createElement('div');
  btns.className = 'btns';
  item.append(left, btns);
  listEl.appendChild(item);
  return item;
}

function makeButton(u) {
  const b = document.createElement('button');
  if (u.status === 'available') {
    b.className = 'btn-rent';
    b.textContent = '대여';
    b.onclick = () => doAction('rent', u.id, b);
  } else if (u.status === 'broken') {
    b.className = 'btn-rent';
    b.textContent = '분실/고장';
    b.dataset.locked = '1';
    b.disabled = true;
  } else {
    b.className = 'btn-return';
    b.textContent = '반납';
    if (!u.mine) b.dataset.locked = '1';
    b.onclick = () => doAction('return', u.id, b);
  }
  return b;
}

function render(umbrellas) {
  umbrellas.forEach(u => {
    const item = ensureItem(u.id);
    const key = u.status + (u.mine ? ':mine' : '');
    if (item.dataset.key === key) return;
    item.dataset.key = key;
    item.querySelector('.status').textContent = STATUS_LABEL[u.status] || u.status;
    item.querySelector('.btns').replaceChildren(makeButton(u));
  });
  updateButtons();
}

function updateButtons() {
  const valid = isValid();
  listEl.querySelectorAll('button').forEach(b => {
    b.disabled = !valid || b.dataset.locked === '1' || b.dataset.busy === '1';
  });
}

async function refresh() {
  try {
    const { sid, name } = getInputs();
    const res = await fetch('/u/status', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ student_id: sid, student_name: name })
    });
    render((await res.json()).umbrellas);
  } catch (e) {}
}

async function doAction(action, id, btn) {
  if (!isValid()) return;
  const { sid, name } = getInputs();
  btn.dataset.busy = '1';
  updateButtons();
  try {
    const res = await fetch('/u/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, id, student_id: sid, student_name: name })
    });
    const data = await res.json();
    msgBox.textContent = data.msg || '';
  } catch (e) {
    msgBox.textContent = '네트워크 오류. 다시 시도해주세요.';
  }
  delete btn.dataset.busy;
  await refresh();
}

let inputTimer = null;
function onInput() {
  updateButtons();
  clearTimeout(inputTimer);
  inputTimer = setTimeout(refresh, 400);  // 입력이 바뀌면 본인 우산 여부 다시 확인
}
sidInput.addEventListener('input', onInput);
nameInput.addEventListener('input', onInput);

render(INITIAL);
setInterval(refresh, POLL_MS);
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return redirect("/u/all")


@app.route("/u/all")
def all_umbrellas():
    return no_cache(make_response(render_template_string(
        STUDENT_HTML,
        umbrellas=public_umbrellas(),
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
