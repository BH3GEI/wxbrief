"""The Telegram adapter's watchdog: a blocked asyncio loop must not hang the state reads (the settings page), its
stack is logged, and after WEDGED seconds a new loop takes over. No Telethon needed: only the plumbing is used."""
import asyncio, os, sys, threading, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'content'))
import tg

ok = True


def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    ok = ok and bool(cond)


logs = []
tg.PROBE, tg.WEDGED = 0.3, 1.0
live = tg.Live(lambda *a: logs.append(' '.join(str(x) for x in a)))

# the lock held by a slow Telegram call (check / qr / idle disconnect): the state is still read at once
held, release = threading.Event(), threading.Event()
def holder():
    with live.lock:
        held.set(); release.wait(10)
threading.Thread(target=holder, daemon=True).start()
held.wait(5)
t0 = time.time(); st = live.status()
check('status while the lock is held: returns at once', time.time() - t0 < 0.2 and st['state'] == 'logged_out', time.time() - t0)
release.set()

check('probe: a turning loop is fine', live._probe() and not logs)

# a call that blocks the loop thread itself
def blocker():
    time.sleep(30)
live.loop.call_soon_threadsafe(blocker)
time.sleep(0.1)
old = live.loop
check('probe: stuck loop seen', live._probe() is False and live.stuck_since)
check('probe: its stack is logged (the blocking function is in it)', any('event loop stuck' in l and 'blocker' in l for l in logs), logs)
check('status shows the stuck loop', live.status()['loop_stuck'] >= 0 and live.stuck_since)
check('probe: not replaced before WEDGED', live._probe() is False and live.loop is old)
time.sleep(1.0)
live.client = object(); live._handler = True
live._probe()
check('probe: replaced after WEDGED, client dropped', live.loop is not old and live.client is None and not live._handler and not live.stuck_since)
r = asyncio.run_coroutine_threadsafe(asyncio.sleep(0, 'x'), live.loop).result(2)
check('new loop runs calls', r == 'x')
check('probe: new loop fine, logged once per replacement', live._probe() and sum('starting a new one' in l for l in logs) == 1, logs)

print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
