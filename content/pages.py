"""The phone-sized web pages. Static CSS / JS live in web/."""
import html, json, os, secrets, threading, time
import proxyctl
import urllib.parse
from urllib.parse import parse_qs

import ctx, tg, runenv, tgbot, sendq
from api import agent_line, api, draft_list, draft_version, hidden_for_agents, rows_json, wx_can_send
from ctx import INGEST_NOW, STATE, db


WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'web')

def _asset(name):
    with open(os.path.join(WEB, name), encoding='utf-8') as f:
        return f.read()

def drafts_html(drafts):
    if not drafts:
        return ''
    e = html.escape
    out = ['<div class="drafts"><h4 class="dh">建议回复 <span class="sub">agent 起草，复制、编辑、发送或忽略</span></h4>']
    for d in drafts:
        v = draft_version(d['body'])
        hid = f'<input type="hidden" name="id" value="{d["id"]}"><input type="hidden" name="v" value="{v}">'
        if tg.is_tg(d['chat']):
            send = (f'<form class="inline two send" method="post" action="/tg/send">{hid}'
                    f'<button class="pri" data-ask="再点一次：发给 {e(d["chat_name"])}">发送</button></form>')
        elif wx_can_send() and sendq.may_send(d['chat']):
            send = (f'<form class="inline two send" method="post" action="/wx/send">{hid}'
                    f'<button class="pri" data-ask="再点一次：用微信发给 {e(d["chat_name"])}">发送</button></form>')
        else:
            send = ''
        locked = not tg.is_tg(d['chat']) and wx_can_send() and not sendq.may_send(d['chat'])
        out.append(f'<div class="draft"><div class="sub">给 {e(d["chat_name"])}'
                   + (' · 不在可发送白名单，只能复制' if locked else '') + '</div>'
                   f'<div class="db">{e(d["body"])}</div>'
                   f'<form class="edit" method="post" action="/drafts/edit" hidden>{hid}</form>'
                   + (f'<div class="sub">{e(d["note"])}</div>' if d['note'] else '') +
                   f'<div class="da"><button class="pri" type="button" onclick="cpdraft(this)" data-t="{e(d["body"], quote=True)}">复制</button>'
                   + send +
                   '<button type="button" class="edb" onclick="eddraft(this)">编辑</button>'
                   f'<form class="inline two" method="post" action="/drafts/dismiss">'
                   f'<input type="hidden" name="id" value="{d["id"]}"><button data-ask="确认不再显示">忽略</button></form>'
                   f'<span class="sub" style="margin-left:8px">{fmt(d["created"])}</span></div></div>')
    return ''.join(out) + '</div>' + DRAFT_JS + TWO_JS

DRAFT_JS = '<script>' + _asset('drafts.js') + '</script>'

VIA_TEXT = {'allowlist': '白名单', 'approved': '你确认的', 'page': '网页直接发'}
SENDQ_TEXT = {'queued': '排队中', 'sending': '发送中', 'sent': '已发出', 'uncertain': '不确定', 'failed': '未发出'}

def sendq_html(chat=None):
    """Recent WeChat send jobs (last 24 hours), newest first. Finished ones can be closed (one, or all at once);
    closing only hides them here, the job record stays."""
    if not os.path.exists(sendq.PATH):
        return ''
    jobs = [j for j in sendq.recent(chat, 8, shown=True) if j['created'] > time.time() - 86400]
    if not jobs:
        return ''
    live = any(j['status'] in ('queued', 'sending') or (j['status'] == 'uncertain' and j['created'] > time.time() - sendq.LATE_SECS - 120)
               for j in jobs)
    hc = f'<input type="hidden" name="chat" value="{html.escape(chat, quote=True)}">' if chat else ''
    clear = ('<form class="inline" method="post" action="/wx/sendq/clear">' + hc +
             '<button type="submit">清空已结束</button></form>') if any(j['status'] in sendq.FINAL for j in jobs) else ''
    # home page, everything went out: one folded line (a <details>, works without JS); anything else opens it
    folded = chat is None and all(j['status'] == 'sent' for j in jobs)
    if folded:
        out = ['<details class="drafts sendq" id="sendq"><summary><span>微信发送 · 最近发出 '
               f'{len(jobs)} 条 <span class="sub more"></span></span>'
               '<form class="inline" method="post" action="/wx/sendq/clear"><button type="submit">清空</button></form></summary>']
    else:
        out = [f'<div class="drafts" id="sendq"{" data-live=1" if live else ""}><h4 class="dh">微信发送 <span class="sub">最近 24 小时</span>{clear}</h4>']
    for j in jobs:
        st = SENDQ_TEXT.get(j['status'], j['status'])
        if j['status'] == 'queued':
            st += f'（第 {j.get("position") or 1} 位）'
        if j['status'] == 'sending' and j.get('phase') == 'verifying':
            st += '（核对中）'
        cls = ' class="err"' if j['status'] in ('failed', 'uncertain') else ''
        shot = f' <a class="file" href="/wx/shot/{j["job_id"]}">截图</a>' if j.get('screenshot') else ''
        close = (f'<form class="inline" method="post" action="/wx/sendq/dismiss" style="float:right">'
                 f'<input type="hidden" name="id" value="{j["job_id"]}"><button type="submit" title="不再显示这条">关闭</button></form>'
                 ) if j['status'] in sendq.FINAL else ''
        what = (f'<div class="fname">📎 {html.escape(j["file_name"] or "")} <span class="sub">{fsize(j.get("file_size") or 0)}</span></div>'
                if j.get('kind') == 'file' else '')
        out.append(f'<div class="draft">{close}<div class="sub">给 {html.escape(j["chat_name"] or j["chat"])} · {fmt(j["created"])} · '
                   f'{VIA_TEXT.get(j["via"], "你确认的")}</div>' + what +
                   f'<div><b{cls}>{st}</b>{shot}</div>'
                   + (f'<div class="sub">{html.escape(j["note"])}</div>' if j.get('note') else '') + '</div>')
    return ''.join(out) + ('</details>' if folded else '</div>')

def fsize(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024


def can_compose(cid):
    """Chats the compose box is shown on: WeChat chats when this machine can send, Telegram chats the user has
    (not BotFather or the bot side of agent topics, not agent bot topics themselves)."""
    if not cid or tgbot.is_bot(cid) or cid in hidden_for_agents():
        return False
    if tg.is_tg(cid):
        if cid == 'tg:me':
            return True
        c = db()
        try:
            return bool(c.execute('select 1 from tg_dialogs where chat=?', (cid,)).fetchone())
        finally:
            c.close()
    return wx_can_send() and sendq.may_send(cid)

COMPOSE_NONCES = {}                 # nonce -> time used: a form submitted twice (double tap, resend) sends once

def nonce_fresh(n):
    """True the first time a compose form's nonce is seen."""
    now = time.time()
    for k, t in list(COMPOSE_NONCES.items()):
        if t < now - 86400:
            COMPOSE_NONCES.pop(k, None)
    if not n or n in COMPOSE_NONCES:
        return False
    COMPOSE_NONCES[n] = now
    return True

def nonce_release(n):
    """The send failed: the same form may be submitted again."""
    COMPOSE_NONCES.pop(n, None)

def compose_html(cid, name):
    if not can_compose(cid):
        return ''
    e = html.escape
    how = '立即发出' if tg.is_tg(cid) else '进入微信发送队列，核对会话标题后发出'
    # WeChat: a 📎 that picks files or photos (phones offer the photo library). Its own form, placed first so c and n
    # reach the server before the files (the server checks them before it reads a byte of a file).
    clip, fform = '', ''
    if not tg.is_tg(cid):
        fform = (f'<form id="wxfile" class="wxfile" method="post" action="/chat/send_file" enctype="multipart/form-data">'
                 f'<input type="hidden" name="c" value="{e(cid, quote=True)}"><input type="hidden" name="n" value="{secrets.token_hex(8)}"></form>')
        clip = (f'<label class="clip" title="发文件或图片给 {e(name, quote=True)}（进入微信发送队列）">'
                f'<input type="file" name="f" form="wxfile" multiple onchange="wxbFile(this)" aria-label="发文件或图片给 {e(name, quote=True)}">'
                '<span aria-hidden="true">📎</span></label>')
    return (fform + f'<form class="compose" method="post" action="/chat/send" onsubmit="return wxbCompose(this)" title="{how}">'
            f'<input type="hidden" name="c" value="{e(cid, quote=True)}"><input type="hidden" name="n" value="{secrets.token_hex(8)}">'
            + clip + f'<textarea name="text" rows="1" maxlength="{4096 if tg.is_tg(cid) else sendq.MAX_TEXT}" placeholder="发给 {e(name, quote=True)}"'
            f' aria-label="发给 {e(name, quote=True)}（{how}）" required></textarea>'
            f'<button class="pri">发送</button></form>'
            + COMPOSE_JS)

COMPOSE_JS = '<script>' + _asset('compose.js') + '</script>'

# ---------------- web ----------------
CSS = _asset('style.css')

AUTO_JS = '<script>' + _asset('auto.js') + '</script>'

def auto_toggle():
    return '<button type="button" class="tab2" id="autot" style="margin:0">自动刷新</button>'

LOAD_HTML = _asset('loading.html')
LIGHTBOX_JS = '<script>' + _asset('lightbox.js') + '</script>'

def page(title, body, auto=''):
    js = AUTO_JS.replace('__QUERY__', auto) if auto else ''
    if not body.lstrip().startswith('<div class="top'):
        # pages without a bar of their own (errors, results of a form): a back button all the same
        body = backbar('/', title, history=True) + body
    return (f'<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
            f'<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>{body}{js}</main>{LOAD_HTML}{LIGHTBOX_JS}</body></html>')

def fmt(ts):
    return time.strftime('%m-%d %H:%M', time.localtime(ts)) if ts else '-'

IK_TEXT = {'ok': '正常', 'deriving': '正在获取', 'none': '尚未获取',
           'no_images': '暂时无法获取：需要有一张已下载的图片来校验，收到并点开一张图后会自动完成'}

TWO_JS = '<script>' + _asset('two.js') + '</script>'

RELOAD_JS = '<script>setTimeout(function(){if(!window.__leaving)location.reload()},5000)</script>'

def _key_body(K):
    wx = runenv.wx_label()
    ik = IK_TEXT.get(ctx.IK.state, ctx.IK.state)
    svc = ''
    if runenv.LAZYCAT:
        svc = ' · 抓取服务：' + ('运行中' if K.capturer_alive() else '<b class="err">没有运行，请在懒猫里重启本应用</b>')
    status = f'{wx}密钥：<b>{"正常" if K.state == "ok" else "失效"}</b> · 图片密钥：{html.escape(ik)}{svc}'
    note = html.escape(K.capture_note or '等待中')
    if K.pending():
        if runenv.LAZYCAT:
            how = '请在云微信里退出登录，再重新扫码登录。登录的瞬间会自动取得密钥，这一页会自动刷新。'
        else:
            how = f'保持{wx}运行并登录，应用正在扫描进程取得密钥。'
        return (f'<div class="card"><p>{status}</p><p><b>正在抓取</b>：{how}</p><p class="na">进度：{note}</p>'
                '<form method="post" action="/capture/cancel"><button>取消</button></form></div>' + RELOAD_JS)
    if K.state != 'ok':
        if runenv.LAZYCAT:
            steps = '<li>打开云微信，退出登录。</li><li>重新扫码登录。</li><li>登录的瞬间自动取得新密钥，不需要做别的。</li>'
        else:
            steps = f'<li>保持{wx}运行并登录。</li><li>点下面的按钮，应用会扫描{wx}进程取得密钥。</li>'
        return (f'<div class="card err"><p>{status}</p><p><b>暂时读不到新消息</b></p><ol>{steps}</ol>'
                f'<p class="na">进度：{note}</p>'
                '<form method="post" action="/capture/start"><button class="pri">开始抓取</button></form></div>' + RELOAD_JS)
    return (f'<div class="card"><p>{status}</p>'
            '<p class="na">一般不需要操作。只有云微信的数据被重建、密钥变了才用得上；平时密钥失效时，页面会自动提示并自动抓取。</p>'
            '<form class="two" method="post" action="/capture/start"><input type="hidden" name="force" value="1">'
            '<button data-ask="再点一次：开始等待，然后到云微信重新登录">重新获取密钥</button></form></div>' + TWO_JS)

def refresh_btn(to):
    return (f'<form class="inline" method="post" action="/refresh"><input type="hidden" name="to" value="{html.escape(to, quote=True)}">'
            '<button class="btn" type="submit" style="margin:0">刷新</button></form>')

OLDER_JS = '<script>' + _asset('older.js') + '</script>'
SYNC_JS = '<script>' + _asset('sync.js') + '</script>'
FOLD_JS = '<script>' + _asset('fold.js') + '</script>'

def snippet(text, q, width=70):
    """The text around the first match, with the match highlighted."""
    t = text or ''
    i = t.lower().find(q.lower()) if q else -1
    if i < 0:
        return html.escape(t[:120])
    a, b = max(0, i - width // 3), min(len(t), i + len(q) + width)
    return (('…' if a > 0 else '') + html.escape(t[a:i]) + '<mark>' + html.escape(t[i:i + len(q)]) + '</mark>'
            + html.escape(t[i + len(q):b]) + ('…' if b < len(t) else ''))

def tgsearch_page(q):
    out = [backbar('/tg', '搜 Telegram'), f'<form action="/tgsearch"><input name="q" value="{html.escape(q)}" placeholder="在 Telegram 里搜全部历史"></form>']
    if q.strip():
        try:
            hits = ctx.TGS.search_live(q, None, 50)
        except tg.TGError as e:
            out.append(f'<div class="err">{html.escape(e.msg)}' + (f'（{e.retry_after} 秒后再试）' if e.retry_after else '') + '</div>')
            hits = []
        else:
            out.append('<p class="sub">Telegram 全部历史里的命中（现查，没有存进库里）</p>')
        for r in hits:
            out.append(f'<a class="row" href="/chat?c={urllib.parse.quote(r["chat"])}" data-title="{html.escape(r["chat_name"], quote=True)}"><div>{snippet(r["text"], q)}</div>'
                       f'<div class="sub">{html.escape(r["chat_name"])} · {fmt(r["ts"])}' + (f' · {html.escape(r["sender"])}' if r['sender'] else '') + '</div></a>')
        if not hits and 'err' not in ''.join(out):
            out.append('<p class="sub">没有找到。</p>')
        elif len(hits) >= 50:
            out.append('<p class="sub">只显示最新的 50 条命中；关键词再具体一点会更准。</p>')
    return page('搜 Telegram', ''.join(out))

def search_html(q, source):
    """Chats whose name matches, then messages whose text matches."""
    out = []
    chats = api('/api/chats', {'q': [q], 'source': [source], 'limit': ['8']}) if source == 'wechat' else []
    for r in chats:
        out.append(f'<a class="row" href="/chat?c={urllib.parse.quote(r["chat"])}" data-title="{html.escape(r["name"], quote=True)}"><div>{html.escape(r["name"])} <span class="sub">会话</span></div>'
                   f'<div class="sub">{fmt(r["last_ts"])} · {r["n"]} 条</div></a>')
    hits = api('/api/search', {'q': [q], 'source': [source], 'limit': ['50']})
    for r in hits:
        out.append(f'<a class="row" href="/chat?c={urllib.parse.quote(r["chat"])}&around={r["id"]}#m{r["id"]}" data-title="{html.escape(r["chat_name"], quote=True)}"><div>{snippet(r["text"], q)}</div>'
                   f'<div class="sub">{html.escape(r["chat_name"])} · {fmt(r["ts"])}</div></a>')
    if not out:
        out.append('<p class="sub">没有找到。</p>')
    elif len(hits) >= 50:
        out.append('<p class="sub">只显示最新的 50 条命中。</p>')
    return ''.join(out)

PINNED = ('tg:me', 'filehelper')    # Saved Messages, 文件传输助手: shown first in the page lists only

def pin_first(rows):
    """Display order only: nothing is stored and the API keeps its time order. sorted() is stable."""
    return sorted(rows, key=lambda r: 0 if r['chat'] in PINNED else 1)

def pin_tag(r):
    return ' <span class="sub">置顶</span>' if r['chat'] in PINNED else ''

def topbar(active):
    on = lambda k: ' class="on"' if active == k else ''
    return (f'<div class="top"><b>消息简报</b><span>{refresh_btn("/" if active == "wx" else "/tg")} <a class="btn" href="/settings">设置</a> <a class="btn" href="/keys">API key</a></span></div>'
            f'<div class="tabs"><a{on("wx")} href="/">微信</a><a{on("tg")} href="/tg">Telegram</a></div>')

def backbar(href, title='', extra='', history=False):
    """The sticky top bar of every page below a list: a big 「← 返回」 at the far left (44x44 at least, works inside
    in-app web views that have no back button of their own). history=True: go back in the tab's history when the
    previous page was one of ours, else to href."""
    hb = (' onclick="if(document.referrer.indexOf(location.origin+\'/\')===0&&history.length>1){history.back();return false}"'
          if history else '')
    t = f'<b class="bt">{html.escape(title)}</b>' if title else ''
    return (f'<div class="top bar"><a class="back" href="{html.escape(href, quote=True)}"{hb}>← 返回</a>{t}'
            + (f'<span>{extra}</span>' if extra else '') + '</div>')

def home(K, q):
    s = q.get('q', [''])[0]
    out = [backbar('/', '搜索结果') if s else topbar('wx'), f'<form><input name="q" value="{html.escape(s)}" placeholder="搜会话或消息"></form>']
    if K.state != 'ok' or K.pending():
        out.append('<a class="err" style="display:block" href="/settings">' + runenv.wx_label() +
                   '密钥有问题，读不到新消息 · 去设置处理 →</a>')
    if not s:
        out.append(drafts_html([d for d in draft_list() if not tg.is_tg(d['chat'])]))
        out.append(sendq_html())
    if K.state == 'ok' and STATE['error']:
        out.append(f'<div class="err">{html.escape(STATE["error"])}</div>')
    if s:
        out.append(search_html(s, 'wechat'))
    else:
        rows = api('/api/chats', {'source': ['wechat'], 'limit': ['200']})
        if not any(r['chat'] == 'filehelper' for r in rows):          # may be older than the 200 most recent chats
            rows += [r for r in api('/api/chats', {'q': ['filehelper'], 'source': ['wechat'], 'limit': ['5']}) if r['chat'] == 'filehelper']
        for r in pin_first(rows):
            out.append(f'<a class="row" href="/chat?c={html.escape(r["chat"])}" data-title="{html.escape(r["name"], quote=True)}"><div>{html.escape(r["name"])}{pin_tag(r)}</div>'
                       f'<div class="sub">{fmt(r["last_ts"])} · {r["n"]} 条</div></a>')
    out.append(f'<p class="sub">读取于 {fmt(STATE["last_ingest"])} · {auto_toggle()}</p>')
    return page('微信', ''.join(out), 'tab=wx')

TG_BG = {'running': False, 'error': ''}

RELOAD3_JS = '<script>setTimeout(function(){if(!window.__leaving)location.reload()},3000)</script>'

def _tg_refresh_bg():
    if TG_BG['running']:
        return
    TG_BG['running'] = True
    def go():
        try:
            ctx.TGS.dialogs(force=True); TG_BG['error'] = ''
        except tg.TGError as e:
            TG_BG['error'] = e.msg
        finally:
            TG_BG['running'] = False
    threading.Thread(target=go, daemon=True).start()

SYNC = {}                  # chat id -> {'running', 'at', 'error', 'retry_after'}
SYNC_LOCK = threading.Lock()

def start_sync(cid, force=False):
    """Read a Telegram chat in the background (at most one read per chat at a time)."""
    with SYNC_LOCK:
        st = SYNC.setdefault(cid, {'running': False, 'at': 0, 'error': '', 'retry_after': None})
        if st['running'] or (not force and time.time() - st['at'] < 5):
            return st
        st['running'] = True
    def go():
        try:
            ctx.TGS.fetch(cid, force=force)
            st['error'], st['retry_after'] = '', None
        except tg.TGError as e:
            st['error'], st['retry_after'] = e.msg, e.retry_after
        except Exception as e:
            st['error'], st['retry_after'] = str(e)[:120], None
        finally:
            st['at'] = time.time(); st['running'] = False
    threading.Thread(target=go, daemon=True).start()
    return st

def sync_part(q):
    """GET /sync (page only): start a background read if due, and return the messages stored after `after`."""
    cid = q.get('c', [''])[0]
    try:
        after = int(q.get('after', ['0'])[0] or 0)
    except ValueError:
        after = 0
    if tg.is_tg(cid):
        start_sync(cid, force=q.get('force', [''])[0] == '1')
    c = db()
    try:
        rows = c.execute('select m.*, coalesce(ch.name, m.chat) name from msgs m left join chats ch on ch.chat=m.chat '
                         'where m.chat=? and m.id>? order by m.ts, m.id limit 500', (cid, after)).fetchall()
        top = c.execute('select coalesce(max(id),0) from msgs where chat=?', (cid,)).fetchone()[0]
    finally:
        c.close()
    st = SYNC.get(cid) or {}
    return {'html': ''.join(msg_html(r) for r in rows_json(rows)), 'maxid': top, 'running': bool(st.get('running')),
            'error': st.get('error') or '', 'retry_after': st.get('retry_after')}

def bots_fold():
    """The agent topics as one folded row at the top of the Telegram tab (display only)."""
    topics = ctx.BOTS.list() if ctx.BOTS else []
    if not topics:
        return ''
    c = db()
    open_rows, closed_rows, latest = [], [], (0, '')
    try:
        for t in topics:
            m = c.execute('select ts, text from msgs where chat=? order by ts desc, id desc limit 1', (t['chat'],)).fetchone()
            last_in = c.execute("select coalesce(max(id),0) from msgs where chat=? and sender != '我'", (t['chat'],)).fetchone()[0]
            if m and m['ts'] > latest[0]:
                latest = (m['ts'], f"{t['name']}：{(m['text'] or '')[:30]}")
            row = (f'<a class="row" href="/chat?c={urllib.parse.quote(t["chat"])}" data-chat="{html.escape(t["chat"])}" data-last="{last_in}" data-title="{html.escape(t["name"], quote=True)}">'
                   f'<div>{html.escape(t["name"])}</div><div class="sub">{fmt(t["last_activity"])}' +
                   (f' · {html.escape((m["text"] or "")[:40])}' if m else '') + '</div></a>')
            (closed_rows if t['status'] == 'closed' else open_rows).append(row)
    finally:
        c.close()
    closed = (f'<div class="fold sub" id="closedfold"><div><span class="arrow">▶</span>已结束 {len(closed_rows)} 个</div></div>'
              f'<div id="closedlist" hidden>{"".join(closed_rows)}</div>') if closed_rows else ''
    return (f'<div class="fold" id="botfold"><div><span class="arrow">▶</span>exterior <span class="sub">{len(open_rows)} 个进行中</span>'
            f'<span class="badge" id="botnew" hidden></span><div class="sub">{html.escape(latest[1]) if latest[0] else "还没有消息"}</div></div>'
            f'<span class="sub">{fmt(latest[0]) if latest[0] else ""}</span></div><div id="botlist" hidden>{"".join(open_rows)}{closed}</div>' + FOLD_JS)

def tg_home(q):
    s = q.get('q', [''])[0].lower()
    out = [topbar('tg')]
    st = ctx.TGS.status()
    if not st['configured']:
        return page('Telegram', ''.join(out) + '<div class="card"><p>还没有设置 Telegram。</p>'
                    '<p><a class="btn" href="/settings">去设置</a></p></div>')
    if not st['has_session'] and st['state'] != 'ready':
        return page('Telegram', ''.join(out) + '<div class="card"><p>还没有登录 Telegram。</p>'
                    '<p><a class="btn" href="/settings">去设置，扫码登录</a></p></div>')
    rows, at = ctx.TGS.cached_dialogs()
    if not rows or time.time() - at > 300:
        _tg_refresh_bg()
    out.append(f'<form><input name="q" value="{html.escape(s)}" placeholder="搜会话"></form>')
    if TG_BG['error']:
        out.append(f'<div class="err">{html.escape(TG_BG["error"])}</div>')
    out.append(drafts_html([d for d in draft_list() if tg.is_tg(d['chat'])]))
    s = s.lstrip('@')
    dup = ctx.BOTS.user_side_chats() if ctx.BOTS else set()      # the pool bots are shown in the folded row instead
    shown = [r for r in rows if r['chat'] not in dup and (not s or s in (r['name'] or '').lower() or s in (r['username'] or '').lower())]
    raw_q = q.get('q', [''])[0].strip()
    pinned = [r for r in pin_first(shown) if r['chat'] in PINNED]
    for i, r in enumerate(pinned + [r for r in shown if r['chat'] not in PINNED] + [None]):
        if i == len(pinned) and not raw_q:
            out.append(bots_fold())
        if r is None:
            break
        mark = {'u': '', 'g': '群 · ', 'c': '频道 · ', 'me': ''}.get(r['kind'], '')
        out.append(f'<a class="row" href="/chat?c={html.escape(r["chat"])}" data-title="{html.escape(r["name"] or r["chat"], quote=True)}"><div>{html.escape(r["name"] or r["chat"])}{pin_tag(r)}</div>'
                   f'<div class="sub">{mark}{fmt(r["last_ts"])}' + (f' · 已读取 {r["n"]} 条' if r['n'] else '') + '</div></a>')
    if raw_q and shown:
        out.append('<p class="sub" style="margin-top:10px">会话</p>')
    if not shown and not raw_q:
        out.append('<p class="sub">' + ('正在读取会话列表…' if TG_BG['running'] or not rows else '没有匹配的会话') + '</p>')
    if raw_q:
        out.append('<p class="sub" style="margin-top:14px">消息（只搜已经读取过的会话）</p>' + search_html(raw_q, 'telegram'))
        out.append(f'<p><a class="btn" href="/tgsearch?q={urllib.parse.quote(raw_q)}">在 Telegram 里搜全部历史 →</a></p>')
    sent = ctx.TGS.sent_log()
    if sent:
        out.append('<details style="margin-top:18px"><summary class="na" style="cursor:pointer">已发送（最近 30 条）</summary>' +
                   ''.join(f'<div class="m"><span class="sub">{fmt(x["ts"])} · {html.escape(x["chat_name"] or x["chat"])} · '
                           f'{ {"direct": "直接发送", "page": "网页直接发", "allowlist": "白名单直发"}.get(x["via"], "你确认后发送")}</span><br>{html.escape(x["body"])}</div>' for x in sent) +
                   '</details>')
    out.append(f'<p class="sub">{auto_toggle()}' + (' · 正在更新会话列表…' if TG_BG['running'] else '') + '</p>')
    # while the list is being read, check every 2 s instead of 10 s; the page reloads once, when it is ready
    return page('Telegram', ''.join(out), 'tab=tg' + ('&fast=1' if TG_BG['running'] else ''))

def chat(q):
    cid = q.get('c', [''])[0]
    c = db()
    name = (c.execute('select name from chats where chat=?', (cid,)).fetchone() or [cid])[0]
    c.close()
    isbot = tgbot.is_bot(cid)
    back = '/tg' if tg.is_tg(cid) or isbot else '/'
    here = '/chat?c=' + urllib.parse.quote(cid)
    out = [backbar(back, '', f'{auto_toggle()} {refresh_btn(here)}') + f'<h3>{html.escape(name)}</h3>']
    if isbot and ctx.BOTS:
        t = ctx.BOTS.get(cid) or {}
        out.append(f"<p class=\"sub\">{html.escape(t.get('holder_name') or '')} 开的话题 · 用途：{html.escape(t.get('purpose') or '')} · "
                   f"{'已结束' if t.get('closed') else '进行中'} · 最后活动 {fmt(t.get('last_activity'))}</p>")
    out.append(drafts_html(draft_list(chat=cid)))
    params = {'chat': [cid], 'limit': ['300']}
    around = q.get('around', [''])[0]
    if around.isdigit():
        # the window around a search hit, by time (ids do not follow time for history filled in later)
        c = db()
        t = c.execute('select ts, id from msgs where id=?', (int(around),)).fetchone()
        lo = c.execute('select min(ts) from (select ts from msgs where chat=? and (ts < ? or (ts = ? and id < ?)) '
                       'order by ts desc, id desc limit 100)', (cid, t['ts'], t['ts'], t['id'])).fetchone()[0] if t else None
        c.close()
        if t:
            params = {'chat': [cid], 'since': [str((lo if lo is not None else t['ts']) - 1)], 'limit': ['300']}
        out.append(f'<p class="sub"><a class="file" href="/chat?c={urllib.parse.quote(cid)}">跳到最新消息 ↓</a></p>')
    if tg.is_tg(cid):
        start_sync(cid)             # never wait for Telegram here: the page shows the cache now, sync.js adds what arrives
        params['live'] = ['0']
    c = db(); top = c.execute('select coalesce(max(id),0) from msgs where chat=?', (cid,)).fetchone()[0]; c.close()
    rows = sorted(api('/api/messages', params), key=lambda r: (r['ts'], r['id']))
    out.append(f'<div id="olderbar" class="sub" style="text-align:center;height:22px;line-height:22px"></div>'
               f'<div id="msgs" data-chat="{html.escape(cid, quote=True)}" data-maxid="{top}">')
    for r in rows:
        out.append(msg_html(r))
    waiting = '正在从 Telegram 读取最近的消息…' if tg.is_tg(cid) and not rows else ''
    out.append(f'</div><div id="syncnote" class="sub syncnote"{"" if waiting else " hidden"}>{waiting}</div>' + OLDER_JS + SYNC_JS)
    if not tg.is_tg(cid) and not isbot:
        out.append(f'<div id="sendqbox" data-chat="{html.escape(cid, quote=True)}">{sendq_html(cid)}</div>')
    out.append(compose_html(cid, name))
    if isbot:      # remember what has been read, for the unread badge on the folded bot row
        out.append(f"<script>try{{localStorage.setItem({json.dumps('wxb_seen_' + cid)},'{top}')}}catch(e){{}}</script>")
    return page(name, ''.join(out), 'tab=chat&c=' + urllib.parse.quote(cid))

def msg_html(r):
    return (f'<div class="m" id="m{r["id"]}" data-ts="{r["ts"]}" data-id="{r["id"]}"><span class="sub">{fmt(r["ts"])}</span> '
            f'<span class="w">{html.escape(r["sender"] or "")}</span>：{media_html(r)}</div>')

def older_page(cid, ts, mid, n=100):
    """The `n` messages just before (ts, id), oldest first, as HTML. Telegram chats read further back on demand."""
    def rows_before():
        c = db()
        try:
            return c.execute('select m.*, coalesce(ch.name, m.chat) name from msgs m left join chats ch on ch.chat=m.chat '
                             'where m.chat=? and (m.ts < ? or (m.ts = ? and m.id < ?)) order by m.ts desc, m.id desc limit ?',
                             (cid, ts, ts, mid, n + 1)).fetchall()
        finally:
            c.close()
    rows = rows_before()
    istg = tg.is_tg(cid)
    if istg and len(rows) <= n and not ctx.TGS.at_start(cid):
        ctx.TGS.fetch_older(cid, n)                   # may raise TGError (rate limit etc.)
        rows = rows_before()
    more = len(rows) > n or (istg and not ctx.TGS.at_start(cid) and bool(rows))
    rows = rows[:n][::-1]
    return {'html': ''.join(msg_html(r) for r in rows_json(rows)), 'more': more, 'count': len(rows)}

def media_html(r):
    text = html.escape(r['text'] or '')
    mj = r.get('media')
    if not mj:
        return text
    u = f"/media/{r['id']}"
    if not mj['available'] and tg.is_tg(r['chat']):
        return f'{text} <a class="file" href="{u}">下载</a>'
    if not mj['available']:
        return f'{text} <span class="na">（原件未下载）</span>'
    if mj['kind'] == 'file':
        return f'<a class="file" href="{u}">{text}</a>'
    if mj['kind'] == 'voice':
        return f'{text}<audio class="pic" controls preload="none" src="{u}"></audio>'
    img = f'<img loading="lazy" src="{u}?thumb=1" alt="{text}">'
    if mj['kind'] == 'video':
        if mj['available'] == 'full':
            return f'<a class="file" data-kind="video" href="{u}">{text}</a><a class="pic" data-kind="video" href="{u}">{img}</a>'
        return f'{text} <span class="na">（只有封面）</span><span class="pic">{img}</span>'
    return f'<a class="pic" data-kind="image" href="{u}">{img}</a>'

def base_url(handler):
    host = handler.headers.get('X-Forwarded-Host') or handler.headers.get('Host') or 'brief'
    proto = handler.headers.get('X-Forwarded-Proto') or ('https' if runenv.LAZYCAT else 'http')
    return proto + '://' + host.split(',')[0].strip()

# No confirm()/alert(): the Lazycat client's webview silently suppresses native dialogs.
KEYS_JS = '<script>' + _asset('keys.js') + '</script>'

def keys_page(base, new_id=None):
    e = html.escape
    out = [backbar('/', 'API key 管理'),
           '<p class="sub">每个 agent 用一个 key。泄露了就“重置”（换新 key，名字不变），不用了就“吊销”。每个 key 下面是一行给 agent 的说明（已含 key），复制给 agent 即可。'
           '每个 key 有三份说明：<b>全部</b>、<b>微信</b>、<b>Telegram</b>，按这个 agent 要用的范围选一份复制（只是告诉它怎么用，key 本身的权限不变）。完整用法见 <a class="file" href="/api/help">/api/help</a>。</p>']
    keys = ctx.APIKEYS.list()
    for k in keys:
        new = k['id'] == new_id
        out.append(
            f'<div class="key" id="k{k["id"]}"><h4>{e(k["name"])}{" <span class=sub>（刚生成，复制下面的说明给 agent）</span>" if new else ""}</h4>'
            f'<div class="sub">创建于 {fmt(k["created"])} · 最后使用 {fmt(k["last_used"])} · <code>{e(k["key"][:8])}…</code></div>'
            f'<div class="tabbar"><button type="button" class="tab2 on" onclick="pick(this,\'all\')">全部</button>'
            f'<button type="button" class="tab2" onclick="pick(this,\'wechat\')">微信</button>'
            f'<button type="button" class="tab2" onclick="pick(this,\'telegram\')">Telegram</button></div>'
            + ''.join(f'<textarea class="mono" rows="8" readonly data-w="{w}"{" autofocus" if new and w == "all" else ""}'
                      f'{"" if w == "all" else " hidden"}>{e(agent_line(base, k["key"], w))}</textarea>'
                      for w in ('all', 'wechat', 'telegram')) +
            f'<button class="pri" type="button" onclick="cp(this,0)">复制给 agent 的说明</button>'
            f'<button type="button" onclick="cp(this,1)" data-k="{e(k["key"])}">只复制 key</button>'
            f'<form class="inline two" method="post" action="/keys/reset">'
            f'<input type="hidden" name="id" value="{k["id"]}"><button data-ask="再点一次：换新 key，旧的立刻失效">重置</button></form>'
            f'<form class="inline two" method="post" action="/keys/revoke">'
            f'<input type="hidden" name="id" value="{k["id"]}"><button class="del" data-ask="再点一次：确认吊销">吊销</button></form></div>')
    if not keys:
        out.append('<p class="sub">还没有 key。</p>')
    out.append('<h4 style="margin-top:24px">新建 key</h4><form method="post" action="/keys/create">'
               '<input name="name" maxlength="40" placeholder="名字，比如 Claude Code、日报机器人" required>'
               '<button class="pri">新建</button></form>' + KEYS_JS)
    return page('API key', ''.join(out))

def ping_version(K, q):
    """A short token that changes when the page the user is looking at has something new."""
    tab = q.get('tab', [''])[0]; cid = q.get('c', [''])[0]
    c = db()
    try:
        d = c.execute('select count(*), coalesce(max(id),0) from drafts where hidden=0').fetchone()
        if tab == 'chat' and cid:
            if tg.is_tg(cid):
                try:
                    ctx.TGS.fetch(cid)            # at most once a minute (cache TTL); nothing runs when no page is open
                except tg.TGError:
                    pass
            m = c.execute('select coalesce(max(id),0) from msgs where chat=?', (cid,)).fetchone()[0]
        elif tab == 'tg':
            try:
                ctx.TGS.dialogs()
            except tg.TGError:
                pass
            bots_top = c.execute("select coalesce(max(id),0) from msgs where chat like 'tgbot:%'").fetchone()[0]
            m = f"{ctx.TGS._kv(c, 'tg:dialogs_at', 0)}:{c.execute('select coalesce(max(id),0) from tg_sent').fetchone()[0]}:{bots_top}"
        else:
            m = c.execute("select coalesce(max(id),0) from msgs where chat not like 'tg:%' and chat not like 'tgbot:%'").fetchone()[0]
        return f'{m}:{d[0]}-{d[1]}:{K.state}'
    finally:
        c.close()

def safe_back(to):
    """Only same-site paths; never an absolute or protocol-relative URL."""
    to = (to or '').strip()
    return to if to.startswith('/') and not to.startswith('//') and '\\' not in to else '/'

def do_refresh(to):
    """The page's refresh button: read again now, then show the same page."""
    to = safe_back(to)
    path, _, qs = to.partition('?')
    if path == '/chat':
        cid = parse_qs(qs).get('c', [''])[0]
        if tg.is_tg(cid):
            start_sync(cid, force=True)    # in the background: the page opens at once and shows what arrives
    elif path == '/tg':
        _tg_refresh_bg()
    else:
        INGEST_NOW.set(); time.sleep(2)    # let the WeChat reader run once
    return to

TG_CHECK = {'running': False, 'at': 0, 'error': ''}

def settings_page(K):
    st = ctx.TGS.status()
    e = html.escape
    out = [backbar('/', '设置')]
    out.append('<div class="sec"><h3>' + runenv.wx_label() + '密钥</h3>' + _key_body(K) + '</div>')
    t = ['<div class="sec"><h3>Telegram</h3>']
    state = st['state']
    if st['configured'] and st['has_session'] and state == 'logged_out':
        if not TG_CHECK['running'] and time.time() - TG_CHECK['at'] > 60:
            TG_CHECK['running'] = True; TG_CHECK['at'] = time.time()
            def chk():
                try:
                    ctx.TGS.refresh_state()
                except tg.TGError as ex:
                    TG_CHECK['error'] = ex.msg
                finally:
                    TG_CHECK['running'] = False
            threading.Thread(target=chk, daemon=True).start()
        t.append('<p class="sub">正在确认登录状态…</p>' + RELOAD3_JS)
    elif state == 'ready':
        t.append(f'<p>已登录：<b>{e(st["me"] or "")}</b></p>'
                 '<form class="two" method="post" action="/tg/logout"><button class="del" data-ask="再点一次：退出并让这个登录失效">退出 Telegram</button></form>'
                 '<p class="sub">退出会在 Telegram 服务器上注销这个登录；你也可以在手机 Telegram 的 设置 → 设备 里移除它。</p>')
    elif state == 'qr':
        try:
            svg = tg.qr_svg(st['qr_url'])
        except Exception:
            svg = ''
        t.append('<p><b>用手机扫码登录</b></p><ol><li>打开手机上的 Telegram。</li><li>设置 → 设备 → 链接桌面设备。</li><li>扫描下面的二维码。</li></ol>'
                 f'<div class="qr">{svg}</div><p class="sub">二维码约 30 秒换一次，页面会自动刷新。开了两步验证的话，扫完这里会让你输密码。</p>'
                 '<form method="post" action="/tg/logout"><button>取消</button></form>' + RELOAD3_JS)
        ctx.TGS.poll_login()
    elif state == 'password':
        t.append('<p><b>这个账号开了两步验证</b>，请输入密码：</p><form method="post" action="/tg/password">'
                 '<input type="password" name="pw" autocomplete="off" required><button class="pri">确认</button></form>')
    else:
        if st['configured']:
            t.append('<p>还没有登录。</p><form method="post" action="/tg/login"><button class="pri">用二维码登录</button></form>')
            if TG_CHECK.get('error'):
                t.append(f'<p class="err">{e(TG_CHECK["error"])}</p>')
            if st['error']:
                t.append(f'<p class="err">{e(st["error"])}</p>')
        else:
            t.append('<p class="sub">先填下面三项，保存后就能登录。</p>')
    cfg_open = '' if st['configured'] else ' open'
    t.append(f'<details{cfg_open} style="margin-top:14px"><summary class="na" style="cursor:pointer">连接设置</summary>'
             '<form method="post" action="/tg/config">'
             f'<label class="sub">api_id（在 my.telegram.org 申请）</label><input name="api_id" inputmode="numeric" value="{e(st["api_id"])}">'
             f'<label class="sub">api_hash {"（已设置，不改就留空）" if st["api_hash_set"] else ""}</label><input name="api_hash" type="password" autocomplete="off">'
             f'<label class="sub">代理（盒子连不上 Telegram 时需要）</label><input name="proxy" placeholder="socks5://地址:端口，多个用逗号隔开，连不上时依次轮换" value="{e(st["proxy"])}">'
             '<button class="pri">保存</button></form></details></div>')
    out.append(''.join(t))
    out.append(allow_settings())
    out.append(wx_allow_settings())
    out.append(proxy_settings(st['proxy']))
    out.append(bots_settings())
    return page('设置', ''.join(out) + TWO_JS)

def wx_allow_settings():
    """One table: the WeChat sendable list (the only chats brief sends to), each row with an「Agent 直发」switch
    (the no-approval list for agents, a subset kept by sendq) and a remove button.
    Only where a sender exists (Lazycat)."""
    if not wx_can_send():
        return ''
    e = html.escape
    able, allow = sendq.sendable(), sendq.allowed()
    c = db()
    try:
        chats = c.execute("select c.chat, c.name from chats c left join (select chat, max(ts) t from msgs group by chat) m "
                          "on m.chat=c.chat where c.chat not like 'tg%' order by m.t desc limit 300").fetchall()
    finally:
        c.close()
    names = {r[0]: r[1] for r in chats}
    alive = sendq.sender_alive()
    def label(ch):
        return f'<b>{e(names.get(ch) or ch)}</b> <span class="sub">{e(ch)}</span> '
    out = ['<div class="sec" id="wxallow"><h3>微信可发送白名单</h3>',
           '<p class="sub">brief 只会给这里的微信会话发消息。不在名单里的会话：网页上没有发送框和「发送」按钮，agent 的消息只成为可复制的草稿，'
           '发送进程也不会在微信里搜索或打开它们。名单里的会话可以在网页上发送；agent 发的消息默认进草稿，等你确认，'
           '把「Agent 直发」打开后才直接进入发送队列。移除会同时关掉直发。'
           '发送时在云微信里打开会话，核对标题和输入框后点微信的「发送」按钮（从不按回车），再到微信库里确认发出。</p>',
           f'<p class="sub">发送进程：{"在线" if alive else "<span class=err>离线</span>（队列会等它）"}</p>']
    if able:
        out.append('<div class="wxlist">')
        for ch in able:
            on = ch in allow
            if on:      # switching off is the safe direction: one tap
                tog = (f'<form class="inline" method="post" action="/wx/allow"><input type="hidden" name="del" value="{e(ch)}">'
                       '<button class="tog on" title="agent 的消息直接进发送队列；点一下改回进草稿">Agent 直发：开</button></form>')
            else:       # switching on lets agents send without approval: two taps
                tog = (f'<form class="inline two" method="post" action="/wx/allow"><input type="hidden" name="add" value="{e(ch)}">'
                       '<button class="tog" data-ask="再点一次开启直发" title="agent 的消息进草稿，等你确认">Agent 直发：关</button></form>')
            out.append(f'<div class="wxrow"><div class="wxname">{label(ch)}</div><div class="wxbtns">{tog}'
                       f'<form class="inline" method="post" action="/wx/sendable"><input type="hidden" name="del" value="{e(ch)}">'
                       '<button class="del">移除</button></form></div></div>')
        out.append('</div>')
    else:
        out.append('<p>名单是空的：现在不会给任何微信会话发消息。</p>')
    opts = ''.join(f'<option value="{e(r[0])}">{e(r[1] or r[0])}{"（群）" if r[0].endswith("@chatroom") else ""}</option>'
                   for r in chats if r[0] not in able)
    if opts:
        out.append('<form class="two wxadd" method="post" action="/wx/sendable"><select name="add">' + opts + '</select>'
                   '<button class="pri" data-ask="再点一次确认加入">加入白名单</button></form>')
    out.append('</div>')
    return ''.join(out)

def allow_settings():
    """The allowlist: Telegram chats agents may send to directly, picked from the cached dialogs."""
    from api import BOTFATHER
    e = html.escape
    allow = ctx.TGS.allowed()
    c = db()
    try:
        dialogs = c.execute("select chat, name, kind from tg_dialogs where chat != 'tg:me' order by last_ts desc").fetchall()
    finally:
        c.close()
    names = {d[0]: d[1] for d in dialogs}
    kinds = {'u': '私聊', 'g': '群', 'c': '频道'}
    out = ['<div class="sec" id="allow"><h3>直接发送白名单</h3>',
           '<p class="sub">名单里的 Telegram 会话，agent 用 /api/send 发消息会直接发出，不再进草稿等你确认。其余会话照旧要确认。</p>']
    if allow:
        out.append('<ul>')
        for ch in allow:
            out.append(f'<li><b>{e(names.get(ch) or ch)}</b> <span class="sub">{e(ch)}</span> '
                       f'<form class="inline" method="post" action="/tg/allow" style="display:inline"><input type="hidden" name="del" value="{e(ch)}">'
                       '<button class="del">移除</button></form></li>')
        out.append('</ul>')
    else:
        out.append('<p>名单是空的。</p>')
    opts = ''.join(f'<option value="{e(d[0])}">{e(d[1] or d[0])}（{kinds.get(d[2], d[2] or "")}）</option>'
                   for d in dialogs if d[0] not in allow and d[0] != BOTFATHER)
    if opts:
        out.append('<form method="post" action="/tg/allow"><select name="add">' + opts + '</select>'
                   '<button class="pri" data-ask="再点一次：以后 agent 可以不经确认直接给它发消息">加入白名单</button></form>')
    else:
        out.append('<p class="sub">没有可加的会话（先登录 Telegram，会话列表同步后会出现在这里）。</p>')
    out.append('</div>')
    return ''.join(out)


def proxy_settings(current):
    e = html.escape
    ps = proxyctl.status()
    out = ['<div class="sec" id="proxy"><h3>自带代理</h3>',
           '<p class="sub">盒子自己跑一个 mihomo，从你的订阅里自动选到 Telegram 最快的节点，每 60 秒重测，节点不通就换。'
           '启用后 Telegram 代理会把 <code>' + proxyctl.LOCAL + '</code> 放在最前面，原来的代理留在后面作备用，连不上时依次轮换。</p>']
    if not ps['enabled']:
        out.append('<p>未启用。</p>')
    elif ps['running']:
        out.append(f'<p>运行中 · 当前节点 <b>{e(ps["node"])}</b>（{ps["delay"]} ms）· 可用 {ps["alive"]}/{ps["total"]} 个节点</p>')
    else:
        out.append(f'<p>正在启动或连不上（{e(ps["error"])}），几秒后刷新再看。</p>')
    hs = tgbot.health(current)
    if any(h['proxy'] != '直连' for h in hs):
        word = {'ok': '可用', 'bad': '不可用', 'unknown': '未用过'}
        items = []
        for i, h in enumerate(hs, 1):
            extra = f'，{h["ms"]} ms' if h['state'] == 'ok' and h['ms'] is not None else ''
            if h['state'] == 'bad':
                extra = f'，{e(h["err"])}，{h["retry_in"]} 秒后重试'
            items.append(f'<li>{i}. <code>{e(h["proxy"])}</code> · {word[h["state"]]}{extra}</li>')
        out.append('<p class="sub">Telegram 代理按顺序优先使用，不可用的先跳过，后台每 15 秒检查一次，恢复后自动用回：</p>'
                   '<ul class="sub">' + ''.join(items) + '</ul>')
    if ps['enabled'] and proxyctl.LOCAL not in (current or ''):
        out.append('<p class="err">Telegram 代理里没有自带代理，保存一次订阅即可加回去。</p>')
    out.append('<form method="post" action="/proxy/config">'
               f'<label class="sub">订阅链接 {"（已设置，不改就留空）" if ps["enabled"] else ""}</label>'
               '<input name="sub" type="password" autocomplete="off" placeholder="https://…">'
               '<button class="pri">保存</button>'
               + ('<button name="off" value="1">停用</button>' if ps['enabled'] else '') +
               '</form></div>')
    return ''.join(out)


def bots_settings():
    if not ctx.BOTS:
        return ''
    e = html.escape
    sm = ctx.BOTS.summary()
    out = ['<div class="sec" id="bots"><h3>和 agent 对话</h3>',
           '<p class="sub">一个 bot 加一个只有你和它的群：agent 每个任务开一个话题，在里面和你对话，消息推到你手机上。'
           '只认你一个人；话题闲置后自动关闭，不会删除任何东西。bot 和群都用你的 Telegram 账号建立。</p>']
    if sm['ready']:
        out.append(f'<p>已建好 · bot @{e(sm["bot"])} · {sm["open"]} 个话题进行中，{sm["closed"]} 个已结束</p>'
                   '<p class="sub">如果你在 Telegram 里删了这个 bot 或群，应用会在几分钟内发现；也可以点“重新检查”立刻确认，删掉的会重新建。</p>'
                   '<form method="post" action="/bots/setup"><button>重新检查</button></form>')
    else:
        if sm['setup']:
            out.append('<p>正在建立…</p>' + RELOAD3_JS)
        else:
            what = '建一个群（bot 已经有了：@' + e(sm['bot']) + '）' if sm['bot'] else '建一个 bot 和一个群'
            out.append(f'<form class="two" method="post" action="/bots/setup"><button class="pri" data-ask="再点一次：用你的 Telegram 账号{what}">建立</button></form>')
    if sm['note'] and sm['note'] != '已建好':      # "已建好" is said by the line above; when not ready it is stale
        out.append(f'<p class="sub">进度：{e(sm["note"])}</p>')
    out.append('<form method="post" action="/bots/config" style="margin-top:12px">'
               f'<label class="sub">话题闲置多久自动关闭（小时）</label><input name="idle_hours" inputmode="numeric" value="{sm["idle_hours"]}">'
               '<button>保存</button></form></div>')
    return ''.join(out)
