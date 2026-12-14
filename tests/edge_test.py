"""The public entrance (content/edge.py): TLS after the PROXY header, logins, rate limits, what reaches the worker.
Needs the openssl command for a throw-away certificate."""
import http.server, json, os, socket, ssl, subprocess, sys, tempfile, threading, time

TMP = tempfile.mkdtemp()
os.environ['EDGE_DIR'] = TMP + '/edge'
up_srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), None)
SEEN = []


class Up(http.server.BaseHTTPRequestHandler):
    def _any(self):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n) if n else b''
        SEEN.append({'path': self.path, 'headers': dict(self.headers), 'body': body})
        out = json.dumps({'path': self.path, 'body': body.decode()}).encode()
        self.send_response(200); self.send_header('Content-Length', str(len(out))); self.end_headers()
        self.wfile.write(out)
    do_GET = do_POST = _any

    def log_message(self, *a):
        pass


up_srv.RequestHandlerClass = Up
threading.Thread(target=up_srv.serve_forever, daemon=True).start()
os.environ['EDGE_UPSTREAM_HOST'], os.environ['EDGE_UPSTREAM_PORT'] = '127.0.0.1', str(up_srv.server_address[1])
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'content'))
import edge  # noqa: E402

edge.log = lambda *a: None
ok = True


def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    ok = ok and bool(cond)


crt, key = TMP + '/c.crt', TMP + '/c.key'
subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-out', crt, '-days', '2',
                '-subj', '/CN=brief.test'], check=True, capture_output=True)
sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); sctx.load_cert_chain(crt, key)
edge._save(edge.CFG, {'domain': 'brief.test', 'enabled': True})
pw = edge.set_password()
srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(16)
PORT = srv.getsockname()[1]


def acceptor():
    while True:
        c, _ = srv.accept()
        threading.Thread(target=edge.serve_conn, args=(c, lambda: sctx), daemon=True).start()


threading.Thread(target=acceptor, daemon=True).start()
cctx = ssl.create_default_context(); cctx.check_hostname = False; cctx.verify_mode = ssl.CERT_NONE


def req(method, path, headers=None, body=b'', ip='203.0.113.7', proxy=True, host='brief.test:40940'):
    s = socket.create_connection(('127.0.0.1', PORT), timeout=10)
    if proxy:
        s.sendall(f'PROXY TCP4 {ip} 10.0.0.1 5555 40940\r\n'.encode())
    try:
        t = cctx.wrap_socket(s, server_hostname='brief.test')
    except (ssl.SSLError, OSError):
        return None
    h = {'Host': host, 'Content-Length': str(len(body))}
    h.update(headers or {})
    t.sendall((f'{method} {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in h.items()) + '\r\n').encode() + body)
    data = b''
    while True:
        try:
            d = t.recv(65536)
        except (ssl.SSLError, OSError):
            break
        if not d:
            break
        data += d
    t.close()
    head, _, b = data.partition(b'\r\n\r\n')
    lines = head.decode('latin-1').split('\r\n')
    hd = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(':'); hd.setdefault(k.strip().lower(), []).append(v.strip())
    return {'status': int(lines[0].split()[1]) if lines[0] else 0, 'h': hd, 'body': b}


try:
    r = req('GET', '/settings')
    check('no login: page redirects to the login', r['status'] == 303 and r['h']['location'][0].startswith('/_edge/login?next=%2Fsettings') and not SEEN, r)
    check('no PROXY header: dropped before TLS', req('GET', '/', proxy=False) is None or req('GET', '/', proxy=False)['status'] == 0)
    for path in ('/api/status', '/api/send', '/api/help', '/healthz', '/api'):
        r = req('GET', path, {'Authorization': 'Bearer x'})
        check(f'{path}: not served on the public entrance (with a key)', r['status'] == 404 and not SEEN, r['status'])
    r = req('POST', '/api/send', {'Authorization': 'Bearer x', 'Content-Type': 'application/json'}, b'{"chat":"filehelper","text":"x"}')
    check('POST /api/send: not served, nothing reaches the worker', r['status'] == 404 and not SEEN)
    check('wrong Host: refused', req('GET', '/settings', host='other.example')['status'] == 421)
    check('POST without login: 401, nothing forwarded', req('POST', '/wx/sendable', body=b'add=x')['status'] == 401 and not SEEN)

    # password
    n = len(SEEN)
    r = req('POST', '/_edge/login', {'Content-Type': 'application/x-www-form-urlencoded'}, b'pw=wrong&next=/settings', ip='198.51.100.1')
    check('wrong password: 401', r['status'] == 401 and len(SEEN) == n)
    r = req('POST', '/_edge/login', {'Origin': 'https://evil.example'}, ('pw=' + pw).encode(), ip='198.51.100.9')
    check('password POST from another site: refused', r['status'] == 403)
    r = req('POST', '/_edge/login', {}, ('pw=' + pw + '&next=/settings').encode(), ip='198.51.100.9')
    cookie = r['h'].get('set-cookie', [''])[0]
    check('right password: cookie (Secure, HttpOnly, long) and back to the page', r['status'] == 303 and r['h']['location'] == ['/settings']
          and 'Secure' in cookie and 'HttpOnly' in cookie and 'Max-Age=34560000' in cookie, r)
    tok = cookie.split(';')[0].split('=', 1)[1]
    r = req('GET', '/settings?x=1', {'Cookie': f'a=1; {edge.COOKIE}={tok}; b=2'})
    check('logged in: page forwarded', r['status'] == 200 and SEEN[-1]['path'] == '/settings?x=1')
    check('logged in: our cookie is not passed on, others are', SEEN[-1]['headers'].get('Cookie') == 'a=1; b=2', SEEN[-1]['headers'])
    req('GET', '/chat?c=x', {'Cookie': f'{edge.COOKIE}={tok}', 'X-Forwarded-For': '1.2.3.4', 'X-Forwarded-Host': 'evil'})
    s = SEEN[-1]['headers']
    check('forwarded: real source from the PROXY header, spoofed headers replaced', s.get('X-Forwarded-For') == '203.0.113.7'
          and s.get('X-Forwarded-Host') == 'brief.test:40940' and s.get('X-Forwarded-Proto') == 'https', s)
    r = req('GET', '/api/messages', {'Cookie': f'{edge.COOKIE}={tok}'})
    check('logged in: /api/* still not served', r['status'] == 404 and SEEN[-1]['path'] == '/chat?c=x')
    big = b'x' * 300000
    r = req('POST', '/upload', {'Cookie': f'{edge.COOKIE}={tok}'}, big)
    check('logged in: a large body goes through whole', r['status'] == 200 and SEEN[-1]['body'] == big)
    check('next= cannot leave the site', edge._safe_next('//evil.example/') == '/' and edge._safe_next('https://x') == '/'
          and edge._safe_next('/settings#bots') == '/settings#bots')

    # rate limit: 5 failures from one address, then that address waits (even with the right password)
    for i in range(5):
        req('POST', '/_edge/login', {}, b'pw=nope', ip='192.0.2.5')
    r = req('POST', '/_edge/login', {}, ('pw=' + pw).encode(), ip='192.0.2.5')
    check('5 failures from one address: 429 even with the right password', r['status'] == 429, r['status'])
    r = req('POST', '/_edge/login', {}, ('pw=' + pw).encode(), ip='192.0.2.6')
    check('another address still logs in', r['status'] == 303)
    edge.FAILS[:] = [(time.time(), f'10.9.{i}.1') for i in range(edge.ALL_FAILS)]
    r = req('POST', '/_edge/login', {}, ('pw=' + pw).encode(), ip='192.0.2.77')
    check('50 failures in an hour from anywhere: password logins pause', r['status'] == 429 and '暂停' in r['body'].decode())
    edge.FAILS[:] = []

    # one-time link: GET only shows a button (link previews), POST logs in once
    lt = edge.new_link()
    r = req('GET', '/_edge/link/' + lt)
    check('link GET: a button, not a login (a preview does not use it up)', r['status'] == 200 and 'set-cookie' not in r['h'] and edge.link_valid(lt))
    r = req('POST', '/_edge/link/' + lt)
    check('link POST: logged in', r['status'] == 303 and edge.COOKIE + '=' in r['h'].get('set-cookie', [''])[0])
    check('link used up', req('POST', '/_edge/link/' + lt)['status'] == 404 and not edge.link_valid(lt))
    check('made-up link: 404', req('GET', '/_edge/link/abc', ip='192.0.2.50')['status'] == 404)

    # logout and revoke
    r = req('POST', '/_edge/logout', {'Cookie': f'{edge.COOKIE}={tok}'})
    check('logout: session gone', r['status'] == 303 and req('GET', '/settings', {'Cookie': f'{edge.COOKIE}={tok}'})['status'] == 303)
    check('frpc config: token from the environment, PROXY v1, only the local listener', 'proxyProtocolVersion = "v1"' in
          open(edge.Edge().frpc_conf({'frps': 'office.example:7777', 'remote_port': 40940, 'token': 'SECRET'})).read()
          and 'SECRET' not in open(edge.D + '/frpc.toml').read() and 'localIP = "127.0.0.1"' in open(edge.D + '/frpc.toml').read())
    check('files are private', all(oct(os.stat(p).st_mode)[-3:] == '600' for p in (edge.PW, edge.SESS, edge.LINKS)))
except Exception:
    import traceback; traceback.print_exc(); ok = False

print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
