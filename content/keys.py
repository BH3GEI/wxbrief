"""WeChat 4.x database keys: verify saved keys, and capture new ones when they stop working.

Two capture paths, picked by runtime:
- Lazycat container: gdb breakpoint on the WCDB cipher-config function (located by ELF static
  analysis), which yields the account passphrase; per-DB keys are derived from it (PBKDF2).
  Follows TANGandXUE/wcdb-key-tool (MIT).
- Windows / macOS: scan the running WeChat process's memory for WCDB's cached per-DB keys
  (see memscan.py). Windows needs no admin rights; macOS re-execs this file under sudo.

Saved state (VAR dir, mode 600): pass.bin (passphrase, gdb path only) and keys.json
(salt -> [raw key hexes], each verified against the db's first page before use).
"""
import glob, hashlib, json, os, platform, queue, re, shutil, struct, subprocess, sys, threading, time
import runenv, wxdb

VAR = runenv.var_dir()
PASS = VAR + '/pass.bin'
KEYS = VAR + '/keys.json'
WECHAT_EXE = os.environ.get('WECHAT_EXE', '/lzcapp/var/apps/wechat/opt/wechat/wechat' if runenv.LAZYCAT else '/opt/wechat/wechat')
USE_GDB = runenv.LAZYCAT or sys.platform == 'linux'
MACOS = sys.platform == 'darwin'
LLDB_AFTER = 4   # macOS: consecutive memory-scan misses (WeChat running) before switching to the lldb hook
# On Lazycat the privileged part (ptrace) lives in a separate container (capturer.py). The worker
# only leaves a request file; the capturer writes pass.bin and a status note back into VAR.
REMOTE = USE_GDB and os.environ.get('CAPTURE_REMOTE') == '1'
IS_CAPTURER = os.environ.get('ROLE') == 'capture'
REQ = VAR + '/capture.req'
NOTE = VAR + '/capture.note'
ALIVE = VAR + '/capture.alive'

ANCHOR = b'com.Tencent.WCDB.Config.Cipher'
LEA_RSI, LEA_RDI, FUNC_HEAD = b'\x48\x8d\x35', b'\x48\x8d\x3d', b'\x55\x41\x57'


class Keys:
    def __init__(self, log, account_dir=None):
        self.log = log
        self.account_dir = account_dir or (lambda: None)
        self.lock = threading.Lock()
        self.cache = {}
        try:
            raw = json.load(open(KEYS))
            self.cache = {s: [k] if isinstance(k, str) else k for s, k in raw.items()}
        except Exception:
            pass
        self.passphrase = open(PASS, 'rb').read() if os.path.exists(PASS) else None
        self.state = 'ok' if (self.passphrase or self.cache) else 'need_login'
        self.capturing = False
        self._note = ''
        self.cancel = False
        self.gdb = None
        self.lldb = None
        self._lldb_lock = threading.Lock()
        self._pass_mtime = self._mtime(PASS)
        self.scan_proc = None

    @property
    def capture_note(self):
        return self._note

    @capture_note.setter
    def capture_note(self, v):
        self._note = v
        if IS_CAPTURER:
            try:
                _write(NOTE, v)
            except OSError:
                pass

    @staticmethod
    def _mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0

    def _reload_pass(self):
        """Remote mode: pick up a passphrase the capturer saved after the worker started."""
        m = self._mtime(PASS)
        if m and m != self._pass_mtime:
            self._pass_mtime = m
            self.passphrase = open(PASS, 'rb').read()
            self.cache = {}
            return True
        return False

    def key_for(self, path):
        """Return the AES key for a DB file, or None (and start capture) if it can't be opened."""
        with open(path, 'rb') as f:
            page = f.read(wxdb.PS)
        if len(page) < wxdb.PS:
            return None
        salt = page[:16].hex()
        with self.lock:
            if REMOTE:
                self._reload_pass()
            for k in self.cache.get(salt, []):
                if wxdb.key_ok(bytes.fromhex(k), page):
                    return bytes.fromhex(k)
            if self.passphrase:
                k = wxdb.derive(self.passphrase, page[:16])
                if wxdb.key_ok(k, page):
                    self.cache[salt] = [k.hex()]
                    _write(KEYS, json.dumps(self.cache))
                    self.state = 'ok'
                    return k
        self.state = 'need_login'
        self.start_capture(path)
        return None

    def _detach_lldb(self):
        """Called from the capture thread and from cancel/release (HTTP thread): only one caller takes the process."""
        with self._lldb_lock:
            pr, self.lldb = self.lldb, None
        if not pr or pr.poll() is not None:
            return
        try:
            if pr.stdin and not pr.stdin.closed:
                pr.stdin.write('detach\nquit\n')
                pr.stdin.flush()
                pr.stdin.close()
        except (OSError, ValueError):     # closed or broken pipe: lldb is exiting anyway
            pass
        try:
            pr.wait(10)
        except Exception:
            try:
                pr.terminate()
                pr.wait(5)
            except Exception:
                pass

    def release(self):
        """Detach gdb/lldb cleanly: SIGINT stops gdb's 'continue' so it detaches and removes the
        breakpoint; lldb detaches via stdin. Never SIGKILL while attached."""
        self._detach_lldb()
        pr = self.gdb
        if not pr or pr.poll() is not None:
            return
        import signal
        if os.geteuid() != 0:
            subprocess.run(['sudo', '-n', 'kill', '-INT', str(pr.pid)], check=False)
        else:
            pr.send_signal(signal.SIGINT)
        try:
            pr.wait(15)
        except Exception:
            if os.geteuid() != 0:
                subprocess.run(['sudo', '-n', 'kill', '-INT', str(pr.pid)], check=False)
            else:
                pr.send_signal(signal.SIGINT)
            try:
                pr.wait(15)
            except Exception:
                pass
        self.gdb = None

    # ---------- capture ----------
    def request_capture(self, probe_db, force=False):
        """Explicit (button) request. On Lazycat it goes to the capturer container. force=True
        captures at the next WeChat login even though the saved key still works."""
        self.cancel = False
        if REMOTE:
            _write(REQ, probe_db + ('\nforce' if force else ''))
            self._note = '已请求，等待抓取服务'
        else:
            self.start_capture(probe_db)

    def cancel_capture(self):
        """Stop waiting: remove the request (Lazycat) or stop the local loop, and detach gdb."""
        self.cancel = True
        if REMOTE:
            try:
                os.remove(REQ)
            except OSError:
                pass
            self._note = '已取消'
        else:
            self.release()

    def pending(self):
        return os.path.exists(REQ) if REMOTE else self.capturing

    @staticmethod
    def capturer_alive():
        """Lazycat: the capturer container touches capture.alive every few seconds."""
        try:
            return time.time() - os.path.getmtime(ALIVE) < 30
        except OSError:
            return False

    def start_capture(self, probe_db):
        if REMOTE:
            try:
                if not os.path.exists(REQ):
                    _write(REQ, probe_db)
                    self.log('key: saved passphrase fails; asked the capturer to wait for a re-login')
                self._note = open(NOTE).read() if os.path.exists(NOTE) else '等待抓取服务'
            except OSError as e:
                self._note = f'无法联系抓取服务：{e}'
            return
        with self.lock:
            if self.capturing:
                return
            self.capturing = True
        threading.Thread(target=self._capture_loop, args=(probe_db,), daemon=True).start()

    def _capture_loop(self, probe_db):
        try:
            if USE_GDB:
                self._gdb_loop(probe_db)
            else:
                self._memscan_loop(probe_db)
        finally:
            self.capturing = False

    # ----- memory scan (Windows / macOS) -----
    def _wanted_salts(self):
        """salt -> first page, for the account's contact/message/media databases."""
        acc = self.account_dir()
        if not acc:
            return {}
        out = {}
        for pat in ('db_storage/contact/contact.db', 'db_storage/message/message_[0-9]*.db',
                    'db_storage/message/media_[0-9]*.db'):
            for p in glob.glob(acc + '/' + pat):
                try:
                    page = open(p, 'rb').read(wxdb.PS)
                except OSError:
                    continue
                if len(page) == wxdb.PS:
                    out[page[:16].hex()] = page
        return out

    def _memscan_loop(self, probe_db):
        import memscan
        self.log('key: no usable saved key; will scan WeChat process memory for the db keys')
        page = open(probe_db, 'rb').read(wxdb.PS)
        want_salt = page[:16].hex()
        misses = 0
        try:
            while True:
                if self.cancel:
                    self.capture_note = '已取消'
                    return
                salt_pages = self._wanted_salts()
                pids = memscan.find_pids()
                if not pids:
                    misses = 0
                    self.capture_note = '微信没有在运行：请打开微信并登录，会自动完成取密钥'
                    time.sleep(15)
                    continue
                self.capture_note = f'正在扫描微信进程（pid {" ".join(map(str, pids))}）的内存'
                try:
                    found = self._scan_pids(pids, salt_pages)
                except Exception as e:
                    self.capture_note = f'内存扫描失败：{e}'
                    self.log('key:', self.capture_note)
                    time.sleep(30)
                    continue
                keys = found.get(want_salt)
                if not keys:
                    misses += 1
                    # a miss also happens while WeChat is still logging in (4.0.x keeps the keys in memory then),
                    # so switch to the lldb hook (4.1.10+) only after several misses in a row
                    if MACOS and misses >= LLDB_AFTER:
                        if shutil.which('lldb'):
                            self.log('key: memory scan found no cached key; falling back to lldb CCKeyDerivationPBKDF hook (WeChat 4.1.10+)')
                            self._lldb_loop(probe_db)
                            return
                        self.capture_note = '未扫到明文密钥；微信 4.1.10+ 需要 lldb（请先运行 xcode-select --install）'
                        time.sleep(30)
                        continue
                    self.capture_note = '微信在运行但还没找到密钥（可能未登录完成），继续重试'
                    time.sleep(15)
                    continue
                with self.lock:
                    for s, ks in found.items():
                        ok = [k for k in ks if s not in salt_pages or
                              wxdb.key_ok(bytes.fromhex(k), salt_pages[s])]
                        if ok:
                            self.cache[s] = ok
                    _write(KEYS, json.dumps(self.cache))
                    self.state = 'ok'
                self.capture_note = 'captured'
                self.log('key: db keys captured from memory and verified')
                return
        finally:
            self._kill_scan()

    def _kill_scan(self):
        pr = self.scan_proc
        if pr and pr.poll() is None:
            try:
                pr.terminate()
            except Exception:
                pass
        self.scan_proc = None

    def _scan_pids(self, pids, salt_pages):
        import memscan
        if sys.platform == 'darwin':
            return self._scan_sudo(pids, salt_pages)
        hexes = []
        for pid in pids:
            self.log('key: scanning memory of pid', pid)
            try:
                hexes += list(memscan.scan_pid(pid))
            except OSError as e:
                self.log('key: pid', pid, e)
        return memscan.extract(hexes, salt_pages)[0]

    def _scan_sudo(self, pids, salt_pages):
        """macOS: root is required for task_for_pid; run this file under sudo as a helper."""
        import memscan
        found = {}
        for pid in pids:
            cmd = ['sudo', sys.executable, os.path.abspath(__file__), '--scan-mem', str(pid)]
            self.log('key: sudo memory scan for pid', pid)
            pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.scan_proc = pr
            hexes = []
            try:
                for line in pr.stdout:
                    p = line.split(maxsplit=1)
                    if len(p) == 2 and p[0] == 'M':
                        hexes.append(p[1].strip())
                    elif p and p[0] == 'E':
                        self.log('key: helper:', line.strip())
                pr.wait()
            finally:
                if pr.poll() is None:
                    pr.terminate()
            if pr.returncode != 0 and not hexes:
                err = (pr.stderr.read() if pr.stderr else '')[-200:]
                if 'a terminal is required' in err or 'askpass' in err:
                    raise RuntimeError('需要 sudo 输密码：请在「终端」里启动本程序后再试一次')
                if pr.returncode:
                    raise RuntimeError(f'sudo 扫描失败（exit {pr.returncode}）：{err}'.strip())
            found.update(memscan.extract(hexes, salt_pages)[0])
        return found

    # ----- lldb hook (macOS WeChat 4.1.10+: passphrase via CCKeyDerivationPBKDF) -----
    def _lldb_loop(self, probe_db):
        """macOS WeChat 4.1.10+ no longer caches x'<key><salt>' in memory; it derives per-DB keys
        via CommonCrypto's CCKeyDerivationPBKDF(alg, password, 32, salt, ...). Attach with lldb,
        capture the 32-byte passphrase on re-login, verify against probe_db, and save pass.bin.
        Follows TANGandXUE/wcdb-key-tool (MIT)."""
        import memscan
        page = open(probe_db, 'rb').read(wxdb.PS)
        tried = set()
        is_arm = platform.machine() in ('arm64', 'aarch64')
        pw_reg, len_reg = ('x1', 'x2') if is_arm else ('rsi', 'rdx')
        while True:
            if self.cancel:
                self.capture_note = '已取消'
                return
            pids = memscan.find_pids()
            if not pids:
                self.capture_note = '微信没有在运行：请打开微信并登录'
                time.sleep(5)
                continue
            pid = pids[0]
            script = (
                'settings set target.preload-symbols false\n'
                'settings set auto-confirm true\n'
                f'process attach -p {pid}\n'
                f"breakpoint set -n CCKeyDerivationPBKDF -c '${len_reg} == 32'\n"
                'breakpoint command add 1\n'
                f'memory read --size 1 --count 32 --format x ${pw_reg}\n'
                'continue\n'
                'DONE\n'
                'process continue\n'
            )
            self.capture_note = f'已挂上微信（pid {pid}），请在微信内退出并重新登录以获取密钥（4.1.10+）'
            self.log('key: lldb attach for pid', pid)
            env = dict(os.environ, TERM='dumb')
            pr = subprocess.Popen(['sudo', 'lldb'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, env=env)
            self.lldb = pr
            try:
                pr.stdin.write(script)
                pr.stdin.flush()
            except OSError:
                pass
            by = []
            tail = []
            lines = _line_queue(pr.stdout)
            try:
                while True:
                    if self.cancel:
                        self._detach_lldb()
                        self.capture_note = '已取消'
                        return
                    try:
                        line = lines.get(timeout=1.0)
                    except queue.Empty:
                        continue
                    if line is None:
                        break
                    tail.append(line.strip())
                    if len(tail) > 20:
                        tail.pop(0)
                    hx = _lldb_hex_bytes(line)
                    if not hx:
                        continue
                    by.extend(hx)
                    while len(by) >= 32:
                        cand_hex = ''.join(by[:32])
                        del by[:32]
                        if cand_hex in tried:
                            continue
                        tried.add(cand_hex)
                        cand = bytes.fromhex(cand_hex)
                        if wxdb.key_ok(wxdb.derive(cand, page[:16]), page):
                            self._detach_lldb()
                            with self.lock:
                                self.passphrase = cand
                                self.cache = {}
                                _write(PASS, cand)
                                _write(KEYS, b'{}')
                                self.state = 'ok'
                            self.capture_note = 'captured'
                            self.log('key: new passphrase captured via lldb and verified')
                            return
            finally:
                self._detach_lldb()
            if self.cancel:
                self.capture_note = '已取消'
                return
            joined = ' '.join(tail)
            if 'a terminal is required' in joined or 'askpass' in joined:
                self.capture_note = '需要 sudo 输密码：请在「终端」里启动本程序后再试一次'
                self.log('key:', self.capture_note)
                time.sleep(30)
            elif 'attach failed' in joined or 'unable to attach' in joined.lower():
                self.capture_note = 'lldb 无法附加到微信进程（请确认已在恢复模式执行 csrutil enable --without debug）'
                self.log('key:', self.capture_note)
                time.sleep(30)
            else:
                time.sleep(2)

    # ----- gdb hook (Lazycat cloud WeChat) -----
    def _gdb_loop(self, probe_db):
        self.log('key: saved passphrase does not open the databases; waiting for a WeChat re-login to capture a new one')
        page = open(probe_db, 'rb').read(wxdb.PS)
        tried = set()
        while True:
            if self.cancel:
                self.capture_note = '已取消'
                return
            pid = find_wechat_pid()
            if not pid:
                self.capture_note = 'WeChat is not running'
                time.sleep(5)
                continue
            try:
                addr = hook_address(pid)
            except Exception as e:
                self.capture_note = f'cannot locate hook: {e}'
                self.log('key:', self.capture_note)
                time.sleep(60)
                continue
            self.capture_note = f'attached to WeChat pid {pid}, waiting for login'
            self.log('key:', self.capture_note, hex(addr))
            script = GDB_SCRIPT.replace('ADDR', hex(addr))
            sp = '/tmp/wx_cap.gdb'
            open(sp, 'w').write(script)
            cmd = (['sudo', '-n'] if os.geteuid() != 0 else []) + ['gdb', '-q', '--nx', '-batch', '-p', str(pid), '-x', sp]
            pr = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.gdb = pr
            for line in pr.stdout:
                m = re.match(r'CAND=([0-9a-f]{64})', line)
                if not m or m.group(1) in tried:
                    continue
                tried.add(m.group(1))
                cand = bytes.fromhex(m.group(1))
                if wxdb.key_ok(wxdb.derive(cand, page[:16]), page):
                    self.release()
                    with self.lock:
                        self.passphrase = cand
                        self.cache = {}
                        _write(PASS, cand)
                        _write(KEYS, b'{}')
                        self.state = 'ok'
                    self.capture_note = 'captured'
                    self.log('key: new passphrase captured and verified')
                    return
            pr.wait()
            if self.cancel:
                self.capture_note = '已取消'
                return
            time.sleep(2)


GDB_SCRIPT = '''python
import gdb
class B(gdb.Breakpoint):
    def stop(self):
        try:
            inf = gdb.selected_inferior()
            rsi = int(gdb.parse_and_eval("$rsi")); rdx = int(gdb.parse_and_eval("$rdx"))
            if rsi and rdx == 32:
                print("CAND=" + inf.read_memory(rsi, 32).tobytes().hex())
            if rsi:
                sz = int(gdb.parse_and_eval("*(unsigned long long*)(%d+16)" % rsi))
                kp = int(gdb.parse_and_eval("*(unsigned long long*)(%d+8)" % rsi))
                if sz == 32 and kp:
                    print("CAND=" + inf.read_memory(kp, 32).tobytes().hex())
        except Exception as e:
            print("err", e)
        return False
B("*ADDR")
end
continue
detach
'''


def _line_queue(stream):
    """Lines of a text stream delivered through a queue by a reader thread (None at EOF), so the caller can wait
    with a timeout. select() on the fd plus readline() would leave lines stuck in Python's read buffer."""
    q = queue.Queue()

    def pump():
        try:
            for line in stream:
                q.put(line)
        except (OSError, ValueError):
            pass
        q.put(None)
    threading.Thread(target=pump, daemon=True).start()
    return q


def _lldb_hex_bytes(line):
    """Extract hex byte strings from an lldb `memory read --format x` line."""
    m = re.match(r'\s*0x[0-9a-f]+:\s+((?:0x[0-9a-f]{2}\s*)+)$', line)
    return re.findall(r'0x([0-9a-f]{2})', m.group(1)) if m else []


def _write(path, data):
    tmp = path + '.tmp'
    if isinstance(data, str):
        data = data.encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    os.replace(tmp, path)


def wxid():
    return os.environ.get('WXID', '')


def find_wechat_pid():
    """Host PID of the WeChat main process that has our account's databases open."""
    want = '/xwechat_files/' + wxid() if wxid() else '/xwechat_files/'
    fallback = None
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        try:
            if os.readlink(f'/proc/{p}/exe') != WECHAT_EXE:
                continue
            cmd = open(f'/proc/{p}/cmdline', 'rb').read()
            if fallback is None and b'--type=' not in cmd:
                fallback = int(p)
            for fd in os.listdir(f'/proc/{p}/fd'):
                try:
                    if want in os.readlink(f'/proc/{p}/fd/{fd}'):
                        return int(p)
                except OSError:
                    pass
        except OSError:
            pass
    return fallback if not runenv.LAZYCAT else None


def _sections(data):
    shoff = struct.unpack_from('<Q', data, 40)[0]
    shentsize, shnum, shstrndx = struct.unpack_from('<HHH', data, 58)
    raw = []
    for i in range(shnum):
        name, _t, _f, addr, off, size = struct.unpack_from('<IIQQQQ', data, shoff + i * shentsize)
        raw.append((name, addr, off, size))
    so = raw[shstrndx][2]
    out = {}
    for name, addr, off, size in raw:
        n = data[so + name:data.index(b'\0', so + name)].decode()
        out[n] = (addr, data[off:off + size])
    return out


def _refs(text_addr, text, opcode, target):
    hits = []
    for m in re.finditer(re.escape(opcode), text):
        o = m.start()
        if o + 7 > len(text):
            continue
        if text_addr + o + 7 + struct.unpack_from('<i', text, o + 3)[0] == target:
            hits.append(o)
    return hits


def hook_va(data):
    s = _sections(data)
    ro_addr, ro = s['.rodata']
    tx_addr, tx = s['.text']
    cands = []
    i = ro.find(ANCHOR)
    while i != -1:
        anchor = ro_addr + i
        for r1 in _refs(tx_addr, tx, LEA_RSI, anchor):
            if r1 < 7 or tx[r1 - 7:r1 - 4] != LEA_RDI:
                continue
            unk = tx_addr + r1 + struct.unpack_from('<i', tx, r1 - 4)[0]
            for r2 in _refs(tx_addr, tx, LEA_RSI, unk):
                for c in range(r2, max(0, r2 - 0x500) - 1, -1):
                    if tx[c:c + 3] == FUNC_HEAD:
                        cands.append(tx_addr + c)
                        break
        i = ro.find(ANCHOR, i + 1)
    if not cands:
        raise RuntimeError('hook not found in this WeChat build')
    return min(cands)


def hook_address(pid):
    data = open(f'/proc/{pid}/exe', 'rb').read()
    va = hook_va(data)
    phoff = struct.unpack_from('<Q', data, 32)[0]
    phent, phnum = struct.unpack_from('<HH', data, 54)
    foff = None
    for i in range(phnum):
        t, _fl, off, vaddr, _pa, _fsz, msz, _al = struct.unpack_from('<IIQQQQQQ', data, phoff + i * phent)
        if t == 1 and vaddr <= va < vaddr + msz:
            foff = va - vaddr + off
    for line in open(f'/proc/{pid}/maps'):
        p = line.split()
        if len(p) > 5 and p[5] == WECHAT_EXE:
            a, b = (int(x, 16) for x in p[0].split('-'))
            o = int(p[2], 16)
            if o <= foff < o + (b - a):
                addr = a + foff - o
                try:
                    with open(f'/proc/{pid}/mem', 'rb', 0) as m:
                        m.seek(addr)
                        head = m.read(3)
                except PermissionError:
                    head = data[foff:foff + 3]
                if head != FUNC_HEAD:
                    raise RuntimeError('hook bytes mismatch')
                return addr
    raise RuntimeError('hook not mapped')


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == '--scan-mem':
        import memscan
        memscan.helper_main(sys.argv[2:])
