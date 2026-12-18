"""Send one queued WeChat message by driving the cloud WeChat's window - carefully. Enter is never pressed.

Runs in the capture service (the only one allowed to reach WeChat's display). Every step is checked on a fresh
screenshot and the job stops before the final click when anything is off:

  1. the main window is there (restored from the tray if hidden), viewable, not covered where we click
  2. open the chat: click the search box, paste the name, read the highlighted hit of the result popup (section
     heading, row height, name by OCR) and click that row
  3. the chat title (OCR) must equal the target name exactly; the input box must be empty (never mix our text
     into something the user is typing)
  4. paste the text into the input box; the title is read again right before sending
  5. click WeChat's green 发送 button (found on the screenshot, its label read by OCR, not covered, no popup).
     From here on the job can only become 'sent' (the worker finds it in WeChat's database) or 'uncertain'.
     Nothing is ever retried.

A screenshot taken after the click is kept in VAR/sendshots until the worker confirms the message.
"""
import difflib, os, re, shutil, subprocess, sys, tempfile, time, unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sendq
import wxgui
from wxgui import XError

TESS_LANG = 'chi_sim+eng'

# Files: the sender copies the job's file into the cloud WeChat's own container (its /tmp, reached through
# /proc/<wechat pid>/root) and pastes it as a file:// URI. The copy stays until the job is over and WeChat had time
# to upload it (sendq.file_keep_until), then sweep_wechat() removes it.
WX_TMP = '/tmp/wxbrief_send'


class Abort(Exception):
    """Stop before the 发送 click. Nothing was sent."""
    def __init__(self, code, note):
        super().__init__(note)
        self.code, self.note = code, note


# ---------------- names ----------------
def norm_name(s):
    """What a chat title is compared on: NFKC, letters/digits/CJK only (OCR drops emoji, spaces, punctuation)."""
    s = unicodedata.normalize('NFKC', s or '')
    return ''.join(ch for ch in s if ch.isalnum()).lower()


def name_matches(got, want):
    """Exact match on normalized names, or tolerate a 1-char OCR stroke misread on long names (>= 6 chars),
    plus ellipsized prefix matching for very long group names (>= 14 chars) truncated by WeChat UI."""
    g, w = norm_name(got), norm_name(want)
    if not g or not w:
        return False
    if g == w:
        return True
    if len(w) >= 5 and abs(len(g) - len(w)) <= 1:
        diff = sum(1 for a, b in zip(g, w) if a != b) + abs(len(g) - len(w))
        if diff <= 1 or (len(w) >= 10 and difflib.SequenceMatcher(None, g, w).ratio() >= 0.88):
            return True
    # Very long group names are ellipsized by WeChat in popups/narrow headers (e.g. "0716-106（0825-82）成都迷想科...")
    if len(w) >= 14 and 10 <= len(g) < len(w):
        if w.startswith(g) or difflib.SequenceMatcher(None, g, w[:len(g)]).ratio() >= 0.90:
            return True
    return False


def title_name(ocr_text):
    """The chat name from the title bar text: take first line only (ignore group notice subtitle) and drop '(member count)' + optional WeCom badge OCR artifact."""
    t = unicodedata.normalize('NFKC', first_line(ocr_text))
    t = re.sub(r'\s*\(\s*\d+\s*\)(?:\s*[^\u4e00-\u9fff\s]{1,3})?\s*$', '', t)
    return norm_name(t)


# ---------------- layout, from pixels ----------------
def _dist(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])


def _hline(img, y, x0, x1, bg):
    """Row y between x0 and x1 is one colour that is not the background (a separator or a box edge)."""
    xs = range(x0, x1, 7)
    c = img.px((x0 + x1) // 2, y)
    if _dist(c, bg) <= 10:
        return False
    return sum(1 for x in xs if _dist(img.px(x, y), c) <= 6) >= 0.9 * len(xs)


class Layout:
    """Regions of WeChat's main window (device pixels), found on a screenshot. Raises Abort when it does not
    look like the main chat view."""
    def __init__(self, img):
        W, H = img.w, img.h
        if W < 800 or H < 500:
            raise Abort('window_small', f'微信窗口太小（{W}x{H}）')
        # Dominant color along the right margin of the chat pane (immune to disabled Send button / input box shading)
        from collections import Counter
        margin_x = W - 8
        chat_bg = Counter(img.px(margin_x, yy) for yy in range(40, H - 100, 10)).most_common(1)[0][0]
        # chat panel: from the right, along the header row, until the colour changes for good
        y = 0
        for yy in range(2, 200):                   # first row with the chat background = top of the header
            if _dist(img.px(margin_x, yy), chat_bg) <= 6:
                y = yy; break
        if not y:
            raise Abort('layout', '没找到聊天区（不是聊天界面？）')
        self.header_top = y
        row = self.header_top + 8
        x = margin_x
        while x > 100 and _dist(img.px(x, row), chat_bg) <= 6:
            x -= 1
        self.list_right = x + 1
        if not (200 <= self.list_right <= W - 300):
            raise Abort('layout', f'没找到会话列表和聊天区的分界（x={self.list_right}）')
        # left sidebar: along a row just below the title strip (above the search box)
        row2 = self.header_top + 6
        list_bg = img.px(self.list_right - 4, row2)
        x = self.list_right - 4
        while x > 2 and _dist(img.px(x, row2), list_bg) <= 6:
            x -= 1
        self.sidebar_right = x + 1
        if not (35 <= self.sidebar_right <= self.list_right - 140):
            raise Abort('layout', '没找到左侧栏')
        # search box: below the title strip in the list column, a band of a different colour
        sx = self.sidebar_right + 60
        yy = self.header_top
        while yy < self.header_top + 150 and _dist(img.px(sx, yy), list_bg) <= 6:
            yy += 1
        top = yy
        while yy < top + 120 and _dist(img.px(sx, yy), list_bg) > 6:
            yy += 1
        if not (20 <= yy - top <= 100):
            raise Abort('layout', '没找到搜索框')
        self.search = (self.sidebar_right + 20, top, self.list_right - 20, yy)
        self.chat_bg = chat_bg
        self.W, self.H = W, H
        # the chat itself (absent when no chat is open): title bar line and the input box's top edge
        x0, x1 = self.list_right + 40, W - 40
        self.header_bottom = next((yy for yy in range(self.header_top + 20, H // 3) if _hline(img, yy, x0, x1, chat_bg)), 0)
        # input box top edge: the first full-width line in the lower half (a focused box also has a bottom edge;
        # message bubbles never span the panel)
        sep = next((yy for yy in range(H // 2, H - 4) if _hline(img, yy, x0, x1, chat_bg)), 0)
        while sep and _hline(img, sep + 1, x0, x1, chat_bg):
            sep += 1
        self.chat_open = bool(self.header_top + 40 <= self.header_bottom <= self.header_top + 200 and sep)
        self.input_top = sep + 3 if sep else 0

    def need_chat(self):
        if not self.chat_open:
            raise Abort('no_chat', '微信里没有打开聊天（没找到标题栏或输入框）')

    @property
    def title_box(self):
        self.need_chat()
        return (self.list_right + 12, self.header_top + 4, self.W - 270, self.header_bottom - 2)

    @property
    def search_text_box(self):
        x0, y0, x1, y1 = self.search
        return (x0 + 46, y0 + 2, x1 - 70, y1 - 2)

    @property
    def search_click(self):
        x0, y0, x1, y1 = self.search
        return ((x0 + x1) // 2 - 40, (y0 + y1) // 2)

    @property
    def input_box(self):
        self.need_chat()
        # text area only: the bottom ~38% holds the toolbar (emoji, files...) and the 发送 button once it has focus
        return (self.list_right + 24, self.input_top + 4, self.W - 170, self.input_top + int((self.H - self.input_top) * 0.6))

    @property
    def input_click(self):
        x0, y0, x1, y1 = self.input_box
        return ((x0 + x1) // 2, min(y0 + 60, (y0 + y1) // 2))


def has_ink(img, box, bg, min_cols=2):
    """Anything drawn in `box` besides the background and WeChat's green caret."""
    x0, y0, x1, y1 = box
    cols = set()
    for y in range(max(0, y0), min(img.h, y1), 2):
        for x in range(max(0, x0), min(img.w, x1)):
            p = img.px(x, y)
            if _dist(p, bg) > 60 and not (p[1] - p[0] > 80 and p[1] - p[2] > 40):
                cols.add(x)
                if len(cols) >= min_cols:
                    return True
    return False


def _green(p):
    """WeChat's green (the enabled 发送 button, the caret): (25, 172, 113) / (7, 193, 96)."""
    return p[1] - p[0] > 80 and p[1] - p[2] > 30


def send_button(img, lay):
    """The enabled (green) 发送 button at the bottom right of the input box: ((x0, y0, x1, y1), (cx, cy)) or None.
    It is grey while the box is empty. Only the toolbar strip below the text area is searched; green pixels are
    grouped into horizontal runs so a green text caret on the last line of a multi-line message cannot merge with
    the button's bounding box."""
    lay.need_chat()
    ty = lay.input_box[3]
    cols = {}
    for y in range(ty, lay.H - 2, 2):
        for x in range(max(lay.list_right, lay.W - 480), lay.W - 2, 2):
            if _green(img.px(x, y)):
                cols.setdefault(x, []).append(y)
    if not cols:
        return None
    # Group occupied x-columns into contiguous horizontal clusters (gap > 6px splits caret from button)
    sorted_xs = sorted(cols)
    groups = [[sorted_xs[0]]]
    for x in sorted_xs[1:]:
        if x - groups[-1][-1] <= 6:
            groups[-1].append(x)
        else:
            groups.append([x])
    # Inspect clusters from rightmost to leftmost; also split vertically (gap > 6px) so a green text caret
    # directly above the Send button cannot merge vertically with the button's bounding box.
    for g in reversed(groups):
        ys_sorted = sorted({y for x in g for y in cols[x]})
        ybands = [[ys_sorted[0]]]
        for y in ys_sorted[1:]:
            if y - ybands[-1][-1] <= 6:
                ybands[-1].append(y)
            else:
                ybands.append([y])
        for yb in reversed(ybands):
            y0, y1 = yb[0], yb[-1] + 1
            pts = [(x, y) for x in g for y in cols[x] if y0 <= y < y1]
            if not pts:
                continue
            x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts) + 1
            w, h = x1 - x0, y1 - y0
            if not (40 <= w <= 300 and 24 <= h <= 110 and x1 >= lay.W - 200):
                continue
            if len(pts) < 0.7 * ((w + 1) // 2) * ((h + 1) // 2):       # mostly filled (rounded corners, white text)
                continue
            return (x0, y0, x1, y1), ((x0 + x1) // 2, (y0 + y1) // 2)
    return None


def whiten(img):
    """White text on a coloured button -> grey levels by the darkest channel (white stays 255, green drops to ~25),
    so the OCR (which looks at the brightest channel) sees high contrast."""
    out = bytearray(len(img.rgb))
    for i in range(0, len(img.rgb), 3):
        m = min(img.rgb[i], img.rgb[i + 1], img.rgb[i + 2])
        out[i] = out[i + 1] = out[i + 2] = m
    return wxgui.Image(img.w, img.h, bytes(out))


def popup_row(img):
    """The highlighted first result in WeChat's search popup: a band of a different background on the panel.
    Returns {'box', 'lines', 'head', 'click', 'height'} in popup coordinates, or None."""
    s = 0.5 if img.w < 460 else 1.0
    sc = lambda v: max(1, int(round(v * s)))
    x = sc(24)
    if img.w < sc(300) or img.h < sc(200):
        return None
    scan_x = max(x + sc(100), img.w - sc(90))
    y = sc(20)
    bg = img.px(scan_x, y)
    while y < img.h and _dist(img.px(scan_x, y), bg) <= 8:
        y += 1
    y0 = y
    if y0 >= img.h:
        return None
    # skip 1-2px rounded border transition
    band = img.px(scan_x, min(img.h - 1, y0 + sc(6)))
    while y < img.h and (_dist(img.px(scan_x, y), band) <= 8 or y < y0 + sc(6)):
        y += 1
    y1 = y
    if not (sc(60) <= y1 - y0 <= sc(260)) or _dist(band, bg) < 10:
        return None
    xr = img.w - 1
    while xr > x and _dist(img.px(xr, min(img.h - 1, y0 + sc(6))), band) > 8:
        xr -= 1
    if xr - x < sc(240):
        return None
    cy = (y0 + y1) // 2
    lines = [(sc(110), cy - sc(30), xr - sc(60), cy + sc(30)),
             (sc(110), max(y0, cy - sc(54)), xr - sc(60), cy - sc(2))]
    return {'box': (x, y0, xr, y1), 'lines': lines, 'click': ((x + xr) // 2, cy),
            'head': (sc(12), max(sc(4), y0 - sc(56)), xr - sc(60), y0), 'height': y1 - y0}


def function_rows(img):
    """Rows of the search popup's 功能 section: a solid green disc icon at the left (文件传输助手 has one; web
    suggestions and chat-history rows do not). Returns a list of {'box', 'name', 'head', 'click', 'height'}."""
    if img.w < 300 or img.h < 200:
        return []
    rows, run = [], None
    for y in range(img.h):
        xs = [x for x in range(60, 150) if _green(img.px(x, y))]
        # a disc row: green starts near the left edge and spans the icon (its white glyph leaves gaps inside);
        # matched green text starts further right
        if len(xs) >= 12 and xs[0] < 110 and xs[-1] - xs[0] >= 30:
            run = [run[0], y] if run else [y, y]
        elif run:
            rows.append(run); run = None
    out = []
    for y0, y1 in rows:
        if not (40 <= y1 - y0 + 1 <= 110):
            continue
        cy = (y0 + y1) // 2
        xs = [x for x in range(40, 200) if _green(img.px(x, y0 + 4))]
        xl = min(xs) if xs else 0
        xr = 40
        for x in range(xl, min(img.w, xl + 140)):             # right edge of the disc on its middle row
            if _green(img.px(x, cy)):
                xr = x
            elif x > xr + 20:
                break
        if not (40 <= xr - xl <= 110):
            continue
        out.append({'box': (40, y0 - 8, img.w - 60, y1 + 8), 'name': (xr + 12, cy - 30, img.w - 110, cy + 30),
                    'head': (40, max(0, y0 - 80), img.w - 90, y0 - 12), 'click': ((xr + img.w - 60) // 2, cy),
                    'height': y1 - y0 + 1})
    return out


# The one chat that WeChat's search only lists under 功能 (its first row is then a web suggestion). It is opened
# from that section only when it is exactly the target, the heading reads 功能 and the name reads exactly.
FUNCTION_CHATS = {'文件传输助手'}


# Sections of the search popup whose first row opens a chat. Anything else (搜索网络结果 suggestions, 功能,
# 聊天记录...) is refused: its first row opens a web search or a message list, not the chat.
CHAT_SECTIONS = {'联系人', '群聊', '最常使用', 'contacts', 'groupchats', 'mostused', 'tophits', 'recent'}
ROW_MIN = 90        # chat rows carry an avatar and are tall; web-search suggestion rows are about 60 px


def first_line(text):
    return next((l.strip() for l in (text or '').splitlines() if l.strip()), '')


def _upscale2x(g, w, h):
    """2x bilinear upscale of a grayscale bytearray for crisp 1x-DPI OCR."""
    nw, nh = w * 2, h * 2
    out = bytearray(nw * nh)
    for y in range(nh):
        sy = min(h - 1, y >> 1)
        sy1 = min(h - 1, sy + (y & 1))
        r0, r1 = sy * w, sy1 * w
        row = y * nw
        for x in range(nw):
            sx = min(w - 1, x >> 1)
            sx1 = min(w - 1, sx + (x & 1))
            out[row + x] = (g[r0 + sx] + g[r0 + sx1] + g[r1 + sx] + g[r1 + sx1]) >> 2
    return out, nw, nh


# ---------------- OCR ----------------
_QWEN_OCR_DOWN_UNTIL = 0.0


def _qwen_ocr(img):
    """Optional local Qwen4 Vision OCR (when QWEN_OCR_URL is set); far more accurate than Tesseract on 1x-DPI CJK."""
    global _QWEN_OCR_DOWN_UNTIL
    url = os.environ.get('QWEN_OCR_URL', '').strip()
    if not url or time.monotonic() < _QWEN_OCR_DOWN_UNTIL:
        return None
    import base64, json, urllib.request
    key = os.environ.get('QWEN_OCR_KEY', '').strip()
    if not key and os.path.exists('/data2/maya/b12/api_key'):
        key = open('/data2/maya/b12/api_key').read().strip()
    model = os.environ.get('QWEN_OCR_MODEL', 'qwen4-35b-a3b')
    b64 = base64.b64encode(img.png()).decode('ascii')
    payload = {
        'model': model,
        'temperature': 0,
        'max_tokens': 64,
        'messages': [{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': '精确抄写图片中的文字，原样输出，不要任何解释、标点修饰或多余换行。'},
                {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + b64}},
            ],
        }],
    }
    req = urllib.request.Request(
        url.rstrip('/') + '/chat/completions',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
        method='POST',
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=8) as r:
            d = json.loads(r.read().decode('utf-8'))
            return (d['choices'][0]['message'].get('content') or '').strip()
    except Exception:
        _QWEN_OCR_DOWN_UNTIL = time.monotonic() + 60.0
        return None


def tesseract(img, psm=None):
    """OCR with local Qwen4 Vision (if configured) or Tesseract (chi_sim+eng) fallback."""
    if os.environ.get('QWEN_OCR_URL'):
        qres = _qwen_ocr(img)
        if qres is not None:
            return qres
    psm = psm or ('6' if img.h > 100 else '7')
    n = img.w * img.h
    g_max = bytearray(n)
    total = 0
    for i in range(n):
        v = max(img.rgb[3 * i], img.rgb[3 * i + 1], img.rgb[3 * i + 2])
        g_max[i] = v; total += v
    if n and total / n < 128:
        g = bytearray(255 - v for v in g_max)
    else:
        g = bytearray(min(img.rgb[3 * i], img.rgb[3 * i + 1], img.rgb[3 * i + 2]) for i in range(n))
    w, h = img.w, img.h
    if h < 60 and w > 0 and h > 0:
        g, w, h = _upscale2x(g, w, h)
    with tempfile.NamedTemporaryFile(suffix='.pgm', delete=False) as f:
        f.write(b'P5 %d %d 255\n' % (w, h) + bytes(g))
        path = f.name
    try:
        r = subprocess.run(['tesseract', path, 'stdout', '-l', TESS_LANG, '--psm', str(psm)],
                           capture_output=True, timeout=30)
        return r.stdout.decode('utf-8', 'replace').strip()
    finally:
        os.remove(path)


MARK_UNREAD_CHATS = {c.strip() for c in os.environ.get('WXSEND_MARK_UNREAD_CHATS', '').split(',') if c.strip()}
MARK_UNREAD_LABELS = {'markasunread', '标为未读', '标记为未读'}


def _find_selected_chat_row(img, lay):
    """Find the active WeChat green-highlighted chat row (y0, y1) in the left chat list, or None."""
    x_l = lay.sidebar_right + 4
    x_r = lay.list_right - 4
    if x_l >= x_r or lay.header_bottom >= lay.H - 40:
        return None
    start = None
    for y in range(lay.header_bottom, lay.H):
        rl, gl, bl = img.px(x_l, y)
        rr, gr, br = img.px(x_r, y)
        is_sel = (gl > rl + 40 and gl > bl + 20) and (gr > rr + 40 and gr > br + 20)
        if is_sel:
            if start is None:
                start = y
        elif start is not None:
            if 45 <= y - start <= 95:
                return (start, y - 1)
            start = None
    if start is not None and 45 <= lay.H - start <= 95:
        return (start, lay.H - 1)
    return None


def _find_menu_item_y(lines, labels=MARK_UNREAD_LABELS):
    """Return the exact y-center of the menu item whose normalized OCR matches `labels`, or None."""
    for yc, txt in lines:
        if norm_name(txt) in labels:
            return yc
    return None


def _ocr_tsv_lines(img):
    """Run tesseract TSV on a popup image and return [(y_center, text), ...] in popup coordinates."""
    n = img.w * img.h
    if not n:
        return []
    g_max = bytearray(n)
    total = 0
    for i in range(n):
        v = max(img.rgb[3 * i], img.rgb[3 * i + 1], img.rgb[3 * i + 2])
        g_max[i] = v; total += v
    if total / n < 128:
        g = bytearray(255 - v for v in g_max)
    else:
        g = bytearray(min(img.rgb[3 * i], img.rgb[3 * i + 1], img.rgb[3 * i + 2]) for i in range(n))
    w, h, scale = img.w, img.h, 1
    if img.w < 460:
        g, w, h = _upscale2x(g, w, h)
        scale = 2
    with tempfile.NamedTemporaryFile(suffix='.pgm', delete=False) as f:
        f.write(b'P5 %d %d 255\n' % (w, h) + bytes(g))
        path = f.name
    try:
        r = subprocess.run(['tesseract', path, 'stdout', '-l', TESS_LANG, '--psm', '6', 'tsv'],
                           capture_output=True, timeout=30)
        out = r.stdout.decode('utf-8', 'replace')
    finally:
        os.remove(path)
    grouped = {}
    for row in out.splitlines()[1:]:
        cols = row.split('\t')
        if len(cols) >= 12 and cols[11].strip():
            key = (cols[2], cols[3], cols[4])
            top, height = int(cols[7]) // scale, int(cols[9]) // scale
            grouped.setdefault(key, []).append((top + height // 2, cols[11].strip()))
    lines = []
    for ws in grouped.values():
        yc = sum(y for y, _ in ws) // len(ws)
        lines.append((yc, ' '.join(t for _, t in ws)))
    lines.sort(key=lambda x: x[0])
    return lines


def _find_section_hit(img, want):
    """Scan a search popup for a Contacts/Group Chats section below Internet search results and return a click row."""
    s = 0.5 if img.w < 460 else 1.0
    # Use full-popup TSV to locate section headers, then re-read candidate rows cropped past the avatar column
    # (x >= 105*s) with single-line tesseract so colorful avatars never corrupt the first CJK glyph (e.g. 橙 -> MD 福).
    lines = _ocr_tsv_lines(img)
    in_chat_sec = False
    x_txt = min(img.w - 1, int(105 * s))
    half = int(28 * s)
    ocr_half = int(40 * s)
    for yc, txt in lines:
        nt = norm_name(txt)
        if any(sec in nt for sec in ('groupchats', 'roupchats', 'contacts', 'mostused', '联系人', '群聊', '最常使用')):
            in_chat_sec = True
            continue
        if any(stop in nt for stop in ('chathistory', 'athistory', 'internetsearch', 'temetsearch', '聊天记录', '搜索网络', '功能')):
            in_chat_sec = False
            continue
        if not in_chat_sec:
            continue
        y1, y2 = max(0, yc - half), min(img.h, yc + half)
        oy1, oy2 = max(0, yc - ocr_half), min(img.h, yc + ocr_half)
        cands = [txt]
        if x_txt < img.w - 10 and oy2 > oy1 + 4:
            row_txt = first_line(tesseract(img.crop(x_txt, oy1, img.w, oy2), psm='7'))
            if row_txt:
                cands.insert(0, row_txt)
        for ct in cands:
            cnt = norm_name(ct)
            if (
                name_matches(ct, want)
                or (len(want) >= 3 and want in cnt)
                or (len(want) >= 12 and want[:10] in cnt)
            ):
                return {'box': (int(24 * s), y1, img.w - int(24 * s), y2),
                        'click': (img.w // 2, yc), 'height': y2 - y1}
    return None


# ---------------- windows over the main one at the 发送 click ----------------
# WeChat opens small windows of its own next to the input box while text is in it: typing or pasting a word such as
# a common word such as "哈哈" shows a sticker suggestion strip (按"向下"键选择表情, 704x328 on the cloud WeChat, just above the input
# box, keyboard focus stays in the box). A click on 发送 with it open sends the text as typed (tested on 文件传输助手).
# Such a window is let through only when it is small, sits in the lower half of the main window and is clear of the
# button; anything else (search results, a dialog, a big panel) still stops the send.
POP_MAX_W, POP_MAX_H = 0.45, 0.40      # of the main window
POP_BTN_MARGIN = 12                     # px around the button's centre that must be free


def harmless_popup(main, pop, btn):
    """main, pop: (root x, root y, w, h); btn: the 发送 button's centre in root coordinates. True for a small window
    near the input box that does not reach the button."""
    mx, my, mw, mh = main
    px, py, pw, ph = pop
    bx, by = btn
    m = POP_BTN_MARGIN
    if pw > mw * POP_MAX_W or ph > mh * POP_MAX_H:
        return False
    if py < my + mh // 2:
        return False
    if px - m <= bx < px + pw + m and py - m <= by < py + ph + m:
        return False
    return True


def _desc(w):
    """(window, (x, y, w, h), WM_CLASS) -> a short text for logs and notes."""
    win, (x, y, ww, hh), cls = w
    name = (cls or b'').split(b'\0')[0].decode('latin1', 'replace') or '?'
    return f'{name} {ww}x{hh} @({x},{y}) id={win}'


# ---------------- files: into WeChat's container and out again ----------------
def wechat_root(pid=None):
    pid = pid or wxgui.wechat_pid()
    if not pid:
        raise Abort('no_window', '云微信没有运行，没有发送')
    return f'/proc/{pid}/root'


def stage_file(job, root=None):
    """Copy the job's file to <WeChat's /tmp>/wxbrief_send/<job id>/<name>: directories 0777, the file 0644. Returns
    the path as WeChat sees it. Raises Abort (nothing was sent) when the file is missing or the copy is incomplete."""
    src, name = job.get('file_path'), job.get('file_name') or ''
    if not src or not os.path.isfile(src):
        raise Abort('no_file', '要发的文件不见了（暂存文件已被清理？），没有发送')
    if not name or '/' in name or name in ('.', '..'):
        raise Abort('bad_name', '文件名不合法，没有发送')
    root = root or wechat_root()
    top = root + WX_TMP
    d = f'{top}/{int(job["id"])}'
    try:
        os.makedirs(d, exist_ok=True)
        for x in (top, d):
            os.chmod(x, 0o777)
        dst = f'{d}/{name}'
        if os.path.lexists(dst):
            os.remove(dst)
        try:
            os.link(src, dst)                 # same filesystem: no copy
        except OSError:
            with open(src, 'rb') as fi, open(dst, 'xb') as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
        os.chmod(dst, 0o644)
        want = job.get('file_size')
        if want is not None and os.path.getsize(dst) != int(want):
            raise OSError(f'copied {os.path.getsize(dst)} of {want} bytes')
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        raise Abort('file_copy', f'没能把文件放进云微信（{e}），没有发送')
    return f'{WX_TMP}/{int(job["id"])}/{name}'


def sweep_wechat(root=None, now=None, job_row=None, log=print):
    """Remove copies in WeChat's /tmp/wxbrief_send whose job is over and past its grace period (or unknown).
    Returns how many directories were removed."""
    now = now or time.time()
    job_row = job_row or sendq.job_row
    try:
        root = root or wechat_root()
    except Abort:
        return 0
    top = root + WX_TMP
    try:
        names = os.listdir(top)
    except OSError:
        return 0
    n = 0
    for x in names:
        d = f'{top}/{x}'
        r = job_row(int(x)) if x.isdigit() else None
        if r is not None:
            until = sendq.file_keep_until(r)
            if until is None or until > now:
                continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    if n:
        log('sender: removed', n, 'sent file copies from the WeChat container')
    return n


# ---------------- one job ----------------
class Sender:
    def __init__(self, gui, ocr=tesseract, sleep=None, log=print, shots=None, may_send=None, stage=None):
        self.g, self.ocr, self.log = gui, ocr, log
        self.stage = stage or stage_file
        self.may_send = may_send or sendq.may_send
        self.sleep = sleep or (lambda s: gui.pump(s))
        self.shots = shots or sendq.SHOTS

    def _win(self):
        w = self.g.main_window()
        if not w and self.g.hidden_main():
            # closed to the tray: show it the way a tray click does
            self.log('sender: WeChat main window hidden, restoring it from the tray')
            self.g.restore()
            for _ in range(30):
                self.sleep(0.2)
                w = self.g.main_window()
                if w:
                    self.sleep(0.8)         # let it paint
                    break
        if not w:
            raise Abort('no_window', '没找到微信主窗口（未登录或窗口被最小化/关闭）')
        return w

    def _look(self, win):
        img = self.g.image(win)
        return img, Layout(img)

    def _read(self, img, box):
        return self.ocr(img.crop(*box))

    def _click(self, win, xy):
        if self.g.covered_at(win, *xy):
            raise Abort('covered', '微信窗口被别的窗口挡住了')
        self.g.click(win, *xy)

    def _title_ok(self, img, lay, want):
        got = self._read(img, lay.title_box)
        return name_matches(title_name(got), want), got

    def save_shot(self, img, jid):
        try:
            os.makedirs(self.shots, exist_ok=True)
            p = f'{self.shots}/{jid}.png'
            with open(p, 'wb') as f:
                f.write(img.png())
            return p
        except Exception as e:
            self.log('sender: screenshot not saved', e)
            return None

    def _clear_search(self):
        """Empty the search box. Only called while the search popup is up, i.e. the focus is in the search box."""
        self.g.key('ctrl', 'a'); self.sleep(0.4); self.g.key('backspace'); self.sleep(0.3)

    def _wait_popup(self, win, secs=3.0):
        end = time.time() + secs
        while True:
            p = self.g.popup(win)
            if p or time.time() > end:
                return p
            self.sleep(0.1)

    def _function_row(self, pimg, want):
        """文件传输助手 under the 功能 heading: the first green-disc row whose heading reads 功能 and whose name reads
        exactly the target. None otherwise."""
        for r in function_rows(pimg):
            if norm_name(self.ocr(pimg.crop(*r['head']))) == '功能' and \
                    norm_name(first_line(self.ocr(pimg.crop(*r['name'])))) == want:
                return r
            return None                 # only the first such row is considered
        return None

    def open_chat(self, win, name):
        """Open the chat named `name` through WeChat's search and check its title. Never presses Enter or Esc here:
        the matching result row is clicked after its text was read, and the title is read after it opened."""
        want = norm_name(name)
        if not want:
            raise Abort('bad_name', '会话名为空或只有表情符号，无法核对标题')
        self.g.activate(win)
        self.sleep(0.4)
        img, lay = self._look(win)
        if self.g.popup(win):
            # a leftover search popup (it takes the keyboard): a click on the empty title strip closes it
            self.g.click(win, lay.W // 2, max(4, lay.header_top // 2))
            self.sleep(0.5)
            if self.g.popup(win):
                raise Abort('covered', '微信有别的弹出窗口开着，没有操作')
            img, lay = self._look(win)
        if lay.chat_open and self._title_ok(img, lay, want)[0]:
            return img, lay
        # the cloud WeChat is used by brief only (nobody types there): whatever is left in the input box of the chat
        # shown now is a leftover; empty it, so a stray paste below can be taken out again without loss
        if lay.chat_open and has_ink(img, lay.input_box, lay.chat_bg):
            img, lay = self._empty_input(win, 'current')
        stray_safe = lay.chat_open
        self._click(win, lay.search_click)
        self.sleep(0.4)
        self.g.set_clipboard(name)
        self.g.key('ctrl', 'a')                 # replace anything left in the search box
        self.sleep(0.3)
        self.g.key('ctrl', 'v')
        pop = self._wait_popup(win)
        if not pop:
            # the name did not land in the search box. If it landed in the (empty) input box, it is only our text.
            img, lay = self._look(win)
            if stray_safe and lay.chat_open and has_ink(img, lay.input_box, lay.chat_bg):
                self.g.key('ctrl', 'a'); self.sleep(0.4); self.g.key('backspace'); self.sleep(0.3)
            raise Abort('search_failed', '粘贴会话名后没有出现搜索结果，已停止')
        pimg = row = None
        for _ in range(5):                      # the popup is rebuilt while results load: take a settled one
            self.sleep(0.6)
            pop = self.g.popup(win)
            if not pop:
                continue
            try:
                pimg = self.g.image(pop)
            except XError:
                continue
            row = popup_row(pimg)
            if row:
                break
        section_verified = False
        if not row and pimg and self.ocr is tesseract:
            row = _find_section_hit(pimg, want)
            if row:
                section_verified = True
        if not row:
            self._clear_search()
            raise Abort('search_failed', '搜索结果里没找到高亮的第一项，已停止')
        if not section_verified:
            head = norm_name(self.ocr(pimg.crop(*row['head'])))
            row_min = int(ROW_MIN * (0.5 if pimg.w < 460 else 1.0))
            if row['height'] < row_min or head not in CHAT_SECTIONS:
                frow = self._function_row(pimg, want) if want in {norm_name(x) for x in FUNCTION_CHATS} else None
                if not frow and self.ocr is tesseract:
                    frow = _find_section_hit(pimg, want)
                    if not frow and len(want) >= 4:
                        # Some WeChat builds bury un-saved group chats under Internet results for full queries;
                        # re-focus search box and retry with a 2-char non-space prefix while still verifying the FULL target name.
                        self.g.click(win, *lay.search_click); self.sleep(0.25)
                        self.g.set_clipboard(re.sub(r'\s+', '', name)[:2])
                        self.g.key('ctrl', 'a'); self.sleep(0.2); self.g.key('ctrl', 'v'); self.sleep(1.3)
                        pop2 = self.g.popup(win)
                        if pop2:
                            try:
                                pimg2 = self.g.image(pop2)
                                r2 = popup_row(pimg2)
                                if r2:
                                    h2 = norm_name(self.ocr(pimg2.crop(*r2['head'])))
                                    if h2 in CHAT_SECTIONS:
                                        reads2 = [first_line(self.ocr(pimg2.crop(*b))) for b in r2['lines']]
                                        if any(name_matches(x, want) for x in reads2):
                                            pop, pimg, frow = pop2, pimg2, r2
                                if not frow:
                                    hit2 = _find_section_hit(pimg2, want)
                                    if hit2:
                                        pop, pimg, frow = pop2, pimg2, hit2
                            except XError:
                                pass
                if not frow:
                    self._clear_search()
                    raise Abort('search_mismatch', f'搜索结果第一项不是联系人或群聊（分组「{head}」），没有打开')
                row = frow
            else:
                reads = [first_line(self.ocr(pimg.crop(*b))) for b in row['lines']]
                got = next((r for r in reads if name_matches(r, want)), reads[0])
                if not name_matches(got, want):
                    self._clear_search()
                    raise Abort('search_mismatch', f'搜索结果第一项是「{got}」，不是「{name}」，没有打开')
        # click exactly the row that was read: same popup, same pixels, nothing on top of it
        try:
            same = self.g.popup(win) == pop and self.g.image(pop).crop(*row['box']).rgb == pimg.crop(*row['box']).rgb
        except XError:
            same = False
        if not same:
            self._clear_search()
            raise Abort('search_changed', '搜索结果在核对后变了，没有打开')
        if self.g.covered_at(pop, *row['click']):
            raise Abort('covered', '搜索结果被别的窗口挡住了')
        self.g.click(pop, *row['click'])
        self.sleep(1.2)
        img, lay = self._look(win)
        ok, got = self._title_ok(img, lay, want)
        if not ok:
            raise Abort('title_mismatch', f'打开的聊天标题是「{got}」，不是「{name}」，没有发送')
        return img, lay

    def _before_click(self, win, want, name):
        """After the paste: the text is in the box, the title is still the chat, the 发送 button is there and free.
        Returns the button's centre and the layout read after the paste. Raises Abort."""
        self.sleep(0.8)
        img, lay = self._look(win)
        if not has_ink(img, lay.input_box, lay.chat_bg):
            raise Abort('paste_failed', '文字没有粘贴进输入框，没有发送')
        ok, got = self._title_ok(img, lay, want)
        if not ok:
            raise Abort('title_changed', f'粘贴后标题变成了「{got}」，没有发送（文字可能留在输入框里）')
        # the last step is a click on WeChat's own 发送 button (never Enter): it must be there, green, read 发送,
        # uncovered, in the same main window, no popup other than a harmless one near the input box
        btn = send_button(img, lay)
        if not btn:
            raise Abort('no_send_button', '没找到绿色的「发送」按钮，没有发送（文字留在输入框里）')
        (bx0, by0, bx1, by1), centre = btn
        label = norm_name(self.ocr(whiten(img.crop(bx0 + 2, by0 + 2, bx1 - 2, by1 - 2))))
        if label not in ('发送', '发送s', 'send', 'sends'):          # some builds show the shortcut: 发送(S) / Send(S)
            raise Abort('no_send_button', f'按钮上的字是「{label}」而不是「发送」，没有发送（文字留在输入框里）')
        self._check_clear(win, centre)
        return centre, lay

    def _check_clear(self, win, centre):
        """Right before the click: the same main window, nothing stacked on the button, no popup other than a harmless
        one near the input box (see harmless_popup). Each case has its own code and a detailed log line."""
        now = self.g.main_window()
        if now != win:
            self.log(f'sender: main window changed before 发送: was {win}, now {now}')
            raise Abort('window_changed', '点「发送」前微信主窗口变了（被关掉、隐藏或重开），没有发送')
        cov = self.g.covering(win, *centre)
        if cov:
            self.log('sender: 发送 button covered by', _desc(cov))
            raise Abort('covered', f'点「发送」前「发送」按钮被别的窗口挡住了（{_desc(cov)}），没有发送')
        pops = self.g.popups(win)
        if pops:
            main = self.g.rect(win)
            btn = self.g.to_root(win, *centre)
            for p in pops:
                ok = harmless_popup(main, p[1], btn)
                self.log('sender: popup at 发送', _desc(p), 'main', main, 'button', btn, 'harmless' if ok else 'blocking')
                if not ok:
                    raise Abort('popup', f'点「发送」前微信开着弹出窗口（{_desc(p)}，主窗口 {main[2]}x{main[3]}），没有发送')

    def _empty_input(self, win, which):
        """Empty the input box of the open chat (Ctrl+A, Backspace) and check it is empty. The text is never read.
        Raises Abort if it cannot be emptied (covered, or still not empty afterwards)."""
        img, lay = self._look(win)
        if self.g.covered_at(win, *lay.input_click):
            raise Abort('covered', '输入框里有残留文字，但输入框被别的窗口挡住了，没有操作')
        for _ in range(2):
            self.g.click(win, *lay.input_click)
            self.sleep(0.3)
            self.g.key('ctrl', 'a'); self.sleep(0.4); self.g.key('backspace'); self.sleep(0.5)
            img, lay = self._look(win)
            if not has_ink(img, lay.input_box, lay.chat_bg):
                self.log(f'sender: leftover text in the {which} chat input box emptied')
                return img, lay
        self.log(f'sender: leftover text in the {which} chat input box could not be emptied')
        raise Abort('input_stuck', '输入框里有残留文字，清空后仍不为空，没有发送（不会把旧字一起发出）')

    def _undo_paste(self, win, want):
        """Take our own pasted text out of the input box: only in the same main window, with the title still the
        chat we pasted into and the box not covered. True if the box is empty afterwards."""
        try:
            if self.g.main_window() != win:
                return False
            img, lay = self._look(win)
            if not lay.chat_open or not self._title_ok(img, lay, want)[0]:
                return False
            if not has_ink(img, lay.input_box, lay.chat_bg):
                return True
            if self.g.covered_at(win, *lay.input_click):
                return False
            self.g.click(win, *lay.input_click)
            self.sleep(0.3)
            self.g.key('ctrl', 'a'); self.sleep(0.4); self.g.key('backspace'); self.sleep(0.5)
            img, lay = self._look(win)
            done = not has_ink(img, lay.input_box, lay.chat_bg)
            self.log('sender: pasted text taken out again' if done else 'sender: pasted text could not be taken out')
            return done
        except Exception as e:
            self.log('sender: undo paste failed', repr(e))
            return False
        finally:
            try:
                self.g.clear_clipboard()
            except Exception:
                pass

    @staticmethod
    def _note_undo(note, done):
        if done:
            return note.replace('（文字留在输入框里）', '').replace('（文字可能留在输入框里）', '') + '；刚粘贴的文字已从输入框清掉'
        if '输入框里' in note:
            return note
        return note + '（刚粘贴的文字没能清掉，留在输入框里）'

    def run(self, job, before_send=None, dry=False):
        """Returns ('submitted', ts_before, note, shot) or ('checked', ...) for a dry run. Raises Abort."""
        name, text = job['chat_name'] or '', job['text']
        if not self.may_send(job.get('chat')):
            # the last line of the whitelist: no window is looked at, nothing is searched or opened
            self.log('sender: refused, not in the sendable list:', job.get('chat'))
            raise Abort('not_sendable', '已拒绝：' + sendq.NOT_SENDABLE + '，没有发送')
        want = norm_name(name)
        is_file = job.get('kind') == 'file'
        wx_path = None
        if is_file and not dry:
            wx_path = self.stage(job)           # before the window is touched: a failed copy changes nothing
            self.log('sender: file staged for WeChat:', wx_path)
        win = self._win()
        img, lay = self.open_chat(win, name)
        if has_ink(img, lay.input_box, lay.chat_bg):
            # a leftover in the target chat: empty it first, never send it along with the new text
            img, lay = self._empty_input(win, 'target')
            ok, got = self._title_ok(img, lay, want)
            if not ok:
                raise Abort('title_changed', f'清空输入框后标题变成了「{got}」，没有发送')
        if dry:
            return ('checked', None, f'已打开「{name}」并核对标题，输入框为空（演练，没有输入和发送）', None)
        self._click(win, lay.input_click)
        self.sleep(0.3)
        if is_file:
            self.g.set_clipboard_files([wx_path])
        else:
            self.g.set_clipboard(text)
        self.g.key('ctrl', 'v')
        try:
            if is_file:
                self.sleep(1.0)                 # WeChat reads the file to draw the card / thumbnail
            centre, lay = self._before_click(win, want, name)
        except Abort as e:
            # the box was empty before our paste: whatever is in it now is our text. Take it out again so it does not
            # stay as a draft for the next job to clean up.
            if e.code != 'paste_failed':
                e.note = self._note_undo(e.note, self._undo_paste(win, want))
            if is_file:
                e.note = e.note.replace('文字', '文件')
            raise
        except Exception:
            self._undo_paste(win, want)
            raise
        ts = int(time.time())
        if before_send:
            before_send(ts)
        self.g.click(win, *centre)
        self.sleep(1.2)
        note = None
        try:
            img = self.g.image(win)
            try:
                post_lay = Layout(img)
                if not post_lay.chat_open:
                    post_lay = lay
            except Abort:
                post_lay = lay
            if is_file and has_ink(img, post_lay.input_box, post_lay.chat_bg):
                self.sleep(1.5)                 # a big attachment can take a moment to leave the box
                img = self.g.image(win)
            shot = self.save_shot(img, job['id'])
            if has_ink(img, post_lay.input_box, post_lay.chat_bg):
                note = '点「发送」后输入框没有清空，可能没有发出（' + ('文件' if is_file else '文字') + '仍在输入框里）'
        except Exception as e:
            shot = None
            note = f'点「发送」后截图失败：{e}'
        self.g.clear_clipboard()
        if note is None and job.get('chat') in MARK_UNREAD_CHATS:
            self.mark_chat_unread(win, want)
        return ('submitted', ts, note, shot)

    def mark_chat_unread(self, win, want):
        """Best-effort: right-click the active selected row of `want` in the chat list and click Mark as Unread / 标为未读
        so self-chat messages show an unread badge on the user's phone. Never raises or alters the send verdict."""
        try:
            img, lay = self._look(win)
            row = _find_selected_chat_row(img, lay)
            if not row:
                self.log('sender: mark_unread skipped (selected row not found)')
                return False
            y0, y1 = row
            name_box = (lay.sidebar_right + 56, y0 + 6, max(lay.sidebar_right + 80, lay.list_right - 40), min(y1, y0 + 36))
            got = first_line(self.ocr(whiten(img.crop(*name_box))))
            if not name_matches(got, want):
                self.log(f'sender: mark_unread skipped (row "{got}" != "{want}")')
                return False
            cx = (lay.sidebar_right + lay.list_right) // 2
            cy = (y0 + y1) // 2
            self.g.click(win, cx, cy, button=3)
            self.sleep(0.45)
            menus = self.g.popups(win, min_w=80, min_h=60)
            if not menus:
                self.log('sender: mark_unread skipped (context menu did not open)')
                return False
            pwin, _, _ = menus[-1]
            pimg = self.g.image(pwin)
            yc = _find_menu_item_y(_ocr_tsv_lines(pimg))
            if yc is None:
                # Likely already unread (showing "Mark as Read") — dismiss cleanly without clicking anything destructive
                self.g.click(win, lay.W // 2, max(4, lay.header_top // 2))
                self.sleep(0.2)
                self.log('sender: mark_unread skipped (menu item not present / already unread)')
                return False
            self.g.click(pwin, pimg.w // 2, yc)
            self.sleep(0.25)
            self.log('sender: marked chat unread:', want)
            return True
        except Exception as e:
            self.log('sender: mark_unread error (non-fatal):', repr(e))
            return False


# ---------------- the loop in the capture service ----------------
def loop(log, connect, paused=lambda: False, stop=lambda: False):
    """Process the queue forever, one job at a time. connect() -> an X object (wxgui.X)."""
    j = sendq.busy_job()
    if j and j['phase'] in ('gui', 'enter'):
        # we died in the middle of a job: before the 发送 click it is safe to call it failed, at the click it is uncertain
        if j['phase'] == 'gui':
            sendq.fail(j['id'], 'restarted', '发送进程中途重启，点「发送」前就停了，没有发送')
        else:
            sendq.mark_uncertain(j['id'], '发送进程在点「发送」时重启，不确定是否发出；不会重发')
    last_sweep = 0
    while not stop():
        try:
            if time.time() - last_sweep > 60:      # copies left in WeChat's container (also those of a previous run)
                last_sweep = time.time()
                sweep_wechat(log=log)
            _one(log, connect, paused)
        except Exception as e:               # never let the sender thread die (a locked database, a full disk...)
            log('sender: loop error', repr(e))
            time.sleep(5)


_SEARCH_CHANGED_RETRY_WAIT = 1.5


def _one(log, connect, paused):
    """One round: heartbeat, then at most one job."""
    try:
        with open(sendq.ALIVE, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass
    if paused():                      # gdb holds WeChat while a new passphrase is captured
        time.sleep(2); return
    job = sendq.claim()
    if not job:
        time.sleep(1); return
    log('sender: job', job['id'], 'to', job['chat'])
    if not sendq.may_send(job['chat']):
        # refused before connecting to the display at all
        log('sender: job', job['id'], 'refused: not in the sendable list')
        sendq.fail(job['id'], 'not_sendable', '已拒绝：' + sendq.NOT_SENDABLE + '，没有发送')
        return
    g = None
    phase = {}
    try:
        g = connect()
        s = Sender(g, log=log)

        def before_send(ts):
            phase['enter'] = ts
            c = sendq.conn()
            c.execute("update send_queue set phase='enter', ts_before=? where id=?", (ts, job['id'])); c.commit(); c.close()
        try:
            _, ts, note, shot = s.run(job, before_send)
        except Abort as e:
            if e.code == 'search_changed' and not phase.get('enter'):
                # Search popup can redraw mid-OCR while async results load; nothing was opened or typed,
                # so one calm retry after settling is strictly idempotent while preserving Sender.run()'s contract.
                log('sender: job', job['id'], 'transient search_changed before opening chat; retrying once')
                time.sleep(_SEARCH_CHANGED_RETRY_WAIT)
                _, ts, note, shot = s.run(job, before_send)
            else:
                raise
        sendq.submitted(job['id'], ts, note, shot)
        log('sender: job', job['id'], 'send clicked; verifying')
    except Abort as e:
        log('sender: job', job['id'], 'stopped:', e.code, e.note)
        sendq.fail(job['id'], e.code, e.note)
    except Exception as e:
        if phase.get('enter'):
            sendq.mark_uncertain(job['id'], f'点「发送」前后出错：{e}；不确定是否发出，不会重发')
        else:
            sendq.fail(job['id'], 'error', f'出错，点「发送」前就停了，没有发送：{e}')
        log('sender: job', job['id'], 'error', repr(e))
    finally:
        if g:
            g.close()
        if job.get('kind') == 'file' and job.get('file_path'):
            # the staging copy in VAR is not needed any more (WeChat's container has its own copy, or the job ended)
            import upload
            upload.remove_dir(os.path.dirname(job['file_path']))
    # wait for the verdict (or the verify window) before the next job, then cool down
    end = time.time() + sendq.verify_secs(job) + 5
    while time.time() < end:
        r = sendq.get(job['id'])
        if not r or r['status'] != 'sending':
            break
        time.sleep(0.5)
    time.sleep(sendq.COOLDOWN)


def main():
    """Command line, inside the capture container only: python3 wxsend.py --dry-run <chat id> <chat name>
    opens the chat (only one in the sendable list) and checks the title and the input box; never types or sends."""
    import wxgui
    if len(sys.argv) >= 4 and sys.argv[1] == '--dry-run':
        if not sendq.may_send(sys.argv[2]):
            print('ABORT not_sendable', sendq.NOT_SENDABLE); return
        g = wxgui.X()
        try:
            s = Sender(g)
            print(s.run({'id': 0, 'chat': sys.argv[2], 'chat_name': sys.argv[3], 'text': ''}, dry=True))
        except Abort as e:
            print('ABORT', e.code, e.note)
        finally:
            g.close()


if __name__ == '__main__':
    main()
