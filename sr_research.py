"""Deep research (the course's "7-minute research"), done for you in about a minute.

For one lead: their 3 newest, 3 most popular and 3 oldest long-form videos. Reads the captions of all 9 (with timestamps,
side by side), plus the viewer comments on the newest one (people write "3:12 lol" about the moments they loved).
One Sonnet call turns that into a research brief: what they're great at, weak spots, how the channel changed from the
old videos to now, how they make money, and the one moment worth naming in the email (with its time).
The brief is saved on the lead (it's reused until they upload again or it's 14 days old) and the "Deep research" email
style writes from it.

Why one Sonnet call over raw caption excerpts instead of 9 Haiku summaries first: the email needs ONE exact moment with
its time. Summaries throw exact moments away, and 9 extra calls would take longer. ~6-8k tokens in, one answer out."""
import os, re, json, time, threading
from concurrent.futures import ThreadPoolExecutor
import sr_core as C, sr_compose as X

class CaptionsBlocked(RuntimeError):
    """YouTube refuses caption reads for now: wait, never write an email from titles alone"""
VER = 8   # 6: 'winner' fields (one strength the hits share, checked 2 of 3 popular / 2 of 3 recent, X vs Y seconds). 5: 5: groups compared with measured numbers + one checkable observation + 3 spots. 4: 4: per-video notes + call prep. 3: journey, curiosity_line, value_rating (older briefs are redone when used)
CAPTION_BUDGET = 45   # seconds for all caption reads together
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
_BLOCKED = [0.0]   # YouTube refused caption reads (too many requests): don't ask again for 10 minutes (20, then 40 while it keeps refusing)
_STRIKES = [0]
def blocked_for():
    """seconds until captions may be read again (0 = now)"""
    return max(0, int(_BLOCKED[0] - time.time()))
def _block():
    if blocked_for(): return   # reads running side by side are refused together: that's one strike
    _BLOCKED[0] = time.time() + 600 * 2 ** min(_STRIKES[0], 2); _STRIKES[0] += 1
def blocked_msg():
    return ("YouTube is limiting caption reads right now, so this lead's videos can't be read yet. Try again at about "
            + time.strftime('%H:%M', time.localtime(max(_BLOCKED[0], time.time()) + 60)))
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
        if len(fs) > 600:
            for f in sorted(fs, key=os.path.getmtime)[:150]: os.remove(f)
    except Exception: pass
_VL = {}
def segments(video_id, why=None):
    """captions from the PC when we have them, else from YouTube (one read per video, also when two parts of the app want it at once)"""
    got = _cap_load(video_id)
    if got: return got
    with _LK: lk = _VL.setdefault(video_id, threading.Lock())
    with lk:
        got = _cap_load(video_id)
        if got: return got
        got = _yt_segments(video_id, why)
        if got: _cap_save(video_id, got)
        return got
def _yt_segments(video_id, why=None):
    """[(start_seconds, text, duration)] from YouTube's captions, [] if there are none.
    English first (their own captions, then YouTube's automatic ones); a channel in another language gets its captions
    translated to English by YouTube. Members-only, private, age-restricted or captions-off videos just return [].
    why (a list) collects the reason a video had no captions, so the panel can say it plainly."""
    if time.time() < _BLOCKED[0]:
        if why is not None: why.append('blocked')
        return []
    try:
        X.ensure('youtube_transcript_api'); from youtube_transcript_api import YouTubeTranscriptApi as Y
    except Exception:
        if why is not None: why.append('no caption reader')
        return []
    langs = ['en', 'en-US', 'en-GB', 'en-CA', 'en-AU']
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
        out = _conv(t.fetch()); _STRIKES[0] = 0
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
                    + (v.get('excerpt') or ('Description: ' + (v.get('desc') or '')[:300])))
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
            ' "winner": {"strength": "ONE concrete thing their most popular videos do that the newest ones do less or later, as a verb phrase that reads after \'you\', never just \'say what the video is about\' or its length, starting with the plain verb, no adverb or \'don\'t\' first (e.g. \'get to the result\', \'start with the client\'s problem\', \'show the finished build\')", "leverage": "hook|pacing|personality|repetition|payoff", "popular_title": "exact title of the popular video that shows it best", "recent_title": "exact title of their very NEWEST video (the first of the newest ones): the email says \"your newest one\", so pick a strength that is weaker in that video", "popular_hits": 0-3 (how many of the 3 most popular show it clearly), "recent_misses": 0-3 (how many of the 3 newest lack it or show it late), "x_seconds": "seconds into popular_title where it shows up (from the [m:ss] lines) or null", "y_seconds": "seconds into recent_title where it shows up, or null", "popular_topic": "what popular_title is about in 2-4 words that read in \'your ___ video\' (leave out the word video), lowercase except names, places, brands and acronyms (e.g. \'line art\', \'budget gaming PC\', \'quitting KDP\')", "recent_topic": "what recent_title is about, same style (e.g. \'layered laser cut designs\')", "trial_line": {"time": "m:ss in recent_title", "text": "the exact words from recent_title\'s captions the 20 second re-cut would use (the line to move to the open, the stretch to tighten, the repeat to cut, the payoff to tease); null if recent_title has nothing like that, then this strength can\'t be promised"}, "recent_change": "what is different in recent_title, said neutrally in under 10 words, reading after \'The newest one\' (e.g. \'takes about 20 seconds to get there\', \'has longer talking stretches\'); no m:ss times", "paragraph": "2 sentences, max 55 words, in this shape: In \\"POPULAR_TITLE\\" you STRENGTH (with a real number when you have one), and I think that\'s a big part of why it took off (or: why it got Nx your usual views, only if the numbers say so). In \\"RECENT_TITLE\\" WHAT CHANGED, said neutrally (e.g. it takes about 45 seconds / there are longer talking stretches / the main point gets said three times). No m:ss times, no em-dashes", "trial_fix": "what the 20 second re-cut of RECENT_TITLE\'s opening would do, max 15 words (e.g. open on the result, tighten it so it moves like the hit, tease the payoff first)", "evidence": "one line per video group backing it (internal)", "others": [the other 4 strengths you checked (hook, pacing, personality, repetition, payoff minus the one above), each {"leverage", "strength", "popular_hits", "recent_misses", "popular_title", "recent_title", "popular_topic", "recent_topic", "recent_change", "x_seconds", "y_seconds", "trial_line"} with honest counts, even when they fail], "single": {"recent_title": "exact title of a NEWEST video", "recent_topic": "2-4 words", "trial_line": {"time": "m:ss", "text": "exact caption words the fix would use"}, "issue": "only if no strength holds: ONE clear, specific, fixable thing in that video that reads after \'The newest one\' (e.g. \'takes about 40 seconds before the first step\'), under 14 words, else null"}},\n'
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
    """the videos whose captions are read: their newest and most popular. The email compares those two; the 3 oldest go by title (a third fewer reads, so YouTube blocks later)"""
    return [v['id'] for v in picked if v['group'] != 'oldest'] or [v['id'] for v in picked]
def _read(cid, log, diag):
    """their 9 videos + captions + comments (the YouTube half of a research run)"""
    log('Listing their videos…')
    vids = uploads(cid)
    if not vids: raise RuntimeError('No videos found for this channel')
    picked = pick(vids)
    ask = ask_ids(picked)
    log(f'Reading captions of {len(ask)} videos…')
    why = []; segs = [[] for _ in picked]; diag['why'] = why; diag['total'] = len(ask)
    ex = ThreadPoolExecutor(max_workers=3)   # 2 caption reads at a time + the comments (3 got blocked after a single lead on Dec 22)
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
        if blocked_for(): raise CaptionsBlocked(blocked_msg())   # known already: no quota or Claude spent on a guess
        with _CAPS:
            t0 = time.time()
            picked, vids, segs, cm, why = _read(cid, log, diag)
        got = sum(1 for s in segs if s)
        if got < min(4, len(ask_ids(picked))) and 'blocked' in why: diag['got'] = got; raise CaptionsBlocked(blocked_msg())
        if not got and 'offline' in why: diag['got'] = 0; raise Offline("Couldn't reach YouTube to read their videos. Check your internet and try again")   # not their fault: never "skip this lead"
        for v, s in zip(picked, segs):
            v['captions'] = bool(s); v['excerpt'] = excerpt(s)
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
        brief['winner'] = winner(brief.get('winner'), picked, allm, cmp, segs)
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
def _int(x):
    try:
        x = float(str(x).strip().rstrip('s'))
        return int(round(x)) if 0 <= x < 7200 else None
    except Exception: return None
def clean_strength(st):
    """the email adds "within the first X seconds" itself: drop Claude's own time words ("show the result in the first seconds")"""
    # "say what the video is about [in the first seconds]" is the measured hook; without its time words it says nothing ("Your haul video says what the video is about", read in a real email)
    if re.match(r"(?i)\s*(says?|tells?|states?)\s+(us |you |viewers |people |them )?(what (the|your|this) (video|topic|episode) is( about)?|the topic)\b\W*(?=$|in |within |right |by |from |at |immediately|straight)", str(st or '')): return 'get straight to the point'
    st = re.sub(r"(?i)\s+(at|in|to|around|for)\s+(about\s+|around\s+|roughly\s+)?\d+\s*(to|-|\u2013)\s*\d+\s+minutes?\b", '', str(st or ''))
    return re.sub(r"(?i)[\s,]+(?:(?:in|within|during|over)\s+the\s+(?:very\s+)?(?:first|opening)\s+(?:few\s+)?(?:\d+\s+)?(?:seconds?|secs?|moments?|minutes?|lines?)|right away|immediately|straight away|early on|early|up ?front|from the (?:very )?(?:start|first second|beginning)|at the (?:very )?(?:start|beginning))\s*$", '', str(st or '')).strip(' ,')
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
def winner(ai, picked, meas, cmp=None, segs=None):
    """fields for the winning template. Rule (Ritch, 12 Dec): the strength shows in at least 2 of the 3 popular videos and is
    missing or late in at least 2 of the 3 newest, otherwise the lead is skipped. The measured hook (seconds until they say what
    the title promised) is checked from the captions; another strength (pacing, personality...) is taken from Claude's reading
    of the 9 videos. X/Y seconds come from the captions whenever they were measured."""
    ai = ai if isinstance(ai, dict) else {}
    G = lambda g: [(v, m or {}) for v, m in zip(picked, meas or [{}] * len(picked)) if v.get('group') == g]
    SG = {v.get('id'): sg for v, sg in zip(picked, segs)} if segs is not None else None   # None = not checked (old callers/tests)
    def material(c, lev, R, y):
        """Ritch 13 Dec: never promise an edit he can't make. The newest video must hold the material for the 20 s trial"""
        if SG is None: return {}
        sg = SG.get(R['id']) or []
        tl = c.get('trial_line') if isinstance(c.get('trial_line'), dict) else {}
        hit = find_line(sg, tl.get('text'), _secs_mmss(tl.get('time')))
        if hit: return hit
        if lev == 'hook' and y is not None: return line_at(sg, y)   # the line where they finally get to it: that moves to the open
        return None
    pop, new = G('most popular'), G('newest')
    usual = (cmp or {}).get('usual_views') or 0
    vx = lambda v: round(v['views'] / usual, 1) if usual else None
    def find(t, grp):
        t = str(t or '').strip().lower()
        return next(((v, m) for v, m in grp if v['title'].strip().lower() == t), None)
    ph = [(v, m['topic_at']) for v, m in pop if m.get('topic_at') is not None]
    nh = [(v, m['topic_at']) for v, m in new if m.get('topic_at') is not None]
    fast = [(v, t) for v, t in ph if t <= 20]
    base = sorted(t for _, t in ph)[len(ph) // 2] if ph else None
    slow = [(v, t) for v, t in nh if base is not None and t >= max(30, base * 2)]
    hook_ok = len(fast) >= 2 and len(slow) >= 2
    out = None; ai0 = ai; tried = []
    ORDER = ['hook', 'pacing', 'personality', 'repetition', 'payoff']
    alts = [c for c in (ai.get('others') or []) if isinstance(c, dict)]
    alts.sort(key=lambda c: ORDER.index(str(c.get('leverage') or '').lower()) if str(c.get('leverage') or '').lower() in ORDER else 9)
    # Ritch 13 Dec: before skipping, try every strength in the formula (Claude's best first, then hook, pacing, personality, repetition, payoff)
    for c in [ai] + alts:
        try: hits, miss = int(c.get('popular_hits') or 0), int(c.get('recent_misses') or 0)
        except Exception: hits = miss = 0
        st = clean_strength(re.sub(r"^(you|they|he|she)\s+", '', re.sub(r'\s+', ' ', str(c.get('strength') or '')).strip().rstrip('.'), flags=re.I))
        lev = str(c.get('leverage') or '').lower() or 'other'
        if st: tried.append(f'{lev} "{st}": {hits} of 3 popular, missing in {miss} of 3 newest')
        if not (st and hits >= 2 and miss >= 2 and len(st.split()) <= 16): continue   # was 10 words: an 11-word strength skipped good leads
        P = find(c.get('popular_title'), pop) or (pop[0] if pop else None); R = new[0] if new else None
        # the email says "your newest one": it has to be true for their very newest video, not the 2nd or 3rd newest (a real email had that wrong)
        named = find(c.get('recent_title'), new); moved = bool(named and R and named[0] is not R[0])
        if moved and miss < min(3, len(new)): tried[-1] += " (but not in their very newest video)"; continue
        if not (P and R): continue
        if SG is not None and not SG.get(P[0]['id']): tried[-1] += " (but that hit's captions couldn't be read, so it isn't claimed)"; continue
        x, y = _int(c.get('x_seconds')), _int(c.get('y_seconds'))
        if lev == 'hook' and P[1].get('topic_at') is not None and R[1].get('topic_at') is not None:
            x, y = P[1]['topic_at'], R[1]['topic_at']   # measured beats guessed
            if y < x + 8: tried[-1] += ' (but the captions show the newest gets there just as fast)'; continue
        if moved and lev != 'hook' or x is None or y is None or y <= x or x > 90: x = y = None
        tlx = material(c, lev, R[0], y if lev == 'hook' else None)
        if tlx is None and moved: tlx = line_at((SG or {}).get(R[0]['id']), 0)
        if tlx is None: tried[-1] += " (but the newest video has nothing to edit for it, so it isn't promised)"; continue
        out = {'strength': st, 'leverage': lev, 'popular': P[0], 'recent': R[0], 'x': x, 'y': y, 'from': 'ai', 'trial_line': tlx or None,
               'why': f'Strength used: {lev}' + (' (Claude\'s first pick)' if c is ai else ' (Claude\'s first pick did not hold)') + f'. {hits} of 3 popular show it, {miss} of 3 newest lack it (Claude, from the captions)' + ('. Before: ' + '; '.join(tried[:-1])[:240] if c is not ai and len(tried) > 1 else '')}
        ai = dict(c, recent_topic='', recent_change='', paragraph='') if moved else c; break
    if out is None and hook_ok and any(z[0] is new[0][0] for z in slow):
        P = min(fast, key=lambda z: z[1]); R = next(z for z in slow if z[0] is new[0][0])
        out = {'strength': 'get into it', 'leverage': 'hook', 'popular': P[0], 'recent': R[0], 'x': P[1], 'y': R[1], 'from': 'measured', 'trial_line': line_at((SG or {}).get(R[0]['id']), R[1]),
               'why': f'Strength used: hook (measured). {len(fast)} of 3 popular get to the point within 20 s, {len(slow)} of 3 newest take {max(30, (base or 0) * 2)} s or more (measured from captions)'}
    if out is None:
        why = []
        if ph or nh: why.append(f'measured hook: {len(fast)} of {len(ph)} popular get to the point fast, {len(slow)} of {len(nh)} newest are slow')
        why += tried
        # last chance: no comparison holds, but their newest video has one clear, fixable thing -> a single-video email (no "vs your hits")
        sg = ai0.get('single') if isinstance(ai0.get('single'), dict) else {}
        R1 = new[0] if new else None
        iss = re.sub(r'\s+', ' ', str(sg.get('issue') or '')).strip().rstrip('.')
        if iss and (len(iss.split()) > 14 or re.search(r'["\u201c\u201d]|\b\d{1,2}:\d{2}\b|https?://|\u2014', iss)): iss = ''
        Rs = find(sg.get('recent_title'), new) or R1
        if Rs and R1 and Rs[0] is not R1[0]: Rs, iss, sg = R1, '', {}   # that fix is in an older video, not in "your newest one"
        y1 = R1[1].get('topic_at') if R1 else None
        stl = None
        if iss and Rs: stl = material(sg, 'single', Rs[0], None)
        if iss and stl is None and SG is not None: why.append("Claude's single fix: the newest video has nothing to edit for it"); iss = ''
        if Rs and (iss or (y1 is not None and y1 >= 30)):
            if not iss: Rs = R1; iss = f'takes about {y1} seconds to get to what the title promises'; stl = line_at((SG or {}).get(R1[0]['id']), y1)
            tpc = re.sub(r'\s+', ' ', str(sg.get('recent_topic') or '')).strip().rstrip('.').lower()
            return {'mode': 'single', 'from': 'ai' if sg.get('issue') else 'measured', 'leverage': 'single video', 'strength': '', 'x': None, 'y': None,
                    'recent_title': Rs[0]['title'], 'recent_id': Rs[0]['id'], 'recent_topic': tpc if tpc and len(tpc.split()) <= 5 and '"' not in tpc else '',
                    'recent_change': iss, 'popular_title': '', 'popular_id': '', 'popular_views_x': None, 'evidence': '; '.join(why)[:400], 'trial_line': stl or None,
                    'why': 'Strength used: none held in 2 of 3 hits and 2 of 3 newest, so this is a single-video email about their newest (' + '; '.join(why)[:300] + ')',
                    'paragraph': '', 'trial_fix': 'open on the payoff, then tighten what comes after it'}
        # Ritch 13 Dec: never skip for lack of a weakness. Praise the strength their hit really has and offer a tighter first 20 seconds of the latest
        best = None
        for c in [ai0] + alts:
            try: h, m = int(c.get('popular_hits') or 0), int(c.get('recent_misses') or 0)
            except Exception: h = m = 0
            stc = clean_strength(re.sub(r"^(you|they|he|she)\s+", '', re.sub(r'\s+', ' ', str(c.get('strength') or '')).strip().rstrip('.'), flags=re.I))
            Pc = find(c.get('popular_title'), pop) or (pop[0] if pop else None)
            if SG is not None and not (Pc and SG.get(Pc[0]['id'])): continue   # only praise what was really read, never a guess from the title
            if stc and h >= 1 and len(stc.split()) <= 16 and (best is None or h > best[1]): best = (c, h, m, stc)
        R1 = new[0] if new else None
        if R1 and (best or fast):
            if best:
                c, h, m, stc = best; Pp = find(c.get('popular_title'), pop) or (pop[0] if pop else None); same = m <= 1 and (SG is None or bool(SG.get(R1[0]['id'])))
                tpc = re.sub(r'\s+', ' ', str(c.get('popular_topic') or '')).strip().rstrip('.')
            else:
                Pp = min(fast, key=lambda z: z[1]); stc = 'get to the point fast'; tpc = ''
                same = R1[1].get('topic_at') is not None and R1[1]['topic_at'] <= 20
            if Pp:
                return {'mode': 'strength', 'from': 'ai' if best else 'measured', 'leverage': 'strength', 'strength': stc, 'x': None, 'y': None, 'same': bool(same),
                        'popular_title': Pp[0]['title'], 'popular_id': Pp[0]['id'], 'popular_topic': tpc if tpc and len(tpc.split()) <= 5 and '"' not in tpc else '',
                        'recent_title': R1[0]['title'], 'recent_id': R1[0]['id'], 'popular_views_x': vx(Pp[0]), 'evidence': '; '.join(why)[:400], 'trial_line': line_at((SG or {}).get(R1[0]['id']), 0),
                        'why': 'Strength version: no clear gap between their hits and newest videos, so the email praises what their hit does and offers a tighter first 20 seconds of the latest one',
                        'paragraph': '', 'trial_fix': 'tighten the first 20 seconds: tighter cuts, zooms and captions'}
        if not (ph or nh or tried) or (SG is not None and not any(SG.values())): return {'skip': "couldn't read their captions or find a clear strength, so there's nothing true to point at"}
        return {'skip': "none of the strengths (hook, pacing, personality, repetition, payoff) holds in 2 of 3 hits and 2 of 3 newest, and their newest has no clear fix to point at" + (' (' + '; '.join(why) + ')' if why else '')}
    P, R = out.pop('popular'), out.pop('recent')
    tp = lambda k, n: (lambda v: v if v and len(v.split()) <= n and not re.search(r'["\u201c\u201d]|\b\d{1,2}:\d{2}\b|https?://|\u2014', v) else '')(re.sub(r'\s+', ' ', str(ai.get(k) or '')).strip().rstrip('.'))
    if out['from'] == 'ai': out.update(popular_topic=tp('popular_topic', 5), recent_topic=tp('recent_topic', 5), recent_change=tp('recent_change', 12))
    out.update(popular_title=P['title'], popular_id=P['id'], recent_title=R['title'], recent_id=R['id'], popular_views_x=vx(P),
               evidence=str(ai0.get('evidence') or '')[:400])
    q = lambda t: '"' + t + '"'
    para = re.sub(r'\s+', ' ', str(ai.get('paragraph') or '')).strip() if out['from'] == 'ai' else ''
    if para and not (q(P['title']) in para and q(R['title']) in para and len(para.split()) <= 70 and not re.search(r'https?://|\b\d{1,2}:\d{2}\b|\u2014', para)): para = ''
    if not para:
        why = f"why it got {out['popular_views_x']:g}x your usual views" if (out.get('popular_views_x') or 0) >= 2 else "a big part of why it took off"
        if out['x'] is not None: para = f"In {q(P['title'])} you {out['strength']} within the first {out['x']} seconds, and I think that's {why}. In {q(R['title'])} it takes about {out['y']}."
        else: para = f"In {q(P['title'])} you {out['strength']} right away, and I think that's {why}. In {q(R['title'])} that comes much later."
    out['paragraph'] = para
    fx = re.sub(r'\s+', ' ', str(ai.get('trial_fix') or '')).strip().rstrip('.')
    out['trial_fix'] = fx if fx and len(fx.split()) <= 18 else {'hook': 'open on the result, then tighten what comes after it', 'pacing': 'tighten it so it moves like the hit',
        'personality': 'open on their funniest moment', 'repetition': 'cut the repeated point down to one take', 'payoff': 'tease the payoff in the first seconds'}.get(out['leverage'], 'bring that strength into the first 20 seconds')
    return out

def _caption_note(why, got, total):
    """one plain sentence on why some videos had no captions"""
    c = {k: why.count(k) for k in set(why)}
    if c.get('blocked'): return f'YouTube is limiting caption reads right now, so {got} of {total} videos were read (the rest go by title). Try Redo in about 10 minutes.'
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
