"""The leads list as the window gets it: packed into small pieces, kept up to date piece by piece, and saved next to leads.json.
Before, every start built all leads into one 105 MB text and handed it to the window at once: the window stood still for seconds.
Now the window opens with the saved pieces (leads.view) while the leads themselves are still loading, and later only hears what changed."""
import os, json, re, threading, time
import sr_core as C

FMT = 3            # bump when pack() or SKIP changes: an older leads.view is then ignored
SIZE = 1000        # leads per piece
FILE = C.LEADS_FILE + '.view'
_enc = json.JSONEncoder(ensure_ascii=False, separators=(',', ':')).encode
TXT = {'niche', 'search_niche', 'query', 'niche_why', 'country', 'mode', 'tier', 'status', 'email_searched', 'contacts', 'niche_ai', 'first_name', 'website', 'email'}   # the same words over and over: written once per piece
_VID = ('video_id', 'title', 'url', 'thumbnail', 'published', 'views', 'duration')
_P1, _P2 = 'https://yt3.ggpht.com/', '=s800-c-k-c0x00ffffff-no-rj'


def pack(leads):
    """leads (as Api._slim gives them) -> one short text. unpack() in ui.html turns it back into exactly the same leads"""
    words, wi, shapes, si, rows = [], {}, [], {}, []
    def w(s):
        i = wi.get(s)
        if i is None: i = wi[s] = len(words); words.append(s)
        return i
    for l in leads:
        k = tuple(l); n = si.get(k)
        if n is None: n = si[k] = len(shapes); shapes.append(k)
        row = [n]; cid = l.get('channel_id')
        for key, v in l.items():
            if key in TXT: v = w(v) if v.__class__ is str else [v]
            elif key == 'id': v = 0 if v == cid and 'channel_id' in l else [v]
            elif key == 'url': v = 0 if v.__class__ is str and l.get('handle') and v == 'https://www.youtube.com/' + str(l['handle']) else [v]
            elif key == 'photo': v = v[len(_P1):-len(_P2)] if v.__class__ is str and v.startswith(_P1) and v.endswith(_P2) and len(v) >= len(_P1) + len(_P2) else [v]
            elif key == 'reasons': v = [w(x) for x in v] if v.__class__ is list and all(x.__class__ is str for x in v) else {'v': v}
            elif key == 'latest_video':
                i = v.get('video_id') if v.__class__ is dict else None
                if i and tuple(v) == _VID and v['url'] == f'https://www.youtube.com/watch?v={i}' and v['thumbnail'] == f'https://i.ytimg.com/vi/{i}/mqdefault.jpg': v = [i, v['title'], v['published'], v['views'], v['duration']]
                else: v = {'v': v}
            row.append(v)
        rows.append(row)
    return _enc({'w': words, 's': shapes, 'r': rows})


class Pieces:
    """the packed pieces in memory. refresh() packs again only the ones with a changed lead"""
    def __init__(self, slim): self.slim = slim; self.lk = threading.Lock(); self.P = []; self.at = {}; self.ver = None
    def refresh(self, nap=0):
        """-> (version, [text])"""
        with self.lk:
            with C._lock:
                L = C.leads_ro(); v = C._RO_N[0]; ch = C.changes(self.ver) if self.ver is not None else None; idx = C._index(); L = list(L) if ch is None else None
            if ch is None:
                self.P = []; self.at = {}; todo = range(0, len(L), SIZE)
                for i in todo:
                    part = [l['channel_id'] for l in L[i:i + SIZE]]; n = len(self.P); self.P.append([part, None])
                    for c in part: self.at[c] = n
            else:
                add, bad = [], set()
                for c in ch[0]:
                    n = self.at.get(c)
                    if n is None: add.append(c)
                    else: bad.add(n)
                gone = {}
                for c in ch[1]:
                    n = self.at.pop(c, None)
                    if n is not None: gone.setdefault(n, set()).add(c)
                for n, g in gone.items(): self.P[n][0] = [c for c in self.P[n][0] if c not in g]; bad.add(n)
                for c in add:
                    if not self.P or len(self.P[-1][0]) >= SIZE: self.P.append([[], None])
                    n = len(self.P) - 1; self.P[n][0].append(c); self.at[c] = n; bad.add(n)
                for n in bad: self.P[n][1] = None
            for p in self.P:
                if p[1] is None:
                    p[1] = pack([self.slim(l) for l in map(idx.get, p[0]) if l is not None])
                    if nap: time.sleep(nap)
            self.ver = v
            return v, [p[1] for p in self.P]


def save(pieces, key, state, order):
    """next to leads.json, with that file's exact time and size: a view that doesn't belong to it is never shown"""
    tmp = FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', errors='surrogatepass', newline='\n') as f:
        f.write(json.dumps({'fmt': FMT, 'key': key, 'n': len(pieces), 'state': state, 'cids': order}) + '\n')
        for p in pieces: f.write(p + '\n')
        f.write('end\n')
    C.swap(tmp, FILE)

def load():
    """the saved view, or None when it isn't the one of today's leads.json"""
    try:
        k = C._disk_key()
        with open(FILE, encoding='utf-8', errors='surrogatepass', newline='\n') as f:
            h = json.loads(f.readline())
            if not k or h.get('fmt') != FMT or tuple(h.get('key') or ()) != k: return None
            t = f.read().split('\n')
        if len(t) != h['n'] + 2 or t[-2] != 'end': return None
        h['pieces'] = t[:h['n']]; return h
    except Exception: return None
