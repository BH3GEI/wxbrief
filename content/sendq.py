"""The WeChat send queue, shared by the worker (API, approval, verification) and the capture service (the one
process that may drive the cloud WeChat's window, see wxsend.py).

One SQLite file in VAR, one job at a time. States as the API reports them:
  queued     waiting for the single sender
  sending    the sender is working on it (phase 'gui' while it drives the window, 'verifying' after the 发送 click)
  sent       the message was found in WeChat's own database (sender 我, after the send, same text) - has msg_id
  uncertain  发送 was clicked but the message did not show up in time; never retried automatically
  failed     stopped before the 发送 click (wrong title, busy input box, no window...) - nothing was sent

Nothing here retries a job. A job that may have reached WeChat is never sent again.
"""
import json, os, sqlite3, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runenv

VAR = runenv.var_dir()
PATH = VAR + '/sendq.db'
CFG = VAR + '/wxsend.json'
ALIVE = VAR + '/sender.alive'
SHOTS = VAR + '/sendshots'

LIMIT = 10              # active jobs (queued + sending); more answer 429
DEDUPE_SECS = 600       # the same text to the same chat again within this window is refused
EXPIRE_SECS = 1800      # a job still queued after this is failed, never sent late
VERIFY_SECS = 10        # after the 发送 click: look for the message this long, then report uncertain
LATE_SECS = 600         # an uncertain job is still matched for this long (then it is final)
COOLDOWN = 4            # seconds between two jobs
MAX_TEXT = 2000

ACTIVE = ('queued', 'sending')


class QueueError(Exception):
    def __init__(self, code, msg, status=400, **extra):
        super().__init__(msg)
        self.code, self.msg, self.status, self.extra = code, msg, status, extra

    def as_json(self):
        return {'error': self.code, 'message': self.msg, **self.extra}


def conn(path=None):
    c = sqlite3.connect(path or PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript('''
    pragma journal_mode=wal;
    create table if not exists send_queue(id integer primary key autoincrement, chat text not null, chat_name text,
        text text not null, via text, draft_id int, state text not null default 'queued', phase text,
        created real, started real, submitted real, ts_before int, id_floor int default 0, finished real,
        msg_id int, error text, shot text, note text);
    create index if not exists send_queue_state on send_queue(state, id);
    ''')
    if 'dismissed' not in {r[1] for r in c.execute('pragma table_info(send_queue)')}:
        try:
            c.execute('alter table send_queue add column dismissed real')     # hidden from the page; the row stays
            c.commit()
        except sqlite3.OperationalError:            # another process added it first
            pass
    return c


def _norm(t):
    return '\n'.join(line.rstrip() for line in (t or '').replace('\r\n', '\n').replace('\r', '\n').strip().split('\n'))


# ---------------- the two lists ----------------
# sendable: the only WeChat chats brief will ever send to (picked by the user on the settings page, empty by default).
#   Anything else is refused at every step: queueing, claiming, and in the sender before it touches the window.
# allow:    the subset agents may send to without the user's click (POST /api/send goes straight to the queue).
def config():
    try:
        with open(CFG) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def _list(c, k):
    v = c.get(k, [])
    return [x for x in v if isinstance(x, str) and x and not x.startswith('tg')] if isinstance(v, list) else []


def sendable():
    """WeChat chats that may be sent to at all."""
    return _list(config(), 'sendable')


def may_send(chat):
    return bool(chat) and chat in sendable()


def allowed():
    """WeChat chats agents may send to without approval: only those also in sendable."""
    c = config()
    ok = set(_list(c, 'sendable'))
    return [x for x in _list(c, 'allow') if x in ok]


def _save(c):
    tmp = CFG + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(c, f)
    os.replace(tmp, CFG)


def _clean(chats):
    return list(dict.fromkeys(x for x in chats if isinstance(x, str) and x and not x.startswith('tg')))


def set_sendable(chats):
    """A chat taken out of sendable also leaves the no-approval list."""
    c = config()
    c['sendable'] = _clean(chats)
    c['allow'] = [x for x in _list(c, 'allow') if x in c['sendable']]
    _save(c)


def set_allowed(chats):
    """Only chats already in sendable can be added."""
    c = config()
    ok = set(_list(c, 'sendable'))
    c['allow'] = [x for x in _clean(chats) if x in ok]
    _save(c)


NOT_SENDABLE = '这个微信会话不在「微信可发送白名单」里，brief 不会去搜索、打开或发送它（在设置页由用户加入后才可发送）'


def sender_alive():
    try:
        return time.time() - os.path.getmtime(ALIVE) < 30
    except OSError:
        return False


# ---------------- worker side ----------------
def public(r, pos=None):
    if r is None:
        return None
    d = {'job_id': r['id'], 'chat': r['chat'], 'chat_name': r['chat_name'], 'status': r['state'],
         'via': r['via'], 'created': int(r['created'] or 0)}
    if r['state'] == 'sending':
        d['phase'] = r['phase'] or 'gui'
    if r['state'] == 'queued':
        d['position'] = pos
    for k in ('msg_id', 'error', 'note'):
        if r[k]:
            d[k] = r[k]
    if r['finished']:
        d['finished'] = int(r['finished'])
    if r['state'] == 'uncertain' and r['shot']:
        d['screenshot'] = True
    return d


def position(c, jid):
    return c.execute("select count(*) from send_queue where state='queued' and id<=?", (jid,)).fetchone()[0]


def enqueue(chat, chat_name, text, via, draft_id=None, id_floor=0, now=None):
    """Add a job. 429 when LIMIT jobs are already waiting or running, 409 for the same text to the same chat that
    is still pending or was sent in the last DEDUPE_SECS."""
    now = now or time.time()
    text = _norm(text)
    if not text:
        raise QueueError('empty', '内容是空的')
    if len(text) > MAX_TEXT:
        raise QueueError('too_long', f'微信代发一条最多 {MAX_TEXT} 字')
    if not may_send(chat):
        raise QueueError('not_sendable', NOT_SENDABLE, 403)
    c = conn()
    try:
        c.execute('begin immediate')
        expire(c, now)
        dup = c.execute("select * from send_queue where chat=? and text=? and (state in ('queued','sending') or "
                        "(state in ('sent','uncertain') and created>?)) order by id desc limit 1",
                        (chat, text, now - DEDUPE_SECS)).fetchone()
        if dup:
            c.rollback()
            raise QueueError('duplicate', f'同样的内容刚刚已排队或发过（任务 {dup["id"]}，{dup["state"]}），不重复发送',
                             409, job_id=dup['id'], status_now=dup['state'])
        n = c.execute("select count(*) from send_queue where state in ('queued','sending')").fetchone()[0]
        if n >= LIMIT:
            c.rollback()
            raise QueueError('busy', f'微信发送队列已满（{n} 条待发），稍后再试', 429, retry_after=30)
        cur = c.execute('insert into send_queue(chat, chat_name, text, via, draft_id, created, id_floor) values(?,?,?,?,?,?,?)',
                        (chat, chat_name, text, via, draft_id, now, int(id_floor or 0)))
        c.commit()
        jid = cur.lastrowid
        return public(c.execute('select * from send_queue where id=?', (jid,)).fetchone(), position(c, jid))
    finally:
        c.close()


def expire(c, now=None):
    """Old queued jobs are failed, never sent late."""
    now = now or time.time()
    c.execute("update send_queue set state='failed', error='expired', note='排队超过 30 分钟未发出，已作废（没有发送）', "
              "finished=? where state='queued' and created<?", (now, now - EXPIRE_SECS))


def get(jid):
    c = conn()
    try:
        r = c.execute('select * from send_queue where id=?', (jid,)).fetchone()
        return public(r, position(c, jid) if r and r['state'] == 'queued' else None)
    finally:
        c.close()


FINAL = ('sent', 'failed', 'uncertain')


def recent(chat=None, limit=10, shown=False):
    """Newest jobs first. shown=True leaves out the ones dismissed on the page (the API still lists them)."""
    c = conn()
    try:
        cond, a = (['chat=?'], [chat]) if chat else ([], [])
        if shown:
            cond.append('dismissed is null')
        w = ('where ' + ' and '.join(cond)) if cond else ''
        rows = c.execute(f'select * from send_queue {w} order by id desc limit ?', a + [limit]).fetchall()
        return [public(r, position(c, r['id']) if r['state'] == 'queued' else None) for r in rows]
    finally:
        c.close()


def dismiss(jid, now=None):
    """Hide one finished job (sent / failed / uncertain) from the page. Jobs still queued or sending stay.
    The row is kept as the record of what was sent. True if it was hidden."""
    c = conn()
    try:
        n = c.execute(f"update send_queue set dismissed=? where id=? and dismissed is null and state in {FINAL}",
                      (now or time.time(), jid)).rowcount
        c.commit()
        return n > 0
    finally:
        c.close()


def dismiss_finished(chat=None, now=None):
    """Hide every finished job (of one chat, or all). Returns how many were hidden."""
    c = conn()
    try:
        w, a = (' and chat=?', [chat]) if chat else ('', [])
        n = c.execute(f"update send_queue set dismissed=? where dismissed is null and state in {FINAL}{w}",
                      [now or time.time()] + a).rowcount
        c.commit()
        return n
    finally:
        c.close()


def verify_pass(find, now=None, store=None):
    """One round of the worker's check after the 发送 click. find(job_row) -> msg id or None (it looks in brief's copy
    of WeChat's database). Jobs past VERIFY_SECS become uncertain; uncertain ones are still matched for LATE_SECS."""
    now = now or time.time()
    c = conn(store)
    try:
        expire(c, now); c.commit()
        rows = c.execute("select * from send_queue where (state='sending' and phase='verifying') or "
                         "(state='uncertain' and submitted>?)", (now - LATE_SECS,)).fetchall()
        changed = []
        for r in rows:
            mid = find(r)
            if mid:
                note = '迟到确认：超时后在微信库里找到了这条' if r['state'] == 'uncertain' else r['note']
                c.execute("update send_queue set state='sent', phase=null, msg_id=?, finished=?, error=null, note=? where id=?",
                          (mid, now, note, r['id']))
                changed.append((r['id'], 'sent'))
                if r['shot']:
                    try:
                        os.remove(r['shot'])
                    except OSError:
                        pass
                    c.execute('update send_queue set shot=null where id=?', (r['id'],))
            elif r['state'] == 'sending' and now - (r['submitted'] or now) > VERIFY_SECS:
                c.execute("update send_queue set state='uncertain', phase=null, finished=?, error='not_in_db', "
                          "note=coalesce(note, '') || ? where id=?",
                          (now, f'点「发送」后 {VERIFY_SECS} 秒内没在微信库里找到这条；不会自动重发，请到微信里看一眼', r['id']))
                changed.append((r['id'], 'uncertain'))
        c.commit()
        return changed
    finally:
        c.close()


def taken_ids(c):
    return {r[0] for r in c.execute('select msg_id from send_queue where msg_id is not null')}


# ---------------- sender side (capture service) ----------------
def claim(now=None):
    """The next job for the sender, or None. Only one job is ever 'sending'."""
    now = now or time.time()
    c = conn()
    try:
        c.execute('begin immediate')
        expire(c, now)
        if c.execute("select 1 from send_queue where state='sending'").fetchone():
            c.commit()
            return None
        ok = set(sendable())
        while True:
            r = c.execute("select * from send_queue where state='queued' order by id limit 1").fetchone()
            if not r:
                c.commit()
                return None
            if r['chat'] in ok:
                break
            # queued before the chat left the list (or written by something else): refused, never sent
            c.execute("update send_queue set state='failed', error='not_sendable', note=?, finished=? where id=?",
                      ('已拒绝：' + NOT_SENDABLE + '，没有发送', now, r['id']))
        c.execute("update send_queue set state='sending', phase='gui', started=? where id=?", (now, r['id']))
        c.commit()
        return dict(r)
    finally:
        c.close()


def busy_job():
    """A job left 'sending' (the sender restarted mid-job, or it is being verified)."""
    c = conn()
    try:
        r = c.execute("select * from send_queue where state='sending' order by id limit 1").fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def fail(jid, code, note, shot=None):
    c = conn()
    try:
        c.execute("update send_queue set state='failed', phase=null, error=?, note=?, shot=?, finished=? where id=? and state='sending'",
                  (code, note, shot, time.time(), jid))
        c.commit()
    finally:
        c.close()


def submitted(jid, ts_before, note=None, shot=None):
    """发送 was clicked: from now on the job can only end as sent or uncertain."""
    c = conn()
    try:
        c.execute("update send_queue set phase='verifying', submitted=?, ts_before=?, note=?, shot=? where id=? and state='sending'",
                  (time.time(), ts_before, note, shot, jid))
        c.commit()
    finally:
        c.close()


def mark_uncertain(jid, note, shot=None):
    """Something went wrong after 发送 may have been clicked: report it, never retry."""
    c = conn()
    try:
        c.execute("update send_queue set state='uncertain', phase=null, error='interrupted', note=?, shot=coalesce(?, shot), "
                  "submitted=coalesce(submitted, ?), finished=? where id=? and state='sending'",
                  (note, shot, time.time(), time.time(), jid))
        c.commit()
    finally:
        c.close()
