"""A fake cloud WeChat main window for the sender tests: synthetic pixels in the layout wxsend.Layout expects,
reacting to clicks, keys and the clipboard (text, or files offered as text/uri-list) like WeChat would."""
import operator
import wxgui

# ---------------- a fake WeChat main window ----------------
W, H = 1400, 900
TITLEBAR, SIDEBAR, CHATBG, LISTBG, SEARCHBG = (37, 37, 38), (37, 37, 38), (30, 30, 31), (59, 59, 61), (69, 69, 70)
LINE, INPUTLINE, INK = (38, 38, 39), (52, 52, 52), (230, 230, 230)
LIST_R, HEAD_TOP, HEAD_LINE, INPUT_LINE = 345, 40, 98, 740
SEARCH = (90, 54, 285, 86)
M_TITLE, M_SEARCH, M_ROW, M_HEAD = (250, 0, 1), (250, 0, 2), (250, 0, 3), (250, 0, 4)
M_FHEAD, M_FNAME = (250, 0, 5), (250, 0, 6)
FROW = (462, 528)                        # the 功能 row (green disc icon) in the popup
M_GHEAD, M_GNAME, M_GNAME2 = (250, 0, 7), (250, 0, 8), (250, 0, 9)
GROW, GROW2 = (462, 528), (548, 614)       # chat rows (avatar) under a 群聊 / 联系人 heading below the top hit
M_SEND = (251, 251, 251)                 # label of the 发送 button (survives whiten())
BTN = (W - 150, H - 54, W - 50, H - 20)  # the 发送 button, green while the input box has text
POP = 2                                  # window id of the search popup
PW, PH, ROW = 700, 900, (72, 186)


class FakeWeChat:
    """Draws the layout the sender expects and reacts to clicks, keys and the clipboard like WeChat would."""
    def __init__(self, current='小王', titles=None, hits=None, labels=None):
        self.current = current
        self.titles = titles or {}          # chat -> what OCR reads in the title bar
        self.hits = hits or {}              # search text -> chat the top hit opens
        self.labels = labels or {}          # search text -> what the top hit row reads (default: the chat it opens)
        self.popup_open = False
        self.popup_flicker = False          # the result list re-renders between two looks
        self.heading = '联系人'               # section above the top hit
        self.row = ROW
        self.hidden = False
        self.inputs = {}                    # chat -> text in its input box
        self.search = ''
        self.focus = 'input'
        self.clip = None
        self.sent = []
        self.window = 1
        self.covered = False
        self.search_click_works = True
        self.send_works = True              # a click on 发送 sends and clears the box
        self.button_label = '发送'
        self.button_shown = True
        self.send_clicks = 0
        self.func = None                    # chat listed only under 功能 (文件传输助手); first row is then a web suggestion
        self.func_heading = '功能'
        self.func_label = None
        self.func_disc = True
        self.group = None                   # chat listed in a section below the top hit (separator + heading + avatar row)
        self.group_heading = '群聊'
        self.group_label = None
        self.light_popup = False            # draw the search popup in the light theme too
        self.web_rows = 0                   # extra web-suggestion rows under the top hit (12-13: five of them)
        self.group2 = None                  # a second row in that section: (chat, what it reads)
        self.on_paste = None                # hook: called after a paste
        self.keys = []
        self.misread = {}                   # what a doubled crop reads instead (tesseract on the cloud WeChat)
        self.misread_plain = {}             # what a crop read as it is reads instead
        self.pop_rect = (100, 100, PW, PH)  # where the popup is (root = main window coordinates here)
        self.pop_class = b'wechat\0wechat\0'
        self.paste_failed_once = False
        # how the window is shown: WeChat's scale relative to this drawing, the light theme, where it sits on the screen
        self.k = 1.0
        self.light = False
        self.origin = (0, 0)
        self.reach = (-10000, -10000, 20000, 20000)   # the screen area the pointer can reach (x0, y0, x1, y1)
        self.moves = []
        self.ptr = (0, 0)

    # wxgui.X interface
    def main_window(self): return None if self.hidden else self.window
    def hidden_main(self): return self.hidden
    def restore(self): self.hidden = False; return True
    def popup(self, main): return POP if self.popup_open else None
    def activate(self, win): pass
    def covered_at(self, win, x, y): return self.covered
    def covering(self, win, x, y): return (99, self.rect(self.window), b'xterm\0XTerm\0') if self.covered else None
    def popups(self, main): return [(POP, self.rect(POP), self.pop_class)] if self.popup_open else []
    def rect(self, win):
        k, (ox, oy) = self.k, self.origin
        if win == POP:
            x, y, w, h = self.pop_rect
            return (ox + int(x * k), oy + int(y * k), int(w * k), int(h * k))
        return (ox, oy, int(W * k), int(H * k))
    def to_root(self, win, x, y):
        r = self.rect(win)
        return (r[0] + x, r[1] + y)
    def pump(self, s): pass
    def probe(self, rx, ry):
        x0, y0, x1, y1 = self.reach
        self.ptr = (min(max(rx, x0), x1 - 1), min(max(ry, y0), y1 - 1))
        return self.ptr
    def monitors(self):
        x0, y0, x1, y1 = self.reach
        return getattr(self, 'screens', None) or [(x0, y0, x1 - x0, y1 - y0)]
    def move(self, win, x, y):
        self.moves.append((x, y)); self.origin = (x, y)
    def set_clipboard(self, t): self.clip = t
    def set_clipboard_files(self, paths):      # what the input box then holds: a card for each file
        self.clip = ''.join(f'<file {p}>' for p in paths); self.offered = list(paths)
    def clear_clipboard(self): self.clip = None
    def close(self): pass

    def top_hit(self):
        return self.hits.get(self.search, self.search)

    def click(self, win, x, y):
        rx, ry = self.to_root(win, x, y)
        if self.probe(rx, ry) != (rx, ry):                 # as wxgui.X: never press where the pointer cannot go
            raise wxgui.OffScreen(f'unreachable ({x},{y})')
        x, y = int(x / self.k), int(y / self.k)          # back to this drawing's coordinates
        if win != POP and y < HEAD_TOP and not getattr(self, 'sticky_popup', False):
            self.popup_open = False; self.search = ''
            return
        if win == POP:
            if self.popup_open and self.func and FROW[0] - 8 <= y < FROW[1] + 8:
                self.current = self.func
                self.search = ''; self.focus = 'input'; self.popup_open = False
                return
            if self.popup_open and self.group and GROW[0] - 8 <= y < GROW[1] + 8:
                self.current = self.group
                self.search = ''; self.focus = 'input'; self.popup_open = False
                return
            if self.popup_open and self.group2 and GROW2[0] - 8 <= y < GROW2[1] + 8:
                self.current = self.group2[0]
                self.search = ''; self.focus = 'input'; self.popup_open = False
                return
            if self.popup_open and self.row[0] <= y < self.row[1]:
                self.current = self.top_hit()
                self.search = ''; self.focus = 'input'; self.popup_open = False
            return
        if BTN[0] <= x < BTN[2] and BTN[1] <= y < BTN[3]:
            self.send_clicks += 1
            if self.focus == 'input' and self.inputs.get(self.current) and self.send_works:
                self.sent.append((self.current, self.inputs[self.current]))
                self.inputs[self.current] = ''
            return
        if SEARCH[0] <= x < SEARCH[2] and SEARCH[1] <= y < SEARCH[3]:
            if self.search_click_works:
                self.focus = 'search'
        elif x > LIST_R and y > INPUT_LINE:
            self.focus = 'input'

    def key(self, *names):
        self.keys.append('+'.join(names))
        if names == ('ctrl', 'v') and self.clip is not None:
            if self.focus == 'search':
                self.search = (self.clip if getattr(self, 'selected', False) else self.search + self.clip)
                self.selected = False
                self.popup_open = True
            else:
                old = '' if getattr(self, 'selected', False) else self.inputs.get(self.current, '')
                self.inputs[self.current] = old + self.clip
                self.selected = False
            if self.on_paste:
                self.on_paste(self)
        elif names == ('ctrl', 'a'):
            self.selected = True
        elif names == ('backspace',):
            if self.focus == 'search':
                self.search = ''; self.popup_open = False
            elif getattr(self, 'selected', False) and not getattr(self, 'stuck_input', False):
                self.inputs[self.current] = ''
        elif names == ('return',):
            raise AssertionError('Enter pressed (the sender must never press Enter)')

    def popup_image(self):
        px = bytearray(bytes((0, 0, 0)) * (PW * PH))
        def rect(x0, y0, x1, y1, c):
            row = bytes(c) * (x1 - x0)
            for y in range(y0, y1):
                px[(y * PW + x0) * 3:(y * PW + x1) * 3] = row
        rect(40, 15, 690, PH - 20, CHATBG)
        rect(200, 30, 204, 34, M_HEAD)                          # section heading
        rect(40, self.row[0], 685, self.row[1], (41, 41, 42))   # highlighted first hit
        rect(160, 100, 164, 104, M_ROW)
        rect(170, 100, 300, 130, INK)
        if self.func:
            rect(200, 410, 204, 414, M_FHEAD)
            if self.func_disc:
                rect(72, FROW[0], 140, FROW[1], (7, 193, 96))
                rect(95, FROW[0] + 20, 115, FROW[1] - 20, (240, 240, 240))       # the icon's white glyph
            rect(200, 492, 204, 496, M_FNAME)
        for i in range(self.web_rows):                             # more 搜索网络结果 suggestions: Q icon + text
            y = self.row[1] + 10 + i * 62
            rect(88, y + 20, 108, y + 40, (120, 120, 120))
            rect(160, y + 22, 420, y + 38, INK)
        if self.group:
            rect(72, 70, 680, 72, LINE)                            # separator under the top heading
            rect(200, 410, 204, 414, M_GHEAD)
            rect(72, 436, 680, 438, LINE)                          # separator under 群聊
            rect(72, GROW[0], 140, GROW[1], (200, 150, 120))       # avatar
            rect(200, 492, 204, 496, M_GNAME)
            if self.group2:
                rect(72, GROW2[0], 140, GROW2[1], (120, 150, 200))
                rect(200, 578, 204, 582, M_GNAME2)
        if self.popup_flicker == 'always':                         # never settles: a different picture each look
            self._flicks = getattr(self, '_flicks', 0) + 1
            rect(170, 140, 200, 150, (90 + self._flicks % 2 * 40,) * 3)
        elif self.popup_flicker:
            self.popup_flicker = False
            rect(170, 140, 200, 150, (90, 90, 90))
        return wxgui.Image(PW, PH, bytes(px))

    def image(self, win):
        im = self.popup_image() if win == POP else self.main_image()
        if self.light and win != POP:
            im = lighten(im)
        elif self.light_popup and win == POP:         # the light popup (12-13): panel 250, top hit band 237
            im = lighten(wxgui.Image(im.w, im.h, im.rgb.replace(bytes((41, 41, 42)), bytes((237, 237, 237)))))
        return resample(im, self.k) if self.k != 1 else im

    def main_image(self):
        px = bytearray(bytes(CHATBG) * (W * H))
        def rect(x0, y0, x1, y1, c):
            row = bytes(c) * (x1 - x0)
            for y in range(y0, y1):
                px[(y * W + x0) * 3:(y * W + x1) * 3] = row
        rect(0, 0, W, HEAD_TOP, TITLEBAR)
        rect(0, 0, 75, H, SIDEBAR)
        rect(75, HEAD_TOP, LIST_R, H, LISTBG)
        rect(*SEARCH, SEARCHBG)
        if self.current is not None:                              # no chat open: empty right panel
            rect(LIST_R, HEAD_LINE, W, HEAD_LINE + 2, LINE)
            rect(LIST_R + 20, INPUT_LINE, W - 20, INPUT_LINE + 2, INPUTLINE)
            rect(LIST_R + 30, 60, LIST_R + 34, 64, M_TITLE)      # title text + marker
            rect(LIST_R + 40, 60, LIST_R + 200, 80, INK)
        rect(150, 66, 154, 70, M_SEARCH)                          # search box marker
        if self.search:
            rect(160, 62, 230, 80, INK)
        if self.inputs.get(self.current):
            rect(LIST_R + 40, INPUT_LINE + 30, LIST_R + 300, INPUT_LINE + 60, INK)
        rect(LIST_R + 34, INPUT_LINE + 25, LIST_R + 37, INPUT_LINE + 65, (7, 193, 96))   # the green caret
        if self.current is not None and self.focus == 'input':     # focused box: bottom edge, toolbar icons, 发送
            rect(LIST_R + 20, H - 12, W - 20, H - 10, INPUTLINE)
            rect(LIST_R + 30, H - 48, LIST_R + 60, H - 34, INK)
            if self.button_shown:
                rect(*BTN, (25, 172, 113) if self.inputs.get(self.current) else (41, 41, 42))
                cx, cy = (BTN[0] + BTN[2]) // 2, (BTN[1] + BTN[3]) // 2
                rect(cx - 2, cy - 2, cx + 2, cy + 2, M_SEND)
        return wxgui.Image(W, H, bytes(px))

    # OCR: find which region was cropped by its marker colour
    def ocr(self, img, double=None):
        """double as in wxsend.tesseract. A crop read doubled comes out as self.misread says (12-13: 游 -> 蒋 in a
        search row), one read as it is as self.misread_plain says (12-13: ly -> Iy in the title)."""
        r = self._ocr(img)
        if double or (double is None and 0 < img.h < 72):
            return self.misread.get(r, r)
        return self.misread_plain.get(r, r)

    def _ocr(self, img):
        for i in range(0, len(img.rgb), 3):
            p = tuple(img.rgb[i:i + 3])
            if p == M_TITLE:
                return self.titles.get(self.current, self.current)
            if p == M_HEAD:
                return self.heading
            if p == M_ROW:
                hit = self.top_hit()
                return self.labels.get(self.search, self.titles.get(hit, hit)) + '\n微信号: x'
            if p == M_SEARCH:
                return self.search or '搜索'
            if p == M_FHEAD:
                return self.func_heading
            if p == M_FNAME:
                return self.func_label or self.func
            if p == M_GHEAD:
                return self.group_heading
            if p == M_GNAME:
                return self.group_label or self.group
            if p == M_GNAME2:
                return self.group2[1]
            if p == M_SEND:
                return self.button_label
        return ''


def resample(im, k):
    """The same picture at another scale (nearest pixel), as WeChat draws itself at another DPI."""
    w2, h2 = int(im.w * k), int(im.h * k)
    idx = [3 * min(im.w - 1, int(x / k)) + c for x in range(w2) for c in range(3)]
    pick = operator.itemgetter(*idx)
    out = bytearray()
    for y in range(h2):
        sy = min(im.h - 1, int(y / k))
        out += bytes(pick(im.rgb[sy * im.w * 3:(sy + 1) * im.w * 3]))
    return wxgui.Image(w2, h2, bytes(out))


LIGHT = {CHATBG: (250, 250, 250), TITLEBAR: (237, 237, 237), LISTBG: (232, 232, 232), SEARCHBG: (222, 222, 222),
         LINE: (240, 240, 240), INK: (30, 30, 30)}


def lighten(im):
    """The light theme (as on the cloud WeChat 12-11): panel 250, the input box a gentle gradient with no line."""
    out = bytearray(im.rgb)
    for y in range(im.h):
        for x in range(im.w):
            i = (y * im.w + x) * 3
            p = tuple(im.rgb[i:i + 3])
            if x >= LIST_R and y >= INPUT_LINE and p in (CHATBG, INPUTLINE):
                d = min((y - INPUT_LINE) // 4, (im.h - 1 - y) // 4, 6)   # 250 at the edges, 244 inside, gently
                c = (250 - d,) * 3
            else:
                c = LIGHT.get(p, p)
            out[i:i + 3] = bytes(c)
    return wxgui.Image(im.w, im.h, bytes(out))
