"""PP-OCR text-line recognition with onnxruntime and numpy only (no OpenCV, no detection model).

The crops wxsend reads are already one row of WeChat's UI (a title, a search result, a heading), so the detection stage
is replaced by a few lines of pixel work (lines_of): the text lines are found as rows that differ from the background
and cut tightly, as PP-OCR's detector would hand them to the recogniser. Runs under the Alpine 3.23 Python that
ppocr.py unpacks (the image's own Alpine 3.20 has no onnxruntime)."""
import numpy as np
import onnxruntime as ort


class Rec:
    def __init__(self, model, dict_path, threads=2):
        o = ort.SessionOptions()
        o.intra_op_num_threads = threads
        o.inter_op_num_threads = 1
        o.log_severity_level = 3
        self.s = ort.InferenceSession(model, o, providers=['CPUExecutionProvider'])
        self.inp = self.s.get_inputs()[0].name
        with open(dict_path, encoding='utf-8') as f:
            chars = [l.rstrip('\r\n') for l in f]
        self.chars = ['<blank>'] + chars + [' ']

    @staticmethod
    def _resize(a, h2, w2):
        """Bilinear resize of an (h, w, 3) array."""
        h, w = a.shape[:2]
        ys = (np.arange(h2) + 0.5) * h / h2 - 0.5
        xs = (np.arange(w2) + 0.5) * w / w2 - 0.5
        y0 = np.clip(np.floor(ys).astype(int), 0, h - 1)
        x0 = np.clip(np.floor(xs).astype(int), 0, w - 1)
        y1 = np.clip(y0 + 1, 0, h - 1)
        x1 = np.clip(x0 + 1, 0, w - 1)
        wy = np.clip(ys - y0, 0, 1)[:, None, None]
        wx = np.clip(xs - x0, 0, 1)[None, :, None]
        a = a.astype(np.float32)
        top = a[y0][:, x0] * (1 - wx) + a[y0][:, x1] * wx
        bot = a[y1][:, x0] * (1 - wx) + a[y1][:, x1] * wx
        return top * (1 - wy) + bot * wy

    def line(self, a):
        """One text line, an (h, w, 3) RGB array -> (text, lowest character confidence)."""
        h, w = a.shape[:2]
        H = 48
        W = max(16, int(np.ceil(H * w / h)))
        x = self._resize(a[:, :, ::-1], H, W) / 255.0           # BGR, as the models were trained
        x = ((x - 0.5) / 0.5).transpose(2, 0, 1)[None].astype(np.float32)
        p = self.s.run(None, {self.inp: x})[0][0]               # (steps, classes)
        idx, conf = p.argmax(1), p.max(1)
        out, cs, prev = [], [], 0
        for i, c in zip(idx, conf):
            if i != 0 and i != prev and i < len(self.chars):
                out.append(self.chars[i])
                cs.append(float(c))
            prev = i
        return ''.join(out), (min(cs) if cs else 0.0)


def lines_of(a, thr=40, pad_k=0.25):
    """Tight boxes of the text lines in an (h, w, 3) array: the background is the commonest colour on the crop's edge,
    ink is any pixel at least `thr` away from it in some channel. Returns [(y0, y1, x0, x1)], top to bottom."""
    h, w = a.shape[:2]
    if h < 4 or w < 4:
        return []
    edge = np.concatenate([a[0], a[-1], a[:, 0], a[:, -1]]).astype(int)
    vals, counts = np.unique(edge, axis=0, return_counts=True)
    bg = vals[counts.argmax()]
    ink = np.abs(a.astype(int) - bg).max(2) >= thr
    rows = ink.any(1)
    runs, y = [], 0
    while y < h:
        if rows[y]:
            y0 = y
            while y < h and rows[y]:
                y += 1
            runs.append([y0, y])
        y += 1
    merged = []
    for r in runs:                      # a line's strokes can leave a blank row or two (二, punctuation)
        if merged and r[0] - merged[-1][1] <= 2:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    out = []
    for y0, y1 in merged:
        if y1 - y0 < 6:                 # specks, separator lines
            continue
        cols = np.where(ink[y0:y1].any(0))[0]
        x0, x1 = int(cols[0]), int(cols[-1]) + 1
        p = max(2, int((y1 - y0) * pad_k))
        out.append((max(0, y0 - p), min(h, y1 + p), max(0, x0 - p), min(w, x1 + p)))
    return out


def read(rec, rgb, w, h):
    """All text lines of a crop (RGB bytes), top to bottom: [(text, confidence)]."""
    a = np.frombuffer(rgb, np.uint8).reshape(h, w, 3)
    return [rec.line(np.ascontiguousarray(a[y0:y1, x0:x1])) for y0, y1, x0, x1 in lines_of(a)]
