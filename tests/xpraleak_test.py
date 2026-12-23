#!/usr/bin/env python3
"""xpraleak.py: which pixmap names are stale, the two-scan rounds, and the wire side (scan, count, free) against a
small fake X server. Nothing here touches a real display.   Run from the repo root:  python3 tests/xpraleak_test.py"""
import os, socket, struct, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'content'))
import wxgui, xpraleak  # noqa: E402

ok = True
def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond else ''))
    ok = ok and bool(cond)

MAIN, APP, OLD = (1920, 1020), (1854, 1578), (560, 760)
before = {i: MAIN for i in range(1000)}
now = dict(before); now.update({i: MAIN for i in range(1000, 1100)})
check('replaced names are stale, the new ones stay', sorted(xpraleak.stale(before, now, [MAIN])) == list(range(1000)))
now.pop(1099)
check('too few newer names: nothing freed', xpraleak.stale(before, now, [MAIN]) == [])
now = dict(before); now.update({i: MAIN for i in range(1000, 1200)})
check('two windows of that size: nothing freed', xpraleak.stale(before, now, [MAIN, MAIN]) == [])
check('no window of that size any more: freed', len(xpraleak.stale({1: OLD, 2: OLD}, {1: OLD, 2: OLD, 3: OLD}, [MAIN])) == 2)
check('a still window with one name: kept', xpraleak.stale({7: APP}, {7: APP}, [APP]) == [])
check('small pixmaps: kept', xpraleak.stale({1: (1, 1), 2: (736, 40)}, {1: (1, 1), 2: (736, 40)}, [MAIN]) == [])
check('an id used again at another size: kept', xpraleak.stale({1: OLD}, {1: APP}, [MAIN]) == [])


class G:
    rid_mask = 0x1fffff
    def __init__(self): self.pix, self.base, self.freed, self.closed = {i: MAIN for i in range(200000)}, 0x200000, [], 0
    def wm_base(self): return self.base
    def client_sizes(self, base): return [MAIN]
    def count_pixmaps(self, base): return len(self.pix)
    def scan_pixmaps(self, base): return dict(self.pix)
    def free_pixmaps(self, ids):
        self.freed += ids
        for i in ids: del self.pix[i]
    def close(self): self.closed += 1

t = [1000.0]; g = G(); logs = []
r = xpraleak.Reaper(lambda: g, lambda *a: logs.append(a), lambda: t[0])
check('first scan frees nothing', r.tick() == 0 and not g.freed)
g.pix.update({i: MAIN for i in range(200000, 201000)})
t[0] += xpraleak.SETTLE - 1; check('second scan waits', r.tick() == 0 and not g.freed)
t[0] += 2; check('second scan frees the old names only', r.tick() == 200000 and sorted(g.pix) == list(range(200000, 201000)))
t[0] += xpraleak.CHECK; check('below the limit: left alone', r.tick() == 0 and r.seen is None)
check('connections closed', g.closed == 3, g.closed)
g = G(); t[0] += 1000; r.tick(); g.base = 0x400000; t[0] += 1000
check('xpra restarted between the scans: start over', r.tick() == 0 and not g.freed and r.seen[0] == 0x400000)
def down(): raise wxgui.XError('cloud WeChat is not running')
r.connect = down; t[0] += 1000; check('no display: no exception, state dropped', r.tick() == 0 and r.seen is None)

# ---- the wire: a server that knows GetGeometry, FreePixmap, QueryTree, InternAtom, QueryExtension, XRes, GetInputFocus
BASE, ROOT = 0x200000, 77
a, b = socket.socketpair()
pix = {BASE + i: MAIN for i in range(0, 5000)}; wins = {BASE + 9000: [0xa00012]}; atoms = {}
def serve():
    seq, buf = 65000, b''
    while True:
        d = b.recv(1 << 16)
        if not d: return
        buf += d; out = b''
        while len(buf) >= 4 and len(buf) >= struct.unpack('<H', buf[2:4])[0] * 4:
            n = struct.unpack('<H', buf[2:4])[0] * 4; q, buf = buf[:n], buf[n:]; seq = (seq + 1) & 0xffff
            arg = struct.unpack('<I', q[4:8])[0] if n >= 8 else 0
            rep = lambda body=b'', extra=b'', d1=0: struct.pack('<BBHI', 1, d1, seq, len(extra) // 4) + body.ljust(24, b'\0') + extra
            err = struct.pack('<BBH', 0, 9, seq).ljust(32, b'\0')
            if q[0] == 14:
                s = pix.get(arg) or ((1920, 1020) if arg in wins or arg == 0xa00012 else None)
                out += rep(struct.pack('<IhhHH', ROOT, 0, 0, *s)) if s else err
                if arg == BASE + 100: out += bytes([22]).ljust(32, b'\0')            # an event in between
            elif q[0] == 54:
                if pix.pop(arg, None) is None: out += err
            elif q[0] == 15:
                k = list(wins) if arg == ROOT else wins.get(arg, []); out += rep(struct.pack('<IIH', ROOT, ROOT, len(k)), struct.pack(f'<{len(k)}I', *k))
            elif q[0] == 16: out += rep(struct.pack('<I', atoms.setdefault(q[8:8 + struct.unpack('<H', q[4:6])[0]], 500 + len(atoms))))
            elif q[0] == 98: out += rep(bytes([1, 147]))
            elif q[0] == 147: out += rep(struct.pack('<I', 1), struct.pack('<II', atoms[b'PIXMAP'], len(pix)))
            elif q[0] == 43: out += rep()
        b.sendall(out)
threading.Thread(target=serve, daemon=True).start()
x = wxgui.X.__new__(wxgui.X)
a.settimeout(20); x.s, x.seq, x.root, x.rid_mask, x.atoms, x.replies, x.events = a, 65000, ROOT, 0x1fffff, {}, {}, []
x.atom('PIXMAP')
got = x.scan_pixmaps(BASE)
check('scan finds every pixmap and no window', got == pix, len(got))
check('an event during the scan is kept', len(x.events) == 1)
check('count', x.count_pixmaps(BASE) == 5000)
x.free_pixmaps([BASE + i for i in range(4000)] + [BASE + 100000])
check('free (an unknown id does no harm)', x.count_pixmaps(BASE) == 1000 and min(pix) == BASE + 4000)
check('client window sizes', x.client_sizes(BASE) == [(1920, 1020)])
print('ALL OK' if ok else 'FAILED'); sys.exit(0 if ok else 1)
