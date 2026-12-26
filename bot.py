"""GenBot R3 | python bot.py | Flask, requests | одна реплика, Volume /data.
Railway Variables: BOT_TOKEN, REPLICATE_TOKEN, PUBLIC_URL, ADMINS.
FREE_GENS=3, PACK_GENS=100. Оплата не реализована, PRICE_STARS только передаётся в API.
Не храните ключи в GitHub. Проверка без запуска генерации: /diag.
"""
import os, re, json, time, threading, sqlite3, hmac, base64, secrets, unicodedata
from contextlib import contextmanager, closing
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl
import requests
from flask import Flask, request, jsonify, g

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 4000000

def env(k, default=''):
    return os.getenv(k, '').strip() or default

TOKEN = env('BOT_TOKEN')
KEY = env('REPLICATE_TOKEN') or env('REPLICATE_API_TOKEN')
DOMAIN = env('RAILWAY_PUBLIC_DOMAIN', 'paygenbot1-production.up.railway.app')
URL = env('PUBLIC_URL', 'https://' + DOMAIN).rstrip('/')
if '://' not in URL:
    URL = 'https://' + URL
if not re.fullmatch(r'https://[a-zA-Z0-9.-]+', URL):
    raise SystemExit('PUBLIC_URL: нужен HTTPS-домен без пути')

ADMINS = {int(x) for x in re.split(r'[,;\s]+', env('ADMINS', '9058978435')) if x}
FREE = max(0, int(env('FREE_GENS', '3')))
PACK = max(1, int(env('PACK_GENS', '100')))
PRICE = int(env('PRICE_STARS', '0'))
LEGACY = Path(env('DB_PATH', '/data/db.json'))
DB = LEGACY.with_suffix('.sqlite3') if LEGACY.suffix.lower() == '.json' else LEGACY
DB.parent.mkdir(parents=True, exist_ok=True)

API = 'https://api.replicate.com/v1'
AUTH_TTL = 86400        # срок жизни подписи Telegram, секунд
START_LIMIT = 600       # задание так и не ушло в Replicate
JOB_LIMIT = 1800        # Replicate не закончил задание
MODELS = {'photo': 'black-forest-labs/flux-schnell', 'video': 'minimax/hailuo-02'}
MOVES = {
    'slow': 'Slow smooth camera push in',
    'pan': 'Gentle lateral camera pan',
    'still': 'Static camera, subtle natural movement',
}
ASPECT = {'768x1024': '3:4', '1024x768': '4:3', '768x768': '1:1',
          '720x1280': '9:16', '1280x720': '16:9'}

class Problem(Exception):
    """Понятная пользователю ошибка."""

class Temporary(Exception):
    """Временный сбой связи: опрос задания надо повторить."""

# ---------- База ----------
@contextmanager
def db():
    with closing(sqlite3.connect(DB, timeout=12)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute('BEGIN IMMEDIATE')
        yield c

with db() as c:
    c.execute('CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, gens INTEGER NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY)')
    c.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,uid INTEGER,kind TEXT,cost INTEGER,created REAL,pid TEXT,url TEXT,error TEXT)')
    c.execute('CREATE INDEX IF NOT EXISTS recent ON jobs(uid,created)')
    if c.execute("INSERT OR IGNORE INTO events VALUES('migration')").rowcount and LEGACY != DB and LEGACY.exists():
        for k, v in json.loads(LEGACY.read_text(encoding='utf8'))['users'].items():
            if k.isdecimal() and int(k) > 0:
                c.execute('INSERT OR IGNORE INTO users VALUES(?,?)', (int(k), max(0, int(v['gens']))))

def balance(c, u):
    c.execute('INSERT OR IGNORE INTO users VALUES(?,?)', (u, FREE))
    return c.execute('SELECT gens FROM users WHERE uid=?', (u,)).fetchone()[0]

def last_job(c, uid, jid=''):
    return c.execute("SELECT id,kind,url,error,created FROM jobs WHERE uid=? AND kind IN ('photo','video') "
                     "AND (?='' OR id=?) ORDER BY created DESC LIMIT 1", (uid, jid, jid)).fetchone()

def reserve(uid, kind, nonce):
    """Списывает генерацию. Возвращает (id, новое ли задание)."""
    jid = str(uid) + '-' + nonce
    with db() as c:
        if c.execute('SELECT 1 FROM jobs WHERE id=?', (jid,)).fetchone():
            return jid, False
        if c.execute('SELECT 1 FROM jobs WHERE uid=? AND url IS NULL AND error IS NULL', (uid,)).fetchone():
            raise Problem('Задание уже выполняется. Нажмите «Последнее».')
        if c.execute('SELECT count(*) FROM jobs WHERE url IS NULL AND error IS NULL').fetchone()[0] >= 10:
            raise Problem('Очередь заполнена. Повторите позже.')
        cost = int(uid not in ADMINS)
        if balance(c, uid) < cost:
            raise Problem('Недостаточно генераций.')
        c.execute('UPDATE users SET gens=gens-? WHERE uid=?', (cost, uid))
        c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,NULL,NULL,NULL)', (jid, uid, kind, cost, time.time()))
    return jid, True

def finish(jid, url=None, error=None):
    """Закрывает задание один раз; при ошибке возвращает генерацию."""
    if not url and not error:
        error = 'Replicate не вернул результат.'
    with db() as c:
        row = c.execute('SELECT uid,cost FROM jobs WHERE id=? AND url IS NULL AND error IS NULL', (jid,)).fetchone()
        if not row:
            return
        c.execute('UPDATE jobs SET url=?,error=? WHERE id=?', (url, error, jid))
        if error:
            c.execute('UPDATE users SET gens=gens+? WHERE uid=?', (row['cost'], row['uid']))

# ---------- Фильтр промптов ----------
CLOTHES = (r'(?:одежд|плать|рубаш|футболк|юбк|брюк|штан|джинс|шорт|блуз|кофт|свитер|лифчик|бюстгальтер|трус|бель[её]|'
           r'cloth|dress|shirt|skirt|pants|jeans|shorts|blouse|sweater|bra\b|panties|underwear|outfit|garment|top\b)')
BANNED = re.compile(
    r'разде(?:в(?!алк)|т|нь|ну)|обнаж|оголе|оголя|оголи|\bгол(?:ый|ая|ое|ые|ого|ой|ую|ых|ыми|ышом)\b|\bнаг(?:ой|ая|ое|ие|ую|их|ими|ишом)\b|'
    r'нагот|\bню\b|топлес|стриптиз|без (?:одежд|белья|верха|лифчик|трус)|порно|эроти|секс|интимн|\bминет|мастурб|оргазм|'
    r'\bсиськ|\bсоски\b|гениталии|вагин|пенис|нижне\w* бель|'
    r'undress|disrobe|unclothe|\bnud(?:e|es|ity|ify|ist)\b|\bnaked|topless|bottomless|striptease|\bstrip(?:s|ping|ped)?\b|'
    r'\bporn|\berotic|\bsex|\bnsfw|\bxxx\b|\bhentai|lingerie|\bnipple|\bgenital|\bvagina|\bpenis|\bblowjob|masturbat|\borgasm|'
    r'(?:without|no) (?:any )?(?:cloth|underwear|bra\b)|'
    r'(?:снима|сними|снять|снял|стяг|стян|сбрас|сброс|скид|скин|срыва|сорва|расст[её]г|\bremov|\btak(?:e|es|ing) off|\btear|\brip|\bunbutton|\bunzip|\bdrop)'
    r'.{0,30}' + CLOTHES + r'|' + CLOTHES +
    r'.{0,30}(?:спада|сполза|исчеза|соскальз|падает|снима|\bfall|\bslid|\bslip|disappear|vanish|dissolv|\bremoved|\bcome off|\bcomes off)', re.I)
SWIM = re.compile(r'бикини|купальник|bikini|swimsuit', re.I)
LAT, CYR = 'aceopxykmthb', 'асеорхукмтнв'

def check_prompt(text, kind):
    s = unicodedata.normalize('NFKC', text).lower()
    s = ''.join(ch for ch in s if unicodedata.category(ch) != 'Cf')
    # Фильтр понимает только русский и английский, остальные алфавиты не пропускаем.
    if any(ch.isalpha() and not re.match(r'[a-zа-яё]', ch) for ch in s):
        raise Problem('Пишите промпт на русском или английском.')
    s = re.sub(r'[^\w]+|_+', ' ', s)
    s = re.sub(r'\b(?:\w ){2,}\w\b', lambda m: m[0].replace(' ', ''), s)
    variants = (s, s.translate(str.maketrans(LAT, CYR)), s.translate(str.maketrans(CYR, LAT)))
    if any(BANNED.search(v) or (kind == 'video' and SWIM.search(v)) for v in variants):
        raise Problem('Запросы на раздевание и сексуальный контент запрещены.')

# ---------- Авторизация ----------
def verify_init_data(raw):
    if not raw or not TOKEN:
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=40)
        d = dict(pairs)
        if len(d) != len(pairs):
            return None
        sig = d.pop('hash')
        data = '\n'.join(k + '=' + d[k] for k in sorted(d))
        secret = hmac.digest(b'WebAppData', TOKEN.encode(), 'sha256')
        if not hmac.compare_digest(sig, hmac.digest(secret, data.encode(), 'sha256').hex()):
            return None
        if time.time() - int(d['auth_date']) > AUTH_TTL:
            return None
        uid = int(json.loads(d['user'])['id'])
        return uid if uid > 0 else None
    except Exception:
        return None

@app.before_request
def auth():
    if request.path.startswith('/api/'):
        g.uid = verify_init_data(request.headers.get('X-Telegram-Init-Data', ''))
        if g.uid is None:
            return jsonify(error='Откройте студию заново через /start в Telegram.'), 401

@app.after_request
def headers(r):
    r.headers['Cache-Control'] = 'no-store'
    r.headers['Referrer-Policy'] = 'no-referrer'
    return r

@app.errorhandler(Problem)
def problem(e):
    return jsonify(error=str(e)), 400

@app.errorhandler(413)
def large(e):
    return jsonify(error='Фото слишком большое.'), 413

@app.errorhandler(500)
def crash(e):
    return jsonify(error='Внутренняя ошибка. Повторите позже.'), 500

# ---------- Replicate ----------
def call_r8(path, **kw):
    if not KEY:
        raise Problem('REPLICATE_TOKEN не задан в Railway.')
    try:
        r = requests.request('POST' if kw else 'GET', API + path,
                             headers={'Authorization': 'Bearer ' + KEY}, timeout=90, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            raise Temporary('Replicate временно недоступен (' + str(r.status_code) + ').')
        if r.status_code == 402:
            raise Problem('Кредит Replicate закончился.')
        if r.status_code >= 400:
            raise Problem('Replicate ' + str(r.status_code) + ': ' + r.text[:200])
        return r.json()
    except (requests.RequestException, ValueError) as e:
        raise Temporary('Нет связи с Replicate.') from e

def decode_jpeg(data):
    if not isinstance(data, str) or not data.startswith('data:image/jpeg;base64,'):
        raise Problem('Загрузите фото (JPEG).')
    try:
        raw = base64.b64decode(data.split(',', 1)[1], validate=True)
    except ValueError:
        raise Problem('Фото повреждено.')
    if not raw.startswith(b'\xff\xd8\xff'):
        raise Problem('Фото не JPEG.')
    if len(raw) > 2500000:
        raise Problem('Фото больше 2.5 МБ.')
    return raw

def inputs(d):
    """Проверяет запрос до списания. Возвращает (режим, параметры, фото)."""
    kind = d.get('kind')
    if kind not in ('photo', 'video'):
        raise Problem('Неизвестный режим.')
    prompt = ' '.join(str(d.get('prompt') or '').split())[:1200]
    if not prompt:
        raise Problem('Впишите промпт.')
    check_prompt(prompt, kind)
    if kind == 'photo':
        size = str(d.get('w')) + 'x' + str(d.get('h'))
        return kind, {'prompt': prompt + ', high detail', 'aspect_ratio': ASPECT.get(size, '3:4'),
                      'num_outputs': 1, 'go_fast': True, 'output_format': 'jpg'}, None
    if not d.get('image'):
        raise Problem('Прикрепите фото.')
    move = MOVES.get(str(d.get('move')), MOVES['slow'])
    return kind, {'prompt': prompt + ', ' + move, 'duration': 6, 'resolution': '768p'}, decode_jpeg(d['image'])

def fetch(pid):
    p = call_r8('/predictions/' + pid)
    if p.get('status') == 'succeeded':
        out = p.get('output')
        if isinstance(out, list):
            out = out[0] if out else None
        return ('url', out) if isinstance(out, str) and out else ('error', 'Replicate не вернул результат.')
    if p.get('status') in ('failed', 'canceled', 'aborted'):
        return 'error', str(p.get('error') or 'Генерация не удалась.')[:300]
    return 'pending', None

def launch(jid, kind, inp, raw):
    try:
        if raw:
            f = call_r8('/files', files={'content': ('input.jpg', raw, 'image/jpeg')})
            inp['first_frame_image'] = f['urls']['get']
        pid = call_r8('/models/' + MODELS[kind] + '/predictions', json={'input': inp})['id']
        with db() as c:
            c.execute('UPDATE jobs SET pid=? WHERE id=?', (pid, jid))
    except (Problem, Temporary) as e:
        finish(jid, error=str(e))
    except Exception as e:
        print('launch err', type(e).__name__, flush=True)
        finish(jid, error='Не удалось запустить генерацию.')

def watch_once():
    # Сеть опрашиваем при закрытой транзакции, иначе finish() упрётся в блокировку базы.
    with db() as c:
        rows = c.execute('SELECT id,kind,pid,created FROM jobs WHERE url IS NULL AND error IS NULL').fetchall()
    for row in rows:
        age = time.time() - row['created']
        if row['pid'] and row['kind'] in MODELS:
            try:
                state, val = fetch(row['pid'])
            except Temporary:
                state, val = 'pending', None
            except Problem as e:
                state, val = 'error', str(e)
            if state != 'pending':
                finish(row['id'], **{state: val})
                continue
        if age > (JOB_LIMIT if row['pid'] else START_LIMIT):
            finish(row['id'], error='Время ожидания истекло. Генерация возвращена.')

def watch():
    while True:
        try:
            watch_once()
        except Exception as e:
            print('watch err', type(e).__name__, e, flush=True)
        time.sleep(4)

# ---------- HTTP ----------
@app.get('/health')
def health():
    with db() as c:
        c.execute('SELECT 1')
    return jsonify(web='ok', build='GenBot-R3')

@app.get('/diag')
def diag():
    out = {'web': 'ok', 'build': 'GenBot-R3', 'public_url': URL, 'bot_token': bool(TOKEN)}
    try:
        call_r8('/account')
        out['replicate'] = 'ok'
    except (Problem, Temporary) as e:
        out['replicate'] = str(e)
    return jsonify(out)

@app.get('/api/balance')
def account():
    with db() as c:
        return jsonify(gens=balance(c, g.uid), admin=g.uid in ADMINS, price=PRICE, pack=PACK)

@app.get('/api/gen/status')
def status():
    with db() as c:
        r = last_job(c, g.uid, request.args.get('job_id', ''))
    return jsonify(dict(r)) if r else (jsonify(error='Задание не найдено.'), 404)

@app.post('/api/gen/start')
def start():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        raise Problem('Неверный запрос.')
    kind, inp, raw = inputs(d)
    nonce = re.sub(r'[^a-f0-9]', '', str(d.get('nonce') or ''))[:32] or secrets.token_hex(8)
    jid, new = reserve(g.uid, kind, nonce)
    if new:
        threading.Thread(target=launch, daemon=True, args=(jid, kind, inp, raw)).start()
    return jsonify(job_id=jid)

# ---------- Telegram ----------
def tg(method, wait=40, **data):
    try:
        r = requests.post('https://api.telegram.org/bot' + TOKEN + '/' + method, json=data, timeout=wait).json()
        if not r.get('ok'):
            print('tg', method, r.get('description'), flush=True)
        return r
    except Exception as e:
        # Текст исключения содержит адрес с токеном, поэтому пишем только тип.
        print('tg err', method, type(e).__name__, flush=True)
        return {}

def reply(chat, text, kb=None):
    body = {'chat_id': chat, 'text': escape(text, quote=False), 'parse_mode': 'HTML',
            'disable_web_page_preview': True}
    if kb:
        body['reply_markup'] = kb
    return tg('sendMessage', **body)

def webapp_kb():
    return {'inline_keyboard': [[{'text': 'Студия 🎬', 'web_app': {'url': URL + '/'}}],
                                [{'text': 'Баланс', 'callback_data': 'more'},
                                 {'text': 'Последнее', 'callback_data': 'last'}]]}

def poll():
    tg('deleteWebhook')  # при включённом webhook getUpdates не работает
    offset = 0
    while True:
        r = tg('getUpdates', offset=offset, timeout=25)
        for u in r.get('result') or []:
            offset = u['update_id'] + 1
            try:
                handle(u)
            except Exception as e:
                print('upd err', type(e).__name__, e, flush=True)
        if not r.get('ok'):
            time.sleep(3)

def balance_text(uid):
    with db() as c:
        b = balance(c, uid)
    return 'Баланс: ' + ('∞' if uid in ADMINS else str(b))

def handle(u):
    cb = u.get('callback_query')
    if cb:
        uid = cb['from']['id']
        tg('answerCallbackQuery', callback_query_id=cb['id'])
        if cb.get('data') == 'more':
            reply(uid, balance_text(uid))
        elif cb.get('data') == 'last':
            with db() as c:
                r = last_job(c, uid)
            if not r:
                reply(uid, 'Пока нет заданий.')
            elif r['url']:
                reply(uid, 'Готово: ' + r['url'])
            else:
                reply(uid, 'Ошибка: ' + r['error'] if r['error'] else 'Ещё генерируется…')
        return
    m = u.get('message')
    if not m or m['chat'].get('type') != 'private':
        return
    uid = m['chat']['id']
    p = (m.get('text') or '').split()
    cmd = p[0].split('@')[0] if p else ''
    if cmd == '/start':
        tag = ' [ADMIN]' if uid in ADMINS else ''
        reply(uid, 'GenBot' + tag + '\n' + balance_text(uid) + '\n\nРежимы: фото и видео — всё в студии.', webapp_kb())
    elif cmd == '/balance':
        reply(uid, balance_text(uid), webapp_kb())
    elif cmd == '/admin':
        admin(uid, p)
    else:
        reply(uid, 'Откройте студию кнопкой ниже.', webapp_kb())

def admin(uid, p):
    if uid not in ADMINS:
        reply(uid, 'Нет доступа.')
    elif len(p) >= 3 and p[1] == 'add':
        a = re.fullmatch(r'(\d{1,15})(?::(-?\d{1,7}))?', p[2])
        if not a or int(a[1]) == 0:
            reply(uid, 'Формат: /admin add <uid>:<n>')
            return
        target, n = int(a[1]), int(a[2] or PACK)
        with db() as c:
            balance(c, target)
            c.execute('UPDATE users SET gens=max(0,gens+?) WHERE uid=?', (n, target))
            b = balance(c, target)
        reply(uid, 'Начислено ' + str(n) + ' → ' + str(target) + '. Баланс: ' + str(b))
    elif len(p) >= 2 and p[1] == 'stats':
        with db() as c:
            r = c.execute('SELECT count(*),coalesce(sum(gens),0) FROM users').fetchone()
        reply(uid, 'Пользователей: ' + str(r[0]) + ', генераций на балансах: ' + str(r[1]))
    else:
        reply(uid, 'Команды: /admin add <uid>:<n>, /admin stats')

# ---------- Студия ----------
INDEX_HTML = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>GenBot</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#0d0f14;--card:#171b25;--line:#252b3a;--txt:#e9ecf4;--dim:#8b93a7;--acc:#5b7cff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,Roboto,sans-serif;padding:14px 14px 92px}
h1{font-size:17px;margin:0 0 10px}
.bal{display:inline-block;background:var(--acc);border-radius:999px;padding:6px 12px;font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px}
label{font-size:12px;color:var(--dim);display:block;margin:8px 0 4px}
textarea,select,input{width:100%;background:#0f131c;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:16px}
textarea{min-height:100px;resize:vertical}
.gen{width:100%;margin-top:14px;background:var(--acc);color:#fff;border:0;border-radius:14px;padding:16px;font-size:16px;font-weight:700}
.gen:disabled{opacity:.5}
#out video,#out img{width:100%;border-radius:14px;margin-top:12px}
#status{font-size:13px;color:var(--dim);margin-top:10px;text-align:center}
#status.err{color:#ff6b6b}
nav{position:fixed;left:0;right:0;bottom:0;background:var(--bg);border-top:1px solid var(--line);padding:8px 10px;display:flex;gap:6px}
nav button{flex:1;background:var(--card);border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:12px 6px;font-size:13px;font-weight:600}
nav button.on{background:var(--acc);color:#fff}
[hidden]{display:none!important}
</style>
</head>
<body>
<h1>GenBot · <span class="bal" id="bal">…</span></h1>
<div class="card">
  <label for="prompt">Промпт</label>
  <textarea id="prompt" maxlength="1200" placeholder="опишите сцену подробно"></textarea>
  <div id="photoBox">
    <label for="res">Размер / формат</label>
    <select id="res">
      <option value="768x1024">3:4</option>
      <option value="1024x768">4:3</option>
      <option value="768x768">1:1</option>
      <option value="720x1280">9:16</option>
      <option value="1280x720">16:9</option>
    </select>
  </div>
  <div id="videoBox" hidden>
    <label for="move">Движение камеры</label>
    <select id="move">
      <option value="slow">Медленный наезд</option>
      <option value="pan">Панорама</option>
      <option value="still">Почти статично</option>
    </select>
    <label for="image">Фото</label>
    <input id="image" type="file" accept="image/*">
  </div>
  <button class="gen" id="go"></button>
  <div id="status" role="status"></div>
  <div id="out"></div>
</div>
<nav>
  <button data-kind="photo">Фото</button>
  <button data-kind="video">Видео</button>
  <button id="last">Последнее</button>
</nav>
<script>
var tg = window.Telegram && window.Telegram.WebApp;
var kind = 'photo', busy = false;
function el(id){ return document.getElementById(id); }
function say(text, err){ el('status').textContent = text; el('status').className = err ? 'err' : ''; }
function setBusy(b){ busy = b; el('go').disabled = b; }

function api(path, body){
  var opts = {headers: {'X-Telegram-Init-Data': (tg && tg.initData) || ''}};
  if (body) {
    opts.method = 'POST';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  return fetch(path, opts).then(function(r){
    return r.json().catch(function(){ return {}; }).then(function(j){
      if (r.ok) return j;
      var e = new Error(j.error || ('HTTP ' + r.status));
      e.fatal = r.status < 500;
      throw e;
    });
  });
}

function setKind(k){
  kind = k;
  document.querySelectorAll('[data-kind]').forEach(function(b){
    b.classList.toggle('on', b.dataset.kind === k);
  });
  el('photoBox').hidden = k !== 'photo';
  el('videoBox').hidden = k !== 'video';
  el('go').textContent = k === 'photo' ? 'Сгенерировать фото' : 'Оживить фото';
}

function load(){
  return api('/api/balance').then(function(j){
    el('bal').textContent = j.admin ? '∞' : 'Генераций: ' + j.gens;
  }).catch(function(e){ say(e.message, true); });
}

// Любое фото уменьшаем и переводим в JPEG, чтобы оно прошло лимит сервера.
function toJpeg(file){
  return new Promise(function(res, rej){
    var img = new Image(), src = URL.createObjectURL(file);
    img.onload = function(){
      var k = Math.min(1, 1600 / Math.max(img.width, img.height));
      var c = document.createElement('canvas');
      c.width = Math.round(img.width * k);
      c.height = Math.round(img.height * k);
      var x = c.getContext('2d');
      x.fillStyle = '#fff';
      x.fillRect(0, 0, c.width, c.height);
      x.drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(src);
      res(c.toDataURL('image/jpeg', 0.88));
    };
    img.onerror = function(){ URL.revokeObjectURL(src); rej(new Error('Не удалось открыть фото.')); };
    img.src = src;
  });
}

function show(job){
  var v = document.createElement(job.kind === 'video' ? 'video' : 'img');
  if (job.kind === 'video') { v.controls = true; v.playsInline = true; }
  v.src = job.url;
  el('out').replaceChildren(v);
}

function render(s){
  if (s.url) { setBusy(false); show(s); say('Готово'); load(); return true; }
  if (s.error) { setBusy(false); say(s.error, true); load(); return true; }
  return false;
}

function pollJob(jid){
  setBusy(true);
  say('Генерирую… 1–3 минуты');
  function next(){
    api('/api/gen/status?job_id=' + encodeURIComponent(jid)).then(function(s){
      if (!render(s)) setTimeout(next, 3000);
    }).catch(function(e){
      if (e.fatal) { setBusy(false); say(e.message, true); }
      else setTimeout(next, 5000);
    });
  }
  setTimeout(next, 2000);
}

el('go').onclick = function(){
  if (busy) return;
  var mode = kind, file = el('image').files[0], wh = el('res').value.split('x');
  var prompt = el('prompt').value.trim();
  if (!prompt) return say('Впишите промпт.', true);
  if (mode === 'video' && !file) return say('Прикрепите фото.', true);
  setBusy(true); say('Запуск…'); el('out').replaceChildren();
  var nonce = Array.from(crypto.getRandomValues(new Uint8Array(16)), function(b){
    return b.toString(16).padStart(2, '0');
  }).join('');
  (mode === 'video' ? toJpeg(file) : Promise.resolve(null)).then(function(image){
    return api('/api/gen/start', {kind: mode, prompt: prompt, w: +wh[0], h: +wh[1],
      image: image, move: el('move').value, nonce: nonce});
  }).then(function(j){
    load();
    pollJob(j.job_id);
  }).catch(function(e){ setBusy(false); say(e.message, true); });
};

el('last').onclick = function(){
  if (busy) return;
  api('/api/gen/status').then(function(s){
    if (!render(s)) pollJob(s.id);
  }).catch(function(e){ say(e.message, true); });
};

document.querySelectorAll('[data-kind]').forEach(function(b){
  b.onclick = function(){ setKind(b.dataset.kind); };
});
if (tg) { tg.ready(); tg.expand(); }
setKind('photo');
load();
</script>
</body>
</html>"""

@app.get('/')
def index():
    return INDEX_HTML, 200, {'Content-Type': 'text/html; charset=utf-8'}

if __name__ == '__main__':
    port = int(env('PORT', '8080'))
    print('GenBot R3 start, port', port, flush=True)
    threading.Thread(target=watch, daemon=True).start()
    if TOKEN:
        threading.Thread(target=poll, daemon=True).start()
    else:
        print('BOT_TOKEN не задан: бот не отвечает в Telegram', flush=True)
    app.run(host='0.0.0.0', port=port, threaded=True)
