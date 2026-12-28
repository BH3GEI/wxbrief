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
import inspect, os, re, shutil, subprocess, sys, tempfile, time, unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ppocr
import sendq
import wxgui
import xpraleak
from wxgui import XError, OffScreen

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


MEMBER_COUNT = re.compile(r'\s*[(（]\s*[\d\s]+[)）]\s*$')


def title_line(ocr_text):
    """The first non-empty line of the title bar text. A group call banner (e.g. "2 人正在通话 >") can sit right under
    the title and land in the same crop as a second line; it is not part of the name."""
    return next((l.strip() for l in (ocr_text or '').splitlines() if l.strip()), '')


def title_name(ocr_text, group=False):
    """The chat name from the title bar text, normalised. Group titles end in '(member count)', which is dropped
    for groups only: a private chat's remark may itself end in '(2)'."""
    t = unicodedata.normalize('NFKC', title_line(ocr_text))
    if group:
        t = MEMBER_COUNT.sub('', t)
    return norm_name(t)


def title_matches(ocr_text, want, group=False):
    """The title reads exactly the target: as read, or (groups only) without the member count. A group whose name
    itself ends in '(11)' then still matches either way."""
    return title_name(ocr_text) == want or (group and title_name(ocr_text, group=True) == want)


# ---------------- layout, from pixels ----------------
def _dist(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])


def _commonest(pixels):
    counts = {}
    for p in pixels:
        counts[p] = counts.get(p, 0) + 1
    return max(counts, key=counts.get) if counts else None


def _hline(img, y, x0, x1, bg):
    """Row y between x0 and x1 is one colour that is not the background (a separator or a box edge)."""
    xs = range(x0, x1, 7)
    c = img.px((x0 + x1) // 2, y)
    if _dist(c, bg) <= 10:
        return False
    return sum(1 for x in xs if _dist(img.px(x, y), c) <= 6) >= 0.9 * len(xs)


SIDEBAR_REF = 123      # width of WeChat's left sidebar at 2x (Xft.dpi 192), the scale every Layout distance is given at


class Layout:
    """Regions of WeChat's main window (device pixels), found on a screenshot. Raises Abort when it does not
    look like the main chat view."""
    def __init__(self, img):
        W, H = img.w, img.h
        if W < 400 or H < 300:
            raise Abort('window_small', f'微信窗口太小（{W}x{H}）')
        chat_bg = img.px(W - 12, H - 12)           # bottom-right corner: input box background
        # The dark theme draws the input box in (almost) the chat panel's colour, under a separator line. The light
        # theme draws it as a vertical gradient (250 -> 244 -> 250) with no line, so the corner is not the panel's
        # colour there: the panel is then the commonest colour down the right edge, and the box is found from the
        # bottom up (below). The dark theme keeps exactly its old reading.
        self.light = False
        # (sampled high up: a long paste can grow the light gradient box over the lower part of the right edge)
        panel = _commonest(img.px(W - 12, yy) for yy in range(H // 12, H // 4, 2))
        if panel and sum(panel) > 3 * 128:          # a light panel: the light theme
            self.light = True
            input_bg, chat_bg = chat_bg, panel
        # chat panel: from the right, along the header row, until the colour changes for good
        y = 0
        for yy in range(2, 200):                   # first row with the chat background = top of the header
            if _dist(img.px(W - 12, yy), chat_bg) <= 6:
                y = yy; break
        if not y:
            raise Abort('layout', '没找到聊天区（不是聊天界面？）')
        self.header_top = y
        # from the right edge leftwards along a row until the colour changes for good. At 2x scale the row 70 px
        # below the header's top is still in the header; at a smaller scale it is in the messages and a bubble or an
        # avatar can stop the scan early. Anything in the way only stops it further right, so several rows are
        # scanned and the leftmost stop is the edge of the chat list.
        stops = []
        for row in [self.header_top + 70] + list(range(self.header_top + 10, H - 20, 37)):
            x = W - 12
            while x > 100 and _dist(img.px(x, row), chat_bg) <= 6:
                x -= 1
            if x > 100:
                stops.append(x)
        self.list_right = (min(stops) if stops else 100) + 1
        if not (150 <= self.list_right <= W - 200):
            raise Abort('layout', f'没找到会话列表和聊天区的分界（x={self.list_right}）')
        # left sidebar: along a row just below the title strip (above the search box)
        row2 = self.header_top + 6
        list_bg = img.px(self.list_right - 4, row2)
        x = self.list_right - 4
        while x > 2 and _dist(img.px(x, row2), list_bg) <= 6:
            x -= 1
        self.sidebar_right = x + 1
        if not (20 <= self.sidebar_right <= self.list_right - 100):
            raise Abort('layout', '没找到左侧栏')
        # WeChat's scale: the left sidebar has a fixed width in WeChat's own units (123 px at 2x). Every distance
        # below is a 2x measurement multiplied by it, so the same reading holds at 1x, 1.25x, 2x...
        self.scale = min(1.6, max(0.4, self.sidebar_right / SIDEBAR_REF))
        S = self.S
        # search box: below the title strip in the list column, a band of a different colour
        sx = self.sidebar_right + S(60)
        yy = self.header_top
        while yy < self.header_top + S(150) and _dist(img.px(sx, yy), list_bg) <= 6:
            yy += 1
        top = yy
        while yy < top + S(120) and _dist(img.px(sx, yy), list_bg) > 6:
            yy += 1
        if not (S(20) <= yy - top <= S(100)):
            raise Abort('layout', '没找到搜索框')
        self.search = (self.sidebar_right + S(20), top, self.list_right - S(20), yy)
        self.chat_bg = chat_bg
        self.W, self.H = W, H
        # the chat itself (absent when no chat is open): title bar line and the input box's top edge
        x0, x1 = self.list_right + S(40), W - S(40)
        self.header_bottom = next((yy for yy in range(self.header_top + S(20), H // 3) if _hline(img, yy, x0, x1, chat_bg)), 0)
        # input box top edge: the first full-width line in the lower half (a focused box also has a bottom edge;
        # message bubbles never span the panel)
        sep = 0
        if not self.light:
            # from just under the title bar, not from half way down: a long paste grows the box upwards, and in a
            # short window (1554x662) its top edge is then above the middle. A box must be at least 60 px tall
            # (the line found otherwise is its bottom edge).
            start = (self.header_bottom + S(20)) if self.header_bottom else H // 2
            for yy in range(start, H - 4):
                if _hline(img, yy, x0, x1, chat_bg):
                    top = yy
                    while _hline(img, top + 1, x0, x1, chat_bg):
                        top += 1
                    if H - top >= S(60):
                        sep = top
                        break
        else:
            # light theme: the box is the gradient at the bottom; its top is the first row (going up the right edge
            # from the bottom) that is exactly the panel's colour again. Messages keep a gap above the box.
            # As in the dark theme, the floor is just under the title bar, not a third of the window: a long paste
            # (job 678: 462 characters on 13 lines, 1920x1020) grows the box to ~690 px, its top at y=323 < H/3.
            floor = (self.header_bottom + S(40)) if self.header_bottom else H // 3
            yy = H - S(30)
            while yy > floor and _dist(img.px(W - 12, yy), chat_bg) > 0:
                yy -= 1
            if floor < yy < H - S(60):
                sep = yy
        if self.light:
            self.chat_bg = input_bg                 # has_ink looks inside the box: compare with the box's own colour
        self.chat_open = bool(self.header_top + S(40) <= self.header_bottom <= self.header_top + S(200) and sep)
        self.input_top = sep + 3 if sep else 0

    def S(self, v):
        """A distance measured at 2x, at this window's scale."""
        return int(round(v * self.scale))

    def need_chat(self):
        if not self.chat_open:
            raise Abort('no_chat', '微信里没有打开聊天（没找到标题栏或输入框）')

    @property
    def title_box(self):
        self.need_chat()
        S = self.S
        return (self.list_right + S(12), self.header_top + S(4), self.W - S(270), self.header_bottom - S(2))

    @property
    def search_text_box(self):
        x0, y0, x1, y1 = self.search
        S = self.S
        return (x0 + S(46), y0 + S(2), x1 - S(70), y1 - S(2))

    @property
    def search_click(self):
        x0, y0, x1, y1 = self.search
        return ((x0 + x1) // 2 - self.S(40), (y0 + y1) // 2)

    @property
    def input_box(self):
        self.need_chat()
        # text area only: the bottom ~38% holds the toolbar (emoji, files...) and the 发送 button once it has focus
        S = self.S
        return (self.list_right + S(24), self.input_top + S(4), self.W - S(170), self.input_top + int((self.H - self.input_top) * 0.6))

    @property
    def input_click(self):
        x0, y0, x1, y1 = self.input_box
        return ((x0 + x1) // 2, min(y0 + self.S(60), (y0 + y1) // 2))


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
    It is grey while the box is empty. Only the toolbar strip below the text area is searched (the caret is green
    too, and lives in the text area); the green area must be one solid button-sized rectangle."""
    lay.need_chat()
    ty = lay.input_box[3]
    xs, ys = [], []
    for y in range(ty, lay.H - 2, 2):
        for x in range(max(lay.list_right, lay.W - lay.S(480)), lay.W - 2, 2):
            if _green(img.px(x, y)):
                xs.append(x); ys.append(y)
    if not xs:
        return None
    x0, x1, y0, y1 = min(xs), max(xs) + 1, min(ys), max(ys) + 1
    w, h = x1 - x0, y1 - y0
    S = lay.S
    if not (S(40) <= w <= S(300) and S(24) <= h <= S(110) and x1 >= lay.W - S(200)):
        return None
    if len(xs) < 0.7 * ((w + 1) // 2) * ((h + 1) // 2):       # mostly filled (rounded corners, white text)
        return None
    return (x0, y0, x1, y1), ((x0 + x1) // 2, (y0 + y1) // 2)


def whiten(img):
    """White text on a coloured button -> grey levels by the darkest channel (white stays 255, green drops to ~25),
    so the OCR (which looks at the brightest channel) sees high contrast."""
    out = bytearray(len(img.rgb))
    for i in range(0, len(img.rgb), 3):
        m = min(img.rgb[i], img.rgb[i + 1], img.rgb[i + 2])
        out[i] = out[i + 1] = out[i + 2] = m
    return wxgui.Image(img.w, img.h, bytes(out))


# The search popup's pixel sizes below were measured on a popup 700 px wide (WeChat at about 2x scale). The cloud
# WeChat takes its scale from whichever client (re)started it: after a restart from a 1.25x client the popup is
# 460 px wide, rows about 70 px tall, and the heading text sits where x 60 used to be panel background. Every size
# is therefore scaled by the popup's own width.
POPUP_REF_W = 700


def popup_scale(img):
    return min(1.6, max(0.5, img.w / POPUP_REF_W))


def _sc(k, v):
    return int(round(v * k))


def popup_row(img):
    """The highlighted first result in WeChat's search popup: a band of a lighter background on the panel.
    Returns {'box', 'text', 'click'} in popup coordinates, or None."""
    k = popup_scale(img)
    S = lambda v: _sc(k, v)
    x = S(60)
    if img.w < S(300) or img.h < S(200):
        return None
    bg = img.px(x, S(20))
    y = S(20)
    while y < img.h and _dist(img.px(x, y), bg) <= 8:
        y += 1
    y0 = y
    band = img.px(x, y0) if y0 < img.h else bg
    while y < img.h and _dist(img.px(x, y), band) <= 4:
        y += 1
    y1 = y
    # the floor is well under a web-suggestion row (about 60 px, 62 px in a 736-wide popup on 12-13 for 服务器采购,
    # which an S(60) floor of 63 px refused) and far over the 1-3 px section separators
    if not (S(40) <= y1 - y0 <= S(260)) or _dist(band, bg) < 10:
        return None
    xr = img.w - 1
    while xr > x and _dist(img.px(xr, y0 + 4), band) > 4:
        xr -= 1
    if xr - x < S(300):
        return None
    cy = (y0 + y1) // 2
    # the name: centred on a one-line row, or the upper line when a second line (昵称/微信号/包含) follows.
    # Tight one-line crops read far better than the whole row (the avatar and the ⓘ icon confuse OCR).
    lines = [(S(150), cy - S(30), xr - S(110), cy + S(30)), (S(150), max(y0, cy - S(54)), xr - S(110), cy - 2)]
    return {'box': (x, y0, xr, y1), 'lines': lines, 'click': ((x + xr) // 2, cy),
            'head': (x, max(S(17), y0 - S(56)), xr - S(90), y0), 'height': y1 - y0, 'scale': k}


def section_lines(img):
    """y of the section separators in the search popup (the 1-3 px line under each heading such as 搜索网络结果,
    群聊, 联系人). It starts right of the highlight band's left edge, so x 60 is still the panel background there."""
    k = popup_scale(img)
    S = lambda v: _sc(k, v)
    if img.w < S(300) or img.h < S(200):
        return []
    bg = img.px(S(60), S(20))
    out, run = [], None
    for y in range(S(20), img.h - 1):
        if _dist(img.px(S(60), y), bg) <= 8 and _hline(img, y, S(80), img.w - S(80), bg):
            run = [run[0], y] if run else [y, y]
        elif run:
            if run[1] - run[0] < 3:
                out.append(run[1])
            run = None
    return out


def section_rows(img):
    """Chat rows (avatar at the left) of every section below a separator, with that section's heading crop.
    Returns [{'head', 'rows': [{'box', 'lines', 'click', 'height'}]}], in popup coordinates."""
    lines = section_lines(img)
    k = popup_scale(img)
    S = lambda v: _sc(k, v)
    bg = img.px(S(60), S(20))
    xr = img.w - S(50)
    out = []
    for i, ys in enumerate(lines):
        end = lines[i + 1] - 2 if i + 1 < len(lines) else img.h - 4
        runs, run = [], None
        for y in range(ys + 3, end):
            if any(_dist(img.px(S(x), y), bg) > 10 for x in (78, 90, 106, 122, 134)):
                run = [run[0], y] if run else [y, y]
            elif run:
                runs.append(run); run = None
        if run:
            runs.append(run)
        rows = []
        for y0, y1 in runs:
            cy = (y0 + y1) // 2
            if not (S(ROW_MIN * 2 // 3) <= y1 - y0 + 1 <= S(130)):  # the avatar (about 66 px); heading text ~20 px
                continue
            if _dist(img.px(S(60), cy), bg) > 8:                  # a highlighted band (the top hit), not an avatar
                continue
            rows.append({'box': (S(60), max(ys + 2, y0 - 8), xr, min(end, y1 + 8)),
                         'lines': [(S(150), cy - S(30), xr - S(110), cy + S(30)),
                                   (S(150), max(y0, cy - S(54)), xr - S(110), cy - 2)],
                         'click': ((S(60) + xr) // 2, cy), 'height': y1 - y0 + 1, 'scale': k})
        out.append({'head': (S(60), max(S(17), ys - S(56)), xr - S(90), ys), 'rows': rows})
    return out


def function_rows(img):
    """Rows of the search popup's 功能 section: a solid green disc icon at the left (文件传输助手 has one; web
    suggestions and chat-history rows do not). Returns a list of {'box', 'name', 'head', 'click', 'height'}."""
    k = popup_scale(img)
    S = lambda v: _sc(k, v)
    if img.w < S(300) or img.h < S(200):
        return []
    rows, run = [], None
    for y in range(img.h):
        xs = [x for x in range(S(60), S(150)) if _green(img.px(x, y))]
        # a disc row: green starts near the left edge and spans the icon (its white glyph leaves gaps inside);
        # matched green text starts further right
        if len(xs) >= S(12) and xs[0] < S(110) and xs[-1] - xs[0] >= S(30):
            run = [run[0], y] if run else [y, y]
        elif run:
            rows.append(run); run = None
    out = []
    for y0, y1 in rows:
        if not (S(40) <= y1 - y0 + 1 <= S(110)):
            continue
        cy = (y0 + y1) // 2
        # the disc's left and right edges over all its rows (its white glyph can fill the middle row)
        xl, xr = img.w, 0
        for y in range(y0, y1 + 1):
            xs = [x for x in range(S(40), S(200)) if _green(img.px(x, y))]
            if xs:
                xl = min(xl, xs[0])
                run_end = xs[0]
                for x in xs[1:]:                              # the disc only: stop at the first wide gap
                    if x - run_end > S(12):
                        break
                    run_end = x
                xr = max(xr, run_end)
        if not (S(40) <= xr - xl <= S(110)):
            continue
        out.append({'box': (S(40), y0 - 8, img.w - S(60), y1 + 8),
                    'name': (xr + S(12), cy - S(30), img.w - S(110), cy + S(30)),
                    'head': (S(60), max(0, y0 - S(80)), img.w - S(90), y0 - S(12)),   # clear of the panel's edge
                    'click': ((xr + img.w - S(60)) // 2, cy), 'height': y1 - y0 + 1, 'scale': k})
    return out


# The one chat that WeChat's search only lists under 功能 (its first row is then a web suggestion). It is opened
# from that section only when it is exactly the target, the heading reads 功能 and the name reads exactly.
# The search popup draws a scrollbar in its rightmost strip as soon as more results load below the first row (12-27:
# searching 文件传输助手, a popular term, added the 搜索网络结果 section 1-3 s after the popup appeared). That strip
# is not part of the row, so it is left out when two looks of a row are compared.
SCROLLBAR = 30      # px at 2x scale


def row_pixels(img, row):
    """The pixels of a result row, without the popup's right-edge scrollbar strip (see SCROLLBAR)."""
    k = row.get('scale') or popup_scale(img)
    x0, y0, x1, y1 = row['box']
    return img.crop(x0, y0, max(x0 + 1, x1 - _sc(k, SCROLLBAR)), y1).rgb


FUNCTION_CHATS = {'文件传输助手'}


# Sections of the search popup whose rows open a chat. Anything else (搜索网络结果 suggestions, 功能,
# 聊天记录...) is refused: its rows open a web search or a message list, not the chat. When the top hit is not such
# a row (a name that is also a popular search term gets 搜索网络结果 first), the exact name is looked for in these
# sections further down (section_rows).
CHAT_SECTIONS = {'联系人', '群聊', '最常使用'}
ROW_MIN = 90        # chat rows carry an avatar and are tall; web-search suggestion rows are about 60 px


def first_line(text):
    return next((l.strip() for l in (text or '').splitlines() if l.strip()), '')


# ---------------- OCR ----------------
OCR_MIN_H = 72         # crops lower than this are doubled before OCR: at 1.25x the title bar crop is 53 px and
                       # reads 程思哲 as 程怡唐 unless doubled; at 2x it is about 88 px


def _double(g, w, h):
    """Grey levels w x h -> 2w x 2h, linear between neighbours."""
    out = bytearray(4 * w * h)
    W = 2 * w
    for y in range(h):
        r = g[y * w:(y + 1) * w]
        r2 = g[min(y + 1, h - 1) * w:min(y + 1, h - 1) * w + w]
        for x in range(w):
            a, b = r[x], r[min(x + 1, w - 1)]
            c, d = r2[x], r2[min(x + 1, w - 1)]
            o = 2 * y * W + 2 * x
            out[o] = a
            out[o + 1] = (a + b) // 2
            out[o + W] = (a + c) // 2
            out[o + W + 1] = (a + b + c + d) // 4
    return out


def tesseract(img, psm=None, double=None):
    """OCR with tesseract (chi_sim+eng): one line, or a block (psm 6) when the crop is tall. Dark backgrounds are
    inverted first. double: None = double crops lower than OCR_MIN_H, True = always, False = never."""
    psm = psm or ('6' if img.h > 100 else '7')
    g = bytearray(img.w * img.h)
    total = 0
    for i in range(img.w * img.h):
        v = max(img.rgb[3 * i], img.rgb[3 * i + 1], img.rgb[3 * i + 2])   # green (matched) text stays bright
        g[i] = v; total += v
    if img.w * img.h and total / (img.w * img.h) < 128:
        g = bytearray(255 - v for v in g)
    w, h = img.w, img.h
    if double or (double is None and 0 < h < OCR_MIN_H):
        # a WeChat started at a small scale (1.25x instead of 2x) draws text tesseract misreads (功能 -> 动能);
        # the same crop doubled reads like the 2x one
        g, w, h = _double(g, w, h), 2 * w, 2 * h
    with tempfile.NamedTemporaryFile(suffix='.pgm', delete=False) as f:
        f.write(b'P5 %d %d 255\n' % (w, h) + bytes(g))
        path = f.name
    try:
        r = subprocess.run(['tesseract', path, 'stdout', '-l', TESS_LANG, '--psm', str(psm)],
                           capture_output=True, timeout=30)
        return r.stdout.decode('utf-8', 'replace').strip()
    finally:
        os.remove(path)


_OCR_NOTE = {'t': 0}


def ocr_auto(img, psm=None, double=None, log=print):
    """The OCR wxsend uses: PP-OCRv5 (ppocr.py) when its engine is unpacked, else tesseract. An explicit `double`
    asks for a tesseract reading (doubled or not), the extra readings Sender._reads compares as well.
    12-13: on 42 real crops (search rows, headings, titles, light theme, plus the same inverted and at 0.65x) PP-OCR
    read every name right where tesseract misread 游->蒋, ly->Iy and dropped green (matched) characters."""
    if double is None and ppocr.ready():
        try:
            return '\n'.join(t for t, _ in ppocr.engine(log).read(img.rgb, img.w, img.h))
        except Exception as e:
            if time.time() - _OCR_NOTE['t'] > 600:          # one line per 10 minutes, not one per crop
                _OCR_NOTE['t'] = time.time()
                log('sender: PP-OCR failed, using tesseract:', repr(e))
    return tesseract(img, psm, double)


# ---------------- windows over the main one at the 发送 click ----------------
# WeChat opens small windows of its own next to the input box while text is in it: typing or pasting a word such as
# a common word such as "哈哈" shows a sticker suggestion strip (按"向下"键选择表情, 704x328 on the cloud WeChat, just above the input
# box, keyboard focus stays in the box). A click on 发送 with it open sends the text as typed (tested on 文件传输助手).
# Such a window is let through only when it is small, sits in the lower half of the main window and is clear of the
# button; anything else (search results, a dialog, a big panel) still stops the send.
POP_MAX_W, POP_MAX_H = 0.45, 0.40      # of the main window
SEARCH_LOOKS = 8     # looks at the search popup, 0.6 s apart, until the first row holds still
PASTE_LOOKS = 4                         # looks at the window after a paste before giving up on the 发送 button
POP_BTN_MARGIN = 12                     # px around the button's centre that must be free
POP_LEFT_SLACK = 48                     # px a popup near the input box may start left of the chat panel (see harmless_popup)


def harmless_popup(main, pop, btn, chat=None):
    """main, pop: (root x, root y, w, h); btn: the 发送 button's centre in root coordinates. True for a small window
    near the input box that does not reach the button. chat: (left, top, input top) of the chat panel in root
    coordinates, i.e. the list's right edge, the header's bottom and the input box's top. Near the input box means in
    the lower half of the main window, or (a short window) inside the chat panel under the header and reaching down
    into the input box: on 12-13 (job 647, main 1920x1020) the sticker strip 704x328 sat at y 460-788, its top above the
    middle, its bottom over the input box top (746), its left edge 8 px left of the list's edge (564; its shadow), so
    the left edge may be up to POP_LEFT_SLACK px left of the list's edge (the search popup starts some 450 px left)."""
    mx, my, mw, mh = main
    px, py, pw, ph = pop
    bx, by = btn
    m = POP_BTN_MARGIN
    if pw > mw * POP_MAX_W or ph > mh * POP_MAX_H:
        return False
    if py < my + mh // 2:
        if not chat:
            return False
        left, top, input_top = chat
        if px < left - POP_LEFT_SLACK or py < top or py + ph <= input_top:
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
    def __init__(self, gui, ocr=ocr_auto, sleep=None, log=print, shots=None, may_send=None, stage=None):
        self.g, self.ocr, self.log = gui, ocr, log
        self.stage = stage or stage_file
        self.may_send = may_send or sendq.may_send
        self.sleep = sleep or (lambda s: gui.pump(s))
        self.shots = shots or sendq.SHOTS
        self.group = False                      # the job's chat is a group (@chatroom): its title carries '(n)'
        try:                                    # the OCR can read a crop doubled or not on request (see _reads)
            self._can_plain = 'double' in inspect.signature(ocr).parameters
        except (TypeError, ValueError):
            self._can_plain = False

    def _win(self):
        w = self.g.main_window()
        if not w and self.g.hidden_main():
            if not self._show_main():
                # closed to the tray: show it the way a tray click does
                self.log('sender: WeChat main window hidden, restoring it from the tray')
                self.g.restore()
            for i in range(30):
                self.sleep(0.2)
                w = self.g.main_window()
                if w:
                    self.sleep(0.8)         # let it paint
                    w = self.g.main_window()
                    if w:                   # still there (job 1816: it went away again, and reading it failed)
                        break
                if i % 5 == 4:              # WeChat shows it now, but with no xpra client its frame stays unmapped
                    self._show_main()
        if not w:
            raise Abort('no_window', '没找到微信主窗口（未登录或窗口被最小化/关闭）')
        self._reach(w)
        return w

    def _show_main(self):
        show = getattr(self.g, 'show_main', None)
        w = show() if show else None
        if w:
            self.log('sender: mapped the xpra frame of the main window', w, '(no xpra client attached)')
        return w

    def _reach(self, win):
        """The whole window inside one screen, where the pointer can reach every point of it: a client can leave it
        partly outside (moved, a monitor removed). Moved into the screen it overlaps most if needed; Abort when it
        does not fit in any (12-11: a window half left of the monitor at x=816 got clicks clamped onto the chat list)."""
        g = self.g
        x, y, w, h = g.rect(win)
        mons = g.monitors()
        def inside(m):
            return m[0] <= x and m[1] <= y and x + w <= m[0] + m[2] and y + h <= m[1] + m[3]
        if not mons or any(inside(m) for m in mons):
            # (no screen list: the pointer check in every click still refuses a point it cannot reach)
            return
        def overlap(m):
            return max(0, min(x + w, m[0] + m[2]) - max(x, m[0])) * max(0, min(y + h, m[1] + m[3]) - max(y, m[1]))
        fits = [m for m in mons if w <= m[2] and h <= m[3]]
        if not fits:
            raise Abort('offscreen', f'微信窗口（{w}x{h}）比每块屏幕都大，有一部分点不到，没有操作')
        m = max(fits, key=overlap)
        nx, ny = min(max(x, m[0]), m[0] + m[2] - w), min(max(y, m[1]), m[1] + m[3] - h)
        self.log(f'sender: window partly off the screen at ({x},{y}) {w}x{h}, moving it to ({nx},{ny})')
        g.move(win, nx, ny)
        for _ in range(10):
            self.sleep(0.3)
            x, y, w, h = g.rect(win)
            if inside(m):
                return
        raise Abort('offscreen', f'微信窗口有一部分在屏幕外，挪到 ({nx},{ny}) 没有成功（现在在 ({x},{y})），没有操作')

    def _look(self, win):
        img = self.g.image(win)
        return img, Layout(img)

    def _click(self, win, xy):
        if self.g.covered_at(win, *xy):
            raise Abort('covered', '微信窗口被别的窗口挡住了')
        self.g.click(win, *xy)

    def _title_ok(self, img, lay, want):
        got = None
        for r in self._reads(img.crop(*lay.title_box), first=lambda t: t):
            if title_matches(r, want, self.group):
                return True, r
            got = r if got is None else got
        return False, got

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

    def _wait_popup(self, win, secs=5.0):
        end = time.time() + secs
        while True:
            p = self.g.popup(win)
            if p or time.time() > end:
                return p
            # no xpra client attached: the popup exists but its frame is not mapped (see wxgui.show_unmapped)
            shown = getattr(self.g, 'show_unmapped', None) and self.g.show_unmapped(win)
            if shown:
                self.log('sender: mapped the xpra frame of', shown, '(no xpra client attached)')
            self.sleep(0.1)

    def _unmanaged(self, win):
        """Popups WeChat holds open that never got a frame from xpra (see wxgui.unmanaged_popups)."""
        find = getattr(self.g, 'unmanaged_popups', None)
        return find(win) if find else []

    def _function_row(self, pimg, want):
        """文件传输助手 under the 功能 heading: the first green-disc row whose heading reads 功能 and whose name reads
        exactly the target. None otherwise."""
        for r in function_rows(pimg):
            if self._heading(pimg.crop(*r['head']), {'功能'}) == '功能' and \
                    any(norm_name(x) == want for x in self._reads(pimg.crop(*r['name']))):
                return r
            return None                 # only the first such row is considered
        return None

    def _reads(self, crop, first=first_line):
        """What a name crop reads: as usual (doubled when lower than OCR_MIN_H), then also the other way. Doubling
        helps a 1.25x WeChat (程怡唐 -> 程思哲), but on 12-13 the 64 px search row 游戏开发交流群（ly dkh） read 蒋戏开发…
        doubled and right as it was, while its 88 px title read (Iy dkh) as it was and right doubled (job 637-640).
        Every reading is only ever compared for an exact match with the target. A generator: a further reading is
        only made when the ones before did not match. With PP-OCR (ocr_auto) the first reading is PP-OCR's and the
        others are tesseract's, as usual and the other way."""
        yield first(self.ocr(crop))
        if self._can_plain and crop.h > 0:
            low = crop.h < OCR_MIN_H
            if self.ocr is not tesseract:
                yield first(self.ocr(crop, double=low))
            yield first(self.ocr(crop, double=not low))

    def _heading(self, crop, allowed):
        """A section heading, normalised: the first reading that is one of `allowed`, else the first reading."""
        got = None
        for r in self._reads(crop, first=lambda t: t):
            n = norm_name(r)
            if n in allowed:
                return n
            got = n if got is None else got
        return got or ''

    def _row_name(self, pimg, row, want):
        """What a chat row reads: a reading that equals the target if one does, else the first one."""
        got = None
        for b in row['lines']:
            for r in self._reads(pimg.crop(*b)):
                if norm_name(r) == want:
                    return r
                got = r if got is None else got
        return got

    def _section_row(self, pimg, want, name):
        """The one row under a 联系人 / 群聊 / 最常使用 heading (below the top hit) whose name reads exactly the
        target. None when there is none; Abort when two rows read the same (OCR drops emoji and punctuation)."""
        found = []
        for sec in section_rows(pimg):
            if not sec['rows'] or self._heading(pimg.crop(*sec['head']), CHAT_SECTIONS) not in CHAT_SECTIONS:
                continue
            for r in sec['rows']:
                if r['height'] >= _sc(r.get('scale', 1), ROW_MIN * 2 // 3) and norm_name(self._row_name(pimg, r, want)) == want:
                    found.append(r)
        if len(found) > 1:
            self._clear_search()
            raise Abort('search_ambiguous', f'搜索结果里有 {len(found)} 个会话都叫「{name}」，无法确定是哪一个，没有打开')
        return found[0] if found else None

    def open_chat(self, win, name):
        """Open the chat named `name` through WeChat's search and check its title. Never presses Enter or Esc here:
        the matching result row is clicked after its text was read, and the title is read after it opened."""
        want = norm_name(name)
        if not want:
            raise Abort('bad_name', '会话名为空或只有表情符号，无法核对标题')
        self.g.activate(win)
        self.sleep(0.4)
        img, lay = self._look(win)
        if self.g.popup(win) or self._unmanaged(win):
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
        if not pop and stray_safe:
            # the name may have gone into the open chat's input box instead of the search box (the click did not give
            # the search box the keyboard focus: 12-27 job 1935 left a [草稿] there): empty that box and click the
            # search box once more before giving up
            img, lay = self._look(win)
            if lay.chat_open and has_ink(img, lay.input_box, lay.chat_bg):
                self.log('sender: pasted name landed in the chat input box; clicking the search box again')
                img, lay = self._empty_input(win, 'current')
                self.g.activate(win)
                self.sleep(0.2)
                self._click(win, lay.search_click)
                self.sleep(0.4)
                self.g.key('ctrl', 'a')
                self.sleep(0.3)
                self.g.key('ctrl', 'v')
                pop = self._wait_popup(win, secs=3.0)
        if not pop:
            # the name did not land in the search box. If it landed in the (empty) input box, it is only our text.
            img, lay = self._look(win)
            if stray_safe and lay.chat_open and has_ink(img, lay.input_box, lay.chat_bg):
                self.g.key('ctrl', 'a'); self.sleep(0.4); self.g.key('backspace'); self.sleep(0.3)
            raise Abort('search_failed', '微信已打开搜索弹窗，但云微信的窗口管理器（xpra）没有显示它，已停止'
                        if self._unmanaged(win) else '粘贴会话名后没有出现搜索结果，已停止')
        pimg = row = None
        prev = None
        # the popup is rebuilt while results load (right after a WeChat restart the first search changed between
        # reading and clicking): take a row only when two looks in a row show the same pixels
        for _ in range(SEARCH_LOOKS):
            self.sleep(0.6)
            p = self.g.popup(win)
            if not p:
                continue
            try:
                im = self.g.image(p)
            except XError:
                continue
            r = popup_row(im)
            if not r:
                continue
            pop, pimg, row = p, im, r
            seen = (p, tuple(r['box']), row_pixels(im, r))
            if seen == prev:
                break
            prev = seen
        if not row:
            self._clear_search()
            raise Abort('search_failed', '搜索结果里没找到高亮的第一项，已停止')
        head = self._heading(pimg.crop(*row['head']), CHAT_SECTIONS)
        if row['height'] < _sc(row.get('scale', 1), ROW_MIN) or head not in CHAT_SECTIONS:
            if want in {norm_name(x) for x in FUNCTION_CHATS}:
                frow = self._function_row(pimg, want)
            else:
                # a name that is also a popular search term (e.g. 蓝色空间号) puts 搜索网络结果 suggestions on top;
                # the chat itself is then listed further down under 群聊 / 联系人
                frow = self._section_row(pimg, want, name)
            if not frow:
                self._clear_search()
                raise Abort('search_mismatch', f'搜索结果第一项不是联系人或群聊（分组「{head}」），'
                                               f'下方的联系人/群聊分组里也没有「{name}」，没有打开')
            row = frow
        else:
            got = self._row_name(pimg, row, want)
            if norm_name(got) != want:
                frow = self._section_row(pimg, want, name)
                if not frow:
                    self._clear_search()
                    raise Abort('search_mismatch', f'搜索结果第一项是「{got}」，不是「{name}」，没有打开')
                row = frow
        # click exactly the row that was read: same popup, same pixels (ignoring the scrollbar strip, which can appear
        # while more results load), nothing on top of it
        try:
            now = self.g.popup(win)
            same = now is not None and now == pop and row_pixels(self.g.image(now), row) == row_pixels(pimg, row)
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
        # a long paste grows the input box upwards (at 1.25x a 600-character text moved its top from 848 to 586 px);
        # while WeChat is still laying it out the 发送 button can be missed. Only look again (nothing is pressed).
        for i in range(PASTE_LOOKS):
            img, lay = self._look(win)
            if has_ink(img, lay.input_box, lay.chat_bg) and send_button(img, lay):
                break
            if i < PASTE_LOOKS - 1:
                self.sleep(0.6)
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
        label = self._heading(whiten(img.crop(bx0 + 2, by0 + 2, bx1 - 2, by1 - 2)), {'发送', '发送s'})
        if label not in ('发送', '发送s'):          # some builds show the shortcut: 发送(S)
            raise Abort('no_send_button', f'按钮上的字是「{label}」而不是「发送」，没有发送（文字留在输入框里）')
        self._check_clear(win, centre, lay)
        return centre, lay

    def dismiss_popups(self, win, refocus=False):
        """Close WeChat's popup windows (search results, a sticker strip, a menu) by one click on the empty middle of
        the main window's title bar: what a person does, the way a leftover search popup is closed in open_chat. No key
        is pressed and nothing inside a popup is clicked; a dialog that needs an answer stays. refocus: click back into
        the input box afterwards (after a paste: the text stays, the caret goes back). True when none is left."""
        before = self.g.popups(win)
        if not before:
            return True
        img, lay = self._look(win)
        spot = (lay.W // 2, max(4, lay.header_top // 2))
        self.log('sender: closing popups', ', '.join(_desc(p) for p in before), 'by a click on the title bar')
        if self.g.covered_at(win, *spot):
            self.log('sender: the title bar is covered, popups left open')
            return False
        self.g.click(win, *spot)
        self.sleep(0.6)
        left = self.g.popups(win)
        if left:
            self.log('sender: still open after the click:', ', '.join(_desc(p) for p in left))
            return False
        if refocus:
            img, lay = self._look(win)
            self._click(win, lay.input_click)
            self.sleep(0.3)
        return True

    def _check_clear(self, win, centre, lay=None):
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
            chat = None
            if lay is not None and lay.chat_open and lay.input_top:
                left, top = self.g.to_root(win, lay.list_right, lay.header_bottom)
                chat = (left, top, self.g.to_root(win, lay.list_right, lay.input_top)[1])
            for p in pops:
                ok = harmless_popup(main, p[1], btn, chat)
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
        self.group = str(job.get('chat') or '').endswith('@chatroom')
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
            try:
                centre, lay = self._before_click(win, want, name)
            except Abort as e:
                # a popup in the way: one click on the empty title bar (as for a leftover search popup), back into
                # the input box, and every check again. A popup that stays (a dialog) still stops the send.
                if e.code != 'popup' or not self.dismiss_popups(win, refocus=True):
                    raise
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
            # the box is found again on each look: a long paste had grown it upwards, and once sent it shrinks back,
            # so the old box would now cover the message just sent (a false "not emptied")
            def left_over(im):
                try:
                    lay2 = Layout(im)
                except Abort:
                    lay2 = lay
                return has_ink(im, lay2.input_box, lay2.chat_bg)
            img = self.g.image(win)
            for _ in range(2):
                if not left_over(img):
                    break
                # a big attachment, or a long text on a slow (1.25x) cloud WeChat, takes a moment to leave the box
                self.sleep(1.5)
                img = self.g.image(win)
            shot = self.save_shot(img, job['id'])
            if left_over(img):
                note = '点「发送」后输入框没有清空，可能没有发出（' + ('文件' if is_file else '文字') + '仍在输入框里）'
        except Exception as e:
            shot = None
            note = f'点「发送」后截图失败：{e}'
        self.g.clear_clipboard()
        return ('submitted', ts, note, shot)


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
    reaper = xpraleak.Reaper(connect, log)
    while not stop():
        try:
            if time.time() - last_sweep > 60:      # copies left in WeChat's container (also those of a previous run)
                last_sweep = time.time()
                sweep_wechat(log=log)
            if not paused() and _wechat_running(log=log):
                reaper.tick()
            _one(log, connect, paused)
        except Exception as e:               # never let the sender thread die (a locked database, a full disk...)
            log('sender: loop error', repr(e))
            time.sleep(5)


_WX = {'t': 0, 'running': None}
find_wechat = wxgui.wechat_pid      # tests replace it
WX_CHECK_SECS = 5


def _wechat_running(now=None, find=None, log=None):
    """Is the cloud WeChat's process there? Looked up every WX_CHECK_SECS and reported to sendq (the API refuses
    new jobs while it is down, and the change is logged once)."""
    now = now or time.time()
    if now - _WX['t'] >= WX_CHECK_SECS or _WX['running'] is None:
        _WX['t'] = now
        was = _WX['running']
        _WX['running'] = bool((find or find_wechat)())
        if log and _WX['running'] != was:           # one line per change, never one per check
            log('sender: cloud WeChat', 'running' if _WX['running'] else 'NOT running (jobs refused until it is back)')
        try:
            sendq.write_wechat_state(_WX['running'], now)
        except OSError:
            pass
    return _WX['running']


def _one(log, connect, paused):
    """One round: heartbeat, then at most one job."""
    try:
        with open(sendq.ALIVE, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass
    if paused():                      # gdb holds WeChat while a new passphrase is captured
        time.sleep(2); return
    running = _wechat_running(log=log)
    if sendq.close_popups_pending():
        close_popups(log, connect, running)
    job = sendq.claim()
    if not job:
        time.sleep(1); return
    log('sender: job', job['id'], 'to', job['chat'])
    if not sendq.may_send(job['chat']):
        # refused before connecting to the display at all
        log('sender: job', job['id'], 'refused: not in the sendable list')
        sendq.fail(job['id'], 'not_sendable', '已拒绝：' + sendq.NOT_SENDABLE + '，没有发送')
        return
    if not running:
        log('sender: job', job['id'], 'stopped: WeChat is not running')
        sendq.fail(job['id'], 'wechat_not_running', '云微信没有在运行，点「发送」前就停了，没有发送；需在懒猫里重新打开云微信')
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
        _, ts, note, shot = s.run(job, before_send)
        sendq.submitted(job['id'], ts, note, shot)
        log('sender: job', job['id'], 'send clicked; verifying')
    except Abort as e:
        log('sender: job', job['id'], 'stopped:', e.code, e.note)
        sendq.fail(job['id'], e.code, e.note)
    except OffScreen as e:
        # the click was refused before pressing: nothing happened there
        log('sender: job', job['id'], 'stopped: offscreen', e)
        if phase.get('enter'):
            sendq.mark_uncertain(job['id'], f'点「发送」时{e}；按理没有发出，但不确定，不会重发')
        else:
            sendq.fail(job['id'], 'offscreen', f'{e}，没有发送')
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


def close_popups(log, connect, running=True):
    """POST /api/wx/close_popups, run by the sender thread between jobs: close WeChat's popup windows the safe way
    (Sender.dismiss_popups: one click on the empty title bar, no key, nothing inside a popup clicked)."""
    if not running:
        sendq.close_popups_done(False, [], [], '云微信没有在运行，没有操作')
        return
    g = None
    try:
        g = connect()
        s = Sender(g, log=log)
        w = g.main_window()
        if not w:
            sendq.close_popups_done(False, [], [], '没找到微信主窗口（未登录或窗口被最小化/关闭），没有操作')
            return
        s._reach(w)
        before = [_desc(p) for p in g.popups(w)]
        ok = s.dismiss_popups(w)
        after = [_desc(p) for p in g.popups(w)]
        note = ('没有开着的弹出窗口' if not before else '已关闭' if ok else
                '点标题栏后仍有弹出窗口没关（可能是需要回答的对话框），需要本人在云微信里处理')
        log('sender: close popups:', note, before, '->', after)
        sendq.close_popups_done(ok, before, after, note)
    except (Abort, OffScreen) as e:
        sendq.close_popups_done(False, [], [], f'没有关闭：{getattr(e, "note", e)}')
    except Exception as e:
        log('sender: close popups error', repr(e))
        sendq.close_popups_done(False, [], [], f'出错：{e}')
    finally:
        if g:
            g.close()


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
