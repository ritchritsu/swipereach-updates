"""Deep research (the course's "7-minute research"), done for you in about a minute.

For one lead: their 3 newest, 3 most popular and 3 oldest long-form videos. Reads the captions of all 9 (with timestamps,
side by side), plus the viewer comments on the newest one (people write "3:12 lol" about the moments they loved).
One Sonnet call turns that into a research brief: what they're great at, weak spots, how the channel changed from the
old videos to now, how they make money, and the one moment worth naming in the email (with its time).
The brief is saved on the lead (it's reused until they upload again or it's 14 days old) and the "Deep research" email
style writes from it.

Why one Sonnet call over raw caption excerpts instead of 9 Haiku summaries first: the email needs ONE exact moment with
its time. Summaries throw exact moments away, and 9 extra calls would take longer. ~6-8k tokens in, one answer out."""
import os, re, json, time, threading, random
from concurrent.futures import ThreadPoolExecutor
import sr_core as C, sr_compose as X

class CaptionsBlocked(RuntimeError):
    """YouTube refuses caption reads for now: wait, never write an email from titles alone"""
VER = 9   # 9: 'points' (the main email since 26 Dec: their best point comes late). 6: 'winner' fields (one strength the hits share, checked 2 of 3 popular / 2 of 3 recent, X vs Y seconds). 5: 5: groups compared with measured numbers + one checkable observation + 3 spots. 4: 4: per-video notes + call prep. 3: journey, curiosity_line, value_rating (older briefs are redone when used)
CAPTION_BUDGET = 150   # seconds for all caption reads together
MAX_AGE = 14 * 86400
_LOCKS = {}; _LK = threading.Lock()
def _lock(cid):
    with _LK: return _LOCKS.setdefault(cid, threading.Lock())

_CAPS = threading.Semaphore(1)   # one lead's captions at a time (YouTube blocks bursts), also when you press Research while one is being prepared
_FRESH = {}   # cid -> (finished, result): a second caller that waited for the same lead gets that result instead of a second run

def _cache_dir():
    d = os.path.join(C.DATA, 'research'); os.makedirs(d, exist_ok=True); return d

def ts(sec):
    sec = int(sec or 0); return f'{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}' if sec >= 3600 else f'{sec // 60}:{sec % 60:02d}'

# ---------- 1. the channel's uploads (titles, views, length, date) ----------
def uploads(cid, max_pages=10):
    """up to 500 most recent uploads with views/length/date. ~2 quota units per 50 videos. Cached for a day."""
    f = os.path.join(_cache_dir(), cid + '_uploads.json')
    try:
        d = json.load(open(f, encoding='utf-8'))
        if time.time() - d['at'] < 86400: return d['vids']
    except Exception: pass
    L = C.ls(); ids = []; tok = None
    def details(chunk):   # one videos.list call for up to 50 ids
        vr = L.execute_with_rotation(lambda yt, c=chunk: yt.videos().list(part='snippet,statistics,contentDetails,liveStreamingDetails', id=','.join(c)).execute(), 1) or {}
        out = []
        for v in vr.get('items', []):
            sn = v.get('snippet', {}); dur = L.parse_duration(v.get('contentDetails', {}).get('duration', 'PT0S'))
            if sn.get('liveBroadcastContent', 'none') in ('live', 'upcoming'): continue
            out.append({'id': v['id'], 'title': sn.get('title', ''), 'published': (sn.get('publishedAt') or '')[:10], 'views': int(v.get('statistics', {}).get('viewCount', 0) or 0),
                        'dur': int(dur or 0), 'desc': (sn.get('description') or '')[:400], 'live': bool(v.get('liveStreamingDetails')) and int(dur or 0) >= 1800})   # a recorded live stream (a premiere is a normal video: shorter)
        return out
    # pages come one after another (page tokens), but each page's details are fetched while the next page loads: ~2x faster
    ex = ThreadPoolExecutor(max_workers=4); futs = []
    try:
        for _ in range(max_pages):
            kw = dict(part='contentDetails', playlistId='UU' + cid[2:], maxResults=50)
            if tok: kw['pageToken'] = tok
            try: pr = L.execute_with_rotation(lambda yt, kw=kw: yt.playlistItems().list(**kw).execute(), 1) or {}
            except Exception as e:
                if ids: break   # keep what we have
                raise RuntimeError(_yt_err(e))
            page = [i['contentDetails']['videoId'] for i in pr.get('items', []) if i.get('contentDetails', {}).get('videoId')]
            ids += page
            if page: futs.append(ex.submit(details, page))
            tok = pr.get('nextPageToken')
            if not tok: break
        vids = []
        for f in futs:
            try: vids += f.result()
            except Exception as e:
                if vids: break
                raise RuntimeError(_yt_err(e))
    finally: ex.shutdown(wait=False)
    vids.sort(key=lambda v: v['published'], reverse=True)
    try: C.write_text(f, json.dumps({'at': time.time(), 'vids': vids}))
    except Exception: pass
    return vids

class Offline(RuntimeError): pass   # no internet, or YouTube too slow to answer
def _yt_err(e):
    m = str(e)
    if re.search(r'quota|exceeded|dailyLimit|all keys', m, re.I): return "YouTube's daily limit is used up on all your keys, so research can't list their videos until it resets"
    if re.search(r'playlistNotFound|404|not found', m, re.I): return 'This channel has no public videos (or it was deleted)'
    if re.search(r'timed? ?out|connection|network|resolv|find the server|getaddrinfo', m, re.I): return "Couldn't reach YouTube (internet?)"
    return 'YouTube error: ' + m[:150]

def _day(d):
    import datetime
    try: return datetime.date.fromisoformat(str(d)[:10]).toordinal()
    except Exception: return 0
def pick(vids):
    """3 newest, 3 most popular, 3 oldest long-form videos (no Shorts), never the same video twice"""
    lf = [v for v in vids if v['dur'] >= 180] or [v for v in vids if v['dur'] > 60] or list(vids)
    out, used = [], set()
    def take(label, seq):
        n = 0
        for v in seq:
            if n == 3: break
            if v['id'] in used: continue
            used.add(v['id']); out.append(dict(v, group=label)); n += 1
    # "it takes longer to get going" is unfair about a 2-hour live stream: their newest edited videos count, when there is one from the last 60 days or so
    ed_ = [v for v in lf if not v.get('live')]; top = max((v['published'] for v in lf), default='')
    if ed_ and top and (_day(top) - _day(max(v['published'] for v in ed_))) <= 60: lf = ed_
    take('newest', sorted(lf, key=lambda v: v['published'], reverse=True))
    take('most popular', sorted(lf, key=lambda v: v['views'], reverse=True))
    take('oldest', sorted(lf, key=lambda v: v['published']))
    return out

# ---------- 2. captions with timestamps ----------
_BLOCKED = [0.0]   # YouTube refused caption reads (too many requests): a full stop for 3 hours (then 6, then 12 when it refuses again within a day)
_STRIKES = [0]
def _capday(k=None, n=1):
    """how many captions were read today and how often YouTube said stop: that is how SwipeReach learns what the limit allows. Also remembers a running limit over a restart"""
    f = os.path.join(_cache_dir(), 'caption_days.json')
    with _LK:
        try: D = json.load(open(f, encoding='utf-8'))
        except Exception: D = {}
        d = D.setdefault(time.strftime('%Y-%m-%d'), {})
        if k:
            d[k] = d.get(k, 0) + n; D['until'] = _BLOCKED[0]; D['strikes'] = _STRIKES[0]
            for x in sorted(x for x in D if x[:2] == '20')[:-30]: D.pop(x)
            try: C.write_text(f, json.dumps(D))
            except Exception: pass
        return dict(d, until=D.get('until') or 0, strikes=D.get('strikes') or 0)
def load_block():
    """at the start: a limit that was running when the app closed still counts"""
    d = _capday()
    if d['until'] < time.time() + 13 * 3600: _BLOCKED[0] = d['until']
    if time.time() - d['until'] < 86400: _STRIKES[0] = d['strikes']   # said no within the last day: the next no counts as another one
def blocked_for():
    """seconds until captions may be read again (0 = now): YouTube said no, or today's own maximum is reached"""
    s = max(0, int(_BLOCKED[0] - time.time()))
    if day_full(): t = time.localtime(); s = max(s, 86400 - t.tm_hour * 3600 - t.tm_min * 60 - t.tm_sec + 60)
    return s
def _block():
    if time.time() < _BLOCKED[0]: return   # reads running side by side are refused together: that's one strike
    if time.time() - _BLOCKED[0] > 86400: _STRIKES[0] = 0
    _BLOCKED[0] = time.time() + 3 * 3600 * 2 ** min(_STRIKES[0], 2); _STRIKES[0] += 1; _capday('limit')
def no_reads(): return not C.yt_auto() or blocked_for() > 0
PASTE_MSG = "SwipeReach doesn't read YouTube by itself any more, so YouTube has no reason to limit you. Open one of the videos below, press your copy button there, and it writes from that. Or add a free Google key in Setup, then it needs only this one press"
def blocked_msg():
    if not C.yt_auto(): return PASTE_MSG
    s = blocked_for(); t = time.localtime(time.time() + s + 60); at = ('tomorrow at about ' if t.tm_yday != time.localtime().tm_yday else 'at about ') + time.strftime('%H:%M', t)
    if day_full() and time.time() >= _BLOCKED[0]: return f"SwipeReach has read {READ_DAY} videos today and stops there, so YouTube doesn't start refusing. It goes on tomorrow"
    return "YouTube is limiting caption reads right now, so SwipeReach leaves it alone and this lead's videos can't be read yet. Try again " + at
def _conv(fetched):
    out = []
    for s in fetched:
        if isinstance(s, dict): out.append((float(s.get('start') or 0), str(s.get('text') or ''), float(s.get('duration') or 0)))
        else: out.append((float(getattr(s, 'start', 0) or 0), str(getattr(s, 'text', '') or ''), float(getattr(s, 'duration', 0) or 0)))
    return [x for x in out if x[1].strip()]

def _cap_file(video_id): return os.path.join(_cache_dir(), 'cap_' + re.sub(r'[^\w-]', '', str(video_id)) + '.json')
def _cap_load(video_id):
    try: return [tuple(x) for x in json.load(open(_cap_file(video_id), encoding='utf-8'))]
    except Exception: return []
def _cap_save(video_id, segs):
    """captions of a video don't change: read once, never asked for again (a retry after a block carries on where it stopped)"""
    try:
        C.write_text(_cap_file(video_id), json.dumps(segs, ensure_ascii=False))
        d = _cache_dir(); fs = [os.path.join(d, f) for f in os.listdir(d) if f.startswith('cap_')]
        if len(fs) > 1500:
            for f in sorted(fs, key=os.path.getmtime)[:150]: os.remove(f)
    except Exception: pass
_VL = {}
# ---- don't annoy YouTube (Ritch 26 Dec): one read at a time with a pause between, a daily maximum, and a long full stop when it says no
READ_GAP, READ_DAY = 20, 36   # seconds between two reads; reads a day (12 leads). YouTube publishes no number: in Dec 2026 it said stop after 9 to 27 quick ones on some days
_PACE = threading.Lock(); _LASTREAD = [0.0]
def _none_file(): return os.path.join(_cache_dir(), 'caption_none.json')
def _none(video_id, add=False):
    """videos without captions, remembered for 3 days: not asked for again and again"""
    with _LK:
        try: D = json.load(open(_none_file(), encoding='utf-8'))
        except Exception: D = {}
        if add:
            D[video_id] = time.time()
            try: C.write_text(_none_file(), json.dumps({k: t for k, t in D.items() if time.time() - t < 3 * 86400}))
            except Exception: pass
        return time.time() - D.get(video_id, 0) < 3 * 86400
def day_full(): return _capday().get('ask', 0) >= READ_DAY
def segments(video_id, why=None):
    """captions from the PC when we have them, else from YouTube (one read per video, also when two parts of the app want it at once)"""
    got = _cap_load(video_id)
    if got: return got
    with _LK: lk = _VL.setdefault(video_id, threading.Lock())
    with lk:
        got = _cap_load(video_id)
        if got: return got
        if _none(video_id):
            if why is not None: why.append('no captions')
            return []
        w = []; got = _yt_segments(video_id, w)
        if not got and w == ['no captions']: _none(video_id, True)
        if why is not None: why += w
        if got: _cap_save(video_id, got)
        return got
# ---- a transcript Ritch copied from the video's page himself (27 Dec): no request to YouTube at all
_TS = re.compile(r'^\s*((?:\d{1,2}:)?\d{1,3}:\d\d)\s*(.*)$')
_TSLAB = re.compile(r'(?i)^\s*(?:\d+\s*(?:hours?|minutes?|seconds?|hrs?|mins?|secs?)\s*,?\s*(?:and\s+)?)+')
def _nolab(x, t):
    """drops YouTube's spoken time ("1 minute, 5 seconds") in front of a line, only when it is this line's time: "5 minutes in the oven" stays"""
    m = _TSLAB.match(x)
    if not m: return x
    n = sum(int(a) * {'h': 3600, 'm': 60, 's': 1}[u.lower()] for a, u in re.findall(r'(?i)(\d+)\s*([hms])', m.group(0)))
    return x[m.end():] if n == t else x
def parse_paste(text, dur=0):
    """the transcript inside whatever was copied (also the whole page with Ctrl+A) -> [(start, text, duration)]. Chapters, comments and the videos next to it have times too: the longest row of rising times is the transcript"""
    runs, cur, last = [], [], None
    for ln in str(text or '').replace('\r', '').replace('\u00a0', ' ').split('\n'):
        ln = ln.strip()
        if not ln: continue
        m = _TS.match(ln)
        if m:
            t = 0
            for p in m.group(1).split(':'): t = t * 60 + int(p)
            if last is not None and (t < last or t - last > 240): runs.append(cur); cur = []
            cur.append([float(t), [_nolab(m.group(2), t).strip()]]); last = t
        elif cur and len(cur[-1][1]) < 4 and _nolab(ln, cur[-1][0]).strip(): cur[-1][1].append(_nolab(ln, cur[-1][0]))
    runs.append(cur)
    runs = [[(t, re.sub(r'\s+', ' ', ' '.join(x for x in p if x)).strip()[:600]) for t, p in r] for r in runs]
    runs = [[x for x in r if x[1] and not (dur and x[0] > dur + 5)] for r in runs]
    best = max(runs, key=lambda r: sum(len(x[1].split()) for x in r), default=[])
    if len(best) > 1: best[-1] = (best[-1][0], ' '.join(best[-1][1].split()[:40]))   # after the last line comes the rest of the page
    return [(t, x, max(1.0, (best[i + 1][0] if i + 1 < len(best) else t + 4) - t)) for i, (t, x) in enumerate(best)]
def _pasted_file(video_id): return _cap_file(video_id) + '.pasted'
def pasted(video_id): return os.path.exists(_pasted_file(video_id))
def paste(video_id, text, dur=0):
    """saves a pasted transcript like a read one -> {'ok', 'lines', 'until'} or {'error'} in plain words"""
    if not re.fullmatch(r'[\w-]{6,20}', str(video_id or '')): return {'error': "This lead has no video saved to put a transcript on"}
    segs = parse_paste(text, dur); words = sum(len(x[1].split()) for x in segs)
    if len(segs) < 5 or words < 60:
        if len(str(text or '').split()) > 150 and not re.search(r'\d:\d\d', str(text)): return {'error': "The times are missing. In YouTube's transcript box press the three dots, choose Toggle timestamps, and copy it again"}
        return {'error': "I can't find a transcript in that. On the video's page press Show transcript first, then Ctrl+A and Ctrl+C, and paste again"}
    if segs[0][0] > 120: return {'error': f'That starts at {ts(segs[0][0])}. Copy the transcript from the top'}
    if dur and dur > 240 and segs[-1][0] < dur * 0.4: return {'error': f'That only goes to {ts(segs[-1][0])} of {ts(dur)}. It may be cut off, or from another video. Copy the whole transcript'}
    if max(len(str(text)), 1) and re.search(r'watch\?v=', str(text)) is None and dur and re.search(r'(?m)^\s*(\d+:)?\d+:\d\d', str(text)):
        late = [x for x in parse_paste(text) if x[0] > dur + 30]
        if len(late) > 5: return {'error': f'That is longer than this video ({ts(dur)}), so it looks like the transcript of another one'}
    _cap_save(video_id, segs); C.write_text(_pasted_file(video_id), '1')
    return {'ok': True, 'lines': len(segs), 'until': ts(segs[-1][0])}
# ---- the copy button: a bookmark Ritch presses on the video's page. It presses "Show transcript" there, reads what the page shows and copies it.
# It runs only on that press and SwipeReach looks at the clipboard only while a lead's box waits for a transcript ----
CLIP_MARK = 'SwipeReach transcript'
BTN_JS = r"""(async()=>{const D=document,S=ms=>new Promise(r=>setTimeout(r,ms)),A=(s,r)=>[...(r||D).querySelectorAll(s)];
const say=(t,go)=>{let b=D.getElementById('srNote');if(b)b.remove();b=D.createElement(go?'button':'div');b.id='srNote';b.textContent=t;b.style.cssText='position:fixed;z-index:2147483647;top:70px;right:24px;max-width:340px;padding:14px 18px;border:0;border-radius:12px;background:#6d5dfc;color:#fff;font:600 15px/1.4 system-ui,sans-serif;box-shadow:0 8px 30px rgba(0,0,0,.45);text-align:left'+(go?';cursor:pointer':'');if(go)b.onclick=go;D.body.appendChild(b);if(!go)setTimeout(()=>b.remove(),6000)};
const id=/(^|\.)youtube\.com$/.test(location.hostname)&&location.pathname=='/watch'?new URLSearchParams(location.search).get('v'):'';
if(!id)return say('Open a YouTube video first, then press this button');
const read=()=>{for(const [q,tq,xq] of [['transcript-segment-view-model','.ytwTranscriptSegmentViewModelTimestamp','span[role="text"]'],['ytd-transcript-segment-renderer','.segment-timestamp','.segment-text']]){const a=A(q);if(!a.length)continue;
const P=a[0].closest('ytd-engagement-panel-section-list-renderer');
return a.filter(e=>e.closest('ytd-engagement-panel-section-list-renderer')===P).map(e=>{const t=e.querySelector(tq),x=e.querySelector(xq),n=((t&&t.textContent||'').match(/(\d+:)?\d+:\d\d/)||[''])[0];return [n,(x&&x.textContent||'').replace(/\s+/g,' ').trim()]}).filter(r=>r[0]&&r[1])}return []};
let R=read();
if(!R.length){const b=D.querySelector('ytd-video-description-transcript-section-renderer button')||A('button').find(b=>/^(show )?transcript$/i.test((b.getAttribute('aria-label')||b.textContent||'').trim()));
if(!b)return say('I can\'t find a transcript on this video. Wait until the page has loaded and press again, or try another of their videos');
say('Opening the transcript...');b.click();let n=-1;for(let i=0;i<32;i++){await S(300);R=read();if(R.length&&R.length==n)break;n=R.length}}
if(!R.length)return say('The transcript did not open. Press Show transcript under the video, then press this button again');
const sec=t=>t.split(':').reduce((a,b)=>a*60+ +b,0),v=D.querySelector('video');
if(v&&isFinite(v.duration)&&!D.querySelector('.ad-showing')&&sec(R[R.length-1][0])>v.duration+20)return say('That transcript belongs to the video before this one. Reload the page and press again');
const T='SwipeReach transcript\nhttps://www.youtube.com/watch?v='+id+'\n'+R.map(r=>r[0]+'\n'+r[1]).join('\n');
const done=()=>say('Transcript copied. SwipeReach takes it from here');
try{await Promise.race([navigator.clipboard.writeText(T),S(1500).then(()=>{throw 0})]);done()}
catch(e){say('Press here to copy the transcript for SwipeReach',async()=>{try{await navigator.clipboard.writeText(T);done()}catch(e){say('Your browser did not allow the copy. Use Ctrl+A and Ctrl+C on this page')}})}})()"""
def button_page():
    """the page with the button to drag to the bookmarks bar -> its path"""
    import html, urllib.parse
    href = 'javascript:' + urllib.parse.quote('void ' + BTN_JS.replace('\n', ' '), safe="~()*!.'-_")
    p = os.path.join(C.DATA, 'copy-button.html'); os.makedirs(C.DATA, exist_ok=True)
    C.write_text(p, f"""<!doctype html><meta charset="utf-8"><title>SwipeReach copy button</title>
<style>body{{background:#0f1116;color:#e9ebf1;font:17px/1.6 system-ui,"Segoe UI",sans-serif;max-width:640px;margin:8vh auto;padding:0 24px}}h1{{font-size:28px;line-height:1.2}}
a.b{{display:inline-block;background:#6d5dfc;color:#fff;font-weight:600;padding:12px 22px;border-radius:10px;text-decoration:none;cursor:grab;margin:14px 0 20px}}li{{margin:8px 0}}p.s{{color:#a5abba;font-size:15px}}kbd{{background:#22252e;border-radius:5px;padding:2px 7px}}</style>
<h1>Add the copy button to this browser</h1>
<ol><li>Press <kbd>Ctrl</kbd> <kbd>Shift</kbd> <kbd>B</kbd> if you don't see your bookmarks bar.</li><li>Drag this button up to the bar and drop it there:</li></ol>
<a class="b" href="{html.escape(href, quote=True)}" onclick="event.preventDefault();document.getElementById('m').textContent='Drag it to the bookmarks bar, a click here does nothing.'">Copy for SwipeReach</a><p class="s" id="m"></p>
<ol start="3"><li>In SwipeReach press <b>Open the video</b> on a lead. When the video is open, press the button in the bar.</li></ol>
<p class="s">You only do this once. The button works only when you press it: it opens the transcript of the video you have open and copies it.</p>""")
    return p
_CLIP = {'cid': None, 'seq': None}
def clip_seq():
    """Windows counts every copy: tells if something new was copied without looking at it"""
    try: import ctypes; return ctypes.windll.user32.GetClipboardSequenceNumber()
    except Exception: return None
def clip_text():
    """the text on the clipboard, None when another program is using it right now"""
    import ctypes; u, k = ctypes.WinDLL('user32'), ctypes.WinDLL('kernel32'); P = ctypes.c_void_p
    u.OpenClipboard.argtypes = [P]; u.GetClipboardData.argtypes = [ctypes.c_uint]; u.GetClipboardData.restype = P
    k.GlobalLock.argtypes = [P]; k.GlobalLock.restype = P; k.GlobalUnlock.argtypes = [P]; k.GlobalSize.argtypes = [P]; k.GlobalSize.restype = ctypes.c_size_t
    if not u.OpenClipboard(None): return None
    try:
        h = u.GetClipboardData(13)   # plain text; a picture or files give nothing
        if not h or k.GlobalSize(h) > 6_000_000: return ''
        q = k.GlobalLock(h)
        if not q: return ''
        try: return ctypes.wstring_at(q, k.GlobalSize(h) // 2).split('\0', 1)[0]
        finally: k.GlobalUnlock(h)
    finally: u.CloseClipboard()
def clip_wait(cid):
    """a lead's box starts waiting: only what is copied after this counts"""
    _CLIP.update(cid=cid, seq=clip_seq()); return _CLIP['seq'] is not None
def clip_match(text, vids):
    """which of the lead's videos a copied text is the transcript of -> {'vid'} | {'other'} | {}. Anything that is no transcript is left alone"""
    t = str(text or '')
    if t.startswith(CLIP_MARK):
        m = re.search(r'watch\?v=([\w-]{6,20})', t[:200]); i = m.group(1) if m else ''
        return {'vid': i} if any(v['id'] == i for v in vids) else {'other': True}
    if len(t) < 400 or len(re.findall(r'\d:\d\d', t)) < 5: return {}
    flat = re.sub(r'\s+', ' ', t[:200000])   # the whole page, copied by hand: it has the title of the video on it, above the transcript
    w = [(flat.find(re.sub(r'\s+', ' ', v['title']).strip()), v) for v in vids if len(v.get('title') or '') > 5]; w = [x for x in w if x[0] >= 0]
    if not w: return {}
    v = min(w, key=lambda x: x[0])[1]
    return {'vid': v['id']} if len(parse_paste(t, v.get('dur') or 0)) >= 5 else {}
def clip_look(cid, vids):
    if _CLIP['cid'] != cid: return {'stop': True}
    q = clip_seq()
    if q is None: return {'stop': True}
    if q == _CLIP['seq']: return {}
    t = clip_text()
    if t is None: return {}
    _CLIP['seq'] = q; r = clip_match(t, vids)
    if r.get('vid'): r['text'] = t
    return r
# ---- Google's own AI (Gemini API) listens to the video: Google takes public YouTube links there, so nothing on this PC reads YouTube (27 Dec).
# Only the video's link and the question are sent, never anything about the lead. docs: ai.google.dev/gemini-api/docs/generate-content/video-understanding ----
GEM_MODELS = ['gemini-3.5-flash-lite', 'gemini-3.8-flash', 'gemini-3.6-flash']   # free tier and they take video. Lite first: 5 seconds a video, and against real captions every line was right and about 1 second off (27 Dec); the others were overloaded
GEM_URL = 'https://generativelanguage.googleapis.com/v1beta/models/'
GEM_LEN, GEM_CLIP, GEM_DAY = 360, 60, 7.5 * 3600   # the first 6 minutes are enough (a point has to come in the first 5), in clips of a minute: in one long piece its times ran up to 3 minutes off, in clips about 1 second (checked with real captions 27 Dec); Google allows 8 hours of video a day for free
_GEML = threading.Lock(); _GEMBAD = set()
class GemError(RuntimeError):
    def __init__(self, msg, kind=''): super().__init__(msg); self.kind = kind
def gem_key(): return str(C.load_settings().get('gemini_key') or '').strip()
def gem_on(): return bool(gem_key())
def _gem_day(add=0, off=None):
    """seconds of video listened to today and until when Google said stop. Google's day starts at midnight in California"""
    f = os.path.join(_cache_dir(), 'gem_days.json'); day = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 8 * 3600))
    with _LK:
        try: D = json.load(open(f, encoding='utf-8'))
        except Exception: D = {}
        if D.get('day') != day: D = {'day': day, 'sec': 0, 'n': 0, 'off': []}
        if add: D['sec'] += add; D['n'] += 1
        if off and off not in D['off']: D['off'].append(off)
        if add or off:
            try: C.write_text(f, json.dumps(D))
            except Exception: pass
        return D
def _gem_again():
    n = 86400 - (time.time() - 8 * 3600) % 86400; t = time.localtime(time.time() + n + 300)
    return ('tomorrow' if t.tm_yday != time.localtime().tm_yday else 'today') + ' at about ' + time.strftime('%H:%M', t)
def gem_full():
    D = _gem_day(); return D['sec'] >= GEM_DAY or all(m in D['off'] for m in GEM_MODELS)
def _gem_http(model, body, timeout=60):
    import urllib.request
    q = urllib.request.Request(GEM_URL + model + ':generateContent', json.dumps(body).encode(), {'Content-Type': 'application/json', 'x-goog-api-key': gem_key()})
    with urllib.request.urlopen(q, timeout=timeout) as r: return json.loads(r.read().decode('utf-8', 'replace'))
def _gem_ask(video_id, ask, a, b, out=9000, clip=0):
    """one question about seconds a to b of a public video -> the answer. GemError in plain words when it can't"""
    import urllib.error
    if gem_full(): raise GemError(f"Google's free limit for listening to videos is used up for today. It works again {_gem_again()}", 'day')
    def part(x, y): return {'fileData': {'fileUri': 'https://www.youtube.com/watch?v=' + video_id}, 'videoMetadata': dict({'fps': 0.2, 'endOffset': f'{int(y)}s'}, **({'startOffset': f'{int(x)}s'} if x else {}))}
    P = [part(a, b)] if not clip else [q for n, x in enumerate(range(int(a), int(b), clip)) for q in ({'text': f'CLIP {n + 1}'}, part(x, min(x + clip, b)))]
    body = {'contents': [{'role': 'user', 'parts': P + [{'text': ask}]}],
            'generationConfig': {'mediaResolution': 'MEDIA_RESOLUTION_LOW', 'maxOutputTokens': out, 'thinkingConfig': {'thinkingLevel': 'LOW'}}}
    last = None
    for m in [m for m in GEM_MODELS if m not in _gem_day()['off']]:
        for go in (0, 1):
            try:
                r = _gem_http(m, body); _gem_day(add=max(1, int(b - a)))
                c = (r.get('candidates') or [{}])[0]; fin = c.get('finishReason') or (r.get('promptFeedback') or {}).get('blockReason') or ''
                txt = ''.join(x.get('text') or '' for x in ((c.get('content') or {}).get('parts') or []) if not x.get('thought'))
                if fin not in ('STOP', 'MAX_TOKENS') or not txt.strip():
                    _rlog(f'gemini {m}: no answer for {video_id} ({fin})'); raise GemError("Google's AI didn't want to write down this video", 'video')
                return txt
            except urllib.error.HTTPError as e:
                try: t = e.read().decode('utf-8', 'replace')
                except Exception: t = ''
                _rlog(f'gemini {m}: {e.code} {re.sub(chr(10), " ", t)[:300]}')
                if 'API_KEY' in t or e.code == 401: raise GemError("Google didn't accept your Gemini key. Check it in Setup, under Emails", 'key')
                if e.code == 429:
                    w = re.search(r'"retryDelay":\s*"(\d+)', t); w = int(w.group(1)) + 2 if w else 35
                    if 'PerDay' in t or go or w > 65: 
                        if 'PerDay' in t: _gem_day(off=m)
                        last = GemError(f"Google's free limit for listening to videos is used up for today. It works again {_gem_again()}" if 'PerDay' in t else "Google's AI has had too many questions in the last minutes. Try again in a few minutes", 'day' if 'PerDay' in t else 'busy'); break
                    time.sleep(w); continue
                if e.code == 404: last = GemError("Google changed its AI models, SwipeReach needs an update for this", 'model'); break
                if e.code >= 500:
                    last = GemError("Google's AI is busy right now. Try again in a few minutes", 'busy')
                    if go: break
                    time.sleep(4); continue
                if e.code == 403 and re.search(r'SERVICE_DISABLED|has not been used|billing|location', t, re.I): raise GemError("Google doesn't let this key use Gemini yet. Make a new key at aistudio.google.com/apikey", 'key')
                raise GemError("Google's AI can't open this video", 'video')   # private, unlisted, age limit, live
            except GemError: raise
            except (OSError, ValueError) as e:
                _rlog(f'gemini {m}: {type(e).__name__}'); last = GemError("Couldn't reach Google's AI. Check your internet and try again", 'offline')
                if go or 'timed out' in str(e): break
                time.sleep(2)
    raise last or GemError(f"Google's free limit for listening to videos is used up for today. It works again {_gem_again()}", 'day')
GEM_ASK = """These are clips of one video, in order. For every clip, listen and write down what is said in it.
Start every clip with a line "CLIP 1", "CLIP 2" and so on. Then one line for about every 8 seconds:
M:SS the words
M:SS is counted from the start of that clip, so it begins again at 0:00 in every clip and never goes past 1:00. Write the words exactly as they are spoken, never a summary and never something you only expect them to say. If they speak another language, translate it to English. Leave out music, sounds and text on the screen. If nobody speaks in a clip, write NO SPEECH under its line."""
GEM_ONE = """Listen to this clip of a video and write down what is said, from the first word on. One line for about every 8 seconds, in this form and nothing else:
M:SS the words
M:SS is counted from the start of the clip, which is one minute long. Write the words exactly as they are spoken, never a summary and never something you only expect them to say. If they speak another language, translate it to English. Leave out music, sounds and text on the screen. If nobody speaks, answer only NO SPEECH."""
def gem_clip(block, n):
    """the lines of clip n -> [(seconds in the video, words)], [] when nobody speaks, None when its times can't be right.
    It counts from the start of the clip or of the whole video, whatever we ask"""
    K = []; a = n * GEM_CLIP
    for m in re.finditer(r'(?m)^[\s*\-\[(]*((?:\d{1,2}:)?\d{1,3}:\d\d)(?:\.\d+)?[\])*:\s\-]*(.+)$', block):
        t = 0
        for x in m.group(1).split(':'): t = t * 60 + int(x)
        w = re.sub(r'\s+', ' ', m.group(2)).strip(' *')
        if w and not re.match(r'\W*NO SPEECH', w, re.I): K.append((float(t), w[:600]))
    if not K: return [] if re.search('NO SPEECH', block, re.I) else None
    if a and K[0][0] < a - 5: K = [(t + a, w) for t, w in K]
    if K[0][0] < a - 5 or K[-1][0] > a + GEM_CLIP + 5 or any(y[0] < x[0] for x, y in zip(K, K[1:])): return None   # ran back or past the end of the clip: its times drifted
    return K
def gem_clips(txt):
    B = re.split(r'(?mi)^\W*CLIP\s*(\d+)\b.*$', str(txt or ''))
    return {int(k) - 1: gem_clip(b, int(k) - 1) for k, b in zip(B[1::2], B[2::2])}
def gem_join(D, end):
    """all clips -> [(start, words, seconds)], [] when it can't be a real transcript of this stretch"""
    L = [x for n in sorted(D) for x in D[n] or []]
    L = [x for i, x in enumerate(L) if not i or x[0] >= L[i - 1][0]]
    if len(L) < 5 or L[-1][0] > end + 8 or L[0][0] > 120 or L[-1][0] < end * 0.6: return []
    n = sum(len(x[1].split()) for x in L)
    if not 35 <= n / max(L[-1][0] / 60, 0.5) <= 280 or len({x[1].lower() for x in L}) < len(L) * 0.6: return []   # nobody talks that fast or slow, or it got stuck repeating
    return [(t, x, max(1.0, (L[i + 1][0] if i + 1 < len(L) else t + 6) - t)) for i, (t, x) in enumerate(L)]
def gem_fits(segs, title, desc=''):
    """checked with YouTube's own title and description: a transcript that shares nothing with them is of something else"""
    W = lambda x: {w[:-1] if w.endswith('s') else w for w in re.findall(r"[a-z]{4,}", re.sub(r'https?://\S+', ' ', str(x or '').lower())) if w not in _STOP}
    a = W(title) | W(str(desc or '')[:600]); return len(a) < 3 or bool(a & W(' '.join(s[1] for s in segs)))
def _gem_file(video_id): return _cap_file(video_id) + '.gem'
def gem_heard(video_id): return bool(video_id) and os.path.exists(_gem_file(video_id)) and not pasted(video_id)
def gem_read(v):
    """listens to one video and saves what is said like a read one. True, or GemError"""
    end = min(v.get('dur') or GEM_LEN, GEM_LEN)
    with _GEML:
        if _cap_load(v['id']): return True
        t0 = time.time()
        N = range(len(range(0, int(end), GEM_CLIP))); txt = _gem_ask(v['id'], GEM_ASK, 0, end, clip=GEM_CLIP); D = gem_clips(txt); again = [n for n in N if D.get(n) is None]
        if again: _rlog(f"gemini: {v['id']} asked again for clip {', '.join(str(n + 1) for n in again)}")
        for n in again:   # the times ran off in this minute: asked for on its own, that goes right nearly always
            D[n] = gem_clip(_gem_ask(v['id'], GEM_ONE, n * GEM_CLIP, min((n + 1) * GEM_CLIP, end), 3000), n)
        segs = gem_join(D, end) if all(D.get(n) is not None for n in N) else []
        if segs and not gem_fits(segs, v.get('title'), v.get('desc')): segs = []
        if not segs:
            _none(v['id'], True); _rlog(f"gemini: answer not usable for {v['id']} ({len(txt)} characters)"); raise GemError("Google's AI couldn't write down this video well enough to trust it", 'video')
        _cap_save(v['id'], segs); C.write_text(_gem_file(v['id']), '1'); _rlog(f"gemini: heard {v['id']}, {len(segs)} lines in {time.time() - t0:.0f} s"); return True
def gem_left(cid):
    """their newest videos nobody has listened to yet"""
    P = pick(uploads(cid)); I = ask_ids(P); return [v for v in P if v['id'] in I and not v.get('live') and not _cap_load(v['id']) and not _none(v['id'])]
def gem_lead(cid, log=lambda m: None):
    """one of the lead's newest videos, the first that works (two tries at most)"""
    err = GemError("Google's AI couldn't use any of their newest videos", 'video')
    for v in gem_left(cid)[:2]:
        log("Google's AI is listening to their video…")
        try: return gem_read(v)
        except GemError as e:
            err = e
            if e.kind != 'video': break
    raise err
def gem_again(video_id, sec, segs):
    """listens a second time, only to the moment the email is about and without saying what to expect -> True (same words), False (other words), None (couldn't)"""
    a = max(0, int(sec) - 6)   # a narrow look: a time that is more than about 10 seconds off doesn't pass
    try: txt = _gem_ask(video_id, 'Write down exactly what is said here, word for word, without times or comments. If they speak another language, translate it to English. If nobody speaks, answer only NO SPEECH.', a, int(sec) + 16, 1500)
    except GemError: return None
    want = _content(' '.join(x[1] for x in segs if sec - 1 <= x[0] <= sec + 7)); return len(want & _content(txt)) >= max(2, len(want) * 0.4)
def gem_test():
    """does the key work? Asks only for the model's name: no video, nothing counted"""
    import urllib.request, urllib.error
    try:
        with urllib.request.urlopen(urllib.request.Request(GEM_URL + GEM_MODELS[0], headers={'x-goog-api-key': gem_key()}), timeout=20) as r: r.read()
        return {'ok': True}
    except urllib.error.HTTPError as e: return {'error': "Google didn't accept this key. Copy it again from aistudio.google.com/apikey" if e.code in (400, 401, 403) else f'Google answered {e.code}, try again in a few minutes'}
    except Exception: return {'error': "Couldn't reach Google. Check your internet"}
def targets(cid):
    """their 3 newest videos, the ones an email can be about (YouTube's official API, one day old at most)"""
    P = pick(uploads(cid)); I = ask_ids(P)
    return [{'id': v['id'], 'title': v['title'], 'dur': v['dur'], 'len': ts(v['dur']), 'have': bool(_cap_load(v['id']))} for v in P if v['id'] in I]
def have_any(cid, latest=''):
    """is there anything read or pasted for this lead already? Asks nobody"""
    if latest and _cap_load(latest): return True
    try: vids = json.load(open(os.path.join(_cache_dir(), cid + '_uploads.json'), encoding='utf-8'))['vids']
    except Exception: return False
    return any(_cap_load(i) for i in ask_ids(pick(vids)))
def _yt_segments(video_id, why=None):
    """[(start_seconds, text, duration)] from YouTube's captions, [] if there are none.
    English first (their own captions, then YouTube's automatic ones); a channel in another language gets its captions
    translated to English by YouTube. Members-only, private, age-restricted or captions-off videos just return [].
    why (a list) collects the reason a video had no captions, so the panel can say it plainly."""
    if no_reads():
        if why is not None: why.append('blocked')
        return []
    try:
        X.ensure('youtube_transcript_api'); from youtube_transcript_api import YouTubeTranscriptApi as Y
    except Exception:
        if why is not None: why.append('no caption reader')
        return []
    langs = ['en', 'en-US', 'en-GB', 'en-CA', 'en-AU']
    with _PACE:
        time.sleep(max(0, min(READ_GAP * 2, _LASTREAD[0] + READ_GAP + random.random() * READ_GAP / 2 - time.time()))); _LASTREAD[0] = time.time()
        if blocked_for():   # it said no, or the day filled up, while this one waited its turn
            if why is not None: why.append('blocked')
            return []
        _capday('ask'); return _ask_captions(Y, video_id, langs, why)
def _ask_captions(Y, video_id, langs, why):
    try:
        try: tl = Y().list(video_id)                 # v1.x
        except (AttributeError, TypeError): tl = Y.list_transcripts(video_id)   # v0.6
        try: t = tl.find_transcript(langs)          # their own English captions first, then automatic ones
        except Exception:
            t = next(iter(tl), None)
            if t is None:
                if why is not None: why.append('no captions')
                return []
            if getattr(t, 'is_translatable', False) and not str(getattr(t, 'language_code', '')).startswith('en'):
                try: t = t.translate('en')
                except Exception: pass
        out = _conv(t.fetch()); _capday('read')
        return out
    except Exception as e:
        n = type(e).__name__; m = str(e)
        if n in ('RequestBlocked', 'IpBlocked', 'TooManyRequests', 'YouTubeRequestFailed') or re.search(r'429|too many requests|blocked', m, re.I):
            _block(); n = 'blocked'
        elif isinstance(e, (OSError, TimeoutError)) or re.search(r'getaddrinfo|name resolution|max retries|timed? ?out|connection', m, re.I): n = 'offline'
        elif n in ('TranscriptsDisabled', 'NoTranscriptFound', 'NoTranscriptAvailable'): n = 'no captions'
        elif n in ('VideoUnavailable', 'VideoUnplayable', 'AgeRestricted', 'InvalidVideoId', 'PoTokenRequired'): n = 'video unavailable'
        if why is not None: why.append(n)
        return []

def excerpt(segs, budget=1900, open_s=150, fracs=(0.3, 0.55, 0.8), win=45, open_share=0.5):
    """the opening (where viewers decide to stay) + short windows spread through the video, each line stamped [m:ss]"""
    if not segs: return ''
    end = segs[-1][0] or 1
    clean = lambda t: re.sub(r'\s+', ' ', re.sub(r'\[[^\]]{0,30}\]|>>', ' ', t)).strip()
    def window(a, b, cap):
        lines, cur, cur_t = [], [], None
        for s, t, *_ in segs:
            if s < a or s > b: continue
            if cur_t is None: cur_t = s
            cur.append(clean(t))
            if s - cur_t >= 12: lines.append(f'[{ts(cur_t)}] ' + ' '.join(cur)); cur, cur_t = [], None
        if cur: lines.append(f'[{ts(cur_t)}] ' + ' '.join(cur))
        txt = '\n'.join(x for x in lines if x.strip())
        return txt[:cap]
    parts = ['OPENING:\n' + window(0, open_s, int(budget * open_share))]
    for frac in fracs:
        a = end * frac
        if a > open_s: parts.append(f'AROUND {ts(a)}:\n' + window(a, a + win, int(budget * (1 - open_share) / len(fracs))))
    return '\n'.join(parts)

def long_excerpt(segs):
    """what free Claude reads instead of the app's AI: the first 4 minutes word for word, then a minute at 25/45/65/85%
    (about 6,000 characters a video, so all 9 fit in one paste without eating a free plan's limit)"""
    return excerpt(segs, 6000, 240, (0.25, 0.45, 0.65, 0.85), 60, 0.6)

def viewer_moments(video_id, n=60):
    """top comments on a video that mention a time ('3:12 had me dying'): the moments viewers loved. 1 quota unit."""
    try:
        L = C.ls()
        r = L.execute_with_rotation(lambda yt: yt.commentThreads().list(part='snippet', videoId=video_id, maxResults=min(100, n), order='relevance', textFormat='plainText').execute(), 1) or {}
    except Exception: return []
    out = []
    for it in r.get('items', []):
        s = it.get('snippet', {}).get('topLevelComment', {}).get('snippet', {})
        t = (s.get('textDisplay') or '').strip()
        if re.search(r'\b\d{1,2}:\d{2}\b', t): out.append({'text': t[:200], 'likes': int(s.get('likeCount') or 0)})
    out.sort(key=lambda c: c['likes'], reverse=True)
    return out[:8]

# ---------- 2b. measured video check (the course's "feels unedited" signs, from the captions alone) ----------
_GREET = r"\b(hey|hi|hello|what'?s up),? (guys|everyone|everybody|y'?all|friends|team)\b|\bwelcome back\b|\bin today'?s video\b|\bbefore we (get started|begin|dive in)\b|\b(don'?t forget to|make sure (to|you)) (like|subscribe|hit)\b|\bsmash (that|the) like\b"
_SPON = r"\b(sponsored by|brought to you by|today'?s sponsor|thanks to .{1,30} for sponsoring|use (my )?code)\b"
_UM = r"\b(um+|uh+|erm+|uhm+)\b"
_FILL = r"\b(you know|kind of|sort of|basically|literally|i mean)\b"
_STOP = set('this that with from your what when have about will just they them their into here there video videos ever best most more than then make made how why the and for are you was really never every everything thing things people need know want still after before only also first years year days time good better going doing much many does should would could finally actually'.split())
def _says(w, t):
    """is this title word really said? Whole words only: 'real' is not said in 'really', but 'cars' is in 'car'"""
    st = w[:-1] if len(w) >= 4 and w.endswith('s') and not w.endswith('ss') else w
    return re.search(r"\b" + re.escape(st) + r"(?:s|es|ed|d|ing|'s)?\b", t) is not None
def measure(segs, title=''):
    """numbers an editor would notice in a video, from its timed captions. {} without captions.
    Captions round off pauses, so dead air is only counted when a gap is clearly long."""
    if not segs: return {}
    segs = [(s[0], s[1], s[2] if len(s) > 2 else 0) for s in segs]
    end = max(segs[-1][0] + (segs[-1][2] or 3), 1); mins = max(end / 60, 0.5)
    txt = ' '.join(t for _, t, _ in segs).lower()
    ums = len(re.findall(_UM, txt)); fill = len(re.findall(_FILL, txt))
    gaps = []
    for (a, _, da), (b, _, _) in zip(segs, segs[1:]):
        g = b - (a + da) if da else b - a - 6   # without durations, only gaps far beyond normal caption spacing count
        if g >= 3: gaps.append((int(a + (da or 0)), round(g, 1)))
    first = ' '.join(t for s, t, _ in segs if s <= 25).lower()
    greet = bool(re.search(_GREET, first))
    sp = next((int(s) for s, t, _ in segs if s <= 120 and re.search(_SPON, t.lower())), None)
    words = [w for w in re.findall(r"[a-z']{4,}", (title or '').lower()) if w not in _STOP]
    topic = next((int(s) for s, t, _ in segs if words and any(_says(w, t.lower()) for w in words[:4])), None)
    wpm = round(len(re.findall(r"[a-z0-9']+", txt)) / mins)
    out = {'length': int(end), 'wpm': wpm, 'ums_per_min': round(ums / mins, 1), 'filler_per_min': round(fill / mins, 1), 'dead_air': gaps[:12], 'dead_air_count': len(gaps),
           'greeting_intro': greet, 'sponsor_at': sp, 'topic_at': topic}
    sig = []
    if greet: sig.append('opens with a greeting/channel intro instead of the hook')
    if topic is not None and topic >= 60: sig.append(f'first says what the title promised at {ts(topic)}')
    if sp is not None and sp <= 90: sig.append(f'sponsor read starts at {ts(sp)}, before the story')
    if out['ums_per_min'] >= 2: sig.append(f"{out['ums_per_min']} 'um/uh' per minute left in")
    if out['filler_per_min'] >= 4: sig.append(f"lots of filler phrases ({out['filler_per_min']}/min)")
    if len(gaps) >= 3: sig.append(f'{len(gaps)} pauses over 3 seconds (first at {ts(gaps[0][0])})')
    out['signals'] = sig
    out['unedited'] = (out['ums_per_min'] >= 2) + (len(gaps) >= 5) + greet + (out['filler_per_min'] >= 4) >= 2   # looks self-edited / no editor
    return out

# ---------- 2c. what viewers say ----------
_COMPLAIN = (r"\b(music|audio|sound|mic|volume|background)\b[^.!?]{0,30}\b(too loud|so loud|loud|too quiet|quiet|low|bad|awful|terrible|drowns?|echo)\b|"
             r"\bcan'?t hear\b|\bhard to hear\b|\btoo many (cuts|jump ?cuts)\b|\bget to the point\b|\b(intro|start) (is|was) (way )?too long\b|\bskip(ped)? the intro\b|\bdragg(ed|ing|s) on\b|\btoo long\b")
_PRAISE = r"\b(editing|editor|edit|edits)\b[^.!?]{0,20}\b(great|amazing|insane|fire|top ?notch|so good|clean|incredible|crazy|on point)\b|\b(great|amazing|insane|clean|incredible|crazy) (editing|edit|edits)\b"
_EDITOR = r"\bedited by\b|\bshout ?out to (the|my|your) editor\b|\beditor:\s*@?\w+"
def comments(video_id, n=100):
    """top comments on a video: moments viewers loved (they write '3:12 lol'), complaints an editor fixes, and editing praise. 1 quota unit."""
    try:
        L = C.ls()
        r = L.execute_with_rotation(lambda yt: yt.commentThreads().list(part='snippet', videoId=video_id, maxResults=min(100, n), order='relevance', textFormat='plainText').execute(), 1) or {}
    except Exception: return {}
    mom, comp, praise, ed, asks = [], [], [], [], []; pos = 0
    for it in r.get('items', []):
        s = it.get('snippet', {}).get('topLevelComment', {}).get('snippet', {})
        t = (s.get('textDisplay') or '').strip(); lk = int(s.get('likeCount') or 0); c = {'text': t[:200], 'likes': lk}
        if re.search(r'\b\d{1,2}:\d{2}\b', t): mom.append(c)
        if re.search(_COMPLAIN, t, re.I): comp.append(c)
        if re.search(_PRAISE, t, re.I): praise.append(c)
        if re.search(_EDITOR, t, re.I): ed.append(c)
        if re.search(r"\b(part 2|part two|more of (these|this)|please (do|make)|can you (do|make)|next video|do one on|make a video)\b", t, re.I): asks.append(c)
        if re.search(r"\b(love|loved|so good|amazing|great video|best video|helpful|thank you|thanks|underrated|awesome)\b", t, re.I): pos += 1
    k = lambda l: sorted(l, key=lambda c: c['likes'], reverse=True)
    return {'moments': k(mom)[:8], 'complaints': k(comp)[:5], 'editing_praise': k(praise)[:3], 'editor_named': k(ed)[:2], 'asks': k(asks)[:3], 'positive': pos, 'read': len(r.get('items', []))}

def viewer_moments(video_id, n=60): return (comments(video_id, n) or {}).get('moments', [])

# ---------- 2d. the three groups side by side (Josh's 7-minute method: what's different between hits, new and old) ----------
def _med(a):
    a = sorted(x for x in a if x is not None); return a[len(a) // 2] if a else None
def _gap_days(dates):
    from datetime import date
    try:
        ds = sorted((date.fromisoformat(d[:10]) for d in dates if d), reverse=True); g = [(a - b).days for a, b in zip(ds, ds[1:])]
        return _med(g)
    except Exception: return None
def compare(picked, vids, meas):
    """numbers for each group (from YouTube's own data and the timed captions, nothing guessed) and the clearest differences,
    each tied to one video + second so Ritch can check it in a minute. meas: measure() of each picked video, same order."""
    usual = _med([v['views'] for v in vids[:30]]) or 1
    G = {}
    for g in ('newest', 'most popular', 'oldest'):
        vs = [(v, m or {}) for v, m in zip(picked, meas) if v.get('group') == g]
        if not vs: continue
        G[g] = {'videos': len(vs), 'views': _med([v['views'] for v, _ in vs]), 'x_usual': round((_med([v['views'] for v, _ in vs]) or 0) / usual, 1),
                'length': _med([v['dur'] for v, _ in vs]), 'topic_at': _med([m.get('topic_at') for _, m in vs if m]),
                'greeting_intros': sum(1 for _, m in vs if m.get('greeting_intro')), 'with_captions': sum(1 for _, m in vs if m),
                'wpm': _med([m.get('wpm') for _, m in vs if m]), 'ums_per_min': _med([m.get('ums_per_min') for _, m in vs if m]),
                'pauses': _med([m.get('dead_air_count') for _, m in vs if m])}
    chron = sorted((v for v in vids if v.get('published')), key=lambda v: v['published'])
    gap_now, gap_early = _gap_days([v['published'] for v in vids[:10]]), _gap_days([v['published'] for v in chron[:10]])
    N, P, O = G.get('newest') or {}, G.get('most popular') or {}, G.get('oldest') or {}
    first = lambda g, key=None: next(((v, m or {}) for v, m in zip(picked, meas) if v.get('group') == g and (key is None or (m or {}).get(key) is not None)), (None, {}))
    D = []
    def add(score, text, g, key=None, at=None):
        v, m = first(g, key)
        if v: D.append({'score': round(score, 2), 'text': text, 'video': v['title'], 'video_id': v['id'], 'group': g, 'seconds': int(at(m)) if at and at(m) is not None else 0})
    if N.get('topic_at') is not None and P.get('topic_at') is not None and N['topic_at'] - P['topic_at'] >= 20:
        add((N['topic_at'] - P['topic_at']) / 30, f"the hits get into the topic by about {ts(P['topic_at'])}, the newest uploads take about {ts(N['topic_at'])}", 'newest', 'topic_at', lambda m: m.get('topic_at'))
    if N.get('greeting_intros', 0) >= 2 and P.get('greeting_intros', 0) == 0 and P.get('with_captions'):
        add(1.5, f"{N['greeting_intros']} of the newest uploads open with a greeting/channel intro, none of the hits do", 'newest', 'greeting_intro', lambda m: 0)
    if N.get('length') and P.get('length') and (N['length'] > P['length'] * 1.35 or N['length'] < P['length'] * 0.7):
        r = N['length'] / P['length']; add(min(abs(r - 1) * 1.5, 2.0),   # capped: length is the creator's choice, a slow intro is what an editor fixes
            f"the hits run about {ts(P['length'])}, the newest uploads about {ts(N['length'])}", 'newest')
    if N.get('wpm') and P.get('wpm') and P['wpm'] > N['wpm'] * 1.15:
        add((P['wpm'] / N['wpm'] - 1) * 4, f"the hits are spoken faster (about {P['wpm']} words a minute vs {N['wpm']} in the newest)", 'newest', 'wpm', lambda m: 0)
    if N.get('pauses') is not None and P.get('pauses') is not None and N['pauses'] - P['pauses'] >= 3:
        add((N['pauses'] - P['pauses']) / 4, f"the newest uploads leave about {N['pauses']} pauses over 3 seconds in, the hits about {P['pauses']}", 'newest', 'dead_air', lambda m: (m.get('dead_air') or [[None]])[0][0])
    if N.get('ums_per_min') is not None and P.get('ums_per_min') is not None and N['ums_per_min'] - P['ums_per_min'] >= 1.5:
        add(N['ums_per_min'] - P['ums_per_min'], f"about {N['ums_per_min']} 'um/uh' a minute left in the newest uploads vs {P['ums_per_min']} in the hits", 'newest', 'ums_per_min', lambda m: 0)
    if P.get('x_usual', 0) >= 3:
        add(min(P['x_usual'] / 4, 2), f"the hits got {P['x_usual']}x their usual views", 'most popular')
    if gap_now and gap_early and (gap_now >= gap_early * 2 or gap_now * 2 <= gap_early):
        add(0.8, f"they upload about every {gap_now} days now vs every {gap_early} days early on", 'newest')
    if O.get('length') and N.get('length') and (N['length'] > O['length'] * 1.6 or N['length'] < O['length'] * 0.6):
        add(0.7, f"the early videos ran about {ts(O['length'])}, now about {ts(N['length'])}", 'oldest')
    D.sort(key=lambda d: d['score'], reverse=True)
    return {'groups': G, 'usual_views': usual, 'upload_gap_days': {'now': gap_now, 'early': gap_early}, 'differences': D[:5]}

# ---------- 3. the brief ----------
def _prompt(lead, picked, recent_titles, moments, meas=None, cm=None, cmp=None):
    vids = []
    for v in picked:
        vids.append(f"--- {v['group'].upper()}: \"{v['title']}\" ({v['published']}, {v['views']:,} views, {ts(v['dur'])} long){'' if v.get('captions') else ' [no captions: title/description only]'}\n"
                    + (v.get('read') or v.get('excerpt') or ('Description: ' + (v.get('desc') or '')[:300])))
    facts = {'channel': lead.get('title'), 'niche': lead.get('niche'), 'subs': lead.get('subs'), 'about': (lead.get('about') or '')[:800],
             'why_they_fit (from the app)': lead.get('reasons') or [], 'last_30_uploads (title, views, length, date)': recent_titles}
    return ("You are doing the '7-minute research' an experienced YouTube editor does before cold-emailing a creator: "
            "look at their newest, most popular and oldest videos and work out what they're great at, where an editor could help, and one exact moment worth naming.\n"
            "Use ONLY what's below. Never invent a moment, quote or time: every time you give must appear in the caption excerpts or viewer comments.\n\n"
            "CHANNEL:\n" + json.dumps(facts, ensure_ascii=False, indent=1) + "\n\nVIDEOS (caption excerpts, lines stamped [m:ss]):\n" + '\n\n'.join(vids) +
            ("\n\nVIEWER COMMENTS WITH TIMESTAMPS (newest video, most liked first): " + json.dumps(moments, ensure_ascii=False) if moments else '') +
            ("\n\nMEASURED IN THE NEWEST VIDEO (from its captions; use for weak_spots / leverage_point): " + json.dumps({k: meas.get(k) for k in ('signals', 'ums_per_min', 'filler_per_min', 'dead_air_count', 'topic_at', 'sponsor_at')}, ensure_ascii=False) if meas else '') +
            ("\n\nVIEWER COMPLAINTS AN EDITOR COULD FIX: " + json.dumps(cm.get('complaints'), ensure_ascii=False) if cm and cm.get('complaints') else '') +
            ("\n\nVIEWERS PRAISING THE EDITING / NAMING AN EDITOR (they may already have one): " + json.dumps((cm.get('editing_praise') or []) + (cm.get('editor_named') or []), ensure_ascii=False) if cm and (cm.get('editing_praise') or cm.get('editor_named')) else '') +
            ("\n\nTHE 3 GROUPS MEASURED (YouTube's numbers + timed captions; topic_at = seconds until they first say what the title promised, wpm = words a minute): " + json.dumps(cmp, ensure_ascii=False) if cmp else '') +
            "\n\nReply ONLY with JSON:\n"
            '{"summary": "one line: who they are and what the channel is",\n'
            ' "strengths": ["3 specific things they do well, each tied to a video"],\n'
            ' "weak_spots": ["2-3 specific, honest things an editor would fix (slow opening, long setup before the payoff, dead air, repeated points, flat stretches), with video + time when you can"],\n'
            ' "change_over_time": "how the old videos differ from the new ones and what the views say about it (e.g. newer uploads longer and getting fewer views than the hits)",\n'
            ' "money": "how they make money (sponsors, products, courses, memberships) or \'unclear\'",\n'
            ' "personality": "their on-camera style in a few words",\n'
            ' "leverage_point": "the ONE editing change that would help every upload",\n'
            ' "best_moment": {"video": "exact title (prefer a NEWEST video)", "group": "newest|most popular|oldest", "time": "m:ss", "what": "what happens there, concrete", "why": "why it lands (viewers loved it, it is funny, it is the payoff...)"},\n'
            ' "journey": {"popular": "what their most popular videos have in common (format, pacing, hook, energy)", "recent": "how the newest videos carry that on or shift from it, said kindly", "oldest": "one short, specific, warm nod to their early videos (topic, setting, how they started)"},\n'
            ' "viewers_say": "what viewers keep saying in the comments (a repeated request, joke or praise), in a few words, or \'\' if nothing repeats",\n'
            ' "curiosity_line": "ONE light, curious sentence that hints at the leverage_point without criticising, as an idea (e.g. \'made me curious how your tutorials would feel with the result shown first\')",\n'
            ' "value_rating": {"score": 1-10, "why": "how valuable they would be as a client: how they make money, upload pace, budget signs, fit for a long-form editor"},\n'
            ' "per_video": [{"video": "exact title", "note": "1-2 plain lines: what you actually found in THIS video (from its captions, title or views)"}] (one entry for EVERY video above, same order),\n'
            ' "call_prep": {"talking_points": ["3-4 things Ritch can bring up on a call, each naming the video it comes from"], "watch_first": [{"video": "exact title", "why": "what to look for when you watch it"}] (the 2-3 videos to really watch before a call)},\n'
            ' "followup_line": "ONE short, warm sentence for a later follow-up that mentions a DIFFERENT video or moment than best_moment (compliment, no critique, e.g. \'Also just caught your ___ video, the ___ bit was so good.\')",\n'
            ' "observation": {"text": "the ONE clearest, checkable difference between their hits, their newest and their oldest videos that an editor could act on, in one plain sentence (prefer the measured differences above; never invent)", "video": "exact title where Ritch can see it", "time": "m:ss where he can check it (must appear in the excerpts, viewer comments or measured numbers)", "check": "what he will see or hear at that time, in a few words"},\n'
            ' "spots": [{"video": "exact title (a NEWEST video)", "time": "m:ss", "what": "what he would tighten there, in a few words"}] (exactly 3, times only from the excerpts or measured pauses: what Ritch sends if they reply yes),\n'
            ' "first_name": "the first name of the person who runs the channel, only when they say it or write it in the text above, else \'\'",\n'
            ' "work": "what else the owner spends their time on besides the videos, 1-3 words that read after \'on top of\' (e.g. \'coaching\', \'running a clinic\'), only what the text above shows they do now, else \'\'",\n'
            ' "points": [up to 4 candidates for a cold email that says: I really like LIKE. But it only comes up {time} in, so PEOPLE might leave before then. Look at every NEWEST video on its own. Each: {"video": "exact title of a NEWEST video", "time": "m:ss of the line where they FIRST make this point", "quote": "8 to 20 exact words from the captions at that time", "like": "the point itself in plain words, max 20 words, reading after \'I really like\' and starting with \'your point that\', \'how you\' or \'your idea of\' (e.g. \'your point that the next job needs different skills from the one that got you promoted\'). It must be exactly what they say there, not the title said again, not praise", "short": "the point again in 2-5 words that read after \'that point about\' (e.g. \'new skills for the next job\')", "topic": "what the video is about in 1-3 words that read in \'your ___ video\', lowercase except names", "people": "who would pay THEM, max 7 words, starting with a kind of person and who\'d (e.g. \'people who\'d hire you\', \'people who\'d buy your planners\'), only something they really sell", "opening": "what they say in the first 45 seconds, max 15 words", "already_open": true when the first 45 seconds already make this point, promise it, or open with something just as strong, "why": "why this is the most useful or surprising thing said in the first 5 minutes, max 15 words"}. Rules: the point is made between 0:45 and 5:00 and nowhere earlier. It is something a stranger would find useful or surprising on its own, that could open the video. Not a sponsor, an ad for their own product, a greeting or a list of what is coming, and not simply the next item of a list or the next step of a how-to: that has to come later. Meditations, music and videos that just show something have no such point. Best first. An honest [] is better than a weak one],\n'
            ' "has_editor": "yes|maybe|no: does it look like someone already edits for them (credits, viewers praising the editing, very polished cuts)"}')

def _rlog(msg):
    """logs/research.log: one block per research run (timings, captions, reasons, errors) so failures can be debugged later"""
    try:
        d = os.environ.get('SR_LOG_DIR') or os.path.join(X.HERE, 'logs'); os.makedirs(d, exist_ok=True); p = os.path.join(d, 'research.log')
        if os.path.exists(p) and os.path.getsize(p) > 1_000_000:   # keep the newest half
            with open(p, 'rb') as f: f.seek(-500_000, 2); tail = f.read()
            with open(p, 'wb') as f: f.write(tail[tail.find(b'\n') + 1:])
        with open(p, 'a', encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + str(msg)[:2000] + '\n')
    except Exception: pass

def research(lead, force=False, log=lambda m: None):
    """returns the research dict (and stores nothing: the caller saves it on the lead). Every fresh run is logged to logs/research.log"""
    diag = {'t0': time.time(), 'stages': []}
    def step(m):
        diag['stages'].append((round(time.time() - diag['t0'], 1), m)); log(m)
    who = f"{lead.get('title') or '?'} ({lead.get('channel_id')})"
    try:
        R = _research(lead, force, step, diag)
    except Exception as e:
        _rlog(f"FAILED {who} after {round(time.time() - diag['t0'], 1)}s: {type(e).__name__}: {e}"
              f" | stages {diag['stages']} | why {diag.get('why')} | captions {diag.get('got')}/{diag.get('total')}")
        raise
    if diag['stages']:   # a fresh run (a cached result has no stages)
        _rlog(f"ok {who} in {R.get('took')}s | captions {R.get('captions')}/{diag.get('total')} | why {diag.get('why') or '-'}"
              f" | note {R.get('note') or '-'} | stages {diag['stages']} | moment {((R.get('brief') or {}).get('best_moment') or {}).get('time') or '-'}")
    return R

def ask_ids(picked):
    """the videos whose captions are read: their 3 newest. The email is about one point in one of them, the rest go by title (half the reads, so YouTube blocks later)"""
    return [v['id'] for v in picked if v['group'] == 'newest'] or [v['id'] for v in picked]
def read_ahead(cid):
    """captions of a lead's 3 newest videos, saved on the PC for when the email is written. One video per call. True = read one, None = nothing left to read, False = not now"""
    if no_reads() or not _CAPS.acquire(blocking=False): return False   # a lead you opened comes first
    try:
        for i in ask_ids(pick(uploads(cid))):
            if _cap_load(i) or i in _NOCAP: continue
            w = []; got = segments(i, w)
            if got: return True
            if 'blocked' in w or 'offline' in w: return False
            _NOCAP.add(i); return True
        return None
    finally: _CAPS.release()
_NOCAP = set()
def _read(cid, log, diag):
    """their 9 videos + captions + comments (the YouTube half of a research run)"""
    log('Listing their videos…')
    vids = uploads(cid)
    if not vids: raise RuntimeError('No videos found for this channel')
    picked = pick(vids)
    ask = ask_ids(picked)
    n_ = sum(1 for i in ask if not _cap_load(i)); log(f'Reading captions of {len(ask)} videos' + (', slowly so YouTube stays happy (about a minute)…' if n_ > 1 else '…'))
    why = []; segs = [[] for _ in picked]; diag['why'] = why; diag['total'] = len(ask)
    ex = ThreadPoolExecutor(max_workers=2)   # one caption read at a time next to the comments: YouTube limits bursts
    try:
        cm_f = ex.submit(comments, picked[0]['id']) if picked else None
        futs = {ex.submit(segments, v['id'], why): i for i, v in enumerate(picked) if v['id'] in ask}
        from concurrent.futures import wait
        done, late = wait(futs, timeout=CAPTION_BUDGET)   # a stuck read never holds the research up
        for f in done:
            try: segs[futs[f]] = f.result() or []
            except Exception: pass
        if late: why += ['slow'] * len(late)
        try: cm = (cm_f.result(timeout=10) if cm_f else None) or {}
        except Exception: cm = {}
    finally: ex.shutdown(wait=False, cancel_futures=True)
    return picked, vids, segs, cm, why

def _research(lead, force, log, diag):
    cid = lead['channel_id']; old = lead.get('research') or {}
    latest = (lead.get('latest_video') or {}).get('video_id')
    age = MAX_AGE if old.get('engine') != 'no-ai' else 3600   # a no-AI brief is redone (with AI) after an hour
    if old.get('engine') == 'no-ai' and old.get('ai_off') and not X.signin_needed() and time.time() >= X._CL_OFF[0]: age = 120   # or as soon as Claude is back
    if not old.get('captions') and 'limiting caption reads' in str(old.get('note') or ''): age = 0   # written from titles while YouTube was blocking: read the videos now
    elif not old.get('captions') and 'YouTube was slow' in str(old.get('note') or ''): age = 0
    elif 'limiting caption reads' in str(old.get('note') or ''): age = min(age, 3600)
    if not force and old.get('v') == VER and old.get('brief') and time.time() - old.get('at', 0) < age and old.get('latest') == latest: return old
    asked = time.time()
    with _lock(cid):
        fr = _FRESH.get(cid)
        if fr and fr[0] > asked and fr[1].get('latest') == latest: return fr[1]   # someone else just finished this lead while we waited
        t0 = time.time()
        heard = False
        if gem_on() and no_reads() and not have_any(cid, latest):
            try: heard = gem_lead(cid, log)
            except GemError as e: raise CaptionsBlocked(str(e))
        if not heard and no_reads() and not have_any(cid, latest): raise CaptionsBlocked(blocked_msg())   # known already: no quota or Claude spent on a guess (unless they were read ahead)
        with _CAPS:
            t0 = time.time()
            picked, vids, segs, cm, why = _read(cid, log, diag)
        got = sum(1 for s in segs if s)
        if got < (1 if not C.yt_auto() or any(pasted(v['id']) for v in picked) else min(2, len(ask_ids(picked)))) and 'blocked' in why: diag['got'] = got; raise CaptionsBlocked(blocked_msg())
        if not got and 'offline' in why: diag['got'] = 0; raise Offline("Couldn't reach YouTube to read their videos. Check your internet and try again")   # not their fault: never "skip this lead"
        for v, s in zip(picked, segs):
            v['captions'] = bool(s); v['excerpt'] = excerpt(s)
            v['read'] = excerpt(s, 9000, LATEST + 30, (0.6,), 45, 0.9) if s and v['group'] == 'newest' else ''   # the first 5 minutes word for word: that is where the point has to be
            v['transcript'] = long_excerpt(s)   # longer read for the free-Claude prompt
        moments = cm.get('moments') or []
        got = sum(1 for s in segs if s); diag['got'] = got
        asked_n = diag.get('total') or len(picked); note = '' if got >= asked_n else _caption_note(why, got, asked_n)
        if note: log(note)
        allm = [measure(s, v['title']) for v, s in zip(picked, segs)]
        meas = allm[0] if allm else {}
        cmp = compare(picked, vids, allm)
        for v, m in zip(picked, allm): v['hook'] = m.get('topic_at'); v['wpm'] = m.get('wpm')
        recent = [f"{v['title']} | {v['views']:,} | {ts(v['dur'])} | {v['published']}" for v in vids[:30]]
        log('Writing the research brief…')
        eng = None; ai_err = ''
        try: raw, eng = X.ask_ai(_prompt(lead, picked, recent, moments, meas, cm, cmp), timeout=240)
        except Exception as e: raw = ''; ai_err = str(e)
        m = re.search(r'\{.*\}', raw or '', re.S)
        try: brief = json.loads(m.group(0)) if m else None
        except Exception: brief = None
        if raw and not brief: _rlog('unreadable brief, AI said: ' + repr((raw or '')[:600])); ai_err = ai_err or 'the AI gave an unreadable brief'
        if not brief:   # no AI right now: still a real brief, built from the numbers, comments and captions
            brief = local_brief(lead, picked, vids, segs, meas, cm, cmp); eng = 'no-ai'
            note = ('No AI right now (' + ai_err[:140] + '), so this research was built from the numbers, comments and captions. ' + (note or '')).strip()
            _rlog('no-AI research: ' + ai_err[:300]); log('No AI available: building the research from the data…')
        bm = brief.get('best_moment') or {}
        mv = next((v for v in picked if v['title'].strip().lower() == str(bm.get('video', '')).strip().lower()), None)
        if mv: bm['video_id'] = mv['id']; bm['seconds'] = _secs(bm.get('time'))
        byt = {str(p.get('video', '')).strip().lower(): str(p.get('note') or '') for p in (brief.get('per_video') or []) if isinstance(p, dict)}
        pv = [p for p in (brief.get('per_video') or []) if isinstance(p, dict)]
        for k, v in enumerate(picked):
            v['note'] = byt.get(v['title'].strip().lower()) or (str(pv[k].get('note') or '') if k < len(pv) else '')
        _tie(brief, picked)
        cands_ = brief.pop('points', None); brief['winner'] = point(cands_, picked, segs, cmp)
        for _ in range(2):   # words and times Google's AI heard can be wrong: heard a second time, on its own, before an email is built on them
            W = brief['winner']; gi = W.get('recent_id') if W.get('mode') == 'point' else ''
            if not gem_heard(gi): break
            log('Checking that moment a second time…'); same = gem_again(gi, W['y'], next((g for v, g in zip(picked, segs) if v['id'] == gi), []))
            if same is not False: W['heard'] = 2 if same else 1; W['why'] = W['why'].replace('(checked in the captions)', "(Google's AI heard it there" + (' twice)' if same else ')')); break
            _GEMBAD.add((gi, W['y'])); brief['winner'] = point(cands_, picked, segs, cmp)   # their next best point, if there is one
        else: brief['winner'] = {'skip': "Google's AI heard something else there the second time, so these points aren't safe to use"}
        if brief['winner'].get('mode') != 'point':
            for i in {i for i, _ in _GEMBAD if gem_heard(i) and any(v['id'] == i for v in picked)}:   # its times were wrong: not kept, the next press listens again
                for f in (_cap_file(i), _gem_file(i)):
                    try: os.remove(f)
                    except OSError: pass
        if brief['winner'].get('mode') == 'point': brief['winner']['work'] = clean_work(brief.get('work'))
        cp = brief.get('call_prep') or {}
        for w in (cp.get('watch_first') or []) if isinstance(cp, dict) else []:
            if isinstance(w, dict):
                wv = next((v for v in picked if v['title'].strip().lower() == str(w.get('video', '')).strip().lower()), None)
                if wv: w['video_id'] = wv['id']
        R = {'v': VER, 'lives': [v['id'] for v in vids[:40] if v.get('live')], 'engine': eng, 'at': time.time(), 'latest': latest, 'took': round(time.time() - t0),
                'videos': [{k: v.get(k) for k in ('id', 'title', 'group', 'views', 'published', 'dur', 'captions', 'note', 'hook', 'wpm', 'excerpt', 'transcript', 'desc')} for v in picked], 'compare': cmp,
                'captions': sum(1 for v in picked if v['captions']), 'brief': brief, 'measure': meas, 'note': note, 'ai_off': ai_err[:160] if eng == 'no-ai' else '',
                'comments': {k: cm.get(k) for k in ('complaints', 'editing_praise', 'editor_named', 'asks', 'positive', 'read') if cm.get(k)}, 'typical_len': _typical_len(picked)}
        _FRESH.clear() if len(_FRESH) > 20 else None; _FRESH[cid] = (time.time(), R)
        return R

def _fu_line(cands):
    """follow-up 2's fresh compliment without AI: a DIFFERENT video than the email's (never the latest)"""
    for v in cands:
        st = X._short_title(v.get('title'))
        if st: return f'Also just caught your "{st}" video, really enjoyed that one.'
    return ''
def local_brief(lead, picked, vids, segs, meas, cm, cmp=None):
    """the research brief without AI: every line comes straight from the data (views, lengths, upload dates, comments, measured captions)"""
    med = lambda a: sorted(a)[len(a) // 2] if a else 0
    G = lambda g: [v for v in picked if v.get('group') == g]
    new, pop, old = G('newest'), G('most popular'), G('oldest')
    nd, od = med([v['dur'] for v in new if v.get('dur')]), med([v['dur'] for v in old if v.get('dur')])
    nv, ov = med([v['views'] for v in new]), med([v['views'] for v in old])
    change = ''
    if nd and od and nd < od * 0.75: change = 'shorter'
    elif nd and od and nd > od * 1.4: change = 'longer'
    elif nv and ov and nv > ov * 3: change = 'grown'
    dates = sorted([v['published'] for v in vids[:12] if v.get('published')], reverse=True)
    gap = None
    try:
        from datetime import date
        ds = [date.fromisoformat(d[:10]) for d in dates]; gaps = [(a - b).days for a, b in zip(ds, ds[1:])]
        gap = med(gaps) if gaps else None
    except Exception: pass
    mv = med([v['views'] for v in vids[:30]]) or 1
    def note(v, s):
        bits = [f"{v['views']:,} views" + (f" ({round(v['views'] / mv)}x their usual)" if v['views'] >= mv * 2 else ''), ts(v['dur']) + ' long']
        if not s: bits.append('no captions, so only the title and numbers')
        elif v is picked[0] and meas.get('signals'): bits.append(meas['signals'][0])
        return '; '.join(bits)
    per = [{'video': v['title'], 'note': note(v, s)} for v, s in zip(picked, segs)]
    asks = cm.get('asks') or []; praise = cm.get('editing_praise') or []
    viewers = ('viewers are asking for more (e.g. "' + asks[0]['text'][:80] + '")') if asks else ('viewers praise it (' + str(cm.get('positive', 0)) + ' happy comments)' if cm.get('positive') else '')
    txt = ' '.join([lead.get('about') or ''] + [str(r) for r in (lead.get('reasons') or [])]).lower()
    money = ', '.join(k for k, rx in (('sponsors', r'sponsor'), ('a course or coaching', r'course|coaching|program|academy'), ('memberships/Patreon', r'patreon|member'),
                                       ('merch', r'merch|store|shop'), ('affiliate links', r'affiliate|amazon')) if re.search(rx, txt)) or 'unclear'
    idea = ('getting to the point sooner (the topic starts at ' + ts(meas['topic_at']) + ')') if (meas.get('topic_at') or 0) >= 60 else \
           ('a tighter edit (lots of pauses / ums)' if meas.get('unedited') else 'a punchier first 30 seconds')
    score = 4 + (2 if money != 'unclear' else 0) + (2 if gap and gap <= 10 else 1 if gap and gap <= 21 else 0) + (1 if meas.get('unedited') else 0) + (1 if (lead.get('subs') or 0) >= 20000 else 0)
    watch = [{'video': v['title'], 'why': w} for v, w in ((new[0] if new else None, 'their latest: what your email talked about'), (pop[0] if pop else None, 'their biggest hit: what their audience loves')) if v]
    for w in watch:
        wv = next((v for v in picked if v['title'] == w['video']), None)
        if wv: w['video_id'] = wv['id']
    return {'summary': f"{lead.get('title')}: {lead.get('niche') or 'YouTube'} channel" + (f", about one upload every {gap} days" if gap else ''),
            'strengths': [f'Biggest hit: "{v["title"]}" ({v["views"]:,} views)' for v in pop[:2]],
            'weak_spots': (meas.get('signals') or [])[:3], 'change_over_time': {'shorter': 'newer videos are shorter / tighter than the early ones', 'longer': 'newer videos are longer than the early ones',
            'grown': 'newer videos get far more views than the early ones'}.get(change, ''), 'money': money, 'personality': '',
            'leverage_point': idea, 'curiosity_line': 'I could see ' + idea + ' pulling even more people in', 'viewers_say': viewers,
            'journey': {'popular': ', '.join(v['title'] for v in pop[:3]), 'recent': ', '.join(v['title'] for v in new[:3]), 'oldest': ', '.join(v['title'] for v in old[:3])},
            'value_rating': {'score': min(10, score), 'why': f"money: {money}; uploads every {gap or '?'} days; {'self-edited' if meas.get('unedited') else 'edit looks fine'}"},
            'per_video': per, 'call_prep': {'talking_points': [p['video'] + ': ' + p['note'] for p in per[:3]], 'watch_first': watch},
            'has_editor': 'maybe' if (cm.get('editor_named') or praise) else 'no',
            'followup_line': _fu_line(new[1:] + pop + old),
            'observation': _local_obs(cmp, meas, picked), 'spots': _local_spots(meas, picked),
            '_local': {'change': change, 'popular_title': pop[0]['title'] if pop else '', 'positive': cm.get('positive', 0), 'gap': gap}}

def _local_obs(cmp, meas, picked):
    D = (cmp or {}).get('differences') or []
    if D: d = D[0]; return {'text': d['text'], 'video': d['video'], 'time': ts(d['seconds']) if d.get('seconds') else '', 'check': d['text'], 'from': 'measured'}
    if (meas.get('topic_at') or 0) >= 45 and picked: return {'text': f"the newest upload first says what the title promised at {ts(meas['topic_at'])}", 'video': picked[0]['title'], 'time': ts(meas['topic_at']), 'check': 'where the topic finally starts', 'from': 'measured'}
    return {}
def _local_spots(meas, picked):
    """3 places in the newest video to tighten, straight from the measured captions"""
    if not picked or not meas: return []
    t = picked[0]['title']; out = []
    if (meas.get('topic_at') or 0) >= 45: out.append({'video': t, 'time': '0:00', 'what': f"intro: the topic only starts at {ts(meas['topic_at'])}"})
    elif meas.get('greeting_intro'): out.append({'video': t, 'time': '0:00', 'what': 'opens with a greeting before the hook'})
    for at, g in (meas.get('dead_air') or []):
        if len(out) == 3: break
        out.append({'video': t, 'time': ts(at), 'what': f'{g}s pause'})
    return out
def _tie(brief, picked):
    """link the observation and the 3 spots to their video + second (the 'check it' links)"""
    find = lambda t: next((v for v in picked if v['title'].strip().lower() == str(t or '').strip().lower()), None)
    ob = brief.get('observation')
    if isinstance(ob, dict) and ob.get('text'):
        v = find(ob.get('video')) or (picked[0] if picked else None)
        if v: ob['video_id'] = v['id']; ob['video'] = v['title']; ob['seconds'] = _secs(ob.get('time')) or 0
    else: brief['observation'] = {}
    sp = [x for x in (brief.get('spots') or []) if isinstance(x, dict)][:3]
    for x in sp:
        v = find(x.get('video')) or (picked[0] if picked else None)
        if v: x['video_id'] = v['id']; x['video'] = v['title']; x['seconds'] = _secs(x.get('time')) or 0
    brief['spots'] = sp

# ---------- 4. the locked cold email ("winner"): one strength their hits share, measured against the newest ----------
def _secs_mmss(t):
    try:
        p = [int(x) for x in str(t or '').strip().split(':')]
        return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else None
    except Exception: return None
def _wset(t): return [w for w in re.findall(r"[a-z0-9']+", str(t or '').lower()) if len(w) >= 3]
def line_at(sg, sec):
    """the caption line at a time (plus the next one): what the 20 s re-cut would move or tighten"""
    if not sg or sec is None: return None
    k = max((i for i, z in enumerate(sg) if z[0] <= sec + 0.5), default=0)
    txt = re.sub(r'\s+', ' ', ' '.join(str(z[1]) for z in sg[k:k + 2])).strip()
    return {'seconds': int(sg[k][0]), 'time': ts(sg[k][0]), 'text': txt[:160]} if txt else None
def find_line(sg, text, near=None):
    """Claude's quoted line, checked against the real captions: None when it isn't in the video (nothing to edit, don't promise it)"""
    want = _wset(text)
    if not sg or len(want) < 3: return None
    best = None
    for i in range(len(sg)):
        got = set(_wset(' '.join(str(z[1]) for z in sg[i:i + 3])))
        sc = sum(1 for w in want if w in got) / len(want)
        if near is not None: sc -= (0.15 if abs(sg[i][0] - near) > 45 else 0) + abs(sg[i][0] - near) / 10000
        if not set(_wset(sg[i][1])) & set(want): sc -= 0.05   # start the line where its words start
        if best is None or sc > best[0]: best = (sc, i)
    if not best or best[0] < 0.55: return None
    return line_at(sg, sg[best[1]][0])
def said_name(videos, ai='', about=''):
    """their first name as they say it at the start of their own videos ("This is Rashid", "I'm Eric"). Captions mishear names, so it has to be the same in two videos"""
    n = {}
    for v in videos or []:
        got = set()
        for m in re.finditer(r"(?i:\b(?:i'?m|i am|my name is|this is|it'?s)) ([A-Z][a-z]{2,11})\b", str(v.get('excerpt') or '')[:1600]):
            w = m.group(1)
            if C.real_name(w): got.add(w)
        for w in got: n[w] = n.get(w, 0) + 1
    b = sorted(n.items(), key=lambda x: -x[1])   # else the name Claude found, when it is really there
    if not (b and b[0][1] >= 2):
        w = re.sub(r"[^\w'-]", '', str(ai or '').split()[0]) if str(ai or '').strip() else ''
        if 2 < len(w) < 15 and w[0].isupper() and w.lower() not in C.NOT_NAMES and re.search(r"(?i:\b(?:i'?m|i am|my name is|this is|it'?s|by|with|hi|hey)) " + re.escape(w) + r"\b", ' '.join([str(v.get('transcript') or v.get('excerpt') or '') + ' ' + str(v.get('desc') or '') for v in videos or []] + [about or ''])): return w
    return b[0][0] if b and b[0][1] >= 2 and (len(b) == 1 or b[1][1] < b[0][1]) else ''

# ---------- 5. the main email (Ritch picked it 26 Dec): one real point they make, and how late it comes ----------
EARLIEST, LATEST = 45, 300   # a point in the first 45 seconds is not late; after 5 minutes it is just the middle of the video
def when_words(sec):
    """seconds -> how a person says it: 90 'about a minute and a half', 144 'almost two and a half minutes'"""
    h = max(1, int(sec / 30 + 0.5)); d = sec - h * 30
    if h == 1: h, d = 2, sec - 60   # "almost a minute"
    N = ['', 'a', 'two', 'three', 'four', 'five', 'six']; m = h // 2
    w = (f'{N[m]} minute' + ('s' if m > 1 else '')) if h % 2 == 0 else 'a minute and a half' if m == 1 else f'{N[m]} and a half minutes'
    return ('almost ' if d < -5 else 'a little over ' if d > 7 else 'about ') + w
_LITTLE = set("""about after again all also and any are because been before being but can could did does doing dont don't even every few for from get gets getting give goes going gonna got had has have having her here him his how idea into it's its just kind know
like lot make makes making many may more most much need needs not now off one only other our out over own people point really right said same say says see she should some something than that that's the their them then there these they they're thing things think this those
through too use using very want way we're well were what what's when where which who why will with work would you you're your yours""".split())
def _content(t):
    """the words that carry the meaning, cut to a stem: 'skills' = 'skill', 'promoted' = 'promotion'"""
    return {re.sub(r'(?:ing|ed|es|s|ion|ly|er)$', '', w)[:6] for w in re.findall(r"[a-z0-9']+", str(t or '').lower().replace('\u2019', "'")) if len(w) >= 3 and w not in _LITTLE}
def said_earlier(sg, sec, like, quote):
    """the first time the same point is already made before `sec` (most of its words within half a minute), or None"""
    for want in (_content(like), _content(quote)):
        if len(want) < 3: continue
        for i in range(len(sg)):
            if sg[i][0] >= sec - 12: break
            got = _content(' '.join(str(z[1]) for z in sg[i:] if z[0] < min(sg[i][0] + 25, sec - 4)))
            if len(want & got) >= max(3, len(want) * 0.7): return int(sg[i][0])
    return None
def _one(t): return re.sub(r'\s+', ' ', str(t or '').replace('\u2019', "'")).strip().rstrip('.,!')
def clean_like(t):
    """the words after "I really like", or '' when they don't fit there"""
    t = re.sub(r'(?i)^(i (really )?(like|love) )', '', X.fix(_one(t))); t = t[:1].lower() + t[1:]
    ok = re.match(r"(your (point|idea|advice|tip|story|line|example|explanation|comparison|take|rule|way|reminder|trick)\b|how you |the way you |the idea |that you )", t)
    return t if ok and 5 <= len(t.split()) <= 24 and not re.search(r'https?://|\b\d{1,2}:\d{2}\b|["\u201c\u201d?!\n]', t) else ''
def clean_topic(t):
    t = _one(t)
    return '' if not t or len(t.split()) > 4 or len(t) > 24 or re.search(r'["\u201c\u201d?!]|\bvideos?\b|\b(my|your|our)\b', t, re.I) else t
def clean_short(t):
    t = re.sub(r'(?i)^(that |the |your )?(point|idea) (about|that|of) ', '', _one(t))
    return '' if not 1 <= len(t.split()) <= 7 or re.search(r'["\u201c\u201d?!.]', t) else t
def clean_work(t):
    """reads after "is a lot on top of", or '' """
    t = _one(t); t = t if re.match(r'[A-Z]{2}', t) else t[:1].lower() + t[1:]
    return '' if not 1 <= len(t.split()) <= 4 or len(t) > 32 or re.search(r"[^\w' &-]|\b(youtube|videos?|channel|content|edit\w*|unknown|none|nothing)\b", t, re.I) else t
def clean_people(t):
    t = _one(t)
    if not re.match(r"(?i)[a-z -]+ who('d| would) [a-z]", t) or len(t.split()) > 8: return "people who'd buy from you"
    return t if re.match(r'[A-Z]{2}', t) else t[:1].lower() + t[1:]
def point(cands, picked, segs, cmp=None):
    """the first of Claude's points that the captions back up: really said there, first said there, late enough, in a video that isn't doing great already.
    Nothing holds = no email: 'your best part comes late' must be true for the person who checks it"""
    SG = {v['id']: sg or [] for v, sg in zip(picked, segs)}; new = [v for v in picked if v.get('group') == 'newest']; usual = (cmp or {}).get('usual_views') or 0; why = []
    if not any(SG.get(v['id']) for v in new): return {'skip': "couldn't read the captions of their newest videos, so there's nothing true to point at"}
    def one(k): return re.sub(r'\s+', ' ', str(c.get(k) or '').replace('\u2019', "'")).strip().rstrip('.,!')
    for c in [c for c in (cands or []) if isinstance(c, dict)][:4]:
        like = clean_like(c.get('like')); bad = lambda m: why.append(f'"{(like or one("like"))[:60]}": {m}')
        v = next((v for v in new if v['title'].strip().lower() == str(c.get('video') or '').strip().lower()), None)
        if not v or not SG.get(v['id']): bad('not in a video that was read'); continue
        sg = SG[v['id']]
        if not like: bad("doesn't read after \"I really like\""); continue
        if usual and v['views'] >= usual * 3: bad('that video is already doing far better than usual'); continue
        if c.get('already_open') in (True, 'true', 'yes'): bad('the opening is just as strong'); continue
        hit = find_line(sg, c.get('quote'), _secs_mmss(c.get('time')))
        if not hit: bad("those words aren't in the captions"); continue
        sec = hit['seconds']; near = _content(' '.join(str(z[1]) for z in sg if sec - 20 <= z[0] <= sec + 60)); want = _content(like)
        if len(want & near) < max(2, len(want) * 0.35): bad("isn't what they say there"); continue
        e = said_earlier(sg, sec, like, c.get('quote'))
        if e is not None: bad(f'already said at {ts(e)}'); continue
        if sec < EARLIEST: bad(f'comes at {ts(sec)}, early enough'); continue
        if sec > LATEST or v.get('dur') and sec > v['dur'] * 0.6: bad(f'comes at {ts(sec)}, that is just the middle of the video'); continue
        if (v['id'], sec) in _GEMBAD: bad('heard differently the second time'); continue
        line = line_at(sg, sec)
        return {'mode': 'point', 'from': 'ai', 'leverage': 'late point', 'strength': '', 'like': like, 'topic': clean_topic(c.get('topic')), 'short': clean_short(c.get('short')), 'people': clean_people(c.get('people')), 'when': when_words(sec), 'x': None, 'y': sec,
                'recent_title': v['title'], 'recent_id': v['id'], 'recent_change': f'their best point ({like}) only comes at {ts(sec)}', 'popular_title': '', 'popular_id': '', 'popular_views_x': None, 'trial_line': line, 'opening': one('opening')[:160],
                'trial_fix': f'open with the point at {ts(sec)}, then go on as before', 'paragraph': '', 'evidence': one('why')[:200],
                'why': f'They first say this at {ts(sec)} (checked in the captions).' + (f" The video opens with: {one('opening')[:140]}." if one('opening') else '') + (' Not used: ' + '; '.join(why)[:300] if why else '')}
    return {'skip': 'none of their 3 newest videos has a strong point that comes late' + (' (' + '; '.join(why)[:400] + ')' if why else '')}

def _caption_note(why, got, total):
    """one plain sentence on why some videos had no captions"""
    c = {k: why.count(k) for k in set(why)}
    if c.get('blocked') and not C.yt_auto(): return f'Written from {got} of their {total} newest videos.'
    if c.get('blocked'): return f'YouTube is limiting caption reads right now, so {got} of {total} videos were read (the rest go by title). SwipeReach waits a few hours before it asks again.'
    if c.get('slow'): return f'{got} of {total} videos read: YouTube was slow, the rest go by title.'
    if got == 0: return 'None of these videos have captions, so the brief is based on titles, descriptions and views.'
    return f'{got} of {total} videos have captions; the rest go by title.'

def _typical_len(picked):
    d = sorted(v['dur'] for v in picked if v.get('group') == 'newest' and v.get('dur'))
    return d[len(d) // 2] if d else None

def _secs(t):
    try:
        p = [int(x) for x in str(t).strip().split(':')]
        return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]
    except Exception: return None
