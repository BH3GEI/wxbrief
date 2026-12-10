"""A minimal D-Bus client (no libdbus): connect to the cloud WeChat's session bus and click its tray icon
(StatusNotifierItem.Activate), which shows a main window WeChat has hidden (e.g. after Esc). Used by wxgui.X.restore."""
import socket, struct, sys, glob, os
def pad(n, a): return (a - n % a) % a
class Bus:
    def __init__(self, path):
        self.s = socket.socket(socket.AF_UNIX); self.s.settimeout(5); self.s.connect(path)
        self.s.sendall(b'\0AUTH EXTERNAL ' + str(os.getuid()).encode().hex().encode() + b'\r\n')
        r = self.s.recv(256)
        if not r.startswith(b'OK'): raise Exception('auth ' + repr(r))
        self.s.sendall(b'BEGIN\r\n'); self.serial = 0; self.buf = b''
        self.unique = self.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'Hello')[0]
    def _sig_marshal(self, sig, args):
        out = b''
        for t, a in zip(sig, args):
            if t == 's' or t == 'o':
                out += b'\0' * pad(len(out), 4); b = a.encode(); out += struct.pack('<I', len(b)) + b + b'\0'
            elif t == 'i':
                out += b'\0' * pad(len(out), 4); out += struct.pack('<i', a)
        return out
    def call(self, dest, path, iface, member, sig='', args=()):
        self.serial += 1
        body = self._sig_marshal(sig, args)
        fields = []
        def f(code, t, v):
            fields.append((code, t, v))
        f(1, 'o', path); f(2, 's', iface); f(3, 's', member); f(6, 's', dest)
        if sig: f(8, 'g', sig)
        hf = b''
        for code, t, v in fields:
            hf += b'\0' * pad(len(hf), 8)
            hf += struct.pack('<B', code) + struct.pack('<B', 1) + t.encode() + b'\0'
            if t in 'so':
                hf += b'\0' * pad(len(hf) + 16, 4)  # alignment relative to message start (header 16 bytes before array)
                b = v.encode(); hf += struct.pack('<I', len(b)) + b + b'\0'
            elif t == 'g':
                b = v.encode(); hf += struct.pack('<B', len(b)) + b + b'\0'
        head = struct.pack('<cBBBIII', b'l', 1, 0, 1, len(body), self.serial, len(hf))
        msg = head + hf + b'\0' * pad(len(head + hf), 8) + body
        self.s.sendall(msg)
        while True:
            m = self._read()
            if m['type'] in (2, 3) and m.get(5) == self.serial:
                if m['type'] == 3: raise Exception('dbus error ' + str(m.get(4)) + ' ' + repr(m['body'][:200]))
                return self._parse_body(m.get(8, ''), m['body'])
    def _recvn(self, n):
        while len(self.buf) < n:
            c = self.s.recv(65536)
            if not c: raise EOFError
            self.buf += c
        d, self.buf = self.buf[:n], self.buf[n:]; return d
    def _read(self):
        h = self._recvn(16)
        _, typ, flags, ver, blen, serial, flen = struct.unpack('<cBBBIII', h)
        fl = self._recvn(flen + pad(16 + flen, 8)); body = self._recvn(blen)
        m = {'type': typ, 'body': body}
        i = 0
        while i < flen:
            i += pad(i, 8)
            if i >= flen: break
            code = fl[i]; sl = fl[i + 1]; t = fl[i + 2:i + 2 + sl].decode(); i += 3 + sl
            if t in ('s', 'o'):
                i += pad(16 + i, 4); n = struct.unpack('<I', fl[i:i + 4])[0]; m[code] = fl[i + 4:i + 4 + n].decode(); i += 5 + n
            elif t == 'u':
                i += pad(16 + i, 4); m[code] = struct.unpack('<I', fl[i:i + 4])[0]; i += 4
            elif t == 'g':
                n = fl[i]; m[code] = fl[i + 1:i + 1 + n].decode(); i += 2 + n
            else:
                break
        return m
    def _parse_body(self, sig, b):
        out = []; i = 0
        for t in sig:
            if t in 'so':
                i += pad(i, 4); n = struct.unpack('<I', b[i:i + 4])[0]; out.append(b[i + 4:i + 4 + n].decode()); i += 5 + n
            elif t == 'a' and sig.startswith('as'):
                i += pad(i, 4); n = struct.unpack('<I', b[i:i + 4])[0]; i += 4; end = i + n; arr = []
                while i < end:
                    i += pad(i, 4); k = struct.unpack('<I', b[i:i + 4])[0]; arr.append(b[i + 4:i + 4 + k].decode()); i += 5 + k
                out.append(arr); break
        return out

def wechat_bus():
    for d in glob.glob('/proc/[0-9]*'):
        try:
            cmd = open(d + '/cmdline', 'rb').read().split(b'\0')
            if cmd[0].endswith((b'/usr/bin/wechat', b'/opt/wechat/wechat')) and not any(a.startswith(b'--type=') for a in cmd[1:]):
                env = dict(x.split('=', 1) for x in open(d + '/environ').read().split('\0') if '=' in x)
                a = env['DBUS_SESSION_BUS_ADDRESS']; p = a.split('path=')[1].split(',')[0]
                return p if os.path.exists(p) else (d + '/root' + p)
        except Exception: pass



def activate_tray():
    """Ask WeChat to show its main window, exactly like a click on its tray icon. Returns True if the call went out."""
    path = wechat_bus()
    if not path:
        return False
    b = Bus(path)
    try:
        names = b.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'ListNames')[0]
        sni = [n for n in names if n.startswith('org.kde.StatusNotifierItem-')]
        if not sni:
            return False
        b.call(sni[0], '/StatusNotifierItem', 'org.kde.StatusNotifierItem', 'Activate', 'ii', (0, 0))
        return True
    finally:
        b.s.close()
