"""Files on their way to the cloud WeChat: streamed from the request straight to disk (at most MAX_FILE each, the cloud
WeChat desktop's own limit; nothing big in memory), kept in VAR/sendfiles/<token>/<name> until the sender has copied them into WeChat's container.

  safe_name(name)          a file name that cannot leave its directory (no / \\ .. control characters, <= 200 bytes)
  new_dir()                a fresh staging directory
  save_stream(rfile, n, path)        copy exactly n bytes of the request body to path -> (size, sha256)
  save_bytes(raw, path)              the same for bytes already in memory (JSON + base64)
  Multipart(rfile, n, ctype, dir)    a streaming multipart/form-data reader: small fields in memory, files to disk
  free_ok(n)                         room for n more bytes in VAR (plus a margin)
"""
import hashlib, os, re, secrets, shutil, time, unicodedata

import sendq

STAGE = sendq.STAGE
CHUNK = 1 << 20
FIELD_MAX = 1 << 20         # a non-file form field (chat, text...) is kept in memory: at most this many bytes
HEAD_MAX = 16 << 10         # the headers of one part
MARGIN = 512 << 20          # free space left in VAR after the upload
NAME_BYTES = 200
MAX_FILE = 1024 << 20      # one file: 1 GB (1024 MiB), the same as WeChat for desktop
TOO_BIG = '单个文件最大 1 GB（与微信桌面版官方上限一致）'

IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.heic', '.heif', '.tif', '.tiff'}
VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.3gp'}


class UploadError(Exception):
    def __init__(self, code, msg, status=400):
        super().__init__(msg)
        self.code, self.msg, self.status = code, msg, status

    def as_json(self):
        return {'error': self.code, 'message': self.msg}


def safe_name(name):
    """The last path component only, NFC, without control characters, path separators, characters Windows refuses or
    leading dots; at most NAME_BYTES of UTF-8 (the extension is kept). Never empty, never '.' or '..'."""
    n = unicodedata.normalize('NFC', str(name or ''))
    n = re.split(r'[\\/]', n)[-1]
    n = ''.join(ch for ch in n if unicodedata.category(ch)[0] != 'C' and ch not in '<>:"|?*')
    n = n.strip().lstrip('.').strip()
    if not n:
        n = 'file'
    if len(n.encode('utf-8')) > NAME_BYTES:
        stem, ext = os.path.splitext(n)
        if len(ext.encode('utf-8')) > 20:
            stem, ext = n, ''
        room = NAME_BYTES - len(ext.encode('utf-8'))
        stem = stem.encode('utf-8')[:room].decode('utf-8', 'ignore').rstrip()
        n = (stem or 'file') + ext
    return n


def kind_of(name):
    ext = os.path.splitext(name or '')[1].lower()
    return 'image' if ext in IMAGE_EXT else 'video' if ext in VIDEO_EXT else 'file'


def new_dir():
    d = f'{STAGE}/{int(time.time())}-{secrets.token_hex(6)}'
    os.makedirs(d, mode=0o700)
    return d


def remove_dir(d):
    """Remove a staging directory (only ones under STAGE)."""
    if d and os.path.realpath(d).startswith(os.path.realpath(STAGE) + os.sep):
        shutil.rmtree(d, ignore_errors=True)


def free_ok(n):
    try:
        os.makedirs(STAGE, exist_ok=True)
        st = os.statvfs(STAGE)
        return st.f_bavail * st.f_frsize >= n + MARGIN
    except OSError:
        return True


def _target(d, name):
    p = os.path.join(d, safe_name(name))
    if os.path.dirname(os.path.realpath(p)) != os.path.realpath(d):
        raise UploadError('bad_name', '文件名不合法')
    return p


def save_stream(rfile, n, path, st=None):
    """Exactly n bytes of rfile into path. Returns (size, sha256 hex). A body cut short raises UploadError.
    st['left'] follows how much of the body is still unread (for draining after an error)."""
    h = hashlib.sha256()
    st = st if st is not None else {}
    st['left'] = n
    with open(path, 'xb') as f:
        while st['left'] > 0:
            b = rfile.read(min(CHUNK, st['left']))
            if not b:
                raise UploadError('cut_short', f'上传没有传完（收到 {n - st["left"]} / {n} 字节）')
            st['left'] -= len(b)
            f.write(b); h.update(b)
    return n, h.hexdigest()


def save_bytes(raw, path):
    with open(path, 'xb') as f:
        f.write(raw)
    return len(raw), hashlib.sha256(raw).hexdigest()


def _param(header, key):
    """A parameter of a Content-Type / Content-Disposition header: name="x", filename*=UTF-8''%E4..."""
    from urllib.parse import unquote
    m = re.search(r'(?:^|;)\s*' + key + r'\*\s*=\s*([^;]+)', header, re.I)
    if m:
        v = m.group(1).strip().strip('"')
        if "''" in v:
            enc, _, v = v.partition("''")
            return unquote(v, encoding=enc or 'utf-8', errors='replace')
    m = re.search(r'(?:^|;)\s*' + key + r'\s*=\s*("(?:[^"\\]|\\.)*"|[^;]*)', header, re.I)
    if not m:
        return None
    v = m.group(1).strip()
    if v.startswith('"'):
        v = re.sub(r'\\(.)', r'\1', v[1:-1])
    return v


def boundary_of(ctype):
    b = _param(ctype or '', 'boundary')
    if not b or len(b) > 200:
        raise UploadError('bad_form', 'multipart/form-data 缺少 boundary')
    return b.encode('latin1', 'replace')


class Multipart:
    """Reads a multipart/form-data body of exactly `length` bytes from rfile. Fields go to .fields (str, the first
    value of each name), each file part to disk in a staging directory of its own (new_dir(), safe name) and to
    .files as dicts {field, name, path, size, sha}. on_field(name, value) is called as each field ends, so a
    caller can refuse early (raise) before a file that follows is read. On any error every directory made so far
    is removed again."""
    def __init__(self, rfile, length, ctype, on_field=None):
        self.r, self.left = rfile, length
        self.delim = b'\r\n--' + boundary_of(ctype)
        self.buf = b''
        self.fields, self.files = {}, []
        self.on_field = on_field

    def _fill(self, want):
        while len(self.buf) < want and self.left > 0:
            b = self.r.read(min(CHUNK, self.left))
            if not b:
                raise UploadError('cut_short', '上传没有传完')
            self.left -= len(b)
            self.buf += b
        return len(self.buf) >= want

    def _drain(self):
        while self.left > 0:
            b = self.r.read(min(CHUNK, self.left))
            if not b:
                break
            self.left -= len(b)

    def parse(self):
        try:
            return self._parse()
        except BaseException:
            for f in self.files:
                remove_dir(os.path.dirname(f['path']))
            self.files = []
            raise

    def _parse(self):
        self.buf = b'\r\n'                           # the body starts with --boundary: no CRLF before it
        self._until(None)                            # skip the preamble up to the first delimiter
        while True:
            self._fill(2)
            tail, self.buf = self.buf[:2], self.buf[2:]
            if tail == b'--':
                self._drain()
                return self
            if tail != b'\r\n':
                raise UploadError('bad_form', 'multipart 格式不对')
            head = self._headers()
            disp = head.get('content-disposition', '')
            field = _param(disp, 'name') or ''
            fname = _param(disp, 'filename')
            if fname is None:
                out = []
                self._until(out.append, FIELD_MAX)
                v = b''.join(out).decode('utf-8', 'replace')
                self.fields.setdefault(field, v)
                if self.on_field:
                    self.on_field(field, v)
            else:
                if not fname.strip():                 # an empty file input: skip the (empty) part
                    self._until(None)
                    continue
                if not free_ok(self.left):
                    raise UploadError('no_space', '磁盘空间不够放下这个文件', 507)
                path = _target(new_dir(), fname)
                rec = {'field': field, 'name': os.path.basename(path), 'path': path, 'size': 0, 'sha': ''}
                self.files.append(rec)
                h = hashlib.sha256()
                with open(path, 'xb') as f:
                    def w(b):
                        rec['size'] += len(b)
                        if rec['size'] > MAX_FILE:
                            raise UploadError('file_too_large', f'{rec["name"]} 超过上限：' + TOO_BIG, 413)
                        f.write(b); h.update(b)
                    self._until(w)
                rec['sha'] = h.hexdigest()

    def _headers(self):
        while True:
            i = self.buf.find(b'\r\n\r\n')
            if i >= 0:
                break
            if len(self.buf) > HEAD_MAX or not self._fill(len(self.buf) + 1):
                raise UploadError('bad_form', 'multipart 头部不对')
        raw, self.buf = self.buf[:i], self.buf[i + 4:]
        out = {}
        for line in raw.decode('utf-8', 'replace').split('\r\n'):
            k, _, v = line.partition(':')
            if k.strip():
                out[k.strip().lower()] = v.strip()
        return out

    def _until(self, emit, cap=None):
        """Pass the bytes up to the next delimiter to emit (None: drop them) and consume the delimiter."""
        dl = len(self.delim)
        got = 0
        while True:
            i = self.buf.find(self.delim)
            if i >= 0:
                chunk, self.buf = self.buf[:i], self.buf[i + dl:]
            elif self.left <= 0:
                raise UploadError('bad_form', 'multipart 没有结束标记（上传可能没传完）')
            else:
                keep = dl - 1
                chunk, self.buf = self.buf[:max(0, len(self.buf) - keep)], self.buf[max(0, len(self.buf) - keep):]
            if chunk:
                got += len(chunk)
                if cap is not None and got > cap:
                    raise UploadError('field_too_long', '表单字段太长', 413)
                if emit:
                    emit(chunk)
            if i >= 0:
                return
            self._fill(len(self.buf) + CHUNK)


def sweep(now=None, orphan_secs=3600):
    """Remove staging directories that are no longer needed: the job left the queue (the sender has copied the file
    into WeChat's container, or the job ended), or no job points at it and nothing was written to it for an hour
    (an upload that broke off). Returns how many were removed."""
    now = now or time.time()
    if not os.path.isdir(STAGE):
        return 0
    live = sendq.staged_dirs()
    n = 0
    for name in os.listdir(STAGE):
        d = os.path.join(STAGE, name)
        if not os.path.isdir(d):
            continue
        st = live.get(d)
        if st in ('queued', 'sending'):
            continue
        if st is None:
            try:
                newest = max([os.path.getmtime(d)] + [os.path.getmtime(os.path.join(d, x)) for x in os.listdir(d)])
            except OSError:
                newest = now
            if now - newest < orphan_secs:
                continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    return n
