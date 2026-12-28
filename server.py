#!/usr/bin/env python3
"""SKFACEIT online — matchmaking + registration with email confirm."""
from __future__ import annotations
import json, time, uuid, threading, random, hashlib, hmac, os, smtplib, secrets, base64, re, mimetypes
from email.message import EmailMessage
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

PORT = int(os.environ.get("PORT", "3000"))
# 0.0.0.0 — доступен из сети / на хостинге; для локалки тоже ок
HOST = os.environ.get("HOST", "0.0.0.0")
PUBLIC = Path(__file__).parent / "public"
DATA = Path(__file__).parent / "data"
DATA.mkdir(exist_ok=True)
UPLOADS = DATA / "match_uploads"
UPLOADS.mkdir(exist_ok=True)
AVATARS = DATA / "avatars"
AVATARS.mkdir(exist_ok=True)
USERS_FILE = DATA / "users.json"
FEATURES_FILE = DATA / "features.json"
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
ROOT = Path(__file__).parent
try:
    from PIL import Image
    import pytesseract
    import io
    try:
        pytesseract.get_tesseract_version()
        OCR_AVAILABLE = True
    except Exception:
        OCR_AVAILABLE = False
except Exception:
    OCR_AVAILABLE = False

def _load_smtp_config() -> dict:
    """Load SMTP from smtp.json (preferred) or environment variables."""
    # Prefer platform public URL (Render, Railway, Fly, …)
    public_guess = (
        os.environ.get("PUBLIC_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
        or os.environ.get("FLY_APP_NAME")
        or ""
    )
    if public_guess and not public_guess.startswith("http"):
        public_guess = "https://" + public_guess
    if not public_guess:
        public_guess = f"http://127.0.0.1:{PORT}"
    cfg = {
        "SMTP_HOST": "",
        "SMTP_PORT": 587,
        "SMTP_USER": "",
        "SMTP_PASS": "",
        "SMTP_FROM": "",
        "PUBLIC_URL": public_guess,
    }
    conf_path = ROOT / "smtp.json"
    if conf_path.exists():
        try:
            file_cfg = json.loads(conf_path.read_text(encoding="utf-8"))
            for k in cfg:
                if k in file_cfg and file_cfg[k] not in (None, ""):
                    cfg[k] = file_cfg[k]
            print(f"[smtp] loaded config from {conf_path}")
        except Exception as e:
            print(f"[smtp] failed to read smtp.json: {e}")
    for k in cfg:
        if k in os.environ and os.environ[k]:
            cfg[k] = os.environ[k]
    cfg["SMTP_PORT"] = int(cfg["SMTP_PORT"] or 587)
    if not cfg["SMTP_FROM"]:
        cfg["SMTP_FROM"] = cfg["SMTP_USER"] or "noreply@skfaceit.local"
    return cfg

_SMTP = _load_smtp_config()
SMTP_HOST = _SMTP["SMTP_HOST"]
SMTP_PORT = _SMTP["SMTP_PORT"]
SMTP_USER = _SMTP["SMTP_USER"]
SMTP_PASS = _SMTP["SMTP_PASS"]
SMTP_FROM = _SMTP["SMTP_FROM"]
PUBLIC_URL = _SMTP["PUBLIC_URL"]

MAPS_5V5 = ["Sandstone", "Province", "Rust", "Mirage", "Dust2", "Dune", "Breeze", "Prison", "Hanami"]
MAPS_2V2 = list(MAPS_5V5)
MAPS_1V1 = ["Block", "Bridge", "Cableway", "Pipeline", "Pool", "Temple", "Yard"]
MAPS_BY_MODE = {"1v1": MAPS_1V1, "2v2": MAPS_2V2, "5v5": MAPS_5V5}
MAPS = list(dict.fromkeys(MAPS_5V5 + MAPS_1V1))

# FACEIT-like ELO / Level system (no game-specific content)
# Start: 1000 ELO = Level 4
LEVEL_BANDS = [
    (1, 100, 500),
    (2, 501, 750),
    (3, 751, 900),
    (4, 901, 1050),
    (5, 1051, 1200),
    (6, 1201, 1350),
    (7, 1351, 1530),
    (8, 1531, 1750),
    (9, 1751, 2000),
    (10, 2001, 99999),
]
START_ELO = 1000


def elo_to_level(elo: int) -> int:
    elo = max(100, int(elo))
    for lvl, lo, hi in LEVEL_BANDS:
        if lo <= elo <= hi:
            return lvl
    return 10


def level_progress(elo: int) -> dict:
    """Progress inside current level band for UI bar."""
    elo = max(100, int(elo))
    lvl = elo_to_level(elo)
    lo, hi = 100, 500
    for l, a, b in LEVEL_BANDS:
        if l == lvl:
            lo, hi = a, b
            break
    if lvl >= 10:
        # open-ended: show full bar past 2001
        pct = 100
        need = 0
    else:
        span = max(1, hi - lo + 1)
        pct = int(min(100, max(0, (elo - lo) / span * 100)))
        need = max(0, hi + 1 - elo)
    return {"level": lvl, "elo": elo, "pct": pct, "need": need, "lo": lo, "hi": hi if lvl < 10 else None}




def expected_score(ra: float, rb: float) -> float:
    return 1.0 / (1.0 + 10 ** ((rb - ra) / 400.0))


def elo_delta(ra: int, rb: int, score: float, k: int = 24) -> int:
    """score: 1 win, 0 loss, 0.5 draw."""
    exp = expected_score(ra, rb)
    return int(round(k * (score - exp)))


def apply_match_result(lobby: dict, score_a: int, score_b: int) -> dict:
    """Apply only a mutually confirmed result. Never invent score or player stats."""
    mode = lobby.get("mode", "5v5")
    team_a = [p for p in lobby["players"] if p["team"] == "a" and not p.get("bot")]
    team_b = [p for p in lobby["players"] if p["team"] == "b" and not p.get("bot")]
    if not team_a or not team_b or score_a == score_b:
        raise ValueError("Для рейтингового результата нужны две команды и победитель")
    avg_a = sum(int(p.get("elo", START_ELO)) for p in team_a) / len(team_a)
    avg_b = sum(int(p.get("elo", START_ELO)) for p in team_b) / len(team_b)
    a_won = score_a > score_b
    result = {
        "map": lobby["map"], "mode": mode,
        "score_a": int(score_a), "score_b": int(score_b),
        "winner": "a" if a_won else "b", "players": [],
        "verified": True, "verified_at": now(),
    }
    users = load_users()
    for p in lobby["players"]:
        if p.get("bot"):
            continue
        nick = p["nick"]
        _, u = find_user(users, nick)
        if not u:
            continue
        on_a = p["team"] == "a"
        won = (on_a and a_won) or ((not on_a) and (not a_won))
        opp_avg = avg_b if on_a else avg_a
        my_elo = int(u.get("elo", START_ELO))
        d = elo_delta(my_elo, int(opp_avg), 1.0 if won else 0.0, k=28 if mode == "1v1" else 24)
        new_elo = max(100, my_elo + d)
        u["elo"] = new_elo
        u["season_elo"] = int(u.get("season_elo", my_elo)) + d
        u["season_matches"] = int(u.get("season_matches", 0)) + 1
        u["wins"] = int(u.get("wins", 0)) + (1 if won else 0)
        u["losses"] = int(u.get("losses", 0)) + (0 if won else 1)
        hist = u.get("history") or []
        hist.insert(0, {
            "r": "W" if won else "L", "m": lobby["map"],
            "s": f"{score_a}-{score_b}" if on_a else f"{score_b}-{score_a}",
            "kd": "—", "elo_d": d, "ts": now(),
            "match_id": lobby["id"], "verified": True,
        })
        u["history"] = hist[:30]
        if nick in clients:
            clients[nick]["elo"] = new_elo
        result["players"].append({
            "nick": nick, "team": p["team"], "won": won,
            "elo_before": my_elo, "elo_after": new_elo, "elo_delta": d,
        })
    save_users(users)
    lobby["result"] = result
    lobby["ended"] = True
    lobby["end_reason"] = "verified"
    lobby["match_status"] = "verified"
    lobby["chat"].append({"sys": True, "text": f"Результат подтверждён: {score_a}:{score_b}. ELO обновлён.", "ts": now()})
    for p in lobby["players"]:
        c = clients.get(p["nick"])
        if c:
            c["status"] = "idle"
    return result


def extract_score_from_image(image_bytes: bytes):
    """Best-effort OCR; ambiguous screenshots are sent for manual score entry."""
    if not OCR_AVAILABLE:
        return None, None, "OCR недоступен на сервере"
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img.thumbnail((2400, 2400))
        text = pytesseract.image_to_string(img, config="--psm 6")
        pairs = []
        for m in re.finditer(r"(?<!\d)(\d{1,2})\s*[-:–]\s*(\d{1,2})(?!\d)", text):
            a, b = int(m.group(1)), int(m.group(2))
            if 0 <= a <= 99 and 0 <= b <= 99 and a != b:
                pairs.append((a, b))
        unique = list(dict.fromkeys(pairs))
        if len(unique) == 1:
            return unique[0][0], unique[0][1], text[:1500]
        return None, None, text[:1500]
    except Exception as exc:
        return None, None, f"OCR error: {exc}"


def user_public(u: dict, email: str | None = None) -> dict:
    elo = int(u.get("elo", START_ELO))
    prog = level_progress(elo)
    wins = int(u.get("wins", 0))
    losses = int(u.get("losses", 0))
    hist = u.get("history") or []
    return {
        "nick": u.get("nick", "?"),
        "email": email,
        "standknife_id": u.get("standknife_id") or ("SK-" + hashlib.sha256(u.get("nick", "?").lower().encode()).hexdigest()[:8].upper()),
        "avatar_url": ("/api/avatar?nick=" + u.get("nick", "")) if (AVATARS / (hashlib.sha256(u.get("nick", "?").lower().encode()).hexdigest() + ".img")).exists() else "",
        "elo": elo,
        "level": prog["level"],
        "level_pct": prog["pct"],
        "level_need": prog["need"],
        "wins": wins,
        "losses": losses,
        "wl": f"{wins}-{losses}",
        "kd": round(float(u.get("kd", 1.0)), 2),
        "hs": round(float(u.get("hs", 40.0)), 1),
        "matches": wins + losses,
        "history": hist[:10],
        "division": division_for_elo(int(u.get("season_elo", elo))),
        "season_elo": int(u.get("season_elo", elo)),
        "season_matches": int(u.get("season_matches", 0)),
        "total_kills": int(u.get("total_kills", 0)),
        "total_deaths": int(u.get("total_deaths", 0)),
        "win_rate": round((wins / (wins + losses) * 100), 1) if wins + losses else 0,
        "team_id": u.get("team_id"),
        "friends_count": len(u.get("friends", [])),
    }



lock = threading.Lock()
clients: dict[str, dict] = {}
sessions: dict[str, dict] = {}
queue: list[str] = []
lobbies: dict[str, dict] = {}


def now() -> float:
    return time.time()


def load_users() -> dict:
    if not USERS_FILE.exists():
        return {}
    try:
        return json.loads(USERS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_users(users: dict) -> None:
    USERS_FILE.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")


def load_features() -> dict:
    if not FEATURES_FILE.exists():
        return {"teams": {}, "reports": [], "bans": {}, "season": {"id": 1, "name": "Season 1", "active": True, "started": now()}, "season_history": []}
    try:
        data = json.loads(FEATURES_FILE.read_text(encoding="utf-8"))
        data.setdefault("teams", {}); data.setdefault("reports", []); data.setdefault("bans", {})
        data.setdefault("season", {"id": 1, "name": "Season 1", "active": True, "started": now()})
        data.setdefault("season_history", [])
        return data
    except Exception:
        return {"teams": {}, "reports": [], "bans": {}, "season": {"id": 1, "name": "Season 1", "active": True, "started": now()}, "season_history": []}

def save_features(data: dict) -> None:
    tmp = FEATURES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(FEATURES_FILE)

def find_user(users: dict, nick: str):
    for email, user in users.items():
        if user.get("nick", "").lower() == nick.lower() and user.get("confirmed"):
            return email, user
    return None, None

def division_for_elo(elo: int) -> str:
    if elo >= 2001: return "Challenger"
    if elo >= 1751: return "Master"
    if elo >= 1531: return "Diamond"
    if elo >= 1201: return "Platinum"
    if elo >= 901: return "Gold"
    if elo >= 501: return "Silver"
    return "Bronze"

def is_banned(features: dict, nick: str) -> bool:
    ban = features.get("bans", {}).get(nick.lower())
    return bool(ban and (ban.get("until", 0) == 0 or ban.get("until", 0) > now()))

def hash_pass(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    dig = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return dig.hex(), salt


def verify_pass(password: str, salt: str, stored: str) -> bool:
    dig, _ = hash_pass(password, salt)
    return hmac.compare_digest(dig, stored)


def send_confirm_email(email: str, nick: str, token: str) -> bool:
    link = f"{PUBLIC_URL.rstrip('/')}/?confirm={token}"
    subject = "SKFACEIT — подтверждение регистрации"
    text_body = (
        f"Привет, {nick}!\n\n"
        f"Подтверди регистрацию на SKFACEIT:\n{link}\n\n"
        f"Ссылка действует для одного подтверждения.\n"
        f"Если это не ты — просто игнорируй письмо.\n"
    )
    html_body = f"""<!DOCTYPE html>
<html><body style="font-family:Arial,sans-serif;background:#0f0f13;color:#e8e8ed;padding:24px">
  <div style="max-width:480px;margin:0 auto;background:#1a1a24;border:1px solid #2a2a38;border-radius:12px;padding:28px">
    <div style="font-size:20px;font-weight:800;margin-bottom:8px"><span style="background:#ff5500;color:#fff;padding:4px 8px;border-radius:4px">SK</span> FACEIT</div>
    <p>Привет, <strong>{nick}</strong>!</p>
    <p>Подтверди регистрацию, чтобы войти в аккаунт:</p>
    <p style="text-align:center;margin:28px 0">
      <a href="{link}" style="background:#ff5500;color:#fff;text-decoration:none;padding:12px 24px;border-radius:8px;font-weight:700;display:inline-block">Подтвердить почту</a>
    </p>
    <p style="color:#8b8b9e;font-size:13px">Или открой ссылку:<br>{link}</p>
    <p style="color:#8b8b9e;font-size:12px">Если это не ты — просто игнорируй письмо.</p>
  </div>
</body></html>"""
    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        print("\n========== EMAIL (SMTP не настроен) ==========")
        print(f"To: {email}")
        print(f"Subject: {subject}")
        print(text_body)
        print("Создай файл smtp.json (см. smtp.json.example)")
        print("==============================================\n")
        return False

    msg = EmailMessage()
    msg["From"] = SMTP_FROM
    msg["To"] = email
    msg["Subject"] = subject
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        print(f"[mail] sent confirmation to {email}")
        return True
    except Exception as e:
        print(f"[mail] FAILED: {e}")
        print(f"[mail] fallback link for {email}: {link}")
        return False


# --- matchmaking (same as before) ---
def lobby_public(lobby: dict) -> dict:
    return {
        "id": lobby["id"],
        "map": lobby["map"],
        "mode": lobby["mode"],
        "endsAt": int(lobby["ends_at"] * 1000),
        "players": [
            {
                "id": p["id"],
                "nick": p["nick"],
                "elo": p["elo"],
                "team": p["team"],
                "ready": p["ready"],
                "bot": p["bot"],
            }
            for p in lobby["players"]
        ],
        "chat": lobby.get("chat", [])[-50:],
         "started": lobby.get("started", False),
        "match_status": lobby.get("match_status", "ready_check"),
        "started_at": lobby.get("started_at"),
        "submissions": lobby.get("submissions", {}),
        "game_instructions": lobby.get("game_instructions", ""),
        "ended": lobby.get("ended", False),
        "end_reason": lobby.get("end_reason"),
        "result": lobby.get("result"),
    }


def create_lobby(nicks: list[str], mode: str, selected_map: str | None = None) -> dict:
    need = 2 if mode == "1v1" else (4 if mode == "2v2" else 10)
    if len(nicks) != need or len(set(n.lower() for n in nicks)) != need:
        raise ValueError("Недостаточно уникальных реальных игроков")
    per_team = 1 if mode == "1v1" else (2 if mode == "2v2" else 5)
    ordered = sorted(nicks, key=lambda n: int(clients.get(n, {}).get("elo", START_ELO)), reverse=True)
    players = []
    # Snake split: distribute the strongest players across both sides.
    snake = []
    for i in range(per_team):
        snake.extend([i, 2 * per_team - 1 - i])
    for i, nick in enumerate(ordered):
        team = "a" if snake[i] % 2 == 0 else "b"
        players.append({
            "id": "h_" + nick, "nick": nick,
            "elo": int(clients.get(nick, {}).get("elo", START_ELO)),
            "team": team, "ready": False, "bot": False,
        })
    lid = "L" + uuid.uuid4().hex[:8]
    lobby = {
        "id": lid,
        "map": selected_map if selected_map in MAPS_BY_MODE.get(mode, MAPS_5V5) else random.choice(MAPS_BY_MODE.get(mode, MAPS_5V5)),
        "mode": mode, "players": players, "ends_at": now() + 120,
        "chat": [{"sys": True, "text": "Лобби создано. Подтвердите готовность.", "ts": now()}],
        "started": False, "started_at": None, "match_status": "ready_check",
        "submissions": {}, "ended": False, "end_reason": None,
        "game_instructions": "Откройте StandKnife, договоритесь в чате о создании комнаты и сыграйте выбранную карту. После матча загрузите скриншот итогового табло. Автозапуск самой игры не заявляется: публичный интеграционный API StandKnife в проекте не предоставлен.",
    }
    lobbies[lid] = lobby
    for nick in nicks:
        if nick in clients:
            clients[nick]["status"] = "lobby"
            clients[nick]["lobby_id"] = lid
    return lobby


def check_ready(lobby: dict):
    if lobby["ended"] or lobby["started"]:
        return
    if all(p["ready"] for p in lobby["players"]):
        lobby["started"] = True
        lobby["started_at"] = now()
        lobby["match_status"] = "in_game"
        lobby["chat"].append({"sys": True, "text": "Все готовы! Матч зарегистрирован. Запустите StandKnife и сыграйте.", "ts": now()})


def end_lobby(lobby: dict, reason: str):
    lobby["ended"] = True
    lobby["end_reason"] = reason
    for p in lobby["players"]:
        if p["bot"]:
            continue
        c = clients.get(p["nick"])
        if c:
            c["status"] = "idle"
            c["lobby_id"] = None


def try_matchmake():
    by_mode = {"5v5": [], "2v2": [], "1v1": []}
    for nick in list(queue):
        c = clients.get(nick)
        if not c or c["status"] != "queue":
            continue
        mode = c.get("mode", "5v5")
        if mode in by_mode:
            by_mode[mode].append(nick)
    new_queue = []
    for mode, lst in by_mode.items():
        need = 2 if mode == "1v1" else (4 if mode == "2v2" else 10)
        while len(lst) >= need:
            batch = lst[:need]
            lst = lst[need:]
            common = set(clients.get(batch[0], {}).get("maps", MAPS_BY_MODE[mode]))
            for player_nick in batch[1:]:
                common &= set(clients.get(player_nick, {}).get("maps", MAPS_BY_MODE[mode]))
            if not common:
                new_queue.extend(batch)
                continue
            create_lobby(batch, mode, random.choice(sorted(common)))
        new_queue.extend(lst)
    queue.clear()
    queue.extend(new_queue)


def touch(nick: str):
    if nick in clients:
        clients[nick]["last_seen"] = now()


def cleanup():
    while True:
        time.sleep(10)
        with lock:
            dead = [n for n, c in clients.items() if now() - c.get("last_seen", 0) > 30]
            expired_sessions = [t for t, v in sessions.items() if now() - v.get("last_seen", 0) > 60 * 60 * 24 * 30]
            for token in expired_sessions:
                sessions.pop(token, None)
            for n in dead:
                if n in queue:
                    queue.remove(n)
                lid = clients[n].get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    if not lob.get("started"):
                        lob["players"] = [p for p in lob["players"] if p["nick"] != n]
                    lob["chat"].append({"sys": True, "text": f"{n} отключился", "ts": now()})
                    if not lob["players"]:
                        end_lobby(lob, "empty")
                del clients[n]


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}")

    def _json(self, code: int, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length", 0))
        if n > 8 * 1024 * 1024:
            raise ValueError("Размер запроса превышает 8 МБ")
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            return self.api_get(parsed)
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/"):
            try:
                return self.api_post(parsed)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json(400, {"error": str(exc) or "Некорректный JSON"})
        self._json(404, {"error": "not found"})

    def api_get(self, parsed):
        qs = parse_qs(parsed.query)
        path = parsed.path
        with lock:
            if path in {"/api/me", "/api/community", "/api/state"}:
                token = (qs.get("token") or [""])[0]
                session = sessions.get(token)
                if not session:
                    return self._json(401, {"error": "Сессия истекла. Войди снова."})
                session["last_seen"] = now()
                requested_nick = (qs.get("nick") or [""])[0].strip()
                if requested_nick and requested_nick.lower() != session["nick"].lower():
                    return self._json(403, {"error": "Нельзя читать данные другого аккаунта"})
            if path == "/api/avatar":
                nick = (qs.get("nick") or [""])[0].strip()
                if not nick:
                    return self._json(400, {"error": "nick required"})
                avatar_file = AVATARS / (hashlib.sha256(nick.lower().encode()).hexdigest() + ".img")
                if not avatar_file.exists():
                    return self._json(404, {"error": "avatar not found"})
                raw = avatar_file.read_bytes()
                ext = avatar_file.read_text if False else None
                mime = "image/png" if raw.startswith(b"\x89PNG\r\n\x1a\n") else ("image/jpeg" if raw.startswith(b"\xff\xd8\xff") else "image/webp")
                self.send_response(200); self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=300")
                self.end_headers(); self.wfile.write(raw)
                return

            if path == "/api/health" or path == "/health":
                return self._json(200, {"ok": True, "service": "skfaceit-standknife", "ocr": OCR_AVAILABLE})

            if path == "/api/online":
                online = sum(1 for c in clients.values() if now() - c.get("last_seen", 0) < 15)
                return self._json(200, {"online": max(online, len(clients))})

            if path == "/api/leaderboard":
                users = load_users()
                rows = []
                for email, u in users.items():
                    if not u.get("confirmed"):
                        continue
                    pub = user_public(u)
                    rows.append(pub)
                rows.sort(key=lambda x: (-x["elo"], x["nick"].lower()))
                for i, r in enumerate(rows, 1):
                    r["rank"] = i
                    r["kd_s"] = f"{r['kd']:.2f}"
                    r["hs_s"] = f"{int(r['hs'])}%"
                return self._json(200, {"players": rows, "total": len(rows)})

            if path == "/api/me":
                nick = (qs.get("nick") or [""])[0].strip()
                users = load_users()
                for email, u in users.items():
                    if u.get("nick", "").lower() == nick.lower() and u.get("confirmed"):
                        return self._json(200, user_public(u, email))
                return self._json(404, {"error": "not found"})


            if path == "/api/maps":
                return self._json(200, {"maps": MAPS, "maps_by_mode": MAPS_BY_MODE, "modes": ["1v1", "2v2", "5v5"]})

            if path == "/api/community":
                nick = (qs.get("nick") or [""])[0].strip()
                users = load_users(); email, me = find_user(users, nick)
                if not me: return self._json(404, {"error": "Игрок не найден"})
                features = load_features()
                friends = []
                for friend in me.get("friends", []):
                    _, fu = find_user(users, friend)
                    if fu: friends.append(user_public(fu))
                requests = [n for n in me.get("friend_requests", []) if find_user(users, n)[1]]
                my_teams = [t for t in features["teams"].values() if nick.lower() in [x.lower() for x in t.get("members", [])]]
                invites = [t for t in features["teams"].values() if nick.lower() in [x.lower() for x in t.get("invites", [])]]
                season = features["season"]
                return self._json(200, {"friends": friends, "friend_requests": requests, "teams": my_teams, "team_invites": invites, "season": season, "division": division_for_elo(int(me.get("elo", START_ELO))), "maps": MAPS})

            if path == "/api/admin":
                key = (qs.get("key") or [""])[0]
                if not ADMIN_KEY or not hmac.compare_digest(key, ADMIN_KEY):
                    return self._json(403, {"error": "Доступ запрещён"})
                users = load_users(); features = load_features()
                rows = [user_public(u, em) for em, u in users.items() if u.get("confirmed")]
                rows.sort(key=lambda x: -x["elo"])
                disputed = [
                    {"id": lid, "map": lob.get("map"), "mode": lob.get("mode"), "submissions": lob.get("submissions", {})}
                    for lid, lob in lobbies.items() if lob.get("match_status") == "disputed"
                ]
                return self._json(200, {"players": rows, "reports": features["reports"], "bans": features["bans"], "season": features["season"], "disputed_matches": disputed})

            if path == "/api/confirm":
                token = (qs.get("token") or [""])[0].strip()
                users = load_users()
                found = None
                for email, u in users.items():
                    if u.get("confirm_token") == token:
                        found = email
                        break
                if not found:
                    return self._json(400, {"error": "Неверная или устаревшая ссылка"})
                users[found]["confirmed"] = True
                users[found]["confirm_token"] = None
                save_users(users)
                return self._json(200, {"ok": True, "nick": users[found]["nick"], "email": found})

            if path == "/api/match/screenshot":
                file_name = (qs.get("id") or [""])[0]
                if not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|webp)", file_name):
                    return self._json(400, {"error": "bad id"})
                file_path = UPLOADS / file_name
                if not file_path.exists():
                    return self._json(404, {"error": "not found"})
                raw = file_path.read_bytes()
                mime = mimetypes.guess_type(file_name)[0] or "application/octet-stream"
                self.send_response(200); self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers(); self.wfile.write(raw)
                return

            if path == "/api/state":
                nick = (qs.get("nick") or [""])[0]
                if not nick:
                    return self._json(400, {"error": "nick required"})
                touch(nick)
                c = clients.get(nick)
                if not c:
                    clients[nick] = {
                        "elo": START_ELO,
                        "mode": "5v5",
                        "status": "idle",
                        "lobby_id": None,
                        "last_seen": now(),
                    }
                    c = clients[nick]
                resp = {"status": c["status"], "online": len(clients), "queue_total": len(queue)}
                lid = c.get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    if now() > lob["ends_at"] and not lob["ended"] and not lob["started"]:
                        end_lobby(lob, "timeout")
                    resp["lobby"] = lobby_public(lob)
                    if lob["ended"]:
                        resp["status"] = "idle"
                        c["status"] = "idle"
                        c["lobby_id"] = None
                return self._json(200, resp)

        self._json(404, {"error": "not found"})

    def api_post(self, parsed):
        path = parsed.path
        data = self._read_json()
        with lock:
            if path not in {"/api/register", "/api/login", "/api/resend"}:
                token = str(data.get("token", ""))
                session = sessions.get(token)
                if not session:
                    return self._json(401, {"error": "Сессия истекла. Войди снова."})
                session["last_seen"] = now()
                data["nick"] = session["nick"]
            if path == "/api/standknife-id":
                nick = str(data.get("nick", "")).strip()
                game_id = str(data.get("standknife_id", "")).strip()
                if len(game_id) > 64 or any(ord(ch) < 32 for ch in game_id):
                    return self._json(400, {"error": "ID должен быть не длиннее 64 символов"})
                users = load_users(); email, me = find_user(users, nick)
                if not me:
                    return self._json(404, {"error": "Аккаунт не найден"})
                me["standknife_id"] = game_id
                save_users(users)
                return self._json(200, {"ok": True, "standknife_id": game_id})

            if path == "/api/avatar":
                nick = str(data.get("nick", "")).strip()
                data_url = str(data.get("image", ""))
                match = re.fullmatch(r"data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)", data_url)
                if not match:
                    return self._json(400, {"error": "Выберите PNG, JPG или WebP"})
                try:
                    raw = base64.b64decode(match.group(2), validate=True)
                except Exception:
                    return self._json(400, {"error": "Некорректный файл изображения"})
                if len(raw) > 2 * 1024 * 1024:
                    return self._json(400, {"error": "Аватар должен быть не больше 2 МБ"})
                fmt = match.group(1)
                valid = (fmt == "png" and raw.startswith(b"\x89PNG\r\n\x1a\n")) or (fmt == "jpeg" and raw.startswith(b"\xff\xd8\xff")) or (fmt == "webp" and len(raw) > 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
                if not valid:
                    return self._json(400, {"error": "Файл не соответствует формату изображения"})
                users = load_users(); email, me = find_user(users, nick)
                if not me:
                    return self._json(404, {"error": "Аккаунт не найден"})
                avatar_file = AVATARS / (hashlib.sha256(nick.lower().encode()).hexdigest() + ".img")
                avatar_file.write_bytes(raw)
                return self._json(200, {"ok": True, "avatar_url": "/api/avatar?nick=" + nick + "&v=" + str(int(now()))})

            if path == "/api/logout":
                sessions.pop(str(data.get("token", "")), None)
                return self._json(200, {"ok": True})
            # --- COMMUNITY / MODERATION / SEASONS ---
            if path in {"/api/friends/request", "/api/friends/accept", "/api/friends/remove", "/api/teams/create", "/api/teams/invite", "/api/teams/accept", "/api/teams/leave", "/api/reports/create", "/api/admin/ban", "/api/admin/unban", "/api/admin/report/resolve", "/api/admin/season", "/api/admin/match/resolve"}:
                nick = str(data.get("nick", "")).strip()
                users = load_users(); email, me = find_user(users, nick)
                features = load_features()
                if path == "/api/friends/request":
                    target = str(data.get("target", "")).strip(); te, tu = find_user(users, target)
                    if not me or not tu: return self._json(404, {"error": "Игрок не найден"})
                    if nick.lower() == target.lower(): return self._json(400, {"error": "Нельзя добавить себя"})
                    if target.lower() in [x.lower() for x in me.get("friends", [])]: return self._json(400, {"error": "Уже в друзьях"})
                    tu.setdefault("friend_requests", [])
                    if nick not in tu["friend_requests"]: tu["friend_requests"].append(nick)
                    save_users(users); return self._json(200, {"ok": True, "message": "Заявка отправлена"})
                if path == "/api/friends/accept":
                    sender = str(data.get("target", "")).strip(); se, su = find_user(users, sender)
                    if not me or not su or sender not in me.get("friend_requests", []): return self._json(400, {"error": "Заявка не найдена"})
                    me.setdefault("friends", []); su.setdefault("friends", [])
                    if sender not in me["friends"]: me["friends"].append(sender)
                    if nick not in su["friends"]: su["friends"].append(nick)
                    me["friend_requests"].remove(sender); save_users(users)
                    return self._json(200, {"ok": True})
                if path == "/api/friends/remove":
                    target = str(data.get("target", "")).strip(); _, tu = find_user(users, target)
                    if not me: return self._json(404, {"error": "Игрок не найден"})
                    me["friends"] = [x for x in me.get("friends", []) if x.lower() != target.lower()]
                    if tu: tu["friends"] = [x for x in tu.get("friends", []) if x.lower() != nick.lower()]
                    save_users(users); return self._json(200, {"ok": True})
                if path == "/api/teams/create":
                    if not me: return self._json(404, {"error": "Игрок не найден"})
                    if me.get("team_id"): return self._json(400, {"error": "Сначала покинь текущую команду"})
                    name = str(data.get("name", "")).strip()[:24]
                    if len(name) < 3: return self._json(400, {"error": "Название: минимум 3 символа"})
                    if any(t["name"].lower() == name.lower() for t in features["teams"].values()): return self._json(400, {"error": "Название занято"})
                    tid = "T" + uuid.uuid4().hex[:8]
                    features["teams"][tid] = {"id": tid, "name": name, "captain": nick, "members": [nick], "invites": [], "created": now(), "elo": int(me.get("elo", START_ELO))}
                    me["team_id"] = tid; save_users(users); save_features(features)
                    return self._json(200, {"ok": True, "team": features["teams"][tid]})
                if path == "/api/teams/invite":
                    tid = str(data.get("team_id", "")); target = str(data.get("target", "")).strip(); t = features["teams"].get(tid); _, tu = find_user(users, target)
                    if not me or not t or t.get("captain", "").lower() != nick.lower(): return self._json(403, {"error": "Только капитан может приглашать"})
                    if not tu: return self._json(404, {"error": "Игрок не найден"})
                    if tu.get("team_id"): return self._json(400, {"error": "Игрок уже в команде"})
                    if target not in t["invites"]: t["invites"].append(target)
                    save_features(features); return self._json(200, {"ok": True})
                if path == "/api/teams/accept":
                    tid = str(data.get("team_id", "")); t = features["teams"].get(tid)
                    if not me or not t or nick not in t.get("invites", []): return self._json(400, {"error": "Приглашение не найдено"})
                    if me.get("team_id"): return self._json(400, {"error": "Ты уже в команде"})
                    t["invites"].remove(nick); t["members"].append(nick); me["team_id"] = tid
                    save_features(features); save_users(users); return self._json(200, {"ok": True})
                if path == "/api/teams/leave":
                    if not me or not me.get("team_id"): return self._json(400, {"error": "Ты не в команде"})
                    tid = me["team_id"]; t = features["teams"].get(tid)
                    if t:
                        if t["captain"].lower() == nick.lower():
                            for member in t["members"]:
                                _, mu = find_user(users, member)
                                if mu: mu["team_id"] = None
                            del features["teams"][tid]
                        else:
                            t["members"] = [x for x in t["members"] if x.lower() != nick.lower()]; me["team_id"] = None
                    save_features(features); save_users(users); return self._json(200, {"ok": True})
                if path == "/api/reports/create":
                    target = str(data.get("target", "")).strip(); category = str(data.get("category", "other"))[:32]; details = str(data.get("details", "")).strip()[:500]
                    if not me or not find_user(users, target)[1] or target.lower() == nick.lower(): return self._json(400, {"error": "Некорректная жалоба"})
                    features["reports"].append({"id": "R" + uuid.uuid4().hex[:8], "from": nick, "target": target, "category": category, "details": details, "status": "open", "created": now()})
                    save_features(features); return self._json(200, {"ok": True, "message": "Жалоба отправлена администрации"})
                if path.startswith("/api/admin/"):
                    key = str(data.get("key", ""))
                    if not ADMIN_KEY or not hmac.compare_digest(key, ADMIN_KEY): return self._json(403, {"error": "Доступ запрещён"})
                    if path == "/api/admin/match/resolve":
                        lid = str(data.get("match_id", ""))
                        lob = lobbies.get(lid)
                        if not lob or lob.get("match_status") != "disputed":
                            return self._json(404, {"error": "Спорный матч не найден"})
                        try:
                            score_a = int(data.get("score_a")); score_b = int(data.get("score_b"))
                        except (TypeError, ValueError):
                            return self._json(400, {"error": "Укажи счёт обеих команд"})
                        if score_a == score_b or not (0 <= score_a <= 99 and 0 <= score_b <= 99):
                            return self._json(400, {"error": "Некорректный счёт"})
                        result = apply_match_result(lob, score_a, score_b)
                        lob["match_status"] = "verified_admin"
                        lob["result"]["verified_by"] = "admin"
                        lob["chat"].append({"sys": True, "text": "Администратор разрешил спор и подтвердил результат.", "ts": now()})
                        return self._json(200, {"ok": True, "result": result})
                    if path == "/api/admin/ban":
                        target = str(data.get("target", "")).strip(); reason = str(data.get("reason", "")).strip()[:250]; hours = max(0, min(8760, int(data.get("hours", 0))))
                        if not find_user(users, target)[1]: return self._json(404, {"error": "Игрок не найден"})
                        features["bans"][target.lower()] = {"nick": target, "reason": reason, "by": "admin", "created": now(), "until": now()+hours*3600 if hours else 0}
                        save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/unban":
                        target = str(data.get("target", "")).strip().lower(); features["bans"].pop(target, None); save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/report/resolve":
                        rid = str(data.get("report_id", "")); found = next((r for r in features["reports"] if r["id"] == rid), None)
                        if not found: return self._json(404, {"error": "Жалоба не найдена"})
                        found["status"] = "resolved"; found["resolution"] = str(data.get("resolution", "Рассмотрено"))[:250]; save_features(features); return self._json(200, {"ok": True})
                    if path == "/api/admin/season":
                        name = str(data.get("name", "")).strip()[:40]
                        if len(name) < 3: return self._json(400, {"error": "Название сезона слишком короткое"})
                        features["season_history"].append(features["season"]); features["season"] = {"id": int(features["season"].get("id", 0))+1, "name": name, "active": True, "started": now()}
                        for u in users.values():
                            u["season_elo"] = int(u.get("elo", START_ELO)); u["season_matches"] = 0
                        save_users(users); save_features(features); return self._json(200, {"ok": True, "season": features["season"]})
                return self._json(404, {"error": "Неизвестное действие"})

            # --- AUTH ---
            if path == "/api/register":
                nick = str(data.get("nick", "")).strip()
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                if len(nick) < 3 or len(nick) > 16 or not all(c.isalnum() or c in "_-" for c in nick):
                    return self._json(400, {"error": "Никнейм 3–16: латиница, цифры, _ и -"})
                if "@" not in email or "." not in email.split("@")[-1]:
                    return self._json(400, {"error": "Некорректный email"})
                if len(password) < 6:
                    return self._json(400, {"error": "Пароль минимум 6 символов"})
                users = load_users()
                if email in users:
                    return self._json(400, {"error": "На эту почту уже есть аккаунт"})
                if any(u.get("nick", "").lower() == nick.lower() for u in users.values()):
                    return self._json(400, {"error": "Никнейм занят"})
                token = secrets.token_urlsafe(32)
                pw_hash, salt = hash_pass(password)
                smtp_ready = bool(SMTP_HOST and SMTP_USER and SMTP_PASS)
                # Without SMTP — auto-confirm for local/dev so login works immediately
                auto_ok = not smtp_ready
                users[email] = {
                    "nick": nick,
                    "standknife_id": "",
                    "password_hash": pw_hash,
                    "salt": salt,
                    "confirmed": auto_ok,
                    "confirm_token": None if auto_ok else token,
                    "created": now(),
                    "elo": START_ELO,
                    "wins": 0,
                    "losses": 0,
                    "kd": 1.0,
                    "hs": 40.0,
                    "history": [],
                    "friends": [], "friend_requests": [], "team_id": None,
                    "season_elo": START_ELO, "season_matches": 0,
                    "total_kills": 0, "total_deaths": 0, "total_hs": 0.0,
                }
                save_users(users)
                if auto_ok:
                    print(f"[auth] SMTP off — auto-confirmed {nick} <{email}>")
                    return self._json(
                        200,
                        {
                            "ok": True,
                            "need_confirm": False,
                            "auto_confirmed": True,
                            "email_sent": False,
                            "message": "Аккаунт создан (SMTP выключен — подтверждение не нужно). Можно войти.",
                            "nick": nick,
                            "email": email,
                        },
                    )
                mailed = send_confirm_email(email, nick, token)
                return self._json(
                    200,
                    {
                        "ok": True,
                        "need_confirm": True,
                        "email_sent": mailed,
                        "message": "Письмо отправлено. Подтверди почту по ссылке."
                        if mailed
                        else "Не удалось отправить письмо — используй кнопку подтверждения.",
                        "dev_token": None if mailed else token,
                    },
                )

            if path == "/api/login":
                login = str(data.get("login", "")).strip()
                password = str(data.get("password", ""))
                users = load_users()
                user = None
                email_key = None
                for email, u in users.items():
                    if u.get("nick", "").lower() == login.lower() or email == login.lower():
                        user = u
                        email_key = email
                        break
                if not user or not verify_pass(password, user["salt"], user["password_hash"]):
                    return self._json(401, {"error": "Неверный логин или пароль"})
                if is_banned(load_features(), user.get("nick", "")):
                    ban = load_features().get("bans", {}).get(user.get("nick", "").lower(), {})
                    return self._json(403, {"error": "Аккаунт заблокирован: " + str(ban.get("reason", "нарушение правил"))})
                if not user.get("confirmed"):
                    return self._json(403, {
                        "error": "Почта не подтверждена. Проверь письмо или нажми «Подтвердить» после регистрации.",
                        "need_confirm": True,
                        "email": email_key,
                    })
                # online presence
                nick = user["nick"]
                clients[nick] = {
                    "elo": user.get("elo", START_ELO),
                    "mode": "5v5",
                    "status": clients.get(nick, {}).get("status", "idle"),
                    "lobby_id": clients.get(nick, {}).get("lobby_id"),
                    "last_seen": now(),
                }
                pub = user_public(user, email_key)
                session_token = secrets.token_urlsafe(40)
                sessions[session_token] = {"nick": nick, "last_seen": now()}
                return self._json(200, {"ok": True, "session_token": session_token, **pub})

            if path == "/api/resend":
                email = str(data.get("email", "")).strip().lower()
                users = load_users()
                if email not in users:
                    return self._json(404, {"error": "Аккаунт не найден"})
                u = users[email]
                if u.get("confirmed"):
                    return self._json(400, {"error": "Уже подтверждён"})
                token = secrets.token_urlsafe(32)
                u["confirm_token"] = token
                save_users(users)
                mailed = send_confirm_email(email, u["nick"], token)
                return self._json(200, {"ok": True, "email_sent": mailed, "dev_token": None if mailed else token})

            nick = str(data.get("nick", "")).strip()[:16]

            if path == "/api/auth":
                # lightweight presence after client login
                if len(nick) < 2:
                    return self._json(400, {"error": "bad nick"})
                if nick not in clients:
                    clients[nick] = {
                        "elo": int(data.get("elo") or START_ELO),
                        "mode": "5v5",
                        "status": "idle",
                        "lobby_id": None,
                        "last_seen": now(),
                    }
                else:
                    clients[nick]["last_seen"] = now()
                return self._json(200, {"ok": True, "nick": nick})

            if not nick:
                return self._json(400, {"error": "nick required"})
            if nick not in clients:
                clients[nick] = {
                    "elo": START_ELO,
                    "mode": "5v5",
                    "status": "idle",
                    "lobby_id": None,
                    "last_seen": now(),
                }
            touch(nick)
            c = clients[nick]

            if path == "/api/match/submit":
                lid = c.get("lobby_id")
                lob = lobbies.get(lid) if lid else None
                if not lob or not lob.get("started") or lob.get("ended"):
                    return self._json(400, {"error": "Нет активного матча для отправки результата"})
                player = next((p for p in lob["players"] if p["nick"].lower() == nick.lower() and not p.get("bot")), None)
                if not player:
                    return self._json(403, {"error": "Ты не участник этого матча"})
                data_url = str(data.get("image", ""))
                m = re.match(r"^data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)$", data_url)
                if not m:
                    return self._json(400, {"error": "Загрузи PNG, JPG или WEBP скриншот"})
                try:
                    image_bytes = base64.b64decode(m.group(2), validate=True)
                except Exception:
                    return self._json(400, {"error": "Повреждённое изображение"})
                if not image_bytes or len(image_bytes) > 5 * 1024 * 1024:
                    return self._json(413, {"error": "Размер скриншота должен быть до 5 МБ"})
                image_type = m.group(1)
                valid_image = (
                    (image_type == "png" and image_bytes.startswith(b"\x89PNG\r\n\x1a\n")) or
                    (image_type == "jpeg" and image_bytes.startswith(b"\xff\xd8\xff")) or
                    (image_type == "webp" and image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP")
                )
                if not valid_image:
                    return self._json(400, {"error": "Файл не является корректным изображением"})
                ext = {"png":"png","jpeg":"jpg","webp":"webp"}[image_type]
                image_id = uuid.uuid4().hex
                image_path = UPLOADS / f"{image_id}.{ext}"
                image_path.write_bytes(image_bytes)
                ocr_a, ocr_b, ocr_text = extract_score_from_image(image_bytes)
                try:
                    score_a = int(data.get("score_a")) if data.get("score_a") not in (None, "") else ocr_a
                    score_b = int(data.get("score_b")) if data.get("score_b") not in (None, "") else ocr_b
                except (TypeError, ValueError):
                    return self._json(400, {"error": "Счёт должен быть числом"})
                if score_a is None or score_b is None or score_a == score_b or not (0 <= score_a <= 99 and 0 <= score_b <= 99):
                    return self._json(200, {"ok": True, "status": "needs_score", "ocr_text": ocr_text, "message": "Скриншот принят. OCR не смог однозначно определить счёт — введи счёт вручную и отправь ещё раз."})
                team = player["team"]
                lob.setdefault("submissions", {})
                if team in lob["submissions"]:
                    return self._json(409, {"error": "Твоя команда уже отправила результат. Дождитесь ответа соперника или проверки."})
                lob["submissions"][team] = {
                    "by": nick, "score_a": score_a, "score_b": score_b,
                    "image": f"/api/match/screenshot?id={image_id}.{ext}",
                    "image_file": image_path.name, "ocr_text": ocr_text[:1500],
                    "submitted_at": now(),
                }
                other = "b" if team == "a" else "a"
                other_submission = lob["submissions"].get(other)
                if other_submission:
                    if (other_submission["score_a"], other_submission["score_b"]) == (score_a, score_b):
                        try:
                            result = apply_match_result(lob, score_a, score_b)
                        except Exception as exc:
                            return self._json(400, {"error": str(exc)})
                        return self._json(200, {"ok": True, "status": "verified", "result": result})
                    lob["match_status"] = "disputed"
                    lob["chat"].append({"sys": True, "text": "Команды отправили разные результаты. Матч ожидает проверки администратора.", "ts": now()})
                    return self._json(200, {"ok": True, "status": "disputed", "message": "Счета не совпали — матч передан на проверку."})
                lob["match_status"] = "awaiting_opponent"
                lob["chat"].append({"sys": True, "text": f"Команда {team.upper()} отправила результат. Ожидается скриншот соперника.", "ts": now()})
                return self._json(200, {"ok": True, "status": "awaiting_opponent", "message": "Скриншот принят. Ждём подтверждение соперника."})

            if path == "/api/queue/join":
                if is_banned(load_features(), nick):
                    return self._json(403, {"error": "Аккаунт заблокирован"})
                if c["status"] == "lobby":
                    return self._json(400, {"error": "in lobby"})
                mode = data.get("mode") if data.get("mode") in ("1v1", "2v2", "5v5") else "5v5"
                c["mode"] = mode
                allowed_maps = MAPS_BY_MODE[mode]
                selected_maps = [m for m in data.get("maps", allowed_maps) if m in allowed_maps]
                c["maps"] = selected_maps or list(allowed_maps)
                c["status"] = "queue"
                c["lobby_id"] = None
                if nick not in queue:
                    queue.append(nick)
                try_matchmake()
                return self._json(200, {"ok": True, "status": c["status"], "lobby_id": c.get("lobby_id")})

            if path == "/api/queue/leave":
                if nick in queue:
                    queue.remove(nick)
                if c["status"] == "queue":
                    c["status"] = "idle"
                return self._json(200, {"ok": True})

            if path == "/api/lobby/ready":
                lid = c.get("lobby_id")
                if not lid or lid not in lobbies:
                    return self._json(400, {"error": "no lobby"})
                lob = lobbies[lid]
                for p in lob["players"]:
                    if p["nick"] == nick and not p["bot"]:
                        p["ready"] = bool(data.get("ready"))
                        txt = f"{nick} готов" if p["ready"] else f"{nick} снял готовность"
                        lob["chat"].append({"sys": True, "text": txt, "ts": now()})
                        check_ready(lob)
                        break
                return self._json(200, {"lobby": lobby_public(lob)})

            if path == "/api/lobby/chat":
                lid = c.get("lobby_id")
                text = str(data.get("text", "")).strip()[:120]
                if not lid or lid not in lobbies or not text:
                    return self._json(400, {"error": "bad"})
                lobbies[lid]["chat"].append({"sys": False, "user": nick, "text": text, "ts": now()})
                return self._json(200, {"ok": True})

            if path == "/api/lobby/leave":
                lid = c.get("lobby_id")
                if lid and lid in lobbies:
                    lob = lobbies[lid]
                    if lob.get("started") and not lob.get("ended"):
                        return self._json(400, {"error": "Матч уже начался. Для выхода обратись к администратору."})
                    lob["players"] = [p for p in lob["players"] if p["nick"] != nick]
                    lob["chat"].append({"sys": True, "text": f"{nick} покинул лобби", "ts": now()})
                    if not lob["players"]:
                        end_lobby(lob, "empty")
                c["status"] = "idle"
                c["lobby_id"] = None
                return self._json(200, {"ok": True})

        self._json(404, {"error": "not found"})


def main():
    threading.Thread(target=cleanup, daemon=True).start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"SKFACEIT online → http://{HOST}:{PORT}")
    print(f"PUBLIC_URL={PUBLIC_URL}")
    if not SMTP_HOST:
        print("SMTP не настроен — без smtp.json аккаунты подтверждаются автоматически.")
    print("Открой PUBLIC_URL в браузере. На хостинге это будет обычный https-сайт.")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
