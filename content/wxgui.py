"""A minimal X11 client for the cloud WeChat's display: find the main window, read its pixels, click, press keys
(XTEST) and offer text on the clipboard. Pure Python, no Xlib; used only by wxsend.py in the capture service.

The cloud WeChat runs in its own container (xpra, DISPLAY=:0). Its X socket is reached through
/proc/<wechat pid>/root/tmp/.X11-unix/X0 (needs the capture service's pid:host + SYS_PTRACE) and the cookie
comes from its home, which the app mounts read-only at /wechat/.Xauthority.
"""
import glob, os, select, socket, struct, time, zlib
from urllib.parse import quote

XAUTH = os.environ.get('WX_XAUTH', '/wechat/.Xauthority')

ATOMS = ('UTF8_STRING', 'STRING', 'TEXT', 'TARGETS', 'ATOM', 'CLIPBOARD', 'text/plain;charset=utf-8', 'text/plain',
         'WM_CLASS', '_NET_WM_NAME', '_NET_ACTIVE_WINDOW', 'text/uri-list')

# No Escape (it hides WeChat's main window to the tray) and no Return (messages go out by clicking 发送) on purpose.
KS = {'ctrl': 0xffe3, 'backspace': 0xff08, 'a': 0x61, 'v': 0x76, 'f': 0x66}


class XError(Exception):
    pass


class OffScreen(XError):
    """The pointer cannot reach a point (that part of the window is outside the screen area): nothing was clicked."""


def uri_list(paths):
    """text/uri-list (RFC 2483): one file:// URI per line, CRLF-terminated, the path percent-encoded as UTF-8."""
    return ''.join('file://' + quote(p, safe='/') + '\r\n' for p in paths).encode('ascii')


def _pad(n):
    return (4 - n % 4) % 4


def wechat_pid():
    for d in glob.glob('/proc/[0-9]*'):
        try:
            with open(d + '/cmdline', 'rb') as f:
                if f.read().split(b'\0')[0].endswith(b'/usr/bin/wechat'):
                    return int(d[6:])
        except (OSError, ValueError):
            pass
    return None


def read_cookie(path=XAUTH):
    with open(path, 'rb') as f:
        b = f.read()
    i = 0
    while i + 2 <= len(b):
        i += 2
        vals = []
        for _ in range(4):
            n = struct.unpack('>H', b[i:i + 2])[0]
            vals.append(b[i + 2:i + 2 + n]); i += 2 + n
        if vals[2] == b'MIT-MAGIC-COOKIE-1':
            return vals[3]
    raise XError('no MIT-MAGIC-COOKIE-1 in ' + path)


class Image:
    """Pixels of a window, RGB rows."""
    def __init__(self, w, h, rgb):
        self.w, self.h, self.rgb = w, h, rgb

    def px(self, x, y):
        i = (y * self.w + x) * 3
        return self.rgb[i], self.rgb[i + 1], self.rgb[i + 2]

    def crop(self, x0, y0, x1, y1):
        x0, y0, x1, y1 = max(0, x0), max(0, y0), min(self.w, x1), min(self.h, y1)
        out = bytearray()
        for y in range(y0, y1):
            out += self.rgb[(y * self.w + x0) * 3:(y * self.w + x1) * 3]
        return Image(x1 - x0, y1 - y0, bytes(out))

    def ppm(self):
        return b'P6 %d %d 255\n' % (self.w, self.h) + self.rgb

    def png(self):
        raw = b''.join(b'\0' + self.rgb[y * self.w * 3:(y + 1) * self.w * 3] for y in range(self.h))
        chunk = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
        return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', self.w, self.h, 8, 2, 0, 0, 0))
                + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


class X:
    def __init__(self, sock_path=None, cookie=None):
        pid = None
        if not sock_path:
            pid = wechat_pid()
            if not pid:
                raise XError('cloud WeChat is not running')
            sock_path = f'/proc/{pid}/root/tmp/.X11-unix/X0'
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(10)
        self.s.connect(sock_path)
        cookie = cookie if cookie is not None else read_cookie()
        name = b'MIT-MAGIC-COOKIE-1'
        self.s.sendall(struct.pack('<BxHHHHxx', ord('l'), 11, 0, len(name), len(cookie))
                       + name + b'\0' * _pad(len(name)) + cookie + b'\0' * _pad(len(cookie)))
        h = self._recv(8)
        body = self._recv(struct.unpack('<H', h[6:8])[0] * 4)
        if h[0] != 1:
            raise XError('X connection refused: ' + body[:80].decode('latin1'))
        self.rid_base, self.rid_mask = struct.unpack('<II', body[4:12])
        vlen = struct.unpack('<H', body[16:18])[0]
        nfmt = body[21]
        fmts = body[32 + vlen + _pad(vlen):32 + vlen + _pad(vlen) + 8 * nfmt]
        self.bpp = {fmts[i]: fmts[i + 1] for i in range(0, len(fmts), 8)}
        off = 32 + vlen + _pad(vlen) + 8 * nfmt
        self.root = struct.unpack('<I', body[off:off + 4])[0]
        self.root_depth = body[off + 38]
        self.seq = 0
        self.next_rid = 1
        self.events = []
        self.clip_text = None
        self.clip_uris = None           # bytes of a text/uri-list when files are on the clipboard (then clip_text is None)
        self.clip_win = None
        self.atoms = {}
        self.replies = {}
        for n in ATOMS:                 # interned now: the clipboard handler must never wait for a reply
            self.atom(n)
        self.xtest = self.query_ext(b'XTEST')
        if not self.xtest:
            raise XError('XTEST extension missing')
        self._keymap()

    # ---- wire ----
    def _recv(self, n):
        d = b''
        while len(d) < n:
            c = self.s.recv(n - len(d))
            if not c:
                raise XError('X connection closed')
            d += c
        return d

    def _send(self, op, data=b'', minor=0):
        self.seq = (self.seq + 1) & 0xffff
        self.s.sendall(struct.pack('<BBH', op, minor, (4 + len(data) + _pad(len(data))) // 4) + data + b'\0' * _pad(len(data)))
        return self.seq

    def _read_one(self):
        r = self._recv(32)
        if r[0] == 1:
            r += self._recv(struct.unpack('<I', r[4:8])[0] * 4)
        return r

    def req(self, op, data=b'', minor=0):
        """Send a request that has a reply; events met on the way are handled (clipboard) or kept."""
        seq = self._send(op, data, minor)
        while True:
            if seq in self.replies:
                return self.replies.pop(seq)
            r = self._read_one()
            if r[0] == 1:
                rs = struct.unpack('<H', r[2:4])[0]
                if rs == seq:
                    return r
                self.replies[rs] = r        # a reply for an outer request (we were called from an event handler)
                continue
            if r[0] == 0:
                if struct.unpack('<H', r[2:4])[0] == seq:
                    raise XError(f'X error {r[1]} on request {op}')
                continue
            self._event(r)

    def sync(self):
        self.req(43)    # GetInputFocus: a round trip, so earlier requests are processed (errors would show here)

    def _event(self, r):
        if r[0] & 0x7f == 30:       # SelectionRequest
            self._serve_selection(r)
        elif r[0] & 0x7f == 29:     # SelectionClear: someone else owns the clipboard now
            self.clip_text = self.clip_uris = None
        else:
            self.events.append(r)

    def pump(self, secs):
        """Wait, answering clipboard requests in the meantime (WeChat pastes asynchronously)."""
        end = time.time() + secs
        while True:
            left = end - time.time()
            if left <= 0:
                return
            if select.select([self.s], [], [], left)[0]:
                self._event(self._read_one())

    def rid(self):
        v = self.rid_base | (self.next_rid & self.rid_mask)
        self.next_rid += 1
        return v

    # ---- basics ----
    def query_ext(self, name):
        r = self.req(98, struct.pack('<HH', len(name), 0) + name)
        return r[9] if r[8] else 0

    def atom(self, name):
        if name not in self.atoms:
            b = name.encode()
            r = self.req(16, struct.pack('<HH', len(b), 0) + b, minor=0)
            self.atoms[name] = struct.unpack('<I', r[8:12])[0]
        return self.atoms[name]

    def prop(self, win, name, typ=0):
        r = self.req(20, struct.pack('<IIIII', win, self.atom(name), typ, 0, 4096))
        n = struct.unpack('<I', r[16:20])[0]
        return r[32:32 + n * (r[1] // 8)] if r[1] else None

    def tree(self, win):
        r = self.req(15, struct.pack('<I', win))
        parent = struct.unpack('<I', r[12:16])[0]
        n = struct.unpack('<H', r[16:18])[0]
        return parent, list(struct.unpack(f'<{n}I', r[32:32 + 4 * n]))

    def attrs(self, win):
        r = self.req(3, struct.pack('<I', win))
        return {'map': r[26], 'override': r[27]}

    def geom(self, win):
        r = self.req(14, struct.pack('<I', win))
        return struct.unpack('<hhHH', r[12:20])

    def to_root(self, win, x, y):
        r = self.req(40, struct.pack('<IIhh', win, self.root, x, y))
        return struct.unpack('<hh', r[12:16])

    # ---- the WeChat main window ----
    def main_window(self):
        """WeChat's main window: WM_CLASS wechat, title 微信, viewable, the largest such. None if hidden."""
        best = None
        for frame in self.tree(self.root)[1]:
            for w in [frame] + self.tree(frame)[1]:
                cls = self.prop(w, 'WM_CLASS') or b''
                if not cls.startswith(b'wechat\0'):
                    continue
                if (self.prop(w, '_NET_WM_NAME', self.atom('UTF8_STRING')) or b'').decode('utf8', 'replace') != '微信':
                    continue
                if self.attrs(w)['map'] != 2:
                    continue
                g = self.geom(w)
                if not best or g[2] * g[3] > best[1][2] * best[1][3]:
                    best = (w, g)
        return best[0] if best else None

    def hidden_main(self):
        """True if WeChat's main window exists but is hidden (closed to the tray)."""
        for frame in self.tree(self.root)[1]:
            for w in [frame] + self.tree(frame)[1]:
                if (self.prop(w, 'WM_CLASS') or b'').startswith(b'wechat\0') and \
                        (self.prop(w, '_NET_WM_NAME', self.atom('UTF8_STRING')) or b'').decode('utf8', 'replace') == '微信':
                    return True
        return False

    def restore(self):
        """Show a hidden main window the way a tray click does (WeChat repaints it; mapping it ourselves leaves it black)."""
        import wxdbus
        return wxdbus.activate_tray()

    def popups(self, main):
        """Viewable wechat windows other than the main one, larger than 200x200 (search results, sticker suggestions,
        dialogs): [(window, (root x, root y, w, h), WM_CLASS)], top of the stack last."""
        out = []
        for frame in self.tree(self.root)[1]:
            if self.attrs(frame)['map'] != 2:
                continue
            for w in [frame] + self.tree(frame)[1]:
                if w == main:
                    continue
                cls = self.prop(w, 'WM_CLASS') or b''
                if cls.startswith(b'wechat\0') and self.attrs(w)['map'] == 2:
                    g = self.geom(w)
                    if g[2] > 200 and g[3] > 200:
                        out.append((w, self.rect(w), cls))
        return out

    def show_unmapped(self, main):
        """Map the xpra frames of wechat windows that WeChat has shown but nobody can see. xpra (seamless) maps the
        frame ("corral") of a new window only while an xpra client is attached (PRE_MAP in seamless.py); with no
        client the search popup is created, filled and mapped by WeChat, yet stays unviewable inside an unmapped frame
        (12-18 jobs 1015-1018 search_failed, after the last client left). Only windows WeChat itself mapped (map
        state Unviewable, WM_STATE Normal) are touched: this does what xpra's window.show() would. Returns them."""
        out = []
        for frame in self.tree(self.root)[1]:
            if self.attrs(frame)['map'] != 0:
                continue
            for w in self.tree(frame)[1]:
                if w == main or not (self.prop(w, 'WM_CLASS') or b'').startswith(b'wechat\0'):
                    continue
                st = self.prop(w, 'WM_STATE', self.atom('WM_STATE'))
                if self.attrs(w)['map'] == 1 and st and st[0] == 1:
                    self._send(8, struct.pack('<I', frame))         # MapWindow(frame)
                    out.append(w)
        if out:
            self.sync()
        return out

    def show_main(self):
        """The same for the main window: WeChat shows it (WM_STATE Normal) but its xpra frame was never mapped, because
        it was shown again while no xpra client was attached (12-24 jobs 1816-1835 no_window). The tray click cannot help
        there: for WeChat the window is already up. A window WeChat itself hid or iconified is left to the tray
        (mapping that one shows it black). Returns the window whose frame was mapped, or None."""
        for frame in self.tree(self.root)[1]:
            try:
                if self.attrs(frame)['map'] != 0:
                    continue
                for w in self.tree(frame)[1]:
                    if not (self.prop(w, 'WM_CLASS') or b'').startswith(b'wechat\0') or \
                            (self.prop(w, '_NET_WM_NAME', self.atom('UTF8_STRING')) or b'').decode('utf8', 'replace') != '微信':
                        continue
                    st = self.prop(w, 'WM_STATE', self.atom('WM_STATE'))
                    if self.attrs(w)['map'] == 1 and st and st[0] == 1:
                        self._send(8, struct.pack('<I', frame))         # MapWindow(frame)
                        self.sync()
                        return w
            except XError:
                continue                # it went away meanwhile
        return None

    def unmanaged_popups(self, main):
        """Popups WeChat holds open that xpra never took over: top-level wechat windows larger than 200x200, not
        mapped and without WM_STATE. Left behind when xpra could not make a frame (see xpraleak.py); WeChat goes on
        using such a window, so no search shows anything until it is closed (12-22 jobs 1719-1726)."""
        out = []
        for w in self.tree(self.root)[1]:
            try:
                if w == main or not (self.prop(w, 'WM_CLASS') or b'').startswith(b'wechat\0'):
                    continue
                g = self.geom(w)
                if g[2] > 200 and g[3] > 200 and self.attrs(w)['map'] == 0 and not self.prop(w, 'WM_STATE'):
                    out.append(w)
            except XError:
                continue                # it went away meanwhile
        return out

    # ---- xpra's pixmap names (xpraleak.py) ----
    def wm_base(self):
        """The id base of the client that frames WeChat's main window, i.e. xpra. None without a framed window."""
        main = self.main_window()
        frame = self.tree(main)[0] if main else self.root
        return None if frame == self.root else frame & ~self.rid_mask

    def client_sizes(self, base):
        """(w, h) of every window inside one of xpra's frames."""
        return [self.geom(w)[2:] for f in self.tree(self.root)[1] if f & ~self.rid_mask == base for w in self.tree(f)[1]]

    def count_pixmaps(self, base):
        """How many pixmap ids a client holds (X-Resource QueryClientResources)."""
        xres = self.query_ext(b'X-Resource')
        if not xres:
            raise XError('X-Resource extension missing')
        r = self.req(xres, struct.pack('<I', base), minor=2)
        for i in range(struct.unpack('<I', r[8:12])[0]):
            t, n = struct.unpack('<II', r[32 + 8 * i:40 + 8 * i])
            if t == self.atom('PIXMAP'):
                return n
        return 0

    def _batch(self, op, ids):
        """One request per id in a single write; their sequence numbers."""
        self.s.sendall(b''.join(struct.pack('<BBHI', op, 0, 2, i) for i in ids))
        first = self.seq + 1
        self.seq = (self.seq + len(ids)) & 0xffff
        return {(first + k) & 0xffff: i for k, i in enumerate(ids)}

    def scan_pixmaps(self, base):
        """{id: (w, h)} of the client's drawables that are not windows, by asking for the geometry of every id it can
        have (2^21: about 4 s). Windows are taken out; other kinds of ids have no geometry."""
        out = {}
        for a in range(base, base + self.rid_mask + 1, 2048):
            want = self._batch(14, range(a, min(a + 2048, base + self.rid_mask + 1)))
            while want:
                r = self._read_one()
                if r[0] > 1:
                    self._event(r)
                    continue
                i = want.pop(struct.unpack('<H', r[2:4])[0], None)
                if i is not None and r[0] == 1:
                    out[i] = struct.unpack('<HH', r[16:20])
        for f in self.tree(self.root)[1]:
            for w in [f] + self.tree(f)[1]:
                out.pop(w, None)
        return out

    def free_pixmaps(self, ids):
        """FreePixmap; an id that is something else only gives an error, nothing happens to it."""
        for k in range(0, len(ids), 2048):
            self._batch(54, ids[k:k + 2048])
            self.sync()

    def popup(self, main):
        """The first such window (WeChat's search-result popup while searching). None if there is none."""
        p = self.popups(main)
        return p[0][0] if p else None

    def rect(self, win):
        """(root x, root y, width, height) of a window."""
        g = self.geom(win)
        return self.to_root(win, 0, 0) + (g[2], g[3])

    def activate(self, win):
        """Ask the window manager (xpra) to raise and focus the window."""
        data = struct.pack('<5I', 2, 0, 0, 0, 0)        # source: pager-like, current time
        ev = struct.pack('<BBHII', 33, 32, 0, win, self.atom('_NET_ACTIVE_WINDOW')) + data
        self._send(25, struct.pack('<II', self.root, 0x180000) + ev, minor=0)     # SendEvent, SubstructureRedirect|Notify
        self._send(42, struct.pack('<II', win, 0), minor=1)                       # SetInputFocus(win, time 0), revert to pointer root
        self.sync()

    def covering(self, win, x, y):
        """What is stacked above `win`'s top-level frame at window point (x, y): (window, (x, y, w, h), WM_CLASS of it
        or of its first child that has one), or None if nothing is. ('not_top', ...) if the frame is not a top level."""
        rx, ry = self.to_root(win, x, y)
        frame, p = win, self.tree(win)[0]
        while p and p != self.root:
            frame, p = p, self.tree(p)[0]
        kids = self.tree(self.root)[1]
        if frame not in kids:
            return ('not_top', (rx, ry, 0, 0), b'')
        for k in kids[kids.index(frame) + 1:]:
            if self.attrs(k)['map'] != 2:
                continue
            gx, gy, gw, gh = self.geom(k)
            if gw > 2 and gh > 2 and gx <= rx < gx + gw and gy <= ry < gy + gh:
                cls = self.prop(k, 'WM_CLASS') or b''
                if not cls:
                    for c in self.tree(k)[1]:
                        cls = self.prop(c, 'WM_CLASS') or b''
                        if cls:
                            break
                return (k, (gx, gy, gw, gh), cls)
        return None

    def covered_at(self, win, x, y):
        """True if another viewable window is stacked above `win`'s top-level frame at window point (x, y)."""
        return self.covering(win, x, y) is not None

    def image(self, win):
        x, y, w, h = self.geom(win)
        if self.bpp.get(self.root_depth, 32) != 32:
            raise XError('unsupported pixel format')
        rgb = bytearray(w * h * 3)
        step = max(1, 200000 // max(1, w))
        for y0 in range(0, h, step):
            hh = min(step, h - y0)
            r = self.req(73, struct.pack('<IhhHHI', win, 0, y0, w, hh, 0xffffffff), minor=2)
            data = r[32:32 + w * hh * 4]
            o = y0 * w * 3
            rgb[o:o + w * hh * 3:3] = data[2::4]
            rgb[o + 1:o + w * hh * 3:3] = data[1::4]
            rgb[o + 2:o + w * hh * 3:3] = data[0::4]
        return Image(w, h, bytes(rgb))

    # ---- input ----
    def _keymap(self):
        first, last = 8, 255
        r = self.req(101, struct.pack('<BBxx', first, last - first + 1))
        per = r[1]
        syms = struct.unpack(f'<{(len(r) - 32) // 4}I', r[32:])
        self.keycode = {}
        for col in range(per):
            for i in range(last - first + 1):
                s = syms[i * per + col] if i * per + col < len(syms) else 0
                if s and s not in self.keycode:
                    self.keycode[s] = first + i

    def _fake(self, typ, detail, x=0, y=0):
        self._send(self.xtest, struct.pack('<BBHIIIIhhIHBB', typ, detail, 0, 0, self.root if typ == 6 else 0,
                                           0, 0, x, y, 0, 0, 0, 0), minor=2)

    def key(self, *names):
        """Press the keys in order and release them in reverse: key('ctrl', 'v')."""
        codes = []
        for n in names:
            kc = self.keycode.get(KS[n])
            if not kc:
                raise XError(f'no keycode for {n}')
            codes.append(kc)
        for kc in codes:
            self._fake(2, kc)
        for kc in reversed(codes):
            self._fake(3, kc)
        self.sync()

    def pointer(self):
        """Where the pointer is, in root coordinates (QueryPointer)."""
        r = self.req(38, struct.pack('<I', self.root))
        return struct.unpack('<hh', r[16:20])

    def probe(self, rx, ry):
        """Move the pointer to a root point (no button pressed) and return where it really went: the server keeps it
        inside the screen area, so a point outside comes back clamped to the edge."""
        self._fake(6, 0, rx, ry)
        self.sync()
        return self.pointer()

    def monitors(self):
        """The screens the clients show, [(x, y, w, h)] in root coordinates (RANDR GetMonitors). The pointer can only
        go where one of them is. [] when RANDR is not there."""
        rr = getattr(self, '_randr', None)
        if rr is None:
            rr = self._randr = self.query_ext(b'RANDR') or 0
        if not rr:
            return []
        r = self.req(rr, struct.pack('<IB3x', self.root, 1), minor=42)
        n = struct.unpack('<I', r[12:16])[0]
        out, off = [], 32
        for _ in range(n):
            nout = struct.unpack('<H', r[off + 6:off + 8])[0]
            x, y, w, h = struct.unpack('<hhHH', r[off + 8:off + 16])
            out.append((x, y, w, h))
            off += 24 + 4 * nout
        return out

    def move(self, win, x, y):
        """Ask for the window's top-left corner at root (x, y) (ConfigureWindow; xpra, the window manager, applies it)."""
        self._send(12, struct.pack('<IHHii', win, 0x3, 0, x, y), minor=0)
        self.sync()

    def click(self, win, x, y):
        rx, ry = self.to_root(win, x, y)
        # press only where the pointer really is: a point outside the screen area would be clamped to its edge and
        # the click would land on something else (12-11: a window moved half off the screen, a click meant for the
        # menu button opened a chat in the list instead)
        for _ in range(2):
            if self.probe(rx, ry) == (rx, ry):
                break
        else:
            raise OffScreen(f'鼠标到不了窗口里的点 ({x},{y})（窗口有一部分在屏幕可达区域外），没有点击')
        time.sleep(0.05)
        self._fake(4, 1); self._fake(5, 1)
        self.sync()

    # ---- clipboard ----
    def set_clipboard(self, text):
        """Own CLIPBOARD and serve `text` to whoever pastes. Returns once the server confirms we own it."""
        self.clip_uris = None
        self._own(text.encode('utf-8'))

    def set_clipboard_files(self, paths):
        """Own CLIPBOARD and offer files as text/uri-list only (what a file manager's copy offers): WeChat pastes them
        as attachments (a file card, or the picture for images). `paths` are as the WeChat process sees them."""
        self.clip_uris = uri_list(paths)
        self._own(None)

    def _own(self, text):
        if not self.clip_win:
            self.clip_win = self.rid()
            # CreateWindow: InputOnly 1x1 child of root, no attributes
            self._send(1, struct.pack('<IIhhHHHHI', self.clip_win, self.root, -10, -10, 1, 1, 0, 2, 0) + struct.pack('<I', 0),
                       minor=0)
        self.clip_text = text
        self._send(22, struct.pack('<III', self.clip_win, self.atom('CLIPBOARD'), 0))      # SetSelectionOwner
        r = self.req(23, struct.pack('<I', self.atom('CLIPBOARD')))                         # GetSelectionOwner
        if struct.unpack('<I', r[8:12])[0] != self.clip_win:
            raise XError('could not take the clipboard')

    def clear_clipboard(self):
        """Give up the clipboard so the message text does not linger there."""
        if self.clip_win:
            self._send(22, struct.pack('<III', 0, self.atom('CLIPBOARD'), 0))
            self.sync()
        self.clip_text = self.clip_uris = None

    def _serve_selection(self, r):
        _t, owner, requestor, selection, target, prop = struct.unpack('<IIIIII', r[4:28])
        tm = struct.unpack('<I', r[4:8])[0]
        text_types = {self.atoms[n] for n in ('UTF8_STRING', 'STRING', 'TEXT', 'text/plain;charset=utf-8', 'text/plain')}
        ok = False
        if self.clip_uris is not None and selection == self.atom('CLIPBOARD'):
            prop = prop or target
            if target == self.atom('TARGETS'):
                tl = [self.atom('TARGETS'), self.atom('text/uri-list')]
                self._change_prop(requestor, prop, self.atom('ATOM'), 32, struct.pack(f'<{len(tl)}I', *tl), len(tl))
                ok = True
            elif target == self.atom('text/uri-list'):
                self._change_prop(requestor, prop, target, 8, self.clip_uris, len(self.clip_uris))
                ok = True
        elif self.clip_text is not None and selection == self.atom('CLIPBOARD'):
            prop = prop or target
            if target == self.atom('TARGETS'):
                tl = [self.atom('TARGETS'), self.atom('UTF8_STRING'), self.atom('text/plain;charset=utf-8'), self.atom('STRING')]
                self._change_prop(requestor, prop, self.atom('ATOM'), 32, struct.pack(f'<{len(tl)}I', *tl), len(tl))
                ok = True
            elif target in text_types:
                self._change_prop(requestor, prop, target if target != self.atom('TEXT') else self.atom('UTF8_STRING'), 8,
                                  self.clip_text, len(self.clip_text))
                ok = True
        ev = struct.pack('<BxHIIIII', 31, 0, tm, requestor, selection, target, prop if ok else 0) + b'\0' * 8
        self._send(25, struct.pack('<II', requestor, 0) + ev, minor=0)      # SendEvent SelectionNotify

    def _change_prop(self, win, prop, typ, fmt, data, n):
        self._send(18, struct.pack('<IIIBxxxI', win, prop, typ, fmt, n) + data, minor=0)   # ChangeProperty Replace

    def close(self):
        try:
            self.clear_clipboard()
            self.s.close()
        except Exception:
            pass
