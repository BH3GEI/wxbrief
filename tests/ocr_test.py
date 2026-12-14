"""PP-OCR plumbing (ppocr.py, wxsend.ocr_auto): the resident process protocol, restart and fallback, the checksum
check of the bundled packages. With OCR_MODEL_DIR set (the model and dictionary) and numpy + onnxruntime importable,
also the recogniser itself on drawn text lines."""
import json, os, struct, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'content'))
os.environ.setdefault('VAR', tempfile.mkdtemp())
TMP = tempfile.mkdtemp()
os.environ['OCR_ROOT'] = TMP + '/root'
import ppocr, wxsend, wxgui  # noqa: E402

FAILS = []


def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + ('' if cond else f'  [{extra}]'))
    if not cond:
        FAILS.append(name)


# a stand-in for ocrd.py: same protocol, answers with the size it was sent
FAKE = TMP + '/fake_ocrd.py'
open(FAKE, 'w').write('''import json, struct, sys, time
mode = sys.argv[1]
out = sys.stdout
if mode == 'noready':
    sys.exit(0)
out.write(json.dumps({"ready": True}) + "\\n"); out.flush()
while True:
    h = sys.stdin.buffer.read(12)
    if len(h) < 12: break
    w, hh, n = struct.unpack(">III", h)
    d = sys.stdin.buffer.read(n)
    if mode == 'hang': time.sleep(60)
    if mode == 'die': sys.exit(1)
    out.write(json.dumps({"lines": [["%dx%d" % (w, hh), 0.9], ["第二行", 0.8]]}, ensure_ascii=False) + "\\n"); out.flush()
''')
img = wxgui.Image(3, 2, bytes(18))
e = ppocr.Engine(cmd=[sys.executable, FAKE, 'ok'])
check('engine: lines read through the process', e.read(img.rgb, 3, 2) == [('3x2', 0.9), ('第二行', 0.8)])
check('engine: the same process answers again', e.read(img.rgb, 3, 2)[0][0] == '3x2' and e.p.poll() is None)
pid = e.p.pid
e.p.kill(); e.p.wait()
check('engine: restarted after it died', e.read(img.rgb, 3, 2)[0][0] == '3x2' and e.p.pid != pid)
e._stop()

old = ppocr.TIMEOUT; ppocr.TIMEOUT = 1
e = ppocr.Engine(cmd=[sys.executable, FAKE, 'hang'])
t = time.time()
try:
    e.read(img.rgb, 3, 2); check('engine: a hung process raises', False)
except TimeoutError:
    check('engine: a hung process raises within the timeout and is stopped', time.time() - t < 5 and e.p is None)
try:
    e.read(img.rgb, 3, 2); check('engine: not respawned right after a failure', False)
except RuntimeError as x:
    check('engine: not respawned right after a failure', 'recently' in str(x), x)
ppocr.TIMEOUT = old
e = ppocr.Engine(cmd=[sys.executable, FAKE, 'noready'])
try:
    e.read(img.rgb, 3, 2); check('engine: a process that never says ready raises', False)
except Exception:
    check('engine: a process that never says ready raises', e.p is None)

# ocr_auto: PP-OCR when ready, tesseract otherwise or when PP-OCR fails; explicit `double` always tesseract
calls = []
real_ready, real_engine, real_tess = ppocr.ready, ppocr.engine, wxsend.tesseract
wxsend.tesseract = lambda im, psm=None, double=None: calls.append(('tess', double)) or 'T'
class E:
    def __init__(self, fail=False): self.fail = fail
    def read(self, rgb, w, h):
        if self.fail: raise RuntimeError('boom')
        return [('游戏开发交流群（ly dkh）', 0.97), ('包含: x', 0.5)]
try:
    ppocr.ready = lambda: True; ppocr.engine = lambda log=print: E()
    check('ocr_auto: PP-OCR lines joined', wxsend.ocr_auto(img) == '游戏开发交流群（ly dkh）\n包含: x' and calls == [])
    check('ocr_auto: an explicit double reads with tesseract', wxsend.ocr_auto(img, double=False) == 'T' and calls == [('tess', False)])
    calls.clear(); logs = []
    ppocr.engine = lambda log=print: E(fail=True)
    check('ocr_auto: PP-OCR failing falls back to tesseract, logged once',
          wxsend.ocr_auto(img, log=lambda *a: logs.append(a)) == 'T' and wxsend.ocr_auto(img, log=lambda *a: logs.append(a)) == 'T' and len(logs) == 1, logs)
    calls.clear(); ppocr.ready = lambda: False
    check('ocr_auto: engine not unpacked -> tesseract', wxsend.ocr_auto(img) == 'T' and calls == [('tess', None)])
finally:
    ppocr.ready, ppocr.engine, wxsend.tesseract = real_ready, real_engine, real_tess

# Sender: with an OCR other than plain tesseract, three readings (PP-OCR, tesseract as usual, the other way)
seen = []
def fake_ocr(im, double=None):
    seen.append(double); return {None: '蒋戏', True: '群聊', False: 'x'}[double]
s = wxsend.Sender(object.__new__(wxgui.X), ocr=fake_ocr, sleep=lambda x: None, log=lambda *a: None)
crop = wxgui.Image(10, 50, bytes(1500))
check('reads: PP-OCR first, then tesseract doubled (low crop) and not', list(s._reads(crop)) == ['蒋戏', '群聊', 'x'] and seen == [None, True, False], seen)
check('heading: the reading that is a chat section wins', s._heading(crop, wxsend.CHAT_SECTIONS) == '群聊')
check('heading: none matches -> the first reading', s._heading(crop, {'功能'}) == '蒋戏')

# install(): refuses files that do not match their pinned SHA-256, never unpacks them
pkg = TMP + '/pkg'
os.makedirs(pkg + '/apk'); os.makedirs(pkg + '/model')
open(pkg + '/apk/a.apk', 'wb').write(b'not a package')
open(pkg + '/apk/SHA256SUMS', 'w').write('0' * 64 + '  a.apk\n')
open(pkg + '/model/ch_PP-OCRv5_rec_mobile.onnx', 'wb').write(b'm')
open(pkg + '/model/ppocrv5_dict.txt', 'w').write('a\n')
open(pkg + '/model/SHA256SUMS', 'w').write(ppocr._sha(pkg + '/model/ch_PP-OCRv5_rec_mobile.onnx') + '  ch_PP-OCRv5_rec_mobile.onnx\n')
ppocr.PKG, ppocr.SUMS = pkg, pkg + '/apk/SHA256SUMS'
ppocr.MODEL, ppocr.DICT = pkg + '/model/ch_PP-OCRv5_rec_mobile.onnx', pkg + '/model/ppocrv5_dict.txt'
logs = []
check('install: a package with the wrong checksum is refused', ppocr.install(log=lambda *a: logs.append(' '.join(map(str, a)))) is False and not os.path.exists(ppocr.ROOT)
      and any('mismatch' in l for l in logs), logs)
check('ready: false when not installed', not ppocr.ready())
open(pkg + '/model/SHA256SUMS', 'w').write('1' * 64 + '  ch_PP-OCRv5_rec_mobile.onnx\n')
logs = []
check('install: a model with the wrong checksum is refused', ppocr.install(log=lambda *a: logs.append(' '.join(map(str, a)))) is False, logs)

# the recogniser itself (needs numpy + onnxruntime and the model: OCR_MODEL_DIR)
md = os.environ.get('OCR_MODEL_DIR')
try:
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    have = bool(md)
except ImportError:
    have = False
if have:
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'content', 'ocr'))
    import numpy as np
    import rec as R
    r = R.Rec(md + '/ch_PP-OCRv5_rec_mobile.onnx', md + '/ppocrv5_dict.txt')
    from PIL import Image, ImageDraw, ImageFont
    font = None
    for f in ('/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/STHeiti Medium.ttc',
              '/usr/share/fonts/noto/NotoSansCJK-Regular.ttc'):
        if os.path.exists(f):
            font = ImageFont.truetype(f, 30); break
    def draw(lines, bg=(250, 250, 250), fg=(25, 25, 25), size=(600, 90)):
        im = Image.new('RGB', size, bg); d = ImageDraw.Draw(im)
        for i, (t, c) in enumerate(lines):
            d.text((20, 8 + 42 * i), t, font=font, fill=c or fg)
        return im
    a = np.zeros((40, 200, 3), np.uint8) + 250; a[10:30, 20:120] = 20; a[33:34, 0:200] = 200
    check('lines_of: one tight box, a faint 1 px rule ignored', R.lines_of(a) == [(5, 35, 15, 125)], R.lines_of(a))
    if font:
        for name, im, want in (
                ('light, two lines', draw([('游戏开发交流群（ly dkh）', None), ('包含:程思哲', (120, 120, 120))]), '游戏开发交流群（ly dkh）'),
                ('dark theme', draw([('服务器采购', None)], bg=(30, 30, 31), fg=(230, 230, 230)), '服务器采购'),
                ('green matched part', draw([('游戏开发', (7, 193, 96))]) , '游戏开发')):
            rgb = im.tobytes()
            got = R.read(r, rgb, im.width, im.height)
            check(f'recogniser: {name}', got and wxsend.norm_name(got[0][0]) == wxsend.norm_name(want), got)
    else:
        print('SKIP recogniser on drawn text: no CJK font here')
else:
    print('SKIP recogniser: set OCR_MODEL_DIR and have numpy + onnxruntime')

print('ALL PASS' if not FAILS else 'SOME FAILED')
sys.exit(1 if FAILS else 0)
