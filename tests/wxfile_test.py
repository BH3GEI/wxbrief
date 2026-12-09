#!/usr/bin/env python3
"""WeChat files and pictures (0.9.47): file names that cannot escape, the streaming multipart reader, the file jobs of
the queue (dedupe by content, verify window by size, how long copies are kept), copying into WeChat's container and
cleaning up, the sender pasting a file (fake window), the database check for files / pictures, and the HTTP side
(/api/send_file multipart / raw / JSON for WeChat, refusals before any byte is read, /chat/send_file from the page).

Nothing here touches a real WeChat.   Run from the repo root:  python3 tests/wxfile_test.py
"""
import hashlib, http.client, io, json, os, resource, shutil, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix='wxbrief-file-')
os.environ['VAR'] = TMP; os.environ['WORK'] = TMP + '/work'; os.environ['WECHAT_DIR'] = TMP + '/none'
sys.path.insert(0, os.path.join(HERE, '..', 'content')); sys.path.insert(0, HERE)
import sendq, wxsend, wxgui, upload  # noqa: E402
from wxfake import FakeWeChat  # noqa: E402

ok = True
def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    ok = ok and bool(cond)


def mp_body(parts, boundary='----wxbtest7MA4YWxkTrZu0gW'):
    """parts: [(name, value)] or [(name, (filename, bytes))] -> (content type, body bytes)."""
    out = b''
    for name, v in parts:
        out += b'--' + boundary.encode() + b'\r\n'
        if isinstance(v, tuple):
            out += f'Content-Disposition: form-data; name="{name}"; filename="{v[0]}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode() + v[1]
        else:
            out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + v.encode()
        out += b'\r\n'
    out += b'--' + boundary.encode() + b'--\r\n'
    return 'multipart/form-data; boundary=' + boundary, out


class Trickle(io.RawIOBase):
    """A request body that arrives a few bytes at a time (reads return short)."""
    def __init__(self, b, step=7):
        self.b, self.i, self.step = b, 0, step
    def readable(self): return True
    def read(self, n=-1):
        n = min(n if n >= 0 else len(self.b), self.step)
        d = self.b[self.i:self.i + n]; self.i += len(d); return d


try:
    # ---------------- file names ----------------
    sn = upload.safe_name
    check('name: path parts dropped (../)', sn('../../etc/passwd') == 'passwd')
    check('name: Windows separators too', sn('C:\\Users\\x\\报告.docx') == '报告.docx')
    check('name: .. and . become file', sn('..') == 'file' and sn('.') == 'file' and sn('') == 'file' and sn(None) == 'file')
    check('name: hidden-file dots stripped', sn('.bashrc') == 'bashrc')
    check('name: control characters and <>:"|?* removed', sn('a\x00b\nc<d>e:f"g|h?i*.txt') == 'abcdefghi.txt')
    check('name: Chinese and spaces kept', sn('季度 报告 v2（终版）.pdf') == '季度 报告 v2（终版）.pdf')
    long = sn('长' * 300 + '.pdf')
    check('name: long names cut to 200 bytes, extension kept', len(long.encode()) <= 200 and long.endswith('.pdf'), long[-10:])
    check('name: NFC', sn('e\u0301.txt') == '\u00e9.txt')
    check('kind: pictures and videos by extension', upload.kind_of('a.JPG') == 'image' and upload.kind_of('b.webp') == 'image'
          and upload.kind_of('c.mp4') == 'video' and upload.kind_of('d.pdf') == 'file' and upload.kind_of('noext') == 'file')

    # ---------------- streaming multipart ----------------
    blob = os.urandom(3 * upload.CHUNK + 12345)
    # bytes that look like the delimiter, across chunk edges
    tricky = b'\r\n------wxbtest7MA4YWxkTrZu0g' + b'\r\n--' + os.urandom(100) + b'\r\n------wxbtest7MA4YWxkTrZu0gX-'
    blob = blob[:upload.CHUNK - 10] + tricky + blob[upload.CHUNK - 10:]
    ct, body = mp_body([('chat', 'wxid_a'), ('text', '说明'), ('file', ('季度 报告.pdf', blob)), ('file', ('../图.png', b'\x89PNG' + b'z' * 50))])
    seen = []
    mp = upload.Multipart(io.BytesIO(body), len(body), ct, on_field=lambda k, v: seen.append((k, v))).parse()
    check('multipart: fields read, in order, before the files', mp.fields == {'chat': 'wxid_a', 'text': '说明'} and seen == [('chat', 'wxid_a'), ('text', '说明')])
    check('multipart: two files', len(mp.files) == 2, mp.files)
    f1, f2 = mp.files
    check('multipart: big file byte-exact (delimiter look-alikes inside)', open(f1['path'], 'rb').read() == blob and f1['size'] == len(blob)
          and f1['sha'] == hashlib.sha256(blob).hexdigest())
    check('multipart: names cleaned (no traversal), Chinese kept', f1['name'] == '季度 报告.pdf' and f2['name'] == '图.png'
          and os.path.dirname(os.path.dirname(f2['path'])) == upload.STAGE)
    check('multipart: each file in its own staging directory', os.path.dirname(f1['path']) != os.path.dirname(f2['path']))
    mp2 = upload.Multipart(Trickle(body, 997), len(body), ct).parse()
    check('multipart: short reads give the same bytes', open(mp2.files[0]['path'], 'rb').read() == blob)
    ct3, body3 = mp_body([('file', ('a.bin', b'x' * 5000))])
    before = set(os.listdir(upload.STAGE))
    try:
        upload.Multipart(io.BytesIO(body3[:3000]), 3000, ct3).parse(); check('multipart: cut short refused', False)
    except upload.UploadError as e:
        check('multipart: cut short refused, nothing left behind', e.code in ('cut_short', 'bad_form') and set(os.listdir(upload.STAGE)) == before, e.code)
    try:
        upload.Multipart(io.BytesIO(body), len(body), ct, on_field=lambda k, v: (_ for _ in ()).throw(upload.UploadError('no', 'no', 403))).parse()
        check('multipart: a field callback can refuse before the file is read', False)
    except upload.UploadError as e:
        check('multipart: a field callback can refuse before the file is read', e.code == 'no' and set(os.listdir(upload.STAGE)) == before)
    ct4 = 'multipart/form-data; boundary=xyz'
    b4 = (b'--xyz\r\nContent-Disposition: form-data; name="f"; filename*=UTF-8\'\'%E6%8A%A5%E5%91%8A%20v2.txt\r\n\r\nhi\r\n--xyz--\r\n')
    m4 = upload.Multipart(io.BytesIO(b4), len(b4), ct4).parse()
    check('multipart: RFC 5987 filename*', m4.files[0]['name'] == '报告 v2.txt' and open(m4.files[0]['path'], 'rb').read() == b'hi')
    b5 = (b'--xyz\r\nContent-Disposition: form-data; name="f"; filename=""\r\n\r\n\r\n--xyz--\r\n')
    check('multipart: an empty file input is skipped', upload.Multipart(io.BytesIO(b5), len(b5), ct4).parse().files == [])
    try:
        upload.Multipart(io.BytesIO(b''), 0, 'multipart/form-data').parse(); check('multipart: no boundary refused', False)
    except upload.UploadError as e:
        check('multipart: no boundary refused', e.code == 'bad_form')
    for f in mp.files + mp2.files + m4.files:
        upload.remove_dir(os.path.dirname(f['path']))
    check('remove_dir: only below the staging directory', (upload.remove_dir(TMP) or True) and os.path.isdir(TMP))

    # ---------------- queue: file jobs ----------------
    sendq.set_sendable(['wxid_a', 'wxid_b', 'filehelper']); sendq.set_allowed(['wxid_a', 'filehelper'])
    def staged(name, data):
        d = upload.new_dir(); p = os.path.join(d, upload.safe_name(name))
        size, sha = upload.save_bytes(data, p)
        return {'name': os.path.basename(p), 'path': p, 'size': size, 'sha': sha}
    fa = staged('报告 v2.pdf', b'%PDF-1.4 ' + b'a' * 1000)
    j = sendq.enqueue_file('wxid_a', '小王', fa['path'], fa['name'], fa['size'], fa['sha'], 'allowlist', 0)
    check('file job queued, public fields', j['status'] == 'queued' and j['kind'] == 'file' and j['file_name'] == '报告 v2.pdf'
          and j['file_size'] == fa['size'], j)
    try:
        sendq.enqueue_file('wxid_a', '小王', fa['path'], fa['name'], fa['size'], fa['sha'], 'allowlist', 0); check('same file twice: 409', False)
    except sendq.QueueError as e:
        check('same file twice: 409 duplicate', e.status == 409 and e.code == 'duplicate')
    fb = staged('报告 v2.pdf', b'%PDF-1.4 other')
    j2 = sendq.enqueue_file('wxid_a', '小王', fb['path'], fb['name'], fb['size'], fb['sha'], 'allowlist', 0)
    check('same name, other content: queued', j2['status'] == 'queued')
    j3 = sendq.enqueue('wxid_a', '小王', '[文件] 报告 v2.pdf', 'allowlist')
    check('a text that reads like the file label is its own job (no cross dedupe)', j3['status'] == 'queued')
    try:
        sendq.enqueue_file('wxid_x', 'x', fb['path'], fb['name'], fb['size'], fb['sha'], 'allowlist', 0); check('file to a chat outside the list: 403', False)
    except sendq.QueueError as e:
        check('file to a chat outside the list: 403', e.status == 403 and e.code == 'not_sendable')
    fz = staged('空.txt', b'')
    try:
        sendq.enqueue_file('wxid_a', '小王', fz['path'], fz['name'], 0, fz['sha'], 'allowlist', 0); check('empty file refused', False)
    except sendq.QueueError as e:
        check('empty file refused', e.code == 'empty')
    row = sendq.job_row(j['job_id'])
    check('verify window: text 10 s, small file 30 s', sendq.verify_secs({'kind': None}) == sendq.VERIFY_SECS and sendq.verify_secs(row) == 30)
    big = dict(row, file_size=200 << 20)
    check('verify window grows with size (200 MB: 130 s), capped', sendq.verify_secs(big) == 130
          and sendq.verify_secs(dict(row, file_size=50 << 30)) == sendq.FILE_VERIFY_MAX)
    now = time.time()
    check('keep copy: while queued / sending', sendq.file_keep_until(dict(row, state='queued')) is None and sendq.file_keep_until(dict(row, state='sending')) is None)
    check('keep copy: failed -> not needed', sendq.file_keep_until(dict(row, state='failed', finished=now)) == now)
    check('keep copy: sent -> grace that grows with size', sendq.file_keep_until(dict(row, state='sent', finished=now, file_size=0)) == now + 600
          and sendq.file_keep_until(dict(row, state='sent', finished=now, file_size=256 << 20)) == now + 600 + 1024)
    check('keep copy: uncertain -> late window + grace', sendq.file_keep_until(dict(row, state='uncertain', submitted=now, file_size=0)) == now + sendq.late_secs(row) + 600)

    # ---------------- copying into WeChat's container, cleanup ----------------
    root = TMP + '/wxroot'; os.makedirs(root + '/tmp')
    jr = dict(row, id=row['id'])
    p = wxsend.stage_file(jr, root=root)
    dst = root + p
    check('stage: path as WeChat sees it', p == f'/tmp/wxbrief_send/{row["id"]}/报告 v2.pdf', p)
    check('stage: same bytes, file 0644, dirs 0777', open(dst, 'rb').read() == open(fa['path'], 'rb').read()
          and oct(os.stat(dst).st_mode & 0o777) == '0o644' and oct(os.stat(os.path.dirname(dst)).st_mode & 0o777) == '0o777'
          and oct(os.stat(root + '/tmp/wxbrief_send').st_mode & 0o777) == '0o777')
    try:
        wxsend.stage_file(dict(jr, file_path=TMP + '/gone/x.pdf'), root=root); check('stage: missing file -> Abort no_file', False)
    except wxsend.Abort as e:
        check('stage: missing file -> Abort no_file', e.code == 'no_file')
    try:
        wxsend.stage_file(dict(jr, file_name='../x'), root=root); check('stage: bad name -> Abort', False)
    except wxsend.Abort as e:
        check('stage: bad name -> Abort', e.code == 'bad_name')
    try:
        wxsend.stage_file(dict(jr, file_size=999999), root=root); check('stage: size mismatch -> Abort file_copy, copy removed', False)
    except wxsend.Abort as e:
        check('stage: size mismatch -> Abort file_copy, copy removed', e.code == 'file_copy' and not os.path.exists(os.path.dirname(dst)))
    wxsend.stage_file(jr, root=root)
    for k in (777001, 777002, 777003):
        os.makedirs(f'{root}/tmp/wxbrief_send/{k}'); open(f'{root}/tmp/wxbrief_send/{k}/a', 'w').close()
    os.makedirs(f'{root}/tmp/wxbrief_send/junk')
    rows = {row['id']: dict(row, state='sending'), 777001: dict(row, state='failed', finished=now - 1),
            777002: dict(row, state='sent', finished=now - 10, file_size=0), 777003: dict(row, state='sent', finished=now - 4000, file_size=0)}
    n = wxsend.sweep_wechat(root=root, now=now, job_row=rows.get, log=lambda *a: None)
    left = sorted(os.listdir(root + '/tmp/wxbrief_send'))
    check('sweep WeChat copies: keeps the active job and a fresh sent one; removes failed, old sent, unknown',
          n == 3 and left == sorted([str(row['id']), '777002']), (n, left))

    # staging sweep in VAR: jobs that left the queue, orphans after an hour
    orphan = upload.new_dir(); open(orphan + '/x', 'w').close()
    old = upload.new_dir(); open(old + '/x', 'w').close(); os.utime(old + '/x', (now - 7200, now - 7200)); os.utime(old, (now - 7200, now - 7200))
    c = sendq.conn(); c.execute("update send_queue set state='failed' where id=?", (j2['job_id'],)); c.commit(); c.close()
    upload.sweep()
    check('staging sweep: queued job kept, failed job removed, fresh orphan kept, old orphan removed',
          os.path.exists(fa['path']) and not os.path.exists(fb['path']) and os.path.isdir(orphan) and not os.path.exists(old))

    # ---------------- the sender pastes a file (fake window) ----------------
    fw = FakeWeChat(current='小王')
    staged_for = []
    s = wxsend.Sender(fw, ocr=fw.ocr, sleep=lambda x: None, log=lambda *a: None, shots=TMP + '/shots', may_send=lambda c: True,
                      stage=lambda job: staged_for.append(job['id']) or f'/tmp/wxbrief_send/{job["id"]}/{job["file_name"]}')
    job = {'id': 41, 'chat': 'wxid_b', 'chat_name': '程思哲', 'text': '[文件] 报告 v2.pdf', 'kind': 'file', 'file_name': '报告 v2.pdf',
           'file_path': fa['path'], 'file_size': fa['size']}
    res = s.run(job)
    check('file job: staged before the window, pasted as a file URI list, sent with the 发送 button',
          res[0] == 'submitted' and staged_for == [41] and fw.offered == ['/tmp/wxbrief_send/41/报告 v2.pdf']
          and fw.sent == [('程思哲', '<file /tmp/wxbrief_send/41/报告 v2.pdf>')] and 'return' not in fw.keys, (res, fw.sent))
    check('file job: clipboard released afterwards', fw.clip is None)
    fw2 = FakeWeChat(current='小王')
    s2 = wxsend.Sender(fw2, ocr=fw2.ocr, sleep=lambda x: None, log=lambda *a: None, shots=TMP + '/shots', may_send=lambda c: True,
                       stage=lambda job: (_ for _ in ()).throw(wxsend.Abort('file_copy', '没能把文件放进云微信')))
    try:
        s2.run(job); check('copy failed: stopped before touching the window', False)
    except wxsend.Abort as e:
        check('copy failed: stopped before touching the window', e.code == 'file_copy' and fw2.keys == [] and fw2.sent == [])
    fw3 = FakeWeChat(current='小王')
    fw3.on_paste = lambda f: setattr(f, 'button_label', '取消')
    s3 = wxsend.Sender(fw3, ocr=fw3.ocr, sleep=lambda x: None, log=lambda *a: None, shots=TMP + '/shots', may_send=lambda c: True,
                       stage=lambda job: '/tmp/wxbrief_send/41/x.pdf')
    try:
        s3.run(job); check('file job: wrong button -> stopped, the card taken out again', False)
    except wxsend.Abort as e:
        check('file job: wrong button -> stopped, the card taken out again', e.code == 'no_send_button' and fw3.sent == []
              and not fw3.inputs.get('程思哲') and '文件' in e.note, e.note)
    s4 = wxsend.Sender(FakeWeChat(), ocr=lambda i: '', sleep=lambda x: None, log=lambda *a: None, may_send=lambda c: False,
                       stage=lambda job: staged_for.append('X'))
    try:
        s4.run(job); check('file job outside the list: refused before staging', False)
    except wxsend.Abort as e:
        check('file job outside the list: refused before staging', e.code == 'not_sendable' and 'X' not in staged_for)

    # ---------------- database check for files / pictures ----------------
    import ctx, api  # noqa: E402
    ctx.init_store()
    c = ctx.db()
    c.execute("insert into chats(chat,name,last_local) values('wxid_a','小王',1), ('wxid_b','程思哲',1), ('wxid_e','外人',1), ('filehelper','文件传输助手',1)")
    c.commit(); floor = c.execute('select coalesce(max(id),0) from msgs').fetchone()[0]; c.close()
    t0 = int(time.time())
    def add(chat, typ, text, sender='我', ts=None):
        c = ctx.db()
        cur = c.execute('insert into msgs(chat,local_id,ts,type,sender,text) values(?,?,?,?,?,?)',
                        (chat, int(time.time() * 1000) % 10**9 + os.getpid() + add.n, ts or t0, typ, sender, text))
        add.n += 1; c.commit(); c.close(); return cur.lastrowid
    add.n = 0
    sendq.conn().close()
    def jobrow(**kw):
        r = {'id': 9999, 'chat': 'wxid_a', 'id_floor': floor, 'ts_before': t0, 'text': '', 'kind': 'file', 'file_name': '报告 v2.pdf', 'file_size': 10}
        r.update(kw); return r
    add('wxid_a', 49, '[文件] 别的.pdf'); add('wxid_a', 49, '[文件] 报告 v2.pdf', sender='小王')
    check('file: not matched by another name or by the other side', api.wx_find_sent(jobrow()) is None)
    m = add('wxid_a', 49, '[文件] 报告 v2.pdf')
    check('file: matched by type 49 + [文件] name from 我', api.wx_find_sent(jobrow()) == m)
    check('file: an older message is not taken', api.wx_find_sent(jobrow(ts_before=t0 + 100)) is None)
    pm = add('wxid_a', 3, '[图片]')
    check('picture: matched by type 3 [图片]', api.wx_find_sent(jobrow(file_name='截图 1.png')) == pm)
    check('a plain file is never matched by a picture', api.wx_find_sent(jobrow(file_name='说明.docx')) is None)
    g = add('wxid_a', 47, '[表情]')
    check('gif may become a sticker', api.wx_find_sent(jobrow(file_name='动图.gif')) in (pm, g))
    v = add('wxid_a', 43, '[视频]')
    check('video: type 43 [视频]', api.wx_find_sent(jobrow(file_name='clip.mp4')) == v)
    check('text jobs still match on the text only', api.wx_find_sent(jobrow(kind=None, text='在吗')) is None)
    tm = add('wxid_a', 1, '在吗')
    check('text jobs: matched by text', api.wx_find_sent(jobrow(kind=None, text='在吗')) == tm)
    c = sendq.conn(); c.execute('insert into send_queue(chat, text, state, msg_id, created) values(?,?,?,?,?)', ('wxid_a', 'x', 'sent', m, t0)); c.commit(); c.close()
    check('file: a message already claimed by another job is skipped', api.wx_find_sent(jobrow()) is None)

    # ---------------- HTTP ----------------
    import app, apikeys, tg, pages  # noqa: E402
    from tgfake import Fake  # noqa: E402
    from http.server import ThreadingHTTPServer  # noqa: E402
    os.remove(sendq.PATH)
    shutil.rmtree(upload.STAGE, ignore_errors=True)
    class K:
        state = 'ok'; capture_note = ''
        pending = staticmethod(lambda: False); capturer_alive = staticmethod(lambda: True)
    class IKs: state = 'ok'
    ctx.APIKEYS = apikeys.ApiKeys(); ctx.IK = IKs
    ctx.TGS = tg.Service(TMP, ctx.db, ctx.log, adapter=Fake())
    ctx.TGS.set_config(api_id='1', api_hash='h', proxy='socks5://127.0.0.1:1080'); open(TMP + '/tg.session', 'w').write('s')
    key = ctx.APIKEYS.create('测试')['key']
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.make_handler(K)); PORT = srv.server_address[1]; B = f'http://127.0.0.1:{PORT}'
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    open(sendq.ALIVE, 'w').write('x')

    def post(path, body, ctype, headers=None, auth=True):
        h = {'Content-Type': ctype}
        if auth:
            h['Authorization'] = 'Bearer ' + key
        h.update(headers or {})
        conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=60)
        conn.request('POST', path, body=body, headers=h)
        r = conn.getresponse(); data = r.read(); conn.close()
        return r.status, data, r
    def pj(path, body, ctype, headers=None):
        code, data, _ = post(path, body, ctype, headers)
        try:
            return code, json.loads(data)
        except ValueError:
            return code, {'raw': data[:200]}
    def staging():
        return sorted(os.listdir(upload.STAGE)) if os.path.isdir(upload.STAGE) else []

    # agent: multipart, Chinese name, binary content
    data = os.urandom(200000)
    ct, body = mp_body([('chat', 'wxid_a'), ('file', ('季度 报告.pdf', data))])
    code, r = pj('/api/send_file', body, ct)
    check('agent multipart to an Agent 直发 chat: queued as a file job', code == 200 and r.get('status') == 'queued' and r.get('kind') == 'file'
          and r.get('file_name') == '季度 报告.pdf' and r.get('file_size') == len(data), (code, r))
    jr = sendq.job_row(r['job_id'])
    check('job points at a staged copy with the same bytes', open(jr['file_path'], 'rb').read() == data and jr['via'] == 'allowlist'
          and jr['text'] == '[文件] 季度 报告.pdf')
    # bigger than JSON_MAX, streamed
    bigf = TMP + '/big.bin'
    with open(bigf, 'wb') as fh:
        for _ in range(48):
            fh.write(os.urandom(1 << 20))
    bsz = os.path.getsize(bigf)
    rss0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    conn = http.client.HTTPConnection('127.0.0.1', PORT, timeout=120)
    conn.request('POST', '/api/send_file?' + urllib.parse.urlencode({'chat': 'wxid_a', 'name': '大 文件.bin'}), body=open(bigf, 'rb'),
                 headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/octet-stream', 'Content-Length': str(bsz)})
    rr = conn.getresponse(); r = json.loads(rr.read()); conn.close()
    rss1 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    grow = (rss1 - rss0) / (1 << 20 if sys.platform == 'darwin' else 1 << 10)
    check('raw upload of 48 MB (over the 4 MB JSON limit): queued, byte-exact', rr.status == 200 and r.get('file_size') == bsz
          and hashlib.sha256(open(sendq.job_row(r['job_id'])['file_path'], 'rb').read()).hexdigest() == hashlib.sha256(open(bigf, 'rb').read()).hexdigest(), r)
    check('raw upload streamed: peak memory grew by far less than the file', grow < 24, f'{grow:.1f} MB')
    # raw with headers and an unsafe name
    code, r = pj('/api/send_file', b'hello', 'application/octet-stream', {'X-Chat': 'wxid_a', 'X-File-Name': urllib.parse.quote('../../etc/passwd')})
    check('raw upload via headers: name cleaned of ../', code == 200 and r.get('file_name') == 'passwd'
          and os.path.dirname(os.path.dirname(sendq.job_row(r['job_id'])['file_path'])) == upload.STAGE, (code, r))
    # JSON + base64 still works for WeChat
    import base64
    code, r = pj('/api/send_file', json.dumps({'chat': 'wxid_a', 'name': '小图.png', 'data': base64.b64encode(b'\x89PNG small').decode()}), 'application/json')
    check('JSON + base64 to WeChat: queued; pictures labelled [图片]', code == 200 and r.get('kind') == 'file'
          and sendq.job_row(r['job_id'])['text'] == '[图片] 小图.png', (code, r))
    n_jobs = len(sendq.recent(None, 100)); st0 = staging()
    # refusals: outside the list, and not 直发, before the body is read
    ct, body = mp_body([('chat', 'wxid_e'), ('file', ('x.pdf', b'x' * 100000))])
    code, r = pj('/api/send_file', body, ct)
    check('multipart to a chat outside the sendable list: 403 not_sendable, nothing staged',
          code == 403 and r.get('error') == 'not_sendable' and len(sendq.recent(None, 100)) == n_jobs and staging() == st0, (code, r))
    code, r = pj('/api/send_file?chat=wxid_b&name=a.pdf', b'x' * 1000, 'application/octet-stream')
    check('raw to a sendable chat without Agent 直发: 403 needs_direct, nothing staged',
          code == 403 and r.get('error') == 'needs_direct' and staging() == st0, (code, r))
    ct, body = mp_body([('file', ('x.pdf', b'x' * 1000)), ('chat', 'wxid_b')])
    code, r = pj('/api/send_file', body, ct)
    check('chat after the file: still refused, the staged file removed', code == 403 and r.get('error') == 'needs_direct' and staging() == st0, (code, r))
    code, r = pj('/api/send_file', json.dumps({'chat': 'wxid_e', 'name': 'a.png', 'data': 'eA=='}), 'application/json')
    check('JSON to a chat outside the list: 403', code == 403 and r.get('error') == 'not_sendable')
    code, r = pj('/api/send_file?chat=wxid_a&name=a.pdf', b'x', 'application/octet-stream', {'Authorization': 'Bearer nope'})
    check('bad key: 401', code == 401)
    ct, body = mp_body([('chat', 'wxid_a'), ('file', ('季度 报告.pdf', data))])
    code, r = pj('/api/send_file', body, ct)
    check('the same file again: 409 duplicate, staged copy removed', code == 409 and r.get('error') == 'duplicate' and staging() == st0, (code, r, staging(), st0))
    ct, body = mp_body([('chat', 'wxid_a'), ('file', ('一.txt', b'1111')), ('file', ('二.txt', b'2222'))])
    code, r = pj('/api/send_file', body, ct)
    check('several files: one job each', code == 200 and len(r.get('jobs', [])) == 2 and r['jobs'][1]['file_name'] == '二.txt', (code, r))
    ct, body = mp_body([('chat', 'wxid_a')])
    code, r = pj('/api/send_file', body, ct)
    check('multipart without a file: 400 no_file', code == 400 and r.get('error') == 'no_file', (code, r))
    code, data_, _ = post('/api/send_file?chat=wxid_a&name=a.bin', b'', 'application/octet-stream', {'Transfer-Encoding': 'chunked'})
    check('chunked upload refused (411)', code == 411)
    # Telegram through multipart still works
    ct, body = mp_body([('chat', 'tg:me'), ('text', '说明'), ('file', ('t.pdf', b'%PDF tg'))])
    code, r = pj('/api/send_file', body, ct)
    check('multipart to tg:me: sent as before', code == 200 and r.get('status') == 'sent' and r.get('kind') == 'file', (code, r))

    # the page: 📎 only on sendable WeChat chats
    h = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    check('chat page (sendable): 📎 with its own multipart form, c and n before the file input',
          'action="/chat/send_file"' in h and 'enctype="multipart/form-data"' in h and 'type="file"' in h and 'form="wxfile"' in h
          and h.index('id="wxfile"') < h.index('type="file"'))
    h = urllib.request.urlopen(B + '/chat?c=wxid_e').read().decode()
    check('chat page outside the list: no 📎', 'send_file' not in h and 'type="file"' not in h)
    h = urllib.request.urlopen(B + '/chat?c=tg:me').read().decode()
    check('Telegram chat page: no 📎', 'send_file' not in h)
    import re as _re
    hb = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    nonce = _re.search(r'id="wxfile".*?name="n" value="([0-9a-f]+)"', hb, _re.S).group(1)
    ct, body = mp_body([('c', 'wxid_b'), ('n', nonce), ('f', ('照片 1.jpg', b'\xff\xd8\xff' + os.urandom(5000)))])
    code, out, resp = post('/chat/send_file', body, ct, auth=False)
    pj_ = [j for j in sendq.recent('wxid_b', 10) if j.get('kind') == 'file']
    check('page upload: 303 back to the chat, queued via page (no Agent 直发 needed)', code == 303 and resp.getheader('Location', '').startswith('/chat?c=wxid_b')
          and len(pj_) == 1 and pj_[0]['via'] == 'page' and pj_[0]['file_name'] == '照片 1.jpg', (code, out[:200]))
    code, out, resp = post('/chat/send_file', body, ct, auth=False)
    check('page upload posted twice (same nonce): ignored', code == 303 and len([j for j in sendq.recent('wxid_b', 10) if j.get('kind') == 'file']) == 1)
    hb = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    check('chat page shows the file in the send status', '📎 照片 1.jpg' in hb)
    st0 = staging()
    ct, body = mp_body([('c', 'wxid_e'), ('n', 'n1'), ('f', ('x.jpg', b'x' * 1000))])
    code, out, _ = post('/chat/send_file', body, ct, auth=False)
    check('page upload to a chat outside the list: 403, nothing staged', code == 403 and staging() == st0)
    ct, body = mp_body([('c', 'tg:me'), ('n', 'n2'), ('f', ('x.jpg', b'x'))])
    code, out, _ = post('/chat/send_file', body, ct, auth=False)
    check('page upload to Telegram: refused', code == 403)
    ct, body = mp_body([('c', 'wxid_b'), ('n', 'n3'), ('f', ('y.jpg', b'y' * 10))])
    code, out, _ = post('/chat/send_file', body, ct, {'Origin': 'https://evil.example'}, auth=False)
    check('page upload from another origin: 403 (CSRF)', code == 403 and staging() == st0)
    ct, body = mp_body([('n', 'n4'), ('c', 'wxid_b'), ('f', ('y.jpg', b'y' * 10))])
    code, out, _ = post('/chat/send_file', body, ct, auth=False)
    check('page upload with fields out of order: refused', code == 400 and staging() == st0)
    # one file at most 1 GB (WeChat for desktop); tested with the limit lowered
    check('limit: 1 GB = 1024 MiB', upload.MAX_FILE == 1024 << 20)
    real_max = upload.MAX_FILE; upload.MAX_FILE = 100000
    st0 = staging()
    code, r = pj('/api/send_file?chat=wxid_a&name=big.bin', b'x' * 100001, 'application/octet-stream')
    check('raw over the limit: 413 file_too_large before reading, nothing staged', code == 413 and r.get('error') == 'file_too_large'
          and '1 GB' in r.get('message', '') and staging() == st0, (code, r))
    code, r = pj('/api/send_file?chat=wxid_a&name=ok.bin', b'y' * 100000, 'application/octet-stream')
    check('raw exactly at the limit: queued', code == 200 and r.get('file_size') == 100000, (code, r))
    st0 = staging()
    ct, body = mp_body([('chat', 'wxid_a'), ('file', ('小.txt', b'small')), ('file', ('big.bin', os.urandom(150000)))])
    code, r = pj('/api/send_file', body, ct)
    check('multipart with a file over the limit: 413, all staged parts removed', code == 413 and r.get('error') == 'file_too_large'
          and staging() == st0, (code, r))
    fbig = staged('大.bin', b'z' * 100001)
    try:
        sendq.enqueue_file('wxid_a', '小王', fbig['path'], fbig['name'], fbig['size'], fbig['sha'], 'allowlist', 0); check('queue refuses over the limit', False)
    except sendq.QueueError as e:
        check('queue refuses over the limit (413)', e.status == 413 and e.code == 'file_too_large')
    upload.remove_dir(os.path.dirname(fbig['path']))
    upload.MAX_FILE = real_max
    check('page script checks 1 GB before uploading', '1073741824' in urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode())
    hb = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    check('chat page: keyboard handling (visualViewport, bar fixed above the keyboard, room for it)',
          'visualViewport' in hb and "classList.add('kb')" in hb and 'kbph' in hb and '.compose.kb{position:fixed' in hb)
    check('chat page: stays on the newest message (ResizeObserver, pageshow, image loads)',
          'ResizeObserver' in hb and "'pageshow'" in hb and "document.images" in hb)
    os.remove(sendq.ALIVE)
    real_lazy = api.runenv.LAZYCAT; api.runenv.LAZYCAT = False
    code, r = pj('/api/send_file?chat=wxid_a&name=a.pdf', b'x', 'application/octet-stream')
    check('no sender on this machine: refused (400 wechat_send_unsupported)', code == 400 and r.get('error') == 'wechat_send_unsupported', (code, r))
    api.runenv.LAZYCAT = real_lazy
    help_ = urllib.request.urlopen(B + '/api/help?for=all').read().decode()
    check('help documents WeChat files (multipart, raw, Agent 直发, 1 GB as WeChat)', '发文件/图片（懒猫版）' in help_ and '与微信桌面版官方上限一致' in help_ and '-F file=@' in help_
          and 'application/octet-stream' in help_ and 'needs_direct' in help_ and '{base}' not in help_)
    srv.shutdown()
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
