"""Real-browser check of the viewer (headless Chrome over CDP on a build machine, never the main Mac):
python3 tests/lightbox_browser.py <out dir>. Serves a page built by pages.page() with a fake picture."""
import base64, http.server, json, os, socket, subprocess, sys, tempfile, threading, time, urllib.request
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'content'))
os.environ.setdefault('VAR', tempfile.mkdtemp())
import pages
sys.path.insert(0, os.path.dirname(__file__))
OUT = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp()
os.makedirs(OUT, exist_ok=True)
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC')
rows = ''.join(f'<div class="m">消息 {i}</div>' for i in range(40))
body = ('<div class="top"><span>聊天</span></div>' + rows + '<div class="m" id="pm">' +
        pages.media_html({'id': 7, 'chat': 'wxid_x', 'text': '图', 'media': {'kind': 'image', 'available': 'full'}}) + '</div>' + rows)
PAGE = pages.page('聊天', body).encode()


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data, ct = (PAGE, 'text/html; charset=utf-8') if self.path.startswith('/chat') else (PNG, 'image/png')
        self.send_response(200); self.send_header('Content-Type', ct); self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f'http://127.0.0.1:{srv.server_address[1]}'
from shotlib import Chrome  # noqa: E402

ok = True


def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    ok = ok and bool(cond)


with Chrome() as c:
    c.phone()
    c.go(BASE + '/chat?c=x'); time.sleep(1)
    c.js("document.getElementById('pm').scrollIntoView({block:'center'})"); time.sleep(0.3)
    y0 = c.js('window.scrollY'); h0 = c.js('history.length')
    c.js("document.querySelector('a.pic').click()"); time.sleep(0.6)
    st = c.js("JSON.stringify({open:!document.getElementById('lb').hidden,url:location.pathname,img:!!document.querySelector('#lb img'),"
              "x:document.querySelector('.lb-x').getBoundingClientRect().height,dl:document.querySelector('.lb-dl').getAttribute('href')})")
    st = json.loads(st)
    check('tap on a picture: the viewer opens on the same page', st['open'] and st['img'] and st['url'] == '/chat', st)
    check('close button is big (>= 48 px)', st['x'] >= 48, st)
    check('download link points at the original', st['dl'] == '/media/7', st)
    c.shot(OUT + '/lightbox-open-phone.png')
    c.js("document.querySelector('.lb-x').click()"); time.sleep(0.6)
    check('关闭: viewer gone, still on the chat, same scroll position', c.js("document.getElementById('lb').hidden") and
          c.js('location.pathname') == '/chat' and abs(c.js('window.scrollY') - y0) < 2 and c.js('history.length') >= h0)
    c.shot(OUT + '/lightbox-closed-phone.png')
    # back gesture closes the viewer, not the page
    c.js("document.querySelector('a.pic').click()"); time.sleep(0.5)
    c.js('history.back()'); time.sleep(0.6)
    check('back gesture: closes the viewer, stays on the chat', c.js("document.getElementById('lb').hidden") and c.js('location.pathname') == '/chat')
    # Esc and a tap on the dark area
    c.js("document.querySelector('a.pic').click()"); time.sleep(0.4)
    c.js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))"); time.sleep(0.5)
    check('Esc closes', c.js("document.getElementById('lb').hidden"))
    c.js("document.querySelector('a.pic').click()"); time.sleep(0.4)
    c.js("document.querySelector('.lb-tip').click()"); time.sleep(0.5)
    check('tap on the dark area closes', c.js("document.getElementById('lb').hidden") and c.js('location.pathname') == '/chat')
    c.js("document.querySelector('a.pic').click()"); time.sleep(0.4)
    c.js("document.querySelector('#lb img').click()"); time.sleep(0.3)
    check('tap on the picture: original size, viewer stays open', c.js("document.getElementById('lb').classList.contains('lb-full') && !document.getElementById('lb').hidden"))
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
