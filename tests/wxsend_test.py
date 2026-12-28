#!/usr/bin/env python3
"""WeChat sending: the queue (429 / 409 / expiry / one job at a time), the on-screen checks of the sender against a
fake WeChat window (synthetic pixels, mocked OCR), the database confirmation (sent / uncertain / late), restart
recovery, and the HTTP side (drafts, allowlist, /api/send_status, approval on the page).

Nothing here touches a real WeChat.   Run from the repo root:  python3 tests/wxsend_test.py
"""
import json, os, shutil, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix='wxbrief-send-')
os.environ['VAR'] = TMP; os.environ['WORK'] = TMP + '/work'; os.environ['WECHAT_DIR'] = TMP + '/none'
sys.path.insert(0, os.path.join(HERE, '..', 'content')); sys.path.insert(0, HERE)
import sendq, wxsend, wxgui  # noqa: E402
wxsend.find_wechat = lambda: 4242     # the sender's tests run as if the cloud WeChat were up

ok = True
def check(name, cond, extra=''):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name + (f'  [{extra}]' if not cond and extra else ''))
    ok = ok and bool(cond)


from wxfake import *  # noqa: E402,F401,F403  (FakeWeChat and its layout constants)


def sender(f):
    # the on-screen checks below are about the window; the sendable list has its own tests further down
    return wxsend.Sender(f, ocr=f.ocr, sleep=lambda s: None, log=lambda *a: None, shots=TMP + '/shots', may_send=lambda c: True)


def run(f, name, text='你好，测试', dry=False, chat=None):
    try:
        return sender(f).run({'id': 1, 'chat': chat, 'chat_name': name, 'text': text}, dry=dry)
    except wxsend.Abort as e:
        return ('abort', e.code, e.note)


try:
    # ---- names
    check('norm: spaces from OCR ignored', wxsend.norm_name('程 思 哲') == wxsend.norm_name('程思哲'))
    check('title: group member count dropped', wxsend.title_name('GAAC Upstream Labs 战 队 讨 论 (13)', group=True) == wxsend.norm_name('GAAC Upstream Labs 战队讨论'))
    check('title: full-width parens too', wxsend.title_name('项目群（8）', group=True) == wxsend.norm_name('项目群'))
    check('title: different names differ', wxsend.title_name('程思哲2') != wxsend.norm_name('程思哲'))
    tm, nn = wxsend.title_matches, wxsend.norm_name
    job27 = '蓝 色 空 间 号 (11)\nG 2 人 正 在 通 话 >'          # job 27: spaced OCR, member count, group call banner
    check('title: job 27 (spaces + (11) + call banner line) matches the group', tm(job27, nn('蓝色空间号'), group=True))
    check('title: same text is not taken for a private chat (no count stripping)', not tm(job27, nn('蓝色空间号')))
    check('title: full-width count with spaces inside', tm('项 目 群 （ 1 2 ）', nn('项目群'), group=True))
    check('title: banner line only, first line is the name', tm('项目群 (5)\n3 人正在通话 >', nn('项目群'), group=True))
    check('title: private remark ending in (2) matches only as written', tm('张三(2)', nn('张三(2)')) and not tm('张三(2)', nn('张三')))
    check('title: group whose name ends in (11) matches with or without the count', tm('读书会(11) (40)', nn('读书会(11)'), group=True)
          and tm('读书会(11)', nn('读书会(11)'), group=True))
    check('title: a different group still differs', not tm('蓝色空间号2群 (11)\n2 人正在通话 >', nn('蓝色空间号'), group=True))

    # ---- layout on the fake window
    lay = wxsend.Layout(FakeWeChat().image(1))
    check('layout found', (lay.list_right, lay.header_top, lay.header_bottom, lay.sidebar_right) == (LIST_R, HEAD_TOP, HEAD_LINE, 75),
          vars(lay))
    check('layout: search box', lay.search[1:4:2] == (SEARCH[1], SEARCH[3]), lay.search)
    check('layout: input top', lay.input_top == INPUT_LINE + 4, lay.input_top)
    f = FakeWeChat(); img = f.image(1)
    check('empty input (caret only) has no ink', not wxsend.has_ink(img, lay.input_box, lay.chat_bg))
    f.inputs['小王'] = 'x'
    check('typed input has ink', wxsend.has_ink(f.image(1), lay.input_box, lay.chat_bg))
    blank = wxgui.Image(W, H, bytes(CHATBG) * (W * H))
    try:
        wxsend.Layout(blank); check('blank window refused', False)
    except wxsend.Abort as e:
        check('blank window refused', e.code == 'layout')
    png = img.crop(0, 0, 40, 30).png()
    check('png writer', png[:8] == b'\x89PNG\r\n\x1a\n' and b'IEND' in png)

    # ---- the light theme: panel 250, input box a gradient with no separator line (as on the cloud WeChat 12-11)
    fl = FakeWeChat()
    dlay = wxsend.Layout(fl.image(1))
    llay = wxsend.Layout(lighten(fl.image(1)))
    check('light theme: recognised as light, dark is not', llay.light and not dlay.light)
    check('light theme: same layout as dark', (llay.list_right, llay.header_top, llay.header_bottom, llay.sidebar_right, llay.chat_open)
          == (dlay.list_right, dlay.header_top, dlay.header_bottom, dlay.sidebar_right, True), (vars(llay), vars(dlay)))
    check('light theme: input box top found from the gradient', abs(llay.input_top - dlay.input_top) <= 4, (llay.input_top, dlay.input_top))
    check('light theme: empty box has no ink', not wxsend.has_ink(lighten(fl.image(1)), llay.input_box, llay.chat_bg))
    fl.inputs['小王'] = 'x'
    check('light theme: typed text is ink', wxsend.has_ink(lighten(fl.image(1)), llay.input_box, llay.chat_bg))

    # ---- a long paste in a short window: the input box's top edge is above the middle of the window
    def raise_box(im, top):
        out = bytearray(im.rgb)
        for y in range(top, INPUT_LINE + 2):
            for x in range(LIST_R, im.w):
                p = CHATBG
                if y == top and LIST_R + 20 <= x < im.w - 20:
                    p = INPUTLINE
                i = (y * im.w + x) * 3
                out[i:i + 3] = bytes(p)
        return wxgui.Image(im.w, im.h, bytes(out))
    hlay = wxsend.Layout(raise_box(FakeWeChat().image(1), 300))
    check('input box above the middle (short window, long paste): top found', hlay.chat_open and hlay.input_top == 303, hlay.input_top)

    # ---- the same in the light theme (job 678, 12-13: 462 characters on 13 lines grew the box to y=323 of 1020,
    # above a third of the window; the chat was taken for "not open" and the paste could not be taken out again)
    def light_box(im, top):
        out = bytearray(im.rgb)
        for y in range(top, im.h):
            for x in range(LIST_R, im.w):
                i = (y * im.w + x) * 3
                if tuple(out[i:i + 3]) == (250, 250, 250):
                    d = min((y - top) // 4, (im.h - 1 - y) // 4, 6)
                    out[i:i + 3] = bytes((250 - d,) * 3)
        return wxgui.Image(im.w, im.h, bytes(out))
    tall = light_box(lighten(FakeWeChat().image(1)), 200)
    tb = bytearray(tall.rgb)                                  # the first pasted line, at the top of the grown box
    for y in range(230, 246):
        for x in range(LIST_R + 60, LIST_R + 400):
            tb[(y * W + x) * 3:(y * W + x) * 3 + 3] = bytes((25, 25, 26))
    tall = wxgui.Image(W, H, bytes(tb))
    tlay = wxsend.Layout(tall)
    check('light theme, tall box (top above a third of the window): chat open, top found',
          tlay.light and tlay.chat_open and 200 <= tlay.input_top <= 210 and 200 < H // 3, (tlay.chat_open, tlay.input_top))
    check('light theme, tall box: the pasted text is ink (it can be taken out)', wxsend.has_ink(tall, tlay.input_box, tlay.chat_bg))
    nb = bytearray(lighten(FakeWeChat().image(1)).rgb)        # the gradient painted over: panel colour down to the bottom
    for y in range(INPUT_LINE, H):
        for x in range(LIST_R, W):
            i = (y * W + x) * 3
            if 240 <= nb[i] < 250 and nb[i] == nb[i + 1] == nb[i + 2]:
                nb[i:i + 3] = bytes((250, 250, 250))
    nobox = wxgui.Image(W, H, bytes(nb))
    check('light theme, no box at all: not taken for an open chat', not wxsend.Layout(nobox).chat_open)

    # ---- a cloud WeChat restarted at a smaller scale (1.25x instead of 2x: popup 460 px wide, not 700)
    def shrink(im, k):
        w2, h2 = int(im.w * k), int(im.h * k)
        out = bytearray()
        for y in range(h2):
            for x in range(w2):
                out += bytes(im.px(min(im.w - 1, int(x / k)), min(im.h - 1, int(y / k))))
        return wxgui.Image(w2, h2, bytes(out))
    k = 460 / 700
    f = FakeWeChat(); f.func = True; f.func_disc = True
    big, small = f.popup_image(), shrink(f.popup_image(), k)
    rb, rs = wxsend.popup_row(big), wxsend.popup_row(small)
    check('small scale: top hit found', rs is not None and abs(rs['height'] - rb['height'] * k) <= 2, (rb, rs))
    check('small scale: row height scaled for the ROW_MIN test', rs and rs['height'] >= wxsend._sc(rs['scale'], wxsend.ROW_MIN), rs)
    fb, fs = wxsend.function_rows(big), wxsend.function_rows(small)
    check('small scale: 功能 disc row found', len(fs) == len(fb) == 1 and abs(fs[0]['click'][1] - fb[0]['click'][1] * k) <= 3,
          (fb, fs))
    check('the 2x popup reads as scale 1', rb['scale'] == 1 and fb[0]['scale'] == 1)
    # ---- the whole send at other scales, in the light theme, and with the window somewhere else on the screen
    for k in (0.7, 1.3):
        for light in (False, True):
            f = FakeWeChat(current='小王'); f.k = k; f.light = light; f.origin = (613, 247)
            lk = wxsend.Layout(f.image(1))
            check(f'scale {k} light={light}: layout scale read from the sidebar', abs(lk.scale - 75 * k / wxsend.SIDEBAR_REF) < 0.02
                  and lk.chat_open and lk.light == light, vars(lk))
            r = run(f, '程思哲', text='缩放测试')
            check(f'scale {k} light={light}, window moved: opened, checked and sent', r[0] == 'submitted'
                  and f.sent == [('程思哲', '缩放测试')], r)
    # no xpra client attached (12-18 jobs 1015-1018): WeChat shows the search popup but xpra leaves its frame unmapped
    class NoClient(FakeWeChat):
        framed = False
        def popup(self, main): return super().popup(main) if self.framed else None
        def popups(self, main): return super().popups(main) if self.framed else []
        def show_unmapped(self, main):
            if self.popup_open and not self.framed:
                self.framed = True
                return [1234]
            return []
    f = NoClient(current='小王')
    r = run(f, '程思哲')
    check('no xpra client: popup frame mapped by us, then sent', r[0] == 'submitted' and f.framed
          and f.sent == [('程思哲', '你好，测试')], r)
    f = NoClient(current='小王'); f.show_unmapped = lambda main: []
    r = run(f, '程思哲')
    check('no xpra client, frame not mappable: search_failed, nothing sent', r[:2] == ('abort', 'search_failed') and f.sent == [], r)
    # xpra out of ids (12-22 jobs 1719-1726): WeChat keeps using a popup that never got a frame until it is closed
    class Ghost(NoClient):
        ghost = [55]
        def show_unmapped(self, main): return []
        def popup(self, main): return None if self.ghost else FakeWeChat.popup(self, main)
        def popups(self, main): return [] if self.ghost else FakeWeChat.popups(self, main)
        def unmanaged_popups(self, main): return self.ghost
        def click(self, win, x, y):
            if win == 1 and y < 40 and self.curable: self.ghost = []
            return super().click(win, x, y)
    f = Ghost(current='小王'); f.curable = True
    r = run(f, '程思哲')
    check('popup left unmanaged by xpra: closed first, then sent', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], r)
    f = Ghost(current='小王'); f.curable = False
    r = run(f, '程思哲')
    check('xpra shows no popup: search_failed names xpra, nothing sent', r[:2] == ('abort', 'search_failed') and 'xpra' in str(r) and f.sent == [], r)
    f = FakeWeChat(current='小王'); f.origin = (900, 300); f.pop_rect = (100, 100, PW, PH)
    r = run(f, '程思哲'); check('window moved on the screen: sent', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], r)
    f.origin = (20, 40)
    r = run(f, '小王', text='再来'); check('window moved again between two jobs: sent', r[0] == 'submitted' and f.sent[-1] == ('小王', '再来'), r)
    # a window partly outside the screen area the pointer can reach (12-11: moved left of the monitor at x=816)
    f = FakeWeChat(current='小王'); f.origin = (300, 200); f.reach = (816, 0, 4656, 2160)
    r = run(f, '程思哲')
    check('window partly out of reach: moved back in, then sent', r[0] == 'submitted' and f.moves == [(816, 200)]
          and f.sent == [('程思哲', '你好，测试')], (r, f.moves))
    # two screens side by side (as the Mac client 12-11: 816..3840 and 3840..7680): moved into the one it overlaps most
    f = FakeWeChat(current='小王'); f.origin = (3500, 100); f.reach = (816, 0, 7680, 4320)
    f.screens = [(816, 0, 3024, 1964), (3840, 0, 3840, 4320)]
    r = run(f, '程思哲')
    check('window across two screens: moved fully into one, then sent', r[0] == 'submitted' and f.moves == [(3840, 100)], (r, f.moves))
    f = FakeWeChat(current='小王'); f.reach = (100, 0, 1000, 2160)       # narrower than the window
    r = run(f, '程思哲')
    check('window wider than the reachable area: refused, nothing clicked', r[:2] == ('abort', 'offscreen') and f.sent == []
          and f.current == '小王' and f.search == '', r)
    f = FakeWeChat(current='小王'); f.reach = (0, 0, W, H)
    try:
        f.click(1, W + 50, 10); check('click outside the reachable area refused', False)
    except wxgui.OffScreen:
        check('click outside the reachable area refused (no button pressed)', f.popup_open is False and f.sent == [])
    f = FakeWeChat(current='小王'); f.k = 0.7; f.popup_flicker = 'always'
    r = run(f, '程思哲'); check('scale 0.7, result list never still: refused', r[:2] == ('abort', 'search_changed') and f.sent == [], r)

    g = bytearray([0, 100, 200, 50])
    check('OCR doubling', list(wxsend._double(g, 2, 2))[:4] == [0, 50, 100, 100])

    # ---- the sender, step by step
    f = FakeWeChat(current='小王')
    r = run(f, '程思哲')
    check('success: submitted', r[0] == 'submitted' and isinstance(r[1], int), r)
    check('success: sent once to the right chat', f.sent == [('程思哲', '你好，测试')], f.sent)
    check('success: clipboard released', f.clip is None)
    check('success: screenshot kept', r[3] and os.path.exists(r[3]))

    f = FakeWeChat(current=None)
    lay0 = wxsend.Layout(f.image(1))
    check('no chat open: layout still finds the search box', not lay0.chat_open and lay0.search[1] == SEARCH[1])
    f.search_click_works = False
    r = run(f, '程思哲')
    check('no chat open + search focus failed: aborted, nothing sent', r[:2] == ('abort', 'search_failed') and f.sent == [], r)
    f = FakeWeChat(current=None)
    r = run(f, '程思哲')
    check('no chat open: opens via search and sends', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], (r, f.sent))
    f = FakeWeChat(current=None, hits={'程思哲': None}, labels={'程思哲': '程思哲'})
    r = run(f, '程思哲')
    check('search opened nothing: aborted (no_chat)', r[:2] == ('abort', 'no_chat') and f.sent == [], r)
    check('no Enter or Esc was pressed while opening chats', all(k not in ('escape',) for k in f.keys))

    f = FakeWeChat(current='程思哲')
    r = run(f, '程思哲')
    check('chat already open: no search, no Enter, 发送 clicked exactly once', r[0] == 'submitted' and 'return' not in f.keys and f.send_clicks == 1, f.keys)
    f = FakeWeChat(current='小王'); run(f, '程思哲')
    check('via search: no Enter, 发送 clicked exactly once', 'return' not in f.keys and f.send_clicks == 1 and f.sent == [('程思哲', '你好，测试')], f.keys)

    f = FakeWeChat(current='小王', hits={'程思哲': '程思哲2'})
    r = run(f, '程思哲')
    check('top search hit is someone else: aborted before opening', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)
    check('top search hit mismatch: search box emptied, nothing sent', f.search == '' and not f.popup_open and f.sent == [])

    f = FakeWeChat(current='小王', hits={'程思哲': '程思哲2'}, labels={'程思哲': '程思哲'})
    r = run(f, '程思哲')
    check('title mismatch after opening: aborted', r[:2] == ('abort', 'title_mismatch'), r)
    check('title mismatch: nothing sent, no text typed', f.sent == [] and not f.inputs.get('程思哲2'), (f.sent, f.inputs))

    f = FakeWeChat(current='小王'); f.heading = '搜索网络结果'
    r = run(f, '程思哲')
    check('top hit is a web-search suggestion: refused, nothing opened', r[:2] == ('abort', 'search_mismatch') and f.current == '小王' and f.search == '', r)
    f = FakeWeChat(current='小王'); f.row = (72, 134)
    r = run(f, '程思哲')
    check('top hit is a short (no avatar) row: refused', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)
    f = FakeWeChat(current='小王', titles={'g@chatroom': '项目群 (5)'}, hits={'项目群': 'g@chatroom'}, labels={'项目群': '项目群'}); f.heading = '群聊'
    r = run(f, '项目群', chat='g@chatroom')
    check('top hit under 群聊: accepted', r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')], r)

    f = FakeWeChat(current='小王'); f.popup_flicker = True
    r = run(f, '程思哲')
    check('result list still loading at the first look: waits until it holds still, then sends',
          r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], r)
    f = FakeWeChat(current='小王'); f.popup_flicker = 'always'
    r = run(f, '程思哲')
    check('result list never holds still: aborted, nothing opened', r[:2] == ('abort', 'search_changed') and f.current == '小王' and f.sent == [], r)
    # 12-27: searching 文件传输助手 (a popular term) grows the popup by the 搜索网络结果 section 1-3 s after it appears,
    # which puts the popup's scrollbar over the right edge of the highlighted row; that must not read as a change
    class ScrollbarAppears(FakeWeChat):
        looks = 0
        def image(self, win):
            im = super().image(win)
            if win == POP:
                self.looks += 1
                if self.looks >= 3:                     # the scrollbar strip shows up after the row was read twice
                    px = bytearray(im.rgb)
                    for y in range(ROW[0], ROW[1]):
                        for x in range(im.w - 40, im.w - 15):
                            px[(y * im.w + x) * 3:(y * im.w + x) * 3 + 3] = bytes((180, 180, 180))
                    im = wxgui.Image(im.w, im.h, bytes(px))
            return im
    f = ScrollbarAppears(current='小王')
    r = run(f, '程思哲')
    check('scrollbar appearing in the row\'s right edge as more results load: still opened and sent',
          r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')] and f.looks >= 3, (r, f.sent, f.looks))

    # 12-27 job 1935: the click on the search box did not take the focus, so the pasted name went into the open chat's
    # input box and no popup appeared; the sender empties that box, clicks the search box once more and goes on
    class FirstSearchClickMissed(FakeWeChat):
        missed = False
        def click(self, win, x, y):
            if win != POP and SEARCH[0] <= x < SEARCH[2] and SEARCH[1] <= y < SEARCH[3] and not self.missed:
                self.missed = True
                return
            return super().click(win, x, y)
    f = FirstSearchClickMissed(current='小王')
    r = run(f, '程思哲')
    check('search box click missed once (name went into the chat input box): retried, sent, no draft left',
          r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')] and f.missed and not f.inputs.get('小王'),
          (r, f.sent, f.inputs))

    f = FakeWeChat(current='小王'); f.hidden = True
    r = run(f, '程思哲')
    check('main window hidden in the tray: restored, then sent', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], r)

    # ---- the main window shown by WeChat inside an xpra frame nobody mapped (12-24 jobs 1816-1835 no_window)
    class NoFrame(FakeWeChat):
        def __init__(self, tray, **k):
            super().__init__(**k); self.hidden = True; self.tray = tray; self.restores = self.maps = 0
        def restore(self): self.restores += 1; self.tray = False; return True      # WeChat shows it; the frame stays unmapped
        def show_main(self):
            if self.tray or not self.hidden: return None
            self.maps += 1; self.hidden = False; return self.window
    f = NoFrame(False, current='小王'); r = run(f, '程思哲')
    check('main window in an unmapped frame: frame mapped, no tray click, sent once', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')]
          and (f.maps, f.restores) == (1, 0), (r, f.maps, f.restores))
    f = NoFrame(True, current='小王'); r = run(f, '程思哲')
    check('hidden in the tray and no xpra client: tray click, then the frame mapped, sent once', r[0] == 'submitted'
          and f.sent == [('程思哲', '你好，测试')] and (f.maps, f.restores) == (1, 1), (r, f.maps, f.restores))
    f = NoFrame(True, current='小王'); f.show_main = lambda: None; r = run(f, '程思哲')
    check('main window that cannot be shown: no_window, nothing sent', r[:2] == ('abort', 'no_window') and not f.sent, r)
    class Flicker(NoFrame):
        looks = 0
        def main_window(self):
            if not self.hidden:
                self.looks += 1
                if self.looks == 2: self.hidden = True      # gone again while it paints
            return super().main_window()
    f = Flicker(False, current='小王'); r = run(f, '程思哲')
    check('main window gone again while painting: mapped again, sent once', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')] and f.maps == 2, (r, f.maps))

    # show_main on a window tree: root 1 > frame 10 > window 11
    class Tree(wxgui.X):
        def __init__(self, frame=0, win=1, state=1, cls=b'wechat\0wechat\0', title='微信'):
            self.root, self.sent = 1, []
            self.m, self.p = {10: frame, 11: win}, {'WM_CLASS': cls, '_NET_WM_NAME': title.encode(), 'WM_STATE': bytes([state, 0, 0, 0])}
        def atom(self, n): return 0
        def tree(self, w): return 0, {1: [10], 10: [11]}.get(w, [])
        def attrs(self, w): return {'map': self.m[w], 'override': 0}
        def prop(self, w, name, typ=0): return self.p[name] if w == 11 else None
        def _send(self, op, data=b'', minor=0): self.sent.append((op, int.from_bytes(data, 'little')))
        def sync(self): pass
    t = Tree()
    check('show_main: maps the frame, never the WeChat window', t.show_main() == 11 and t.sent == [(8, 10)], t.sent)
    check('show_main: leaves alone what WeChat hid, iconified, already visible, other titles and apps',
          all(x.show_main() is None and not x.sent for x in (Tree(win=0), Tree(state=3), Tree(state=0), Tree(frame=2, win=2), Tree(title='图片'), Tree(cls=b'xpra\0'))))

    f = FakeWeChat(current='程思哲'); f.popup_open = True
    check('chat already open but a leftover popup: closed first, then sent', run(f, '程思哲')[0] == 'submitted' and not f.popup_open and f.sent == [('程思哲', '你好，测试')])
    f = FakeWeChat(current='程思哲')
    def pop_up(fw):
        fw.popup_open = True; fw.sticky_popup = True
    f.on_paste = pop_up
    r = run(f, '程思哲')
    check('a big popup appears before 发送: aborted (popup), nothing sent', r[:2] == ('abort', 'popup') and f.sent == [] and f.send_clicks == 0, r)
    check('big popup: our pasted text taken out again, note says so', f.inputs.get('程思哲') == '' and '已从输入框清掉' in r[2]
          and '留在输入框里' not in r[2], (f.inputs, r))
    check('popup note names its size and class', '700x900' in r[2] and 'wechat' in r[2], r)
    f = FakeWeChat(current='小王'); f.popup_open = True
    check('a leftover popup is closed first, then sent', run(f, '程思哲')[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')])
    f = FakeWeChat(current='小王'); f.popup_open = True; f.sticky_popup = True
    check('a popup that will not close: aborted before typing', run(f, '程思哲')[:2] == ('abort', 'covered') and f.sent == [])

    f = FakeWeChat(current='小王'); f.inputs['小王'] = '残留'
    r = run(f, '程思哲')
    check('leftover in the open (other) chat: emptied first, then sent to the target', r[0] == 'submitted'
          and f.inputs['小王'] == '' and f.sent == [('程思哲', '你好，测试')], (r, f.inputs, f.sent))
    f = FakeWeChat(current='小王'); f.inputs['小王'] = '残留'; f.stuck_input = True
    r = run(f, '程思哲')
    check('leftover in the open chat that cannot be emptied: aborted (input_stuck), no search', r[:2] == ('abort', 'input_stuck')
          and f.sent == [] and f.current == '小王' and f.search == '', r)
    f = FakeWeChat(current='小王'); f.search = '上次留下的'
    r = run(f, '程思哲')
    check('leftover search text is replaced, then sent', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], (r, f.search))

    f = FakeWeChat(current='小王'); f.search_click_works = False
    r = run(f, '程思哲')
    check('search focus failed: aborted', r[:2] == ('abort', 'search_failed'), r)
    check('search focus failed: stray name removed from the input box, nothing sent',
          f.sent == [] and not f.inputs.get('小王'), (f.sent, f.inputs))

    f = FakeWeChat(current='小王'); f.inputs['程思哲'] = '旧的残字'
    r = run(f, '程思哲')
    check('leftover in the target chat: emptied, then only the new text sent', r[0] == 'submitted'
          and f.sent == [('程思哲', '你好，测试')], (r, f.sent))
    f = FakeWeChat(current='程思哲'); f.inputs['程思哲'] = '旧的残字'
    r = run(f, '程思哲')
    check('target already open with a leftover: emptied, only the new text sent', r[0] == 'submitted'
          and f.sent == [('程思哲', '你好，测试')], (r, f.sent))
    f = FakeWeChat(current='程思哲'); f.inputs['程思哲'] = '旧的残字'; f.stuck_input = True
    r = run(f, '程思哲')
    check('target leftover that cannot be emptied: aborted (input_stuck), nothing pasted or sent', r[:2] == ('abort', 'input_stuck')
          and f.sent == [] and f.send_clicks == 0 and f.inputs['程思哲'] == '旧的残字' and 'ctrl+v' not in f.keys, (r, f.keys))
    f = FakeWeChat(current='程思哲'); f.inputs['程思哲'] = '旧的残字'; f.covered = True
    r = run(f, '程思哲')
    check('leftover but the window is covered: aborted, box not touched', r[0] == 'abort' and f.inputs['程思哲'] == '旧的残字' and f.sent == [], r)

    f = FakeWeChat(current='小王', titles={'GAAC群@chatroom': 'GAAC Upstream Labs 战 队 讨 论 (13)'},
                   hits={'GAAC Upstream Labs 战队讨论': 'GAAC群@chatroom'}, labels={'GAAC Upstream Labs 战队讨论': 'GAAC Upstream Labs 战队讨论'})
    r = run(f, 'GAAC Upstream Labs 战队讨论', '群消息', chat='GAAC群@chatroom')
    check('group: title with member count and OCR spaces accepted', r[0] == 'submitted' and f.sent == [('GAAC群@chatroom', '群消息')], (r, f.sent))

    f = FakeWeChat(current='小王')
    pastes = []
    def after_paste(fw):
        pastes.append(1)
        if len(pastes) == 2:            # the second paste is the message text: the title reads differently right then
            fw.titles['程思哲'] = '别人'
    f.on_paste = after_paste
    r = run(f, '程思哲')
    check('title changed before Enter: aborted, nothing sent', r[:2] == ('abort', 'title_changed') and f.sent == [], (r, f.sent))

    f = FakeWeChat(); f.window = None
    check('no window: aborted', run(f, '程思哲')[:2] == ('abort', 'no_window'))

    f = FakeWeChat(); f.covered = True
    check('covered window: aborted before any click', run(f, '程思哲')[:2] == ('abort', 'covered') and f.sent == [])

    f = FakeWeChat(current='小王')
    r = run(f, '程思哲', dry=True)
    check('dry run: checked, chat opened, nothing typed or sent',
          r[0] == 'checked' and f.current == '程思哲' and f.sent == [] and not f.inputs.get('程思哲'), (r, f.inputs))

    f = FakeWeChat(current='程思哲'); f.send_works = False
    r = run(f, '程思哲')
    check('发送 click did not clear the input: submitted with a note (worker decides)', r[0] == 'submitted' and r[2] and '没有清空' in r[2], r)

    # ---- 文件传输助手: listed only under 功能, the first row being a 搜索网络结果 suggestion
    def ftu(**kw):
        f = FakeWeChat(current='小王')
        f.func = '文件传输助手'; f.heading = '搜索网络结果'; f.row = (72, 134)
        f.labels = {'文件传输助手': '文件传输助手'}; f.hits = {'文件传输助手': None}
        for k, v in kw.items():
            setattr(f, k, v)
        return f
    f = ftu()
    r = run(f, '文件传输助手')
    check('文件传输助手 via its 功能 row: opened, sent, no Enter', r[0] == 'submitted' and f.sent == [('文件传输助手', '你好，测试')]
          and 'return' not in f.keys, (r, f.sent))
    f = ftu(func_heading='聊天记录')
    r = run(f, '文件传输助手')
    check('green-disc row not under 功能: refused, nothing opened', r[:2] == ('abort', 'search_mismatch') and f.current == '小王' and f.sent == [], r)
    f = ftu(func_label='文件传输助手Pro')
    r = run(f, '文件传输助手')
    check('功能 row with another name: refused', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)
    f = ftu(func_disc=False)
    r = run(f, '文件传输助手')
    check('no green-disc row: refused (the web suggestion is never clicked)', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)
    f = ftu(); f.func = '程思哲'; f.labels = {'程思哲': '程思哲'}; f.hits = {'程思哲': None}
    r = run(f, '程思哲')
    check('the 功能 path is only for 文件传输助手: other names refused', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)

    # ---- a chat whose name is also a popular search term: 搜索网络结果 on top, the chat under 群聊 further down
    def grp(**kw):
        f = FakeWeChat(current='小王', titles={'g@chatroom': '蓝色空间号 (12)'})
        f.heading = '搜索网络结果'; f.row = (72, 134); f.group = 'g@chatroom'
        f.labels = {'蓝色空间号': '蓝色空间号'}; f.hits = {'蓝色空间号': 'web'}; f.group_label = '蓝色空间号'
        for k, v in kw.items():
            setattr(f, k, v)
        return f
    f = grp()
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('web suggestions on top, group under 群聊: opened that row, sent, no Enter',
          r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')] and 'return' not in f.keys, (r, f.sent))
    # 12-13 job 607/608 (服务器采购): the suggestion band was 62 px in a 736-wide popup, under the old S(60) floor
    f = grp(row=(72, 130))
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('a 58 px web-suggestion band on top (wider popup): still read, group under 群聊 opened and sent',
          r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')] and 'return' not in f.keys, (r, f.sent))
    f = ftu(row=(72, 130))
    r = run(f, '文件传输助手')
    check('文件传输助手 under a 58 px web-suggestion band: opened via 功能, sent', r[0] == 'submitted'
          and f.sent == [('文件传输助手', '你好，测试')], (r, f.sent))
    # 12-13 job 637-640 (游戏开发交流群（ly dkh）): the 64 px row crop, doubled, read 蒋戏开发…; as it is, it read right
    G = '游戏开发交流群（ly dkh）'
    def game(**kw):
        f = grp(titles={'g@chatroom': G + ' (5)'}, group_label=G.replace('（', '(').replace('）', ')'), **kw)
        f.labels = {G: G}; f.hits = {G: 'web'}
        f.misread = {G.replace('（', '(').replace('）', ')'): '蒋戏开发交流群 (ly dkh)'}
        return f
    f = game()
    r = run(f, G, chat='g@chatroom')
    check('group row misread when doubled, read right as it is: opened and sent (job 637-640)',
          r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')] and 'return' not in f.keys, (r, f.sent))
    f = game(); f.misread = {k: '蒋戏开发交流群 (ly dkh)' for k in (G.replace('（', '(').replace('）', ')'),)}
    f.group_label = '蒋戏开发交流群 (ly dkh)'
    r = run(f, G, chat='g@chatroom')
    check('a row that reads another name either way is still refused', r[:2] == ('abort', 'search_mismatch')
          and f.current == '小王' and f.sent == [], r)
    f = game(group2=('g2@chatroom', '游戏开发交流群 (ly dkh)'))
    r = run(f, G, chat='g@chatroom')
    check('two rows that read the target (one only undoubled): refused (search_ambiguous)',
          r[:2] == ('abort', 'search_ambiguous') and f.sent == [], r)
    f = game(); f.misread_plain = {G + ' (5)': '游戏开发交流群 (Iy dkh) (5)'}
    r = run(f, G, chat='g@chatroom')
    check('title misread as it is (Iy), read right doubled: sent (job 640 dry run)',
          r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')], r)
    f = game(); f.misread_plain = {G + ' (5)': '游戏开发交流群 (Iy dkh) (5)'}; f.misread[G + ' (5)'] = '游戏开发交流群 (Iy dkh) (5)'
    r = run(f, G, chat='g@chatroom')
    check('title misread both ways: refused (title_mismatch), nothing sent', r[:2] == ('abort', 'title_mismatch') and f.sent == [], r)
    for light in (False, True):
        f = game(row=(72, 134)); f.web_rows = 5; f.light = f.light_popup = light
        r = run(f, G, chat='g@chatroom')
        check(f'six 搜索网络结果 rows above 群聊 (light={light}): the group row further down opened and sent',
              r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')] and 'return' not in f.keys, (r, f.sent))
    no_plain = wxsend.Sender(f, ocr=lambda i: f.ocr(i), sleep=lambda s: None, log=lambda *a: None, may_send=lambda c: True)
    check('an OCR without the double option is called as before', not no_plain._can_plain)
    f = grp(group_label='蓝色空间号2群')
    r = run(f, '蓝色空间号')
    check('群聊 row with another name: refused, web suggestion not clicked', r[:2] == ('abort', 'search_mismatch')
          and f.current == '小王' and f.search == '' and f.sent == [], r)
    f = grp(group_heading='聊天记录')
    r = run(f, '蓝色空间号')
    check('matching row under 聊天记录: refused', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)
    f = grp(group2=('g2@chatroom', '蓝色空间号'))
    r = run(f, '蓝色空间号')
    check('two rows read the same name: refused (search_ambiguous)', r[:2] == ('abort', 'search_ambiguous')
          and f.current == '小王' and f.search == '' and f.sent == [], r)
    f = grp(group2=('g2@chatroom', '蓝色空间号粉丝群'))
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('second row with a longer name: the exact one is opened', r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')], r)
    f = grp(titles={'g@chatroom': '别的群 (3)'})
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('group row opened but title differs: aborted (title_mismatch), nothing sent', r[:2] == ('abort', 'title_mismatch') and f.sent == [], r)
    f = grp(); f.heading = '联系人'; f.row = ROW; f.labels = {'蓝色空间号': '蓝色空间号粉丝'}
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('top contact is someone else, exact group below: the group is opened', r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')], r)
    f = grp(titles={'g@chatroom': '蓝 色 空 间 号 (11)\nG 2 人 正 在 通 话 >'})
    r = run(f, '蓝色空间号', chat='g@chatroom')
    check('group title with a call banner under it (job 27): sent', r[0] == 'submitted' and f.sent == [('g@chatroom', '你好，测试')], r)
    f = grp(titles={'g@chatroom': '蓝色空间号 (11)'})
    r = run(f, '蓝色空间号', chat='wxid_x')
    check('same title for a private chat id: refused (title_mismatch)', r[:2] == ('abort', 'title_mismatch') and f.sent == [], r)
    f = grp(group='文件传输助手', group_label='文件传输助手'); f.labels = {'文件传输助手': '文件传输助手'}; f.hits = {'文件传输助手': 'web'}
    r = run(f, '文件传输助手')
    check('文件传输助手 only via its 功能 row: a 群聊 row of that name is not used', r[:2] == ('abort', 'search_mismatch') and f.current == '小王', r)

    # ---- the 发送 button: the only way a message goes out
    check('Return is not even a known key in wxgui', 'return' not in wxgui.KS and 'escape' not in wxgui.KS)
    f = FakeWeChat(current='程思哲')
    img = f.image(1); lay = wxsend.Layout(img)
    check('empty input: the grey button is not taken for 发送', wxsend.send_button(img, lay) is None)
    f.inputs['程思哲'] = 'x'; f.focus = 'input'
    img = f.image(1); b = wxsend.send_button(img, lay)
    check('with text: the green button is found, centred', b and abs(b[1][0] - (BTN[0] + BTN[2]) // 2) <= 2 and abs(b[1][1] - (BTN[1] + BTN[3]) // 2) <= 2, b)
    check('the caret (green, in the text area) is not taken for the button', b and b[0][1] >= lay.input_box[3])
    f = FakeWeChat(current='程思哲'); f.button_shown = False
    r = run(f, '程思哲')
    check('no 发送 button: aborted, nothing sent, no click', r[:2] == ('abort', 'no_send_button') and f.sent == [] and f.send_clicks == 0, r)
    f = FakeWeChat(current='程思哲'); f.button_label = '发送(S)'
    r = run(f, '程思哲')
    check('button reading 发送(S) (shortcut shown) is accepted', r[0] == 'submitted' and f.send_clicks == 1, r)
    f = FakeWeChat(current='程思哲'); f.button_label = '发送文件'
    r = run(f, '程思哲')
    check('button reading 发送文件 is not 发送: aborted', r[:2] == ('abort', 'no_send_button') and f.send_clicks == 0, r)
    f = FakeWeChat(current='程思哲'); f.button_label = '表情'
    r = run(f, '程思哲')
    check('green button that does not read 发送: aborted, not clicked', r[:2] == ('abort', 'no_send_button') and f.send_clicks == 0 and '表情' in r[2], r)
    f = FakeWeChat(current='程思哲')
    def cover_late(fw): fw.covered = True
    f.on_paste = cover_late
    r = run(f, '程思哲')
    check('button covered after the paste: aborted, not clicked', r[:2] == ('abort', 'covered') and f.send_clicks == 0 and f.sent == [], r)
    check('covered: names what covers it; text left (box covered, not touched)', 'XTerm' not in r[2] and 'xterm' in r[2]
          and f.inputs.get('程思哲') == '你好，测试' and '没能清掉' in r[2], (r, f.inputs))

    # ---- WeChat's sticker suggestion strip next to the input box: let through
    STICKER = (LIST_R + 40, INPUT_LINE - 150, 430, 200)
    def sticker(fw):
        fw.popup_open = True; fw.sticky_popup = True; fw.pop_rect = STICKER
    f = FakeWeChat(current='程思哲'); f.on_paste = sticker
    logs = []
    try:
        r = wxsend.Sender(f, ocr=f.ocr, sleep=lambda s: None, log=lambda *a: logs.append(' '.join(map(str, a))),
                          shots=TMP + '/shots', may_send=lambda c: True).run({'id': 1, 'chat_name': '程思哲', 'text': '哈哈'})
    except wxsend.Abort as e:
        r = ('abort', e.code, e.note)
    check('sticker suggestion popup near the input box: sent', r[0] == 'submitted' and f.sent == [('程思哲', '哈哈')], r)
    check('sticker popup logged with size, position and class', any('harmless' in l and '430x200' in l and 'wechat' in l for l in logs), logs)
    mx = (0, 0, 1400, 900); btn = ((BTN[0] + BTN[2]) // 2, (BTN[1] + BTN[3]) // 2)
    check('harmless rule: small, lower half, clear of the button', wxsend.harmless_popup(mx, STICKER, btn))
    check('harmless rule: over the 发送 button -> blocking', not wxsend.harmless_popup(mx, (btn[0] - 100, btn[1] - 100, 300, 200), btn))
    check('harmless rule: just next to the button (inside the margin) -> blocking',
          not wxsend.harmless_popup(mx, (btn[0] + 5, btn[1] - 150, 300, 300), btn))
    check('harmless rule: too wide -> blocking', not wxsend.harmless_popup(mx, (400, 600, 700, 200), btn))
    check('harmless rule: too tall -> blocking', not wxsend.harmless_popup(mx, (400, 450, 300, 400), btn))
    check('harmless rule: upper half (search results) -> blocking', not wxsend.harmless_popup(mx, (90, 90, 400, 300), btn))
    check('harmless rule: real 12-09 geometry (main 2288x1492 @343,343, strip 704x328 @900,1582, button 2540,1771)',
          wxsend.harmless_popup((343, 343, 2288, 1492), (900, 1582, 704, 328), (2540, 1771)))
    # 12-13 job 647: a short window (1920x1020) puts the strip's top above the middle; it still reaches into the box
    m647, s647, b647 = (0, 0, 1920, 1020), (556, 460, 704, 328), (1829, 955)
    chat647 = (564, 160, 746)                    # list right edge, header bottom, input box top (root, read on the device)
    check('harmless rule: real 12-13 geometry (short window, strip top above the middle, bottom in the input box)',
          wxsend.harmless_popup(m647, s647, b647, chat647))
    check('harmless rule: same geometry without the chat panel known -> blocking (as before)',
          not wxsend.harmless_popup(m647, s647, b647))
    check('harmless rule: upper half, not reaching the input box (a centred dialog) -> blocking',
          not wxsend.harmless_popup(m647, (608, 346, 704, 328), b647, chat647))
    check('harmless rule: upper half, left of the chat panel (search results) -> blocking',
          not wxsend.harmless_popup(m647, (98, 128, 736, 352), b647, chat647))
    check('harmless rule: 12-13 job 650 strip 760x328 @(556,460), 8 px left of the list edge: harmless',
          wxsend.harmless_popup(m647, (556, 460, 760, 328), b647, chat647))
    check('harmless rule: starting well left of the chat panel -> blocking',
          not wxsend.harmless_popup(m647, (564 - 60, 460, 704, 328), b647, chat647))
    check('harmless rule: upper half, over the header -> blocking',
          not wxsend.harmless_popup(m647, (600, 120, 704, 400), b647, chat647))
    f = FakeWeChat(current='程思哲')
    STICKER_HIGH = (LIST_R + 40, 400, 430, 350)   # top above the middle (450), bottom 750 past the box top (744)
    def sticker_high(fw):
        fw.popup_open = True; fw.sticky_popup = True; fw.pop_rect = STICKER_HIGH
    f.on_paste = sticker_high
    r = run(f, '程思哲', text='哈哈')
    check('sticker strip reaching up past the middle (short window): sent', r[0] == 'submitted' and f.sent == [('程思哲', '哈哈')], r)
    f = FakeWeChat(current='程思哲')
    def dialog_high(fw):
        fw.popup_open = True; fw.sticky_popup = True; fw.pop_rect = (LIST_R + 40, 400, 430, 300)   # bottom 700, above the box
    f.on_paste = dialog_high
    r = run(f, '程思哲', text='哈哈')
    check('a window in the upper chat area that does not reach the box: still refused (popup)',
          r[:2] == ('abort', 'popup') and f.sent == [] and f.send_clicks == 0, r)
    # a popup in the way that a click on the title bar closes (a menu, a search list): closed, checked again, sent
    f = FakeWeChat(current='程思哲')
    def closable(fw):
        fw.popup_open = True; fw.sticky_popup = False; fw.pop_rect = (BTN[0] - 200, BTN[1] - 150, 400, 210)
    f.on_paste = closable
    logs = []
    try:
        r = wxsend.Sender(f, ocr=f.ocr, sleep=lambda s: None, log=lambda *a: logs.append(' '.join(map(str, a))),
                          shots=TMP + '/shots', may_send=lambda c: True).run({'id': 1, 'chat_name': '程思哲', 'text': '关弹窗'})
    except wxsend.Abort as e:
        r = ('abort', e.code, e.note)
    check('popup over the button that a title-bar click closes: closed, checked again, sent once',
          r[0] == 'submitted' and f.sent == [('程思哲', '关弹窗')] and f.send_clicks == 1 and not f.popup_open, (r, f.sent))
    check('closing popups: no key pressed besides the paste, logged', not any(k in ('return', 'escape') for k in f.keys)
          and any('closing popups' in l for l in logs), (f.keys, logs))
    # the API's close request, run by the sender between jobs
    for sticky, want_ok in ((False, True), (True, False)):
        f = FakeWeChat(current='程思哲'); f.popup_open = True; f.sticky_popup = sticky
        sendq.request_close_popups()
        check(f'close request pending (sticky={sticky})', sendq.close_popups_pending())
        orig = wxsend.Sender
        wxsend.Sender = lambda g, log=print: orig(g, ocr=f.ocr, sleep=lambda s: None, log=log, shots=TMP + '/shots')
        try:
            wxsend.close_popups(lambda *a: None, lambda: f)
        finally:
            wxsend.Sender = orig
        st = sendq.close_popups_state()
        check(f'close request done (sticky={sticky}): ok={want_ok}, before/after listed, not pending',
              st.get('ok') is want_ok and len(st['before']) == 1 and len(st['after']) == (0 if want_ok else 1)
              and not sendq.close_popups_pending() and f.sent == [] and f.popup_open == sticky, st)
    f = FakeWeChat(current='程思哲'); sendq.request_close_popups()
    wxsend.close_popups(lambda *a: None, lambda: f)
    st = sendq.close_popups_state()
    check('close request with no popup: ok, nothing clicked', st.get('ok') is True and st['before'] == [] and '没有' in st['note'], st)
    sendq.request_close_popups()
    wxsend.close_popups(lambda *a: None, lambda: f, running=False)
    check('close request while WeChat is down: not ok, nothing done', sendq.close_popups_state().get('ok') is False)
    f = FakeWeChat(current='程思哲')
    def strip_on_button(fw):
        fw.popup_open = True; fw.sticky_popup = True; fw.pop_rect = (BTN[0] - 200, BTN[1] - 150, 400, 210)
    f.on_paste = strip_on_button
    r = run(f, '程思哲')
    check('small popup over the button: aborted (popup), not clicked, text taken out', r[:2] == ('abort', 'popup') and f.send_clicks == 0
          and f.inputs.get('程思哲') == '', (r, f.inputs))
    f = FakeWeChat(current='程思哲')
    def other_window(fw): fw.window = 7
    f.on_paste = other_window
    r = run(f, '程思哲')
    check('main window replaced after the paste: window_changed, not clicked, not touched', r[:2] == ('abort', 'window_changed')
          and f.send_clicks == 0 and f.inputs.get('程思哲') == '你好，测试', (r, f.inputs))

    # ---- leftover text: an abort after our own paste must not block the next job
    f = FakeWeChat(current='程思哲'); f.button_shown = False
    r = run(f, '程思哲')
    check('no 发送 button: text taken out again', r[:2] == ('abort', 'no_send_button') and f.inputs.get('程思哲') == '' and '已从输入框清掉' in r[2], (r, f.inputs))
    r = run(f, '程思哲')
    check('the next job on the same chat is not blocked by our leftover', r[:2] == ('abort', 'no_send_button'), r)
    f.button_shown = True
    r = run(f, '程思哲')
    check('...and goes out once the button is back', r[0] == 'submitted' and f.sent == [('程思哲', '你好，测试')], r)
    f = FakeWeChat(current='程思哲')
    pastes = []
    def retitle(fw):
        fw.titles['程思哲'] = '别人'
    f.on_paste = retitle
    r = run(f, '程思哲')
    check('title changed after the paste: text NOT touched (it may be another chat)', r[:2] == ('abort', 'title_changed')
          and f.inputs.get('程思哲') == '你好，测试' and 'ctrl+a' not in f.keys, (r, f.keys))
    f = FakeWeChat(current='程思哲')
    big = wxgui.Image(W, H, bytes(f.image(1).rgb))
    px = bytearray(big.rgb)
    for y in range(H - 80, H - 4):
        for x in range(W - 400, W - 4):
            px[(y * W + x) * 3:(y * W + x) * 3 + 3] = bytes((25, 172, 113))
    check('a big green area is not a button', wxsend.send_button(wxgui.Image(W, H, bytes(px)), wxsend.Layout(f.image(1))) is None)

    check('emoji-only name refused', run(FakeWeChat(), '🍀🍀')[:2] == ('abort', 'bad_name'))

    # ---- the sendable list: the only chats brief will send to
    SENDABLE = ['wxid_a', 'wxid_b', 'wxid_c', 'wxid_x', 'wxid_y', 'filehelper']
    check('sendable list empty by default', sendq.sendable() == [] and sendq.allowed() == [])
    try:
        sendq.enqueue('wxid_a', '小王', '名单外', 'approved'); check('enqueue outside the list refused (403)', False)
    except sendq.QueueError as e:
        check('enqueue outside the list refused (403)', e.status == 403 and e.code == 'not_sendable')
    sendq.set_allowed(['wxid_a'])
    check('no-approval list only takes sendable chats', sendq.allowed() == [])
    sendq.set_sendable(SENDABLE); sendq.set_allowed(['wxid_a', 'wxid_zz'])
    check('no-approval list: subset of sendable', sendq.allowed() == ['wxid_a'])
    sendq.set_sendable([x for x in SENDABLE if x != 'wxid_a'])
    check('removed from sendable: also leaves the no-approval list', sendq.allowed() == [] and not sendq.may_send('wxid_a'))
    sendq.set_sendable(SENDABLE); sendq.set_allowed([])
    for t in ('tg:me', '', None):
        check(f'may_send({t!r}) is False', not sendq.may_send(t))

    # a job for a chat outside the list that reached the queue anyway (written straight into the database, or queued
    # before the chat was removed): refused at claim and by the sender, with no GUI call at all
    class NoGui:
        calls = []
        def __getattr__(self, name):
            NoGui.calls.append(name)
            raise AssertionError('GUI touched: ' + name)
    try:
        r = wxsend.Sender(NoGui(), ocr=lambda i: '', sleep=lambda s: None, log=lambda *a: None).run(
            {'id': 9, 'chat': 'wxid_evil', 'chat_name': '外人', 'text': 'x'})
    except wxsend.Abort as e:
        r = ('abort', e.code, e.note)
    check('sender: job outside the list refused before any GUI call', r[:2] == ('abort', 'not_sendable') and NoGui.calls == [], (r, NoGui.calls))
    try:
        r = wxsend.Sender(NoGui(), ocr=lambda i: '', sleep=lambda s: None, log=lambda *a: None).run(
            {'id': 9, 'chat_name': '无会话ID', 'text': 'x'})
    except wxsend.Abort as e:
        r = ('abort', e.code, e.note)
    check('sender: job without a chat id refused', r[:2] == ('abort', 'not_sendable') and NoGui.calls == [], r)
    c = sendq.conn()
    dirty = c.execute("insert into send_queue(chat, chat_name, text, via, created) values('wxid_evil','外人','脏任务','approved',?)",
                      (time.time(),)).lastrowid
    c.commit(); c.close()
    check('claim: dirty job refused (failed, not_sendable), nothing handed out', sendq.claim() is None
          and sendq.get(dirty)['status'] == 'failed' and sendq.get(dirty)['error'] == 'not_sendable', sendq.get(dirty))
    c = sendq.conn()
    dirty2 = c.execute("insert into send_queue(chat, chat_name, text, via, created) values('wxid_evil','外人','脏任务2','approved',?)",
                       (time.time(),)).lastrowid
    c.execute("update send_queue set state='sending', phase='gui' where id=?", (dirty2,))   # as if claimed by an older build
    c.commit(); c.close()
    connects = []
    real_cool = sendq.COOLDOWN; sendq.COOLDOWN = 0
    # hand _one the dirty job as if claim() had returned it
    real_claim = sendq.claim
    sendq.claim = lambda now=None: dict(sendq.conn().execute('select * from send_queue where id=?', (dirty2,)).fetchone())
    try:
        wxsend._one(lambda *a: None, lambda: connects.append(1) or NoGui(), lambda: False)
    finally:
        sendq.claim = real_claim; sendq.COOLDOWN = real_cool
    check('sender loop: dirty job refused before connecting to the display', connects == [] and NoGui.calls == []
          and sendq.get(dirty2)['status'] == 'failed' and sendq.get(dirty2)['error'] == 'not_sendable', (connects, sendq.get(dirty2)))
    os.remove(sendq.PATH)

    # ---- the queue
    t0 = 1_000_000.0
    j = sendq.enqueue('wxid_a', '小王', '第一条', 'approved', now=t0)
    check('enqueue: queued, position 1', j['status'] == 'queued' and j['position'] == 1, j)
    try:
        sendq.enqueue('wxid_a', '小王', ' 第一条 \n', 'approved', now=t0 + 1); check('duplicate refused (409)', False)
    except sendq.QueueError as e:
        check('duplicate refused (409)', e.status == 409 and e.code == 'duplicate' and e.extra['job_id'] == j['job_id'])
    for i in range(9):
        sendq.enqueue('wxid_a', '小王', f'第 {i + 2} 条', 'approved', now=t0 + 2)
    try:
        sendq.enqueue('wxid_a', '小王', '第十一条', 'approved', now=t0 + 3); check('11th job refused (429)', False)
    except sendq.QueueError as e:
        check('11th job refused (429)', e.status == 429 and e.code == 'busy' and e.extra.get('retry_after'))
    check('positions count up', sendq.get(j['job_id'] + 3)['position'] == 4)
    try:
        sendq.enqueue('wxid_a', '小王', '', 'approved'); check('empty refused', False)
    except sendq.QueueError as e:
        check('empty refused', e.code == 'empty')
    try:
        sendq.enqueue('wxid_a', '小王', 'x' * (sendq.MAX_TEXT + 1), 'approved'); check('too long refused', False)
    except sendq.QueueError as e:
        check('too long refused', e.code == 'too_long')
    # expiry: everything queued at t0 is older than EXPIRE_SECS now
    c = sendq.conn(); sendq.expire(c, t0 + sendq.EXPIRE_SECS + 10); c.commit(); c.close()
    st = sendq.get(j['job_id'])
    check('stale queued job expires as failed, never sent late', st['status'] == 'failed' and st['error'] == 'expired', st)
    shutil.rmtree(TMP + '/q', ignore_errors=True)
    os.remove(sendq.PATH)

    a = sendq.enqueue('wxid_a', '小王', '甲', 'allowlist')['job_id']
    b = sendq.enqueue('wxid_b', '程思哲', '乙', 'approved')['job_id']
    j1 = sendq.claim()
    check('claim: oldest first', j1 and j1['id'] == a)
    check('claim: only one job in flight', sendq.claim() is None)
    check('in flight shows sending/gui', sendq.get(a)['status'] == 'sending' and sendq.get(a)['phase'] == 'gui')
    sendq.submitted(a, int(time.time()), None, None)
    check('after Enter: sending/verifying', sendq.get(a)['phase'] == 'verifying')
    found = {}
    sendq.verify_pass(lambda r: found.get(r['id']))
    check('not found yet: still verifying', sendq.get(a)['status'] == 'sending')
    found[a] = 4242
    sendq.verify_pass(lambda r: found.get(r['id']))
    st = sendq.get(a)
    check('found in the database: sent with msg_id', st['status'] == 'sent' and st['msg_id'] == 4242, st)
    j2 = sendq.claim()
    check('next job only after the first is done', j2 and j2['id'] == b)
    sendq.submitted(b, int(time.time()), None, None)
    sendq.verify_pass(lambda r: None, now=time.time() + sendq.VERIFY_SECS + 1)
    st = sendq.get(b)
    check('not found in time: uncertain, no retry', st['status'] == 'uncertain' and st['error'] == 'not_in_db', st)
    check('uncertain job is not claimed again', sendq.claim() is None)
    sendq.verify_pass(lambda r: 77 if r['id'] == b else None, now=time.time() + 60)
    st = sendq.get(b)
    check('late confirmation turns uncertain into sent', st['status'] == 'sent' and st['msg_id'] == 77 and '迟到' in (st.get('note') or ''), st)
    q = sendq.enqueue('wxid_a', '小王', '还在排队', 'approved')['job_id']
    check('dismiss: a queued job cannot be hidden', not sendq.dismiss(q) and q in [x['job_id'] for x in sendq.recent(shown=True)])
    check('dismiss: one finished job hidden', sendq.dismiss(a) and a not in [x['job_id'] for x in sendq.recent(shown=True)])
    check('dismiss: the record stays (API list, get)', a in [x['job_id'] for x in sendq.recent()] and sendq.get(a)['status'] == 'sent')
    check('dismiss twice: no-op', not sendq.dismiss(a))
    check('clear finished: hides the rest, keeps the queued one', sendq.dismiss_finished() == 1
          and [x['job_id'] for x in sendq.recent(shown=True)] == [q])
    c = sendq.conn(); c.execute("update send_queue set state='failed' where id=?", (q,)); c.commit(); c.close()
    check('clear finished for another chat leaves this one', sendq.dismiss_finished('wxid_zz') == 0 and sendq.dismiss_finished('wxid_a') == 1)

    # ---- the cloud WeChat is down: nothing is queued, a job already queued fails fast with its own code
    os.remove(sendq.PATH)
    if os.path.exists(sendq.WECHAT):
        os.remove(sendq.WECHAT)
    check('wechat state unknown without a sender report', sendq.wechat_state()['running'] is None and not sendq.wechat_down())
    sendq.write_wechat_state(False, now=1000)
    check('a stale report is unknown, not down', sendq.wechat_state(now=1100)['running'] is None)
    sendq.write_wechat_state(False)
    try:
        sendq.enqueue('wxid_b', '程思哲', '微信没开', 'approved'); check('queueing refused while WeChat is down', False)
    except sendq.QueueError as e:
        check('queueing refused while WeChat is down (503 wechat_not_running)', e.code == 'wechat_not_running' and e.status == 503, e.code)
    try:
        sendq.enqueue('wxid_evil', '外人', '名单外', 'approved'); check('not_sendable still wins', False)
    except sendq.QueueError as e:
        check('not_sendable still checked first', e.code == 'not_sendable', e.code)
    t0 = sendq.wechat_state()['since']
    sendq.write_wechat_state(False)
    check('since kept while the state does not change', sendq.wechat_state()['since'] == t0)
    sendq.write_wechat_state(True)
    jdown = sendq.enqueue('wxid_b', '程思哲', '入队后微信才掉', 'approved')['job_id']
    wxsend.find_wechat = lambda: None; wxsend._WX['t'] = 0
    connects2 = []
    wxsend._one(lambda *a: None, lambda: connects2.append(1), lambda: False)
    r = sendq.get(jdown)
    check('queued job fails fast when WeChat is gone, display untouched', r['status'] == 'failed' and r['error'] == 'wechat_not_running'
          and connects2 == [], r)
    check('sender reported WeChat down', sendq.wechat_state()['running'] is False and sendq.wechat_down())
    wxsend.find_wechat = lambda: 4242; wxsend._WX['t'] = 0
    wxsend._wechat_running()
    check('sender reported WeChat back', sendq.wechat_state()['running'] is True)
    # no message to anyone: a change of state is logged once, repeated checks log nothing
    import api
    check('no Telegram alert code left', not hasattr(api, 'wechat_watch_step') and not hasattr(api, 'wechat_watch_loop'))
    lines = []
    wxsend._WX.update(t=0, running=None)
    for i, up in enumerate([True, True, False, False, False, True, True]):
        wxsend._wechat_running(now=1000 + 10 * i, find=(lambda u=up: 4242 if u else None), log=lambda *a: lines.append(' '.join(map(str, a))))
    check('state changes logged once each (up, down, up), nothing else', len(lines) == 3 and 'NOT running' in lines[1]
          and 'NOT' not in lines[2], lines)
    wxsend.find_wechat = lambda: 4242; wxsend._WX.update(t=0, running=True)

    # ---- the sender loop (fake window), restart recovery
    os.remove(sendq.PATH)
    stale = sendq.enqueue('wxid_x', '某人', '重启前', 'approved')['job_id']
    sendq.claim()
    c = sendq.conn(); c.execute("update send_queue set phase='enter' where id=?", (stale,)); c.commit(); c.close()
    job = sendq.enqueue('wxid_b', '程思哲', '循环里发的', 'approved')['job_id']
    fw = FakeWeChat(current='小王')
    real_tess, real_cool, real_verify = wxsend.tesseract, sendq.COOLDOWN, sendq.VERIFY_SECS
    sendq.COOLDOWN = 0; sendq.VERIFY_SECS = 1
    orig_sender = wxsend.Sender
    wxsend.Sender = lambda g, log=print: orig_sender(g, ocr=fw.ocr, sleep=lambda s: None, log=log, shots=TMP + '/shots')
    rounds = {'n': 0}
    def stop():
        rounds['n'] += 1
        return sendq.get(job)['status'] != 'queued' or rounds['n'] > 50
    wxsend.loop(lambda *a: None, lambda: fw, stop=stop)
    wxsend.Sender = orig_sender; sendq.COOLDOWN = real_cool
    st = sendq.get(stale)
    check('restart at Enter: old job uncertain, not resent', st['status'] == 'uncertain', st)
    st = sendq.get(job)
    check('loop: job typed and waiting for confirmation', st['status'] == 'sending' and st['phase'] == 'verifying' and fw.sent == [('程思哲', '循环里发的')], (st, fw.sent))
    sendq.VERIFY_SECS = real_verify
    os.remove(sendq.PATH)
    g = sendq.enqueue('wxid_y', '某人', '重启前2', 'approved')['job_id']; sendq.claim()
    wxsend.loop(lambda *a: None, lambda: fw, stop=lambda: True)
    check('restart before Enter: old job failed (nothing was sent)', sendq.get(g)['status'] == 'failed')

    # ---- HTTP: drafts, allowlist, status, approval on the page
    import app, ctx, apikeys, tg, pages, api  # noqa: E402
    from tgfake import Fake  # noqa: E402
    from http.server import ThreadingHTTPServer  # noqa: E402
    os.remove(sendq.PATH)
    class K:
        state = 'ok'; capture_note = ''
        pending = staticmethod(lambda: False); capturer_alive = staticmethod(lambda: True)
    class IKs: state = 'ok'
    ctx.init_store(); ctx.APIKEYS = apikeys.ApiKeys(); ctx.IK = IKs
    ctx.TGS = tg.Service(TMP, ctx.db, ctx.log, adapter=Fake())
    c = ctx.db()
    c.execute("insert into chats(chat,name,last_local) values('wxid_a','小王',1), ('wxid_b','程思哲',1), ('wxid_c','重名',1), ('wxid_d','重 名',1), ('wxid_e','外人',1)")
    c.execute("insert into msgs(chat,local_id,ts,type,sender,text) values('wxid_b',1,?,1,'程思哲','在吗')", (int(time.time()),))
    c.commit(); c.close()
    key = ctx.APIKEYS.create('测试')['key']
    srv = ThreadingHTTPServer(('127.0.0.1', 0), app.make_handler(K)); B = f'http://127.0.0.1:{srv.server_address[1]}'
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def call(path, method='GET', body=None):
        h = {'Authorization': 'Bearer ' + key}
        data = json.dumps(body).encode() if body is not None else None
        if data: h['Content-Type'] = 'application/json'
        try:
            r = urllib.request.urlopen(urllib.request.Request(B + path, data=data, headers=h, method=method)); return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'{}')
    def form(path, **kv):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k): return None
        try:
            r = urllib.request.build_opener(NoRedirect).open(urllib.request.Request(B + path, data=urllib.parse.urlencode(kv).encode(), method='POST'))
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    if os.path.exists(sendq.ALIVE):
        os.remove(sendq.ALIVE)                     # left by the loop test above
    code, r = call('/api/send', 'POST', {'chat': 'wxid_b', 'text': '你好'})
    check('no sender here (desktop): WeChat send refused', code == 400 and r.get('error') == 'wechat_send_unsupported', (code, r))
    open(sendq.ALIVE, 'w').write('x')              # the sender is up
    code, r = call('/api/wx/close_popups', 'POST', {})
    check('POST /api/wx/close_popups: 202 requested', code == 202 and r['status'] == 'requested' and sendq.close_popups_pending(), (code, r))
    code, r = call('/api/wx/close_popups')
    check('GET /api/wx/close_popups: the state', code == 200 and r.get('requested'), (code, r))
    code, r = call('/api/send', 'POST', {'chat': 'wxid_b', 'text': '你好'})
    check('not allowlisted: draft, pending_approval', code == 200 and r['status'] == 'pending_approval' and r['draft_id'], (code, r))
    draft = r['draft_id']
    check('no job created for a draft', not os.path.exists(sendq.PATH) or sendq.recent() == [])
    home = urllib.request.urlopen(B + '/').read().decode()
    check('WeChat draft card has a two-step send button', 'action="/wx/send"' in home and '再点一次：用微信发给 程思哲' in home)
    # ---- editing a draft on the page before approving it
    check('draft card has an edit button and a hidden edit form', 'onclick="eddraft(this)"' in home and 'action="/drafts/edit"' in home
          and 'name="v" value="' + api.draft_version('你好') + '"' in home)
    check('no textarea on the page until editing starts (auto refresh keeps working)', '<textarea' not in home)
    v0 = api.draft_version('你好')
    code, body = form('/drafts/edit', id=str(draft), body='你好，改过的\r\n第二行 ', v=v0)
    check('edit saved', code == 303 and api.draft_get(draft)['body'] == '你好，改过的\n第二行', (code, api.draft_get(draft)))
    v1 = api.draft_version('你好，改过的\n第二行')
    code, body = form('/drafts/edit', id=str(draft), body='基于旧版本的修改', v=v0)
    check('edit based on an old version refused (409), text kept', code == 409 and '被改过' in body and api.draft_get(draft)['body'] == '你好，改过的\n第二行')
    code, body = form('/drafts/edit', id=str(draft), body='   ', v=v1)
    check('empty edit refused', code == 409 and api.draft_get(draft)['body'] == '你好，改过的\n第二行')
    code, body = form('/drafts/edit', id=str(draft), body='x' * 4001, v=v1)
    check('over-long edit refused', code == 409)
    code, body = form('/drafts/edit', id='abc', body='x', v=v1)
    check('bad id refused', code == 409)
    code, body = form('/wx/send', id=str(draft), v=v0)
    check('send with the old (pre-edit) version refused, nothing queued', code == 409 and '内容已经变了' in body and sendq.recent() == [])
    code, body = form('/wx/send', id=str(draft))
    check('send without a version refused', code == 409 and sendq.recent() == [])
    req = urllib.request.Request(B + '/drafts/edit', data=urllib.parse.urlencode({'id': draft, 'body': 'x', 'v': v1}).encode(),
                                 headers={'Origin': 'https://evil.example'}, method='POST')
    try:
        urllib.request.urlopen(req); check('edit from another origin refused (CSRF)', False)
    except urllib.error.HTTPError as e:
        check('edit from another origin refused (CSRF)', e.code == 403 and api.draft_get(draft)['body'] == '你好，改过的\n第二行')
    home = urllib.request.urlopen(B + '/').read().decode()
    check('page shows the edited text and its new version', '你好，改过的' in home and 'value="' + v1 + '"' in home)

    code, body = form('/wx/send', id=str(draft), v=v1)
    jobs = sendq.recent()
    check('approved on the page: the edited text is queued as one job, draft hidden',
          code == 303 and len(jobs) == 1 and jobs[0]['via'] == 'approved' and jobs[0]['status'] == 'queued'
          and api.draft_get(draft)['hidden'] == 1, (code, jobs))
    c = sendq.conn(); qt = c.execute('select text from send_queue').fetchone()[0]; c.close()
    check('queued text is the saved edit', qt == '你好，改过的\n第二行', qt)
    code, body = form('/drafts/edit', id=str(draft), body='发出后再改', v=v1)
    check('editing a draft that was already sent is refused', code == 409 and '已经发出' in body)
    code, body = form('/wx/send', id=str(draft), v=v1)
    check('approving the same draft twice does not queue twice', len(sendq.recent()) == 1)

    form('/wx/allow', add='wxid_a')
    check('allowlist saved', sendq.allowed() == ['wxid_a'])
    s = urllib.request.urlopen(B + '/settings').read().decode()
    check('settings shows the sendable list and the no-approval list', '微信可发送白名单' in s and 'Agent 直发' in s and 'wxid_a' in s)
    sec = s[s.index('id="wxallow"'):]; sec = sec[:sec.index('id="proxy"') if 'id="proxy"' in sec else len(sec)]
    check('settings: one table, one picker (no separate no-approval block)',
          sec.count('<select') == 1 and sec.count('action="/wx/sendable"><select') == 1 and '加入免确认直发' not in sec
          and '<h3>免确认直发' not in sec and '加入白名单' in sec, sec.count('<select'))
    import re as _re
    row = lambda ch: _re.search(r'<div class="wxrow">(?:(?!<div class="wxrow">).)*?' + _re.escape(ch) + r'.*?</div></div>', sec, _re.S).group(0)
    check('settings: allowed row shows the switch on, with a one-tap off and 移除',
          'Agent 直发：开' in row('wxid_a') and 'name="del" value="wxid_a"' in row('wxid_a') and row('wxid_a').count('action="/wx/allow"') == 1
          and 'action="/wx/sendable"' in row('wxid_a') and '移除' in row('wxid_a'))
    off = [ch for ch in sendq.sendable() if ch not in sendq.allowed()]
    if off:
        check('settings: other rows show the switch off, turning on needs two taps',
              'Agent 直发：关' in row(off[0]) and 'class="inline two" method="post" action="/wx/allow"' in row(off[0])
              and f'name="add" value="{off[0]}"' in row(off[0]))
    code, r = call('/api/send', 'POST', {'chat': 'wxid_a', 'text': '直发'})
    check('allowlisted: queued at once with job_id and position', code == 200 and r['status'] == 'queued' and r['job_id'] and r['position'] == 2, (code, r))
    jid = r['job_id']
    code, r = call('/api/send', 'POST', {'chat': 'wxid_a', 'text': '直发'})
    check('same text again: 409 duplicate', code == 409 and r['error'] == 'duplicate' and r['job_id'] == jid, (code, r))
    code, r = call(f'/api/send_status/{jid}')
    check('send_status: queued with position', code == 200 and r['status'] == 'queued' and r['position'] == 2, r)
    check('send_status: unknown id 404', call('/api/send_status/99999')[0] == 404)
    code, r = call('/api/send_status')
    check('send_status list', code == 200 and len(r) == 2)
    form('/wx/allow', add='wxid_c')
    code, r = call('/api/send', 'POST', {'chat': 'wxid_c', 'text': '重名测试'})
    check('ambiguous name (重名 vs 重 名): 409, not queued', code == 409 and r['error'] == 'ambiguous_name', (code, r))
    for i in range(8):
        call('/api/send', 'POST', {'chat': 'wxid_a', 'text': f'填满 {i}'})
    code, r = call('/api/send', 'POST', {'chat': 'wxid_a', 'text': '第十一条'})
    check('queue full: 429 busy', code == 429 and r['error'] == 'busy', (code, r))
    check('unknown WeChat chat refused', call('/api/send', 'POST', {'chat': 'wxid_zz', 'text': 'x'})[1].get('error') == 'unknown_chat')

    # confirmation against brief's copy of the database
    os.remove(sendq.PATH)
    j = api.wx_enqueue('wxid_b', '程思哲\n', 'approved')
    sendq.claim(); ts = int(time.time())
    sendq.submitted(j['job_id'], ts, None, None)
    c = ctx.db()
    c.execute("insert into msgs(chat,local_id,ts,type,sender,text) values('wxid_b',2,?,1,'我','程思哲')", (ts - 30,))   # older: not it
    c.execute("insert into msgs(chat,local_id,ts,type,sender,text) values('wxid_a',2,?,1,'我','程思哲')", (ts + 1,))   # other chat
    c.execute("insert into msgs(chat,local_id,ts,type,sender,text) values('wxid_b',3,?,1,'程思哲','程思哲')", (ts + 1,))  # not from me
    c.commit()
    sendq.verify_pass(api.wx_find_sent)
    check('db check ignores older / other chat / other sender rows', sendq.get(j['job_id'])['status'] == 'sending')
    cur = c.execute("insert into msgs(chat,local_id,ts,type,sender,text) values('wxid_b',4,?,1,'我','程思哲')", (ts + 1,)); c.commit()
    sendq.verify_pass(api.wx_find_sent)
    st = sendq.get(j['job_id'])
    check('db check: our row found, job sent with its msg_id', st['status'] == 'sent' and st['msg_id'] == cur.lastrowid, st)
    c.close()
    page = urllib.request.urlopen(B + '/').read().decode()
    check('home page lists the send record', 'id="sendq"' in page and '已发出' in page)
    check('home: all sent -> folded one-line summary (details, closed) with 清空', '<details class="drafts sendq" id="sendq">' in page
          and '最近发出 1 条' in page and '<details class="drafts sendq" id="sendq" open' not in page and 'action="/wx/sendq/clear"' in page)
    c2 = sendq.conn(); fid = c2.execute("insert into send_queue(chat, chat_name, text, via, state, created, error, note) "
                                        "values('wxid_b','程思哲','x','page','failed',?,'popup','未发出测试')", (time.time(),)).lastrowid
    c2.commit(); c2.close()
    page = urllib.request.urlopen(B + '/').read().decode()
    check('home: a failed job -> block shown open, not folded', '<details class="drafts sendq"' not in page and '<div class="drafts" id="sendq"' in page
          and '未发出测试' in page)
    sendq.dismiss(fid)
    check('CSS: inputs and textareas 16px sans-serif (no iOS zoom), touch-action, no sideways scroll',
          'textarea{width:100%;font:16px/1.45 -apple-system' in pages.CSS and 'input,select{width:100%;font:16px/1.45' in pages.CSS
          and 'touch-action:manipulation' in pages.CSS and 'overflow-x:clip' in pages.CSS and 'viewport-fit=cover' in page)
    for path, want in (('/', False), ('/tg', False), ('/chat?c=wxid_b', True), ('/settings', True), ('/keys', True),
                       ('/?q=x', True), ('/tgsearch?q=', True)):
        h = urllib.request.urlopen(B + path).read().decode()
        bar = h.find('<div class="top bar"><a class="back"')
        check(f'back button {"in the sticky bar, far left" if want else "absent (top-level list)"}: {path}', (bar > -1) == want
              and (not want or h.find('class="back"') == bar + len('<div class="top bar"><a ')))
    code, body = form('/wx/send', id='999999', v='x')
    code, body = form('/chat/send', c='wxid_zz', text='x', n='backtest')
    check('error pages get a back button that returns to the previous page', 'class="back"' in body and 'history.back()' in body)
    check('CSS: back button is at least 44x44', 'a.back{' in pages.CSS and 'min-width:44px;min-height:44px' in pages.CSS)
    check('CSS: sticky top bar and sticky compose bar with safe areas', '.top{' in pages.CSS and 'position:sticky;top:0' in pages.CSS
          and 'position:sticky;bottom:0' in pages.CSS and 'env(safe-area-inset-bottom)' in pages.CSS and 'env(safe-area-inset-top)' in pages.CSS)
    # ---- compose box on the WeChat chat page: straight into the queue (the user typed it), status shown live
    import re as _re
    h = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    nn = _re.search(r'name="n" value="([0-9a-f]+)"', h)
    check('WeChat chat page has the compose box and the send status block', 'action="/chat/send"' in h and nn and 'id="sendqbox"' in h
          and 'placeholder="发给 程思哲"' in h and '核对会话标题' in h and 'rows="1"' in h)
    before = len(sendq.recent(None, 50))
    code, body = form('/chat/send', c='wxid_b', text='网页直接发的\r\n两行', n=nn.group(1))
    jobs = sendq.recent('wxid_b', 50)
    check('compose: queued at once (not a draft), via page', code == 303 and len(sendq.recent(None, 50)) == before + 1
          and jobs[0]['via'] == 'page' and jobs[0]['status'] == 'queued' and not api.draft_list('wxid_b'), (code, jobs[:1]))
    c = sendq.conn(); qt = c.execute('select text from send_queue order by id desc limit 1').fetchone()[0]; c.close()
    check('compose: queued text is what was typed', qt == '网页直接发的\n两行', qt)
    code, body = form('/chat/send', c='wxid_b', text='网页直接发的\r\n两行', n=nn.group(1))
    check('compose: same form posted twice queues once', code == 303 and len(sendq.recent(None, 50)) == before + 1)
    code, body = form('/chat/send', c='wxid_b', text='网页直接发的\r\n两行', n='other1')
    check('compose: same text again from a new form: 409 duplicate shown', code == 409 and len(sendq.recent(None, 50)) == before + 1)
    code, body = form('/chat/send', c='wxid_c', text='重名', n='other2')
    check('compose: ambiguous chat name refused (409)', code == 409 and '重名' in body)
    code, body = form('/chat/send', c='wxid_zz', text='x', n='other3')
    check('compose: unknown chat refused', code in (403, 404))
    frag = urllib.request.urlopen(B + '/wx/sendq?c=wxid_b').read().decode()
    check('status fragment: the job, live while queued', 'data-live=1' in frag and '排队中' in frag and '网页直接发' in frag, frag[:300])
    jid2 = jobs[0]['job_id']
    c = sendq.conn(); c.execute("update send_queue set state='sent', phase=null, msg_id=1 where id=?", (jid2,))
    c.execute("update send_queue set state='failed', phase=null where state in ('queued','sending')"); c.commit(); c.close()
    frag = urllib.request.urlopen(B + '/wx/sendq?c=wxid_b').read().decode()
    check('status fragment: sent, polling stops', '已发出' in frag and 'data-live' not in frag, frag[:300])
    check('finished cards have a close button and a clear-all button', f'name="id" value="{jid2}"' in frag
          and 'action="/wx/sendq/dismiss"' in frag and 'action="/wx/sendq/clear"' in frag and 'name="chat" value="wxid_b"' in frag)
    req = urllib.request.Request(B + '/wx/sendq/dismiss', data=urllib.parse.urlencode({'id': jid2}).encode(),
                                 headers={'Origin': 'https://evil.example'}, method='POST')
    try:
        urllib.request.urlopen(req); check('dismiss from another origin refused (CSRF)', False)
    except urllib.error.HTTPError as e:
        check('dismiss from another origin refused (CSRF)', e.code == 403 and jid2 in [x['job_id'] for x in sendq.recent(shown=True)])
    code, body = form('/wx/sendq/dismiss', id=str(jid2))
    frag = urllib.request.urlopen(B + '/wx/sendq?c=wxid_b').read().decode()
    check('closed card gone from the page, record kept', code == 303 and f'value="{jid2}"' not in frag
          and call(f'/api/send_status/{jid2}')[1]['status'] == 'sent', frag[:300])
    code, body = form('/wx/sendq/clear')
    page = urllib.request.urlopen(B + '/').read().decode()
    check('clear all finished: the home page block is gone', code == 303 and 'id="sendq"' not in page and len(call('/api/send_status')[1]) > 0)
    # ---- outside the sendable list: no way to send from the API or the page
    n0 = len(sendq.recent(None, 100))
    code, r = call('/api/send', 'POST', {'chat': 'wxid_e', 'text': '给外人'})
    check('/api/send outside the list: draft only, no job', code == 200 and r['status'] == 'draft_only' and r['error'] == 'not_sendable'
          and r['draft_id'] and 'job_id' not in r and len(sendq.recent(None, 100)) == n0, (code, r))
    ed = r['draft_id']
    home = urllib.request.urlopen(B + '/').read().decode()
    card = home[home.index('给外人') - 600:home.index('给外人') + 900] if '给外人' in home else ''
    check('its draft card: copy / edit / ignore, no 发送 button', card and 'action="/wx/send"' not in card.split('给外人')[1][:700]
          and '不在可发送白名单' in card and 'cpdraft' in card, card[:400])
    code, body = form('/wx/send', id=str(ed), v=api.draft_version('给外人'))
    check('POST /wx/send for it: 403, nothing queued, draft kept', code == 403 and len(sendq.recent(None, 100)) == n0
          and not api.draft_get(ed)['hidden'], (code, body[:200]))
    h = urllib.request.urlopen(B + '/chat?c=wxid_e').read().decode()
    check('chat page outside the list: no compose box', 'action="/chat/send"' not in h)
    code, body = form('/chat/send', c='wxid_e', text='硬发', n='lock1')
    check('POST /chat/send outside the list: 403, nothing queued', code == 403 and len(sendq.recent(None, 100)) == n0)
    try:
        api.wx_enqueue('wxid_e', '直接调用', 'page'); check('wx_enqueue outside the list: 403', False)
    except sendq.QueueError as e:
        check('wx_enqueue outside the list: 403', e.status == 403 and e.code == 'not_sendable')
    form('/wx/allow', add='wxid_e')
    check('cannot add a chat to the no-approval list unless it is sendable', 'wxid_e' not in sendq.allowed())
    # settings: add and remove on the sendable list
    form('/wx/sendable', add='wxid_e')
    check('settings: added to the sendable list', sendq.may_send('wxid_e'))
    h = urllib.request.urlopen(B + '/chat?c=wxid_e').read().decode()
    check('now sendable: compose box shown', 'action="/chat/send"' in h)
    code, body = form('/wx/send', id=str(ed), v=api.draft_version('给外人'))
    check('now sendable: the draft can be approved and is queued', code == 303 and len(sendq.recent(None, 100)) == n0 + 1)
    form('/wx/allow', add='wxid_e')
    check('now sendable: can join the no-approval list', 'wxid_e' in sendq.allowed())
    form('/wx/sendable', **{'del': 'wxid_e'})
    check('settings: removed from sendable (and from no-approval)', not sendq.may_send('wxid_e') and 'wxid_e' not in sendq.allowed())
    req = urllib.request.Request(B + '/wx/sendable', data=urllib.parse.urlencode({'add': 'wxid_e'}).encode(),
                                 headers={'Origin': 'https://evil.example'}, method='POST')
    try:
        urllib.request.urlopen(req); check('sendable list change from another origin refused (CSRF)', False)
    except urllib.error.HTTPError as e:
        check('sendable list change from another origin refused (CSRF)', e.code == 403 and not sendq.may_send('wxid_e'))
    form('/wx/sendable', add='tg:me')
    check('Telegram chats never enter the WeChat list', 'tg:me' not in sendq.sendable())
    code, r = call('/api/send', 'POST', {'chat': 'tg:me', 'text': 'tg 照常'})
    check('Telegram takes its own path, untouched by the WeChat list (here: Telegram not configured)',
          r.get('error') not in ('not_sendable',) and r.get('status') != 'draft_only' and 'WeChat' not in json.dumps(r), (code, r))
    os.remove(sendq.ALIVE)
    real_lazy = api.runenv.LAZYCAT; api.runenv.LAZYCAT = False
    h = urllib.request.urlopen(B + '/chat?c=wxid_b').read().decode()
    check('no compose box when the sender is not running', 'action="/chat/send"' not in h)
    code, body = form('/chat/send', c='wxid_b', text='发不了', n='other4')
    check('compose refused when the sender is not running', code == 403)
    api.runenv.LAZYCAT = real_lazy
    srv.shutdown()
finally:
    shutil.rmtree(TMP, ignore_errors=True)

print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
