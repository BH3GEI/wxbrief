"""Give back the X pixmap ids the cloud WeChat's xpra leaks, before it runs out of them.

xpra names a window's backing pixmap again and again (XCompositeNameWindowPixmap) and never frees the old names: about
25 a second while a mini program window is open. One X client has 2^21 resource ids. On 12-22, after four days, they
were used up: xpra could not create the frame of any new window (logged at debug level only), so WeChat's search popup
never showed and every job that had to search ended in search_failed (jobs 1719-1726). Restarting xpra ends the WeChat
session; freeing the stale names does not touch it (the backing pixmap itself stays alive with its window).

What is stale: only the last name xpra took of a window is in use. Two scans, SETTLE seconds apart; a pixmap seen in
both is freed when no window has its size any more, or when exactly one has and at least NEWER names of that size were
taken in between. Anything small, or a size shared by two windows, is left alone.
"""
import time

CHECK = 300             # seconds between looks at the count (one cheap request)
LIMIT = 150000          # start cleaning above this many pixmaps (7 % of the ids)
SETTLE = 600            # seconds between the two scans
NEWER = 100
MIN_SIDE = 100


def stale(before, now, windows):
    """ids to free. before / now: {id: (w, h)} of the two scans; windows: the sizes of the windows that exist."""
    fresh, live = {}, {}
    for i, size in now.items():
        if before.get(i) != size:
            fresh[size] = fresh.get(size, 0) + 1
    for size in windows:
        live[size] = live.get(size, 0) + 1
    def gone(size):
        n = live.get(size, 0)
        return min(size) >= MIN_SIDE and (n == 0 or n == 1 and fresh.get(size, 0) >= NEWER)
    ok = {size: gone(size) for size in set(now.values())}
    return [i for i, size in now.items() if ok[size] and before.get(i) == size]


class Reaper:
    def __init__(self, connect, log=print, clock=time.time):
        self.connect, self.log, self.clock = connect, log, clock
        self.next = 0
        self.seen = None                # (xpra's id base, first scan) while waiting for the second

    def tick(self):
        """Called by the sender thread between jobs. Never raises. Returns how many ids were freed."""
        if self.clock() < self.next:
            return 0
        self.next = self.clock() + CHECK
        g = None
        try:
            g = self.connect()
            return self._round(g)
        except Exception as e:          # WeChat not running, its display gone...: look again later
            self.seen = None
            self.log('xpra pixmaps: not checked', repr(e))
            return 0
        finally:
            if g:
                g.close()

    def _round(self, g):
        base = g.wm_base()
        if base is None:
            self.seen = None
            return 0
        if self.seen and self.seen[0] == base:
            before, self.seen = self.seen[1], None
            ids = stale(before, g.scan_pixmaps(base), g.client_sizes(base))
            g.free_pixmaps(ids)
            self.log(f'xpra pixmaps: freed {len(ids)} stale names, {g.count_pixmaps(base)} left')
            return len(ids)
        self.seen = None
        n = g.count_pixmaps(base)
        if n > LIMIT:
            self.log(f'xpra pixmaps: {n} of {g.rid_mask + 1} ids in use, cleaning in {SETTLE} s')
            self.seen = (base, g.scan_pixmaps(base))
            self.next = self.clock() + SETTLE
        return 0
