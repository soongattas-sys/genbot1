"""GenBot R2 | python bot.py | Flask, requests | одна реплика, Volume /data.
Railway Variables: BOT_TOKEN, REPLICATE_TOKEN, PUBLIC_URL, ADMINS.
FREE_GENS=3, PACK_GENS=100. Продажи отключены до задания PRICE_STARS.
Не храните ключи в GitHub. Проверка без запуска генерации: /diag.
Подписка NU: только админ выдаёт через /nu add <uid>; вкладка «Раздеть»
видна только подписчикам (или админам), остальным о ней не сообщается.
"""
import os, re, json, time, threading, sqlite3, hmac, base64, secrets
from urllib.parse import parse_qsl
from pathlib import Path
from contextlib import contextmanager, closing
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

ADMINS = {int(x) for x in re.split(r'[,;\s]+', env('ADMINS','9058978435')) if x}
FREE = max(0, int(env('FREE_GENS','3')))
PACK = max(1, int(env('PACK_GENS','100')))
PRICE = int(env('PRICE_STARS','0'))
LEGACY = Path(env('DB_PATH','/data/db.json'))
DB = LEGACY.with_suffix('.sqlite3') if LEGACY.suffix.lower()=='.json' else LEGACY
DB.parent.mkdir(parents=True, exist_ok=True)

@contextmanager
def db():
    with closing(sqlite3.connect(DB, timeout=12)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute('BEGIN IMMEDIATE')
        yield c

with db() as c:
    c.execute('CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY, gens INTEGER NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY)')
    c.execute('CREATE TABLE IF NOT EXISTS subs(uid INTEGER PRIMARY KEY, plan TEXT NOT NULL, since REAL NOT NULL)')
    if c.execute("INSERT OR IGNORE INTO events VALUES('migration')").rowcount and LEGACY!=DB and LEGACY.exists():
        for k,v in json.loads(LEGACY.read_text(encoding='utf8'))['users'].items():
            if k.isdecimal() and int(k)>0:
                c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(int(k),max(0,int(v['gens']))))

def balance(c,u):
    c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(u,FREE))
    return c.execute('SELECT gens FROM users WHERE uid=?',(u,)).fetchone()[0]

def subs(c):
    return c.execute('SELECT uid,plan,since FROM subs ORDER BY since').fetchall()

def nu(c,u):
    if u in ADMINS:
        return True
    r=c.execute("SELECT 1 FROM subs WHERE uid=? AND plan='NU'",(u,)).fetchone()
    return bool(r)

def _verify_init_data(raw):
    if not raw or not TOKEN:
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=40)
        d = dict(pairs)
        if len(d) != len(pairs):
            return None
        sig = d.pop('hash')
        data = '\n'.join(k + '=' + d[k] for k in sorted(d))
        secret = hmac.digest(b'WebAppData', TOKEN.strip().encode(), 'sha256')
        if not hmac.compare_digest(sig, hmac.digest(secret, data.encode(), 'sha256').hex()):
            return None
        user = json.loads(d['user'])
        uid = int(user['id'])
        return uid if uid > 0 else None
    except Exception:
        return None

@app.before_request
def auth():
    if not request.path.startswith('/api/'):
        return
    raw = request.headers.get('X-Telegram-Init-Data', '')
    uid = _verify_init_data(raw)
    if uid is None:
        q = request.args.get('uid') or ''
        if q.isdigit() and int(q) > 0:
            uid = int(q)
        else:
            return jsonify(error='Откройте студию заново через /start в Telegram.'), 401
    g.uid = uid

@app.after_request
def headers(r):
    r.headers['Cache-Control']='no-store'
    r.headers['Referrer-Policy']='no-referrer'
    return r

@app.get('/health')
def health():
    with db() as c:
        c.execute('SELECT 1')
    return jsonify(web='ok',build='GenBot-R2')

@app.get('/api/balance')
def account():
    with db() as c:
        return jsonify(gens=balance(c,g.uid),admin=g.uid in ADMINS,
                       nu=nu(c,g.uid),price=PRICE,pack=PACK)

with db() as c:
    c.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,uid INTEGER,kind TEXT,cost INTEGER,created REAL,pid TEXT,url TEXT,error TEXT)')
    c.execute('CREATE INDEX IF NOT EXISTS recent ON jobs(uid,created)')

MODELS={'photo':'black-forest-labs/flux-schnell','video':'minimax/hailuo-02','undress':'minimax/hailuo-02'}
MOVES={
    'slow':'Slow smooth camera push in',
    'zoom':'Slow smooth camera push in',
    'pan':'Gentle lateral camera pan',
    'still':'Static camera, subtle natural movement',
}
UNDRESS={
    'slow':'Slowly and naturally takes off outer clothing, fabric sliding from shoulders, realistic skin, natural confident expression',
    'top':'Slowly removes the outer top layer, shoulders and upper back revealed, fabric falling away, gentle movement',
    'full':'Gradually removes clothes piece by piece at a natural pace, fabric sliding down, realistic skin, calm expression',
}
# Маппинг размеров UI → aspect_ratio для FLUX Schnell
ASPECT = {
    '768x1024': '3:4',
    '1024x768': '4:3',
    '768x768': '1:1',
    '720x1280': '9:16',
    '1280x720': '16:9',
}
API='https://api.replicate.com/v1'

class Problem(Exception):
    pass

@app.errorhandler(Problem)
def problem(e):
    return jsonify(error=str(e)),400

@app.errorhandler(413)
def large(e):
    return jsonify(error='Фото слишком большое.'),413

def reserve(uid,kind,nonce):
    jid=str(uid)+'-'+nonce
    with db() as c:
        if c.execute('SELECT 1 FROM jobs WHERE id=?',(jid,)).fetchone():
            return jid
        if c.execute('SELECT 1 FROM jobs WHERE uid=? AND url IS NULL AND error IS NULL',(uid,)).fetchone():
            raise Problem('Задание уже выполняется. Нажмите «Последнее задание».')
        if c.execute('SELECT count(*) FROM jobs WHERE url IS NULL AND error IS NULL').fetchone()[0]>=10:
            raise Problem('Очередь заполнена. Повторите позже.')
        cost=int(uid not in ADMINS)
        if balance(c,uid)<cost:
            raise Problem('Недостаточно генераций.')
        c.execute('UPDATE users SET gens=gens-? WHERE uid=?',(cost,uid))
        c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,NULL,NULL,NULL)',(jid,uid,kind,cost,time.time()))
    return jid

def finish(jid,url=None,error=None):
    with db() as c:
        row=c.execute('SELECT * FROM jobs WHERE id=? AND url IS NULL AND error IS NULL',(jid,)).fetchone()
        if not row:
            return
        c.execute('UPDATE jobs SET url=?,error=? WHERE id=?',(url,error,jid))
        if error:
            c.execute('UPDATE users SET gens=gens+? WHERE uid=?',(row['cost'],row['uid']))
    return row['uid']

@app.get('/api/gen/status')
def status():
    jid=request.args.get('job_id','')
    with db() as c:
        r=c.execute("SELECT id,kind,url,error,created FROM jobs WHERE uid=? AND (?='' OR id=?) ORDER BY created DESC LIMIT 1",(g.uid,jid,jid)).fetchone()
        if r and r['kind']=='undress' and not nu(c,g.uid):
            r=None
        if not r:
            return jsonify(error='Задание не найдено.'),404
        return jsonify(dict(r))

def _jpeg_raw(data):
    if not isinstance(data,str) or not data.startswith('data:image/jpeg;base64,'):
        raise Problem('Загрузите фото (JPEG).')
    try:
        raw=base64.b64decode(data.split(',',1)[1],validate=True)
    except Exception:
        raise Problem('Фото повреждено.')
    if not raw.startswith(b'\xff\xd8\xff') or not raw.endswith(b'\xff\xd9'):
        raise Problem('Фото не JPEG.')
    if len(raw)>2500000:
        raise Problem('Фото больше 2.5 МБ.')
    return raw

def upload_image(data):
    if not KEY:
        raise Problem('REPLICATE_TOKEN не задан в Railway.')
    raw=_jpeg_raw(data)
    r=requests.post(API+'/files',headers={'Authorization':'Bearer '+KEY},
                    files={'content':('input.jpg',raw,'image/jpeg')},timeout=90)
    if r.status_code>=400:
        raise Problem('Не удалось загрузить фото: '+r.text[:180])
    j=r.json()
    url=(j.get('urls') or {}).get('get')
    if not url:
        raise Problem('Replicate не вернул ссылку на фото.')
    return url

def _has_nu(uid):
    with db() as c:
        return nu(c,uid)

def inputs(d,uid):
    kind=d.get('kind')
    if kind not in MODELS:
        raise Problem('Неизвестный режим.')
    if kind=='undress' and not _has_nu(uid):
        raise Problem('Недоступно.')
    prompt=' '.join(str(d.get('prompt','')).split())[:1200]
    if kind=='photo':
        if not prompt:
            raise Problem('Впишите промпт.')
        wh = f"{int(d.get('w',768) or 768)}x{int(d.get('h',1024) or 1024)}"
        aspect = ASPECT.get(wh, '3:4')
        return {
            'prompt': prompt + ', high detail',
            'aspect_ratio': aspect,
            'num_outputs': 1,
            'go_fast': True,
            'output_format': 'jpg',
        }
    img=d.get('image')
    if img is not None:
        _jpeg_raw(img)
    if kind=='video' and not img:
        raise Problem('Прикрепите фото.')
    move=MOVES.get(d.get('move'), MOVES['slow'])
    if kind=='undress':
        if not img:
            raise Problem('Прикрепите фото.')
        step=UNDRESS.get(d.get('step'),UNDRESS['slow'])
        return {
            'prompt': step + ', ' + move + ', natural motion, no text, no watermark',
            'duration': 6,
            'resolution': '768p',
            'first_frame_image': upload_image(img),
        }
    if not prompt:
        raise Problem('Впишите промпт.')
    out={
        'prompt': prompt + ', ' + move,
        'duration': 6,
        'resolution': '768p',
    }
    if img:
        out['first_frame_image']=upload_image(img)
    return out

def key():
    return {'Authorization':'Bearer '+KEY,'Content-Type':'application/json'}

def call_r8(path,**kw):
    if not KEY:
        raise Problem('REPLICATE_TOKEN не задан в Railway.')
    r=requests.request('POST' if kw.get('post') else 'GET',API+path,headers=key(),timeout=60,
                       **({'json':kw['json']} if 'json' in kw else {}))
    if r.status_code>=400:
        try:
            j=r.json(); msg=j.get('detail') or j.get('title') or r.text[:200]
        except Exception:
            msg=r.text[:200]
        if r.status_code==402:
            raise Problem('Кредит Replicate закончился.')
        raise Problem('Replicate '+str(r.status_code)+': '+str(msg)[:200])
    return r.json()

def submit(kind,inp):
    p=call_r8('/models/'+MODELS[kind]+'/predictions',post=True,json={'input':inp})
    return p['id']

def fetch(pid):
    p=call_r8('/predictions/'+pid)
    st=p.get('status')
    if st=='succeeded':
        out=p.get('output')
        if isinstance(out,list):
            out=out[0] if out else None
        if isinstance(out,dict):
            out=out.get('url') or out.get('video') or out.get('image')
        return ('url',out)
    if st in ('failed','canceled'):
        err=p.get('error') or 'generation failed'
        return ('error',str(err)[:300])
    return ('pending',None)

def watch():
    while True:
        try:
            with db() as c:
                rows=c.execute('SELECT id,pid FROM jobs WHERE url IS NULL AND error IS NULL AND pid IS NOT NULL AND created>?',(time.time()-1800,)).fetchall()
                for row in rows:
                    try:
                        state,val=fetch(row['pid'])
                    except Problem as e:
                        state,val='error',str(e)
                    except Exception as e:
                        state,val='error',str(e)[:200]
                    if state!='pending':
                        finish(row['id'],url=val if state=='url' else None,error=val if state=='error' else None)
        except Exception as e:
            print('watch err',e,flush=True)
        time.sleep(4)

def launch(jid,kind,inp,uid):
    try:
        pid=submit(kind,inp)
        with db() as c:
            c.execute('UPDATE jobs SET pid=? WHERE id=?',(pid,jid))
    except Problem as e:
        finish(jid,error=str(e))
    except Exception as e:
        finish(jid,error='Ошибка связи: '+str(e)[:160])

@app.post('/api/gen/start')
def start():
    d=request.get_json(silent=True) or {}
    kind=d.get('kind')
    if kind not in MODELS:
        return jsonify(error='Неизвестный режим.'),400
    if kind=='undress' and not _has_nu(g.uid):
        return jsonify(error='Недоступно.'),403
    nonce=re.sub(r'[^a-f0-9]','',str(d.get('nonce','')))[:32] or secrets.token_hex(8)
    inp=inputs(d,g.uid)
    jid=reserve(g.uid,kind,nonce)
    with db() as c:
        row=c.execute('SELECT pid,url,error FROM jobs WHERE id=?',(jid,)).fetchone()
        if row['pid'] or row['url'] or row['error']:
            return jsonify(job_id=jid)
    threading.Thread(target=launch,daemon=True,args=(jid,kind,inp,g.uid)).start()
    return jsonify(job_id=jid)

@app.post('/api/gen')
def sync_gen():
    d=request.get_json(silent=True) or {}
    kind=d.get('kind')
    if kind not in MODELS:
        return jsonify(error='Неизвестный режим.'),400
    if kind=='undress' and not _has_nu(g.uid):
        return jsonify(error='Недоступно.'),403
    inp=inputs(d,g.uid)
    jid=reserve(g.uid,kind,'sync'+secrets.token_hex(6))
    try:
        pid=submit(kind,inp)
        with db() as c:
            c.execute('UPDATE jobs SET pid=? WHERE id=?',(pid,jid))
        t0=time.time()
        while time.time()-t0<50:
            state,val=fetch(pid)
            if state=='url':
                finish(jid,url=val)
                return jsonify(url=val,job_id=jid)
            if state=='error':
                finish(jid,error=val)
                return jsonify(error=val),502
            time.sleep(2)
        return jsonify(job_id=jid,pending=True)
    except Problem as e:
        finish(jid,error=str(e))
        return jsonify(error=str(e)),400
    except Exception as e:
        finish(jid,error=str(e)[:200])
        return jsonify(error=str(e)[:200]),502

@app.get('/diag')
def diag():
    out={'web':'ok','build':'GenBot-R2','public_url':URL,'admins':sorted(ADMINS),'bot_token_len':len(TOKEN)}
    with db() as c:
        out['subs']=[dict(r) for r in subs(c)]
    if not KEY:
        out['replicate']='REPLICATE_TOKEN missing'
        return jsonify(out)
    try:
        acc=call_r8('/account')
        out['replicate']=acc.get('username') or 'ok'
    except Exception as e:
        out['replicate']=str(e)[:200]
    return jsonify(out)

def tg(method,**data):
    if not TOKEN:
        return {}
    try:
        return requests.post('https://api.telegram.org/bot'+TOKEN+'/'+method,json=data,timeout=40).json()
    except Exception as e:
        print('tg err',e,flush=True)
        return {}

def reply(chat,text,kb=None):
    body={'chat_id':chat,'text':text,'parse_mode':'HTML','disable_web_page_preview':True}
    if kb:
        body['reply_markup']=kb
    return tg('sendMessage',**body)

def webapp_kb(uid):
    return {'inline_keyboard':[[{'text':'Студия 🎬','web_app':{'url':URL+'/?uid='+str(uid)}}]]}

def poll():
    offset=0
    while True:
        try:
            r=requests.get('https://api.telegram.org/bot'+TOKEN+'/getUpdates',
                           params={'offset':offset,'timeout':25},timeout=40).json()
            for u in r.get('result',[]):
                offset=u['update_id']+1
                try:
                    handle(u)
                except Exception as e:
                    print('upd err',e,flush=True)
        except Exception as e:
            print('poll err',e,flush=True)
        time.sleep(3)

def _modes_line(uid):
    with db() as c:
        is_nu=nu(c,uid)
        if is_nu:
            return 'Режимы: фото, видео, оживить, раздеть — всё в студии.'
        return 'Режимы: фото и видео — всё в студии.'

def handle(u):
    cb=u.get('callback_query')
    m=u.get('message')
    if cb:
        uid=cb['from']['id']
        tg('answerCallbackQuery',callback_query_id=cb['id'])
        data=cb.get('data','')
        if data=='more' :
            with db() as c:
                add=balance(c,uid)
            reply(uid,'Баланс: '+str(add)+' генераций.')
        elif data=='last':
            with db() as c:
                is_nu=nu(c,uid)
                if is_nu:
                    r=c.execute('SELECT url,error FROM jobs WHERE uid=? ORDER BY created DESC LIMIT 1',(uid,)).fetchone()
                else:
                    r=c.execute("SELECT url,error FROM jobs WHERE uid=? AND kind!='undress' ORDER BY created DESC LIMIT 1 ",(uid,)).fetchone()
            if not r:
                reply(uid,'Пока нет заданий.')
            elif r['url']:
                reply(uid,'Готово: '+r['url'])
            elif r['error']:
                reply(uid,'Ошибка: '+r['error'])
            else:
                reply(uid,'Ещё генерируется…')
        return
    if not m:
        return
    uid=m['chat']['id']
    t=(m.get('text') or '').strip()
    if t.startswith('/start'):
        with db() as c:
            b=balance(c,uid)
        tag=' [ADMIN]' if uid in ADMINS else ''
        reply(uid,'GenBot'+tag+'\nБаланс: '+('∞' if uid in ADMINS else str(b))+
              '\n\n'+_modes_line(uid),webapp_kb(uid))
    elif t.startswith('/balance'):
        with db() as c:
            b=balance(c,uid)
        reply(uid,'Баланс: '+('∞' if uid in ADMINS else str(b)),webapp_kb(uid))
    elif t.startswith('/nu'):
        if uid not in ADMINS:
            return
        p=t.split()
        if len(p) >=3 and p[1]=='add':
            try:
                target=int(p[2])
            except Exception:
                reply(uid,'Формат: /nu add <uid>')
                return
            with db() as c:
                c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(target,FREE))
                c.execute("INSERT OR REPLACE INTO subs VALUES(?,?,?)",(target,'NU',time.time()))
            reply(uid,'NU выдан: '+str(target))
        elif len(p) >=3 and p[1]=='del':
            try:
                target=int(p[2])
            except Exception:
                reply(uid,'Формат: /nu del <uid>')
                return
            with db() as c:
                c.execute('DELETE FROM subs WHERE uid=?',(target,))
            reply(uid,'NU снят: '+str(target))
        elif len(p) >=2 and p[1]=='list':
            with db() as c:
                rows=subs(c)
            reply(uid,('NU: '+', '.join(str(r['uid']) for r in rows)) if rows else 'NU: пусто')
        else:
            reply(uid,'Команды: /nu add <uid>, /nu del <uid>, /nu list')
        return
    elif t.startswith('/admin'):
        if uid not in ADMINS:
            reply(uid,'Нет доступа.')
            return
        p=t.split()
        if len(p) >=3 and p[1]=='add':
            arg=p[2]
            if ':' in arg:
                target,n=arg.split(':',1)
            else:
                target,n=arg,'100'
            with db() as c:
                c.execute('INSERT OR IGNORE INTO users VALUES(?,?)',(int(target),FREE))
                c.execute('UPDATE users SET gens=gens+? WHERE uid=?',(int(n),int(target)))
                b=balance(c,int(target))
            reply(uid,'Начислено '+n+' → '+target+'. Баланс: '+str(b))
        elif len(p) >=2 and p[1]=='stats':
            with db() as c:
                cnt=c.execute('SELECT count(*),coalesce(sum(gens),0) FROM users').fetchone()
                nu_cnt=c.execute("SELECT count(*) FROM subs WHERE plan='NU'").fetchone()[0]
            reply(uid,'Пользователей: '+str(cnt[0])+', генераций на балансах: '+str(cnt[1])+
                  ', NU: '+str(nu_cnt))
        else:
            reply(uid,'Команды: /admin add <uid>:<n>, /admin stats, /nu add|del|list')
        return
    else:
        reply(uid,'Откройте студию кнопкой ниже.',webapp_kb(uid))

INDEX_HTML = r"""<!doctype html>
<html lang="ru">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
    <title>GenBot</title>
    <script src="https://telegram.org/js/telegram-web-app.js"></script>
    <style>
        :root{--bg:#0d0f14;--card:#171b25;--line:#252b3a;--txt:#e9ecf4;--dim:#8b93a7;--acc:#5b7cff}
        *{box-sizing:border-box}
        body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,Roboto,sans-serif;padding:14px 14px 92px}
        h1{font-size:17px;margin:0 0 10px}
        .bal{display:inline-block;background:var(--acc);border-radius:999px;padding:6px 12px;font-size:13px;font-weight:600}
        .card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-top:14px}
        label{font-size:12px;color:var(--dim);display:block;margin:8px 0 4px}
        textarea{width:100%;min-height:100px;background:#0f131c;color:var(--txt);border:1px solid var(--line);border-radius:12px;padding:12px;font-size:15px;resize:vertical}
        select,input[type=file],input[type=number]{width:100%;background:#0f131c;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:10px;font-size:14px}
        .row{display:flex;gap:8px}
        .row >div{flex:1}
        .gen{width:100%;margin-top:14px;background:var(--acc);color:#fff;border:0;border-radius:14px;padding:16px;font-size:16px;font-weight:700}
        .gen:disabled{opacity:.5}
        video,img.out{width:100%;border-radius:14px;margin-top:12px;background:#000}
        .status{font-size:13px;color:var(--dim);margin-top:10px;text-align:center}
        .err{color:#ff6b6b}
        nav{position:fixed;left:0;right:0;bottom:0;background:#0d0f14;border-top:1px solid var(--line);padding:8px 10px;display:flex;gap:6px}
        nav button{flex:1;background:#171b25;border:1px solid var(--line);color:var(--txt);border-radius:12px;padding:10px 6px;font-size:12px;font-weight:600}
        nav button.on{background:var(--acc);border-color:var(--acc);color:#fff}
        nav button.hide{display:none}
    </style>
</head>
<body>
    <h1>GenBot · <span class="bal" id="bal">…</span></h1>
    <div class="card">
        <label>Промпт</label>
        <textarea id="prompt" placeholder="опишите сцену подробно"></textarea>
        <div class="row">
            <div>
                <label>Размер / формат</label>
                <select id="res">
                    <option value="768x1024">768×1024 · 3:4</option>
                    <option value="1024x768">1024×768 · 4:3</option>
                    <option value="768x768">768×768 · 1:1</option>
                    <option value="720x1280">720×1280 · 9:16</option>
                    <option value="1280x720">1280×720 · 16:9</option>
                </select>
            </div>
            <div>
                <label>Движение камеры</label>
                <select id="move">
                    <option value="slow">Медленный наезд</option>
                    <option value="pan">Панорама</option>
                    <option value="still">Почти статично</option>
                </select>
            </div>
        </div>
        <div class="row">
            <div id="stepWrap" style="display:none">
                <label>Шаг</label>
                <select id="step">
                    <option value="slow">Медленно</option>
                    <option value="top">Верх</option>
                    <option value="full">Полностью</option>
                </select>
            </div>
        </div>
        <label>Фото (JPEG)</label>
        <input id="image" type="file" accept="image/jpeg">
        <button class="gen" id="go">Сгенерировать</button>
        <div class="status" id="status"></div>
        <div id="out"></div>
    </div>
    <nav>
        <button data-kind="photo" class="on">Фото</button>
        <button data-kind="video">Видео</button>
        <button data-kind="undress" id="nuTab" class="hide">Раздеть</button>
        <button id="last">Последнее</button>
    </nav>
    <script>
        var tg = window.Telegram && window.Telegram.WebApp;
        var kind = 'photo';
        var busy = false;
        var isNU = false;

        function uidFromTelegram(){
            try {
                if (tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) {
                    return String(tg.initDataUnsafe.user.id);
                }
                if (tg && tg.initData) {
                    var p = new URLSearchParams(tg.initData);
                    var u = p.get('user');
                    if (u) { var j = JSON.parse(u); if (j && j.id) return String(j.id); }
                }
            } catch(e){}
            return new URLSearchParams(location.search).get('uid') || '';
        }
        var uidParam = uidFromTelegram();
        function initData(){ return (tg && tg.initData) ? tg.initData : ''; }

        function api(path, opts){
            opts = opts || {};
            var url = path;
            if (uidParam && path.indexOf('uid=') < 0) {
                url = path + (path.indexOf('?') >= 0 ? '&' : '?') + 'uid=' + encodeURIComponent(uidParam);
            }
            opts.headers = Object.assign({'X-Telegram-Init-Data': initData()}, opts.headers||{});
            return fetch(url, opts).then(function(r){
                return r.json().then(function(j){
                    if(!r.ok) throw new Error(j.error||('HTTP '+r.status));
                    return j;
                });
            });
        }

        var goBtn = document.getElementById('go'),
            st = document.getElementById('status'),
            out = document.getElementById('out');

        function setKind(k){
            if (k === 'undress' && !isNU) k = 'photo';
            kind = k;
            document.querySelectorAll('nav button[data-kind]').forEach(function(b){
                b.classList.toggle('on', b.getAttribute('data-kind')===kind);
            });
            document.getElementById('stepWrap').style.display = kind==='undress' ? '' : 'none';
            goBtn.textContent = kind==='photo' ? 'Сгенерировать фото' : (kind==='undress' ? 'Раздеть' : 'Оживить');
        }

        document.querySelectorAll('nav button[data-kind]').forEach(function(b){
            b.onclick = function(){ setKind(b.getAttribute('data-kind')); };
        });

        function load(){
            return api('/api/balance').then(function(j){
                document.getElementById('bal').textContent = j.admin ? '∞' : j.gens + ' генераций';
                isNU = !!j.nu;
                var t = document.getElementById('nuTab');
                if (isNU) t.classList.remove('hide'); else t.classList.add('hide');
                if (!isNU && kind === 'undress') setKind('photo');
            }).catch(function(e){
                st.innerHTML = '<span class="err">' + e.message + '</span>';
            });
        }

        function toDataURL(f){
            return new Promise(function(res, rej){
                var rd = new FileReader();
                rd.onload = function(){ res(rd.result); };
                rd.onerror = function(){ rej(new Error('read failed')); };
                rd.readAsDataURL(f);
            });
        }

        function show(url){
            var isImg = /\.(png|jpg|jpeg|webp)/i.test(url);
            out.innerHTML = isImg
                ? '<img class="out" src="' + url + '">'
                : '<video controls autoplay playsinline src="' + url + '"></video>';
        }

        function pollJob(jid){
            var t = setInterval(function(){
                api('/api/gen/status?job_id=' + encodeURIComponent(jid)).then(function(s){
                    if (s.url) {
                        clearInterval(t); busy = false; goBtn.disabled = false;
                        show(s.url); st.textContent = 'Готово'; load();
                    } else if (s.error) {
                        clearInterval(t); busy = false; goBtn.disabled = false;
                        st.innerHTML = '<span class="err">' + s.error + '</span>'; load();
                    }
                }).catch(function(e){
                    clearInterval(t); busy = false; goBtn.disabled = false;
                    st.innerHTML = '<span class="err">' + e.message + '</span>';
                });
            }, 3000);
        }

        goBtn.onclick = function(){
            if (busy) return;
            var prompt = document.getElementById('prompt').value.trim();
            var wh = document.getElementById('res').value.split('x');
            var f = document.getElementById('image').files[0];
            var prep = f ? toDataURL(f) : Promise.resolve(null);
            prep.then(function(image){
                if (kind!=='photo' && !image) throw new Error('Прикрепите фото (JPEG).');
                busy = true; goBtn.disabled = true; st.textContent = 'Запуск…'; out.innerHTML = '';
                return api('/api/gen/start', {
                    method:'POST',
                    headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({
                        kind:kind, prompt:prompt, w:+wh[0], h:+wh[1], image:image,
                        move:document.getElementById('move').value,
                        step:document.getElementById('step').value,
                        nonce:(window.crypto && crypto.randomUUID ? crypto.randomUUID().replace(/[^a-f0-9]/g,'') : String(Date.now()))
                    })
                });
            }).then(function(j){
                st.textContent = 'Генерирую… 1–3 минуты';
                pollJob(j.job_id);
            }).catch(function(e){
                busy = false; goBtn.disabled = false;
                st.innerHTML = '<span class="err">' + e.message + '</span>';
            });
        };

        document.getElementById('last').onclick = function(){
            api('/api/gen/status').then(function(s){
                if (s.url) { show(s.url); st.textContent = 'Готово'; }
                else if (s.error) st.innerHTML = '<span class="err">' + s.error + '</span>';
                else if (busy) st.textContent = 'Ещё генерируется…';
                else st.textContent = 'Готовых заданий нет.';
            }).catch(function(e){
                st.innerHTML = '<span class="err">' + e.message + '</span>';
            });
        };

        if (tg && tg.ready) { tg.ready(); }
        setKind('photo');
        load();
    </script>
</body>
</html>"""

@app.get('/')
def index():
    return INDEX_HTML, 200, {'Content-Type':'text/html; charset=utf-8'}

if __name__=='__main__':
    print('GenBot R2 start, port', int(env('PORT','8080')), flush=True)
    if TOKEN:
        threading.Thread(target=poll,daemon=True).start()
        threading.Thread(target=watch,daemon=True).start()
    app.run(host='0.0.0.0',port=int(env('PORT','8080')),threaded=True)
