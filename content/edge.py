"""brief's public entrance over frp (service "edge"; off until set up with `edge.py setup`).

frp only forwards TCP, so this service is the HTTPS server itself:
  phone --HTTPS--> frps (office) --frp--> frpc (this container) --PROXY header + TLS--> here --HTTP--> worker:3000
- TLS ends here, with a Let's Encrypt certificate for the domain (lego, DNS check through Cloudflare, renewed 30 days
  before it runs out). Nothing between the phone and this container sees the traffic.
- Every page needs a login of its own (the Lazycat gateway is not in this path): a one-time login link or the
  password, then a long-lived cookie. Wrong passwords and bad links are rate-limited per source address (from the
  PROXY header frpc puts in front of every connection; connections without one are dropped) and in total.
- Only the web pages: /api/* (the agents' Bearer interface) and /healthz are not served here at all, logged in or
  not; agents keep using the Lazycat address. No page needs them (the pages' own requests use other paths).
- Only the worker's web port is forwarded; nothing else in the app is reachable from here.
Off switch: `edge.py off` (frpc stops within 10 s, the public port goes away; the Lazycat entrance is untouched).
"""
import hashlib, hmac, html, json, os, secrets, select, socket, ssl, subprocess, sys, threading, time
from urllib.parse import parse_qs, quote, urlsplit

VAR = os.environ.get('VAR', '/lzcapp/var')
D = os.environ.get('EDGE_DIR', VAR + '/edge')
CFG = D + '/config.json'            # domain, frps (host:port), token, remote_port, enabled
CF_TOKEN = D + '/cf_token'          # Cloudflare API token (DNS edit on the domain's zone), for the certificate
PW = D + '/password.json'
SESS = D + '/sessions.json'
LINKS = D + '/links.json'
CERTS = D + '/lego'
BIN = os.environ.get('EDGE_BIN', '/lzcapp/pkg/content/bin')
LISTEN = ('127.0.0.1', int(os.environ.get('EDGE_PORT', '8443')))      # only frpc, in this container, connects
UPSTREAM = (os.environ.get('EDGE_UPSTREAM_HOST', 'worker'), int(os.environ.get('EDGE_UPSTREAM_PORT', '3000')))
COOKIE = 'brief_edge'
SESSION_SECS = 400 * 86400          # idle time after which a login runs out
LINK_SECS = 7 * 86400
IP_FAILS, IP_WINDOW = 5, 900        # 5 failures in 15 minutes: that address waits
ALL_FAILS, ALL_WINDOW = 50, 3600    # 50 failures in an hour from anywhere: password logins pause (links still work)
HEAD_MAX = 32768
IDLE = 600                          # a forwarded connection with no traffic either way for this long is closed

LOCK = threading.RLock()
FAILS = []                          # (time, ip)


def log(*a):
    print(time.strftime('%m-%d %H:%M:%S'), 'edge:', *a, flush=True)


# ---------------------------------------------------------------- small files (0600)
def _load(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(p, v):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = p + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(v, f)
    os.replace(tmp, p)


def config():
    return _load(CFG, {})


def _h(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


# ---------------------------------------------------------------- password, links, sessions
def set_password(pw=None):
    pw = pw or secrets.token_urlsafe(18)
    salt = secrets.token_hex(16)
    n = 200000
    _save(PW, {'salt': salt, 'n': n, 'hash': hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(salt), n).hex()})
    return pw


def password_ok(pw):
    p = _load(PW, None)
    if not p or not pw:
        return False
    got = hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(p['salt']), p['n']).hex()
    return hmac.compare_digest(got, p['hash'])


def new_link():
    tok = secrets.token_urlsafe(24)
    with LOCK:
        links = {k: v for k, v in _load(LINKS, {}).items() if v > time.time()}
        links[_h(tok)] = time.time() + LINK_SECS
        _save(LINKS, links)
    return tok


def link_valid(tok):
    return _load(LINKS, {}).get(_h(tok or ''), 0) > time.time()


def use_link(tok):
    with LOCK:
        links = _load(LINKS, {})
        ok = links.pop(_h(tok or ''), 0) > time.time()
        _save(LINKS, links)
        return ok


def new_session(ip, ua):
    tok = secrets.token_urlsafe(32)
    with LOCK:
        s = _sessions()
        s[_h(tok)] = {'c': int(time.time()), 'l': int(time.time()), 'ip': ip, 'ua': (ua or '')[:120]}
        _save(SESS, s)
    return tok


def _sessions():
    now = time.time()
    return {k: v for k, v in _load(SESS, {}).items() if now - v.get('l', 0) < SESSION_SECS}


def session_ok(tok):
    if not tok:
        return False
    with LOCK:
        s = _sessions()
        v = s.get(_h(tok))
        if not v:
            return False
        if time.time() - v['l'] > 3600:         # last seen, written at most once an hour
            v['l'] = int(time.time())
            _save(SESS, s)
        return True


def drop_session(tok):
    with LOCK:
        s = _sessions()
        s.pop(_h(tok or ''), None)
        _save(SESS, s)


# ---------------------------------------------------------------- rate limit
def _fails_now():
    now = time.time()
    FAILS[:] = [(t, ip) for t, ip in FAILS if now - t < max(IP_WINDOW, ALL_WINDOW)]
    return now


def limited(ip):
    with LOCK:
        now = _fails_now()
        return sum(1 for t, i in FAILS if i == ip and now - t < IP_WINDOW) >= IP_FAILS


def password_paused():
    with LOCK:
        now = _fails_now()
        return sum(1 for t, _ in FAILS if now - t < ALL_WINDOW) >= ALL_FAILS


def failed(ip, what):
    with LOCK:
        _fails_now()
        FAILS.append((time.time(), ip))
    log('login failed:', what, 'from', ip)


# ---------------------------------------------------------------- HTTP plumbing
class Req:
    def __init__(self, method, target, version, headers, rest):
        self.method, self.target, self.version, self.headers, self.rest = method, target, version, headers, rest
        u = urlsplit(target)
        self.path, self.query = u.path, parse_qs(u.query)

    def get(self, name, default=''):
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return default

    def cookie(self, name):
        for part in self.get('Cookie').split(';'):
            k, _, v = part.strip().partition('=')
            if k == name:
                return v
        return ''


def read_head(s):
    buf = b''
    while b'\r\n\r\n' not in buf:
        if len(buf) > HEAD_MAX:
            return None
        d = s.recv(8192)
        if not d:
            return None
        buf += d
    head, rest = buf.split(b'\r\n\r\n', 1)
    lines = head.decode('latin-1').split('\r\n')
    parts = lines[0].split(' ')
    if len(parts) != 3 or not parts[2].startswith('HTTP/'):
        return None
    headers = []
    for ln in lines[1:]:
        k, sep, v = ln.partition(':')
        if not sep or not k or k != k.strip():
            return None                 # obs-fold, spaces before the colon: refused (no guessing about framing)
        headers.append((k, v.strip()))
    return Req(parts[0], parts[1], parts[2], headers, rest)


def respond(s, status, body='', ctype='text/html; charset=utf-8', extra=()):
    b = body.encode() if isinstance(body, str) else body
    h = [f'HTTP/1.1 {status}', f'Content-Type: {ctype}', f'Content-Length: {len(b)}', 'Connection: close',
         'Cache-Control: no-store', 'X-Frame-Options: DENY', 'X-Content-Type-Options: nosniff',
         'Referrer-Policy: no-referrer', 'Strict-Transport-Security: max-age=31536000'] + list(extra)
    s.sendall(('\r\n'.join(h) + '\r\n\r\n').encode() + b)


def cookie_header(tok, max_age=SESSION_SECS):
    return f'Set-Cookie: {COOKIE}={tok}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax'


PAGE = ('<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,'
        'initial-scale=1"><title>brief 登录</title><style>body{font-family:-apple-system,system-ui,sans-serif;max-width:'
        '420px;margin:12vh auto;padding:0 20px;color:#222}input,button{font-size:17px;width:100%;box-sizing:border-box;'
        'padding:12px;margin:8px 0;border-radius:8px;border:1px solid #bbb}button{background:#07c160;color:#fff;border:0}'
        '.err{color:#c00}.sub{color:#777;font-size:14px}</style></head><body><h2>brief</h2>{body}</body></html>')


def page(body):
    return PAGE.replace('{body}', body)


def login_page(msg='', nxt='/'):
    err = f'<p class="err">{html.escape(msg)}</p>' if msg else ''
    return page(err + '<form method="post" action="/_edge/login"><input type="hidden" name="next" value="'
                + html.escape(nxt) + '"><input type="password" name="pw" placeholder="密码" autocomplete="current-password"'
                ' autofocus required><button>登录</button></form><p class="sub">登录一次后这台设备会保持登录。</p>')


def _form(req, s):
    n = int(req.get('Content-Length') or 0)
    if n > 4096:
        return None
    body = req.rest
    while len(body) < n:
        d = s.recv(n - len(body))
        if not d:
            break
        body += d
    return {k: v[0] for k, v in parse_qs(body[:n].decode('utf-8', 'replace')).items()}


def _safe_next(n):
    return n if n.startswith('/') and not n.startswith('//') and '\\' not in n else '/'


def host_ok(req, domain):
    h = req.get('Host').lower()
    return h == domain or h.startswith(domain + ':')


def same_origin(req):
    o = req.get('Origin')
    return not o or o == 'null' or urlsplit(o).netloc.lower() == req.get('Host').lower()


DROP = {'connection', 'keep-alive', 'proxy-connection', 'upgrade', 'te', 'trailer', 'forwarded', 'x-forwarded-for',
        'x-forwarded-host', 'x-forwarded-proto', 'x-real-ip', 'cf-connecting-ip', 'true-client-ip'}


def upstream_head(req, ip):
    out = [f'{req.method} {req.target} HTTP/1.0']
    for k, v in req.headers:
        lk = k.lower()
        if lk in DROP:
            continue
        if lk == 'cookie':
            v = '; '.join(p.strip() for p in v.split(';') if p.strip() and p.strip().partition('=')[0] != COOKIE)
            if not v:
                continue
        out.append(f'{k}: {v}')
    out += [f'X-Forwarded-For: {ip}', 'X-Forwarded-Proto: https', f'X-Forwarded-Host: {req.get("Host")}',
            'Connection: close']
    return ('\r\n'.join(out) + '\r\n\r\n').encode('latin-1')


def forward(cs, req, ip):
    us = socket.create_connection(UPSTREAM, timeout=15)
    try:
        us.sendall(upstream_head(req, ip) + req.rest)
        us.settimeout(None); cs.settimeout(None)
        client_open = True
        while True:
            # one thread for both directions: an SSL socket is never read and written from two threads at once
            if client_open and isinstance(cs, ssl.SSLSocket) and cs.pending():
                ready = [cs]
            else:
                ready, _, _ = select.select([cs, us] if client_open else [us], [], [], IDLE)
                if not ready:
                    return
            for r in ready:
                d = r.recv(65536)
                if r is us:
                    if not d:
                        return              # the worker closes after each response (HTTP/1.0)
                    cs.sendall(d)
                elif not d:
                    client_open = False     # the request is complete; wait for the answer
                else:
                    us.sendall(d)
    finally:
        us.close()


def handle_request(cs, req, ip, cfg):
    domain = cfg['domain'].lower()
    if not host_ok(req, domain):
        return respond(cs, '421 Misdirected Request', 'wrong host', 'text/plain')
    p = req.path
    if p.startswith('/api/') or p == '/api' or p == '/healthz':
        return respond(cs, '404 Not Found', 'not here: the API is only on the Lazycat address', 'text/plain')
    if p == '/_edge/login':
        if req.method != 'POST':
            return respond(cs, '200 OK', login_page(nxt=_safe_next(req.query.get('next', ['/'])[0])))
        if not same_origin(req):
            return respond(cs, '403 Forbidden', 'cross-site', 'text/plain')
        if limited(ip):
            return respond(cs, '429 Too Many Requests', login_page('尝试次数过多，请 15 分钟后再试。'))
        if password_paused():
            return respond(cs, '429 Too Many Requests', login_page('密码登录暂停一小时（失败次数过多），可用登录链接。'))
        f = _form(req, cs) or {}
        if not password_ok(f.get('pw', '')):
            failed(ip, 'password')
            return respond(cs, '401 Unauthorized', login_page('密码不对。', _safe_next(f.get('next', '/'))))
        tok = new_session(ip, req.get('User-Agent'))
        log('login with the password from', ip)
        return respond(cs, '303 See Other', '', extra=(cookie_header(tok), 'Location: ' + _safe_next(f.get('next', '/'))))
    if p.startswith('/_edge/link/'):
        tok = p[len('/_edge/link/'):]
        if limited(ip):
            return respond(cs, '429 Too Many Requests', page('<p class="err">尝试次数过多，请 15 分钟后再试。</p>'))
        if req.method != 'POST':
            # a GET only shows the button: link previews (Telegram, WeChat) fetch the URL and must not use it up
            if not link_valid(tok):
                failed(ip, 'link')
                return respond(cs, '404 Not Found', page('<p class="err">这个登录链接无效或已用过。</p>'))
            return respond(cs, '200 OK', page('<form method="post"><button>登录 brief</button></form>'
                                              '<p class="sub">登录一次后这台设备会保持登录。</p>'))
        if not same_origin(req):
            return respond(cs, '403 Forbidden', 'cross-site', 'text/plain')
        if not use_link(tok):
            failed(ip, 'link')
            return respond(cs, '404 Not Found', page('<p class="err">这个登录链接无效或已用过。</p>'))
        s = new_session(ip, req.get('User-Agent'))
        log('login with a link from', ip)
        return respond(cs, '303 See Other', '', extra=(cookie_header(s), 'Location: /'))
    if p == '/_edge/logout':
        if req.method == 'POST' and same_origin(req):
            drop_session(req.cookie(COOKIE))
            return respond(cs, '303 See Other', '', extra=(cookie_header('', 0), 'Location: /_edge/login'))
        return respond(cs, '200 OK', page('<form method="post"><button>退出登录</button></form>'))
    if session_ok(req.cookie(COOKIE)):
        return forward(cs, req, ip)
    if req.method in ('GET', 'HEAD'):
        return respond(cs, '303 See Other', '', extra=('Location: /_edge/login?next=' + quote(req.target, safe=''),))
    return respond(cs, '401 Unauthorized', 'login needed', 'text/plain')


def proxy_header(s):
    """frpc's PROXY v1 line ('PROXY TCP4 src dst sport dport\\r\\n'), taken off the socket without reading past it
    (TLS starts right after). Returns the source address, or None (no header: dropped)."""
    s.settimeout(10)
    for _ in range(20):                 # the line may come in more than one segment
        peek = s.recv(108, socket.MSG_PEEK)
        end = peek.find(b'\r\n')
        if end >= 0 or not peek or len(peek) >= 108 or not b'PROXY '.startswith(peek[:6]):
            break
        time.sleep(0.05)
    if not peek.startswith(b'PROXY ') or end < 0:
        return None
    line = s.recv(end + 2).decode('ascii', 'replace').split()
    if len(line) == 6 and line[1] in ('TCP4', 'TCP6'):
        return line[2]
    return None


def serve_conn(raw, ctx_get):
    cs = raw
    try:
        ip = proxy_header(raw)
        if not ip:
            return
        ctx = ctx_get()
        if not ctx:
            return
        cs = ctx.wrap_socket(raw, server_side=True)
        cs.settimeout(30)
        req = read_head(cs)
        if not req:
            return respond(cs, '400 Bad Request', 'bad request', 'text/plain')
        cfg = config()
        if not cfg.get('domain'):
            return
        handle_request(cs, req, ip, cfg)
    except (OSError, ssl.SSLError, ValueError):
        pass
    finally:
        try:
            cs.close()
        except OSError:
            pass


# ---------------------------------------------------------------- certificate (lego) and frpc
class Edge:
    def __init__(self):
        self.ctx = None
        self.ctx_mtime = 0
        self.frpc = None
        self.lego_try = 0

    def cert_paths(self, domain):
        return CERTS + f'/certificates/{domain}.crt', CERTS + f'/certificates/{domain}.key'

    def context(self):
        cfg = config()
        if not cfg.get('domain'):
            return None
        crt, key = self.cert_paths(cfg['domain'])
        try:
            m = os.path.getmtime(crt)
        except OSError:
            return None
        if m != self.ctx_mtime:
            c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            c.minimum_version = ssl.TLSVersion.TLSv1_2
            c.load_cert_chain(crt, key)
            self.ctx, self.ctx_mtime = c, m
            log('certificate loaded for', cfg['domain'])
        return self.ctx

    def cert_days_left(self, domain):
        crt, _ = self.cert_paths(domain)
        if not os.path.exists(crt):
            return -1
        try:
            info = ssl._ssl._test_decode_cert(crt)
            return (ssl.cert_time_to_seconds(info['notAfter']) - time.time()) / 86400
        except Exception:
            return -1

    def lego(self, cfg):
        """Get or renew the certificate (DNS check through Cloudflare). At most one try every 6 hours."""
        if time.time() - self.lego_try < 6 * 3600:
            return
        self.lego_try = time.time()
        try:
            tok = open(CF_TOKEN).read().strip()
        except OSError:
            log('no Cloudflare token (', CF_TOKEN, '): no certificate'); return
        have = os.path.exists(self.cert_paths(cfg['domain'])[0])
        # lego 5: `run` gets or renews. No e-mail (the account is a local id). A fixed wait instead of lego's own
        # propagation checks, which query name servers directly and fail behind proxies that intercept DNS.
        cmd = [BIN + '/lego', 'run', '--accept-tos', '--account-id', 'wxbrief', '--path', CERTS, '--dns', 'cloudflare',
               '--dns.propagation.wait', '60s', '--domains', cfg['domain'], '--renew-days', '30', '--no-random-sleep',
               '--log.format', 'text']
        env = dict(os.environ, CF_DNS_API_TOKEN=tok, CLOUDFLARE_DNS_API_TOKEN=tok)
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
        out = (r.stdout + r.stderr).strip().splitlines()
        log('lego', 'renew' if have else 'run', 'exit', r.returncode, '|', ' / '.join(out[-4:])[:600])

    def frpc_conf(self, cfg):
        host, _, port = cfg['frps'].rpartition(':')
        p = D + '/frpc.toml'
        with open(p, 'w') as f:
            f.write(f'serverAddr = "{host}"\nserverPort = {int(port)}\nloginFailExit = false\n'
                    'auth.token = "{{ .Envs.EDGE_FRP_TOKEN }}"\nlog.to = "console"\nlog.level = "warn"\n'
                    f'[[proxies]]\nname = "{cfg.get("name", "wxbrief-edge")}"\ntype = "tcp"\n'
                    f'localIP = "{LISTEN[0]}"\nlocalPort = {LISTEN[1]}\nremotePort = {int(cfg["remote_port"])}\n'
                    'transport.proxyProtocolVersion = "v1"\n')
        return p

    def tick(self):
        cfg = config()
        on = bool(cfg.get('enabled') and cfg.get('domain') and cfg.get('frps') and cfg.get('remote_port'))
        if on and self.cert_days_left(cfg['domain']) < 30:
            self.lego(cfg)
        running = self.frpc is not None and self.frpc.poll() is None
        want = on and self.context() is not None
        if running and not want:
            self.frpc.terminate(); self.frpc.wait(10); self.frpc = None
            log('frpc stopped (edge off)')
        elif want and not running:
            if self.frpc is not None:
                log('frpc exited', self.frpc.returncode, '; starting again')
            env = dict(os.environ, EDGE_FRP_TOKEN=cfg.get('token', ''))
            self.frpc = subprocess.Popen([BIN + '/frpc', '-c', self.frpc_conf(cfg)], env=env)
            log('frpc started:', cfg['frps'], '->', 'remote port', cfg['remote_port'])

    def run(self):
        os.makedirs(D, mode=0o700, exist_ok=True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(LISTEN); srv.listen(64)
        threading.Thread(target=self._accept, args=(srv,), daemon=True).start()
        log('listening on', LISTEN, '(only frpc connects)')
        while True:
            try:
                self.tick()
            except Exception as e:
                log('tick error', repr(e))
            time.sleep(10)

    def _accept(self, srv):
        while True:
            c, _ = srv.accept()
            threading.Thread(target=serve_conn, args=(c, self.context), daemon=True).start()


# ---------------------------------------------------------------- command line (inside the edge container)
def main(argv):
    cmd = argv[1] if len(argv) > 1 else 'run'
    if cmd == 'run':
        return Edge().run()
    if cmd == 'setup':                  # setup <domain> <frps host:port> <remote port>; token and CF token on stdin
        tok, cf = sys.stdin.read().split()[:2]
        c = config()
        c.update({'domain': argv[2], 'frps': argv[3], 'remote_port': int(argv[4]), 'token': tok, 'enabled': True})
        _save(CFG, c)
        fd = os.open(CF_TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(cf)
        print('saved; edge starts within 10 s')
    elif cmd in ('on', 'off'):
        c = config(); c['enabled'] = cmd == 'on'; _save(CFG, c); print('edge', cmd)
    elif cmd == 'password':
        print(set_password())
    elif cmd == 'link':
        c = config()
        port = c.get('remote_port')
        print(f'https://{c.get("domain")}{":" + str(port) if port and port != 443 else ""}/_edge/link/{new_link()}')
    elif cmd == 'revoke':
        _save(SESS, {}); _save(LINKS, {}); print('all logins and links revoked')
    elif cmd == 'status':
        c = {k: v for k, v in config().items() if k != 'token'}
        print(json.dumps({'config': c, 'sessions': len(_sessions()), 'password_set': os.path.exists(PW),
                          'cert_days_left': round(Edge().cert_days_left(c.get('domain', '')), 1)}, ensure_ascii=False))
    else:
        print('usage: edge.py run|setup|on|off|password|link|revoke|status')


if __name__ == '__main__':
    main(sys.argv)
