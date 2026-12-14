"""The OCR process: started by ppocr.py with the Alpine 3.23 Python, it answers requests on stdin/stdout.
Request: 12 bytes (width, height, length as big-endian uint32) + RGB bytes. Answer: one JSON line
{"lines": [[text, confidence], ...]} or {"error": "..."}. A zero-size request ends it."""
import json, os, struct, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rec as R


def main():
    model, dic = sys.argv[1], sys.argv[2]
    r = R.Rec(model, dic, threads=int(os.environ.get('OCR_THREADS', '2')))
    inp, out = sys.stdin.buffer, sys.stdout
    out.write(json.dumps({'ready': True}) + '\n'); out.flush()
    while True:
        head = inp.read(12)
        if len(head) < 12:
            return
        w, h, n = struct.unpack('>III', head)
        if n == 0:
            return
        data = inp.read(n)
        try:
            if len(data) != n or n != w * h * 3:
                raise ValueError(f'bad request {w}x{h} {n}/{len(data)} bytes')
            res = {'lines': [[t, round(c, 3)] for t, c in R.read(r, data, w, h)]}
        except Exception as e:
            res = {'error': repr(e)}
        out.write(json.dumps(res, ensure_ascii=False) + '\n'); out.flush()


if __name__ == '__main__':
    main()
