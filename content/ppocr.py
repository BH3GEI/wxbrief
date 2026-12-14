"""PP-OCR for wxsend: unpack the bundled engine, run it as one resident process, read crops through it.

The Lazycat image is Alpine 3.20, whose Python has no onnxruntime. The package carries the Alpine 3.23 packages of
python3, numpy and onnxruntime (content/ocr/apk, pinned by SHA-256, fetched at build time by fetch-ocr.sh) and the
PP-OCRv5 mobile recognition model. `install()` checks the hashes and unpacks them into ROOT (only files, no package
scripts); the engine then runs under the 3.23 musl loader with its own library path, so nothing of the image's own
system is touched. wxsend falls back to tesseract whenever this is not available."""
import glob, hashlib, json, os, select, shutil, struct, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, 'ocr')
ROOT = os.environ.get('OCR_ROOT', '/opt/wxbrief-ocr')
MODEL = os.path.join(PKG, 'model', 'ch_PP-OCRv5_rec_mobile.onnx')
DICT = os.path.join(PKG, 'model', 'ppocrv5_dict.txt')
SUMS = os.path.join(PKG, 'apk', 'SHA256SUMS')
TIMEOUT = 15            # seconds for one answer (about 10 ms each on the box; the first one loads the model)


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def _stamp():
    try:
        with open(SUMS, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _loader(root=ROOT):
    return os.path.join(root, 'lib', 'ld-musl-x86_64.so.1')


def _python(root=ROOT):
    c = sorted(glob.glob(os.path.join(root, 'usr', 'bin', 'python3.[0-9]*')))
    return c[-1] if c else None


def command(root=ROOT):
    return [_loader(root), '--library-path', f'{root}/usr/lib:{root}/lib', _python(root) or 'python3', '-I',
            os.path.join(PKG, 'ocrd.py'), MODEL, DICT]


def ready():
    """The engine is unpacked (for this package's set of files) and the model is there."""
    s = _stamp()
    try:
        with open(os.path.join(ROOT, '.ok')) as f:
            return bool(s) and f.read().strip() == s and os.path.exists(MODEL) and os.path.exists(DICT)
    except OSError:
        return False


def install(log=print):
    """Check and unpack the bundled packages into ROOT. Returns True when the engine is ready."""
    if ready():
        return True
    s = _stamp()
    if not s or not os.path.exists(MODEL) or _sha(MODEL) != _pinned_model():
        log('ocr: no bundled PP-OCR engine or model (tesseract is used)')
        return False
    tmp = ROOT + '.tmp'
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    t0 = time.time()
    with open(SUMS) as f:
        pins = [l.split() for l in f if l.strip()]
    for sha, name in pins:
        p = os.path.join(PKG, 'apk', name)
        if _sha(p) != sha:
            log('ocr: checksum mismatch, not installed:', name)
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        # an Alpine package is gzip-compressed tar segments (signature, control, data); tar reads them as one
        r = subprocess.run(['tar', '-xzf', p, '-C', tmp], capture_output=True)
        if r.returncode:
            log('ocr: cannot unpack', name, r.stderr.decode(errors='replace')[:200])
            shutil.rmtree(tmp, ignore_errors=True)
            return False
    for g in ('.PKGINFO', '.SIGN.*', '.pre-*', '.post-*', '.trigger'):
        for p in glob.glob(os.path.join(tmp, g)):
            os.remove(p)
    r = subprocess.run(command(tmp)[:4] + ['-c', 'import numpy, onnxruntime; print(onnxruntime.__version__)'],
                       capture_output=True, timeout=120)
    if r.returncode:
        log('ocr: unpacked engine does not start:', r.stderr.decode(errors='replace')[-300:])
        shutil.rmtree(tmp, ignore_errors=True)
        return False
    shutil.rmtree(ROOT, ignore_errors=True)
    os.rename(tmp, ROOT)
    with open(os.path.join(ROOT, '.ok'), 'w') as f:
        f.write(s)
    log(f'ocr: PP-OCR engine ready (onnxruntime {r.stdout.decode().strip()}, {time.time() - t0:.0f} s)')
    return True


def _pinned_model():
    with open(os.path.join(PKG, 'model', 'SHA256SUMS')) as f:
        for l in f:
            sha, name = l.split()
            if name == os.path.basename(MODEL):
                return sha
    return None


class Engine:
    """One resident OCR process; restarted when it dies or hangs (after a pause, so a broken one is not respawned
    for every crop)."""
    def __init__(self, cmd=None, log=print):
        self.cmd, self.log = cmd, log
        self.p = None
        self.lock = threading.Lock()
        self.failed_at = 0

    def _start(self):
        self.p = subprocess.Popen(self.cmd or command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env={'OCR_THREADS': '2', 'PATH': '/usr/bin:/bin'})
        msg = self._answer()
        if not msg.get('ready'):
            raise RuntimeError(f'OCR process did not start: {msg}')

    def _answer(self):
        r, _, _ = select.select([self.p.stdout], [], [], TIMEOUT)
        if not r:
            raise TimeoutError('OCR process did not answer')
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError('OCR process ended')
        return json.loads(line)

    def _stop(self):
        if self.p:
            try:
                self.p.kill(); self.p.wait(5)
            except Exception:
                pass
        self.p = None

    def read(self, rgb, w, h):
        """[(text, confidence)] for the crop's text lines, top to bottom. Raises when the engine is not usable."""
        with self.lock:
            if not self.p or self.p.poll() is not None:
                if time.time() - self.failed_at < 60:
                    raise RuntimeError('OCR process failed recently')
                try:
                    self._start()
                except Exception:
                    self.failed_at = time.time(); self._stop()
                    raise
            try:
                self.p.stdin.write(struct.pack('>III', w, h, len(rgb)) + rgb)
                self.p.stdin.flush()
                res = self._answer()
            except Exception:
                self.failed_at = time.time(); self._stop()
                raise
            if 'error' in res:
                raise RuntimeError(res['error'])
            return [(t, c) for t, c in res['lines']]


_ENGINE = None


def engine(log=print):
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = Engine(log=log)
    return _ENGINE


if __name__ == '__main__':
    if sys.argv[1:] == ['install']:
        sys.exit(0 if install() else 1)
    print(__doc__)
