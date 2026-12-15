# 국어국문학과 우산 대여 사업

국어국문학과 우산 대여 웹앱 (Flask + PostgreSQL, Render 배포).

## 페이지

| 경로 | 설명 |
|---|---|
| `/u/all` | 학생용 대여/반납 페이지 (QR 주소). 들어올 때마다 입장 토큰을 붙인 주소(`/u/all?t=...`)로 이동하고, 5분 동안 조작이 없으면 토큰이 폐기되어 QR을 다시 찍어야 함. 토큰은 서버 메모리에만 있어 gunicorn 워커는 1개로 고정 |
| `/admin` | 관리자 페이지 (로그인, PWA 설치·푸시 알림 지원) |
| `/health` | UptimeRobot 헬스체크. 매일 KST 09:30 이후 첫 호출 때 연체 알림 전송 |

## 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `DATABASE_URL` | O | PostgreSQL 접속 주소 |
| `ADMIN_PASSWORD` | O | 관리자 비밀번호 |
| `SECRET_KEY` | O | 로그인 세션 서명 키 (없으면 재시작마다 재로그인) |
| `VAPID_PRIVATE_KEY` | | 웹 푸시 개인키 (없으면 푸시 꺼짐) |
| `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID` | | 디스코드 알림 (없으면 꺼짐) |
| `EASTER_EGG_STUDENTS` | | 동백꽃잎 이스터에그 대상. `학번:이름` 을 쉼표로 구분 (예: `2024304001:홍길동,2024304002:김철수`) |

키 생성:

```
python -c "import secrets; print(secrets.token_hex(32))"
python -c "import base64; from cryptography.hazmat.primitives.asymmetric import ec; k=ec.generate_private_key(ec.SECP256R1()); print(base64.urlsafe_b64encode(k.private_numbers().private_value.to_bytes(32,'big')).rstrip(b'=').decode())"
```

첫 줄은 `SECRET_KEY`, 둘째 줄은 `VAPID_PRIVATE_KEY`용입니다. VAPID 공개키는 개인키에서 자동으로 계산됩니다.
