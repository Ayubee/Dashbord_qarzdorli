# -*- coding: utf-8 -*-
"""
Agentlar qarzdorligi — dashboard server.

Manbalar (faqat o'qish):
  * SalesDoc (rafiq.salesdoc.io, rafiqgarnier.salesdoc.io) — /clients/computation/AjaxIndex (buyurtmalar bo'yicha qarz)
  * Linko (app.linko.uz) — stats/client_balances_expanded_by_responsible_agent/ (mijoz balansi) yoki Excel import

Kirish: akkaunt (admin / agent / dostavshik). Agent faqat o'ziga biriktirilgan agent nomlari bo'yicha,
dostavshik — tanlangan agentlar va hududlar bo'yicha mijozlarni ko'radi. Agent yig'gan to'lovlar
"kutilmoqda" holatida turadi: admin tasdiqlaydi yoki saytda qarz kamayganda avtomatik tasdiqlanadi.
Faqat Python standart kutubxonasi (Excel import uchun ixtiyoriy: openpyxl).
"""
import base64
import hashlib
import hmac
import html
import html.parser
import http.client
import http.server
import io
import json
import os
import re
import secrets
import socketserver
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse, parse_qs, quote

BASE = os.path.dirname(os.path.abspath(__file__))
# Railway Volume ulangan bo'lsa — baza aynan o'sha diskda saqlanadi (mount path qanday bo'lmasin)
DATA = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.environ.get("DATA_DIR") or os.path.join(BASE, "data")
ON_RAILWAY = bool(os.environ.get("RAILWAY_PROJECT_ID") or os.environ.get("RAILWAY_ENVIRONMENT_NAME"))
STORAGE_WARNING = ("Railway'da Volume ulanmagan: har bir deploy/qayta ishga tushishda akkauntlar, manba "
                   "parollari va qarz ma'lumotlari o'chib ketadi. Railway'da xizmatga Volume qo'shing "
                   "(Mount path: /data).") if ON_RAILWAY and not os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") else ""
WEB = os.path.join(BASE, "web")
DB_PATH = os.path.join(DATA, "app.db")
TZ = timezone(timedelta(hours=5))  # Toshkent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Agentlar-qarzdorligi/1.0"
SESSION_DAYS = 30
os.makedirs(DATA, exist_ok=True)


def now():
    return datetime.now(TZ)


def now_s():
    return now().strftime("%Y-%m-%d %H:%M:%S")


def log(*a):
    print(now().strftime("%H:%M:%S"), *a, flush=True)


# ============================================================== DB
class DB:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL COLLATE NOCASE,
            full_name TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT 'agent',
            pw_salt TEXT NOT NULL, pw_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            created TEXT, last_login TEXT);
        CREATE TABLE IF NOT EXISTS user_agents(
            user_id INTEGER NOT NULL, source TEXT NOT NULL, agent TEXT NOT NULL,
            PRIMARY KEY(user_id, source, agent));
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sources(
            key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, host TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT '', password TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1,
            sort INTEGER NOT NULL DEFAULT 0, last_sync TEXT, last_ok TEXT, last_error TEXT, rows INTEGER DEFAULT 0,
            sample TEXT);
        CREATE TABLE IF NOT EXISTS debts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ext_id TEXT, order_no TEXT,
            client_id TEXT, client TEXT, firm TEXT, agent TEXT, currency TEXT, cur_raw TEXT,
            debt REAL, total REAL, paid REAL, date TEXT, due TEXT, day_exp INTEGER,
            phone TEXT, city TEXT, category TEXT, price_type TEXT, client_balance REAL);
        CREATE INDEX IF NOT EXISTS debts_src_agent ON debts(source, agent);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS user_cities(
            user_id INTEGER NOT NULL, source TEXT NOT NULL, city TEXT NOT NULL,
            PRIMARY KEY(user_id, source, city));
        CREATE TABLE IF NOT EXISTS payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, source TEXT NOT NULL,
            client_key TEXT NOT NULL, client TEXT, agent TEXT, currency TEXT NOT NULL, amount REAL NOT NULL,
            note TEXT, status TEXT NOT NULL DEFAULT 'pending', debt_before REAL, created TEXT,
            decided_by INTEGER, decided_at TEXT, decided_note TEXT);
        CREATE INDEX IF NOT EXISTS payments_status ON payments(status, source);
        CREATE TABLE IF NOT EXISTS debt_layers(
            id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, client_key TEXT NOT NULL,
            currency TEXT NOT NULL, since TEXT NOT NULL, amount REAL NOT NULL, exact INTEGER NOT NULL DEFAULT 1);
        CREATE INDEX IF NOT EXISTS debt_layers_k ON debt_layers(source, client_key, currency);
        CREATE TABLE IF NOT EXISTS debt_events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, source TEXT NOT NULL, client_key TEXT NOT NULL,
            client TEXT, agent TEXT, currency TEXT NOT NULL, kind TEXT NOT NULL, amount REAL NOT NULL, ref TEXT,
            days_late INTEGER, exact INTEGER NOT NULL DEFAULT 1);
        CREATE INDEX IF NOT EXISTS debt_events_k ON debt_events(source, client_key, ts);
        CREATE INDEX IF NOT EXISTS debt_events_ts ON debt_events(ts);
        CREATE TABLE IF NOT EXISTS debt_snapshots(
            day TEXT NOT NULL, source TEXT NOT NULL, client_key TEXT NOT NULL, currency TEXT NOT NULL,
            agent TEXT NOT NULL, client TEXT, city TEXT, debt REAL NOT NULL, overdue REAL NOT NULL DEFAULT 0,
            max_late INTEGER, PRIMARY KEY(day, source, client_key, currency, agent));
        CREATE TABLE IF NOT EXISTS snapshot_runs(day TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(day, source));
        CREATE TABLE IF NOT EXISTS clients_seen(
            source TEXT NOT NULL, client_key TEXT NOT NULL, first_day TEXT NOT NULL, PRIMARY KEY(source, client_key));
        CREATE TABLE IF NOT EXISTS client_terms(
            source TEXT NOT NULL, client_key TEXT NOT NULL, days INTEGER NOT NULL, note TEXT, set_by INTEGER,
            set_at TEXT, PRIMARY KEY(source, client_key));
        CREATE TABLE IF NOT EXISTS client_limits(
            source TEXT NOT NULL, client_key TEXT NOT NULL, currency TEXT NOT NULL, amount REAL NOT NULL, note TEXT,
            set_by INTEGER, set_at TEXT, PRIMARY KEY(source, client_key, currency));
        CREATE TABLE IF NOT EXISTS client_promises(
            source TEXT NOT NULL, client_key TEXT NOT NULL, client TEXT, day TEXT NOT NULL, note TEXT,
            set_by INTEGER, set_at TEXT, PRIMARY KEY(source, client_key));
        CREATE TABLE IF NOT EXISTS limit_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, user_id INTEGER, source TEXT, client_key TEXT,
            client TEXT, what TEXT, old TEXT, new TEXT, note TEXT);
        CREATE TABLE IF NOT EXISTS tg_users(
            user_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL UNIQUE, tg_name TEXT, linked_at TEXT);
        CREATE TABLE IF NOT EXISTS tg_codes(code TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS alert_state(
            source TEXT NOT NULL, client_key TEXT NOT NULL, od_band INTEGER NOT NULL DEFAULT 0,
            lim TEXT NOT NULL DEFAULT '', updated TEXT, PRIMARY KEY(source, client_key));
        CREATE TABLE IF NOT EXISTS alert_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, user_id INTEGER, kind TEXT, text TEXT,
            ok INTEGER NOT NULL DEFAULT 1, error TEXT);
        """)
        self.c.commit()

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        r = self.q(sql, args)
        return r[0] if r else None

    def x(self, sql, args=()):
        with self.lock:
            cur = self.c.execute(sql, args)
            self.c.commit()
            return cur


db = DB(DB_PATH)

DEFAULT_SOURCES = [
    ("rafiq", "salesdoc", "Rafiq (SalesDoc)", "rafiq.salesdoc.io", 1),
    ("garnier", "salesdoc", "Garnier (SalesDoc)", "rafiqgarnier.salesdoc.io", 2),
    ("linko", "linko", "Linko", "", 3),
]
if "last_seen" not in [r["name"] for r in db.q("PRAGMA table_info(users)")]:
    db.x("ALTER TABLE users ADD COLUMN last_seen REAL")
if "overdue_days" not in [r["name"] for r in db.q("PRAGMA table_info(sources)")]:
    db.x("ALTER TABLE sources ADD COLUMN overdue_days INTEGER")
DEFAULT_OVERDUE = {"salesdoc": 15, "linko": 30}
for k, kind, title, host, sort in DEFAULT_SOURCES:
    db.x("INSERT OR IGNORE INTO sources(key, kind, title, host, enabled, sort) VALUES(?,?,?,?,1,?)",
         (k, kind, title, host, sort))
for kind, days in DEFAULT_OVERDUE.items():
    db.x("UPDATE sources SET overdue_days=? WHERE kind=? AND overdue_days IS NULL", (days, kind))
# mijoz qachon birinchi ko'ringani (yangi mijoz limiti uchun) — eski suratlardan to'ldiriladi
db.x("INSERT OR IGNORE INTO clients_seen(source, client_key, first_day) "
     "SELECT source, client_key, MIN(day) FROM debt_snapshots GROUP BY source, client_key")


def setting(k, default=None):
    r = db.one("SELECT v FROM settings WHERE k=?", (k,))
    return r["v"] if r else default


def set_setting(k, v):
    db.x("INSERT INTO settings(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ============================================================== maxfiy qiymatlar (shifrlash)
# Manba parollari va Telegram bot tokeni bazada shifrlangan holda saqlanadi: baza fayli yoki uning zaxira nusxasi
# yolg'iz o'zi birovning qo'liga tushsa ham, ular o'qilmaydi. Kalit — DATA/secret.key (baza yonida; git'ga ham,
# Docker'ga ham tushmaydi). Shifr: HMAC-SHA256 asosidagi oqimli shifr (CTR) + HMAC yaxlitlik belgisi — faqat
# Python standart kutubxonasi. Kalit yo'qolsa, parollar va tokenni admin paneldan qayta kiritish kifoya.
SECRET_FILE = os.path.join(DATA, "secret.key")
SEAL_PREFIX = "enc1:"
_SK = {}


def _secret_key():
    try:
        with open(SECRET_FILE, encoding="ascii") as f:
            k = bytes.fromhex(f.read().strip())
        if len(k) == 32:
            return k
        raise ValueError("uzunlik")
    except FileNotFoundError:
        pass
    except (ValueError, UnicodeDecodeError) as e:   # buzilgan kalit o'chirilmaydi — chetga olinadi
        bad = f"{SECRET_FILE}.buzilgan-{int(time.time())}"
        os.replace(SECRET_FILE, bad)
        log(f"DIQQAT: {SECRET_FILE} buzilgan ({e}), {bad} ga ko'chirildi. Yangi kalit yaratildi — manba parollari "
            "va bot tokenini admin paneldan qayta kiriting.")
    k = secrets.token_bytes(32)
    fd = os.open(SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(k.hex())
    return k


def _sk():
    if not _SK:
        m = _secret_key()
        _SK["e"] = hmac.new(m, b"enc", hashlib.sha256).digest()
        _SK["m"] = hmac.new(m, b"mac", hashlib.sha256).digest()
    return _SK["e"], _SK["m"]


def _stream(key, nonce, n):
    out, i = bytearray(), 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:n])


def seal(text):
    """Matnni shifrlaydi ("enc1:..."). Bo'sh qiymat — bo'sh."""
    if not text:
        return ""
    ek, mk = _sk()
    nonce, pt = secrets.token_bytes(16), str(text).encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(pt, _stream(ek, nonce, len(pt))))
    tag = hmac.new(mk, nonce + ct, hashlib.sha256).digest()[:16]
    return SEAL_PREFIX + base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")


def unseal(v):
    """Shifrni ochadi. Eski (ochiq) qiymat o'zicha qaytadi. Kalit mos kelmasa yoki qiymat buzilgan bo'lsa — None."""
    if not v or not str(v).startswith(SEAL_PREFIX):
        return v or ""
    try:
        raw = base64.urlsafe_b64decode(str(v)[len(SEAL_PREFIX):])
    except ValueError:
        return None
    if len(raw) < 32:
        return None
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    ek, mk = _sk()
    if not hmac.compare_digest(tag, hmac.new(mk, nonce + ct, hashlib.sha256).digest()[:16]):
        return None
    return bytes(a ^ b for a, b in zip(ct, _stream(ek, nonce, len(ct)))).decode("utf-8", "replace")


_sk()   # kalit server ishga tushganda yaratiladi/o'qiladi (keyin oqimlar bir vaqtda yaratishga urinmasin)
# eski bazalardagi ochiq parollar va token birinchi ishga tushishda shifrlanadi
for _r in db.q("SELECT key, password FROM sources WHERE password<>'' AND password NOT LIKE 'enc1:%'"):
    db.x("UPDATE sources SET password=? WHERE key=?", (seal(_r["password"]), _r["key"]))
if setting("tg_token") and not setting("tg_token").startswith(SEAL_PREFIX):
    set_setting("tg_token", seal(setting("tg_token")))


# ============================================================== parollar
def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode(), 200_000).hex()
    return salt, h


def check_pw(user, pw):
    _, h = hash_pw(pw, user["pw_salt"])
    return hmac.compare_digest(h, user["pw_hash"])


# ============================================================== yordamchi
class SourceError(Exception):
    pass


def num(v):
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).replace("\xa0", "").replace(" ", "").replace(",", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def ru_date(s):
    """'08.12.2026 09:00:00' -> '2026-12-08 09:00:00'"""
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?", s or "")
    if not m:
        return ""
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" + (" " + m.group(4) if m.group(4) else "")


def cur_code(raw):
    s = (raw or "").lower()
    if "доллар" in s or "usd" in s or "$" in s or "dollar" in s:
        return "USD"
    return "UZS"


def http_req(host, method, path, body=None, headers=None, cookies=None, timeout=90):
    hdr = {"User-Agent": UA, "Accept": "*/*"}
    hdr.update(headers or {})
    if cookies:
        hdr["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    try:
        conn = http.client.HTTPSConnection(host, timeout=timeout)
        try:
            conn.request(method, path, body, hdr)
            r = conn.getresponse()
            raw = r.read()
            got = {}
            for k, v in r.getheaders():
                if k.lower() == "set-cookie":
                    nv = v.split(";", 1)[0]
                    if "=" in nv:
                        n, val = nv.split("=", 1)
                        got[n.strip()] = val.strip()
            return r.status, r.getheader("Location"), got, raw.decode("utf-8", "ignore")
        finally:
            conn.close()
    except Exception as e:
        raise SourceError(f"{host} serveriga ulanib bo'lmadi ({type(e).__name__}). Internetni tekshiring.")


# ============================================================== SalesDoc
SD_SESS = {}  # source key -> {"cookies":..., "sig":...}
SD_LOCK = threading.Lock()


def _sd_login(host, username, password):
    st, _, ck, page = http_req(host, "GET", "/site/login", headers={"Accept": "text/html,*/*"})
    cookies = {k: v for k, v in ck.items() if v and v != "deleted"}
    form = {"LoginForm[username]": username, "LoginForm[password]": password, "LoginForm[rememberMe]": "1"}
    m = re.search(r'name="(YII_CSRF_TOKEN|_csrf[^"]*)"\s+value="([^"]+)"', page) or \
        re.search(r'value="([^"]+)"\s+name="(YII_CSRF_TOKEN|_csrf[^"]*)"', page)
    if m:
        if m.group(1).startswith(("YII", "_csrf")):
            form[m.group(1)] = m.group(2)
        else:
            form[m.group(2)] = m.group(1)
    st, loc, ck, page = http_req(host, "POST", "/site/login", urlencode(form).encode(),
                                 {"Content-Type": "application/x-www-form-urlencoded", "Accept": "text/html,*/*"},
                                 cookies)
    for k, v in ck.items():
        if v and v != "deleted":
            cookies[k] = v
        else:
            cookies.pop(k, None)
    if st not in (301, 302, 303) and ("LoginForm[username]" in page or st >= 400):
        raise SourceError("SalesDoc login yoki parolni qabul qilmadi.")
    return cookies


def _sd_get_json(src, path, body=None):
    """body berilsa — JSON so'rov (SalesDoc'ning /catalog kabi faqat o'qiydigan manzillari uchun)."""
    key = src["key"]
    sig = (src["host"], src["username"], src["password"])
    with SD_LOCK:
        s = SD_SESS.get(key)
        if not s or s["sig"] != sig:
            s = SD_SESS[key] = {"cookies": None, "sig": sig}
    st = 0
    for _ in range(2):
        if not s["cookies"]:
            s["cookies"] = _sd_login(src["host"], src["username"], src["password"])
        hdr = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/javascript, */*"}
        if body is not None:
            hdr["Content-Type"] = "application/json"
        st, loc, ck, page = http_req(src["host"], "GET" if body is None else "POST", path,
                                     None if body is None else json.dumps(body).encode(),
                                     headers=hdr, cookies=s["cookies"], timeout=180)
        if st == 200:
            try:
                return json.loads(page)
            except ValueError:
                pass
        if st in (403, 404):
            break
        s["cookies"] = None  # sessiya eskirgan — qayta kiramiz
    raise SourceError(f"SalesDoc qarzdorlik ma'lumotini bermadi (HTTP {st})"
                      + (" — bu foydalanuvchida 'Долги по заказам' sahifasiga ruxsat yo'q." if st == 403 else "."))


def _sd_get_page(src, path):
    """SalesDoc sahifasi (HTML). Sinxronlash bilan bitta sessiyadan foydalanadi; eskirgan bo'lsa qayta kiradi."""
    sig = (src["host"], src["username"], src["password"])
    with SD_LOCK:
        s = SD_SESS.get(src["key"])
        if not s or s["sig"] != sig:
            s = SD_SESS[src["key"]] = {"cookies": None, "sig": sig}
    st = 0
    for _ in range(2):
        ck = s["cookies"]
        if not ck:
            ck = s["cookies"] = _sd_login(src["host"], src["username"], src["password"])
        st, _, _, page = http_req(src["host"], "GET", path, headers={"Accept": "text/html,*/*"}, cookies=ck, timeout=40)
        if st == 200 and "LoginForm[username]" not in page:
            return page
        if st in (403, 404):
            break
        if s["cookies"] is ck:
            s["cookies"] = None   # sessiya eskirgan (login sahifasiga yo'naltirdi)
    raise SourceError("SalesDoc bu buyurtmani topmadi." if st == 404 else
                      "SalesDoc foydalanuvchisida buyurtmalarni ko'rish ruxsati yo'q." if st == 403 else
                      f"SalesDoc buyurtma tarkibini bermadi (HTTP {st}).")


def parse_sd_order(page):
    """SalesDoc buyurtma sahifasi: 1-jadval — kategoriyalar yig'indisi, keyin har kategoriyaga bitta tovarlar jadvali
    (Ассортимент | Цена | Блок | Количество | Возврат | Объем | Сумма …)."""
    def cells(tr):
        out = []
        for c in re.findall(r"<t[hd](?:\s[^>]*)?>.*?</t[hd]>", tr, re.S):
            v = next((m.group(1) for i in re.findall(r"<input[^>]*>", c) if 'type="hidden"' not in i
                      for m in [re.search(r'value="([^"]*)"', i)] if m), None)
            out.append(re.sub(r"\s+", " ", html.unescape(v if v is not None else re.sub(r"<[^>]+>", " ", c))).strip())
        return out

    cats, groups = [], []
    for t in re.findall(r"<table.*?</table>", re.sub(r"<!--.*?-->", "", page, flags=re.S), re.S):
        rows = [cells(tr) for tr in re.findall(r"<tr.*?</tr>", t, re.S)]
        head = [h.lower() for h in rows[0]] if rows else []
        if head[:1] == ["категория"]:
            cats = [r[0] for r in rows[1:] if r and not r[0].lower().startswith("итог")]
            continue
        ix = {k: head.index(k) for k in ("ассортимент", "цена", "блок", "количество", "возврат", "сумма") if k in head}
        if not {"ассортимент", "количество", "сумма"} <= set(ix):
            continue
        items = []
        for r in rows[1:]:
            if len(r) <= max(ix.values()) or not r[0].isdigit():   # "Итого" qatori
                continue
            g = lambda k: num(r[ix[k]]) if k in ix else 0.0
            items.append({"name": r[ix["ассортимент"]], "price": g("цена"), "blocks": g("блок"),
                          "qty": g("количество"), "returned": g("возврат"), "sum": g("сумма")})
        groups.append(items)
    named = len(cats) == len(groups)
    return [{"name": cats[i] if named else "", "items": it} for i, it in enumerate(groups) if it]


ORDER_CACHE = {}        # (manba, buyurtma) -> (vaqt, natija)
ORDER_CACHE_TTL = 600


def order_items(u, qs):
    """Buyurtmada qanday yuk chiqqani. Faqat foydalanuvchi o'zi ko'radigan qarzlardagi buyurtma ochiladi."""
    key, no = qs.get("source", [""])[0], qs.get("order", [""])[0]
    rows = db.q("SELECT * FROM debts WHERE source=? AND order_no=?", (key, no)) if no else []
    scope = user_scope(u)
    r = next((x for x in rows if in_scope(scope, x)), None)
    if not r or not re.fullmatch(r"[A-Za-z0-9]+_\d+", no):
        return 404, {"error": "Buyurtma topilmadi"}
    hit = ORDER_CACHE.get((key, no))
    if hit and time.time() - hit[0] < ORDER_CACHE_TTL:
        return 200, hit[1]
    src = db.one("SELECT * FROM sources WHERE key=?", (key,))
    if not src or src["kind"] != "salesdoc":
        return 400, {"error": "Bu manbada buyurtma tarkibi yo'q"}
    src = dict(src)
    src["password"] = unseal(src["password"]) or ""
    if not src["username"] or not src["password"]:
        return 400, {"error": "Manba login/paroli kiritilmagan"}
    try:
        groups = parse_sd_order(_sd_get_page(src, "/orders/orders/view/id/" + quote(no, safe="")))
    except SourceError as e:
        return 502, {"error": str(e)}
    if not groups:
        return 502, {"error": "Buyurtma tarkibi o'qilmadi (SalesDoc sahifasi bo'sh yoki o'zgargan)"}
    res = {"order": no, "currency": r["currency"], "groups": groups}
    if len(ORDER_CACHE) > 500:
        ORDER_CACHE.clear()
    ORDER_CACHE[(key, no)] = (time.time(), res)
    return 200, res


SD_CURS = {}   # manba -> (vaqt, {valyuta id: nomi})
SD_TRANS = {1: "Buyurtma", 2: "Qaytarish", 3: "To'lov", 4: "Qarz", 5: "Konvertatsiya", 6: "Boshlang'ich qoldiq",
            7: "Mijozga qaytarilgan pul", 8: "Qarz hisobdan chiqarildi"}
SD_PAY = {"наличный cум": "naqd so'm", "безналичный cум": "naqdsiz so'm", "доллар сша": "dollar"}   # "C" — lotincha


def _sd_currencies(src):
    hit = SD_CURS.get(src["key"])
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    c = (_sd_get_json(src, "/catalog", {"all": {"currencies": ["id", "name"]}}) or {}).get("currencies") or []
    head = c[0] if c else []
    if "id" not in head or "name" not in head:
        raise SourceError("SalesDoc valyutalar ro'yxatini bermadi.")
    m = {str(r[head.index("id")]): str(r[head.index("name")]) for r in c[1:]}
    SD_CURS[src["key"]] = (time.time(), m)
    return m


def _sd_revise(src, ck):
    """SalesDoc → Финансы → Акт сверки (getClientData): mijozning barcha hisob-kitoblari."""
    curs = _sd_currencies(src)
    j = _sd_get_json(src, "/clients/finans/getClientData?" + urlencode(
        {"id": ck, "from": "", "to": (now().date() + timedelta(days=1)).isoformat(), "agent_id": ""}))
    res = j.get("result") if isinstance(j, dict) else None
    if not isinstance(res, dict) or not j.get("success"):
        raise SourceError("SalesDoc akt sverkani bermadi.")
    conv = {str(x.get("id")): x for x in res.get("convertion") or []}
    out = []
    for t in (res.get("initial") or []) + (res.get("transaction") or []):
        name = curs.get(str(t.get("currency_id")))
        if name is None:
            raise SourceError("SalesDoc noma'lum valyuta qaytardi.")
        no = str(t.get("iden") or "")
        no = "" if no == "0" else no
        cv = conv.get(no) if no else None
        out.append({"date": str(t.get("date") or ""), "cur": cur_code(name), "v": num(t.get("summa")),
                    "type": SD_TRANS.get(5 if cv else t.get("trans_type_id"), "Boshqa"), "no": no,
                    "pay": SD_PAY.get(name.strip().lower(), name), "note": str((cv or t).get("comment") or "").strip()})
    return out


LK_TRANS = {1: "To'lov", 2: "Boshlang'ich qoldiq", 3: "Qaytarish", 4: "Buyurtma", 5: "Xarajat", 6: "Bekor qilindi",
            7: "Buyurtma bekor qilindi", 8: "Qaytarish bekor qilindi", 9: "Boshqa", 10: "Buyurtma o'zgartirildi",
            11: "Buyurtma chegirmasi", 12: "Shaxsiy chegirma"}
LK_PAY = {"наличные": "naqd", "наличный": "naqd", "перечисление": "o'tkazma", "банковский счет": "bank"}


def _lk_revise(src, ck):
    """Linko → Баланс клиентов (statistics/market) → mijoz ustiga bosilganda ochiladigan hisob-kitob oynasi."""
    lk_cur = lambda n: "USD" if str(n or "").upper() in ("USD", "$", "DOLLAR") else "UZS"
    j = _lk_get(src, "sales/client_transaction/act/?" + urlencode(
        {"begin_date": "2000-01-01", "end_date": (now().date() + timedelta(days=1)).isoformat(),
         "market": ck, "group_by": 1, "with_payment": "true"}))
    if not isinstance(j, dict) or not isinstance(j.get("client_transactions"), list):
        raise SourceError("Linko akt sverkani bermadi.")
    names = {c.get("id"): c.get("name") for c in j.get("currencies") or []}
    out = []
    for t in j["client_transactions"]:
        for b in t.get("balances") or []:
            names.setdefault(b.get("id"), b.get("name"))
        if t.get("currency_id") not in names:
            raise SourceError("Linko noma'lum valyuta qaytardi.")
        pay = str(t.get("payment_type") or "").strip()
        # Linko'ning o'zi yozadigan "Заказ № 12 | izoh" boshi kerak emas: tur va raqam alohida ustunda
        note = re.sub(r"^(Заказ|Возврат|Оплата)( № \d+)?( \| |$)", "", str(t.get("comment") or "").strip())
        out.append({"date": str(t.get("created_date") or ""), "cur": lk_cur(names[t["currency_id"]]),
                    "v": num(t.get("amount")), "type": LK_TRANS.get(t.get("type"), "Boshqa"),
                    "no": str(t.get("order_return_id") or t.get("order_id") or ""),
                    "pay": LK_PAY.get(pay.lower(), pay), "note": note})
    return out


def revise_calc(tx, d_from, d_to):
    """Akt sverka: har valyuta alohida (SalesDoc sahifasi so'm va dollarni bitta balansga qo'shib yuboradi).
    Qoldiq — mijozning qarzi: musbat = qarzdor, manfiy = oldindan to'lagan. d_from'gacha bo'lgani — boshlang'ich qoldiq."""
    out = {}
    for t in sorted(tx, key=lambda x: x["date"]):   # barqaror: bir vaqtdagilar manba tartibida qoladi
        day, v = t["date"][:10], t["v"]
        if d_to and day > d_to:
            continue
        o = out.setdefault(t["cur"], {"open": 0.0, "debit": 0.0, "credit": 0.0, "close": 0.0, "rows": []})
        o["close"] -= v
        if d_from and day < d_from:
            o["open"] -= v
            continue
        o["debit" if v < 0 else "credit"] += abs(v)
        o["rows"].append({"date": t["date"], "type": t["type"], "no": t["no"], "pay": t["pay"],
                          "debit": -v if v < 0 else 0, "credit": v if v > 0 else 0, "bal": round(o["close"], 4),
                          "note": t["note"]})
    return [dict({k: round(x, 4) if isinstance(x, float) else x for k, x in out[c].items()}, cur=c)
            for c in ("UZS", "USD") if c in out]


def client_revise(u, qs):
    """Mijozning akt sverkasi (SalesDoc yoki Linko). Har kim faqat o'zi ko'radigan mijozniki ochiladi; akt — mijozning
    to'liq hisobi, ya'ni boshqa agent orqali olgan yuki ham kiradi (aks holda qoldiq to'g'ri chiqmaydi)."""
    g = lambda k: qs.get(k, [""])[0].strip()
    key, ck = g("source"), g("client_key")
    scope = user_scope(u)
    r = next((x for x in db.q("SELECT * FROM debts WHERE source=? AND client_id=? AND client_id<>''", (key, ck))
              if in_scope(scope, x)), None)
    src = db.one("SELECT * FROM sources WHERE key=?", (key,))
    ok = {"salesdoc": r"[A-Za-z0-9]+_\d+", "linko": r"\d+"}.get(src["kind"]) if src else None
    if not r or not ok or not re.fullmatch(ok, ck, re.A):
        return 404, {"error": "Bu mijoz uchun akt sverka yo'q"}
    d_from, d_to = g("from"), g("to")
    for d in (d_from, d_to):
        try:
            if d and datetime.strptime(d, "%Y-%m-%d").strftime("%Y-%m-%d") != d:
                raise ValueError
        except ValueError:
            return 400, {"error": "Sana noto'g'ri"}
    if d_from and d_to and d_from > d_to:
        return 400, {"error": "Boshlanish sanasi tugash sanasidan keyin bo'lmasin"}
    src = dict(src)
    src["password"] = unseal(src["password"]) or ""
    if not src["username"] or not src["password"]:
        return 400, {"error": "Manba login/paroli kiritilmagan"}
    try:
        tx = (_lk_revise if src["kind"] == "linko" else _sd_revise)(src, ck)
        return 200, {"client": r["client"], "source": src["title"], "from": d_from, "to": d_to,
                     "curs": revise_calc(tx, d_from, d_to)}
    except SourceError as e:
        return 502, {"error": str(e).replace("qarzdorlik ma'lumotini", "akt sverkani")}


def fetch_salesdoc(src):
    if not src["username"] or not src["password"]:
        raise SourceError("Login/parol kiritilmagan.")
    rows, start, size, total, fetched = [], 0, 2000, None, 0
    sample, seen = None, set()
    while True:
        q = urlencode({"type": "debt", "status": "2", "page": "index", "draw": "1",
                       "start": start, "length": size, "_": int(time.time() * 1000)})
        j = _sd_get_json(src, "/clients/computation/AjaxIndex?" + q)
        data = j.get("data") or []
        if total is None:
            total = int(num(j.get("recordsFiltered") or len(data)))
        fetched += len(data)
        for d in data:
            # sahifalar orasida yangi buyurtma qo'shilsa, bitta buyurtma ikki sahifada kelishi mumkin
            eid = str(d.get("id") or "")
            if eid:
                if eid in seen:
                    continue
                seen.add(eid)
            if sample is None:
                sample = d
            debt = -num(d.get("dolg"))
            if abs(debt) < 0.005:
                continue
            de = d.get("day_exp")
            rows.append({
                "ext_id": str(d.get("id") or ""), "order_no": str(d.get("iden") or ""),
                "client_id": str(d.get("client_id") or ""), "client": (d.get("client") or "").strip(),
                "firm": (d.get("firm_name") or "").strip(), "agent": (d.get("agent") or "").strip() or "—",
                "currency": cur_code(d.get("currency")), "cur_raw": d.get("currency") or "",
                "debt": debt, "total": -num(d.get("summa")), "paid": num(d.get("computation")),
                "date": ru_date(d.get("date")), "due": ru_date(d.get("date_exp")),
                "day_exp": int(de) if isinstance(de, (int, float)) or str(de or "").lstrip("-").isdigit() else None,
                "phone": d.get("tel") or "", "city": d.get("city_name") or "",
                "category": d.get("clientCategory") or "", "price_type": d.get("priceType") or "",
                "client_balance": -num(d.get("client_balans")),
            })
        start += size
        if not data or start >= total:
            break
    if total and fetched < total * 0.95:
        raise SourceError(f"SalesDoc ma'lumotni to'liq bermadi: {fetched} / {total} ta yozuv. "
                          "Eski ma'lumot saqlab qolindi, keyingi yangilashda qayta urinadi.")
    return rows, sample


# ============================================================== Linko
LK_SESS = {}
LK_LOCK = threading.Lock()


def _lk_host(server):
    server = (server or "").strip().lower()
    server = re.sub(r"^https?://", "", server).split("/")[0]
    if server.endswith(".linko.uz"):
        return server
    return server + ".linko.uz"


def _lk_login(src):
    host = _lk_host(src["host"])
    body = json.dumps({"can_handle_2fa": True, "username": src["username"], "password": src["password"]}).encode()
    st, _, _, page = http_req(host, "POST", "/ru/api/v1/main/user/auth/", body,
                              {"Content-Type": "application/json", "Accept": "application/json"})
    try:
        j = json.loads(page)
    except ValueError:
        j = {}
    if st >= 400 or not isinstance(j, dict):
        msg = ""
        if isinstance(j, dict):
            msg = "; ".join(str(v[0] if isinstance(v, list) and v else v) for v in j.values())[:200]
        raise SourceError("Linko login yoki parolni qabul qilmadi" + (f": {msg}" if msg else ".")
                          + " Server nomi (masalan: rafiq) to'g'riligini ham tekshiring.")
    if j.get("verify_by_sms"):
        raise SourceError("Linko bu akkaunt uchun SMS tasdiqlashni so'rayapti — avtomatik kirib bo'lmaydi. "
                          "2FA o'chirilgan alohida (faqat ko'rish huquqli) foydalanuvchi oching.")
    tok = j.get("token")
    if not tok:
        raise SourceError("Linko token bermadi.")
    return tok


def _lk_get(src, path):
    host = _lk_host(src["host"])
    sig = (host, src["username"], src["password"])
    with LK_LOCK:
        s = LK_SESS.get(src["key"])
        if not s or s["sig"] != sig:
            s = LK_SESS[src["key"]] = {"token": None, "sig": sig}
    st = 0
    for _ in range(2):
        if not s["token"]:
            s["token"] = _lk_login(src)
        st, _, _, page = http_req(host, "GET", "/ru/api/v1/" + path.lstrip("/"),
                                  headers={"Authorization": "Token " + s["token"], "Accept": "application/json"},
                                  timeout=180)
        if st == 200:
            try:
                return json.loads(page)
            except ValueError:
                raise SourceError("Linko JSON bermadi.")
        if st == 401:
            s["token"] = None
            continue
        break
    raise SourceError(f"Linko qarzdorlik ma'lumotini bermadi (HTTP {st}).")


def _pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            v = d[k]
            if isinstance(v, dict):
                return v.get("name") or v.get("full_name") or v.get("title") or v.get("username") or ""
            return v
    return ""


def _lk_all(src, path, limit_pages=100):
    """DRF sahifalangan ro'yxatni to'liq yig'adi."""
    out, page = [], 1
    sep = "&" if "?" in path else "?"
    while page <= limit_pages:
        j = _lk_get(src, f"{path}{sep}page={page}&page_size=500")
        items = j.get("results") if isinstance(j, dict) else j
        out.extend(x for x in (items or []) if isinstance(x, dict))
        if not isinstance(j, dict) or not j.get("next") or not items:
            break
        page += 1
    return out


def _lk_person(p):
    if not isinstance(p, dict):
        return str(p or "")
    return " ".join(x for x in (str(p.get("first_name") or "").strip(), str(p.get("second_name") or "").strip()) if x)         or str(p.get("name") or p.get("full_name") or "")


def fetch_linko(src):
    if not src["host"] or not src["username"] or not src["password"]:
        raise SourceError("Server nomi, login yoki parol kiritilmagan.")
    # 1) agentlar ro'yxati, so'ng har bir agent bo'yicha mijozlar balansi
    #    (Linko'ning "Баланс клиентов" sahifasidagi agent filtri bilan bir xil natija)
    balances = []
    for a in _lk_all(src, "stats/client_balances_expanded_by_responsible_agent/"):
        if not a.get("id"):
            continue
        name = str(a.get("name") or "").strip() or "—"
        for b in _lk_all(src, f"sales/client_balances/?agent={a['id']}"):
            b["_agent"] = name
            balances.append(b)
    # 2) mijoz (savdo nuqtasi) ma'lumotlari: mas'ul agent, hudud, turi
    markets = {}
    try:
        for m in _lk_all(src, "market/market/"):
            cid = (m.get("client") or {}).get("id") if isinstance(m.get("client"), dict) else None
            markets[str(cid or m.get("id"))] = m
    except SourceError as e:
        log(f"[linko] market ro'yxati olinmadi: {e}")
    today = datetime.now(TZ).date()
    rows, sample = [], None
    for b in balances:
        if sample is None:
            sample = {"balance": {k: v for k, v in b.items() if k != "_agent"}, "agent": b.get("_agent"),
                      "market": markets.get(str(b.get("id")))}
        cid = str(b.get("id") or "")
        m = markets.get(cid) or {}
        agent = b.get("_agent") or _lk_person(m.get("responsible_agent")) or "—"
        due, day_exp = str(b.get("payment_deadline") or "")[:10], None
        if due:
            try:
                day_exp = (datetime.strptime(due, "%Y-%m-%d").date() - today).days
            except ValueError:
                pass
        curs = b.get("currencies") if isinstance(b.get("currencies"), list) else []
        if not curs:
            curs = [{"name": "SUM", "cash": b.get("total"), "bank": 0}]
        for c in curs:
            bal = num(c.get("cash")) + num(c.get("bank"))
            debt = -bal
            if debt < 0.005:
                continue
            cname = str(c.get("name") or "").upper()
            cur = "USD" if cname in ("USD", "$", "DOLLAR") else "UZS"
            rows.append({
                "ext_id": f"{cid}-{c.get('id') or cname}", "order_no": "",
                "client_id": cid, "client": str(b.get("name") or m.get("name") or ""),
                "firm": str(m.get("contact_name") or ""), "agent": agent,
                "currency": cur, "cur_raw": cname, "debt": debt, "total": 0, "paid": 0,
                "date": str(m.get("last_order_date") or "")[:10] if str(m.get("last_order_date") or "") > "2020-01-01" else "",
                "due": due, "day_exp": day_exp,
                "phone": str(m.get("phone") or m.get("phone_number") or ""),
                "city": str(_pick(m, "border", "branch") or ""),
                "category": str(_pick(m, "market_type") or ""), "price_type": "",
                "client_balance": debt,
            })
    return rows, sample


# ============================================================== Linko Excel import
def import_linko_excel(raw, known=None):
    """known: {normallashtirilgan mijoz nomi: Linko client_id} — avval API orqali kelgan mijozlar kaliti saqlanib
    qolishi uchun (aks holda kutilayotgan to'lovlar va qarz yoshi boshqa mijozga "ko'chib" ketadi)."""
    known = known or {}
    try:
        import openpyxl
    except ImportError:
        raise SourceError("Excel o'qish uchun openpyxl kerak: pip install openpyxl")
    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    all_rows = list(ws.iter_rows(values_only=True))
    if not all_rows:
        raise SourceError("Fayl bo'sh.")
    head = [str(c or "").strip() for c in all_rows[0]]
    low = [h.lower() for h in head]

    def col(*names, default=None):
        for n in names:
            for i, h in enumerate(low):
                if n in h:
                    return i
        return default

    # Linko eksporti: № | Клиент | Тип | Агент | Описание | Номер телефона | Территория | ... | Баланс по всем
    # Mijoz va balans ustunlari sarlavha bo'yicha topilishi shart: boshqa fayl yuklansa, qarzlar "axlat" bilan
    # almashib ketmasin
    c_client = col("клиент", "mijoz", "client")
    c_total = col("по всем", "jami", "total")
    if c_client is None or c_total is None or c_client == c_total:
        raise SourceError("Fayl ustunlari tanilmadi: birinchi qatorda \"Клиент\" va \"Баланс по всем\" ustunlari "
                          "bo'lishi kerak (Linko → Баланс клиентов → Excel).")
    c_type = col("тип", default=2)
    c_agent = col("агент", "agent", default=3)
    c_desc = col("описан", "izoh", default=4)
    c_phone = col("телеф", "phone", default=5)
    c_zone = col("террит", "hudud", default=6)
    out = []
    for r in all_rows[1:]:
        if not r or c_client >= len(r) or not r[c_client] or str(r[c_client]).strip().upper() == "SUM":
            continue
        bal = num(r[c_total]) if c_total < len(r) else 0
        debt = -bal
        if abs(debt) < 0.005:
            continue
        g = lambda i: str(r[i]).strip() if i is not None and i < len(r) and r[i] is not None else ""
        name = g(c_client)
        # "№" ustuni — faqat qator raqami, har eksportda o'zgaradi: mijoz kaliti sifatida ishlatilmaydi.
        # API'dan ma'lum bo'lgan mijozga uning Linko ID'si, qolganlariga bo'sh (kalit = mijoz nomi).
        cid = known.get(_nm(name), "")
        out.append({
            "ext_id": f"{cid}-xls" if cid else name, "order_no": "", "client_id": cid, "client": name,
            "firm": g(c_desc),
            "agent": g(c_agent) or "—", "currency": "UZS", "cur_raw": "", "debt": debt, "total": 0, "paid": 0,
            "date": "", "due": "", "day_exp": None, "phone": g(c_phone), "city": g(c_zone),
            "category": g(c_type), "price_type": "", "client_balance": debt})
    return out


# ============================================================== sinxronlash
SYNC_LOCK = threading.Lock()
SYNC_STATE = {"running": False, "current": None}
COLS = ["ext_id", "order_no", "client_id", "client", "firm", "agent", "currency", "cur_raw", "debt", "total", "paid",
        "date", "due", "day_exp", "phone", "city", "category", "price_type", "client_balance"]


SANITY_MIN_RATIO = 0.5   # yozuvlar soni yoki jami qarz oldingisining shu ulushidan pastga tushsa — shubhali
SANITY_MIN_ROWS = 10     # bundan kam yozuvli valyutalar tekshirilmaydi (kichik ro'yxatda keskin o'zgarish tabiiy)
SANITY_SMALL_ALL_GONE = 2   # kichik ro'yxatda: shuncha va undan ko'p qarz bir vaqtda hammasi yo'qolsa — shubhali


class SuspiciousData(SourceError):
    """Saytdan kelgan natija oldingisidan keskin kam — ehtimol nosozlik. Admin tasdiqlamaguncha bazaga yozilmaydi."""


def ckey(r):
    """Mijoz kaliti — SQL'dagi CKEY bilan bir xil: client_id bo'lsa u, bo'lmasa mijoz nomi."""
    return str(r.get("client_id") or "") or str(r.get("client") or "")


def _nm(s):
    return " ".join(str(s or "").lower().split())


def client_terms():
    """{(manba, mijoz kaliti): to'lov muddati (kun)} — admin mijozga alohida muddat qo'ygan bo'lsa (manba
    sozlamasidagi muddat o'rniga ishlatiladi: muddati o'tganini hisoblashda ham, limitda ham)."""
    return {(r["source"], r["client_key"]): r["days"] for r in db.q("SELECT source, client_key, days FROM client_terms")}


def check_sanity(key, rows):
    """Yangi natijani bazadagi oldingisi bilan solishtiradi. Sayt bo'sh yoki yarim javob qaytarsa (huquq o'zgargan,
    filtr, vaqtinchalik nosozlik) — eski ma'lumot o'chirilmaydi va kutilayotgan to'lovlar "tasdiqlanib" ketmaydi."""
    prev = db.q("SELECT currency, COUNT(*) AS n, SUM(debt) AS s FROM debts WHERE source=? AND debt>0 "
                "GROUP BY currency", (key,))
    new = {}
    for r in rows:
        if (r.get("debt") or 0) > 0:
            n, s = new.get(r["currency"], (0, 0.0))
            new[r["currency"]] = (n + 1, s + r["debt"])
    probs = []
    prev_n = sum(p["n"] for p in prev)
    if prev_n and not new:   # sayt umuman bo'sh qaytardi — ro'yxat qancha kichik bo'lmasin
        probs.append(f"sayt bo'sh javob qaytardi (oldin {prev_n} ta qarz yozuvi bor edi)")
    for p in [] if probs else prev:
        n, s = new.get(p["currency"], (0, 0.0))
        if p["n"] < SANITY_MIN_ROWS:
            # kichik ro'yxat: bir nechta qarz bir vaqtda yopilishi tabiiy, lekin hammasi birdan yo'qolsa — shubhali
            if n == 0 and p["n"] >= SANITY_SMALL_ALL_GONE:
                probs.append(f"{p['currency']} bo'yicha {p['n']} ta qarzning hammasi birdan yo'qoldi")
            continue
        if n < p["n"] * SANITY_MIN_RATIO or s < p["s"] * SANITY_MIN_RATIO:
            probs.append(f"{n} ta yozuv, {fmt_money(s, p['currency'])} "
                         f"(oldin {p['n']} ta, {fmt_money(p['s'], p['currency'])})")
    if probs:
        raise SuspiciousData("Saytdan shubhali natija keldi: " + "; ".join(probs)
                             + ". Eski ma'lumot saqlab qolindi. Agar bu to'g'ri bo'lsa (masalan, ko'p qarz haqiqatan "
                             "yopilgan) — Admin panel → Manbalar'da qo'lda yangilab, tasdiqlang.")


def update_layers(key, rows, n=None, names=None, terms=None):
    """Balans bo'yicha manbalar (Linko) uchun qarz yoshini kuzatish, FIFO: qarz oshsa — bugungi sana bilan yangi
    "qatlam" qo'shiladi; kamaysa — to'lov eng eski qatlamdan boshlab yopadi.
    Mijoz birinchi marta ko'rilganda qarz qachon paydo bo'lgani noma'lum: oxirgi buyurtma sanasi (bo'lmasa bugun)
    bilan "taxminiy" (exact=0) qatlam ochiladi. Bu qarz yoshining pastki chegarasi — ya'ni muddati o'tgan qarzni
    hech qachon yashirmaydi; to'lovlar bilan taxminiy qatlam yopilgach, yosh aniq bo'lib boradi.
    n — manba muddati (kun), terms — mijozga alohida muddatlar {(manba, kalit): kun},
    names — {(mijoz kaliti, valyuta): (mijoz, agent)}.
    Qaytaradi: qarz hodisalari (yuk / to'lov, to'lovda — necha kun kechikkani) debt_events uchun. Manba birinchi
    marta kuzatilayotganda hodisa yozilmaydi (bor qarzning hammasi "yangi yuk" bo'lib ketmasin).
    db.lock ichida, commit'siz chaqiriladi."""
    names = names or {}
    today_d = now().date()
    today = today_d.isoformat()
    debt, seed = {}, {}
    for r in rows:
        if (r.get("debt") or 0) <= 0:
            continue
        k = (ckey(r), r["currency"])
        debt[k] = debt.get(k, 0.0) + r["debt"]
        d = _ship_date(r.get("date"))
        if d and d.isoformat() <= today:
            seed[k] = max(seed.get(k, ""), d.isoformat())
    layers = {}
    for l in db.c.execute("SELECT id, client_key, currency, since, amount, exact FROM debt_layers WHERE source=? "
                          "ORDER BY since, id", (key,)).fetchall():
        layers.setdefault((l["client_key"], l["currency"]), []).append(dict(l))
    tracked = bool(layers)
    events = []

    terms = terms or {}

    def late(since, k):   # qatlam yopilganda: muddatidan necha kun o'tib yopildi (0 va manfiy — o'z vaqtida)
        d, nn = _ship_date(since), terms.get((key, k[0])) or n
        return (today_d - d).days - int(nn) if nn and d else None

    def ev(kind, k, amount, days_late=None, exact=1):
        if tracked:
            cl, ag = names.get(k, ("", ""))
            events.append((kind, k[0], cl, ag, k[1], amount, "", days_late, exact))

    for k in set(layers) - set(debt):   # qarz to'liq yopildi
        for l in layers[k]:
            ev("pay", k, l["amount"], late(l["since"], k), l["exact"])
        db.c.execute("DELETE FROM debt_layers WHERE source=? AND client_key=? AND currency=?", (key, *k))
    ins = "INSERT INTO debt_layers(source, client_key, currency, since, amount, exact) VALUES(?,?,?,?,?,?)"
    for k, amt in debt.items():
        e = 0.01 if k[1] == "USD" else 1
        ls = layers.get(k)
        if not ls:
            db.c.execute(ins, (key, *k, seed.get(k) or today, amt, 0))
            ev("ship", k, amt, None, 0)
            continue
        have = sum(l["amount"] for l in ls)
        if amt > have + e:       # yangi yuk (yoki boshqa sabab bilan qarz oshdi)
            db.c.execute(ins, (key, *k, today, amt - have, 1))
            ev("ship", k, amt - have)
        elif amt < have - e:     # to'lov: eng eski qatlamdan yopamiz
            rest = have - amt
            for l in ls:
                if rest <= e:
                    break
                if l["amount"] <= rest + e:
                    db.c.execute("DELETE FROM debt_layers WHERE id=?", (l["id"],))
                    part = l["amount"]
                    rest -= l["amount"]
                else:
                    db.c.execute("UPDATE debt_layers SET amount=? WHERE id=?", (l["amount"] - rest, l["id"]))
                    part, rest = rest, 0
                ev("pay", k, part, late(l["since"], k), l["exact"])
    return events


def order_events(key, prev, rows, n, terms=None):
    """Buyurtma darajasidagi manba (SalesDoc): oldingi va yangi holatni buyurtma ID bo'yicha solishtirib,
    yuk (yangi/oshgan qarz) va to'lov (kamaygan/yopilgan qarz, muddatidan necha kun o'tib) hodisalarini chiqaradi."""
    today = now().date()

    terms = terms or {}

    def late(r):
        d, nn = _ship_date(r.get("date")), (terms.get((key, ckey(r))) or n)
        due = d + timedelta(days=int(nn)) if nn and d else _ship_date(r.get("due"))
        return (today - due).days if due else None

    old = {r["ext_id"]: r for r in prev if r.get("ext_id") and (r.get("debt") or 0) > 0}
    new = {r["ext_id"]: r for r in rows if r.get("ext_id") and (r.get("debt") or 0) > 0}
    out = []
    for eid, r in new.items():
        o = old.get(eid)
        diff = r["debt"] - (o["debt"] if o else 0)
        e = 0.01 if r["currency"] == "USD" else 1
        if diff > e:
            out.append(("ship", ckey(r), r.get("client"), r.get("agent"), r["currency"], diff,
                        r.get("order_no") or "", None, 1))
        elif diff < -e:
            out.append(("pay", ckey(r), r.get("client"), r.get("agent"), r["currency"], -diff,
                        r.get("order_no") or "", late(o), 1))
    for eid, o in old.items():
        if eid not in new:   # buyurtma qarzi to'liq yopildi
            out.append(("pay", ckey(o), o.get("client"), o.get("agent"), o["currency"], o["debt"],
                        o.get("order_no") or "", late(o), 1))
    return out


def store_rows(key, rows, sample=None, force=False):
    with db.lock:
        try:
            if not force:
                check_sanity(key, rows)
            src = db.one("SELECT kind, overdue_days FROM sources WHERE key=?", (key,)) or {}
            prev = [dict(r) for r in db.c.execute("SELECT * FROM debts WHERE source=?", (key,)).fetchall()]
            db.c.execute("DELETE FROM debts WHERE source=?", (key,))
            db.c.executemany(
                f"INSERT INTO debts(source, {', '.join(COLS)}) VALUES(?, {', '.join('?' * len(COLS))})",
                [(key, *[r.get(c) for c in COLS]) for r in rows])
            if src.get("kind") == "linko":
                names = {(ckey(r), r["currency"]): (r.get("client") or "", r.get("agent") or "")
                         for r in prev + list(rows)}
                events = update_layers(key, rows, src.get("overdue_days"), names, client_terms())
            else:   # birinchi yuklashda (oldingi holat yo'q) hodisa yozilmaydi
                events = order_events(key, prev, rows, src.get("overdue_days"), client_terms()) if prev else []
            ts = now_s()
            db.c.executemany("INSERT INTO debt_events(ts, source, client_key, client, agent, currency, kind, amount, "
                             "ref, days_late, exact) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             [(ts, key, e[1], e[2], e[3], e[4], e[0], e[5], e[6], e[7], e[8]) for e in events])
            db.c.execute("UPDATE sources SET last_sync=?, last_ok=?, last_error=NULL, rows=?, "
                         "sample=COALESCE(?, sample) WHERE key=?",
                         (now_s(), now_s(), len(rows),
                          json.dumps(sample, ensure_ascii=False)[:20000] if sample else None, key))
            db.c.commit()
        except Exception:
            db.c.rollback()   # yarim yozilgan holat qolmasin
            raise
    try:
        relink_payments(key, rows)
        match_payments(key)
    except Exception:
        traceback.print_exc()
    try:
        tidy_promises(key, rows)
    except Exception:
        traceback.print_exc()
    try:
        take_snapshot(key)
    except Exception:
        traceback.print_exc()


# ============================================================== tarix (kunlik surat)
HISTORY_DAYS = 90      # dinamika grafigi va to'lov intizomi shuncha kun bo'yicha
HISTORY_KEEP = 730     # surat va hodisalar 2 yil saqlanadi


def take_snapshot(key):
    """Manbaning bugungi holati (har mijoz × valyuta × agent: qarz, muddati o'tgan qismi, eng ko'p kechikish).
    Har yangilashda bugungi surat qayta yoziladi — kun oxiridagi holat qoladi."""
    rows = db.q("SELECT * FROM debts WHERE source=? AND debt>0", (key,))
    apply_overdue(rows)
    agg = {}
    for r in rows:
        a = agg.setdefault((ckey(r), r["currency"], r["agent"] or "—"),
                           {"client": r["client"], "city": r["city"], "debt": 0.0, "overdue": 0.0, "max_late": None})
        a["debt"] += r["debt"]
        de = r.get("day_exp")
        if de is not None and de < 0:
            a["overdue"] += r["debt"]
            a["max_late"] = max(a["max_late"] or 0, -de)
    day = now().strftime("%Y-%m-%d")
    with db.lock:
        try:
            db.c.execute("DELETE FROM debt_snapshots WHERE day=? AND source=?", (day, key))
            db.c.executemany("INSERT INTO debt_snapshots(day, source, client_key, currency, agent, client, city, debt, "
                             "overdue, max_late) VALUES(?,?,?,?,?,?,?,?,?,?)",
                             [(day, key, k[0], k[1], k[2], a["client"], a["city"], a["debt"], a["overdue"],
                               a["max_late"]) for k, a in agg.items()])
            db.c.execute("INSERT OR IGNORE INTO snapshot_runs(day, source) VALUES(?,?)", (day, key))
            db.c.executemany("INSERT OR IGNORE INTO clients_seen(source, client_key, first_day) VALUES(?,?,?)",
                             [(key, ck, day) for ck in {k[0] for k in agg}])
            db.c.execute("INSERT OR IGNORE INTO settings(k, v) VALUES('history_since', ?)", (day,))
            db.c.commit()
        except Exception:
            db.c.rollback()
            raise


# ============================================================== kredit limiti
# Koeffitsient = mijozning odatdagi qarz hajmidan (oylik nasiya xaridi × muddat/30) necha barobar ko'p ruxsat beriladi.
# Masalan, "yaxshi" mijoz oyiga 30 mln nasiyaga olsa va muddati 15 kun bo'lsa: odatdagi qarzi ~15 mln,
# limiti 15 × 1.3 ≈ 19.5 mln — odatda limitning ~77% i ishlatiladi.
LIMIT_DEFAULTS = {"k_excellent": 1.5, "k_good": 1.3, "k_mid": 1.0, "k_bad": 0.6,
                  "new_days": 90, "new_cap_uzs": 5_000_000, "new_cap_usd": 500, "warn_pct": 90}


def limit_policy():
    try:
        p = json.loads(setting("limit_policy", "{}") or "{}")
    except ValueError:
        p = {}
    return {k: type(v)(p[k]) if isinstance(p.get(k), (int, float)) else v for k, v in LIMIT_DEFAULTS.items()}


def _nice(v, cur):
    """Limitni yaxlitlash (pastga): so'm — 100 mingga, dollar — 10 ga."""
    step = 10 if cur == "USD" else 100_000
    return max(0, int(v // step) * step)


def limit_grade(cur_od, n, ontime, max_late, pol):
    """To'lov intizomi koeffitsienti va izohi. cur_od — hozirgi eng ko'p kechikish (kun); n, ontime, max_late —
    so'nggi 90 kunda yopilgan qarzlar soni, o'z vaqtida yopilgani, eng ko'p kechikish."""
    max_late = max_late or 0
    if cur_od > 90:
        return 0.0, "faqat naqd: qarzi 90 kundan ko'p kechikkan"
    if cur_od > 30:
        return pol["k_bad"], "yomon: qarzi 30 kundan ko'p kechikkan"
    if max_late > 60:
        return pol["k_bad"], "yomon: yaqinda 60 kundan ko'p kechiktirgan"
    if n >= 3:
        r = ontime / n
        if r >= 0.9 and max_late <= 3:
            k, why = pol["k_excellent"], f"a'lo: {ontime} / {n} qarz o'z vaqtida yopilgan"
        elif r >= 0.7:
            k, why = pol["k_good"], f"yaxshi: {ontime} / {n} qarz o'z vaqtida yopilgan"
        elif r >= 0.4:
            k, why = pol["k_mid"], f"o'rta: {ontime} / {n} qarz o'z vaqtida yopilgan"
        else:
            k, why = pol["k_bad"], f"yomon: {ontime} / {n} qarz o'z vaqtida yopilgan"
    elif cur_od > 0:
        k, why = pol["k_mid"], "o'rta: to'lov tarixi kam, hozir muddati o'tgan qarzi bor"
    else:
        k, why = pol["k_good"], "yaxshi deb olindi: to'lov tarixi hali kam"
    if cur_od > 7 and k > pol["k_mid"]:
        k, why = pol["k_mid"], why + f"; hozir {cur_od} kun kechikkani uchun o'rta darajaga tushirildi"
    return k, why


def compute_limits(rows):
    """Har bir mijoz × valyuta uchun kredit limiti. rows — ko'rinadigan qarz qatorlari (apply_overdue'dan keyin).
        limit = oylik nasiya xaridi × (to'lov muddati / 30) × intizom koeffitsienti
    Oylik xarid — kattasi: (a) tizim kuzatgan yuklar (oxirgi 180 kun, kuzatuv qisqa bo'lsa — shuncha kun bo'yicha),
    (b) hozirgi qarzdan: u taxminan muddat ichida olingan yuk, ya'ni oylik xarid ≈ qarz × 30 / muddat
        (30 kundan ko'p kechikkan mijozda — faqat muddati o'tmagan qismi).
    Yangi mijoz (manba kuzatuvi boshlangandan keyin paydo bo'lgan, new_days kundan yosh) — new_cap bilan cheklanadi.
    Admin qo'ygan limit taklifdan ustun turadi. Ishonch: kuzatuv 30 kundan kam — past, 90 dan kam — o'rta."""
    pol = limit_policy()
    today = now().date()
    cl = {}
    for r in rows:
        c = cl.setdefault((r["source"], ckey(r), r["currency"]), {"debt": 0.0, "fresh": 0.0, "cur_od": 0})
        c["debt"] += r["debt"]
        de = r.get("day_exp")
        if de is None or de >= 0:
            c["fresh"] += r["debt"]
        else:
            c["cur_od"] = max(c["cur_od"], -de)
    if not cl:
        return {}
    srcs = {r["key"]: r["overdue_days"] for r in db.q("SELECT key, overdue_days FROM sources")}
    terms = client_terms()
    start = {r["source"]: _ship_date(r["d"]) for r in db.q("SELECT source, MIN(day) AS d FROM snapshot_runs GROUP BY source")}
    seen = {(r["source"], r["client_key"]): r["first_day"] for r in db.q("SELECT * FROM clients_seen")}
    s90 = (now() - timedelta(days=90)).strftime("%Y-%m-%d")
    s180 = (now() - timedelta(days=180)).strftime("%Y-%m-%d")
    ev = {(e["source"], e["client_key"], e["currency"]): e for e in db.q(
        "SELECT source, client_key, currency, SUM(CASE WHEN kind='ship' THEN amount ELSE 0 END) AS ship, "
        "SUM(CASE WHEN kind='pay' AND ts>=? AND days_late IS NOT NULL THEN 1 ELSE 0 END) AS n, "
        "SUM(CASE WHEN kind='pay' AND ts>=? AND days_late IS NOT NULL AND days_late<=0 THEN 1 ELSE 0 END) AS ontime, "
        "MAX(CASE WHEN kind='pay' AND ts>=? THEN days_late END) AS max_late "
        "FROM debt_events WHERE ts>=? GROUP BY source, client_key, currency", (s90, s90, s90, s180))}
    manual = {(r["source"], r["client_key"], r["currency"]): r for r in db.q(
        "SELECT l.*, u.full_name AS by_name FROM client_limits l LEFT JOIN users u ON u.id=l.set_by")}
    out = {}
    for (src, ck, cur), c in cl.items():
        term = int(terms.get((src, ck)) or srcs.get(src) or 30)
        s0 = start.get(src)
        tracked = (today - s0).days + 1 if s0 else 0
        e = ev.get((src, ck, cur)) or {}
        by_ship = (e.get("ship") or 0) / max(1, min(180, tracked)) * 30 if tracked >= 30 else (e.get("ship") or 0)
        # qarzdan baho: 30 kungacha kechikkan qarz ham hajmga kiradi (aks holda ozgina kechikkan mijozning limiti 0
        # bo'lib qolardi); 30 kundan ko'p kechikkan qarz — yo'q
        by_debt = (c["debt"] if c["cur_od"] <= 30 else c["fresh"]) * 30 / term
        purch = max(by_ship, by_debt)
        basis = "kuzatilgan yuklar" if by_ship >= by_debt and by_ship > 0 else "hozirgi qarz"
        k, why = limit_grade(c["cur_od"], e.get("n") or 0, e.get("ontime") or 0, e.get("max_late"), pol)
        sug = purch * term / 30 * k
        first = _ship_date(seen.get((src, ck)))
        new = bool(first and s0 and first > s0 and (today - first).days < pol["new_days"])
        cap = pol["new_cap_usd"] if cur == "USD" else pol["new_cap_uzs"]
        if new:
            sug = min(sug, cap)
        sug = _nice(sug, cur)
        m = manual.get((src, ck, cur))
        lim = m["amount"] if m else sug
        out.setdefault(f"{src}|{ck}", {})[cur] = {
            "limit": lim, "suggested": sug, "used": round(c["debt"], 2), "over": round(max(0.0, c["debt"] - lim), 2),
            "pct": round(c["debt"] / lim * 100, 1) if lim > 0 else None,
            "manual": {"amount": m["amount"], "note": m["note"] or "", "by": m["by_name"] or "", "at": m["set_at"]}
            if m else None,
            "purch": round(purch), "basis": basis, "term": term, "term_custom": (src, ck) in terms, "k": k,
            "grade": why, "tracked": tracked, "new": new,
            "conf": "past" if tracked < 30 else "o'rta" if tracked < 90 else "yuqori"}
    return out


def limits_save(u, b):
    """Admin: mijozga qo'lda limit (bo'sh — tizim taklifiga qaytadi) va alohida to'lov muddati (bo'sh — manba
    muddati). Har o'zgarish limit_log'ga yoziladi."""
    src, ck = str(b.get("source") or ""), str(b.get("client_key") or "")
    cur = "USD" if b.get("currency") == "USD" else "UZS"
    note = str(b.get("note") or "").strip()[:300]
    if not db.one("SELECT 1 FROM sources WHERE key=?", (src,)) or not ck:
        return 404, {"error": "Mijoz topilmadi"}

    def parse(v, lo, hi, what):
        v = str(v if v is not None else "").replace(" ", "").replace(",", ".")
        if v == "":
            return None
        try:
            x = float(v)
        except ValueError:
            raise ValueError(f"{what} noto'g'ri")
        if not lo <= x <= hi:
            raise ValueError(f"{what} {lo:g}–{hi:g} oralig'ida bo'lsin")
        return x
    try:
        amount = parse(b.get("amount"), 0, 1e13, "Limit")
        days = parse(b.get("terms_days"), 1, 365, "To'lov muddati")
    except ValueError as e:
        return 400, {"error": str(e)}
    ts, client = now_s(), str(b.get("client") or "")[:200]
    old_l = db.one("SELECT amount FROM client_limits WHERE source=? AND client_key=? AND currency=?", (src, ck, cur))
    old_t = db.one("SELECT days FROM client_terms WHERE source=? AND client_key=?", (src, ck))
    log_rows = []
    if (old_l and old_l["amount"]) != amount or (old_l is None) != (amount is None):
        if amount is None:
            db.x("DELETE FROM client_limits WHERE source=? AND client_key=? AND currency=?", (src, ck, cur))
        else:
            db.x("INSERT INTO client_limits(source, client_key, currency, amount, note, set_by, set_at) "
                 "VALUES(?,?,?,?,?,?,?) ON CONFLICT(source, client_key, currency) DO UPDATE SET amount=excluded.amount, "
                 "note=excluded.note, set_by=excluded.set_by, set_at=excluded.set_at",
                 (src, ck, cur, amount, note, u["id"], ts))
        log_rows.append((f"limit {cur}", "taklif" if old_l is None else fmt_money(old_l["amount"], cur),
                         "taklif" if amount is None else fmt_money(amount, cur)))
    elif amount is not None and note:
        db.x("UPDATE client_limits SET note=?, set_by=?, set_at=? WHERE source=? AND client_key=? AND currency=?",
             (note, u["id"], ts, src, ck, cur))
    new_days = int(days) if days is not None else None
    if (old_t["days"] if old_t else None) != new_days:
        if new_days is None:
            db.x("DELETE FROM client_terms WHERE source=? AND client_key=?", (src, ck))
        else:
            db.x("INSERT INTO client_terms(source, client_key, days, note, set_by, set_at) VALUES(?,?,?,?,?,?) "
                 "ON CONFLICT(source, client_key) DO UPDATE SET days=excluded.days, note=excluded.note, "
                 "set_by=excluded.set_by, set_at=excluded.set_at", (src, ck, new_days, note, u["id"], ts))
        log_rows.append(("muddat", "manba muddati" if not old_t else f"{old_t['days']} kun",
                         "manba muddati" if new_days is None else f"{new_days} kun"))
    for what, old, new in log_rows:
        db.x("INSERT INTO limit_log(ts, user_id, source, client_key, client, what, old, new, note) "
             "VALUES(?,?,?,?,?,?,?,?,?)", (ts, u["id"], src, ck, client, what, old, new, note))
    if log_rows:
        log(f"[limit] {u['username']} {src}/{client or ck}: " + "; ".join(f"{w}: {o} -> {n}" for w, o, n in log_rows))
        if any(w == "muddat" for w, _, _ in log_rows):
            try:
                take_snapshot(src)   # muddat o'zgarsa bugungi surat (muddati o'tgan qismi) ham yangilansin
            except Exception:
                traceback.print_exc()
        alerts_async()   # admin limitni 0 qilsa (taqiq) — agent darhol Telegram'da biladi
    return 200, {"ok": True, "changed": len(log_rows)}


# chegaralar: (eng kichik, eng katta, nomi)
LIMIT_BOUNDS = {"k_excellent": (0, 5, "A'lo koeffitsienti"), "k_good": (0, 5, "Yaxshi koeffitsienti"),
                "k_mid": (0, 5, "O'rta koeffitsienti"), "k_bad": (0, 5, "Yomon koeffitsienti"),
                "new_days": (0, 365, "Yangi mijoz muddati"), "new_cap_uzs": (0, 1e12, "Yangi mijoz limiti (so'm)"),
                "new_cap_usd": (0, 1e8, "Yangi mijoz limiti ($)"), "warn_pct": (50, 100, "Ogohlantirish foizi")}


def save_limit_policy(p):
    out = {}
    for k, d in LIMIT_DEFAULTS.items():
        lo, hi, name = LIMIT_BOUNDS[k]
        try:
            v = float(str(p.get(k, d)).replace(" ", "").replace(",", "."))
        except ValueError:
            return 400, {"error": f"{name} noto'g'ri"}
        if not lo <= v <= hi:
            return 400, {"error": f"{name} {lo:g}–{hi:g} oralig'ida bo'lsin"}
        out[k] = int(v) if isinstance(d, int) else round(v, 2)
    if not out["k_excellent"] >= out["k_good"] >= out["k_mid"] >= out["k_bad"]:
        return 400, {"error": "Koeffitsientlar tartibi: a'lo ≥ yaxshi ≥ o'rta ≥ yomon"}
    set_setting("limit_policy", json.dumps(out))
    return 200, {"ok": True}


def limits_log(qs):
    g = lambda k: (qs.get(k) or [""])[0]
    return {"log": db.q("SELECT l.ts, l.what, l.old, l.new, l.note, u.full_name AS by_name FROM limit_log l "
                        "LEFT JOIN users u ON u.id=l.user_id WHERE l.source=? AND l.client_key=? "
                        "ORDER BY l.id DESC LIMIT 30", (g("source"), g("client_key")))}


def prune_history():
    lim = (now() - timedelta(days=HISTORY_KEEP)).strftime("%Y-%m-%d")
    db.x("DELETE FROM debt_snapshots WHERE day < ?", (lim,))
    db.x("DELETE FROM snapshot_runs WHERE day < ?", (lim,))
    db.x("DELETE FROM debt_events WHERE ts < ?", (lim,))
    db.x("DELETE FROM alert_log WHERE ts < ?", ((now() - timedelta(days=90)).strftime("%Y-%m-%d"),))


# ============================================================== to'lovlar (agent yig'gan pul)
PAY_STATUSES = ("pending", "confirmed", "auto", "rejected")
CKEY = "COALESCE(NULLIF(client_id, ''), client)"


def client_debt(source, ck, cur):
    r = db.one(f"SELECT COALESCE(SUM(debt), 0) AS s FROM debts WHERE source=? AND {CKEY}=? AND currency=? AND debt>0",
               (source, ck, cur))
    return r["s"] if r else 0


def relink_payments(source, rows):
    """Kutilayotgan to'lovning mijoz kaliti yangi ma'lumotda yo'q bo'lsa (masalan, Linko API va Excel almashganda
    kalit o'zgaradi) — xuddi shu nomdagi yagona mijozga qayta bog'laydi. Aks holda match_payments uni
    "qarz yopildi" deb xato tasdiqlab yuborardi."""
    names, by_name = {}, {}
    for r in rows:
        if (r.get("debt") or 0) > 0:
            names.setdefault(ckey(r), set()).add(_nm(r.get("client")))
            by_name.setdefault(_nm(r.get("client")), set()).add(ckey(r))
    for p in db.q("SELECT id, client_key, client FROM payments WHERE status='pending' AND source=?", (source,)):
        if _nm(p["client"]) in names.get(p["client_key"], ()):
            continue   # kalit ham, nom ham joyida
        cand = by_name.get(_nm(p["client"])) or set()
        if len(cand) == 1 and p["client_key"] not in cand:
            new = next(iter(cand))
            db.x("UPDATE payments SET client_key=? WHERE id=?", (new, p["id"]))
            log(f"[pay] #{p['id']} {source}/{p['client']}: mijoz kaliti yangilandi ({p['client_key']} -> {new})")


# ============================================================== to'lov va'dasi (faqat admin)
def promises():
    """{"manba|mijoz kaliti": {"day": "YYYY-MM-DD", "note", "by", "at"}} — mijoz qachon pul berishini aytgani."""
    return {f"{r['source']}|{r['client_key']}": {"day": r["day"], "note": r["note"] or "", "at": r["set_at"] or "",
                                                  "by": r["full_name"] or r["username"] or ""}
            for r in db.q("SELECT p.*, u.full_name, u.username FROM client_promises p "
                          "LEFT JOIN users u ON u.id=p.set_by")}


def promise_save(u, b):
    """Admin: mijozga to'lov va'dasi sanasi va izoh. Sana bo'sh — va'da o'chiriladi. O'zgarish limit jurnaliga yoziladi."""
    src, ck = str(b.get("source") or ""), str(b.get("client_key") or "")
    client = str(b.get("client") or "").strip()[:200]
    note = str(b.get("note") or "").strip()[:500]
    day = str(b.get("day") or "").strip()
    if not db.one("SELECT 1 FROM sources WHERE key=?", (src,)) or not ck:
        return 404, {"error": "Mijoz topilmadi"}
    if day:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            return 400, {"error": "Sanani to'g'ri kiriting (kun, oy, yil)"}
        if not 2020 <= d.year <= 2100:
            return 400, {"error": "Sanani to'g'ri kiriting (kun, oy, yil)"}
        day = d.isoformat()
    old = db.one("SELECT day, note FROM client_promises WHERE source=? AND client_key=?", (src, ck))
    fmt = lambda x, n: (datetime.strptime(x, "%Y-%m-%d").strftime("%d.%m.%Y") + (f" ({n})" if n else "")) if x else "—"
    if day:
        db.x("INSERT INTO client_promises(source, client_key, client, day, note, set_by, set_at) VALUES(?,?,?,?,?,?,?) "
             "ON CONFLICT(source, client_key) DO UPDATE SET client=excluded.client, day=excluded.day, note=excluded.note, "
             "set_by=excluded.set_by, set_at=excluded.set_at", (src, ck, client, day, note, u["id"], now_s()))
    else:
        db.x("DELETE FROM client_promises WHERE source=? AND client_key=?", (src, ck))
    before, after = fmt(old["day"], old["note"]) if old else "—", fmt(day, note)
    if before != after:
        db.x("INSERT INTO limit_log(ts, user_id, source, client_key, client, what, old, new, note) VALUES(?,?,?,?,?,?,?,?,?)",
             (now_s(), u["id"], src, ck, client, "To'lov va'dasi", before, after, ""))
    return 200, {"ok": True}


def tidy_promises(source, rows):
    """Yangilangandan keyin: mijoz kaliti o'zgargan bo'lsa (Linko API / Excel) — va'da shu nomdagi yagona mijozga
    ko'chadi; qarzi butunlay yopilgan mijozning va'dasi o'chiriladi (u bajarildi)."""
    keys, by_name = set(), {}
    for r in rows:
        if (r.get("debt") or 0) > 0:
            keys.add(ckey(r))
            by_name.setdefault(_nm(r.get("client")), set()).add(ckey(r))
    for p in db.q("SELECT client_key, client FROM client_promises WHERE source=?", (source,)):
        if p["client_key"] in keys:
            continue
        cand = by_name.get(_nm(p["client"])) or set()
        new = next(iter(cand)) if len(cand) == 1 else None
        if new and not db.one("SELECT 1 FROM client_promises WHERE source=? AND client_key=?", (source, new)):
            db.x("UPDATE client_promises SET client_key=? WHERE source=? AND client_key=?", (new, source, p["client_key"]))
        else:
            db.x("DELETE FROM client_promises WHERE source=? AND client_key=?", (source, p["client_key"]))


def match_payments(source):
    """Yangilangandan keyin: mijoz qarzi kiritilgan summaga kamaygan (yoki butunlay yo'qolgan) bo'lsa —
    to'lov avtomatik tasdiqlanadi."""
    pend = db.q("SELECT * FROM payments WHERE status='pending' AND source=? ORDER BY created, id", (source,))
    groups = {}
    for p in pend:
        groups.setdefault((p["client_key"], p["currency"]), []).append(p)
    eps = {"USD": 0.01}
    for (ck, cur), ps in groups.items():
        now_debt = client_debt(source, ck, cur)
        e = eps.get(cur, 1)
        used = 0.0   # shu safar tasdiqlangan (oldingi) to'lovlar — keyingilari uchun qarz kamayishidan ayiriladi
        for p in ps:
            drop = (p["debt_before"] or 0) - now_debt - used
            if now_debt <= e or drop >= p["amount"] - e:
                used += p["amount"]
                db.x("UPDATE payments SET status='auto', decided_at=?, decided_note=? WHERE id=?",
                     (now_s(), "Saytda mijoz qarzi yopildi" if now_debt <= e else
                      f"Saytda qarz {fmt_money(p['amount'], cur)} ga kamaydi", p["id"]))
                log(f"[pay] #{p['id']} {source}/{p['client']}: tizimda tasdiqlandi")
            elif used:
                # keyingi tekshiruvlar uchun: tasdiqlanganlar summasini boshlang'ich qarzdan chiqarib qo'yamiz
                db.x("UPDATE payments SET debt_before=? WHERE id=?", ((p["debt_before"] or 0) - used, p["id"]))


def fmt_money(v, cur):
    return (f"${v:,.2f}" if cur == "USD" else f"{v:,.0f} so'm").replace(",", " ")


def payments_list(u, qs):
    days = 60
    lim = (now() - timedelta(days=days)).strftime("%Y-%m-%d")
    sql = ("SELECT p.*, u.full_name AS user_name, d.full_name AS decided_name, s.title AS source_title FROM payments p "
           "LEFT JOIN users u ON u.id=p.user_id LEFT JOIN users d ON d.id=p.decided_by "
           "LEFT JOIN sources s ON s.key=p.source WHERE (p.status='pending' OR p.created >= ?)")
    args = [lim]
    if u["role"] != "admin":
        sql += " AND p.user_id=?"
        args.append(u["id"])
    rows = db.q(sql + " ORDER BY p.status<>'pending', p.created DESC LIMIT 1000", args)
    return {"payments": rows, "wait_days": wait_days()}


def wait_days():
    try:
        return max(1, int(float(setting("payment_wait_days", "3"))))
    except ValueError:
        return 3


def pending_by_client(rows):
    """Kutilayotgan summa: {"manba|mijoz": {saytdagi agent: {valyuta: {"sum", "n"}}}}. To'lov qaysi agent qatoridan
    kiritilgan bo'lsa — o'sha agentga yoziladi: bir mijozda 2 agent bo'lsa, summa ikki qatorda takrorlanmaydi va
    jami ikki marta qo'shilmaydi. Agent endi bu mijozda bo'lmasa — mijozning (alifbo bo'yicha) birinchi agentiga.
    rows — mijozlarning hamma qatorlari (huquq filtridan oldin)."""
    agents = {}
    for r in rows:
        agents.setdefault(f"{r['source']}|{ckey(r)}", set()).add(r["agent"] or "")
    out = {}
    for p in db.q("SELECT source, client_key, agent, currency, SUM(amount) AS s, COUNT(*) AS n FROM payments "
                  "WHERE status='pending' GROUP BY source, client_key, agent, currency"):
        k = f"{p['source']}|{p['client_key']}"
        ags = agents.get(k) or set()
        ag = (p["agent"] or "") if not ags or (p["agent"] or "") in ags else sorted(ags)[0]
        x = out.setdefault(k, {}).setdefault(ag, {}).setdefault(p["currency"], {"sum": 0.0, "n": 0})
        x["sum"] += p["s"]
        x["n"] += p["n"]
    return out


def payment_add(u, b):
    source = str(b.get("source") or "")
    ck = str(b.get("client_key") or "")
    cur = "USD" if b.get("currency") == "USD" else "UZS"
    note = str(b.get("note") or "").strip()[:300]
    try:
        amount = round(float(str(b.get("amount") or "").replace(" ", "").replace(",", ".")), 2)
    except ValueError:
        return 400, {"error": "Summani to'g'ri kiriting"}
    if amount <= 0:
        return 400, {"error": "Summa 0 dan katta bo'lsin"}
    rows = db.q(f"SELECT * FROM debts WHERE source=? AND {CKEY}=? AND debt>0", (source, ck))
    scope = user_scope(u)
    rows_ok = [r for r in rows if in_scope(scope, r)]
    if not rows_ok:
        return 404, {"error": "Mijoz topilmadi yoki sizga biriktirilmagan"}
    debt = sum(r["debt"] for r in rows if r["currency"] == cur)
    if debt <= 0:
        return 400, {"error": "Bu mijozda shu valyutada qarz yo'q"}
    pend = db.one("SELECT COALESCE(SUM(amount), 0) AS s FROM payments WHERE status='pending' AND source=? "
                  "AND client_key=? AND currency=?", (source, ck, cur))["s"]
    left = debt - pend
    if amount > left + (0.01 if cur == "USD" else 1):
        return 400, {"error": f"Summa qarzdan ko'p. Qarz: {fmt_money(debt, cur)}"
                              + (f", kutilayotgan: {fmt_money(pend, cur)}" if pend else "")}
    ag = str(b.get("agent") or "")   # qaysi agent qatoridan kiritildi (bir mijozda bir nechta agent bo'lishi mumkin)
    r0 = next((r for r in rows_ok if r["agent"] == ag), rows_ok[0])
    pid = db.x("INSERT INTO payments(user_id, source, client_key, client, agent, currency, amount, note, status, "
               "debt_before, created) VALUES(?,?,?,?,?,?,?,?,'pending',?,?)",
               (u["id"], source, ck, r0["client"], r0["agent"], cur, amount, note, debt, now_s())).lastrowid
    log(f"[pay] #{pid} {u['username']} -> {source}/{r0['client']}: {fmt_money(amount, cur)}")
    return 200, {"ok": True, "id": pid}


def payment_cancel(u, b):
    p = db.one("SELECT * FROM payments WHERE id=?", (b.get("id"),))
    if not p or (p["user_id"] != u["id"] and u["role"] != "admin"):
        return 404, {"error": "To'lov topilmadi"}
    if p["status"] != "pending":
        return 400, {"error": "Faqat kutilayotgan to'lovni bekor qilish mumkin"}
    db.x("DELETE FROM payments WHERE id=?", (p["id"],))
    return 200, {"ok": True}


def payment_decide(u, b):
    p = db.one("SELECT * FROM payments WHERE id=?", (b.get("id"),))
    st = b.get("status")
    if not p:
        return 404, {"error": "To'lov topilmadi"}
    if st not in ("confirmed", "rejected", "pending"):
        return 400, {"error": "Holat noto'g'ri"}
    if st == "pending":
        db.x("UPDATE payments SET status='pending', decided_by=NULL, decided_at=NULL, decided_note=NULL WHERE id=?",
             (p["id"],))
    else:
        db.x("UPDATE payments SET status=?, decided_by=?, decided_at=?, decided_note=? WHERE id=?",
             (st, u["id"], now_s(), str(b.get("note") or "").strip()[:300], p["id"]))
    return 200, {"ok": True}


def sync_source(key, force=False):
    src = db.one("SELECT * FROM sources WHERE key=?", (key,))
    if not src:
        raise SourceError("Manba topilmadi.")
    SYNC_STATE["current"] = src["title"]
    try:
        pw = unseal(src["password"])
        if pw is None:
            raise SourceError("Manba paroli o'qilmadi (data/secret.key yo'qolgan yoki almashgan). "
                              "Admin panel → Manbalar'da parolni qayta kiriting.")
        src = dict(src, password=pw)
        if src["kind"] == "salesdoc":
            rows, sample = fetch_salesdoc(src)
        elif src["kind"] == "linko":
            rows, sample = fetch_linko(src)
        else:
            raise SourceError("Noma'lum manba turi.")
        store_rows(key, rows, sample, force=force)
        log(f"[sync] {key}: {len(rows)} qator")
        return len(rows)
    except SourceError as e:
        db.x("UPDATE sources SET last_sync=?, last_error=? WHERE key=?", (now_s(), str(e), key))
        log(f"[sync] {key}: XATO {e}")
        raise
    except Exception as e:
        traceback.print_exc()
        db.x("UPDATE sources SET last_sync=?, last_error=? WHERE key=?", (now_s(), f"Kutilmagan xato: {e}", key))
        raise SourceError(f"Kutilmagan xato: {e}")
    finally:
        SYNC_STATE["current"] = None


def sync_all(only=None, force=False):
    """force — faqat bitta manba (only) uchun: admin shubhali natijani ko'rib, tasdiqlaganda."""
    if not SYNC_LOCK.acquire(blocking=False):
        return {"busy": True}
    SYNC_STATE["running"] = True
    res = {}
    try:
        for s in db.q("SELECT key, username FROM sources WHERE enabled=1 ORDER BY sort"):
            if only and s["key"] != only:
                continue
            if not s["username"] and not only:
                continue
            try:
                res[s["key"]] = {"ok": True, "rows": sync_source(s["key"], force=bool(force and only))}
            except SourceError as e:
                res[s["key"]] = {"ok": False, "error": str(e), "suspicious": isinstance(e, SuspiciousData)}
    finally:
        SYNC_STATE["running"] = False
        SYNC_LOCK.release()
    if any(v.get("ok") for v in res.values()):
        alerts_async()
    return res


BACKUP_DIR = os.path.join(DATA, "backups")
BACKUP_KEEP = 14   # oxirgi 14 kunlik nusxa saqlanadi


def daily_backup():
    """Kuniga bir marta bazaning to'liq nusxasi: DATA/backups/app-YYYY-MM-DD.db.
    Noto'g'ri yangilash yoki xato o'chirishdan keyin oldingi kunga qaytish uchun."""
    day = now().strftime("%Y-%m-%d")
    if setting("last_backup") == day:
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    path = os.path.join(BACKUP_DIR, f"app-{day}.db")
    dst = sqlite3.connect(path + ".tmp")
    try:
        with db.lock:
            db.c.backup(dst)
    finally:
        dst.close()
    os.replace(path + ".tmp", path)
    set_setting("last_backup", day)
    old = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith("app-") and f.endswith(".db"))
    for f in old[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))
    log(f"[backup] {path}")
    prune_history()


def sync_loop():
    time.sleep(3)
    while True:
        try:
            daily_backup()
        except Exception:
            traceback.print_exc()
        try:
            minutes = max(2, int(float(setting("sync_minutes", "15"))))
        except ValueError:
            minutes = 15
        last = setting("last_auto_sync")
        due = True
        if last:
            try:
                due = time.time() - float(last) >= minutes * 60
            except ValueError:
                pass
        if due:
            set_setting("last_auto_sync", time.time())
            sync_all()
        try:
            tg_digest_tick()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


# ============================================================== avtorizatsiya
def user_by_token(token):
    if not token:
        return None
    s = db.one("SELECT * FROM sessions WHERE token=?", (token,))
    if not s or s["expires"] < time.time():
        return None
    u = db.one("SELECT * FROM users WHERE id=? AND active=1", (s["user_id"],))
    if u:
        touch_seen(u["id"])
    return u


# Kim online: har bir so'rovda (va sahifa ochiq turganda har daqiqada /api/ping) vaqt yangilanadi
ONLINE_SEC = 150
SEEN = {}


def touch_seen(uid):
    t = time.time()
    if t - SEEN.get(uid, 0) >= 20:   # bazaga ko'pi bilan 20 soniyada bir marta yoziladi
        SEEN[uid] = t
        db.x("UPDATE users SET last_seen=? WHERE id=?", (t, uid))


def public_user(u):
    return {"id": u["id"], "username": u["username"], "full_name": u["full_name"], "role": u["role"]}


ROLES = ("admin", "agent", "courier")


def user_scope(u):
    """Admin uchun None (hammasi). Agent: biriktirilgan (source, agent) nomlari.
    Dostavshik (courier): agentlar + hududlar (source, city) — ikkalasidan biriga tushsa ko'radi."""
    if u["role"] == "admin":
        return None
    ags = {(r["source"], r["agent"]) for r in db.q("SELECT source, agent FROM user_agents WHERE user_id=?", (u["id"],))}
    cities = set()
    if u["role"] == "courier":
        cities = {(r["source"], r["city"]) for r in db.q("SELECT source, city FROM user_cities WHERE user_id=?",
                                                         (u["id"],))}
    return {"agents": ags, "cities": cities}


def in_scope(scope, r):
    return scope is None or (r["source"], r["agent"]) in scope["agents"] or (r["source"], r["city"]) in scope["cities"]


FAILS = {}
FAIL_WINDOW = 600     # 10 daqiqa
FAIL_LIMIT = 10       # bitta IP'dan 10 daqiqada 10 ta noto'g'ri urinish
LOGIN_FAIL_LIMIT = 30  # bitta akkauntga (hamma IP'lardan) 10 daqiqada 30 ta — tarqoq parol terishga qarshi
KNOWN_IPS = {}        # user_id -> shu akkauntga muvaffaqiyatli kirilgan IP'lar (xotirada)
# Server proksi ortida (Railway) ishlasa — mijoz IP'si proksi qo'ygan sarlavhadan olinadi
TRUST_PROXY = ON_RAILWAY or os.environ.get("TRUST_PROXY") == "1"


def too_many_fails(key, limit):
    t = time.time()
    if len(FAILS) > 5000:   # xotira cheksiz o'smasin
        for k in [k for k, v in FAILS.items() if not v or t - v[-1] >= FAIL_WINDOW]:
            FAILS.pop(k, None)
    FAILS[key] = [x for x in FAILS.get(key, []) if t - x < FAIL_WINDOW]
    return len(FAILS[key]) >= limit


def login_blocked(ip, ukey, u):
    """IP bo'yicha cheklov — har doim. Akkaunt bo'yicha cheklov (IP almashtirib parol terishga qarshi) — shu
    akkauntga avval kirilgan IP'dan kelgan urinishga ta'sir qilmaydi: begona odam ataylab xato kiritib, xodimni
    (yoki adminni) o'z qurilmasidan kirolmaydigan qilib qo'ya olmaydi."""
    if too_many_fails(ip, FAIL_LIMIT):
        return True
    return too_many_fails(ukey, LOGIN_FAIL_LIMIT) and not (u and ip in KNOWN_IPS.get(u["id"], ()))


# ============================================================== API
def _ship_date(v):
    v = str(v or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def _linko_overdue(r, n, layer, today):
    """Linko (mijoz balansi, buyurtmalarga bo'linmagan): muddat eng eski to'lanmagan qarz qatlamidan hisoblanadi
    (update_layers). Dalillar: 1) qatlam sanasi + n kun; 2) Linko'ning o'z payment_deadline'i.
    Muddati o'tgani isbotlansa — eng ko'p o'tgani olinadi. Qatlam taxminiy bo'lib, muddat hali o'tmagan ko'rinsa —
    "aniq emas" (age_unknown): eski qarz bo'lishi mumkin, uni yashil ko'rsatmaymiz."""
    cands = []
    own = _ship_date(r.get("due"))
    if own and (not n or (own - today).days < 0):
        cands.append(((own - today).days, own))
    if n and layer:
        since = _ship_date(layer["since"])
        if since:
            due = since + timedelta(days=int(n))
            if layer["exact"] or (due - today).days < 0:
                cands.append(((due - today).days, due))
    r["debt_since"] = layer["since"] if layer else ""
    r["since_exact"] = bool(layer and layer["exact"])
    if cands:
        de, due = min(cands)
        r["day_exp"], r["due"] = de, due.isoformat()
    else:
        r["day_exp"], r["due"] = None, ""
        r["age_unknown"] = bool(n)


def apply_overdue(rows):
    """Yuk chiqqan kundan (date) manba sozlamasidagi kun o'tsa — muddati o'tgan.
    day_exp: muddatgacha qolgan kun (manfiy = shuncha kun o'tib ketgan)."""
    srcs = {r["key"]: r for r in db.q("SELECT key, kind, overdue_days FROM sources")}
    terms = client_terms()
    oldest = {}
    if any(s["kind"] == "linko" for s in srcs.values()):
        for l in db.q("SELECT source, client_key, currency, since, exact FROM debt_layers WHERE amount>0 "
                      "ORDER BY since, id"):
            oldest.setdefault((l["source"], l["client_key"], l["currency"]), l)
    today = datetime.now(TZ).date()
    for r in rows:
        s = srcs.get(r["source"]) or {}
        n = terms.get((r["source"], ckey(r))) or s.get("overdue_days")   # mijozga alohida muddat ustun
        if s.get("kind") == "linko":
            _linko_overdue(r, n, oldest.get((r["source"], ckey(r), r["currency"])), today)
            continue
        d = _ship_date(r.get("date"))
        if not n or not d:
            continue
        due = d + timedelta(days=int(n))
        r["due"] = due.isoformat()
        r["day_exp"] = (due - today).days


def agent_owners():
    """(manba, saytdagi agent nomi) -> akkaunt nomi (dashboard'da agent shu nom bilan ko'rinadi)."""
    owners = {}
    for r in db.q("SELECT ua.source, ua.agent, u.full_name, u.username FROM user_agents ua "
                  "JOIN users u ON u.id=ua.user_id WHERE u.role='agent'"):
        owners.setdefault((r["source"], r["agent"]), r["full_name"] or r["username"])
    return owners


def discipline(vis):
    """Mijozlarning so'nggi HISTORY_DAYS kundagi to'lov intizomi (debt_events'dan): nasiyaga olgan yuk, to'lagan
    summa, yopilgan qarz bo'laklari (buyurtma yoki FIFO qatlam) soni, shundan o'z vaqtida yopilgani, eng ko'p kechikish.
    vis — ko'rinadigan mijozlar ("manba|kalit")."""
    since = (now() - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    out = {}
    for e in db.q("SELECT source, client_key, currency, "
                  "SUM(CASE WHEN kind='ship' THEN amount ELSE 0 END) AS ship, "
                  "SUM(CASE WHEN kind='pay' THEN amount ELSE 0 END) AS paid, "
                  "SUM(CASE WHEN kind='pay' AND days_late IS NOT NULL THEN 1 ELSE 0 END) AS n, "
                  "SUM(CASE WHEN kind='pay' AND days_late IS NOT NULL AND days_late<=0 THEN 1 ELSE 0 END) AS ontime, "
                  "MAX(CASE WHEN kind='pay' THEN days_late END) AS max_late "
                  "FROM debt_events WHERE ts>=? GROUP BY source, client_key, currency", (since,)):
        k = f"{e['source']}|{e['client_key']}"
        if k in vis:
            out.setdefault(k, {})[e["currency"]] = {x: e[x] for x in ("ship", "paid", "n", "ontime", "max_late")}
    return out


def api_history(u, qs):
    """Qarz dinamikasi: har kun bo'yicha jami va muddati o'tgan qarz (dashboard'dagi manba/agent filtri va
    foydalanuvchi huquqi bo'yicha). Biror kun manba yangilanmagan bo'lsa — oxirgi ma'lum holati olinadi."""
    g = lambda k: (qs.get(k) or [""])[0]
    cur = "USD" if g("cur") == "USD" else "UZS"
    fsrc, fagent = g("source"), g("agent")
    start = (now() - timedelta(days=HISTORY_DAYS - 1)).strftime("%Y-%m-%d")
    scope = user_scope(u)
    owners = agent_owners()
    runs = {}
    for r in db.q("SELECT day, source FROM snapshot_runs WHERE day>=?", (start,)):
        if not fsrc or r["source"] == fsrc:
            runs.setdefault(r["source"], set()).add(r["day"])
    per = {}   # manba -> kun -> [qarz, muddati o'tgan]
    for r in db.q("SELECT day, source, agent, city, SUM(debt) AS debt, SUM(overdue) AS overdue FROM debt_snapshots "
                  "WHERE currency=? AND day>=? GROUP BY day, source, agent, city", (cur, start)):
        if fsrc and r["source"] != fsrc:
            continue
        if scope is not None and not in_scope(scope, r):
            continue
        if fagent and (owners.get((r["source"], r["agent"])) or r["agent"]) != fagent:
            continue
        v = per.setdefault(r["source"], {}).setdefault(r["day"], [0.0, 0.0])
        v[0] += r["debt"]
        v[1] += r["overdue"]
    days = sorted({d for ds in runs.values() for d in ds})
    last, pts = {}, []
    for day in days:
        tot = [0.0, 0.0]
        for s, ds in runs.items():
            if day in ds:   # shu kuni yangilangan: qatori bo'lmasa — qarzi 0
                last[s] = per.get(s, {}).get(day, [0.0, 0.0])
            v = last.get(s)
            if v:
                tot[0] += v[0]
                tot[1] += v[1]
        pts.append({"day": day, "debt": round(tot[0], 2), "overdue": round(tot[1], 2)})
    return {"points": pts, "cur": cur, "since": setting("history_since"), "days": HISTORY_DAYS}


def api_debts(u, qs):
    scope = user_scope(u)
    rows = db.q("SELECT d.*, s.title AS source_title FROM debts d JOIN sources s ON s.key=d.source "
                "WHERE d.debt > 0 ORDER BY d.client")
    apply_overdue(rows)
    # limit mijozning butun qarzi bo'yicha (bir mijozda 2 agent bo'lsa ham) — huquq filtridan oldin
    limits = compute_limits(rows)
    pend_all = pending_by_client(rows)
    if scope is not None:
        rows = [r for r in rows if in_scope(scope, r)]
    # agent akkaunt nomlarini biriktirish (admin uchun: qaysi foydalanuvchiga tegishli)
    owners = agent_owners()
    for r in rows:
        r["owner"] = owners.get((r["source"], r["agent"]), "")
        r.pop("id", None)
    srcs = db.q("SELECT key, kind, title, enabled, last_sync, last_ok, last_error, rows, overdue_days "
                "FROM sources ORDER BY sort")
    vis = {f"{r['source']}|{r['client_id'] or r['client']}" for r in rows}
    seen_ag = {}   # foydalanuvchi ko'radigan (mijoz, agent) juftlari — boshqa agentning summasi berilmaydi
    for r in rows:
        seen_ag.setdefault(f"{r['source']}|{ckey(r)}", set()).add(r["agent"] or "")
    pending = {k: {a: v for a, v in ags.items() if a in seen_ag[k]} for k, ags in pend_all.items() if k in seen_ag}
    return {"rows": rows, "sources": srcs, "sync": dict(SYNC_STATE), "pending": pending,
            "pending_count": db.one("SELECT COUNT(*) AS n FROM payments WHERE status='pending'")["n"]
            if u["role"] == "admin" else None,
            "scope_empty": scope is not None and not scope["agents"] and not scope["cities"],
            "discipline": discipline(vis), "history_since": setting("history_since"),
            "history_days": HISTORY_DAYS, "limits": {k: v for k, v in limits.items() if k in vis},
            "limit_warn": limit_policy()["warn_pct"], "tg": tg_me(u),
            "promises": promises() if u["role"] == "admin" else {}}


def admin_users():
    us = db.q("SELECT id, username, full_name, role, active, created, last_login, last_seen FROM users "
              "ORDER BY role, full_name")
    with_sess = {r["user_id"] for r in db.q("SELECT DISTINCT user_id FROM sessions WHERE expires > ?", (time.time(),))}
    t = time.time()
    links = {}
    for r in db.q("SELECT user_id, source, agent FROM user_agents"):
        links.setdefault(r["user_id"], []).append({"source": r["source"], "agent": r["agent"]})
    cities = {}
    for r in db.q("SELECT user_id, source, city FROM user_cities"):
        cities.setdefault(r["user_id"], []).append({"source": r["source"], "city": r["city"]})
    tg = {r["user_id"] for r in db.q("SELECT user_id FROM tg_users")}
    for u in us:
        u["tg"] = u["id"] in tg
        u["agents"] = links.get(u["id"], [])
        u["cities"] = cities.get(u["id"], [])
        seen = u.pop("last_seen", None)
        u["seen_ago"] = int(t - seen) if seen else None
        u["online"] = bool(seen and t - seen <= ONLINE_SEC and u["id"] in with_sess)
        u["last_seen"] = datetime.fromtimestamp(seen, TZ).strftime("%Y-%m-%d %H:%M:%S") if seen else None
    return {"users": us}


def admin_save_user(b, me):
    uid = b.get("id")
    username = str(b.get("username") or "").strip()
    full_name = str(b.get("full_name") or "").strip()
    role = b.get("role") if b.get("role") in ROLES else "agent"
    pw = str(b.get("password") or "")
    active = 1 if b.get("active", True) else 0
    agents = b.get("agents") or []
    if not re.fullmatch(r"[A-Za-z0-9_.\-@]{3,40}", username):
        return 400, {"error": "Login 3–40 belgi: lotin harflari, raqam, _ . - @"}
    if not full_name:
        return 400, {"error": "F.I.Sh kiriting"}
    if pw and len(pw) < 6:
        return 400, {"error": "Parol kamida 6 belgi bo'lsin"}
    other = db.one("SELECT id FROM users WHERE username=?", (username,))
    if other and other["id"] != uid:
        return 400, {"error": "Bu login band"}
    if uid:
        old = db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not old:
            return 404, {"error": "Foydalanuvchi topilmadi"}
        if old["id"] == me["id"] and (role != "admin" or not active):
            return 400, {"error": "O'zingizni admin rolidan chiqarib yoki o'chirib bo'lmaydi"}
        db.x("UPDATE users SET username=?, full_name=?, role=?, active=? WHERE id=?",
             (username, full_name, role, active, uid))
        if pw:
            s, h = hash_pw(pw)
            db.x("UPDATE users SET pw_salt=?, pw_hash=? WHERE id=?", (s, h, uid))
            db.x("DELETE FROM sessions WHERE user_id=? ", (uid,))
        if not active:
            db.x("DELETE FROM sessions WHERE user_id=?", (uid,))
    else:
        if not pw:
            return 400, {"error": "Yangi akkaunt uchun parol kiriting"}
        s, h = hash_pw(pw)
        uid = db.x("INSERT INTO users(username, full_name, role, pw_salt, pw_hash, active, created) "
                   "VALUES(?,?,?,?,?,?,?)", (username, full_name, role, s, h, active, now_s())).lastrowid
    with db.lock:
        db.c.execute("DELETE FROM user_agents WHERE user_id=?", (uid,))
        if role in ("agent", "courier"):
            db.c.executemany("INSERT OR IGNORE INTO user_agents(user_id, source, agent) VALUES(?,?,?)",
                             [(uid, str(a.get("source")), str(a.get("agent"))) for a in agents
                              if a.get("source") and a.get("agent")])
        # hududlar faqat dostavshik uchun; "cities" yuborilmasa — avvalgisi saqlanadi
        if role != "courier":
            db.c.execute("DELETE FROM user_cities WHERE user_id=?", (uid,))
        elif "cities" in b:
            db.c.execute("DELETE FROM user_cities WHERE user_id=?", (uid,))
            db.c.executemany("INSERT OR IGNORE INTO user_cities(user_id, source, city) VALUES(?,?,?)",
                             [(uid, str(c.get("source")), str(c.get("city"))) for c in (b.get("cities") or [])
                              if c.get("source") and c.get("city")])
        db.c.commit()
    return 200, {"ok": True, "id": uid}


def admin_delete_user(b, me):
    uid = b.get("id")
    if uid == me["id"]:
        return 400, {"error": "O'zingizni o'chira olmaysiz"}
    db.x("DELETE FROM user_agents WHERE user_id=?", (uid,))
    db.x("DELETE FROM user_cities WHERE user_id=?", (uid,))
    db.x("DELETE FROM sessions WHERE user_id=?", (uid,))
    db.x("DELETE FROM tg_users WHERE user_id=?", (uid,))
    db.x("DELETE FROM tg_codes WHERE user_id=?", (uid,))
    db.x("DELETE FROM users WHERE id=?", (uid,))
    return 200, {"ok": True}


def admin_agents():
    """Manbalardagi barcha agent nomlari + kimga biriktirilgani."""
    names = db.q("SELECT source, agent, COUNT(DISTINCT client_id || client) AS clients, "
                 "SUM(CASE WHEN currency='UZS' THEN debt ELSE 0 END) AS uzs, "
                 "SUM(CASE WHEN currency='USD' THEN debt ELSE 0 END) AS usd "
                 "FROM debts WHERE debt>0 GROUP BY source, agent ORDER BY source, agent")
    linked = {}
    for r in db.q("SELECT ua.source, ua.agent, u.id, u.full_name FROM user_agents ua JOIN users u ON u.id=ua.user_id "
                  "WHERE u.role='agent'"):
        linked.setdefault((r["source"], r["agent"]), []).append({"id": r["id"], "full_name": r["full_name"]})
    seen = set()
    for n in names:
        n["users"] = linked.get((n["source"], n["agent"]), [])
        seen.add((n["source"], n["agent"]))
    for (s, a), us in linked.items():  # biriktirilgan, lekin hozir qarzi yo'q
        if (s, a) not in seen:
            names.append({"source": s, "agent": a, "clients": 0, "uzs": 0, "usd": 0, "users": us})
    cities = db.q("SELECT source, city, COUNT(DISTINCT client_id || client) AS clients, "
                  "SUM(CASE WHEN currency='UZS' THEN debt ELSE 0 END) AS uzs, "
                  "SUM(CASE WHEN currency='USD' THEN debt ELSE 0 END) AS usd "
                  "FROM debts WHERE debt>0 AND COALESCE(city, '')<>'' GROUP BY source, city ORDER BY source, city")
    seen = {(c["source"], c["city"]) for c in cities}
    for r in db.q("SELECT DISTINCT source, city FROM user_cities"):
        if (r["source"], r["city"]) not in seen:
            cities.append({"source": r["source"], "city": r["city"], "clients": 0, "uzs": 0, "usd": 0})
    return {"agents": names, "cities": cities}


def admin_sources():
    out = []
    for s in db.q("SELECT * FROM sources ORDER BY sort, key"):
        s["has_password"] = bool(s.pop("password"))
        s["sample"] = s.get("sample")
        out.append(s)
    return {"sources": out, "sync_minutes": int(float(setting("sync_minutes", "15"))), "sync": dict(SYNC_STATE),
            "payment_wait_days": wait_days(), "limit_policy": limit_policy()}


def admin_save_source(b):
    key = str(b.get("key") or "").strip().lower()
    kind = b.get("kind")
    if kind not in ("salesdoc", "linko"):
        return 400, {"error": "Manba turi noto'g'ri"}
    title = str(b.get("title") or "").strip() or key
    host = str(b.get("host") or "").strip().lower()
    host = re.sub(r"^https?://", "", host).split("/")[0]
    if kind == "salesdoc" and host and not re.fullmatch(r"[a-z0-9-]+\.salesdoc\.io", host):
        return 400, {"error": "SalesDoc manzili noto'g'ri. Masalan: rafiq.salesdoc.io"}
    if kind == "linko" and host and not re.fullmatch(r"[a-z0-9-]+(\.linko\.uz)?", host):
        return 400, {"error": "Linko server nomi noto'g'ri. Masalan: rafiq (yoki rafiq.linko.uz)"}
    exists = db.one("SELECT * FROM sources WHERE key=?", (key,))
    if not exists:
        if not re.fullmatch(r"[a-z0-9_]{2,20}", key):
            return 400, {"error": "Kalit (ID) 2–20 belgi: lotin kichik harf, raqam, _"}
        mx = db.one("SELECT COALESCE(MAX(sort),0)+1 AS m FROM sources")["m"]
        db.x("INSERT INTO sources(key, kind, title, host, sort) VALUES(?,?,?,?,?)", (key, kind, title, host, mx))
    db.x("UPDATE sources SET kind=?, title=?, host=?, username=?, enabled=? WHERE key=?",
         (kind, title, host, str(b.get("username") or "").strip(), 1 if b.get("enabled", True) else 0, key))
    if b.get("password"):
        db.x("UPDATE sources SET password=? WHERE key=?", (seal(str(b["password"])), key))
    if "overdue_days" in b:
        try:
            od = int(b.get("overdue_days") or 0)
        except (TypeError, ValueError):
            return 400, {"error": "Muddat (kun) butun son bo'lsin"}
        if not 0 <= od <= 365:
            return 400, {"error": "Muddat 0–365 kun oralig'ida bo'lsin"}
        db.x("UPDATE sources SET overdue_days=? WHERE key=?", (od or None, key))
    SD_SESS.pop(key, None)
    LK_SESS.pop(key, None)
    return 200, {"ok": True}


def admin_delete_source(b):
    key = b.get("key")
    n = db.one("SELECT COUNT(*) AS n FROM payments WHERE status='pending' AND source=?", (key,))["n"]
    if n:   # manbasiz ular hech qachon tekshirilmaydi va "osilib" qoladi
        return 400, {"error": f"Bu manbada {n} ta kutilayotgan to'lov bor. Avval ularni qabul qiling yoki rad eting."}
    for t in ("debt_layers", "debt_events", "debt_snapshots", "snapshot_runs", "clients_seen", "client_limits",
              "client_terms", "client_promises", "limit_log", "alert_state", "debts"):
        db.x(f"DELETE FROM {t} WHERE source=?", (key,))
    db.x("DELETE FROM user_agents WHERE source=?", (key,))
    db.x("DELETE FROM user_cities WHERE source=?", (key,))
    db.x("DELETE FROM sources WHERE key=?", (key,))
    return 200, {"ok": True}


def admin_import(b):
    key = b.get("key") or "linko"
    src = db.one("SELECT * FROM sources WHERE key=?", (key,))
    if not src:
        return 404, {"error": "Manba topilmadi"}
    try:
        raw = base64.b64decode(b.get("file_b64") or "")
    except ValueError:
        return 400, {"error": "Fayl o'qilmadi"}
    if not raw:
        return 400, {"error": "Fayl tanlanmagan"}
    if not SYNC_LOCK.acquire(blocking=False):   # avto-yangilash bilan bir vaqtda yozib, bir-birini o'chirmasin
        return 409, {"error": "Hozir saytlardan yangilash ketmoqda — biroz kutib, qayta yuklang."}
    try:
        known = {}
        # ext_id = client_id bo'lgan qatorlar — eski Excel importi (client_id = qator raqami): ular hisobga olinmaydi
        for r in db.q("SELECT DISTINCT client_id, client FROM debts WHERE source=? AND COALESCE(client_id, '')<>'' "
                      "AND COALESCE(ext_id, '')<>client_id", (key,)):
            known.setdefault(_nm(r["client"]), r["client_id"])
        rows = import_linko_excel(raw, known)
        store_rows(key, rows, force=bool(b.get("force")))
    finally:
        SYNC_LOCK.release()
    db.x("UPDATE sources SET last_error=? WHERE key=?", (f"Excel'dan yuklandi ({b.get('name') or 'fayl'})", key))
    alerts_async()
    return 200, {"ok": True, "rows": len(rows)}


# ============================================================== Telegram bot
# Bot Telegram'dan yangi xabarlarni o'zi so'rab turadi (getUpdates, long polling), shuning uchun tashqi manzil
# (webhook) kerak emas: lokal kompyuterda ham, Railway'da ham bir xil ishlaydi. Bitta token bilan bir vaqtda faqat
# bitta server ishlashi kerak. Token faqat bazada (settings.tg_token) saqlanadi va brauzerga hech qachon qaytmaydi.
TG_HOST = "api.telegram.org"
TG_CODE_TTL = 15 * 60          # ulash havolasi 15 daqiqa amal qiladi
TG_MAX = 3800                  # Telegram xabari 4096 belgigacha — zaxira bilan bo'lib yuboriladi
ALERT_LOCK = threading.Lock()
ADMIN_VIEW = {"id": 0, "role": "admin"}
LIM_RANK = {"": 0, "ok": 1, "near": 2, "over": 3, "cash": 4}
TG_HELP = ("Buyruqlar:\n"
           "/qarz — qarzlar bo'yicha qisqa hisobot\n"
           "/stop — nasiya berilmaydigan mijozlar (stop-list)\n"
           "/mijoz <i>nom</i> — mijozni tekshirish: qarzi, limiti, nasiya berish mumkinmi\n"
           "Shunchaki mijoz nomi yoki telefonini yozsangiz ham bo'ladi.\n"
           "/uzish — botni akkauntingizdan uzish")


def _e(v):
    return html.escape(str(v if v is not None else ""), quote=False)


def _m(dct):
    """{valyuta: summa} -> "1 000 so'm + $20.00" """
    return " + ".join(fmt_money(dct[c], c) for c in ("UZS", "USD") if dct.get(c)) or "0"


def tg_token():
    """Shifrlangan tokenni ochadi; o'qib bo'lmasa — bo'sh (admin panelda qayta kiritiladi)."""
    return unseal(setting("tg_token") or "") or ""


def tg_call(method, params=None, timeout=40, token=None):
    tok = token or tg_token()
    if not tok:
        raise SourceError("Telegram bot ulanmagan.")
    st, _, _, raw = http_req(TG_HOST, "POST", f"/bot{tok}/{method}", json.dumps(params or {}).encode("utf-8"),
                             {"Content-Type": "application/json"}, timeout=timeout)
    try:
        j = json.loads(raw)
    except ValueError:
        raise SourceError(f"Telegram javobi noto'g'ri (HTTP {st}).")
    if not j.get("ok"):
        raise SourceError("Telegram: " + str(j.get("description") or f"HTTP {st}"))
    return j.get("result")


def tg_send(chat_id, text, kind="reply", user_id=None):
    """Uzun matn qatorlar bo'yicha bo'linadi. Ogohlantirish va hisobotlar jurnalga (alert_log) yoziladi."""
    parts, buf = [], ""
    for line in text.split("\n"):
        if buf and len(buf) + len(line) + 1 > TG_MAX:
            parts.append(buf)
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        parts.append(buf)
    ok, err = True, None
    for p in parts:
        try:
            tg_call("sendMessage", {"chat_id": chat_id, "text": p[:4096], "parse_mode": "HTML",
                                    "disable_web_page_preview": True}, timeout=20)
        except SourceError as e:
            ok, err = False, str(e)
            break
        time.sleep(0.05)   # Telegram cheklovi: sekundiga ~30 xabar
    if kind != "reply":
        db.x("INSERT INTO alert_log(ts, user_id, kind, text, ok, error) VALUES(?,?,?,?,?,?)",
             (now_s(), user_id, kind, text[:1500], int(ok), err))
    return ok


def tg_users():
    """Botga ulangan faol foydalanuvchilar (chat_id bilan)."""
    return db.q("SELECT t.chat_id, u.* FROM tg_users t JOIN users u ON u.id=t.user_id WHERE u.active=1")


# ---------- mijozlar holati (bot va ogohlantirishlar uchun)
def od_band(days):
    return 0 if days <= 0 else 1 if days <= 30 else 2 if days <= 90 else 3


def lim_state(L, warn):
    """Dashboard'dagi bilan bir xil: cash (limit 0) > over > near > ok — valyutalar ichida eng yomoni."""
    st, over, free = "", {}, {}
    for cur, x in (L or {}).items():
        s = ("cash" if x["used"] > 0 else "ok") if x["limit"] <= 0 else "over" if x["over"] > 0 \
            else "near" if (x["pct"] or 0) >= warn else "ok"
        if LIM_RANK[s] > LIM_RANK[st]:
            st = s
        if x["over"] > 0:
            over[cur] = x["over"]
        free[cur] = max(0.0, x["limit"] - x["used"])
    return st, over, free


def client_list(u):
    """Foydalanuvchi ko'radigan mijozlar (manba × mijoz): qarz, muddati o'tgani, limit holati."""
    d = api_debts(u, {})
    cl = {}
    for r in d["rows"]:
        k = f"{r['source']}|{ckey(r)}"
        c = cl.get(k)
        if not c:
            c = cl[k] = {"key": k, "source": r["source"], "ck": ckey(r), "title": r.get("source_title") or r["source"],
                         "client": r["client"] or "", "firm": r.get("firm") or "", "phone": r.get("phone") or "",
                         "agents": [], "where": set(), "debt": {}, "od": {}, "od_days": 0, "soon": {}}
        a = r.get("owner") or r["agent"] or ""
        if a and a not in c["agents"]:
            c["agents"].append(a)
        c["where"].add((r["source"], r["agent"], r.get("city") or ""))
        cur, de = r["currency"], r.get("day_exp")
        c["debt"][cur] = c["debt"].get(cur, 0) + r["debt"]
        if de is not None and de < 0:
            c["od"][cur] = c["od"].get(cur, 0) + r["debt"]
            c["od_days"] = max(c["od_days"], -de)
        elif de is not None and de <= 1:   # bugun yoki ertaga muddati keladi
            c["soon"][cur] = c["soon"].get(cur, 0) + r["debt"]
        if not c["phone"] and r.get("phone"):
            c["phone"] = r["phone"]
    for k, c in cl.items():
        c["lim"] = d["limits"].get(k, {})
        c["st"], c["over"], c["free"] = lim_state(c["lim"], d["limit_warn"])
    return list(cl.values()), d


def tg_status(c):
    if c["st"] == "cash":
        return "🚫 <b>Faqat naqd</b> — nasiya berilmasin"
    if c["st"] == "over":
        return f"🚫 <b>Limitdan {_m(c['over'])} oshgan</b> — nasiya berilmasin"
    free = _m({k: v for k, v in c["free"].items() if v > 0})
    if c["st"] == "near":
        return f"⚠️ Limitga yaqin: yana {free} berish mumkin"
    if c["st"] == "ok":
        return f"✅ Yana {free} nasiya berish mumkin"
    return ""


def tg_client_text(c, agents=True):
    lines = [f"<b>{_e(c['client'])}</b>" + (f" · {_e(c['firm'])}" if c["firm"] else ""),
             " · ".join([_e(c["title"])] + ([_e(", ".join(c["agents"]))] if agents and c["agents"] else [])),
             f"Qarz: {_m(c['debt'])}"]
    if c["od"]:
        lines.append(f"Muddati o'tgan: {_m(c['od'])} ({c['od_days']} kun)")
    for cur in ("UZS", "USD"):
        x = c["lim"].get(cur)
        if x:
            lines.append(f"Limit: {fmt_money(x['limit'], cur)}" +
                         (f" ({round(x['pct'])}% ishlatilgan)" if x.get("pct") is not None else ""))
    st = tg_status(c)
    if st:
        lines.append(st)
    if c["phone"]:
        lines.append(f"Tel: {_e(c['phone'])}")
    return "\n".join(lines)


def _od_key(c):
    return -od_band(c["od_days"]), -c["od"].get("UZS", 0), -c["od"].get("USD", 0)


def tg_digest_text(u, title="☀️ Ertalabki hisobot"):
    cl, d = client_list(u)
    head = f"<b>{title}</b> — {now().strftime('%d.%m.%Y')}"
    if d.get("scope_empty"):
        return head + "\n\nAkkauntingizga hali agent yoki hudud biriktirilmagan. Adminga murojaat qiling."
    if not cl:
        return head + "\n\nQarzdor mijoz yo'q ✅"
    tot, od, soon = {}, {}, {}
    for c in cl:
        for src, dst in ((c["debt"], tot), (c["od"], od), (c["soon"], soon)):
            for cur, v in src.items():
                dst[cur] = dst.get(cur, 0) + v
    late = sorted([c for c in cl if c["od"]], key=_od_key)
    due = [c for c in cl if c["soon"]]
    bad = [c for c in cl if c["st"] in ("over", "cash")]
    ag = u["role"] != "agent"
    lines = [head, f"Jami qarz: {_m(tot)} · {len(cl)} mijoz",
             f"Muddati o'tgan: {_m(od)} · {len(late)} mijoz" if late else "Muddati o'tgan qarz yo'q ✅"]
    if due:
        lines.append(f"Bugun-ertaga muddati keladi: {_m(soon)} · {len(due)} mijoz")
    if bad:
        lines.append(f"🚫 Nasiya berilmasin: {len(bad)} mijoz — /stop")
    if late:
        lines += ["", "<b>Eng ko'p kechikkanlar:</b>"]
        for i, c in enumerate(late[:10], 1):
            lines.append(f"{i}. {_e(c['client'])} — {_m(c['od'])}, {c['od_days']} kun" +
                         (f" · {_e(', '.join(c['agents']))}" if ag and c["agents"] else "") +
                         (f" · {_e(c['phone'])}" if c["phone"] else ""))
        if len(late) > 10:
            lines.append(f"… yana {len(late) - 10} ta (saytda: Qarz yoshi filtri)")
    if due:
        lines += ["", "<b>Bugun-ertaga to'lashi kerak:</b>"]
        for c in sorted(due, key=lambda c: -sum(c["soon"].values()))[:5]:
            lines.append(f"• {_e(c['client'])} — {_m(c['soon'])}" + (f" · {_e(c['phone'])}" if c["phone"] else ""))
    if u["role"] == "admin":
        cut = (now() - timedelta(days=wait_days())).strftime("%Y-%m-%d %H:%M:%S")
        p = db.one("SELECT COUNT(*) AS n, SUM(CASE WHEN created < ? THEN 1 ELSE 0 END) AS late FROM payments "
                   "WHERE status='pending'", (cut,))
        if p["n"]:
            lines += ["", f"⏳ Tasdiqlanmagan to'lovlar: {p['n']} ta" +
                      (f", {p['late']} tasi {wait_days()} kundan beri kutmoqda" if p["late"] else "")]
    return "\n".join(lines)


def tg_stop_text(u):
    cl, _ = client_list(u)
    bad = sorted([c for c in cl if c["st"] in ("over", "cash")], key=lambda c: (-LIM_RANK[c["st"]], -c["od_days"]))
    if not bad:
        return "✅ Stop-list bo'sh: hamma mijoz limit ichida."
    lines = [f"🚫 <b>Nasiya berilmaydigan mijozlar: {len(bad)}</b>"]
    for i, c in enumerate(bad[:40], 1):
        why = "faqat naqd" if c["st"] == "cash" else f"limitdan {_m(c['over'])} oshgan"
        lines.append(f"{i}. {_e(c['client'])} — {why}" + (f", {c['od_days']} kun kechikkan" if c["od_days"] else "") +
                     (f" · {_e(', '.join(c['agents']))}" if u["role"] != "agent" and c["agents"] else ""))
    if len(bad) > 40:
        lines.append(f"… yana {len(bad) - 40} ta (saytda: Limit filtri)")
    return "\n".join(lines)


def tg_find_text(u, q):
    q = _nm(q)
    if len(q) < 2:
        return "Kamida 2 harf yozing."
    cl, _ = client_list(u)
    dg = re.sub(r"\D", "", q)
    hit = [c for c in cl if q in _nm(c["client"]) or q in _nm(c["firm"])
           or (len(dg) >= 4 and dg in re.sub(r"\D", "", c["phone"]))]
    if not hit:
        cap = limit_policy()
        return (f"«{_e(q)}» bo'yicha qarzdor mijoz topilmadi.\n"
                f"Qarzi yo'q yangi mijozga nasiya {fmt_money(cap['new_cap_uzs'], 'UZS')} / "
                f"{fmt_money(cap['new_cap_usd'], 'USD')} dan oshmasin.")
    hit.sort(key=lambda c: (-LIM_RANK[c["st"]], -sum(c["debt"].values())))
    out = "\n\n".join(tg_client_text(c, agents=u["role"] != "agent") for c in hit[:5])
    return out + (f"\n\nYana {len(hit) - 5} ta topildi — aniqroq yozing." if len(hit) > 5 else "")


# ---------- ulash
def tg_link_code(u):
    if not tg_token():
        return 400, {"error": "Telegram bot hali sozlanmagan. Admin: Admin panel → Sozlamalar → Telegram bot."}
    db.x("DELETE FROM tg_codes WHERE expires < ? OR user_id=?", (time.time(), u["id"]))
    code = secrets.token_urlsafe(12)
    db.x("INSERT INTO tg_codes(code, user_id, expires) VALUES(?,?,?)", (code, u["id"], time.time() + TG_CODE_TTL))
    bot = setting("tg_bot") or ""
    return 200, {"url": f"https://t.me/{bot}?start={code}", "bot": bot, "minutes": TG_CODE_TTL // 60}


def tg_me(u):
    return {"configured": bool(setting("tg_token")), "bot": setting("tg_bot") or "",
            "linked": db.one("SELECT tg_name, linked_at FROM tg_users WHERE user_id=?", (u["id"],))}


def tg_link(chat_id, code, frm):
    c = db.one("SELECT * FROM tg_codes WHERE code=?", (code,))
    if not c or c["expires"] < time.time():
        return "Havola eskirgan yoki noto'g'ri. Saytdagi <b>Telegram</b> tugmasini qayta bosing."
    db.x("DELETE FROM tg_codes WHERE code=?", (code,))   # bir martalik
    u = db.one("SELECT * FROM users WHERE id=? AND active=1", (c["user_id"],))
    if not u:
        return "Akkaunt topilmadi yoki o'chirilgan."
    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)
    if frm.get("username"):
        name = f"{name} (@{frm['username']})".strip()
    with db.lock:   # bitta chat — bitta akkaunt, bitta akkaunt — bitta chat
        db.c.execute("DELETE FROM tg_users WHERE chat_id=? OR user_id=?", (chat_id, u["id"]))
        db.c.execute("INSERT INTO tg_users(user_id, chat_id, tg_name, linked_at) VALUES(?,?,?,?)",
                     (u["id"], chat_id, name[:100], now_s()))
        db.c.commit()
    log(f"[tg] {u['username']} botga ulandi")
    return (f"✅ Ulandi: <b>{_e(u['full_name'] or u['username'])}</b>.\n"
            "Qarz bo'yicha ogohlantirishlar va har kuni ertalab hisobot shu yerga keladi.\n\n" + TG_HELP)


def tg_handle(upd):
    m = upd.get("message") or {}
    chat, text = m.get("chat") or {}, (m.get("text") or "").strip()
    if chat.get("type") != "private" or not text:
        return   # guruhlarda javob berilmaydi: qarz ma'lumoti faqat shaxsiy chatda
    cid = chat["id"]
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd == "/start" and arg:
        return tg_send(cid, tg_link(cid, arg, m.get("from") or {}))
    u = db.one("SELECT u.* FROM tg_users t JOIN users u ON u.id=t.user_id WHERE t.chat_id=? AND u.active=1", (cid,))
    if not u:
        return tg_send(cid, "Salom! Bu bot «Agentlar qarzdorligi» tizimining ogohlantirishlarini yuboradi.\n\n"
                            "Ulash uchun tizimga (saytga) kiring, yuqoridagi <b>Telegram</b> tugmasini bosing va "
                            "chiqqan havolani oching.")
    if cmd in ("/start", "/yordam", "/help"):
        return tg_send(cid, f"Siz ulangansiz: <b>{_e(u['full_name'] or u['username'])}</b>.\n\n" + TG_HELP)
    if cmd == "/uzish":
        db.x("DELETE FROM tg_users WHERE user_id=?", (u["id"],))
        return tg_send(cid, "Bot akkauntingizdan uzildi. Qayta ulash uchun saytdagi <b>Telegram</b> tugmasini bosing.")
    if cmd == "/qarz":
        return tg_send(cid, tg_digest_text(u, "📊 Qarzlar holati"))
    if cmd == "/stop":
        return tg_send(cid, tg_stop_text(u))
    if cmd == "/mijoz":
        return tg_send(cid, tg_find_text(u, arg) if arg else "Mijoz nomini yozing, masalan: /mijoz Akmal")
    if cmd.startswith("/"):
        return tg_send(cid, "Bunday buyruq yo'q.\n\n" + TG_HELP)
    return tg_send(cid, tg_find_text(u, text))


def tg_loop():
    off, fails = None, 0
    while True:
        tok = tg_token()
        if not tok:
            off = None
            time.sleep(10)
            continue
        try:
            if off is None:
                off = int(setting("tg_offset", "0") or 0)
            ups = tg_call("getUpdates", {"offset": off, "timeout": 25, "allowed_updates": ["message"]},
                          timeout=40, token=tok) or []
            fails = 0
            for upd in ups:
                off = max(off, upd["update_id"] + 1)
                set_setting("tg_offset", off)
                try:
                    tg_handle(upd)
                except Exception:
                    traceback.print_exc()
        except SourceError as e:
            fails += 1
            if fails in (1, 10) or fails % 100 == 0:
                log(f"[tg] {e}")
            time.sleep(min(60, 5 * fails))
        except Exception:
            traceback.print_exc()
            time.sleep(30)


# ---------- ogohlantirishlar va ertalabki hisobot
def check_alerts():
    """Har yangilashdan (va admin limitni o'zgartirgandan) keyin: mijoz holati yomonlashgan bo'lsa — agentga, muhim
    bo'lsa adminga ham Telegram xabari. Holat alert_state'da saqlanadi — bitta voqea uchun bitta xabar.
    Voqealar: qarz muddati o'tdi / 30+ / 90+ kun; limitdan oshdi yoki faqat naqd bo'ldi; nasiya berilmasligi kerak
    bo'lgan mijozga yangi yuk berildi (taqiq buzildi). Manba birinchi marta kuzatilganda — jim (eski holatlar bo'yicha
    xabar yog'ilib ketmasligi uchun). Bot ulanmagan bo'lsa ham holat yangilanadi."""
    with ALERT_LOCK:
        cl, _ = client_list(ADMIN_VIEW)
        prev = {(r["source"], r["client_key"]): r for r in db.q("SELECT * FROM alert_state")}
        known = {k[0] for k in prev}
        evs = db.q("SELECT id, source, client_key, currency, amount FROM debt_events WHERE id>? AND kind='ship' "
                   "ORDER BY id", (int(setting("alert_event_id", "0") or 0),))
        ships = {}
        for e in evs:
            x = ships.setdefault((e["source"], e["client_key"]), {})
            x[e["currency"]] = x.get(e["currency"], 0) + e["amount"]
        out, rows, ts = [], [], now_s()
        for c in cl:
            k, band, lim = (c["source"], c["ck"]), od_band(c["od_days"]), c["st"]
            rows.append((c["source"], c["ck"], band, lim, ts))
            if c["source"] not in known:
                continue
            p = prev.get(k) or {"od_band": 0, "lim": ""}
            sh, was_bad = ships.get(k), p["lim"] in ("over", "cash")
            if sh and was_bad:
                out.append(("viol", c, f"🚫 <b>Taqiq buzildi:</b> nasiya berilmasligi kerak bo'lgan mijozga yangi yuk "
                                       f"— {_m(sh)}", True))
            if lim in ("over", "cash") and LIM_RANK[lim] > LIM_RANK[p["lim"]]:
                why = "Faqat naqd bo'ldi" if lim == "cash" else f"Limitdan {_m(c['over'])} oshdi"
                out.append(("lim", c, f"🔴 <b>{why}</b>" + (f" (yangi yuk {_m(sh)} dan keyin)" if sh and not was_bad
                                                           else "") + " — endi nasiya berilmasin", True))
            elif band > p["od_band"]:
                head = {1: "⏰ <b>Qarz muddati o'tdi</b>", 2: "🟠 <b>Qarz 30 kundan ko'p kechikdi</b>",
                        3: "⚫ <b>Qarz 90 kundan ko'p kechikdi</b>"}[band]
                out.append(("od", c, f"{head}: {_m(c['od'])}, {c['od_days']} kun", band >= 3))
        with db.lock:
            db.c.execute("DELETE FROM alert_state")
            db.c.executemany("INSERT INTO alert_state(source, client_key, od_band, lim, updated) VALUES(?,?,?,?,?)",
                             rows)
            db.c.commit()
        if evs:
            set_setting("alert_event_id", evs[-1]["id"])
        if out:
            log(f"[tg] ogohlantirish: {len(out)} ta voqea")
        if not out or not tg_token() or setting("tg_alerts", "1") != "1":
            return out
        for x in tg_users():
            scope, items = user_scope(x), []
            for kind, c, text, to_admin in out:
                if x["role"] == "admin" and not to_admin:
                    continue   # admin muddati o'tganlarni ertalabki hisobotda ko'radi
                if x["role"] != "admin" and not any(in_scope(scope, {"source": s, "agent": a, "city": ct})
                                                    for s, a, ct in c["where"]):
                    continue
                items.append(text + "\n" + tg_client_text(c, agents=x["role"] != "agent"))
            if items:
                tg_send(x["chat_id"], "🔔 <b>Qarz bo'yicha ogohlantirish</b>\n\n" + "\n\n".join(items), "alert", x["id"])
        return out


def alerts_async():
    def run():
        try:
            check_alerts()
        except Exception:
            traceback.print_exc()
    threading.Thread(target=run, daemon=True).start()


def tg_digest_tick(t=None):
    """Har kuni bir marta, sozlamadagi soatdan boshlab 4 soat ichida (server o'sha paytda o'chiq bo'lsa — keyinroq)."""
    t = t or now()
    if not tg_token() or setting("tg_alerts", "1") != "1":
        return 0
    try:
        hour = int(setting("tg_digest_hour", "9"))
    except ValueError:
        hour = 9
    day = t.strftime("%Y-%m-%d")
    if not hour <= t.hour < hour + 4 or setting("tg_digest_day") == day:
        return 0
    set_setting("tg_digest_day", day)
    n = 0
    for x in tg_users():
        try:
            n += bool(tg_send(x["chat_id"], tg_digest_text(x), "digest", x["id"]))
        except Exception:
            traceback.print_exc()
    log(f"[tg] ertalabki hisobot: {n} kishiga")
    return n


# ---------- admin
def admin_tg():
    return {"configured": bool(setting("tg_token")), "token_ok": bool(tg_token()), "bot": setting("tg_bot") or "",
            "digest_hour": int(setting("tg_digest_hour", "9") or 9), "alerts_on": setting("tg_alerts", "1") == "1",
            "linked": len(tg_users()), "users": db.one("SELECT COUNT(*) AS n FROM users WHERE active=1")["n"],
            "log": db.q("SELECT l.ts, l.kind, l.ok, l.error, u.full_name FROM alert_log l LEFT JOIN users u "
                        "ON u.id=l.user_id ORDER BY l.id DESC LIMIT 20")}


def admin_tg_save(b):
    tok = str(b.get("token") or "").strip()
    if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{30,60}", tok):
        return 400, {"error": "Token ko'rinishi noto'g'ri. BotFather bergan to'liq tokenni qo'ying "
                              "(raqamlar, ikki nuqta va uzun harflar qatori)."}
    try:
        me = tg_call("getMe", token=tok, timeout=20) or {}
    except SourceError as e:
        return 400, {"error": f"Token ishlamadi: {e}"}
    bot = me.get("username") or ""
    if setting("tg_bot") and setting("tg_bot") != bot:
        db.x("DELETE FROM tg_users")   # boshqa bot: hamma qaytadan ulanishi kerak
    set_setting("tg_token", seal(tok))
    set_setting("tg_bot", bot)
    set_setting("tg_offset", 0)
    try:
        tg_call("setMyCommands", {"commands": [
            {"command": "qarz", "description": "Qarzlar bo'yicha hisobot"},
            {"command": "stop", "description": "Nasiya berilmaydigan mijozlar"},
            {"command": "mijoz", "description": "Mijozni tekshirish: qarzi va limiti"},
            {"command": "yordam", "description": "Yordam"}]}, token=tok, timeout=20)
    except SourceError:
        pass
    log(f"[tg] bot sozlandi: @{bot}")
    return 200, {"ok": True, "bot": bot}


def admin_tg_settings(b):
    if "digest_hour" in b:
        try:
            h = int(float(b.get("digest_hour")))
        except (TypeError, ValueError):
            return 400, {"error": "Soat noto'g'ri"}
        set_setting("tg_digest_hour", max(0, min(h, 23)))
    if "alerts_on" in b:
        set_setting("tg_alerts", "1" if b.get("alerts_on") else "0")
    return 200, {"ok": True}


def admin_tg_remove():
    for k in ("tg_token", "tg_bot", "tg_offset"):
        db.x("DELETE FROM settings WHERE k=?", (k,))
    log("[tg] bot o'chirildi")
    return 200, {"ok": True}


def admin_tg_test(u):
    l = db.one("SELECT chat_id FROM tg_users WHERE user_id=?", (u["id"],))
    if not l:
        return 400, {"error": "Avval o'zingizni ulang: yuqoridagi «Telegram» tugmasi."}
    ok = tg_send(l["chat_id"], "✅ <b>Sinov xabari</b> — bot ishlayapti.\n\n" + tg_digest_text(u, "📊 Qarzlar holati"),
                 "test", u["id"])
    return (200, {"ok": True}) if ok else (400, {"error": "Xabar yuborilmadi — jurnalni qarang."})


# ============================================================== HTTP
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "AgentQarz/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    STATIC_TYPES = {".png": "image/png", ".webmanifest": "application/manifest+json",
                    ".json": "application/json; charset=utf-8", ".apk": "application/vnd.android.package-archive"}

    def _static(self, path):
        """Ilova fayllari: manifest, ikonkalar, Android ilova (web/app). Faqat web papkasi ichidan, faqat ruxsat
        etilgan turlar."""
        root = os.path.realpath(WEB)
        full = os.path.realpath(os.path.join(root, path.lstrip("/")))
        ext = os.path.splitext(full)[1].lower()
        if not full.startswith(root + os.sep) or ext not in self.STATIC_TYPES or not os.path.isfile(full):
            return self._send(404, {"error": "Topilmadi"})
        with open(full, "rb") as f:
            data = f.read()
        hdr = {"Content-Disposition": f'attachment; filename="{os.path.basename(full)}"'} if ext == ".apk" else None
        return self._send(200, data, self.STATIC_TYPES[ext], hdr)

    def _token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == "aq_session":
                    return v
        return None

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 30 * 1024 * 1024:
            raise ValueError("too big")
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _ip(self):
        """Mijoz IP'si. X-Forwarded-For'ning birinchi qiymatini so'rov yuboruvchining o'zi yozadi — unga ishonilmaydi.
        Proksi ortida: proksi qo'ygan X-Real-IP, bo'lmasa X-Forwarded-For'ning oxirgi qiymati (uni proksi qo'shadi)."""
        if TRUST_PROXY:
            real = (self.headers.get("X-Real-IP") or "").strip()
            if real:
                return real
            xff = [x.strip() for x in (self.headers.get("X-Forwarded-For") or "").split(",") if x.strip()]
            if xff:
                return xff[-1]
        return self.client_address[0]

    def do_GET(self):
        p = urlparse(self.path)
        path, qs = p.path, parse_qs(p.query)
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(WEB, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/manifest.webmanifest" or path.startswith(("/icons/", "/app/")):
                return self._static(path)
            if path == "/api/state":
                u = user_by_token(self._token())
                setup = db.one("SELECT COUNT(*) AS n FROM users")["n"] == 0
                warn = STORAGE_WARNING if (setup or (u and u["role"] == "admin")) else ""
                return self._send(200, {"setup_needed": setup, "user": public_user(u) if u else None,
                                        "storage_warning": warn})
            u = user_by_token(self._token())
            if path.startswith("/api/") and not u:
                return self._send(401, {"error": "Avval tizimga kiring"})
            if path == "/api/ping":
                return self._send(200, {"ok": True})
            if path == "/api/debts":
                d = api_debts(u, qs)
                if u["role"] != "admin":   # saytda limit faqat adminga; Telegram bot api_debts'dan to'liq oladi
                    d["limits"] = {}
                return self._send(200, d)
            if path == "/api/order":
                return self._send(*order_items(u, qs))
            if path == "/api/revise":
                return self._send(*client_revise(u, qs))
            if path == "/api/payments":
                return self._send(200, payments_list(u, qs))
            if path == "/api/history":
                return self._send(200, api_history(u, qs))
            if path == "/api/tg/me":
                return self._send(200, tg_me(u))
            if path.startswith("/api/admin/"):
                if u["role"] != "admin":
                    return self._send(403, {"error": "Faqat admin uchun"})
                if path == "/api/admin/users":
                    return self._send(200, admin_users())
                if path == "/api/admin/agents":
                    return self._send(200, admin_agents())
                if path == "/api/admin/sources":
                    return self._send(200, admin_sources())
                if path == "/api/admin/limits/log":
                    return self._send(200, limits_log(qs))
                if path == "/api/admin/tg":
                    return self._send(200, admin_tg())
            return self._send(404, {"error": "Topilmadi"})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": f"Server xatosi: {e}"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            b = self._body()
        except Exception:
            return self._send(400, {"error": "So'rov noto'g'ri"})
        try:
            if path == "/api/setup":
                if db.one("SELECT COUNT(*) AS n FROM users")["n"] > 0:
                    return self._send(400, {"error": "Admin allaqachon yaratilgan"})
                b["role"] = "admin"
                code, res = admin_save_user(b, {"id": -1})
                if code != 200:
                    return self._send(code, res)
                return self._login_ok(res["id"])
            if path == "/api/login":
                ip = self._ip()
                uname = str(b.get("username") or "").strip()
                ukey = "u:" + uname.lower()
                u = db.one("SELECT * FROM users WHERE username=?", (uname,))
                if login_blocked(ip, ukey, u):
                    return self._send(429, {"error": "Ko'p noto'g'ri urinish. 10 daqiqadan keyin qayta urinib ko'ring."})
                if not u or not check_pw(u, str(b.get("password") or "")):
                    FAILS.setdefault(ip, []).append(time.time())
                    FAILS.setdefault(ukey, []).append(time.time())
                    return self._send(401, {"error": "Login yoki parol noto'g'ri"})
                FAILS.pop(ukey, None)
                ips = KNOWN_IPS.setdefault(u["id"], set())
                if len(ips) < 50:
                    ips.add(ip)
                if not u["active"]:
                    return self._send(403, {"error": "Akkaunt o'chirilgan. Adminga murojaat qiling."})
                return self._login_ok(u["id"])
            if path == "/api/logout":
                db.x("DELETE FROM sessions WHERE token=?", (self._token() or "",))
                return self._send(200, {"ok": True}, headers={
                    "Set-Cookie": "aq_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})
            u = user_by_token(self._token())
            if not u:
                return self._send(401, {"error": "Avval tizimga kiring"})
            if path == "/api/password":
                if not check_pw(u, str(b.get("old") or "")):
                    return self._send(400, {"error": "Eski parol noto'g'ri"})
                if len(str(b.get("new") or "")) < 6:
                    return self._send(400, {"error": "Yangi parol kamida 6 belgi bo'lsin"})
                s, h = hash_pw(str(b["new"]))
                db.x("UPDATE users SET pw_salt=?, pw_hash=? WHERE id=?", (s, h, u["id"]))
                # boshqa qurilmalardagi sessiyalar yopiladi (parol kimgadir ma'lum bo'lib qolgan bo'lsa), joriysi qoladi
                db.x("DELETE FROM sessions WHERE user_id=? AND token<>?", (u["id"], self._token() or ""))
                return self._send(200, {"ok": True})
            if path == "/api/payments/add":
                return self._send(*payment_add(u, b))
            if path == "/api/payments/cancel":
                return self._send(*payment_cancel(u, b))
            if path == "/api/tg/link":
                return self._send(*tg_link_code(u))
            if path == "/api/tg/unlink":
                db.x("DELETE FROM tg_users WHERE user_id=?", (u["id"],))
                return self._send(200, {"ok": True})
            if not path.startswith("/api/admin/"):
                return self._send(404, {"error": "Topilmadi"})
            if u["role"] != "admin":
                return self._send(403, {"error": "Faqat admin uchun"})
            if path == "/api/admin/users/save":
                return self._send(*admin_save_user(b, u))
            if path == "/api/admin/users/delete":
                return self._send(*admin_delete_user(b, u))
            if path == "/api/admin/sources/save":
                return self._send(*admin_save_source(b))
            if path == "/api/admin/sources/delete":
                return self._send(*admin_delete_source(b))
            if path == "/api/admin/sync":
                res = sync_all(b.get("key"), force=bool(b.get("force")))
                if res.get("busy"):
                    return self._send(409, {"error": "Yangilash allaqachon ketmoqda, biroz kuting."})
                return self._send(200, {"ok": True, "result": res})
            if path == "/api/admin/import":
                try:
                    return self._send(*admin_import(b))
                except SuspiciousData as e:
                    return self._send(409, {"error": str(e), "suspicious": True})
                except SourceError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/admin/payments/decide":
                return self._send(*payment_decide(u, b))
            if path == "/api/admin/limits/save":
                return self._send(*limits_save(u, b))
            if path == "/api/admin/promise/save":
                return self._send(*promise_save(u, b))
            if path == "/api/admin/tg/save":
                return self._send(*admin_tg_save(b))
            if path == "/api/admin/tg/settings":
                return self._send(*admin_tg_settings(b))
            if path == "/api/admin/tg/remove":
                return self._send(*admin_tg_remove())
            if path == "/api/admin/tg/test":
                return self._send(*admin_tg_test(u))
            if path == "/api/admin/settings":
                if isinstance(b.get("limit_policy"), dict):   # avval tekshiriladi: xato bo'lsa hech narsa saqlanmaydi
                    code, res = save_limit_policy(b["limit_policy"])
                    if code != 200:
                        return self._send(code, res)
                m = int(float(b.get("sync_minutes") or 15))
                set_setting("sync_minutes", max(2, min(m, 1440)))
                if "payment_wait_days" in b:
                    set_setting("payment_wait_days", max(1, min(int(float(b.get("payment_wait_days") or 3)), 60)))
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "Topilmadi"})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": f"Server xatosi: {e}"})

    def _login_ok(self, uid):
        tok = secrets.token_urlsafe(32)
        db.x("INSERT INTO sessions(token, user_id, expires) VALUES(?,?,?)",
             (tok, uid, time.time() + SESSION_DAYS * 86400))
        db.x("UPDATE users SET last_login=? WHERE id=?", (now_s(), uid))
        db.x("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        u = db.one("SELECT * FROM users WHERE id=?", (uid,))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return self._send(200, {"ok": True, "user": public_user(u)}, headers={
            "Set-Cookie": f"aq_session={tok}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; SameSite=Lax{secure}"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8090"))
    threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=tg_loop, daemon=True).start()
    srv = Server((host, port), Handler)
    log(f"Agentlar qarzdorligi: http://localhost:{port}  (ma'lumotlar: {DATA})")
    if STORAGE_WARNING:
        log("DIQQAT: " + STORAGE_WARNING)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
