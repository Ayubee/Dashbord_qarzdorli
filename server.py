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
from urllib.parse import urlencode, urlparse, parse_qs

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


def setting(k, default=None):
    r = db.one("SELECT v FROM settings WHERE k=?", (k,))
    return r["v"] if r else default


def set_setting(k, v):
    db.x("INSERT INTO settings(k, v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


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


def _sd_get_json(src, path):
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
        st, loc, ck, page = http_req(src["host"], "GET", path,
                                     headers={"X-Requested-With": "XMLHttpRequest",
                                              "Accept": "application/json, text/javascript, */*"},
                                     cookies=s["cookies"], timeout=180)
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


def fetch_salesdoc(src):
    if not src["username"] or not src["password"]:
        raise SourceError("Login/parol kiritilmagan.")
    rows, start, size, total = [], 0, 2000, None
    sample = None
    while True:
        q = urlencode({"type": "debt", "status": "2", "page": "index", "draw": "1",
                       "start": start, "length": size, "_": int(time.time() * 1000)})
        j = _sd_get_json(src, "/clients/computation/AjaxIndex?" + q)
        data = j.get("data") or []
        if total is None:
            total = int(num(j.get("recordsFiltered") or len(data)))
        for d in data:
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
def import_linko_excel(raw):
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
    c_client = col("клиент", "mijoz", "client", default=1)
    c_type = col("тип", default=2)
    c_agent = col("агент", "agent", default=3)
    c_desc = col("описан", "izoh", default=4)
    c_phone = col("телеф", "phone", default=5)
    c_zone = col("террит", "hudud", default=6)
    c_total = col("по всем", "jami", "total", default=len(head) - 1)
    out = []
    for r in all_rows[1:]:
        if not r or c_client >= len(r) or not r[c_client] or str(r[c_client]).strip().upper() == "SUM":
            continue
        bal = num(r[c_total]) if c_total < len(r) else 0
        debt = -bal
        if abs(debt) < 0.005:
            continue
        g = lambda i: str(r[i]).strip() if i is not None and i < len(r) and r[i] is not None else ""
        out.append({
            "ext_id": g(0), "order_no": "", "client_id": g(0), "client": g(c_client), "firm": g(c_desc),
            "agent": g(c_agent) or "—", "currency": "UZS", "cur_raw": "", "debt": debt, "total": 0, "paid": 0,
            "date": "", "due": "", "day_exp": None, "phone": g(c_phone), "city": g(c_zone),
            "category": g(c_type), "price_type": "", "client_balance": debt})
    return out


# ============================================================== sinxronlash
SYNC_LOCK = threading.Lock()
SYNC_STATE = {"running": False, "current": None}
COLS = ["ext_id", "order_no", "client_id", "client", "firm", "agent", "currency", "cur_raw", "debt", "total", "paid",
        "date", "due", "day_exp", "phone", "city", "category", "price_type", "client_balance"]


def store_rows(key, rows, sample=None):
    with db.lock:
        db.c.execute("DELETE FROM debts WHERE source=?", (key,))
        db.c.executemany(
            f"INSERT INTO debts(source, {', '.join(COLS)}) VALUES(?, {', '.join('?' * len(COLS))})",
            [(key, *[r.get(c) for c in COLS]) for r in rows])
        db.c.execute("UPDATE sources SET last_sync=?, last_ok=?, last_error=NULL, rows=?, sample=COALESCE(?, sample) "
                     "WHERE key=?", (now_s(), now_s(), len(rows),
                                     json.dumps(sample, ensure_ascii=False)[:20000] if sample else None, key))
        db.c.commit()
    try:
        match_payments(key)
    except Exception:
        traceback.print_exc()


# ============================================================== to'lovlar (agent yig'gan pul)
PAY_STATUSES = ("pending", "confirmed", "auto", "rejected")
CKEY = "COALESCE(NULLIF(client_id, ''), client)"


def client_debt(source, ck, cur):
    r = db.one(f"SELECT COALESCE(SUM(debt), 0) AS s FROM debts WHERE source=? AND {CKEY}=? AND currency=? AND debt>0",
               (source, ck, cur))
    return r["s"] if r else 0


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


def pending_by_client():
    """Har bir mijoz bo'yicha kutilayotgan summa (kim kiritganidan qat'i nazar)."""
    out = {}
    for p in db.q("SELECT source, client_key, currency, SUM(amount) AS s, COUNT(*) AS n FROM payments "
                  "WHERE status='pending' GROUP BY source, client_key, currency"):
        out[f"{p['source']}|{p['client_key']}|{p['currency']}"] = {"sum": p["s"], "n": p["n"]}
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
    r0 = rows_ok[0]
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


def sync_source(key):
    src = db.one("SELECT * FROM sources WHERE key=?", (key,))
    if not src:
        raise SourceError("Manba topilmadi.")
    SYNC_STATE["current"] = src["title"]
    try:
        if src["kind"] == "salesdoc":
            rows, sample = fetch_salesdoc(src)
        elif src["kind"] == "linko":
            rows, sample = fetch_linko(src)
        else:
            raise SourceError("Noma'lum manba turi.")
        store_rows(key, rows, sample)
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


def sync_all(only=None):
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
                res[s["key"]] = {"ok": True, "rows": sync_source(s["key"])}
            except SourceError as e:
                res[s["key"]] = {"ok": False, "error": str(e)}
    finally:
        SYNC_STATE["running"] = False
        SYNC_LOCK.release()
    return res


def sync_loop():
    time.sleep(3)
    while True:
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


def too_many_fails(ip):
    t = [x for x in FAILS.get(ip, []) if time.time() - x < 600]
    FAILS[ip] = t
    return len(t) >= 10


# ============================================================== API
def _ship_date(v):
    v = str(v or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            pass
    return None


def apply_overdue(rows):
    """Yuk chiqqan kundan (date) manba sozlamasidagi kun o'tsa — muddati o'tgan.
    day_exp: muddatgacha qolgan kun (manfiy = shuncha kun o'tib ketgan)."""
    days = {r["key"]: r["overdue_days"] for r in db.q("SELECT key, overdue_days FROM sources")}
    today = datetime.now(TZ).date()
    for r in rows:
        n = days.get(r["source"])
        d = _ship_date(r.get("date"))
        if not n or not d:
            continue
        due = d + timedelta(days=int(n))
        r["due"] = due.isoformat()
        r["day_exp"] = (due - today).days


def api_debts(u, qs):
    scope = user_scope(u)
    rows = db.q("SELECT d.*, s.title AS source_title FROM debts d JOIN sources s ON s.key=d.source "
                "WHERE d.debt > 0 ORDER BY d.client")
    if scope is not None:
        rows = [r for r in rows if in_scope(scope, r)]
    # agent akkaunt nomlarini biriktirish (admin uchun: qaysi foydalanuvchiga tegishli)
    owners = {}
    for r in db.q("SELECT ua.source, ua.agent, u.full_name, u.username FROM user_agents ua "
                  "JOIN users u ON u.id=ua.user_id WHERE u.role='agent'"):
        owners.setdefault((r["source"], r["agent"]), r["full_name"] or r["username"])
    for r in rows:
        r["owner"] = owners.get((r["source"], r["agent"]), "")
        r.pop("id", None)
    apply_overdue(rows)
    srcs = db.q("SELECT key, kind, title, enabled, last_sync, last_ok, last_error, rows, overdue_days "
                "FROM sources ORDER BY sort")
    vis = {f"{r['source']}|{r['client_id'] or r['client']}" for r in rows}
    pending = {k: v for k, v in pending_by_client().items() if k.rsplit("|", 1)[0] in vis}
    return {"rows": rows, "sources": srcs, "sync": dict(SYNC_STATE), "pending": pending,
            "pending_count": db.one("SELECT COUNT(*) AS n FROM payments WHERE status='pending'")["n"]
            if u["role"] == "admin" else None,
            "scope_empty": scope is not None and not scope["agents"] and not scope["cities"]}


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
    for u in us:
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
            "payment_wait_days": wait_days()}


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
        db.x("UPDATE sources SET password=? WHERE key=?", (str(b["password"]), key))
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
    db.x("DELETE FROM debts WHERE source=?", (key,))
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
    rows = import_linko_excel(raw)
    store_rows(key, rows)
    db.x("UPDATE sources SET last_error=? WHERE key=?", (f"Excel'dan yuklandi ({b.get('name') or 'fayl'})", key))
    return 200, {"ok": True, "rows": len(rows)}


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
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

    def do_GET(self):
        p = urlparse(self.path)
        path, qs = p.path, parse_qs(p.query)
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(WEB, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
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
                return self._send(200, api_debts(u, qs))
            if path == "/api/payments":
                return self._send(200, payments_list(u, qs))
            if path.startswith("/api/admin/"):
                if u["role"] != "admin":
                    return self._send(403, {"error": "Faqat admin uchun"})
                if path == "/api/admin/users":
                    return self._send(200, admin_users())
                if path == "/api/admin/agents":
                    return self._send(200, admin_agents())
                if path == "/api/admin/sources":
                    return self._send(200, admin_sources())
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
                if too_many_fails(ip):
                    return self._send(429, {"error": "Ko'p noto'g'ri urinish. 10 daqiqadan keyin qayta urinib ko'ring."})
                u = db.one("SELECT * FROM users WHERE username=?", (str(b.get("username") or "").strip(),))
                if not u or not check_pw(u, str(b.get("password") or "")):
                    FAILS.setdefault(ip, []).append(time.time())
                    return self._send(401, {"error": "Login yoki parol noto'g'ri"})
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
                return self._send(200, {"ok": True})
            if path == "/api/payments/add":
                return self._send(*payment_add(u, b))
            if path == "/api/payments/cancel":
                return self._send(*payment_cancel(u, b))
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
                res = sync_all(b.get("key"))
                if res.get("busy"):
                    return self._send(409, {"error": "Yangilash allaqachon ketmoqda, biroz kuting."})
                return self._send(200, {"ok": True, "result": res})
            if path == "/api/admin/import":
                try:
                    return self._send(*admin_import(b))
                except SourceError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/admin/payments/decide":
                return self._send(*payment_decide(u, b))
            if path == "/api/admin/settings":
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
