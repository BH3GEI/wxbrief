"""Headless Chrome over CDP, stdlib only (build machines: macOS Chrome path)."""
import base64, json, os, socket, subprocess, tempfile, time, urllib.request
from urllib.parse import urlsplit

CHROME = os.environ.get('CHROME', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')


class Chrome:
    def __enter__(self):
        os.environ['no_proxy'] = os.environ['NO_PROXY'] = '*'
        self.port = 9300 + os.getpid() % 500
        self.p = subprocess.Popen([CHROME, '--headless=new', f'--remote-debugging-port={self.port}', f'--user-data-dir={tempfile.mkdtemp()}',
                                   '--mute-audio', '--no-first-run', '--hide-scrollbars', '--no-proxy-server', 'about:blank'],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tabs = []
        for _ in range(150):
            try:
                tabs = json.load(urllib.request.urlopen(f'http://127.0.0.1:{self.port}/json'))
                if tabs:
                    break
            except OSError:
                time.sleep(0.2)
        self._ws(next(t for t in tabs if t['type'] == 'page')['webSocketDebuggerUrl'])
        return self

    def __exit__(self, *a):
        self.p.terminate()

    def _ws(self, url):
        u = urlsplit(url)
        self.s = socket.create_connection((u.hostname, u.port))
        self.s.sendall((f'GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                        f'Sec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
        buf = b''
        while b'\r\n\r\n' not in buf:
            buf += self.s.recv(4096)
        self.buf, self.n = buf.split(b'\r\n\r\n', 1)[1], 0

    def _read(self, n):
        while len(self.buf) < n:
            self.buf += self.s.recv(1 << 20)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, method, **params):
        self.n += 1
        data = json.dumps({'id': self.n, 'method': method, 'params': params}).encode()
        mask, ln = os.urandom(4), len(data)
        hdr = bytes([0x81]) + (bytes([0x80 | ln]) if ln < 126 else bytes([0x80 | 126]) + ln.to_bytes(2, 'big') if ln < 65536
                               else bytes([0x80 | 127]) + ln.to_bytes(8, 'big'))
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        while True:
            payload = b''
            while True:
                b0, b1 = self._read(2)
                ln = b1 & 0x7f
                ln = int.from_bytes(self._read(2), 'big') if ln == 126 else int.from_bytes(self._read(8), 'big') if ln == 127 else ln
                payload += self._read(ln)
                if b0 & 0x80:
                    break
            msg = json.loads(payload)
            if msg.get('id') == self.n:
                return msg.get('result', msg)

    def phone(self):
        self.send('Emulation.setDeviceMetricsOverride', width=390, height=844, deviceScaleFactor=3, mobile=True)

    def desktop(self):
        self.send('Emulation.setDeviceMetricsOverride', width=1280, height=900, deviceScaleFactor=1, mobile=False)

    def cookie(self, name, value, domain):
        self.send('Network.enable')
        self.send('Network.setCookie', name=name, value=value, domain=domain, path='/', secure=True, httpOnly=True)

    def go(self, url):
        self.send('Page.navigate', url=url)
        for _ in range(100):
            time.sleep(0.1)
            if self.js('document.readyState') == 'complete':
                return

    def js(self, expr):
        return self.send('Runtime.evaluate', expression=expr, returnByValue=True).get('result', {}).get('value')

    def shot(self, path):
        open(path, 'wb').write(base64.b64decode(self.send('Page.captureScreenshot', format='png')['data']))
