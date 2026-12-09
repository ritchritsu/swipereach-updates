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

VER = 4   # 4: per-video notes + call prep. 3: journey, curiosity_line, value_rating (older briefs are redone when used)
CAPTION_BUDGET = 45   # seconds for all caption reads together
MAX_AGE = 14 * 86400
_LOCKS = {}; _LK = threading.Lock()
def _lock(cid):
    with _LK: return _LOCKS.setdefault(cid, threading.Lock())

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
        vr = L.execute_with_rotation(lambda yt, c=chunk: yt.videos().list(part='snippet,statistics,contentDetails', id=','.join(c)).execute(), 1) or {}
        out = []
        for v in vr.get('items', []):
            sn = v.get('snippet', {}); dur = L.parse_duration(v.get('contentDetails', {}).get('duration', 'PT0S'))
            if sn.get('liveBroadcastContent', 'none') in ('live', 'upcoming'): continue
            out.append({'id': v['id'], 'title': sn.get('title', ''), 'published': (sn.get('publishedAt') or '')[:10], 'views': int(v.get('statistics', {}).get('viewCount', 0) or 0),
                        'dur': int(dur or 0), 'desc': (sn.get('description') or '')[:400]})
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
    try: json.dump({'at': time.time(), 'vids': vids}, open(f, 'w', encoding='utf-8'))
    except Exception: pass
    return vids

def _yt_err(e):
    m = str(e)
    if re.search(r'quota|exceeded|dailyLimit|all keys', m, re.I): return "YouTube's daily limit is used up on all your keys, so research can't list their videos until it resets"
    if re.search(r'playlistNotFound|404|not found', m, re.I): return 'This channel has no public videos (or it was deleted)'
    if re.search(r'timed? ?out|connection|network|resolve', m, re.I): return "Couldn't reach YouTube (internet?)"
    return 'YouTube error: ' + m[:150]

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
    take('newest', sorted(lf, key=lambda v: v['published'], reverse=True))
    take('most popular', sorted(lf, key=lambda v: v['views'], reverse=True))
    take('oldest', sorted(lf, key=lambda v: v['published']))
    return out

# ---------- 2. captions with timestamps ----------
_BLOCKED = [0.0]   # YouTube refused caption reads (too many requests): don't ask again for 10 minutes
def _conv(fetched):
    out = []
    for s in fetched:
        if isinstance(s, dict): out.append((float(s.get('start') or 0), str(s.get('text') or ''), float(s.get('duration') or 0)))
        else: out.append((float(getattr(s, 'start', 0) or 0), str(getattr(s, 'text', '') or ''), float(getattr(s, 'duration', 0) or 0)))
    return [x for x in out if x[1].strip()]

def segments(video_id, why=None):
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
        return _conv(t.fetch())
    except Exception as e:
        n = type(e).__name__; m = str(e)
        if n in ('RequestBlocked', 'IpBlocked', 'TooManyRequests', 'YouTubeRequestFailed') or re.search(r'429|too many requests|blocked', m, re.I):
            _BLOCKED[0] = time.time() + 600; n = 'blocked'
        elif n in ('TranscriptsDisabled', 'NoTranscriptFound', 'NoTranscriptAvailable'): n = 'no captions'
        elif n in ('VideoUnavailable', 'VideoUnplayable', 'AgeRestricted', 'InvalidVideoId', 'PoTokenRequired'): n = 'video unavailable'
        if why is not None: why.append(n)
        return []

def excerpt(segs, budget=1900):
    """the opening (where viewers decide to stay) + 3 short windows spread through the video, each line stamped [m:ss]"""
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
    parts = ['OPENING:\n' + window(0, 150, int(budget * 0.5))]
    for frac in (0.3, 0.55, 0.8):
        a = end * frac
        if a > 150: parts.append(f'AROUND {ts(a)}:\n' + window(a, a + 45, int(budget * 0.5 / 3)))
    return '\n'.join(parts)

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
_STOP = set('this that with from your what when have about will just they them their into here there video videos ever best most more than then make made how why the and for are you was'.split())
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
    topic = next((int(s) for s, t, _ in segs if words and any(w in t.lower() for w in words[:4])), None)
    out = {'length': int(end), 'ums_per_min': round(ums / mins, 1), 'filler_per_min': round(fill / mins, 1), 'dead_air': gaps[:12], 'dead_air_count': len(gaps),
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

# ---------- 3. the brief ----------
def _prompt(lead, picked, recent_titles, moments, meas=None, cm=None):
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
            ' "email_angles": ["2 short, warm, specific openers Ritch could use (compliments, no critique)"],\n'
            ' "followup_line": "ONE short, warm sentence for a later follow-up that mentions a DIFFERENT video or moment than best_moment (compliment, no critique, e.g. \'Also just caught your ___ video, the ___ bit was so good.\')",\n'
            ' "has_editor": "yes|maybe|no: does it look like someone already edits for them (credits, viewers praising the editing, very polished cuts)"}')

def _rlog(msg):
    """logs/research.log: one block per research run (timings, captions, reasons, errors) so failures can be debugged later"""
    try:
        d = os.path.join(X.HERE, 'logs'); os.makedirs(d, exist_ok=True); p = os.path.join(d, 'research.log')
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
        _rlog(f"ok {who} in {R.get('took')}s | captions {R.get('captions')}/{len(R.get('videos') or [])} | why {diag.get('why') or '-'}"
              f" | note {R.get('note') or '-'} | stages {diag['stages']} | moment {((R.get('brief') or {}).get('best_moment') or {}).get('time') or '-'}")
    return R

def _research(lead, force, log, diag):
    cid = lead['channel_id']; old = lead.get('research') or {}
    latest = (lead.get('latest_video') or {}).get('video_id')
    age = MAX_AGE if old.get('engine') != 'no-ai' else 3600   # a no-AI brief is redone (with AI) after an hour
    if not force and old.get('v') == VER and old.get('brief') and time.time() - old.get('at', 0) < age and old.get('latest') == latest: return old
    with _lock(cid):
        t0 = time.time()
        log('Listing their videos…')
        vids = uploads(cid)
        if not vids: raise RuntimeError('No videos found for this channel')
        picked = pick(vids)
        log(f'Reading captions of {len(picked)} videos…')
        why = []; segs = [[] for _ in picked]; diag['why'] = why; diag['total'] = len(picked)
        ex = ThreadPoolExecutor(max_workers=4)   # 3 caption reads at a time + the comments: gentle enough that YouTube doesn't block us
        try:
            cm_f = ex.submit(comments, picked[0]['id']) if picked else None
            futs = {ex.submit(segments, v['id'], why): i for i, v in enumerate(picked)}
            from concurrent.futures import wait
            done, late = wait(futs, timeout=CAPTION_BUDGET)   # a stuck read never holds the research up
            for f in done:
                try: segs[futs[f]] = f.result() or []
                except Exception: pass
            if late: why += ['slow'] * len(late)
            try: cm = (cm_f.result(timeout=10) if cm_f else None) or {}
            except Exception: cm = {}
        finally: ex.shutdown(wait=False, cancel_futures=True)
        for v, s in zip(picked, segs):
            v['captions'] = bool(s); v['excerpt'] = excerpt(s)
        moments = cm.get('moments') or []
        got = sum(1 for s in segs if s); diag['got'] = got
        note = '' if got == len(picked) else _caption_note(why, got, len(picked))
        if note: log(note)
        meas = measure(segs[0], picked[0]['title']) if picked else {}
        recent = [f"{v['title']} | {v['views']:,} | {ts(v['dur'])} | {v['published']}" for v in vids[:30]]
        log('Writing the research brief…')
        eng = None; ai_err = ''
        try: raw, eng = X.ask_ai(_prompt(lead, picked, recent, moments, meas, cm), timeout=240)
        except Exception as e: raw = ''; ai_err = str(e)
        m = re.search(r'\{.*\}', raw or '', re.S)
        try: brief = json.loads(m.group(0)) if m else None
        except Exception: brief = None
        if raw and not brief: _rlog('unreadable brief, AI said: ' + repr((raw or '')[:600])); ai_err = ai_err or 'the AI gave an unreadable brief'
        if not brief:   # no AI right now: still a real brief, built from the numbers, comments and captions
            brief = local_brief(lead, picked, vids, segs, meas, cm); eng = 'no-ai'
            note = ('No AI right now (' + ai_err[:140] + '), so this research was built from the numbers, comments and captions. ' + (note or '')).strip()
            _rlog('no-AI research: ' + ai_err[:300]); log('No AI available: building the research from the data…')
        bm = brief.get('best_moment') or {}
        mv = next((v for v in picked if v['title'].strip().lower() == str(bm.get('video', '')).strip().lower()), None)
        if mv: bm['video_id'] = mv['id']; bm['seconds'] = _secs(bm.get('time'))
        byt = {str(p.get('video', '')).strip().lower(): str(p.get('note') or '') for p in (brief.get('per_video') or []) if isinstance(p, dict)}
        pv = [p for p in (brief.get('per_video') or []) if isinstance(p, dict)]
        for k, v in enumerate(picked):
            v['note'] = byt.get(v['title'].strip().lower()) or (str(pv[k].get('note') or '') if k < len(pv) else '')
        cp = brief.get('call_prep') or {}
        for w in (cp.get('watch_first') or []) if isinstance(cp, dict) else []:
            if isinstance(w, dict):
                wv = next((v for v in picked if v['title'].strip().lower() == str(w.get('video', '')).strip().lower()), None)
                if wv: w['video_id'] = wv['id']
        return {'v': VER, 'engine': eng, 'at': time.time(), 'latest': latest, 'took': round(time.time() - t0),
                'videos': [{k: v.get(k) for k in ('id', 'title', 'group', 'views', 'published', 'dur', 'captions', 'note')} for v in picked],
                'captions': sum(1 for v in picked if v['captions']), 'brief': brief, 'measure': meas, 'note': note,
                'comments': {k: cm.get(k) for k in ('complaints', 'editing_praise', 'editor_named', 'asks', 'positive', 'read') if cm.get(k)}, 'typical_len': _typical_len(picked)}

def _fu_line(cands):
    """follow-up 2's fresh compliment without AI: a DIFFERENT video than the email's (never the latest)"""
    for v in cands:
        st = X._short_title(v.get('title'))
        if st: return f'Also just caught your "{st}" video, really enjoyed that one.'
    return ''
def local_brief(lead, picked, vids, segs, meas, cm):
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
            '_local': {'change': change, 'popular_title': pop[0]['title'] if pop else '', 'positive': cm.get('positive', 0), 'gap': gap}}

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
