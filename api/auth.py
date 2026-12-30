# -*- coding: utf-8 -*-
"""Вход в Памятку через Discord — пробная версия аккаунтов.

Паролей и базы данных нет: кто вы, подтверждает Discord, а сервер
выдаёт подписанный пропуск на 30 дней. Подпись делается ключом,
выведенным из секрета Discord-приложения, поэтому хранить отдельно
ничего не нужно, а подделать пропуск без секрета нельзя. Секрет
лежит только в переменных Vercel — в программе его нет.

Как пропуск попадает в программу. Программа поднимает у себя на
127.0.0.1 одноразовый приёмник и открывает браузер. Человек входит в
Discord, Discord возвращает его сюда, а отсюда браузер уходит на тот
самый приёмник с пропуском. Уйти можно только на 127.0.0.1 — адрес
жёстко задан здесь, из запроса берётся лишь номер порта, — так что
увести пропуск на чужой сайт нельзя.

Статистика. Программа при запуске шлёт анонимную отметку: случайный
номер установки и версию — без ника, без данных о человеке. Сервер
складывает номера в HyperLogLog-счётчики Redis: они считают уникальных
почти точно и не хранят сами номера в читаемом виде. Смотреть отчёт
может только автор — по входу через Discord и списку PAMYATKA_ADMIN_IDS.

Адреса (все через /auth):
  ?step=status          настроены ли вход и хранилище
  ?step=start&port&nonce  начать вход — уводит на Discord
  ?code&state           Discord вернул человека — меняем код на профиль
  ?step=me              кто владелец пропуска (Authorization: Bearer)
  ?step=tg_start…       вход через Telegram-бота (TELEGRAM_BOT_TOKEN)
  POST ?step=tg         вебхук бота — бот настраивается сам при первом входе
  POST ?step=ping       отметка о запуске {id, ver, token?}
  ?step=stats           отчёт для автора (Authorization: Bearer)
  ?step=pay&uid[&plan]  выбор срока или переход на страницу Platega
  ?step=paid&o          возврат после оплаты: проверяем и включаем
  POST ?step=platega    уведомление Platega об оплате (callback)
  POST ?step=redeem     активировать ключ {code} (Authorization: Bearer)
  POST ?step=keygen     создать ключи {days, uses, count, note} — автор
  GET  ?step=keys       список ключей — автор
  POST ?step=keyrevoke  отозвать ключ {code} — автор
  GET  ?step=paylog     последние уведомления об оплате — автор
  POST ?step=grant      продлить подписку {uid, days} — автор (пропуск или куки сайта)

Подписка. Срок подписки, заказы и платежи хранятся в Postgres (Neon),
там же, где форум. Уведомлению Platega на слово не верим: по номеру
транзакции сами спрашиваем у Platega статус и сумму и только потом
продлеваем. Каждый платёж засчитывается один раз.
"""
import os, re, json, time, hmac, base64, hashlib, secrets, threading
import urllib.request, urllib.parse, urllib.error
from http.server import BaseHTTPRequestHandler

CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
# вход через Telegram: токен бота от @BotFather — больше ничего настраивать не надо
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
BASE = os.environ.get("PAMYATKA_BASE_URL",
                      "https://pamyatka-proxy.vercel.app").rstrip("/")
REDIRECT = BASE + "/auth"
TTL = 90 * 24 * 3600                   # пропуск живёт три месяца: вход
                                       # теперь обязателен, дёргать чаще незачем
COOKIE = "pm_s"                        # пропуск сайта — в HttpOnly-куке
DOWNLOAD_URL = os.environ.get(
    "PAMYATKA_DOWNLOAD_URL",
    "https://raw.githubusercontent.com/vadimran1/RMRP/main/"
    "Setup-Pamyatka-RMRP.exe")
STATE_TTL = 600                        # на сам вход — десять минут
# пробные «подписчики»: Discord ID через запятую в переменной Vercel
VIP = {x.strip() for x in os.environ.get("PAMYATKA_VIP_IDS", "").split(",")
       if x.strip()}
UA = "PamyatkaAuth/1.0 (+https://pamyatka-proxy.vercel.app)"
# Закрыть проект (вход, скачивание, оплата — страница «Проект закрыт»):
# PAMYATKA_CLOSED=1 в переменных Vercel.
CLOSED = os.environ.get("PAMYATKA_CLOSED", "0").strip() in ("1", "yes", "true")
CLOSED_TITLE = "Проект закрыт"
CLOSED_TEXT = ("Onyx больше не развивается: вход, скачивание, "
               "подписка и нейросети отключены. Спасибо всем, кто пользовался!")
ADMINS = {x.strip() for x in
          os.environ.get("PAMYATKA_ADMIN_IDS", "").split(",") if x.strip()}
# привязка Telegram к Discord: «TelegramID=DiscordID» через запятую —
# вход через Telegram попадает в тот же аккаунт (подписка, права автора)
TG_LINKS = dict(x.strip().split("=", 1) for x in
                os.environ.get("PAMYATKA_TG_LINKS", "").split(",") if x.count("=") == 1)
TG_LINKS = {k.strip(): v.strip() for k, v in TG_LINKS.items() if k.strip() and v.strip()}
def _find_redis():
    """Адрес и ключ REST-доступа к Redis.

    При подключении хранилища Vercel разрешает дать переменным свою
    приставку: вместо KV_REST_API_URL выходит, скажем,
    STORAGE_KV_REST_API_URL. Поэтому ищем по окончанию имени, а не по
    точному совпадению. Ключ «только для чтения» не подходит — пропускаем.
    """
    env = os.environ
    for url_end, tok_end in (("KV_REST_API_URL", "KV_REST_API_TOKEN"),
                             ("REDIS_REST_URL", "REDIS_REST_TOKEN"),
                             ("REDIS_REST_API_URL", "REDIS_REST_API_TOKEN")):
        for name in sorted(env):
            if name.endswith(url_end) and env[name].startswith(("https://", "http://")):
                pre = name[:-len(url_end)]
                tok = env.get(pre + tok_end, "")
                if tok:
                    return env[name].rstrip("/"), tok
    return "", ""


def storage_names():
    """Имена (не значения!) переменных, похожих на хранилище, — для
    подсказки, если подключение не нашлось."""
    marks = ("KV_", "REDIS", "UPSTASH")
    return sorted(n for n in os.environ
                  if any(m in n for m in marks)
                  and "READ_ONLY" not in n)


class RedisError(Exception):
    pass


CRLF = bytes([13, 10])


def _resp_pack(cmd):
    """Команда в протоколе Redis: массив строк с длинами."""
    out = [b"*" + str(len(cmd)).encode() + CRLF]
    for a in cmd:
        b = a if isinstance(a, bytes) else str(a).encode("utf-8")
        out.append(b"$" + str(len(b)).encode() + CRLF + b + CRLF)
    return b"".join(out)


def _resp_read(f):
    line = f.readline()
    if not line:
        raise ConnectionError("Redis закрыл соединение")
    kind, rest = line[:1], line[1:].rstrip(CRLF)
    if kind == b"+":
        return rest.decode("utf-8", "replace")
    if kind == b"-":
        return RedisError(rest.decode("utf-8", "replace"))
    if kind == b":":
        return int(rest)
    if kind == b"$":
        n = int(rest)
        if n < 0:
            return None
        return f.read(n + 2)[:n].decode("utf-8", "replace")
    if kind == b"*":
        n = int(rest)
        if n < 0:
            return None
        return [_resp_read(f) for _ in range(n)]
    raise ConnectionError("непонятный ответ Redis")


def _resp_pipeline(url, cmds):
    """Несколько команд одним заходом по обычному подключению Redis."""
    import socket, ssl
    u = urllib.parse.urlparse(url)
    host, port = u.hostname, u.port or 6379
    raw = socket.create_connection((host, port), timeout=6)
    sock = (ssl.create_default_context().wrap_socket(
        raw, server_hostname=host) if u.scheme == "rediss" else raw)
    pre = []
    if u.password:
        pw = urllib.parse.unquote(u.password)
        user = urllib.parse.unquote(u.username or "")
        pre.append(["AUTH", user, pw] if user else ["AUTH", pw])
    db = (u.path or "").strip("/")
    if db.isdigit() and db != "0":
        pre.append(["SELECT", db])
    try:
        sock.sendall(b"".join(_resp_pack(c) for c in pre + list(cmds)))
        f = sock.makefile("rb")
        res = [_resp_read(f) for _ in range(len(pre) + len(cmds))]
    finally:
        sock.close()
    for r in res[:len(pre)]:
        if isinstance(r, RedisError):
            raise r                    # не пустили — дальше смысла нет
    return [None if isinstance(r, RedisError) else r
            for r in res[len(pre):]]


def _find_tcp():
    """Адрес обычного подключения: …REDIS_URL или …KV_URL с redis://."""
    for name in sorted(os.environ):
        v = os.environ[name]
        if (name.endswith("REDIS_URL") or name.endswith("KV_URL")) and \
                v.startswith(("redis://", "rediss://")):
            return v
    return ""


REDIS_URL, REDIS_TOKEN = _find_redis()
# веб-доступа нет — пробуем обычное подключение (так даёт хранилище «Redis»)
REDIS_TCP = "" if (REDIS_URL and REDIS_TOKEN) else _find_tcp()
STORE = bool((REDIS_URL and REDIS_TOKEN) or REDIS_TCP)
KEEP = 400 * 24 * 3600                # дневные счётчики живут чуть больше года


# ------------------------------------------------------------ Postgres ---
# Подписки и платежи — в Postgres (Neon), как форум. Vercel кладёт адрес в
# DATABASE_URL (бывает с приставкой: STORAGE_DATABASE_URL), поэтому ищем
# по окончанию имени.
def _find_pg():
    env = os.environ
    for end in ("DATABASE_URL", "POSTGRES_URL"):
        for name in sorted(env):
            if name.endswith(end) and env[name].startswith(
                    ("postgres://", "postgresql://")):
                return env[name]
    return ""


PG_URL = _find_pg()
PG_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS pm_subs (
        uid TEXT PRIMARY KEY, until BIGINT NOT NULL, updated BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pm_orders (
        id TEXT PRIMARY KEY, uid TEXT NOT NULL, rub NUMERIC NOT NULL,
        tx TEXT UNIQUE, created BIGINT NOT NULL, days INTEGER)""",
    """CREATE TABLE IF NOT EXISTS pm_payments (
        tx TEXT PRIMARY KEY, uid TEXT NOT NULL, rub NUMERIC NOT NULL,
        status TEXT NOT NULL, at BIGINT NOT NULL, until BIGINT, days INTEGER)""",
    """ALTER TABLE pm_orders ADD COLUMN IF NOT EXISTS days INTEGER""",
    """ALTER TABLE pm_payments ADD COLUMN IF NOT EXISTS days INTEGER""",
    # статистика: кто запускал в какой день, установки, аккаунты, счётчики
    """CREATE TABLE IF NOT EXISTS pm_seen (
        day TEXT NOT NULL, iid TEXT NOT NULL, opens INTEGER NOT NULL,
        PRIMARY KEY (day, iid))""",
    """CREATE TABLE IF NOT EXISTS pm_inst (
        iid TEXT PRIMARY KEY, ver TEXT NOT NULL, first TEXT NOT NULL,
        last TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pm_acc (
        uid TEXT PRIMARY KEY, first TEXT NOT NULL, last TEXT NOT NULL,
        web INTEGER NOT NULL DEFAULT 0, dl INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS pm_accday (
        day TEXT NOT NULL, uid TEXT NOT NULL, PRIMARY KEY (day, uid))""",
    """CREATE TABLE IF NOT EXISTS pm_count (
        day TEXT NOT NULL, name TEXT NOT NULL, n INTEGER NOT NULL,
        PRIMARY KEY (day, name))""",
    # ключи активации и кто их активировал
    """CREATE TABLE IF NOT EXISTS pm_keys (
        code TEXT PRIMARY KEY, days INTEGER NOT NULL, max_uses INTEGER NOT NULL,
        uses INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
        created BIGINT NOT NULL, created_by TEXT NOT NULL DEFAULT '',
        revoked INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS pm_key_uses (
        code TEXT NOT NULL, uid TEXT NOT NULL, at BIGINT NOT NULL, until BIGINT,
        PRIMARY KEY (code, uid))""",
    # вход через Telegram: одноразовая метка из ссылки t.me/бот?start=…
    """CREATE TABLE IF NOT EXISTS pm_tg (
        n TEXT PRIMARY KEY, created BIGINT NOT NULL, state TEXT NOT NULL,
        uid TEXT, name TEXT, login TEXT)""",
    # привязка Telegram к Discord, сделанная самим пользователем
    """CREATE TABLE IF NOT EXISTS pm_links (
        tg TEXT PRIMARY KEY, dc TEXT NOT NULL, at BIGINT NOT NULL)""",
    # журнал уведомлений об оплате
    """CREATE TABLE IF NOT EXISTS pm_paylog (
        at BIGINT NOT NULL, kind TEXT NOT NULL, result TEXT NOT NULL,     -- at: миллисекунды
        op TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
        amount TEXT NOT NULL DEFAULT '')""",
)
_pg = {"conn": None, "ready": False}
_PG_LOCK = threading.RLock()


def _pg_locked(fn):
    """Одно соединение на экземпляр, а запросы идут в потоках параллельно:
    без замка второй поток падает с «cannot be re-entered recursively»."""
    def run(*args):
        with _PG_LOCK:
            return fn(*args)
    return run



@_pg_locked
def pg(fn, *args):
    """fn(cur, *args) в одной транзакции Postgres.

    Neon усыпляет базу, и соединение тёплого экземпляра может оказаться
    мёртвым — тогда один раз переподключаемся. При первом заходе
    создаём таблицы.
    """
    import psycopg2
    for attempt in (0, 1):
        try:
            c = _pg["conn"]
            if c is None or c.closed:
                c = _pg["conn"] = psycopg2.connect(
                    PG_URL, connect_timeout=10, application_name="pamyatka-auth")
            with c:                            # commit, а при ошибке rollback
                with c.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = 8000")
                    if not _pg["ready"]:
                        for sql in PG_SCHEMA:
                            cur.execute(sql)
                    res = fn(cur, *args)
            _pg["ready"] = True
            return res
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            old, _pg["conn"] = _pg["conn"], None
            try:
                old.close()
            except Exception:
                pass
            if attempt:
                raise


# где живут подписки и статистика: Postgres, а если его нет — Redis
SUBS = "postgres" if PG_URL else ("redis" if STORE else "")
STATS = SUBS
MSK = 3 * 3600                        # сутки считаем по Москве, а не по UTC


# ------------------------------------------------------------ хранилище ---
def redis(*cmds):
    """Несколько команд Redis одним запросом. Без хранилища — None."""
    if not (REDIS_URL and REDIS_TOKEN):
        return _resp_pipeline(REDIS_TCP, cmds) if REDIS_TCP else None
    req = urllib.request.Request(
        REDIS_URL + "/pipeline", data=json.dumps(list(cmds)).encode("utf-8"),
        method="POST", headers={"Authorization": "Bearer " + REDIS_TOKEN,
                                "Content-Type": "application/json",
                                "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=8) as r:
        return [x.get("result") for x in json.loads(r.read().decode())]


def day(offset=0):
    return time.strftime("%Y-%m-%d",
                         time.gmtime(time.time() + MSK - offset * 86400))


def _iid(install_id):
    """Номер установки → солёный хэш: одинаковый для одной установки,
    но обратно не восстановить."""
    return hashlib.sha256(("pamyatka-iid-v1:" + install_id).encode()).hexdigest()[:24]


def _pg_account(cur, uid, d, web=0, dl=0):
    cur.execute("INSERT INTO pm_acc (uid, first, last, web, dl) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (uid) DO UPDATE SET "
                "last = %s, web = CASE WHEN pm_acc.web > %s THEN pm_acc.web ELSE %s END, "
                "dl = CASE WHEN pm_acc.dl > %s THEN pm_acc.dl ELSE %s END",
                (uid, d, d, web, dl, d, web, web, dl, dl))
    cur.execute("INSERT INTO pm_accday (day, uid) VALUES (%s, %s) "
                "ON CONFLICT (day, uid) DO NOTHING", (d, uid))


def _pg_count(cur, d, name, n=1):
    cur.execute("INSERT INTO pm_count (day, name, n) VALUES (%s, %s, %s) "
                "ON CONFLICT (day, name) DO UPDATE SET n = pm_count.n + %s",
                (d, name, n, n))


def note_account(uid, web=False, dl=False):
    """Аккаунт вошёл / скачал — в статистику. Ошибки глотаем: счётчик
    не должен мешать ни входу, ни скачиванию."""
    try:
        d = day()
        if STATS == "postgres":
            def f(cur):
                _pg_account(cur, uid, d, int(web), int(dl))
                if dl:
                    _pg_count(cur, d, "dl")
            return pg(f)
        cmds = [["PFADD", "acc:all", uid]]
        if web:
            cmds.append(["PFADD", "web:all", uid])
        if dl:
            cmds += [["PFADD", "dl:all", uid], ["INCR", "dl:d:" + d],
                     ["EXPIRE", "dl:d:" + d, KEEP]]
        redis(*cmds)
    except Exception as e:
        print("статистика:", type(e).__name__, e)


def record_ping(install_id, ver, uid=None):
    d = day()
    if STATS == "postgres":
        h = _iid(install_id)

        def f(cur):
            cur.execute("INSERT INTO pm_seen (day, iid, opens) VALUES (%s, %s, 1) "
                        "ON CONFLICT (day, iid) DO UPDATE SET opens = pm_seen.opens + 1",
                        (d, h))
            cur.execute("INSERT INTO pm_inst (iid, ver, first, last) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (iid) DO UPDATE SET "
                        "ver = %s, last = %s", (h, ver, d, d, ver, d))
            if uid:
                _pg_account(cur, uid, d)
            return True
        return pg(f)
    cmds = [["PFADD", "u:d:" + d, install_id], ["EXPIRE", "u:d:" + d, KEEP],
            ["PFADD", "u:all", install_id],
            ["INCR", "open:d:" + d], ["EXPIRE", "open:d:" + d, KEEP],
            ["PFADD", "u:v:" + ver, install_id], ["SADD", "versions", ver]]
    if uid:
        cmds += [["PFADD", "acc:d:" + d, uid], ["EXPIRE", "acc:d:" + d, KEEP],
                 ["PFADD", "acc:all", uid]]
    return redis(*cmds)


def _by_version(vers):
    """Новые версии сверху: 6.19, 6.18, … 6.9 — а не по числу людей."""
    key = lambda x: tuple(int(p) for p in x["ver"].split(".") if p.isdigit())
    return sorted(vers, key=key, reverse=True)


def report_pg():
    days = [day(i) for i in range(30)]
    d0, d6, d29 = days[0], days[6], days[29]

    def f(cur):
        cur.execute("SELECT day, COUNT(*), SUM(opens) FROM pm_seen "
                    "WHERE day >= %s GROUP BY day", (d29,))
        per = {d: (int(u), int(o or 0)) for d, u, o in cur.fetchall()}
        cur.execute("SELECT day, n FROM pm_count WHERE name = 'q' AND day >= %s", (d29,))
        qs = {d: int(n) for d, n in cur.fetchall()}
        cur.execute("SELECT COUNT(DISTINCT iid) FROM pm_seen WHERE day >= %s", (d6,))
        week = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(DISTINCT iid) FROM pm_seen WHERE day >= %s", (d29,))
        month_ = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM pm_inst")
        total = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*), COALESCE(SUM(web), 0), COALESCE(SUM(dl), 0) FROM pm_acc")
        acc_all, web_all, dl_all = (int(x) for x in cur.fetchone())
        cur.execute("SELECT COUNT(*) FROM pm_accday WHERE day = %s", (d0,))
        acc_today = int(cur.fetchone()[0])
        # версия — та, с которой установка заходила последней; только
        # установки, живые за 30 дней, иначе старые версии висят вечно
        cur.execute("SELECT ver, COUNT(*) FROM pm_inst WHERE last >= %s "
                    "GROUP BY ver", (d29,))
        vers = [{"ver": v, "users": int(n)} for v, n in cur.fetchall()]
        cur.execute("SELECT name, n FROM pm_count WHERE day = %s", (d0,))
        cnt = {k: int(n) for k, n in cur.fetchall()}
        # больше года не храним
        cur.execute("DELETE FROM pm_seen WHERE day < %s", (day(400),))
        cur.execute("DELETE FROM pm_accday WHERE day < %s", (day(400),))
        return per, qs, week, month_, total, acc_all, web_all, dl_all, acc_today, vers, cnt
    per, qs, week, month_, total, acc_all, web_all, dl_all, acc_today, vers, cnt = pg(f)
    return {
        "days": [{"day": d, "users": per.get(d, (0, 0))[0],
                  "opens": per.get(d, (0, 0))[1], "questions": qs.get(d, 0)}
                 for d in days],
        "today": per.get(d0, (0, 0))[0], "week": week, "month": month_,
        "total": total, "accounts": acc_all, "accounts_today": acc_today,
        "versions": _by_version(vers),
        "questions_today_by_net": {k[2:]: v for k, v in cnt.items()
                                   if k.startswith("q:")},
        **subs_report(),
        "downloaders": dl_all, "downloads_today": cnt.get("dl", 0),
        "site_logins": web_all,
        "storage": "postgres",
    }


def report():
    if STATS == "postgres":
        return report_pg()
    days = [day(i) for i in range(30)]
    n = len(days)
    cmds = [["PFCOUNT", "u:d:" + d] for d in days]            # по дням
    cmds += [["GET", "open:d:" + d] for d in days]
    cmds += [["GET", "q:d:" + d] for d in days]
    cmds += [["PFCOUNT"] + ["u:d:" + d for d in days[:7]],    # неделя
             ["PFCOUNT"] + ["u:d:" + d for d in days],        # месяц
             ["PFCOUNT", "u:all"], ["PFCOUNT", "acc:all"],
             ["PFCOUNT", "acc:d:" + days[0]], ["SMEMBERS", "versions"],
             ["HGETALL", "qnet:d:" + days[0]]]
    r = redis(*cmds)
    users, opens, qs = r[:n], r[n:2 * n], r[2 * n:3 * n]
    week, month, total, acc_all, acc_today, vers, qnet = r[3 * n:]
    vers = vers or []
    vcount = (redis(*[["PFCOUNT", "u:v:" + v] for v in vers]) or []
              if vers else [])
    qnet = dict(zip(qnet[::2], qnet[1::2])) if qnet else {}
    return {
        "days": [{"day": d, "users": int(u or 0), "opens": int(o or 0),
                  "questions": int(q or 0)}
                 for d, u, o, q in zip(days, users, opens, qs)],
        "today": int(users[0] or 0), "week": int(week or 0),
        "month": int(month or 0), "total": int(total or 0),
        "accounts": int(acc_all or 0), "accounts_today": int(acc_today or 0),
        "versions": _by_version({"ver": v, "users": int(c or 0)}
                                for v, c in zip(vers, vcount)),
        "questions_today_by_net": {k: int(v) for k, v in qnet.items()},
        **subs_report(),
        **downloads_report(),
    }


def downloads_report():
    d = day()
    r = redis(["PFCOUNT", "dl:all"], ["GET", "dl:d:" + d],
              ["PFCOUNT", "web:all"])
    return {"downloaders": int(r[0] or 0), "downloads_today": int(r[1] or 0),
            "site_logins": int(r[2] or 0)}


# ------------------------------------------------------------- подписка ---
PRICE = int(os.environ.get("PAMYATKA_PRICE", "50") or 50)
DAYS = int(os.environ.get("PAMYATKA_SUB_DAYS", "30") or 30)
# Новые тарифы включать только после согласования условий с платёжным провайдером.
EXTRA_PLANS = os.environ.get("PAMYATKA_EXTRA_PLANS", "0").strip().lower() in ("1", "true", "yes", "on")
PLATEGA_MAX = 10000                    # лимит провайдера на одну транзакцию, ₽
# Нейросети — только по подписке. Выключить: PAMYATKA_PAYWALL=0.
PAYWALL = os.environ.get("PAMYATKA_PAYWALL", "1").strip().lower() not in (
    "0", "off", "no", "false")
FOREVER = 4102444800                   # 2100 год: для списка PAMYATKA_VIP_IDS
UID_RE = re.compile(r"^[0-9]{5,25}$")
TX_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                   r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ORDER_RE = re.compile(r"^[0-9a-f]{24}$")


def subscription_plans():
    """Доступные тарифы — только серверная конфигурация, не параметры цены из URL."""
    plans = {"month": {"id": "month", "label": "%d дней" % DAYS, "rub": PRICE, "days": DAYS}}
    if EXTRA_PLANS and PAY_READY:
        plans["quarter"] = {"id": "quarter", "label": "3 месяца (90 дней)", "rub": 399, "days": 90}
        plans["year"] = {"id": "year", "label": "Год (365 дней)", "rub": 1490, "days": 365}
    return plans


def selected_plan(plan_id):
    return subscription_plans().get(plan_id or "month")


def _pg_until(cur, uid):
    cur.execute("SELECT until FROM pm_subs WHERE uid = %s", (uid,))
    row = cur.fetchone()
    return int(row[0]) if row else 0


def _pg_extend(cur, uid, days):
    """Продлить в той же транзакции: к сроку, если ещё идёт, иначе от сейчас."""
    now = int(time.time())
    if days <= 0:
        cur.execute("DELETE FROM pm_subs WHERE uid = %s", (uid,))
        return 0
    add = days * 86400
    cur.execute(
        "INSERT INTO pm_subs (uid, until, updated) VALUES (%s, %s, %s) "
        "ON CONFLICT (uid) DO UPDATE SET until = CASE WHEN pm_subs.until > %s "
        "THEN pm_subs.until ELSE %s END + %s, updated = %s RETURNING until",
        (uid, now + add, now, now, now, add, now))
    return int(cur.fetchone()[0])


def _pg_merge(cur, src, dst):
    """Перенести оставшееся время подписки src на dst."""
    now = int(time.time())
    cur.execute("DELETE FROM pm_subs WHERE uid = %s RETURNING until", (src,))
    row = cur.fetchone()
    left = int(row[0]) - now if row else 0
    if left > 0:
        cur.execute(
            "INSERT INTO pm_subs (uid, until, updated) VALUES (%s, %s, %s) "
            "ON CONFLICT (uid) DO UPDATE SET until = CASE WHEN pm_subs.until > %s "
            "THEN pm_subs.until ELSE %s END + %s, updated = %s",
            (dst, now + left, now, now, now, left, now))


def _pg_link(cur, tg, dc):
    """Привязать Telegram к Discord; False — этот Telegram уже привязан."""
    if tg in TG_LINKS:
        return False
    cur.execute("INSERT INTO pm_links (tg, dc, at) VALUES (%s, %s, %s) "
                "ON CONFLICT (tg) DO NOTHING", (tg, dc, int(time.time())))
    if cur.rowcount != 1:
        return False
    _pg_merge(cur, tg, dc)
    return True


def tg_main(tg):
    """Аккаунт, в который ведёт вход через Telegram (Discord ID или сам tg)."""
    if tg in TG_LINKS:
        dc = TG_LINKS[tg]
    else:
        def q(cur):
            cur.execute("SELECT dc FROM pm_links WHERE tg = %s", (tg,))
            row = cur.fetchone()
            return row[0] if row else ""
        dc = pg(q)
    if dc:
        pg(_pg_merge, tg, dc)
    return dc or tg


def sub_until(uid):
    """До какого момента у человека подписка (0 — нет)."""
    if not uid:
        return 0
    if uid in VIP:
        return FOREVER
    try:
        if SUBS == "postgres":
            return pg(_pg_until, uid)
        r = redis(["GET", "sub:" + uid])
        return int((r or [0])[0] or 0)
    except Exception:
        return 0


def extend_sub(uid, days):
    """Продлить подписку (выдача автором). days <= 0 — снять."""
    if SUBS == "postgres":
        return pg(_pg_extend, uid, days)
    now = int(time.time())
    cur = sub_until(uid)
    if days <= 0:
        redis(["DEL", "sub:" + uid], ["SREM", "subs", uid])
        return 0
    until = max(now, cur if cur < FOREVER else now) + days * 86400
    redis(["SET", "sub:" + uid, str(until)], ["SADD", "subs", uid])
    return until


def month():
    return time.strftime("%Y-%m", time.gmtime(time.time() + MSK))


def subs_rows():
    """Все подписки: [{uid, until}] — для автора."""
    if SUBS == "postgres":
        def q(cur):
            cur.execute("SELECT uid, until FROM pm_subs")
            return [{"uid": u, "until": int(t)} for u, t in cur.fetchall()]
        return pg(q)
    uids = (redis(["SMEMBERS", "subs"]) or [[]])[0] or []
    untils = redis(*[["GET", "sub:" + u] for u in uids]) if uids else []
    return [{"uid": u, "until": int(t or 0)} for u, t in zip(uids, untils or [])]


def subs_report():
    now = time.time()
    try:
        active = sum(1 for r in subs_rows() if r["until"] > now)
    except Exception:
        active = 0
    out = {"subs_active": active + len(VIP), "revenue_month": 0.0,
           "payments_month": 0, "recent_payments": []}
    if SUBS != "postgres":
        return out
    # начало месяца по Москве
    import calendar
    t = time.gmtime(now + MSK)
    start = calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0)) - MSK

    def q(cur):
        cur.execute("SELECT COALESCE(SUM(rub), 0), COUNT(*) FROM pm_payments "
                    "WHERE status = 'CONFIRMED' AND at >= %s", (start,))
        rev, n = cur.fetchone()
        cur.execute("SELECT uid, rub, at, until, status FROM pm_payments "
                    "ORDER BY at DESC LIMIT 10")
        log = [{"uid": u, "rub": float(r), "at": int(a), "until": int(un or 0),
                "status": s} for u, r, a, un, s in cur.fetchall()]
        return float(rev), int(n), log
    try:
        out["revenue_month"], out["payments_month"], out["recent_payments"] = pg(q)
    except Exception:
        pass
    return out


# --------------------------------------------------------------- Platega ---
# Всё задаётся в переменных Vercel, менять код не нужно:
#   PLATEGA_MERCHANT_ID — MerchantId (X-MerchantId), PLATEGA_SECRET — API-ключ (X-Secret),
#   PLATEGA_API_URL — хост API (европейский: https://api.eu.payplatform.cc).
# После смены переменных — Redeploy. Уведомления: BASE + "/auth?step=platega".
PLATEGA_ID = os.environ.get("PLATEGA_MERCHANT_ID", "").strip()
PLATEGA_SECRET = os.environ.get("PLATEGA_SECRET", "").strip()
PLATEGA_API = (os.environ.get("PLATEGA_API_URL", "").strip()
               or "https://api.payplatform.cc").rstrip("/")
# оплату принимаем, только когда есть и Platega, и где записать подписку
PAY_READY = bool(PLATEGA_ID and PLATEGA_SECRET and SUBS == "postgres")
ORDERS_PER_HOUR = 10                   # защита от накрутки заказов


def platega(method, path, body=None):
    """Запрос к API Platega. Ошибка HTTP — исключение с текстом ответа."""
    req = urllib.request.Request(
        PLATEGA_API + path, method=method,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None,
        headers={"X-MerchantId": PLATEGA_ID, "X-Secret": PLATEGA_SECRET,
                 "Content-Type": "application/json", "Accept": "application/json",
                 "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def new_order(uid, plan_id="month"):
    """Создать заказ с неизменяемой ценой и сроком из серверного тарифа."""
    plan = selected_plan(plan_id)
    if not plan:
        raise ValueError("Этот тариф недоступен. Выберите другой.")
    price, days = plan["rub"], plan["days"]
    if not 1 <= price <= PLATEGA_MAX or not 1 <= days <= 3650:
        raise RuntimeError("Некорректная цена или срок подписки")
    oid = secrets.token_hex(12)
    now = int(time.time())

    def add(cur):
        cur.execute("SELECT COUNT(*) FROM pm_orders WHERE uid = %s AND created > %s",
                    (uid, now - 3600))
        if int(cur.fetchone()[0]) >= ORDERS_PER_HOUR:
            return False
        cur.execute("INSERT INTO pm_orders (id, uid, rub, created, days) "
                    "VALUES (%s, %s, %s, %s, %s)", (oid, uid, price, now, days))
        return True
    if not pg(add):
        raise ValueError("слишком много попыток оплаты — подождите час")
    r = platega("POST", "/v2/transaction/process", {
        "paymentDetails": {"amount": price, "currency": "RUB"},
        "description": "Onyx: подписка Pro (поддержка нейросети), %d дней" % days,
        "return": BASE + "/auth?step=paid&o=" + oid,
        "failedUrl": BASE + "/auth?step=payfail",
        "payload": "pm2:" + uid + ":" + oid,
        "orderId": oid,
        "metadata": {"userId": uid, "userName": "discord:" + uid,
                     # постоянный ID покупателя + почтовый домен (требование Platega)
                     "user_email": uid + "@mail.ru"}})
    tx = str(r.get("transactionId") or r.get("id") or "")
    url = str(r.get("url") or r.get("redirect") or "")
    if not TX_RE.match(tx) or not url.startswith("https://"):
        raise ValueError("Platega ответила без ссылки на оплату")

    def link(cur):
        cur.execute("UPDATE pm_orders SET tx = %s WHERE id = %s AND (tx IS NULL OR tx = %s)", (tx, oid, tx))
        if cur.rowcount != 1:
            raise RuntimeError("Заказ не соответствует транзакции")
    pg(link)
    return url


def settle(tx):
    """Сверить транзакцию с Platega и выдать ровно оплаченный срок один раз."""
    if not TX_RE.match(tx or ""):
        return "bad-id", None, 0
    st = platega("GET", "/transaction/" + tx)
    status = str(st.get("status") or "").upper()

    if status == "CHARGEBACKED":
        def back(cur):
            cur.execute("UPDATE pm_payments SET status = 'CHARGEBACKED' "
                        "WHERE tx = %s AND status = 'CONFIRMED' RETURNING uid, days", (tx,))
            row = cur.fetchone()
            if not row:
                return None
            uid, days = row
            uid = _pg_payment_uid(cur, uid)
            # Старые платежи не содержали срока; для них сохраняем прежнее поведение.
            cur.execute("UPDATE pm_subs SET until = until - %s, updated = %s "
                        "WHERE uid = %s", (int(DAYS if days is None else days) * 86400, int(time.time()), uid))
            return uid
        uid = pg(back)
        return ("chargeback" if uid else "chargeback-noop"), uid, 0

    from decimal import Decimal, InvalidOperation
    det = st.get("paymentDetails") or {}
    try:
        amount = Decimal(str(det.get("amount") or 0))
    except (InvalidOperation, ValueError, TypeError):
        amount = Decimal(0)
    currency = str(det.get("currency") or "").upper()
    payload = str(st.get("payload") or "")
    fresh = re.fullmatch(r"pm2:([0-9]{5,25}):([0-9a-f]{24})", payload)

    def order(cur):
        cur.execute("SELECT uid, rub, days FROM pm_orders WHERE tx = %s", (tx,))
        row = cur.fetchone()
        if row or not fresh:
            return row
        # Callback может прийти до сохранения tx. Связываем только тот заказ,
        # который был создан сервером и указан в ответе API Platega.
        uid, oid = fresh.groups()
        cur.execute("SELECT uid, rub, days, tx FROM pm_orders "
                    "WHERE id = %s AND uid = %s FOR UPDATE", (oid, uid))
        row = cur.fetchone()
        if not row or (row[3] and row[3] != tx):
            return None
        if not row[3]:
            cur.execute("UPDATE pm_orders SET tx = %s WHERE id = %s", (tx, oid))
        return row[:3]

    row = pg(order)
    if row:
        uid, want, days = row[0], Decimal(str(row[1])), int(DAYS if row[2] is None else row[2])
    else:
        # Совместимость с платежами до добавления нескольких тарифов.
        # Новой оплате без сохранённого заказа срок по сумме не угадываем.
        old = re.fullmatch(r"pm1:([0-9]{5,25})", payload)
        if not old:
            return "unknown-order", None, 0
        uid, want, days = old.group(1), Decimal(PRICE), DAYS
    if status != "CONFIRMED":
        return status.lower() or "unknown", uid, 0
    if currency != "RUB" or not amount.is_finite() or amount + Decimal("0.01") < want:
        return "too-little", uid, 0
    if not 1 <= days <= 3650:
        return "bad-duration", uid, 0
    res, until = pg(_pg_credit, tx, uid, amount, days)
    return res, uid, until


def _pg_payment_uid(cur, uid):
    """После привязки Telegram подписка принадлежит основному аккаунту."""
    if uid in TG_LINKS:
        return TG_LINKS[uid]
    cur.execute("SELECT dc FROM pm_links WHERE tg = %s", (uid,))
    row = cur.fetchone()
    return row[0] if row else uid


def _pg_credit(cur, tx, uid, amount, days=None):
    """Засчитать платёж и продлить подписку в одной транзакции."""
    days = DAYS if days is None else int(days)
    if not 1 <= days <= 3650:
        raise ValueError("Некорректный срок подписки")
    uid = _pg_payment_uid(cur, uid)
    cur.execute("INSERT INTO pm_payments (tx, uid, rub, status, at, days) "
                "VALUES (%s, %s, %s, 'CONFIRMED', %s, %s) "
                "ON CONFLICT (tx) DO NOTHING RETURNING tx",
                (tx, uid, amount, int(time.time()), days))
    if not cur.fetchone():
        cur.execute("SELECT status FROM pm_payments WHERE tx = %s", (tx,))
        row = cur.fetchone()
        if row and row[0] == "CONFIRMED":
            return "duplicate", _pg_until(cur, uid)
        return "chargeback-noop", 0
    until = _pg_extend(cur, uid, days)
    cur.execute("UPDATE pm_payments SET until = %s WHERE tx = %s", (until, tx))
    return "ok", until


# ---------------------------------------------------------------- ЮMoney ---
# Запасной способ, пока нет ключей Platega: перевод на кошелёк и
# HTTP-уведомление о зачислении, подписанное sha1 с секретом.
WALLET = os.environ.get("YOOMONEY_WALLET", "").strip()
YM_SECRET = os.environ.get("YOOMONEY_SECRET", "").strip()
YM_READY = bool(WALLET and YM_SECRET and SUBS == "postgres")
PROVIDER = "platega" if PAY_READY else ("yoomoney" if YM_READY else "")


def ym_valid(f):
    """Подпись уведомления ЮMoney: sha1 от полей через & с секретом."""
    raw = "&".join([f.get("notification_type", ""), f.get("operation_id", ""),
                    f.get("amount", ""), f.get("currency", ""),
                    f.get("datetime", ""), f.get("sender", ""),
                    f.get("codepro", ""), YM_SECRET, f.get("label", "")])
    good = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    return hmac.compare_digest(good, (f.get("sha1_hash") or "").lower())


def handle_yoomoney(f):
    """Уведомление ЮMoney: проверяем подпись и сумму, продлеваем один раз."""
    if not YM_READY or not ym_valid(f):
        return "bad-signature"
    if f.get("test_notification") == "true":
        return "test-ok"               # кнопка «Протестировать» в ЮMoney
    if f.get("unaccepted") == "true":
        return "unaccepted"            # деньги ещё не зачислены
    if f.get("currency") != "643":
        return "not-rub"
    m = re.match(r"^pm1:([0-9]{5,25})$", f.get("label") or "")
    if not m:
        return "no-label"
    try:
        paid = float(f.get("withdraw_amount") or 0)
        got = float(f.get("amount") or 0)
    except ValueError:
        return "bad-amount"
    # платящий вносит сумму целиком, а на кошелёк приходит за вычетом
    # комиссии: смотрим, сколько он заплатил, а если этого поля нет —
    # сколько пришло, с поправкой на комиссию
    if not (paid >= PRICE or got >= PRICE * 0.95):
        return "too-little"
    op = f.get("operation_id") or ""
    if not re.match(r"^[0-9A-Za-z_.-]{1,64}$", op):
        return "no-operation"
    res, _ = pg(_pg_credit, "ym:" + op, m.group(1), paid or got)
    return res


PAY_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Onyx — подписка</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;
background:#0b0f17;color:#eef2f8;font:1rem/1.5 "Segoe UI",system-ui,sans-serif}
.c{max-width:28rem;padding:2rem 2.2rem;border-radius:1.2rem;text-align:center;
background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12)}
h1{font-size:1.35rem;margin:0 0 .4rem}p{color:rgba(238,242,248,.7);margin:.3rem 0}
.p{font-size:2.4rem;font-weight:700;margin:.6rem 0}button{font:inherit;border:0;
border-radius:.8rem;padding:.75rem 1.2rem;margin:.35rem;cursor:pointer;
color:#fff;background:linear-gradient(135deg,#5b9dff,#7b6bff)}
button.w{background:rgba(255,255,255,.12)}small{color:rgba(238,242,248,.45)}
a{color:#8fb8ff}
*{box-sizing:border-box}body{min-height:100vh;min-height:100dvh;height:auto;padding:clamp(.75rem,4vw,1.5rem);overflow-wrap:break-word}
.c{width:100%;max-width:32.4rem;padding:clamp(1rem,5vw,2rem) clamp(1rem,5vw,2.2rem);overflow-wrap:anywhere}
a.b,button{max-width:100%;min-height:44px;white-space:normal}
</style>
<div class="c"><h1>Подписка Pro</h1>
<p>Поддержка нейросети в помощнике Onyx на {days} дней.</p>
<div class="p">{price} ₽</div>
<button onclick="document.getElementById('soon').hidden=false">Оплатить через Platega</button>
<p id="soon" hidden>Оплата через Platega скоро будет доступна. Попробуйте позже —
мы откроем приём платежей после подключения кассы.</p>
<p><small>ID аккаунта: {uid}. Вопросы: <a href="https://t.me/maanager_onyx">@maanager_onyx</a>,
<a href="mailto:vadim.v.r@icloud.com">vadim.v.r@icloud.com</a>.</small></p>
<p><small>Оплачивая, вы принимаете <a href="/terms.html">Пользовательское соглашение</a>
и <a href="/privacy.html">Политику конфиденциальности</a>.</small></p></div></html>"""


def _date(ts):
    return time.strftime("%d.%m.%Y", time.gmtime(ts + MSK))


# -------------------------------------------------------- ключи активации ---
KEY_ABC = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # без 0/O, 1/I — не перепутать
KEY_RE = re.compile(r"^PM-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
KEY_FAILS_PER_DAY = 10


class KeyFail(Exception):
    """Ключ не подошёл: сообщение — для человека."""


def new_key():
    raw = "".join(secrets.choice(KEY_ABC) for _ in range(12))
    return "PM-%s-%s-%s" % (raw[:4], raw[4:8], raw[8:])


def norm_key(code):
    """«pm abcd efgh jkmn», «ABCDEFGHJKMN» — всё сводим к PM-XXXX-XXXX-XXXX."""
    s = re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()
    if s.startswith("PM") and len(s) == 14:
        s = s[2:]
    if len(s) != 12:
        return ""
    k = "PM-%s-%s-%s" % (s[:4], s[4:8], s[8:])
    return k if KEY_RE.match(k) else ""


def make_keys(days, uses, count, note, by):
    now = int(time.time())
    codes = [new_key() for _ in range(count)]

    def f(cur):
        for c in codes:
            cur.execute("INSERT INTO pm_keys (code, days, max_uses, uses, note, created, created_by, revoked) "
                        "VALUES (%s, %s, %s, 0, %s, %s, %s, 0)", (c, days, uses, note, now, by))
    pg(f)
    return codes


def list_keys():
    def f(cur):
        cur.execute("SELECT code, days, max_uses, uses, note, created, revoked FROM pm_keys "
                    "ORDER BY created DESC LIMIT 300")
        return [{"code": c, "days": int(d), "max_uses": int(m), "uses": int(u), "note": n,
                 "created": int(t), "revoked": bool(r)} for c, d, m, u, n, t, r in cur.fetchall()]
    return pg(f)


def revoke_key(code):
    def f(cur):
        cur.execute("UPDATE pm_keys SET revoked = 1 WHERE code = %s RETURNING code", (code,))
        return bool(cur.fetchone())
    return pg(f)


def redeem_key(uid, raw_code):
    """Активировать ключ: продлевает подписку. Возвращает (дней, срок)."""
    d = day()

    def fails(cur):
        cur.execute("SELECT n FROM pm_count WHERE day = %s AND name = %s", (d, "kf:" + uid))
        r = cur.fetchone()
        return int(r[0]) if r else 0
    if pg(fails) >= KEY_FAILS_PER_DAY:
        raise KeyFail("Слишком много неверных ключей сегодня — попробуйте завтра.")
    code = norm_key(raw_code)

    def f(cur):
        if not code:
            raise KeyFail("Это не похоже на ключ: он выглядит как PM-XXXX-XXXX-XXXX.")
        cur.execute("SELECT days, max_uses, uses, revoked FROM pm_keys WHERE code = %s", (code,))
        row = cur.fetchone()
        if not row:
            raise KeyFail("Такого ключа нет — проверьте, что ввели без ошибок.")
        days, max_uses, uses, revoked = (int(x) for x in row)
        if revoked:
            raise KeyFail("Этот ключ отозван.")
        if uses >= max_uses:
            raise KeyFail("У этого ключа закончились активации.")
        now = int(time.time())
        cur.execute("INSERT INTO pm_key_uses (code, uid, at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (code, uid) DO NOTHING RETURNING code", (code, uid, now))
        if not cur.fetchone():
            raise KeyFail("Вы уже активировали этот ключ.")
        cur.execute("UPDATE pm_keys SET uses = uses + 1 WHERE code = %s AND uses < max_uses "
                    "AND revoked = 0 RETURNING uses", (code,))
        if not cur.fetchone():
            raise KeyFail("У этого ключа закончились активации.")
        until = _pg_extend(cur, uid, days)
        cur.execute("UPDATE pm_key_uses SET until = %s WHERE code = %s AND uid = %s", (until, code, uid))
        return days, until
    try:
        return pg(f)
    except KeyFail:
        # неудачу считаем отдельно: транзакция ключа откатилась целиком
        def bump(cur):
            _pg_count(cur, d, "kf:" + uid)
        try:
            pg(bump)
        except Exception:
            pass
        raise


def log_payment(kind, result, op="", label="", amount=""):
    """Уведомление об оплате — в журнал. Сам журнал не должен ничего ломать."""
    if SUBS != "postgres":
        return

    def f(cur):
        cur.execute("INSERT INTO pm_paylog (at, kind, result, op, label, amount) VALUES (%s, %s, %s, %s, %s, %s)",
                    (int(time.time() * 1000), kind, str(result)[:60], str(op or "")[:80],
                     str(label or "")[:80], str(amount or "")[:30]))
        cur.execute("DELETE FROM pm_paylog WHERE at < %s", (int((time.time() - 180 * 86400) * 1000),))
    try:
        pg(f)
    except Exception as e:
        print("журнал оплат:", type(e).__name__)


def paylog(limit=40):
    def f(cur):
        cur.execute("SELECT at, kind, result, op, label, amount FROM pm_paylog ORDER BY at DESC LIMIT %s", (limit,))
        return [{"at": int(a) // 1000, "kind": k, "result": r, "op": o, "label": l, "amount": m}
                for a, k, r, o, l, m in cur.fetchall()]
    return pg(f)


# ------------------------------------------------------------- подпись ---
def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _key():
    # ключ подписи выводится из секрета приложения: ещё одну переменную
    # заводить не нужно, а без секрета пропуск не подделать
    return hmac.new((CLIENT_SECRET or TG_TOKEN).encode("utf-8"),
                    b"pamyatka-session-v1", hashlib.sha256).digest()


def sign(payload):
    body = _b64(json.dumps(payload, ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8"))
    mac = _b64(hmac.new(_key(), body.encode("ascii"),
                        hashlib.sha256).digest())
    return body + "." + mac


def verify(token):
    """Содержимое пропуска, если подпись верна и срок не вышел."""
    if not (CLIENT_SECRET or TG_TOKEN) or not isinstance(token, str) or \
            token.count(".") != 1 or len(token) > 4096:
        return None
    try:
        body, mac = token.split(".")
        good = _b64(hmac.new(_key(), body.encode("ascii"),
                             hashlib.sha256).digest())
        if not hmac.compare_digest(good.encode("ascii"),
                                   mac.encode("ascii")):
            return None
        data = json.loads(_unb64(body).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < time.time():
        return None
    return data


# ------------------------------------------------------------- Discord ---
def _discord(url, form=None, bearer=None):
    hdr = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode("ascii")
        hdr["Content-Type"] = "application/x-www-form-urlencoded"
    if bearer:
        hdr["Authorization"] = "Bearer " + bearer
    req = urllib.request.Request(url, data=data, headers=hdr,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def profile_from_code(code):
    tok = _discord("https://discord.com/api/oauth2/token", form={
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT})
    me = _discord("https://discord.com/api/users/@me",
                  bearer=tok["access_token"])
    uid = str(me.get("id") or "")
    now = int(time.time())
    return {"uid": uid,
            "name": me.get("global_name") or me.get("username") or "",
            "login": me.get("username") or "",
            "avatar": me.get("avatar") or "",
            "plan": "vip" if uid in VIP else "free",
            "iat": now, "exp": now + TTL}


# ------------------------------------------------------------ Telegram ---
# Вход через бота: сайт или программа получают ссылку t.me/бот?start=<метка>,
# человек жмёт в боте «Войти в Onyx», страница входа это замечает и выдаёт
# пропуск. Бот настраивается сам (вебхук, команды, описание) при первом входе.
TG_READY = bool(TG_TOKEN and SUBS == "postgres")
TG_N_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_tg_bot = {"user": ""}
TG_COOKIE = "pm_tgn"


def _tg(method, body=None):
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/%s" % (TG_TOKEN, method),
        data=json.dumps(body or {}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8"))
    if not d.get("ok"):
        raise ValueError(str(d.get("description"))[:200])
    return d.get("result")


def _tg_secret():
    return hmac.new(TG_TOKEN.encode("utf-8"), b"pamyatka-tg-webhook",
                    hashlib.sha256).hexdigest()[:48]


def tg_setup():
    """Имя бота; при первом вызове на экземпляре — вебхук, команды, описание."""
    if _tg_bot["user"]:
        return _tg_bot["user"]
    user = _tg("getMe")["username"]
    _tg("setWebhook", {"url": BASE + "/auth?step=tg", "secret_token": _tg_secret(),
                       "allowed_updates": ["message", "callback_query"]})
    for m, b in (("setMyCommands", {"commands": [
                     {"command": "start", "description": "Ссылки: скачать, документы, поддержка"}]}),
                 ("setMyShortDescription", {"short_description":
                     "Вход в Onyx — помощник по законам RMRP и Majestic RP"}),
                 ("setMyDescription", {"description":
                     "Бот входа в Onyx: подтверждает вход на сайте и в программе. "
                     "Сайт: " + BASE + "  Поддержка: @maanager_onyx"})):
        try:
            _tg(m, b)
        except Exception as e:                 # оформление — не повод ломать вход
            print("Telegram:", m, type(e).__name__, e)
    _tg_bot["user"] = user
    return user


def tg_new(st):
    n, now = secrets.token_urlsafe(18), int(time.time())

    def add(cur):
        cur.execute("DELETE FROM pm_tg WHERE created < %s", (now - STATE_TTL,))
        cur.execute("INSERT INTO pm_tg (n, created, state) VALUES (%s, %s, %s)",
                    (n, now, json.dumps(st)))
    pg(add)
    return n


def _tg_row(n, cond):
    if not TG_N_RE.match(n or ""):
        return None

    def get(cur):
        cur.execute("SELECT uid FROM pm_tg WHERE n = %s AND created > %s",
                    (n, int(time.time()) - STATE_TTL))
        r = cur.fetchone()
        return r if r and cond(r[0]) else None
    return pg(get)


def tg_peek(n):
    return bool(_tg_row(n, lambda uid: uid))


def tg_take(n):
    """Подтверждённый вход: (state, профиль); метка сгорает."""
    if not TG_N_RE.match(n or ""):
        return None

    def take(cur):
        cur.execute("DELETE FROM pm_tg WHERE n = %s AND uid IS NOT NULL AND created > %s "
                    "RETURNING state, uid, name, login",
                    (n, int(time.time()) - STATE_TTL))
        return cur.fetchone()
    r = pg(take)
    if not r:
        return None
    now = int(time.time())
    uid = tg_main(r[1])
    print("tg login: telegram id %s (@%s) -> uid %s" % (r[1], r[3] or "-", uid))
    return json.loads(r[0]), {"uid": uid, "name": r[2] or r[3] or "", "login": r[3] or "",
                              "avatar": "", "plan": "vip" if uid in VIP else "free",
                              "via": "tg", "tg": r[1], "iat": now, "exp": now + TTL}


def tg_update(u):
    cq = u.get("callback_query")
    if cq:
        n, fr = str(cq.get("data") or "")[3:], cq.get("from") or {}
        ok = False
        if str(cq.get("data") or "").startswith("ok:") and TG_N_RE.match(n) and fr.get("id"):
            name = " ".join(x for x in (fr.get("first_name"), fr.get("last_name")) if x)

            def confirm(cur):
                cur.execute("UPDATE pm_tg SET uid = %s, name = %s, login = %s WHERE n = %s "
                            "AND uid IS NULL AND created > %s",
                            (str(fr["id"]), name[:64], str(fr.get("username") or "")[:64],
                             n, int(time.time()) - STATE_TTL))
                return cur.rowcount == 1
            ok = pg(confirm)
        _tg("answerCallbackQuery", {"callback_query_id": cq["id"],
                                    "text": "Готово" if ok else "Ссылка устарела"})
        msg = cq.get("message") or {}
        if msg.get("message_id"):
            _tg("editMessageText", {
                "chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                "text": "Вход выполнен — вернитесь в браузер или в Onyx." if ok
                        else "Ссылка устарела — нажмите «Войти» на сайте или в программе ещё раз."})
        return
    m = u.get("message") or {}
    chat = m.get("chat") or {}
    if chat.get("type") != "private":
        return
    parts = str(m.get("text") or "").split()
    if len(parts) > 1 and parts[0] == "/start":
        n = parts[1]
        if _tg_row(n, lambda uid: not uid):
            return _tg("sendMessage", {
                "chat_id": chat["id"],
                "text": "Вход в Onyx\n\nНажмите кнопку, чтобы войти на сайте или в программе.\n"
                        "Если вы сами не нажимали «Войти» — ничего не нажимайте: "
                        "кто-то пытается войти под вашим аккаунтом.",
                "reply_markup": {"inline_keyboard": [[{"text": "Войти в Onyx",
                                                       "callback_data": "ok:" + n}]]}})
        return _tg("sendMessage", {"chat_id": chat["id"], "text":
                   "Ссылка устарела — нажмите «Войти» на сайте или в программе ещё раз."})
    _tg("sendMessage", {
        "chat_id": chat["id"],
        "text": "Onyx — помощник по законам и правилам RMRP и Majestic RP.\n"
                "Подписка Pro — поддержка нейросети, 150 ₽ за 30 дней.\n\n"
                "Ваш Telegram ID: %s" % ((m.get("from") or {}).get("id") or chat["id"]),
        "reply_markup": {"inline_keyboard": [
            [{"text": "Скачать Onyx", "url": BASE + "/auth?step=download"}],
            [{"text": "Сайт", "url": BASE + "/"},
             {"text": "Поддержка", "url": "https://t.me/maanager_onyx"}],
            [{"text": "Соглашение", "url": BASE + "/terms.html"},
             {"text": "Политика", "url": BASE + "/privacy.html"}]]}})


_STYLE = """<style>body{margin:0;min-height:100vh;display:grid;place-items:center;
background:#0b0f17;color:#eef2f8;font:1rem/1.5 "Segoe UI",system-ui,sans-serif}
.c{max-width:28rem;padding:2rem 2.2rem;border-radius:1.2rem;text-align:center;
background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12)}
h1{font-size:1.3rem;margin:0 0 .5rem}p{color:rgba(238,242,248,.7);margin:.4rem 0}
a.b{display:block;margin:.6rem 0;padding:.75rem 1.2rem;border-radius:.8rem;color:#fff;
text-decoration:none;background:linear-gradient(135deg,#5b9dff,#7b6bff)}
a.w{background:rgba(255,255,255,.12)}small{color:rgba(238,242,248,.45)}
*{box-sizing:border-box}body{min-height:100vh;min-height:100dvh;height:auto;padding:clamp(.75rem,4vw,1.5rem);overflow-wrap:break-word}
.c{width:100%;max-width:32.4rem;padding:clamp(1rem,5vw,2rem) clamp(1rem,5vw,2.2rem);overflow-wrap:anywhere}
a.b,button{max-width:100%;min-height:44px;white-space:normal}
</style>"""

CHOOSE_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Onyx — вход</title>""" + _STYLE + """
<div class="c"><h1>Вход в Onyx</h1>
<a class="b" href="/auth?step=tg_start&{qs}">Войти через Telegram</a>
<a class="b w" href="/auth?step=dc&{qs}">Войти через Discord</a>
<p><small>Если Discord не открывается — входите через Telegram.</small></p></div></html>"""

TG_PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Onyx — вход через Telegram</title>""" + _STYLE + """
<div class="c"><h1>Вход через Telegram</h1>
<p>Откройте бота, нажмите «Старт», затем «Войти в Onyx».</p>
<a class="b" href="{link}" target="_blank" rel="noopener">Открыть Telegram</a>
<p id="st"><small>Ждём подтверждения в Telegram…</small></p></div>
<script>(function(){var t0=Date.now();(function poll(){
if(Date.now()-t0>600000){document.getElementById("st").textContent="Время вышло — начните вход заново.";return;}
fetch("/auth?step=tg_poll&n={n}",{cache:"no-store"}).then(function(r){return r.json();})
.then(function(d){if(d.ok)location.href="/auth?step=tg_done&n={n}";else setTimeout(poll,2000);})
.catch(function(){setTimeout(poll,4000);});})();})();</script></html>"""


# ---------------------------------------------------------------- страница ---
PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Onyx — вход</title>
<style>body{margin:0;height:100vh;display:grid;place-items:center;
background:#0b0f17;color:#eef2f8;font:1rem/1.5 "Segoe UI",system-ui,sans-serif}
.c{max-width:30rem;padding:2rem 2.2rem;border-radius:1.2rem;text-align:center;
background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12)}
h1{font-size:1.3rem;margin:0 0 .5rem}p{color:rgba(238,242,248,.7);margin:0}
*{box-sizing:border-box}body{min-height:100vh;min-height:100dvh;height:auto;padding:clamp(.75rem,4vw,1.5rem);overflow-wrap:break-word}
.c{width:100%;max-width:32.4rem;padding:clamp(1rem,5vw,2rem) clamp(1rem,5vw,2.2rem);overflow-wrap:anywhere}
a.b,button{max-width:100%;min-height:44px;white-space:normal}
</style>
<div class="c"><h1>{title}</h1><p>{text}</p></div></html>"""


def _plan_page(uid):
    """Выбор срока в браузере (в том числе из старого клиента Onyx)."""
    import html
    links = []
    for plan in subscription_plans().values():
        qs = urllib.parse.urlencode({"step": "pay", "uid": uid, "plan": plan["id"]})
        links.append('<a class="b" href="/auth?%s">%s — %d ₽</a>' % (
            html.escape(qs, quote=True), html.escape(plan["label"]), plan["rub"]))
    return ('<!doctype html><html lang="ru"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Onyx — выбор подписки</title>' + _STYLE +
            '<style>*{box-sizing:border-box}body{padding:1rem;min-height:100vh;min-height:100dvh}'
            '.c{max-width:100%;width:min(100%,32rem);padding:clamp(1rem,5vw,2rem);overflow-wrap:anywhere}'
            'a.b{min-height:44px}</style>'
            '<div class="c"><h1>Выберите срок Pro</h1>'
            '<p>Поддержка нейросети Onyx. Разовая оплата, без автопродления.</p>' +
            "".join(links) +
            '<p><small>Оплачивая, вы принимаете <a href="/terms.html">Пользовательское соглашение</a>'
            ' и <a href="/privacy.html">Политику конфиденциальности</a>.</small></p></div></html>')


def _web_return(st):
    if st.get("next") not in ("download", "buy"):
        return BASE + "/?login=ok"
    qs = {"step": st["next"]}
    if st["next"] == "buy" and st.get("plan"):
        qs["plan"] = st["plan"]
    return BASE + "/auth?" + urllib.parse.urlencode(qs)


def _page(title, text):
    esc = lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;")
                     .replace(">", "&gt;"))
    return PAGE.replace("{title}", esc(title)).replace("{text}", esc(text))


def _cookie_token(headers, name=COOKIE):
    for part in (headers.get("Cookie") or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


def _who(headers):
    """Кто пришёл: пропуск программы (Bearer) или куки сайта."""
    auth = headers.get("Authorization", "")
    tok = auth[7:] if auth.startswith("Bearer ") else _cookie_token(headers)
    return verify(tok), tok


def _port(v):
    try:
        p = int(v)
    except (TypeError, ValueError):
        return None
    return p if 1024 <= p <= 65535 else None


def _loopback(port, **q):
    # адрес возврата задан жёстко: только своя машина, только http
    return "http://127.0.0.1:%d/done?%s" % (port, urllib.parse.urlencode(q))


ID_RE = re.compile(r"^[0-9a-f]{16,40}$")
VER_RE = re.compile(r"^[0-9]{1,3}([.][0-9]{1,3}){0,2}$")


UPD_URL = os.environ.get(
    "PAMYATKA_UPDATE_URL",
    "https://raw.githubusercontent.com/vadimran1/RMRP/main").rstrip("/")
_upd_cache = {"t": 0, "data": None}


def _latest_tag():
    """Последняя метка выпуска (d57…) — через API GitHub: ветка main на
    raw.githubusercontent.com отдаёт старое ещё минут пять после выкладки."""
    m = re.match(r"https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/", UPD_URL + "/")
    if not m:
        return None
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/%s/git/matching-refs/tags/d" % m.groups(),
        headers={"User-Agent": "Pamyatka", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        refs = json.loads(r.read().decode("utf-8"))
    nums = [int(x["ref"].rsplit("/d", 1)[1]) for x in refs
            if re.search(r"/d\d+$", x.get("ref", ""))]
    return "d%d" % max(nums) if nums else None


def update_manifest():
    """manifest.json последнего выпуска, минуту держим в памяти экземпляра."""
    now = time.time()
    if _upd_cache["data"] is None or now - _upd_cache["t"] > 60:
        src = UPD_URL
        try:
            tag = _latest_tag()
            if tag:
                src = UPD_URL.rsplit("/", 1)[0] + "/" + tag
        except Exception:
            pass                            # лимит API — берём с ветки, как раньше
        req = urllib.request.Request(src + "/manifest.json",
                                     headers={"User-Agent": "Pamyatka"})
        with urllib.request.urlopen(req, timeout=10) as r:
            _upd_cache["data"] = json.loads(r.read(1 << 20).decode("utf-8"))
        _upd_cache["t"] = now
    return _upd_cache["data"]


class handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8",
              extra=None):
        raw = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False) if ctype.startswith(
                "application/json") else body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _html(self, code, title, text):
        self._send(code, _page(title, text), "text/html; charset=utf-8")

    def _go(self, url):
        self._send(302, b"", "text/plain", {"Location": url})

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        step = (q.get("step") or [""])[0]
        if CLOSED:
            # отметки старых версий и уведомления об оплате просто принимаем:
            # хранилища больше нет, а повторять запрос им незачем
            return self._send(200, {"ok": False, "closed": True})
        if step == "tg":
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
            body = self.rfile.read(n)
            got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if not (TG_READY and hmac.compare_digest(got, _tg_secret())):
                return self._send(403, {"error": "forbidden"})
            try:
                tg_update(json.loads(body.decode("utf-8") or "{}"))
            except Exception as e:
                print("Telegram: ошибка", type(e).__name__, e)
            return self._send(200, {"ok": True})   # иначе Telegram шлёт повторы
        if step == "yoomoney":
            n = min(int(self.headers.get("Content-Length") or 0), 8192)
            form = {k: v[0] for k, v in urllib.parse.parse_qs(
                self.rfile.read(n).decode("utf-8", "replace"),
                keep_blank_values=True).items()}
            try:
                res = handle_yoomoney(form)
            except Exception as e:
                print("ЮMoney: ошибка", type(e).__name__, e)
                # не 200 — ЮMoney пришлёт уведомление ещё раз
                return self._send(500, {"error": type(e).__name__})
            print("ЮMoney:", res, form.get("operation_id"), form.get("label"))
            log_payment("yoomoney", res, form.get("operation_id"), form.get("label"),
                        form.get("withdraw_amount") or form.get("amount"))
            # на отказ — тоже 200: иначе ЮMoney будет слать повторы без конца
            return self._send(200, {"result": res})
        if step == "platega":
            # Platega подписывает уведомление нашими же MerchantId и ключом
            mid = self.headers.get("X-MerchantId", "")
            sec = self.headers.get("X-Secret", "")
            if not (PAY_READY and hmac.compare_digest(mid, PLATEGA_ID)
                    and hmac.compare_digest(sec, PLATEGA_SECRET)):
                return self._send(403, {"error": "не Platega"})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 8192)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                tx = str(body.get("id") or "")
            except Exception:
                return self._send(400, {"error": "не JSON"})
            try:
                res, uid, _ = settle(tx)     # статус и сумму — у Platega
            except Exception as e:
                print("Platega: ошибка", tx, type(e).__name__, e)
                # не 200 — пусть Platega повторит уведомление позже
                return self._send(500, {"error": type(e).__name__})
            print("Platega:", res, tx, uid)
            log_payment("platega", res, tx, uid or "")
            return self._send(200, {"result": res})
        if step in ("redeem", "keygen", "keyrevoke"):
            who, _ = _who(self.headers)
            if not who:
                return self._send(401, {"error": "Войдите через Discord."})
            if SUBS != "postgres":
                return self._send(503, {"error": "Ключи работают только с базой Postgres."})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 4096)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except Exception:
                return self._send(400, {"error": "не JSON"})
            uid = str(who.get("uid") or "")
            if step == "redeem":
                try:
                    days, until = redeem_key(uid, body.get("code"))
                except KeyFail as e:
                    return self._send(400, {"error": str(e)})
                return self._send(200, {"ok": True, "days": days, "until": until})
            if uid not in ADMINS:
                return self._send(403, {"error": "только для автора"})
            if step == "keyrevoke":
                code = norm_key(body.get("code"))
                return self._send(200 if code and revoke_key(code) else 404,
                                  {"ok": bool(code)})
            try:
                days, uses = int(body.get("days")), int(body.get("uses"))
                count = int(body.get("count") or 1)
            except (TypeError, ValueError):
                return self._send(400, {"error": "нужны days, uses и count — числа"})
            if not (1 <= days <= 3650 and 1 <= uses <= 100000 and 1 <= count <= 50):
                return self._send(400, {"error": "дни 1–3650, активаций 1–100000, ключей за раз 1–50"})
            note = str(body.get("note") or "")[:80]
            return self._send(200, {"keys": make_keys(days, uses, count, note, uid),
                                    "days": days, "uses": uses})
        if step == "grant":
            who, _ = _who(self.headers)
            if not who or who.get("uid") not in ADMINS:
                return self._send(403, {"error": "только для автора"})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 2048)
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                uid, days = str(body.get("uid") or ""), int(body.get("days"))
            except Exception:
                return self._send(400, {"error": "нужны uid и days"})
            if not re.match(r"^[0-9]{5,25}$", uid) or not -1 <= days <= 3650:
                return self._send(400, {"error": "не тот uid или срок"})
            if not SUBS:
                return self._send(503, {"error": "хранилище не подключено"})
            return self._send(200, {"uid": uid,
                                    "until": extend_sub(uid, days)})
        if step != "ping":
            return self._send(404, {"error": "нет такого адреса"})
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return self._send(400, {"error": "не JSON"})
        iid = str(body.get("id") or "").lower()
        ver = str(body.get("ver") or "")
        # берём только то, что похоже на номер установки и версию, —
        # чтобы в счётчики нельзя было накидать мусора
        if not ID_RE.match(iid) or not VER_RE.match(ver):
            return self._send(400, {"error": "не тот формат"})
        who = verify(str(body.get("token") or ""))
        try:
            stored = record_ping(iid, ver, who and who.get("uid"))
        except Exception as e:
            return self._send(200, {"ok": True, "stored": False,
                                    "why": type(e).__name__})
        return self._send(200, {"ok": True, "stored": stored is not None})

    def _tg_begin(self, st):
        try:
            bot = tg_setup()
            n = tg_new(st)
        except Exception as e:
            print("Telegram: вход не начат", type(e).__name__, e)
            return self._html(502, "Telegram не ответил",
                              "Попробуйте через минуту.")
        page = TG_PAGE
        for k, v in (("{link}", "https://t.me/%s?start=%s" % (bot, n)),
                     ("{n}", n)):
            page = page.replace(k, v)
        # метку принимаем только в том браузере, где начали вход
        return self._send(200, page, "text/html; charset=utf-8", {
            "Set-Cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; "
                          "SameSite=Lax" % (TG_COOKIE, n, STATE_TTL)})

    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        g = lambda k: (q.get(k) or [""])[0]
        step = g("step")
        dc_ready = bool(CLIENT_ID and CLIENT_SECRET)
        ready = dc_ready or TG_READY

        if CLOSED:
            if step == "status":
                return self._send(200, {"configured": False, "stats": False,
                                        "pay": False, "price": 0, "days": 0,
                                        "paywall": False, "closed": True})
            if step == "me":
                return self._send(410, {"error": CLOSED_TEXT, "closed": True})
            if step == "logout":
                return self._send(302, b"", "text/plain", {
                    "Location": BASE + "/",
                    "Set-Cookie": COOKIE + "=; Path=/; Max-Age=0; HttpOnly; "
                                           "Secure; SameSite=Lax"})
            if step not in ("stats", "subs", "sub", "upd", "file"):
                return self._html(410, CLOSED_TITLE, CLOSED_TEXT)

        if step == "file":
            # файл обновления (кусок программы, законка) — для тех, у кого
            # GitHub закрыт. Только то, что перечислено в манифесте. Отдаём
            # сжатым (gzip): Яндекс пропускает ответ до 3,5 МБ уже в base64,
            # а законы в json сжимаются в 5–6 раз
            name = g("name")
            try:
                man = update_manifest()
            except Exception as e:
                return self._send(502, {"error": "манифест: %s" % type(e).__name__})
            known = {f.get("name") for f in man.get("files", []) + man.get("dbs", [])}
            known |= {p.get("name") for p in (man.get("app") or {}).get("parts", [])}
            if name not in known or not re.match(r"^[A-Za-z0-9._/-]{1,80}$", name or ""):
                return self._send(404, {"error": "нет такого файла"})
            try:
                # по метке выпуска (d57…): ветка main у GitHub минут пять
                # отдаёт старые файлы, а метка всегда ровно та, что в манифесте
                src = UPD_URL
                if man.get("tag") and UPD_URL.startswith("https://raw.githubusercontent.com/"):
                    src = UPD_URL.rsplit("/", 1)[0] + "/" + man["tag"]
                req = urllib.request.Request(src + "/" + name,
                                             headers={"User-Agent": "Pamyatka"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    blob = r.read(40 << 20)
            except Exception as e:
                return self._send(502, {"error": "GitHub: %s" % type(e).__name__})
            import gzip
            gz = gzip.compress(blob, 6)
            if len(gz) > 2_600_000:
                return self._send(413, {"error": "файл слишком большой даже сжатым"})
            return self._send(200, gz, "application/gzip")

        if step == "upd":
            # список обновлений для программы: у кого GitHub не открывается,
            # получают его отсюда — через те же ретрансляторы, что и вход
            try:
                return self._send(200, update_manifest())
            except Exception as e:
                return self._send(502, {"error": "манифест не получен: %s"
                                        % type(e).__name__})

        if step == "status":
            out = {"configured": ready, "stats": bool(STATS),
                   "pay": True, "price": PRICE, "days": DAYS,
                   "paywall": PAYWALL, "subs": SUBS or False,
                   "provider": PROVIDER or False, "keys": SUBS == "postgres",
                   "plans": list(subscription_plans().values())}
            if not out["stats"]:
                out["storage_vars"] = storage_names()
            return self._send(200, out)

        if step == "stats":
            auth = self.headers.get("Authorization", "")
            who = verify(auth[7:] if auth.startswith("Bearer ") else "")
            if not who:
                return self._send(401, {"error": "Войдите через Discord."})
            if who.get("uid") not in ADMINS:
                return self._send(403, {"error": "Статистику видит только "
                                        "автор. Ваш Discord ID: %s"
                                        % who.get("uid"),
                                        "uid": who.get("uid")})
            if not STATS:
                seen = storage_names()
                why = ("Хранилище не подключено: Vercel → Storage → Neon "
                       "(Postgres), затем Redeploy." if not seen else
                       "Хранилище видно, но без REST-доступа. Найдены "
                       "переменные: %s. Нужна пара …KV_REST_API_URL и "
                       "…KV_REST_API_TOKEN (есть у Upstash for Redis)."
                       % ", ".join(seen))
                return self._send(503, {"error": why, "storage_vars": seen})
            try:
                return self._send(200, report())
            except Exception as e:
                return self._send(502, {"error": "Хранилище не ответило: %s"
                                        % type(e).__name__})

        if step == "me":
            data, _ = _who(self.headers)
            if not data:
                return self._send(401, {"error": "пропуск недействителен"})
            # пропуск продлевается, пока Памяткой пользуются: заново входить
            # через Discord (а он в РФ без VPN не открывается) не нужно
            fresh = None
            if data.get("exp", 0) - time.time() < TTL - 30 * 86400:
                now = int(time.time())
                fresh = sign({k: data.get(k) for k in
                              ("uid", "name", "login", "avatar", "plan", "via", "tg")}
                             | {"iat": now, "exp": now + TTL})
            # план пересчитываем при каждой проверке: оплатил — подписка
            # появилась без нового входа, кончилась — пропала
            until = sub_until(data.get("uid"))
            data["sub_until"] = until
            data["plan"] = "vip" if until > time.time() else "free"
            data["price"], data["paywall"] = PRICE, PAYWALL
            if data.get("via") != "tg":
                data["can_link"] = "telegram" if TG_READY else ""
            else:
                data["can_link"] = ("discord" if data["uid"] == data.get("tg")
                                    and CLIENT_ID and CLIENT_SECRET else "")
            if fresh:
                data["token"] = fresh
            return self._send(200, data)

        if step in ("keys", "paylog"):
            who, _ = _who(self.headers)
            if not who or who.get("uid") not in ADMINS:
                return self._send(403, {"error": "только для автора"})
            if SUBS != "postgres":
                return self._send(503, {"error": "нужна база Postgres"})
            if step == "keys":
                return self._send(200, {"keys": list_keys()})
            return self._send(200, {"log": paylog(), "yoomoney": YM_READY,
                                    "platega": PAY_READY,
                                    "notify_url": BASE + "/auth?step=" + (PROVIDER or "yoomoney")})

        if step in ("subs", "sub"):
            who, _ = _who(self.headers)
            if not who or who.get("uid") not in ADMINS:
                return self._send(403, {"error": "только для автора"})
            if not SUBS:
                return self._send(503, {"error": "хранилище не подключено"})
            if step == "sub":
                uid = g("uid")
                if not re.match(r"^[0-9]{5,25}$", uid):
                    return self._send(400, {"error": "нужен Discord ID"})
                return self._send(200, {"uid": uid, "until": sub_until(uid),
                                        "vip": uid in VIP})
            rows = subs_rows()
            now = time.time()
            return self._send(200, {
                "active": sorted([r for r in rows if r["until"] > now],
                                 key=lambda r: r["until"]),
                "expired": len([r for r in rows if 0 < r["until"] <= now]),
                "vip": sorted(VIP)})

        if step == "buy":
            plan = g("plan")
            if plan and not selected_plan(plan):
                return self._html(400, "Тариф недоступен", "Выберите другой срок.")
            who, _ = _who(self.headers)
            qs = {"step": "pay", "uid": who["uid"]} if who else {
                "step": "start", "web": 1, "next": "buy"}
            if plan:
                qs["plan"] = plan
            return self._go(BASE + "/auth?" + urllib.parse.urlencode(qs))

        if step == "download":
            # скачать можно без входа; вошедших отмечаем в статистике
            who, _ = _who(self.headers)
            if who:
                note_account(who["uid"], dl=True)   # ошибки внутри глотаются
            return self._go(DOWNLOAD_URL)

        if step == "logout":
            return self._send(302, b"", "text/plain", {
                "Location": BASE + "/",
                "Set-Cookie": COOKIE + "=; Path=/; Max-Age=0; HttpOnly; "
                                       "Secure; SameSite=Lax"})

        if step == "pay":
            uid = g("uid")
            if not UID_RE.match(uid):
                return self._html(400, "Не тот адрес",
                                  "Откройте оплату из программы.")
            plan_id = g("plan")
            plan = selected_plan(plan_id)
            if not plan:
                return self._html(400, "Тариф недоступен", "Выберите другой срок.")
            if not PAY_READY:                    # ключей Platega пока нет — заглушка
                page = PAY_PAGE
                for k, v in (("{days}", plan["days"]), ("{price}", plan["rub"]), ("{uid}", uid)):
                    page = page.replace(k, str(v))
                return self._send(200, page, "text/html; charset=utf-8")
            if not plan_id and len(subscription_plans()) > 1:
                return self._send(200, _plan_page(uid), "text/html; charset=utf-8")
            try:
                return self._go(new_order(uid, plan["id"]))
            except ValueError as e:
                return self._html(429, "Не получилось", str(e))
            except Exception as e:
                print("Platega: не создал платёж", type(e).__name__, e)
                return self._html(502, "Оплата временно недоступна",
                                  "Платёжный сервис не ответил. Попробуйте "
                                  "через пару минут.")

        if step == "paid":
            oid = g("o")
            res, until = "", 0
            if ORDER_RE.match(oid) and PAY_READY:
                try:
                    def tx_of(cur):
                        cur.execute("SELECT tx FROM pm_orders WHERE id = %s", (oid,))
                        r = cur.fetchone()
                        return r[0] if r else None
                    tx = pg(tx_of)
                    if tx:
                        res, _, until = settle(tx)
                except Exception as e:
                    print("Platega: проверка после оплаты", type(e).__name__, e)
            if res in ("ok", "duplicate") and until:
                return self._html(200, "Подписка включена",
                                  "Нейросети доступны до %s. Вернитесь в "
                                  "Onyx — вкладку можно закрыть." % _date(until))
            return self._html(200, "Спасибо за оплату",
                              "Как только платёж подтвердится, подписка "
                              "включится сама — обычно за минуту. Вернитесь "
                              "в Onyx, вкладку можно закрыть.")

        if step == "payfail":
            return self._html(200, "Оплата не прошла",
                              "Деньги не списаны. Можно попробовать ещё раз "
                              "из Onyx.")

        if not ready:
            return self._html(503, "Вход ещё не настроен",
                              "Автор программы пока не подключил вход. "
                              "Закройте вкладку.")

        if step == "link":
            who = verify(_cookie_token(self.headers))
            if not who:
                return self._go(BASE + "/auth?step=start&web=1&next=home")
            if who.get("via") == "tg":
                if who["uid"] != who.get("tg") or not dc_ready:
                    return self._html(400, "Discord уже привязан",
                                      "Этот Telegram уже входит в Discord-аккаунт.")
                state = sign({"web": 1, "next": "home", "link_tg": who["uid"],
                              "exp": int(time.time()) + STATE_TTL})
                return self._go("https://discord.com/oauth2/authorize?" +
                                urllib.parse.urlencode({
                                    "client_id": CLIENT_ID, "response_type": "code",
                                    "redirect_uri": REDIRECT, "scope": "identify",
                                    "state": state}))
            if not TG_READY:
                return self._html(503, "Telegram не настроен", "Попробуйте позже.")
            return self._tg_begin({"web": 1, "next": "home", "link": who["uid"]})

        if step in ("start", "tg_start"):
            if g("web") == "1":
                nxt = g("next") if g("next") in ("download", "buy", "home") else "home"
                st = {"web": 1, "next": nxt}
                if nxt == "buy" and g("plan") in ("month", "quarter", "year"):
                    st["plan"] = g("plan")
            else:
                port, nonce = _port(g("port")), g("nonce")[:64]
                if not port or len(nonce) < 12:
                    return self._html(400, "Не тот адрес",
                                      "Начните вход из самой программы.")
                st = {"port": port, "nonce": nonce}
            qs = urllib.parse.urlencode(
                {k: v for k, v in (("web", g("web")), ("next", g("next")),
                                   ("port", g("port")), ("nonce", g("nonce")),
                                   ("plan", st.get("plan", ""))) if v})
            if step == "start" and TG_READY:
                if not dc_ready:
                    return self._go(BASE + "/auth?step=tg_start&" + qs)
                return self._send(200, CHOOSE_PAGE.replace("{qs}", qs),
                                  "text/html; charset=utf-8")
            if step == "tg_start":
                if not TG_READY:
                    return self._html(503, "Вход через Telegram не настроен",
                                      "Войдите через Discord.")
                return self._tg_begin(st)

        if step == "tg_poll":
            return self._send(200, {"ok": bool(TG_READY and tg_peek(g("n")))})

        if step == "tg_done":
            mine = hmac.compare_digest(_cookie_token(self.headers, TG_COOKIE), g("n"))
            row = tg_take(g("n")) if TG_READY and mine else None
            if not row:
                return self._html(400, "Вход устарел", "Нажмите «Войти» ещё раз.")
            st, prof = row
            if st.get("link"):
                who = verify(_cookie_token(self.headers))
                if not who or who.get("uid") != st["link"]:
                    return self._html(400, "Привязка не удалась", "Войдите на сайте и повторите.")
                if prof["uid"] != prof["tg"] or not pg(_pg_link, prof["tg"], st["link"]):
                    return self._html(400, "Telegram уже привязан",
                                      "Этот Telegram уже входит в другой аккаунт.")
                return self._go(BASE + "/?login=linked")
            note_account(prof["uid"], web=bool(st.get("web")))
            if st.get("web"):
                to = _web_return(st)
                return self._send(302, b"", "text/plain", {
                    "Location": to,
                    "Set-Cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; "
                                  "SameSite=Lax" % (COOKIE, sign(prof), TTL)})
            if not _port(st.get("port")):
                return self._html(400, "Вход устарел", "Начните вход заново из программы.")
            return self._go(_loopback(st["port"], nonce=st["nonce"], token=sign(prof)))

        if step in ("start", "dc") and g("web") == "1":
            nxt = g("next") if g("next") in ("download", "buy", "home") else "home"
            web_state = {"web": 1, "next": nxt, "exp": int(time.time()) + STATE_TTL}
            if nxt == "buy" and g("plan") in ("month", "quarter", "year"):
                web_state["plan"] = g("plan")
            state = sign(web_state)
            return self._go("https://discord.com/oauth2/authorize?" +
                            urllib.parse.urlencode({
                                "client_id": CLIENT_ID,
                                "response_type": "code",
                                "redirect_uri": REDIRECT,
                                "scope": "identify",
                                "prompt": "none",
                                "state": state}))

        if step in ("start", "dc"):
            port, nonce = _port(g("port")), g("nonce")[:64]
            if not port or len(nonce) < 12:
                return self._html(400, "Не тот адрес",
                                  "Начните вход из самой программы.")
            state = sign({"port": port, "nonce": nonce,
                          "exp": int(time.time()) + STATE_TTL})
            return self._go("https://discord.com/oauth2/authorize?" +
                            urllib.parse.urlencode({
                                "client_id": CLIENT_ID,
                                "response_type": "code",
                                "redirect_uri": REDIRECT,
                                "scope": "identify",
                                "prompt": "none",
                                "state": state}))

        # возврат от Discord
        st = verify(g("state"))
        if st and st.get("web") == 1:
            if g("error") or not g("code"):
                return self._go(BASE + "/?login=cancel")
            try:
                prof = profile_from_code(g("code"))
            except Exception:
                return self._go(BASE + "/?login=fail")
            if st.get("link_tg"):
                who = verify(_cookie_token(self.headers))
                if (not who or who.get("uid") != st["link_tg"]
                        or not pg(_pg_link, st["link_tg"], prof["uid"])):
                    return self._go(BASE + "/?login=fail")
            note_account(prof["uid"], web=True)
            to = _web_return(st)
            return self._send(302, b"", "text/plain", {
                "Location": to,
                "Set-Cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; Secure; "
                              "SameSite=Lax" % (COOKIE, sign(prof), TTL)})
        if not st or not _port(st.get("port")):
            return self._html(400, "Вход устарел",
                              "Начните вход заново из программы.")
        port, nonce = st["port"], st["nonce"]
        if g("error"):
            return self._go(_loopback(port, nonce=nonce,
                                      error="Вход отменён в Discord"))
        code = g("code")
        if not code:
            return self._go(_loopback(port, nonce=nonce,
                                      error="Discord не вернул код"))
        try:
            prof = profile_from_code(code)
        except urllib.error.HTTPError as e:
            return self._go(_loopback(port, nonce=nonce,
                                      error="Discord отказал: %s" % e.code))
        except Exception as e:
            return self._go(_loopback(port, nonce=nonce,
                                      error="Discord недоступен: %s"
                                      % type(e).__name__))
        note_account(prof["uid"])      # статистика не мешает входу
        return self._go(_loopback(port, nonce=nonce, token=sign(prof)))
