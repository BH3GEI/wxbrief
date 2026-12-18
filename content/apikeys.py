"""API keys for agents: several named keys, each revocable. Stored in VAR/apikeys.json (0600).
The pre-0.5 single token (VAR/token) is migrated as a key named 默认 so existing agents keep working."""
import hashlib, json, os, secrets, sys, threading, time
import runenv

VAR = runenv.var_dir()
PATH = os.path.join(VAR, 'apikeys.json')
LEGACY = os.path.join(VAR, 'token')


def _write(path, data):
    # fsync'd: 12-18 an unclean restart of the box left apikeys.json unreadable, and a key that came back with a new
    # id lost every topic it held (they are held by key id)
    tmp = path + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        d = os.open(os.path.dirname(path) or '.', os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    except OSError:
        pass


def legacy_id(token):
    """The id of the key migrated from VAR/token: from the token itself, so it is the same whenever it is made."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


class ApiKeys:
    def __init__(self):
        self.lock = threading.Lock()
        self.flushed = 0
        self.keys = None
        for p in (PATH, PATH + '.bak'):
            try:
                self.keys = json.load(open(p))['keys']
            except Exception as e:
                if os.path.exists(p):
                    print(f'apikeys: {p} unreadable ({e!r})', file=sys.stderr, flush=True)
                continue
            if p != PATH:
                print(f'apikeys: restored from {p}', file=sys.stderr, flush=True)
            break
        if self.keys is None:
            # nothing readable: keep what is there for a look, then start from the pre-0.5 token
            if os.path.exists(PATH):
                os.replace(PATH, PATH + '.corrupt-' + time.strftime('%Y%m%d-%H%M%S'))
                print('apikeys: apikeys.json unreadable and no backup: only the 默认 key from VAR/token is left',
                      file=sys.stderr, flush=True)
            self.keys = []
            try:
                old = open(LEGACY).read().strip()
            except OSError:
                old = ''
            if old:
                self.keys.append({'id': legacy_id(old), 'name': '默认', 'key': old,
                                  'created': int(os.path.getmtime(LEGACY)), 'last_used': 0})
            self._save()

    def _save(self):
        # the backup first: whichever write a crash cuts short, the other one is whole
        _write(PATH + '.bak', {'keys': self.keys})
        _write(PATH, {'keys': self.keys})
        self.flushed = time.time()

    def list(self):
        with self.lock:
            return [dict(k) for k in self.keys]

    def get(self, kid):
        with self.lock:
            return next((dict(k) for k in self.keys if k['id'] == kid), None)

    def create(self, name):
        name = (name or '').strip()[:40] or 'agent'
        k = {'id': secrets.token_hex(4), 'name': name, 'key': 'wxb_' + secrets.token_urlsafe(32),
             'created': int(time.time()), 'last_used': 0}
        with self.lock:
            self.keys.append(k)
            self._save()
        return dict(k)

    def reset(self, kid):
        """New secret for an existing key (same name); the old secret stops working at once."""
        with self.lock:
            for k in self.keys:
                if k['id'] == kid:
                    k['key'] = 'wxb_' + secrets.token_urlsafe(32)
                    k['last_used'] = 0
                    self._save()
                    return True
        return False

    def revoke(self, kid):
        with self.lock:
            n = len(self.keys)
            self.keys = [k for k in self.keys if k['id'] != kid]
            if len(self.keys) != n:
                self._save()
                return True
        return False

    def check(self, header):
        """Authorization header -> key record or None. Records last use (flushed at most once a minute)."""
        if not header.startswith('Bearer '):
            return None
        given = header[7:].strip()
        with self.lock:
            for k in self.keys:
                if secrets.compare_digest(given.encode(), k['key'].encode()):
                    k['last_used'] = int(time.time())
                    if time.time() - self.flushed > 60:
                        self._save()
                    return dict(k)
        return None
