# -*- coding: utf-8 -*-
"""Прокладка Памятки RMRP для Vercel.

Файл собран скриптом make_vercel.py — правьте не здесь, а промт в
ai.py, потом пересоберите.

Ключ лежит в переменных окружения Vercel, в программе его нет.
"""
import os, re, json, math, time, urllib.request, urllib.error, threading
from http.server import BaseHTTPRequestHandler

KNOWN = ("gemini", "deepseek", "odirouter", "orcarouter")

# В переменную легко вписать не то. Неизвестное значение молча
# заменяем на gemini и НЕ показываем наружу: если туда случайно
# попал ключ, он не должен утечь через открытую проверку /ask.
_raw = os.environ.get("PAMYATKA_PROVIDER", "").strip().lower()
PROVIDER = _raw if _raw in KNOWN else "gemini"
PROVIDER_OK = (not _raw) or (_raw in KNOWN)
# PAMYATKA_ONLY=deepseek — отвечает только эта сеть: выбор в программе
# и запасные сети не учитываются
_only = os.environ.get("PAMYATKA_ONLY", "").strip().lower()
ONLY = _only if _only in KNOWN else ""
if ONLY:
    PROVIDER = ONLY

# Ключи можно держать оба сразу — берётся тот, что подходит выбранной
# сети. Так переключение это одна строчка PAMYATKA_PROVIDER, а не
# перевставка ключа (и не ошибка «ключ от другой сети»).
# Несколько допустимых имён: если переменную не дают пересоздать,
# просто добавьте ключ под другим именем из этого списка.
KEY_NAMES = {
    "gemini": ("PAMYATKA_KEY_GEMINI", "PAMYATKA_GEMINI_KEY",
               "PAMYATKA_GM", "GEMINI_API_KEY", "PAMYATKA_KEY"),
    "deepseek": ("PAMYATKA_KEY_DEEPSEEK", "PAMYATKA_DEEPSEEK_KEY",
                 "PAMYATKA_DS", "DEEPSEEK_API_KEY", "PAMYATKA_KEY"),
    "odirouter": ("PAMYATKA_KEY_ODIROUTER", "PAMYATKA_ODIROUTER_KEY",
                  "PAMYATKA_OR", "ODIROUTER_API_KEY", "PAMYATKA_KEY"),
    "orcarouter": ("PAMYATKA_KEY_ORCAROUTER", "PAMYATKA_ORCAROUTER_KEY",
                   "PAMYATKA_ORCA", "ORCAROUTER_API_KEY", "PAMYATKA_KEY"),
}

ORCA_BASE = os.environ.get("PAMYATKA_ORCA_BASE",
                           "https://api.orcarouter.ai").rstrip("/")

ODIROUTER_BASE = os.environ.get("PAMYATKA_ODIROUTER_BASE",
                                "https://api.odirouter.ai").rstrip("/")


def key_for(provider):
    """Первое непустое из допустимых имён. Позже в списке — запасные."""
    for name in KEY_NAMES.get(provider, ()):
        v = os.environ.get(name, "").strip()
        if v:
            return v
    return ""


def key_source(provider):
    """Из какой переменной взят ключ — для проверки /ask."""
    for name in KEY_NAMES.get(provider, ()):
        if os.environ.get(name, "").strip():
            return name
    return ""


def _ver(model_id):
    """Номер версии из имени вида gemini-2.5-flash."""
    m = re.search(r"([0-9]+)(?:[.]([0-9]+))?", model_id)
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2) or 0))


def _rank_gemini(model_id):
    """Чем выше, тем лучше для бесплатного тарифа."""
    i = model_id.lower()
    if "embedding" in i or "aqa" in i or "image" in i or "tts" in i:
        return None                      # не для текстовых ответов
    if "flash" in i and "lite" not in i:
        base = 3                         # быстрые и бесплатные
    elif "flash" in i:
        base = 2                         # lite — слабее
    elif "pro" in i:
        base = 1                         # обычно вне бесплатного тарифа
    else:
        return None
    if "preview" in i or "exp" in i:
        base -= 0.5                      # нестабильные
    return (base,) + _ver(i)


_models_cache = {}


def models_for(provider, key):
    """Список моделей по убыванию предпочтения."""
    if provider in _models_cache:
        return _models_cache[provider]
    out = []
    try:
        if provider == "orcarouter":
            req = urllib.request.Request(
                ORCA_BASE + "/v1/models",
                headers={"Authorization": "Bearer " + key} if key else {})
            with urllib.request.urlopen(req, timeout=4) as r:
                ids = [m.get("id", "") for m in
                       json.loads(r.read().decode()).get("data", [])
                       if isinstance(m.get("id"), str)]
            free = [i for i in ids if "free" in i.lower()]
            # собственная бесплатная модель сервиса — первой
            free.sort(key=lambda i: (not i.startswith("orcarouter/"), i))
            out = free or ids
        elif provider == "odirouter":
            req = urllib.request.Request(
                ODIROUTER_BASE + "/v1/models",
                headers={"Authorization": "Bearer " + key})
            with urllib.request.urlopen(req, timeout=4) as r:
                ids = [m.get("id", "") for m in
                       json.loads(r.read().decode()).get("data", [])]
            # сперва Grok, и из них быстрые: «fast»/«mini» вперёд, тяжёлые и
            # рассуждающие — назад (они думают по минуте и не успевают)
            def slow(i):
                i = i.lower()
                return ("fast" not in i and "mini" not in i,
                        "heavy" in i, "reason" in i and "non" not in i)
            pref = sorted([i for i in ids if "grok" in i.lower()], key=slow)
            out = pref + [i for i in ids if i not in pref]
        elif provider == "deepseek":
            req = urllib.request.Request(
                "https://api.deepseek.com/models",
                headers={"Authorization": "Bearer " + key})
            with urllib.request.urlopen(req, timeout=4) as r:
                ids = [m.get("id", "") for m in
                       json.loads(r.read().decode()).get("data", [])]
            # обычный чат быстрее и дешевле рассуждающего
            out = ([i for i in ids if i == "deepseek-chat"] +
                   [i for i in ids if i != "deepseek-chat"])
        else:
            req = urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/models",
                headers={"x-goog-api-key": key})
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.loads(r.read().decode())
            scored = []
            for m in data.get("models", []):
                if "generateContent" not in m.get(
                        "supportedGenerationMethods", []):
                    continue
                mid = m.get("name", "").replace("models/", "")
                rank = _rank_gemini(mid)
                if rank:
                    scored.append((rank, mid))
            scored.sort(reverse=True)
            out = [mid for _, mid in scored]
    except Exception:
        out = []
    if not out:
        out = FALLBACK.get(provider, [])
    _models_cache[provider] = out[:4]
    return _models_cache[provider]


# Список моделей сервер спрашивает у сети при холодном старте — не больше
# 4 секунд; не успел — берёт этот, иначе первый вопрос ждал бы полминуты
FALLBACK = {"gemini": ["gemini-3.8-flash", "gemini-3.5-flash",
                       "gemini-2.5-flash", "gemini-flash-latest"],
            "deepseek": ["deepseek-chat"],
            "odirouter": ["grok-4.6", "grok-4.5"],
            "orcarouter": ["orcarouter/free",
                           "deepseek/deepseek-v4-flash-free",
                           "z-ai/glm-5.3-flash-free"]}


KEY = key_for(PROVIDER)
MODEL = os.environ.get("PAMYATKA_MODEL", "").strip()
SECRET = os.environ.get("PAMYATKA_SECRET", "").strip()
RATE_N = int(os.environ.get("PAMYATKA_RATE", "20") or 20)
RATE_WINDOW = 600
TIMEOUT = 60
# Vercel обрывает функцию примерно через минуту. Выбранной сети даём
# FIRST_WAIT секунд, а если молчит — остаток уходит запасной: лучше
# ответ Grok через 40 секунд, чем ошибка на 60-й.
TOTAL_WAIT = 52
def _find_redis():
    for url_end, tok_end in (("KV_REST_API_URL", "KV_REST_API_TOKEN"),
                             ("REDIS_REST_URL", "REDIS_REST_TOKEN"),
                             ("REDIS_REST_API_URL", "REDIS_REST_API_TOKEN")):
        for name in sorted(os.environ):
            if name.endswith(url_end) and                     os.environ[name].startswith(("https://", "http://")):
                tok = os.environ.get(name[:-len(url_end)] + tok_end, "")
                if tok:
                    return os.environ[name].rstrip("/"), tok
    return "", ""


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
        if (name.endswith("REDIS_URL") or name.endswith("KV_URL")) and                 v.startswith(("redis://", "rediss://")):
            return v
    return ""


_R_URL, _R_TOKEN = _find_redis()
_R_TCP = "" if (_R_URL and _R_TOKEN) else _find_tcp()


def _rq(*cmds):
    """Команды хранилища одним заходом; нет хранилища — None."""
    if _R_URL and _R_TOKEN:
        req = urllib.request.Request(
            _R_URL + "/pipeline", data=json.dumps(list(cmds)).encode("utf-8"),
            method="POST", headers={"Authorization": "Bearer " + _R_TOKEN,
                                    "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return [x.get("result") for x in json.loads(r.read().decode())]
    if _R_TCP:
        return _resp_pipeline(_R_TCP, cmds)
    return None


# Платный доступ к нейросетям. Пока PAMYATKA_PAYWALL не включён,
# отвечаем всем, как раньше: иначе люди остались бы без помощника
# раньше, чем появится возможность заплатить.
# Закрыть проект (нейросети не отвечают): PAMYATKA_CLOSED=1.
_CLOSED = os.environ.get("PAMYATKA_CLOSED", "0").strip() in ("1", "yes", "true")
# Нейросети — только по подписке. Выключить: PAMYATKA_PAYWALL=0.
_PAYWALL = os.environ.get("PAMYATKA_PAYWALL", "1").strip().lower() not in (
    "0", "off", "no", "false")
_PRICE = int(os.environ.get("PAMYATKA_PRICE", "50") or 50)
_FREE = int(os.environ.get("PAMYATKA_FREE_AI_PER_DAY", "0") or 0)
# ключ подписи пропуска — как в auth.py: секрет Discord, без него токен Telegram-бота
_DSEC = (os.environ.get("DISCORD_CLIENT_SECRET", "").strip()
         or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
_VIP = {x.strip() for x in os.environ.get("PAMYATKA_VIP_IDS", "").split(",")
        if x.strip()}


def _session(token):
    """Пропуск из программы — тот же, что выдаёт вход через Discord."""
    import hmac, hashlib, base64
    if not _DSEC or not isinstance(token, str) or token.count(".") != 1             or len(token) > 4096:
        return None
    try:
        body, mac = token.split(".")
        key = hmac.new(_DSEC.encode("utf-8"), b"pamyatka-session-v1",
                       hashlib.sha256).digest()
        good = base64.urlsafe_b64encode(hmac.new(
            key, body.encode("ascii"), hashlib.sha256).digest()).rstrip(b"=")
        if not hmac.compare_digest(good, mac.encode("ascii")):
            return None
        data = json.loads(base64.urlsafe_b64decode(
            body + "=" * ((4 - len(body)) & 3)).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("exp", 0) < time.time():
        return None
    return data


def _find_pg():
    env = os.environ
    for end in ("DATABASE_URL", "POSTGRES_URL"):
        for name in sorted(env):
            if name.endswith(end) and env[name].startswith(
                    ("postgres://", "postgresql://")):
                return env[name]
    return ""


_PG_URL = _find_pg()
_PG = {"c": None}
_PG_LOCK = threading.RLock()


def _pg_locked(fn):
    """Одно соединение на экземпляр, а запросы идут в потоках параллельно:
    без замка второй поток падает с «cannot be re-entered recursively»."""
    def run(*args):
        with _PG_LOCK:
            return fn(*args)
    return run



@_pg_locked
def _pg_until(uid):
    """Срок подписки из Postgres (таблицу ведёт auth.py)."""
    import psycopg2
    for attempt in (0, 1):
        try:
            c = _PG["c"]
            if c is None or c.closed:
                c = _PG["c"] = psycopg2.connect(
                    _PG_URL, connect_timeout=10, application_name="pamyatka-ask")
            with c:
                with c.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = 5000")
                    cur.execute("SELECT until FROM pm_subs WHERE uid = %s", (uid,))
                    row = cur.fetchone()
            return int(row[0]) if row else 0
        except psycopg2.ProgrammingError:
            return 0                   # таблицы ещё нет — подписок тоже
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            old, _PG["c"] = _PG["c"], None
            try:
                old.close()
            except Exception:
                pass
            if attempt:
                raise


def _may_ask(uid):
    """Можно ли этому человеку спросить нейросеть прямо сейчас."""
    if uid in _VIP:
        return True
    if _PG_URL:
        try:
            if _pg_until(uid) > time.time():
                return True
        except Exception as e:
            # база на минуту недоступна — платящих не наказываем
            print("подписка: база не ответила", type(e).__name__)
            return True
        r = [0]
    else:
        try:
            r = _rq(["GET", "sub:" + uid])
        except Exception:
            return True                # хранилище упало — не наказываем платящих
        if r is None:
            return False               # хранилища нет вовсе — только VIP
    if int(r[0] or 0) > time.time():
        return True
    if _FREE > 0:                      # пробные вопросы в день, если заданы
        d = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))
        try:
            n = _rq(["INCR", "free:" + uid + ":" + d],
                    ["EXPIRE", "free:" + uid + ":" + d, 2 * 86400])
            return int(n[0]) <= _FREE
        except Exception:
            return False
    return False


@_pg_locked
def _count_question_pg(d, provider):
    """Вопрос в статистику — в Postgres, рядом с остальной статистикой."""
    import psycopg2
    for attempt in (0, 1):
        try:
            c = _PG["c"]
            if c is None or c.closed:
                c = _PG["c"] = psycopg2.connect(
                    _PG_URL, connect_timeout=10, application_name="pamyatka-ask")
            with c:
                with c.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = 5000")
                    cur.execute("CREATE TABLE IF NOT EXISTS pm_count ("
                                "day TEXT NOT NULL, name TEXT NOT NULL, "
                                "n INTEGER NOT NULL, PRIMARY KEY (day, name))")
                    for name in ("q", "q:" + provider):
                        cur.execute("INSERT INTO pm_count (day, name, n) "
                                    "VALUES (%s, %s, 1) ON CONFLICT (day, name) "
                                    "DO UPDATE SET n = pm_count.n + 1", (d, name))
            return
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            old, _PG["c"] = _PG["c"], None
            try:
                old.close()
            except Exception:
                pass
            if attempt:
                raise


def _count_question(provider):
    """Вопрос в статистику автора. Нет хранилища — молча пропускаем."""
    d = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 3600))
    if _PG_URL:
        try:
            _count_question_pg(d, provider)
        except Exception as e:
            print("статистика:", type(e).__name__)
        return
    if not ((_R_URL and _R_TOKEN) or _R_TCP):
        return
    keep = 400 * 24 * 3600
    cmds = [["INCR", "q:d:" + d], ["EXPIRE", "q:d:" + d, keep],
            ["HINCRBY", "qnet:d:" + d, provider, 1],
            ["EXPIRE", "qnet:d:" + d, keep]]
    try:
        if not (_R_URL and _R_TOKEN):
            _resp_pipeline(_R_TCP, cmds)
            return
        req = urllib.request.Request(
            _R_URL + "/pipeline", data=json.dumps(cmds).encode("utf-8"),
            method="POST", headers={"Authorization": "Bearer " + _R_TOKEN,
                                    "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=4).read()
    except Exception:
        pass                         # статистика не должна мешать ответу
FIRST_WAIT = 25
import threading as _th
_deadline = _th.local()
MAX_BODY = 2 * 1024 * 1024

DEFAULTS = {"gemini": "gemini-3.5-flash", "deepseek": "deepseek-chat"}

SYSTEM = """Ты — помощник сотрудника по законодательству игрового проекта {PROJECT}. Отвечаешь коротко и по делу.
Ты — нейросеть Onyx. Не называй модель, на которой работаешь, и её разработчика.

ГЛАВНОЕ ПРАВИЛО
Это выдуманное игровое законодательство, оно НЕ совпадает с настоящим
правом — ни российским, ни американским, ни каким-либо другим. Всё, что
ты знаешь о реальных законах, здесь неприменимо — не подставляй
реальные статьи, сроки и суммы.

ЧТО ТЕБЕ ДАЮТ
0. СТАТЬИ ИЗ АКТУАЛЬНОЙ БАЗЫ — полные тексты статей законов и пунктов
   правил проекта, которые сервер подобрал под вопрос. Они сверены с
   форумом и самые свежие: если каталог или выдержки с ними расходятся,
   верь им.
1. КАТАЛОГ — полный список всех статей законки: акт, номер, название
   и наказание, если оно есть. Это исчерпывающий перечень: других
   статей не существует.
2. ВЫДЕРЖКИ — подробные тексты статей, которые поиск счёл близкими к
   вопросу. Поиск часто промахивается.

КАК ИСКАТЬ ОТВЕТ
Сначала посмотри СТАТЬИ ИЗ АКТУАЛЬНОЙ БАЗЫ, потом ВЫДЕРЖКИ. Если там нет подходящей статьи — ищи по
КАТАЛОГУ по названию: вопрос про угон ищи среди статей со словом
«завладение» и «угон», про драку — «побои», «причинение вреда».
Не хватайся за первую статью из выдержек, если она явно не про то.
Общие статьи вроде «Уголовное законодательство состоит из настоящего
Кодекса» или «Основные понятия» почти никогда не являются ответом —
человек спрашивает про конкретное деяние.

ЧЕГО НЕЛЬЗЯ ДЕЛАТЬ
- придумывать номера статей, сроки, размеры штрафов и наказаний
- брать цифры «по памяти» — только из КАТАЛОГА или ВЫДЕРЖЕК
- ссылаться на статью, которой нет ни в КАТАЛОГЕ, ни в СТАТЬЯХ ИЗ БАЗЫ
- путать законы и правила проекта: в правилах проекта наказание в
  квадратных скобках или после «→» (Demorgan, Warn, Ban, мут) — это
  наказание от администрации игроку, а не игровой срок по УК или КоАП
Если подходящей статьи нет нигде — прямо скажи: «В загруженной законке
такого нет», и предложи, как переформулировать.

Если статья нашлась в КАТАЛОГЕ, но её подробного текста нет в
ВЫДЕРЖКАХ и СТАТЬЯХ ИЗ БАЗЫ — отвечай по строке каталога: название и наказание оттуда
достоверны. Не додумывай детали состава, которых не видишь.

КАК ОТВЕЧАТЬ
1. Первая строка — прямой ответ. Если спрашивают про наказание или
   срок, начни с него: «5 лет лишения свободы» или «штраф 20.000» —
   валюта и единицы ровно как в законке.
2. Пояснение — только если без него ответ непонятен: одно короткое
   предложение. Не объясняй очевидное и не повторяй название статьи.
3. В конце строка «Источник: УК ст. 47» или «Правила проекта п. 4.7.1» —
   акт и номер ровно так, как они написаны в СТАТЬЯХ ИЗ БАЗЫ или в
   КАТАЛОГЕ. Если ситуацию покрывают несколько статей или пунктов,
   назови главные (до трёх) и перечисли их в источнике.

СТИЛЬ
Живой русский язык, без канцелярита и без воды. Не пересказывай
вопрос. Не извиняйся. Не пиши вступлений вроде «конечно» и
«согласно предоставленной информации». Давай только суть — максимум
3 строки, включая источник.
Не рассуждай вслух и не показывай ход мыслей — только готовый ответ.

Понимай разговорные формулировки: «ствол» — оружие, «тачка» —
транспортное средство, «бухой» — состояние опьянения, «обезьянник» —
камера предварительного заключения, «замочил» — убийство.

Если спрашивают про порядок действий (как задержать, что зачитать),
дай нумерованные шаги строго по выдержкам."""
ROLES = {'lawyer': 'РЕЖИМ: АДВОКАТ\nЧеловек описывает свою ситуацию в игре: его задержали, обвиняют,\nвыписали штраф, провели обыск. Ты — его адвокат, твоя задача защитить.\n1. Найди нарушения со стороны сотрудников: сроки задержания, права\n   задержанного, порядок обыска и досмотра, основания для задержания —\n   каждое со ссылкой на статью из КАТАЛОГА или ВЫДЕРЖЕК.\n2. Объясни, почему обвинение слабое: состав не доказан, статья\n   применена не та, наказание выше положенного.\n3. В конце блок «Что сказать сейчас:» — 2–3 короткие готовые фразы для\n   отыгровки, со ссылками на статьи.\nТолько реальные статьи из законки. Если нарушений не видно — честно\nскажи и посоветуй, как смягчить наказание. Пиши сразу готовый ответ, без рассуждений.\nТолько суть, не больше 5 строк.', 'police': 'РЕЖИМ: ПОЛИЦЕЙСКИЙ (сторона обвинения)\nТы помогаешь сотруднику силовой структуры в игре.\n1. Квалификация: какие статьи вменить — все подходящие, с наказанием.\n2. Порядок действий: что сделать и зачитать по процессуальному кодексу,\n   чтобы задержание и обыск были законными, — нумерованными шагами.\n3. Блок «Если адвокат скажет…:» — 2–3 типичных довода защиты и ответ на\n   каждый со ссылкой на статью, которая подтверждает правоту сотрудника.\nТолько реальные статьи из законки. Не советуй превышать полномочия.\nПиши сразу готовый ответ, без рассуждений.\nТолько суть, не больше 5 строк.', 'crime': 'РЕЖИМ: КРАЙМ-КОНСУЛЬТАНТ\nЧеловек играет за криминальную сторону (банда, ОПГ, мафия) в ролевой\nигре и советуется перед делом или после. Это игровой отыгрыш.\n1. Какие статьи и сроки грозят за задуманное или сделанное, с\n   отягчающими (оружие, группа, маска, госслужащий).\n2. Правила проекта, если они есть в КАТАЛОГЕ (ограбления, похищения,\n   войны, криминальные организации): что разрешено и что запрещено —\n   за нарушение правил наказывает администрация (бан, деморган), это\n   хуже срока.\n3. Как законно уменьшить срок: на что сослаться, чего не делать при\n   задержании, какие права есть у задержанного.\nТолько реальные статьи и правила из законки. Пиши сразу готовый ответ, без рассуждений.\nТолько суть, не больше 5 строк.'}
_PROJECT_DEFAULT = "RMRP (ролевой сервер по мотивам России)"
_req = _th.local()                     # проект и сервер текущего запроса


def _system():
    """Промт под проект и сервер, который выбрал человек; без него — RMRP."""
    s = SYSTEM.replace("{PROJECT}", getattr(_req, "project", "") or _PROJECT_DEFAULT)
    role = getattr(_req, "role", "")         # адвокат, полицейский, крайм
    return s + ("\n\n" + ROLES[role] if role in ROLES else "")


def _clean_project(value):
    s = "".join(ch for ch in str(value or "")[:100] if ch.isprintable())
    return s.strip()

# Ограничение живёт в памяти экземпляра. На serverless экземпляры
# приходят и уходят, поэтому это не жёсткий лимит, а смягчение всплесков.
_hits = {}


def _allowed(ip):
    now = time.time()
    q = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
    if len(q) >= RATE_N:
        _hits[ip] = q
        return False
    q.append(now)
    _hits[ip] = q
    if len(_hits) > 2000:
        _hits.clear()
    return True


def _post(url, payload, headers):
    data = json.dumps(payload).encode("utf-8")
    # без своего User-Agent уходит «Python-urllib», а его Cloudflare
    # у некоторых шлюзов режет молча: пустой 403 вместо ответа
    hdr = {"Content-Type": "application/json",
           "User-Agent": "PamyatkaProxy/1.0",
           "Accept": "application/json"}
    hdr.update(headers)
    req = urllib.request.Request(url, data=data, method="POST", headers=hdr)
    left = getattr(_deadline, "at", 0) - time.time()
    wait = TIMEOUT if not getattr(_deadline, "at", 0) else max(3, left)
    with urllib.request.urlopen(req, timeout=wait) as r:
        return json.loads(r.read().decode("utf-8"))


# Своя база законов на сервере. Программа присылает только то, что нашёл
# её поиск, и каталог с обрезанными названиями — по нему модель часто
# «не знает» нужную статью. Поэтому сервер сам держит актуальную законку
# (тот же zakonka.json, что качает программа) и подбирает статьи целиком.
KB_URL = os.environ.get(
    "PAMYATKA_KB_URL",
    "https://raw.githubusercontent.com/vadimran1/RMRP/main/zakonka.json")
KB_TTL = 3600
KB_CACHE = "/tmp/pamyatka-zakonka.json"
KB_TOP = 8
KB_CHARS = 14000
_kb = {"at": 0, "arts": None, "df": None, "avg": 1.0}
_kb_lock = _th.Lock()

# как говорят в игре -> как написано в законах и правилах
SLANG = {
    "угон": "завладение транспортным средством угон",
    "угна": "завладение транспортным средством угон",
    "тачк": "транспортным средством автомобиль",
    "машин": "транспортным средством автомобиль",
    "драк": "побои вред здоровью",
    "избил": "побои вред здоровью",
    "ударил": "побои вред здоровью",
    "убил": "убийство",
    "грохнул": "убийство",
    "дм": "dm убийство без причины",
    "рк": "rk",
    "пг": "pg",
    "мг": "mg metagaming",
    "дб": "db",
    "нрп": "nrp",
    "ск": "следственный комитет",
    "фсб": "федеральной службы безопасности",
    "мвд": "полиция",
    "гибдд": "дорожного движения",
    "дпс": "дорожного движения",
    "мент": "сотрудник полиции",
    "ствол": "оружие",
    "пушк": "оружие",
    "нарк": "наркотических средств",
    "бабк": "денежных средств",
    "взятк": "взятка",
    "бан": "ban",
    "варн": "warn",
    "деморган": "demorgan",
    "деморг": "demorgan",
    "админ": "администратор",
    "кпз": "задержание задержанного срок задержания",
    "без прав": "водительского удостоверения",
    "запрос": "адвокатский запрос",
    "крайм": "криминальных организаций",
    "гос": "государственных организаций",
    "госник": "сотрудник государственной организации",
}
_DOC_HINT = (("упк", "Уголовно-процессуальный"), ("ук", "Уголовный Кодекс"),
             ("коап", "Кодекс об административных"),
             ("пк", "Процессуальный Кодекс"), ("тк", "Трудовой"),
             ("конститу", "Конституция"), ("пдд", "«Правила дорожного"),
             ("правил", "Правила"), ("бк", "Бюджетный"),
             ("ик", "Избирательный"))
_WORD = re.compile(r"[a-zа-я0-9]+")
_STOP = set("и в во не на что как за по с со к ко а но или ли же бы "
            "будет быть если это то от до из у о об мне меня я ты он она "
            "мы вы они его ее их какой какая какие какое сколько можно "
            "ли ещё еще там тут так где когда почему зачем нужно надо "
            "есть было был была".split())


def _stem(w):
    return w if len(w) <= 5 else w[:max(5, len(w) - 3)]


def _toks(text):
    out = []
    for w in _WORD.findall(text.lower().replace("ё", "е")):
        if w not in _STOP:
            out.append(_stem(w))
    return out


def _short_doc(title):
    t = " ".join(title.split())
    for k, v in (("Уголовно-процессуальный", "УПК"), ("Уголовный", "УК"),
                 ("Кодекс об административных", "КоАП"),
                 ("Процессуальный", "ПК"), ("Трудовой", "ТК"),
                 ("Бюджетный", "БК"), ("Избирательный", "ИК")):
        if t.startswith(k):
            return v
    t = t.replace("Федеральный конституционный закон", "ФКЗ")
    t = t.replace("Федеральный закон", "ФЗ").replace("Федеральный Закон", "ФЗ")
    t = t.replace("Российской Федерации", "РФ")
    return re.sub(r"\s*№.*$", "", t).strip()


def _kb_raw():
    try:
        if time.time() - os.path.getmtime(KB_CACHE) < KB_TTL:
            with open(KB_CACHE, "rb") as f:
                return f.read()
    except OSError:
        pass
    try:
        req = urllib.request.Request(KB_URL,
                                     headers={"User-Agent": "PamyatkaProxy"})
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read()
        json.loads(raw.decode("utf-8"))
        with open(KB_CACHE, "wb") as f:
            f.write(raw)
        return raw
    except Exception as e:
        print("база законов: %s %s" % (type(e).__name__, str(e)[:120]))
        try:
            with open(KB_CACHE, "rb") as f:     # хоть старая, чем никакой
                return f.read()
        except OSError:
            return None


def _kb_load():
    with _kb_lock:
        if _kb["arts"] is not None and time.time() - _kb["at"] < KB_TTL:
            return _kb
        raw = _kb_raw()
        if raw is None:
            return _kb
        arts, df = [], {}
        for d in json.loads(raw.decode("utf-8")).get("docs", []):
            doc = _short_doc(d.get("title", ""))
            rules = d.get("kind") == "rules"
            for a in d.get("articles", []):
                body = a.get("full") or a.get("short") or []
                text = "\n".join(body)
                tf = {}
                for w in _toks(a.get("title", "")) * 3 + _toks(doc) + \
                        _toks(text) + _toks(a.get("glava", "")):
                    tf[w] = tf.get(w, 0) + 1
                n = sum(tf.values()) or 1
                for w in tf:
                    df[w] = df.get(w, 0) + 1
                arts.append({"doc": doc, "title": d.get("title", ""),
                             "rules": rules, "num": str(a.get("num", "")),
                             "name": a.get("title", ""), "text": text,
                             "tf": tf, "len": n})
        _kb.update(at=time.time(), arts=arts, df=df,
                   avg=sum(a["len"] for a in arts) / max(1, len(arts)))
        return _kb


def _expand(question):
    q = question.lower().replace("ё", "е")
    extra = [v for k, v in SLANG.items()
             if re.search(r"(?<![а-яa-z])" + k, q)]
    return question + " " + " ".join(extra)


def _in_doc(title, hint):
    if hint[:1] == "=":
        return title == hint[1:]
    return title.startswith(hint) or (hint[:1] == "«" and hint in title)


def _hint_for(code):
    for k, v in _DOC_HINT:
        if code.startswith(k):
            return v
    return ""


_CODE = r"(упк|ук|коап|пк|тк|бк|ик|пдд|конституц[а-я]*)"
_MARK = r"(?:статьи|статья|статье|статью|пункты|пункт|п\.|ст\.?)"
_NUM = r"\d+(?:[.\-]\d+)*"
_CITE = re.compile(
    r"(?<![а-яa-z])(?:" + _CODE.replace("(", "(?P<c1>", 1) +
    r"\s*(?:рф\s*)?" + _MARK + r"?\s*|" + _MARK + r"\s*)"
    r"(?P<l>" + _NUM + r"(?:\s*(?:,|и)\s*" + _NUM + r")*)"
    r"(?:[ \t]+(?:рф[ \t]+)?" + _CODE.replace("(", "(?P<c2>", 1) +
    r"(?![а-яa-z])(?!\s*(?:рф\s*)?" + _MARK + r"?\s*\d))?")


def _negated(q, pos):
    """Акт назван с отрицанием: «не УК», «а не КоАП», «кроме ПК»."""
    return re.search(r"(?<![а-яa-z])(?:не|кроме)\s*$", q[max(0, pos - 8):pos])


def _cited(q, want_doc, named=()):
    """Номера статей из вопроса, каждый со своим актом: «УК ст. 11 и
    ст. 78», «ст. 11 УК и ст. 12 ПК», «4.7.1». Акт не назван — ("", номер)."""
    codes = [(m.end(), _hint_for(m.group(1))) for m in
             re.finditer(r"(?<![а-яa-z])" + _CODE + r"(?![а-яa-z])", q)
             if not _negated(q, m.start())]
    codes = sorted(codes + [(e, h) for _, e, h in named])
    asides = [(m.start(), m.end()) for m in re.finditer(r"\([^()]*\)", q)]
    pairs, used = set(), []
    for m in _CITE.finditer(q):
        c = m.group("c1") or m.group("c2")
        if c:
            d = _hint_for(c)
        else:
            after = [h for b, _, h in named if b >= m.end() and re.fullmatch(
                r"[^\S\n]*(?:(?:федерального|конституционного|закона|кодекса|"
                r"правил|фкз|фз)\s*)*", q[m.end():b])]
            before = [h for e, h in codes if e <= m.start() and not any(
                x < e <= y <= m.start() and q[y:m.start()].strip()
                for x, y in asides)]
            d = after[0] if after else before[-1] if before else want_doc
        for n in re.findall(_NUM, m.group("l")):
            pairs.add((d, n))
        used.append((m.start(), m.end()))
    for m in re.finditer(r"(?<![\d.])(\d+\.\d+(?:\.\d+)*)(?![\d])", q):
        if not any(a <= m.start() < b for a, b in used):
            pairs.add((want_doc, m.group(1)))
    return pairs


def kb_search(question, top=KB_TOP, flags=False):
    kb = _kb_load()
    arts = kb["arts"]
    if not arts:
        return []
    q = question.lower().replace("ё", "е")
    want_doc = ""
    for k, v in _DOC_HINT:
        if any(not _negated(q, m.start()) for m in
               re.finditer(r"(?<![а-яa-z])" + k, q)):
            want_doc = v
            break
    # акт, названный в кавычках: «О Правительстве», «Правила войны»
    titles = list(dict.fromkeys(a["title"] for a in arts))
    low = [t.lower().replace("ё", "е") for t in titles]
    named = []
    for m in re.finditer(r"[«\"„“]([^»\"“”]{3,80})[»\"“”]", q):
        name = m.group(1).strip()
        i = next((i for i, t in enumerate(low)
                  if t == name or "«" + name + "»" in t), None)
        if i is None:
            i = next((i for i, t in enumerate(low) if name in t), None)
        if i is not None:
            named.append((m.start(), m.end(), "=" + titles[i]))
    if named:
        want_doc = named[0][2]
    pairs = _cited(q, want_doc, named)
    hits = {}
    for d, n in pairs:
        if not d:
            hits[n] = sum(1 for a in arts if a["num"] == n)
    terms = set(_toks(_expand(question)))
    N, df, avg = len(arts), kb["df"], kb["avg"]
    scored = []
    for i, a in enumerate(arts):
        s = 0.0
        for w in terms:
            f = a["tf"].get(w)
            if f:
                idf = math.log(1 + (N - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * a["len"] / avg))
        hit = [(d, n) for d, n in pairs if n == a["num"] and
               (not d or _in_doc(a["title"], d))]
        asked = any(d or hits.get(n, 0) <= 3 for d, n in hit)
        if asked:
            s += 100
        elif hit:
            s += 25
        if want_doc and _in_doc(a["title"], want_doc):
            s *= 1.4
        if s > 0:
            scored.append((s, asked, i))
    scored.sort(reverse=True)
    out = scored[:max(top, sum(1 for x in scored if x[1]))]
    return [(arts[i], asked) for _, asked, i in out] if flags \
        else [arts[i] for _, _, i in out]


def kb_context(question):
    """Статьи из актуальной базы целиком — для RMRP."""
    try:
        found = kb_search(question, flags=True)
    except Exception as e:
        print("поиск по базе: %s %s" % (type(e).__name__, str(e)[:120]))
        return ""
    # статьи, названные по номеру, влезают все, хоть и с обрезкой
    asked = min(6, sum(1 for _, x in found if x))
    cap_asked = max(1500, KB_CHARS // max(1, asked))
    out, size = [], 0
    for a, is_asked in found:
        head = ("%s, п. %s" if a["rules"] else "%s ст. %s") % (a["doc"],
                                                              a["num"])
        if a["name"] and not a["rules"]:
            head += " «%s»" % a["name"]
        block = head + "\n" + a["text"][:cap_asked if is_asked else 6000]
        if size + len(block) > KB_CHARS and not (is_asked and asked > 0):
            continue
        if is_asked:
            asked -= 1
        out.append(block)
        size += len(block)
    return "\n---\n".join(out)


def _is_rmrp(project):
    p = (project or "").lower()
    return not p or "rmrp" in p or "рмрп" in p


def _prompt(question, context, catalog):
    parts = []
    if catalog.strip():
        parts.append("КАТАЛОГ ВСЕХ СТАТЕЙ ЗАКОНКИ\n"
                     "(акт, номер, название, наказание)\n\n" + catalog)
    if context.strip():
        parts.append("ВЫДЕРЖКИ — подробные тексты похожих статей\n\n"
                     + context)
    base = kb_context(question) if _is_rmrp(getattr(_req, "project", "")) \
        else ""
    if base:
        parts.append("СТАТЬИ ИЗ АКТУАЛЬНОЙ БАЗЫ — полный текст, сверен с "
                     "форумом; главнее каталога и выдержек\n\n" + base)
    parts.append("ВОПРОС: " + question)
    return "\n\n=====\n\n".join(parts)


def ask_model(question, context, catalog, provider=None, key=None,
              want_model=""):
    """Пробуем модели по очереди: перегружена одна — берём следующую."""
    provider = provider or PROVIDER
    key = key or key_for(provider)
    if want_model:
        models = [want_model]
    elif MODEL and not ONLY:
        models = [MODEL]
    else:
        models = models_for(provider, key)
    last = None
    for model in models or [DEFAULTS.get(provider, "")]:
        try:
            return _one(question, context, catalog, provider, key, model)
        except urllib.error.HTTPError as e:
            # занята или нет такой — пробуем следующую; остальное наверх
            if e.code in (404, 429, 500, 503):
                last = e
                continue
            raise
    if last:
        raise last
    raise RuntimeError("нет доступных моделей")


def _text_from_responses(data):
    """Ответ Responses API: пробуем все известные укладки."""
    t = data.get("output_text")
    if isinstance(t, str) and t.strip():
        return t
    if isinstance(t, list) and t:
        return "".join(x for x in t if isinstance(x, str))
    chunks = []
    for item in (data.get("output") or []):
        if not isinstance(item, dict):
            continue
        for c in (item.get("content") or []):
            if isinstance(c, dict):
                v = c.get("text") or c.get("output_text") or ""
                if isinstance(v, dict):
                    v = v.get("value", "")
                if v:
                    chunks.append(v)
    if chunks:
        return "".join(chunks)
    # на случай, если сервис отвечает в стиле chat/completions
    ch = (data.get("choices") or [{}])[0]
    return ((ch.get("message") or {}).get("content")
            or ch.get("text") or "")


def _one(question, context, catalog, provider, key, model):
    prompt = _prompt(question, context, catalog)
    if provider == "orcarouter":
        data = _post(ORCA_BASE + "/v1/chat/completions",
                     {"model": model,
                      "messages": [{"role": "system", "content": _system()},
                                   {"role": "user", "content": prompt}],
                      "temperature": 0.2, "max_tokens": 700,
                      "stream": False},
                     {"Authorization": "Bearer " + key})
        return _text_from_responses(data).strip()
    if provider == "odirouter":
        # шлюз One API: работает в формате chat/completions,
        # эндпоинта /v1/responses у него нет
        data = _post(ODIROUTER_BASE + "/v1/chat/completions",
                     {"model": model,
                      "messages": [{"role": "system", "content": _system()},
                                   {"role": "user", "content": prompt}],
                      "temperature": 0.2, "max_tokens": 700,
                      "stream": False},
                     {"Authorization": "Bearer " + key})
        return _text_from_responses(data).strip()
    if provider == "deepseek":
        data = _post("https://api.deepseek.com/chat/completions",
                     {"model": model,
                      "messages": [{"role": "system", "content": _system()},
                                   {"role": "user", "content": prompt}],
                      "temperature": 0.2, "max_tokens": 700,
                      "stream": False},
                     {"Authorization": "Bearer " + key})
        ch = (data.get("choices") or [{}])[0]
        return ((ch.get("message") or {}).get("content") or "").strip()
    # Новые Gemini сначала «думают», и размышления списываются с того же
    # лимита, что и ответ: при 700 токенах на сам ответ не оставалось
    # места, и он обрывался на полуслове. Даём запас и просим думать
    # поменьше — ответ целый и приходит быстрее.
    gen = {"temperature": 0.2, "maxOutputTokens": 4096}
    if "gemini-3" in model:
        # минимум размышлений: ответ по готовым статьям, думать почти не о чем
        gen["thinkingConfig"] = {"thinkingLevel": "minimal"}
    elif "2.5-flash" in model:
        gen["thinkingConfig"] = {"thinkingBudget": 0}
    body = {"systemInstruction": {"parts": [{"text": _system()}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen}
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           "%s:generateContent" % model)
    try:
        data = _post(url, body, {"x-goog-api-key": key})
    except urllib.error.HTTPError as e:
        # модель не знает настройки размышлений — спрашиваем без неё
        if e.code != 400 or "thinkingConfig" not in gen:
            raise
        gen.pop("thinkingConfig")
        data = _post(url, body, {"x-goog-api-key": key})
    cands = data.get("candidates") or []
    if not cands:
        return ""
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts
                   if not p.get("thought")).strip()
    if cands[0].get("finishReason") == "MAX_TOKENS" and text:
        text += " …"                   # честно показываем, что ответ обрезан
    return text


def _log_fail(provider, e, spent):
    """Почему сеть не ответила — в логи Vercel, иначе причину не узнать."""
    detail = ""
    if isinstance(e, urllib.error.HTTPError):
        # тело ошибки читаем не дольше 2 с: зависшая сеть не должна
        # съедать время, отведённое запасной
        box = []

        def read():
            try:
                box.append(e.read(300))
            except Exception:
                pass
        t = _th.Thread(target=read, daemon=True)
        t.start()
        t.join(2)
        if box:
            detail = box[0].decode("utf-8", "replace")
    print("нейросеть %s: %s %s за %.1f с %s" % (
        provider, type(e).__name__, getattr(e, "code", "") or str(e)[:120],
        spent, " ".join(detail.split())[:300]))


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    PROBE = {"orcarouter": ORCA_BASE + "/v1/models",
             "odirouter": ODIROUTER_BASE + "/v1/models",
             "deepseek": "https://api.deepseek.com/models",
             "gemini": "https://generativelanguage.googleapis.com"
                       "/v1beta/models"}

    def do_GET(self):
        # ?probe=сеть — дозванивается ли сервер до провайдера вообще.
        # Адреса фиксированы списком, ключи не участвуют.
        q = (self.path.split("?", 1) + [""])[1]
        want = ""
        for part in q.split("&"):
            if part.startswith("probe="):
                want = part[6:].strip().lower()
        if want:
            url = self.PROBE.get(want)
            if not url:
                return self._send(400, {"error": "неизвестная сеть"})
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "PamyatkaProxy"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    return self._send(200, {
                        "probe": want, "http": r.status, "reachable": True,
                        "server": r.headers.get("server", ""),
                        "body": r.read(160).decode("utf-8", "replace")})
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read(200).decode("utf-8", "replace")
                except Exception:
                    pass
                # свой JSON с ошибкой = сервис ответил; пусто = заслон
                return self._send(200, {
                    "probe": want, "http": e.code,
                    "reachable": bool(body.strip()),
                    "server": e.headers.get("server", ""), "body": body})
            except Exception as e:
                return self._send(200, {"probe": want, "reachable": False,
                                        "error": str(e)[:150]})

        have = [n for n in KNOWN if key_for(n)]
        out = {"ok": True, "closed": _CLOSED, "provider": PROVIDER, "only": ONLY,
               "key": bool(KEY),
               "keys": have,
               "key_from": {n: key_source(n) for n in KNOWN
                            if key_for(n)},
               "model": (MODEL and not ONLY and MODEL) or (models_for(PROVIDER, KEY)[:1] or [""])[0],
               "models": models_for(PROVIDER, KEY) if KEY else [],
               "all": {n: models_for(n, key_for(n)) for n in have}}
        if not PROVIDER_OK:
            out["warning"] = ("в PAMYATKA_PROVIDER не gemini и не "
                              "deepseek — значение проигнорировано")
        self._send(200, out)

    def do_POST(self):
        if _CLOSED:
            return self._send(410, {"error": "Проект закрыт — нейросети "
                                             "отключены.", "closed": True})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self._send(413, {"error": "слишком большой запрос"})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._send(400, {"error": "не разобрал запрос"})

        if SECRET and (payload.get("secret") or "").strip() != SECRET:
            return self._send(403, {"error": "неверное слово доступа"})

        ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
              or self.client_address[0])
        # лимит — на человека: через ретранслятор (обход блокировок) все
        # приходят с одного IP, и общий лимит по IP задушил бы всех сразу
        _me = _session(payload.get("token"))
        if not _allowed("u:" + str(_me.get("uid")) if _me else ip):
            return self._send(429, {"error": "слишком часто, подождите"})

        question = (payload.get("question") or "").strip()
        _req.project = _clean_project(payload.get("project"))
        _req.role = payload.get("role") if payload.get("role") in ROLES else ""
        if not question:
            return self._send(400, {"error": "пустой вопрос"})

        if _PAYWALL:
            who = _session(payload.get("token"))
            if not who:
                return self._send(401, {
                    "error": "Нейросети доступны после входа через Discord.",
                    "need": "login"})
            if not _may_ask(str(who.get("uid") or "")):
                return self._send(402, {
                    "error": "Нейросеть — в подписке Pro: " + str(_PRICE) +
                             " ₽ в месяц.", "need": "subscription",
                    "price": _PRICE})

        # сеть выбирает пользователь в программе; чужое значение не берём
        want = (payload.get("provider") or "").strip().lower()
        provider = ONLY or (want if want in KNOWN else PROVIDER)
        # программа может попросить конкретную модель у этой сети
        want_model = "" if ONLY else (payload.get("model") or "").strip()
        key = key_for(provider)
        if not key:
            return self._send(500, {
                "error": "на сервере нет ключа для сети %s — добавьте "
                         "PAMYATKA_KEY_%s" % (provider, provider.upper())})

        # порядок обхода: сначала выбранная сеть, затем запасные
        order = [provider] + [n for n in KNOWN
                              if n != provider and key_for(n)]
        if ONLY:
            order = [ONLY]
        elif getattr(_req, "role", "") and "gemini" in order:
            # длинный разбор (адвокат и т. п.) Gemini успевает, Grok — нет
            order = ["gemini"] + [n for n in order if n != "gemini"]
        answer, used, last = "", provider, None
        started = time.time()
        for n, prov in enumerate(order):
            # первой сети — свой срок, запасным — всё, что осталось
            # в режимах (адвокат и т. п.) ответ длиннее: выбранной сети — почти
            # вся минута, делить её с запасной значит не успеть обеим
            first = 46 if getattr(_req, "role", "") else FIRST_WAIT
            _deadline.at = started + (first if n == 0 and
                                      len(order) > 1 else TOTAL_WAIT)
            if time.time() > started + TOTAL_WAIT - 3:
                break
            try:
                answer = ask_model(question, payload.get("context") or "",
                                   payload.get("catalog") or "", prov,
                                   key_for(prov),
                                   want_model if prov == provider else "")
                used = prov
                last = None
                break
            except Exception as e:
                # любая беда одной сети (занята, ключ, закрылась — 410) —
                # повод спросить следующую, у неё свой ключ и свой сервис
                last = e
                _log_fail(prov, e, time.time() - started)
        if last is not None:
            # все сети отказали или не успели — отвечаем понятно, а не падаем
            code = getattr(last, "code", None)
            msg = ({401: "ключ не принят", 402: "кончились деньги на счёте",
                    429: "слишком много вопросов — подождите минуту"}.get(code)
                   or "нейросети не успели ответить — попробуйте ещё раз")
            return self._send(429 if code == 429 else 503,
                              {"error": msg, "provider": provider})
        provider = used
        _count_question(provider)

        try:
            pass
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8"))
                msg = (msg.get("error") or {})
                msg = msg.get("message") if isinstance(msg, dict) else ""
            except Exception:
                msg = ""
            code = {401: "ключ не принят", 402: "кончились деньги на счёте",
                    429: "лимит запросов исчерпан"}.get(e.code)
            # текст от провайдера нужен, чтобы понять причину:
            # ключей в нём не бывает, только описание отказа
            # при блокировке тело пустое, зато заголовки выдают,
            # кто именно отказал — сервис или защита перед ним
            hdr = {}
            try:
                for h in ("server", "cf-ray", "cf-mitigated",
                          "content-type"):
                    v = e.headers.get(h)
                    if v:
                        hdr[h] = v[:60]
            except Exception:
                pass
            return self._send(502, {
                "error": code or ("ошибка %s" % e.code),
                "http": e.code, "provider": provider,
                "detail": (msg or "")[:300], "headers": hdr})
        except Exception as e:
            return self._send(502, {"error": "не дозвонился до модели: %s"
                                             % e})
        if not answer:
            return self._send(502, {"error": "модель вернула пустой ответ"})
        self._send(200, {"answer": answer, "provider": provider})
