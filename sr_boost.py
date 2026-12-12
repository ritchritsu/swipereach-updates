"""SwipeReach boosters: more emails, safer sending, warmer leads, faster replies, and what's working.
Everything here is extra: if any piece fails, the rest of the app carries on as before."""
import json, os, re, time, threading, urllib.request, urllib.parse, random, string
from datetime import datetime, timedelta, timezone

import sr_core as C

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36'}
REPLIED = ('replied', 'pitched', 'meeting', 'client', 'won')


def _get(url, timeout=8, limit=250000, headers=None):
    req = urllib.request.Request(url, headers=dict(UA, **(headers or {})))
    return urllib.request.urlopen(req, timeout=timeout).read(limit).decode('utf-8', 'ignore')


def _today():
    return datetime.now().date()


def _dt(s):
    try:
        d = datetime.fromisoformat(str(s).replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception: return None


# =====================================================================================================
# 1) MORE EMAILS: link-in-bio pages, their website, hidden "name [at] domain [dot] com" spellings
# =====================================================================================================
BIO = re.compile(r"https?://(?:www\.)?(?:linktr\.ee|beacons\.ai|stan\.store|bio\.link|linkin\.bio|campsite\.bio|[\w-]+\.carrd\.co|carrd\.co|hoo\.be|lnk\.bio|"
                 r"msha\.ke|solo\.to|taplink\.cc|komi\.io|snipfeed\.co|allmylinks\.com|bento\.me|linkpop\.com|tap\.bio|linkr\.bio|biolinky\.co|lynx\.bio|"
                 r"withkoji\.com|koji\.to|direct\.me|contactinbio\.com|milkshake\.app|later\.com/linkinbio)/?[\w.\-/@]*", re.I)
URL = re.compile(r"https?://[^\s<>()\"']+", re.I)
SOCIAL = re.compile(r"(?i)(youtube\.com|youtu\.be|instagram\.com|tiktok\.com|twitter\.com|x\.com|facebook\.com|threads\.net|discord|twitch\.tv|"
                    r"patreon\.com|spotify|apple\.com|amazon\.|amzn|bit\.ly|geni\.us|ko-fi|paypal|linkedin|pinterest|snapchat|reddit|t\.me|wa\.me)")


def deobfuscate(t):
    t = t or ''
    t = re.sub(r'(?i)\s*[\[\(\{<]\s*(?:at|@)\s*[\]\)\}>]\s*', '@', t)
    t = re.sub(r'(?i)\s*[\[\(\{<]\s*(?:dot|\.)\s*[\]\)\}>]\s*', '.', t)
    t = re.sub(r'(?i)\b([\w.+-]{2,})\s+at\s+([\w-]{2,})\s+dot\s+(com|net|org|co|io|me|tv|uk|ca|au)\b', r'\1@\2.\3', t)
    t = re.sub(r'(?i)\b([\w.+-]{2,})@([\w-]{2,})\s+dot\s+(com|net|org|co|io|me|tv|uk|ca|au)\b', r'\1@\2.\3', t)
    return t


def emails_in(text):
    out = []
    for e in re.findall(r'(?:mailto:)?([A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})', deobfuscate(text)):
        e = C.clean_email(e.strip('.').lower())
        if e and not re.search(r'\.(png|jpe?g|gif|webp|svg|js|css)$', e) and not re.search(r'(?i)sentry|wixpress|example\.|domain\.com|email\.com$|yourname', e) and e not in out:
            out.append(e)
    return out


def _best(cands, lead):
    """prefer an address that matches their name / channel, then business-y ones, never no-reply"""
    if not cands: return ''
    name = C._tok(lead.get('title') or '') | C._tok(lead.get('first_name') or '')
    def key(e):
        u, d = e.split('@')
        return (e.startswith(('noreply', 'no-reply', 'donotreply')), not any(n in e for n in name if len(n) >= 4),
                not re.search(r'(?i)business|collab|contact|hello|hi@|inquir|booking|work|partner|team|mgmt|management', u), len(e))
    return sorted(cands, key=key)[0]


def find_email(lead, deep=True):
    """(email, where) or ('', '')"""
    text = ' '.join(str(lead.get(k) or '') for k in ('about', 'video_snips', 'contacts'))
    text += ' ' + str((lead.get('latest_video') or {}).get('description') or '')
    e = _best(emails_in(text), lead)
    if e: return e, 'their YouTube text'
    if not deep: return '', ''
    tried = set()
    for u in list(dict.fromkeys(m.group(0).rstrip('.,)') for m in BIO.finditer(text)))[:3]:   # link-in-bio pages
        tried.add(u)
        try: page = _get(u)
        except Exception: continue
        e = _best(emails_in(page), lead)
        if e: return e, 'their link-in-bio page'
        for site in [x.rstrip('.,)"\'') for x in URL.findall(page) if not SOCIAL.search(x) and not BIO.search(x)][:2]:   # their site linked from the bio page
            if site in tried: continue
            tried.add(site)
            try:
                e = C.site_email(site)
                if e: return e, 'their website (via link-in-bio)'
            except Exception: pass
    if lead.get('website') and lead['website'] not in tried:
        try:
            e = C.site_email(lead['website'])
            if e: return e, 'their website'
        except Exception: pass
        try:   # deobfuscated contact page text the plain search misses
            base = re.match(r'https?://[^/]+', lead['website']).group(0)
            for p in ('/contact', '/about', ''):
                e = _best(emails_in(_get(base + p)), lead)
                if e: return e, 'their website'
        except Exception: pass
    return '', ''


_JOB = {'running': False, 'stop': False}


def find_emails(progress=lambda d: None, stop=None, max_leads=None, pause=lambda: False):
    """background sweep over every lead with no email (no YouTube quota). Retries a lead at most every 14 days."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if _JOB['running']: return {'busy': True}
    _JOB.update(running=True, stop=False)
    try:
        cut = (_today() - timedelta(days=14)).isoformat()
        todo = [l for l in C.leads_ro() if not l.get('email') and l.get('status', 'new') in ('new', 'skip') and (l.get('email_searched') or '') < cut]
        if max_leads: todo = todo[:max_leads]
        got, done, found, last = {}, [0], [0], [time.time()]
        def one(l):
            while pause() and not _JOB['stop']: time.sleep(2)   # a search is running: it gets the whole PC + connection
            if _JOB['stop']: return l['channel_id'], ('', '')
            try: return l['channel_id'], find_email(l)
            except Exception: return l['channel_id'], ('', '')
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(one, l) for l in todo]
            for f in as_completed(futs):
                cid, (e, src) = f.result(); done[0] += 1
                got[cid] = (e, src)
                if e: found[0] += 1
                if done[0] % 25 == 0 or done[0] == len(todo): progress({'done': done[0], 'total': len(todo), 'found': found[0]})
                if (len(got) >= 300 or time.time() - last[0] > 90) and not pause():   # saving 6,000+ leads is heavy: do it rarely, never mid-search
                    _apply(got); got = {}; last[0] = time.time()
        _apply(got)
        n = sum(1 for l in C.leads_ro() if l.get('email_src') and l.get('email_found_on') == _today().isoformat())
        return {'checked': len(todo), 'found': n}
    finally: _JOB['running'] = False


def _apply(got):
    if not got: return
    day = _today().isoformat()
    def f(L):
        for x in L:
            r = got.get(x['channel_id'])
            if not r: continue
            x['email_searched'] = day
            if r[0] and not x.get('email'):
                x['email'] = r[0]; x['email_src'] = r[1]; x['email_found_on'] = day
                ck = check_email(r[0]); x['email_check'] = ck
    C.mutate(f)


# =====================================================================================================
# 4) EMAIL CHECK: can this address actually receive mail? (syntax, typos, no-reply, domain has mail servers)
# =====================================================================================================
BIG = {'gmail.com', 'googlemail.com', 'outlook.com', 'hotmail.com', 'live.com', 'msn.com', 'yahoo.com', 'icloud.com', 'me.com', 'mac.com', 'aol.com',
       'proton.me', 'protonmail.com', 'gmx.com', 'gmx.de', 'zoho.com', 'yandex.com', 'mail.com', 'hotmail.co.uk', 'yahoo.co.uk', 'outlook.co.uk', 'fastmail.com'}
TYPO = {'gmial.com': 'gmail.com', 'gamil.com': 'gmail.com', 'gmai.com': 'gmail.com', 'gmail.co': 'gmail.com', 'gmail.con': 'gmail.com', 'gnail.com': 'gmail.com',
        'hotmial.com': 'hotmail.com', 'hotmail.co': 'hotmail.com', 'yahooo.com': 'yahoo.com', 'yaho.com': 'yahoo.com', 'outlok.com': 'outlook.com', 'iclod.com': 'icloud.com'}
DISPOSABLE = re.compile(r'(?i)@(mailinator|guerrillamail|10minutemail|tempmail|temp-mail|yopmail|trashmail|sharklasers|getnada|dispostable)\.')
_MX = {}


def _mx(dom):
    """True = has mail servers, False = domain can't receive mail, None = couldn't tell (offline)"""
    if dom in _MX: return _MX[dom]
    res = None
    for url in (f'https://dns.google/resolve?name={dom}&type=MX', f'https://cloudflare-dns.com/dns-query?name={dom}&type=MX'):
        try:
            d = json.loads(_get(url, timeout=5, headers={'accept': 'application/dns-json'}))
            if d.get('Status') == 3: res = False; break   # NXDOMAIN: the domain doesn't exist
            if any(a.get('type') == 15 for a in d.get('Answer', []) or []): res = True; break
            a = json.loads(_get(url.replace('type=MX', 'type=A'), timeout=5, headers={'accept': 'application/dns-json'}))
            res = bool(a.get('Answer')); break   # no MX but a website: mail usually still works
        except Exception: continue
    if res is not None: _MX[dom] = res
    return res


FREE = {'gmail.com', 'googlemail.com', 'yahoo.com', 'hotmail.com', 'outlook.com', 'icloud.com', 'live.com', 'aol.com', 'proton.me', 'protonmail.com', 'me.com', 'msn.com',
        'gmx.com', 'yahoo.co.uk', 'hotmail.co.uk', 'mail.com', 'zoho.com', 'yandex.com'}
AGENCY_WORDS = re.compile(r'(?i)(talent|management|mgmt|agency|influen|creators?(group|agency)|media(group)?\b|partnerships?|represent)')
_AG = [None, set()]


def agency_domains():
    """domains that several different creators use = a management agency (handles brand deals, rarely forwards editing offers)"""
    L = C.leads_ro()
    if _AG[0] is L: return _AG[1]
    cnt = {}
    for l in L:
        e = (l.get('email') or '').lower()
        if '@' in e:
            d = e.split('@')[1]
            if d not in FREE: cnt.setdefault(d, set()).add(l['channel_id'])
    _AG[0], _AG[1] = L, {d for d, ids in cnt.items() if len(ids) >= 3}
    return _AG[1]


def is_agency(e):
    e = (e or '').lower()
    if '@' not in e: return False
    u, d = e.split('@')
    return d in agency_domains() or (d not in FREE and bool(AGENCY_WORDS.search(d)) and not AGENCY_WORDS.search(u))


def check_email(e):
    r = _check_email(e); r['email'] = (e or '').strip()
    if r.get('ok') is not False and is_agency(e): r['agency'] = True; r['why'] = 'a management agency address (brand deals): it may not reach the creator'
    if r.get('ok') is not False and not C.clean_email(e): r = {'ok': False, 'why': 'not a real contact address', 'email': (e or '').strip()}
    return r


def _check_email(e):
    e = (e or '').strip().lower()
    if not re.fullmatch(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', e): return {'ok': False, 'why': "that isn't a valid email address"}
    u, d = e.split('@')
    if d in TYPO: return {'ok': False, 'why': f'typo? probably {u}@{TYPO[d]}', 'fix': f'{u}@{TYPO[d]}'}
    if re.match(r'(?i)(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounce)', u): return {'ok': False, 'why': 'a no-reply address: nobody reads it'}
    if DISPOSABLE.search(e): return {'ok': False, 'why': 'a throwaway address'}
    if d in BIG: return {'ok': True, 'why': 'real mail provider'}
    mx = _mx(d)
    if mx is False: return {'ok': False, 'why': f'{d} has no mail server: it would bounce'}
    if mx is None: return {'ok': None, 'why': "couldn't check right now"}
    return {'ok': True, 'why': 'domain receives email'}


def check_all(progress=lambda d: None):
    from concurrent.futures import ThreadPoolExecutor
    todo = [l for l in C.leads_ro() if l.get('email') and not (l.get('email_check') or {}).get('ok') is True and l.get('status', 'new') in ('new', 'drafted')]
    res = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        for l, r in zip(todo, ex.map(lambda l: check_email(l['email']), todo)): res[l['channel_id']] = r
    def f(L):
        for x in L:
            if x['channel_id'] in res: x['email_check'] = res[x['channel_id']]
    C.mutate(f)
    return {'checked': len(todo), 'bad': sum(1 for r in res.values() if r.get('ok') is False)}


# =====================================================================================================
# 15) WARM-UP AUTOPILOT: how many cold emails today, for a new sending account
# =====================================================================================================
WARMUP = [0, 5, 10, 15, 20, 25]   # per day, by week (week 1 = normal emails only)


def sent_today():
    t = _today(); n = 0
    for l in C.leads_ro():
        o = l.get('outreach') or {}
        for s in [o.get('sent_at')] + list(o.get('followups') or []):
            d = _dt(s)
            if d and d.astimezone().date() == t: n += 1
        d = _dt(o.get('draft_at'))
        if l.get('status') == 'drafted' and d and d.astimezone().date() == t: n += 1   # opened today, about to be sent
    return n


def warmup():
    S = C.load_settings(); w = S.get('warmup') or {}
    sent = sent_today()
    if not w.get('start'): return {'on': False, 'sent_today': sent, 'limit': None, 'left': None}
    try: start = datetime.fromisoformat(w['start']).date()
    except Exception: return {'on': False, 'sent_today': sent, 'limit': None, 'left': None}
    day = (_today() - start).days; wk = max(0, day // 7)
    limit = int(w.get('max', 30)) if wk >= len(WARMUP) else WARMUP[wk]
    nxt = None if wk >= len(WARMUP) - 1 else {'in_days': 7 - day % 7, 'limit': WARMUP[wk + 1]}
    return {'on': True, 'start': start.isoformat(), 'day': day + 1, 'week': wk + 1, 'limit': limit, 'sent_today': sent, 'left': max(0, limit - sent), 'next': nxt,
            'tip': 'Week 1: only normal emails to friends and family, get replies. Cold emails start next week.' if wk == 0 else
                   'Spread your emails through the day, keep bounces at zero.'}


def set_warmup(start):
    S = C.load_settings()
    if start: datetime.fromisoformat(start); S['warmup'] = {'start': start, 'max': (S.get('warmup') or {}).get('max', 30)}
    else: S.pop('warmup', None)
    C.save_settings(S); return warmup()


# =====================================================================================================
# 6, 7, 19) TIMING SIGNALS (computed when a channel is checked; see analyze in sr_core)
# =====================================================================================================
def signals(info, vids):
    """('editor_left', why) / ('slowing', why) / ('pays_editor', why) from their recent videos"""
    out = []
    try:
        ed = C.ls().editor_credits
        if len(vids) >= 8:
            new_n, _ = ed(vids[:4]); old_n, who = ed(vids[4:])
            if old_n >= 2 and new_n == 0: out.append(('editor_left', 'credited an editor (' + ', '.join(who[:2]) + ') before, not in the latest videos: may need a new editor'))
        n, who = ed(vids)
        if n and not any(s[0] == 'editor_left' for s in out): out.append(('pays_editor', 'pays an editor (' + ', '.join(who[:2]) + ')'))
    except Exception: pass
    try:
        lv = [v for v in vids if (v.get('duration_seconds') or 0) >= 240 or v.get('was_live')]
        ds = sorted((_dt(v.get('published_raw')) for v in lv if _dt(v.get('published_raw'))), reverse=True)
        if len(ds) >= 6:
            gaps = [(ds[i] - ds[i + 1]).days for i in range(len(ds) - 1)]
            usual = sorted(gaps[2:])[len(gaps[2:]) // 2] or 1
            now_gap = max((datetime.now(timezone.utc) - ds[0]).days, gaps[0], gaps[1])
            if usual <= 14 and now_gap >= max(2.2 * usual, usual + 6) and now_gap <= 75:
                out.append(('slowing', f'used to upload every ~{usual} days, now {now_gap} days: may be overwhelmed'))
    except Exception: pass
    return out


# =====================================================================================================
# 2) LOOKALIKES: peers of your best leads (their featured channels + creators commenting on their videos)
# =====================================================================================================
def lookalikes(run, seeds=None, max_seeds=25):
    L = C.ls(); S = C.load_settings(); leads = C.leads_ro()
    if seeds is None:
        won = [l for l in leads if l.get('status') in REPLIED]
        high = sorted((l for l in leads if l.get('tier') == 'HIGH' and l.get('status', 'new') in ('new', 'contacted', 'followup', 'drafted')),
                      key=lambda l: -(l.get('score') or 0))
        done = set(S.get('lookalike_done') or [])
        seeds = [l for l in won + high if l['channel_id'] not in done][:max_seeds]
    existing = {l['channel_id'] for l in leads}
    try: processed = set(L.load_processed_ids())
    except Exception: processed = set()
    total, found, cnt = len(seeds), [], {'checked': 0, 'seeds': 0}
    lk = threading.Lock()
    def one_seed(s):
        if run.stop: return
        cid = s['channel_id']; ids = []
        try:
            info = L.load_cached_channel(cid) or L.get_channel_info(cid) or {}
            for f in info.get('featured_channels') or []:
                m = re.search(r'UC[\w-]{22}', str(f))
                if m: ids.append(m.group(0))
        except Exception: pass
        try:
            vids = [v for v in (run.videos(cid, 15) or []) if (v.get('duration_seconds') or 0) >= 240][:2]
            for v in vids:   # creators comment on each other's videos: 1 quota unit per 100 comments
                r = L.execute_with_rotation(lambda yt, vid=v['video_id']: yt.commentThreads().list(part='snippet', videoId=vid, maxResults=100, order='relevance', textFormat='plainText').execute(), 1)
                for it in (r or {}).get('items', []):
                    a = (((it.get('snippet') or {}).get('topLevelComment') or {}).get('snippet') or {}).get('authorChannelId', {}).get('value')
                    if a: ids.append(a)
        except Exception as e: run.log(f'comments for {s.get("title")}: {e}')
        with lk:
            cand = [c for c in dict.fromkeys(ids) if c != cid and c not in existing and c not in processed]
            existing.update(cand)
        mode = s.get('mode') if s.get('mode') in ('business', 'creators') else 'business'
        sn = s.get('search_niche') or s.get('niche')
        cand = run._prefilter(cand, run.creator(mode, sn), S)
        run.log(f'like {s.get("title")}: {len(ids)} related channels, {len(cand)} worth checking')
        for c, lead in run._check_many(cand, mode, sn or 'similar', 'lookalike: ' + (s.get('title') or ''), S):
            with lk:
                cnt['checked'] += 1
                if lead:
                    lead.setdefault('reasons', []).insert(0, f'similar to {s.get("title")}')
                    found.append(lead); run.ev('lead', lead); C.add_lead(lead); C.sheet_mark()
                if cnt['checked'] % 10 == 0: run.ev('checked', cnt['checked'])
            if run.stop: break
        with lk:
            cnt['seeds'] += 1; run.ev('progress', {'i': cnt['seeds'], 'n': total, 'q': 'like ' + (s.get('title') or ''), 'done': cnt['seeds'], 'total': total + 1})
            S2 = C.load_settings(); S2['lookalike_done'] = (list(S2.get('lookalike_done') or []) + [cid])[-3000:]; C.save_settings(S2)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as ex: list(ex.map(one_seed, seeds))   # 6 of your best leads at a time
    checked = cnt['checked']
    run.ev('done', {'checked': checked, 'found': len(found), 'stopped': run.stop, 'searches': total})
    return found


# =====================================================================================================
# 18) HIRING RADAR: fresh "looking for a video editor" posts
# =====================================================================================================
RADAR = [('forhire', 'video editor'), ('forhire', 'youtube editor'), ('hiring', 'video editor'), ('freelance_forhire', 'video editor'),
         ('VideoEditingRequests', 'paid'), ('NewTubers', 'hiring editor'), ('youtubers', 'looking for editor'), ('PartneredYoutube', 'editor')]
HIRE = re.compile(r'(?i)\[?\s*hiring\s*\]?|looking for (an? )?(video |youtube |long[- ]form )?editor|need(ing)? (an? )?(video |youtube )?editor|paid')
FORHIRE = re.compile(r'(?i)\[\s*for hire\s*\]|\bfor hire\b')


def radar(limit=40):
    S = C.load_settings(); seen = set(S.get('radar_seen') or []); posts, errs = [], []
    for sub, q in RADAR:
        url = f'https://www.reddit.com/r/{sub}/search.json?' + urllib.parse.urlencode({'q': q, 'restrict_sr': 1, 'sort': 'new', 't': 'week', 'limit': 25})
        try: d = json.loads(_get(url, timeout=10, headers={'User-Agent': 'SwipeReachStudio/1.0 (job radar)'}))
        except Exception as e: errs.append(f'r/{sub}: {e}'); continue
        for c in (d.get('data') or {}).get('children', []):
            p = c.get('data') or {}; t = p.get('title') or ''; body = p.get('selftext') or ''
            if FORHIRE.search(t) or not HIRE.search(t + ' ' + body[:400]) or not re.search(r'(?i)edit', t + ' ' + body[:600]): continue
            if p.get('over_18'): continue
            posts.append({'id': p.get('id'), 'title': t, 'text': body[:4000], 'url': 'https://www.reddit.com' + (p.get('permalink') or ''),
                          'where': 'r/' + sub, 'when': datetime.fromtimestamp(p.get('created_utc') or 0, timezone.utc).isoformat()[:16],
                          'author': p.get('author'), 'new': p.get('id') not in seen})
    uniq = {}
    for p in sorted(posts, key=lambda p: p['when'], reverse=True): uniq.setdefault(p['id'], p)
    out = list(uniq.values())[:limit]
    S['radar_seen'] = (list(seen) + [p['id'] for p in out if p['id'] not in seen])[-2000:]; C.save_settings(S)
    return {'posts': out, 'errors': errs[:3]}


# =====================================================================================================
# 11) PRICE SUGGESTION
# =====================================================================================================
HIGH_PAY = {'US', 'CA', 'GB', 'UK', 'AU', 'NZ', 'IE', 'DE', 'NL', 'CH', 'NO', 'SE', 'DK', 'FI', 'AT', 'SG', 'AE'}


def price(lead):
    """a sensible per-video rate range for a 10-20 min long-form edit, from what they can likely afford"""
    mv = int(lead.get('median_views') or 0); subs = int(lead.get('subs') or 0)
    r = ' '.join(lead.get('reasons') or [])
    if mv >= 100000 or subs >= 300000: lo, hi = 350, 700
    elif mv >= 30000 or subs >= 100000: lo, hi = 200, 400
    elif mv >= 8000 or subs >= 30000: lo, hi = 120, 250
    else: lo, hi = 70, 150
    why = []
    if re.search(r'sponsor', r): lo, hi = lo * 1.2, hi * 1.25; why.append('has sponsors')
    if re.search(r'courses|coaching|sells|own website|runs a business', r): lo, hi = lo * 1.15, hi * 1.2; why.append('sells something')
    if re.search(r'pays an editor|credits an editor', r): lo, hi = lo * 1.1, hi * 1.15; why.append('already pays an editor')
    cc = str(lead.get('country') or '').upper()
    if cc in HIGH_PAY: why.append(f'based in {cc}')
    elif cc and cc not in ('N/A', ''): lo, hi = lo * 0.75, hi * 0.8; why.append(f'based in {cc} (usually lower budgets)')
    # the course's runtime formula: base is for an ~11.5 min video, minus $15 a minute under, plus $10 a minute over
    # (scaled to this channel's tier, so a big channel's minute is worth more than a small one's)
    mins = _typical_minutes(lead)
    if mins:
        f = ((lo + hi) / 2) / 200.0; adj = (mins - 11.5) * (10 if mins > 11.5 else 15) * f
        adj = max(adj, -0.45 * lo); lo, hi = lo + adj, hi + adj
        if abs(mins - 11.5) >= 2: why.append(f'their videos run ~{round(mins)} min')
    rnd = lambda x: int(round(x / 10.0) * 10)
    span = f'~{round(mins)} min video' if mins else '10-20 min video'
    return {'low': rnd(lo), 'high': rnd(hi), 'text': f'${rnd(lo)}-{rnd(hi)} per {span}', 'why': ', '.join(why) or 'based on their views',
            'monthly': f'${rnd(lo * 4 * 0.9)}-{rnd(hi * 4 * 0.9)}/month for 4 videos', 'minutes': round(mins) if mins else None}

def _typical_minutes(lead):
    """how long their videos usually are: the research's newest uploads, else the latest video's length"""
    t = (lead.get('research') or {}).get('typical_len')
    if t: return t / 60
    d = str((lead.get('latest_video') or {}).get('duration') or '')
    m = re.match(r'(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?$', d.strip())
    if m and any(m.groups()):
        h, mn, s = (int(x or 0) for x in m.groups()); sec = h * 3600 + mn * 60 + s
        if sec >= 180: return min(sec, 3 * 3600) / 60
    return None


# =====================================================================================================
# 12, 23) PHONE ALERTS (ntfy: free app, no account)
# =====================================================================================================
def ntfy_topic(create=False):
    S = C.load_settings(); t = S.get('ntfy_topic')
    if not t and create:
        t = 'swipereach-' + ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(12)); S['ntfy_topic'] = t; C.save_settings(S)
    return t


def notify(title, msg, url=None):
    t = C.load_settings().get('ntfy_topic')
    if not t: return False
    try:
        h = {'Title': title.encode('ascii', 'ignore').decode() or 'SwipeReach', 'Tags': 'tada'}
        if url: h['Click'] = url
        req = urllib.request.Request('https://ntfy.sh/' + t, data=msg.encode('utf-8'), headers=h, method='POST')
        urllib.request.urlopen(req, timeout=8).read(); return True
    except Exception: return False


# =====================================================================================================
# 10) REPLY DRAFTS
# =====================================================================================================
def _text_of(payload):
    import base64
    if not payload: return ''
    if payload.get('mimeType', '').startswith('text/plain') and (payload.get('body') or {}).get('data'):
        return base64.urlsafe_b64decode(payload['body']['data'] + '==').decode('utf-8', 'ignore')
    for p in payload.get('parts') or []:
        t = _text_of(p)
        if t: return t
    if (payload.get('body') or {}).get('data'):
        h = base64.urlsafe_b64decode(payload['body']['data'] + '==').decode('utf-8', 'ignore'); return re.sub(r'<[^>]+>', ' ', h)
    return ''


def their_last_reply(lead):
    import sr_compose as X
    svc = X.gmail(); me = X._me(svc); o = lead.get('outreach') or {}
    t = svc.users().threads().get(userId='me', id=o['thread_id'], format='full').execute()
    hdr = lambda m, k: next((h['value'] for h in m.get('payload', {}).get('headers', []) if h['name'] == k), '')
    theirs = [m for m in t['messages'] if 'DRAFT' not in m.get('labelIds', []) and me not in hdr(m, 'From').lower()]
    if not theirs: return ''
    txt = _text_of(theirs[-1].get('payload'))
    txt = re.split(r'(?m)^On .{5,80}wrote:\s*$|^>|^-{2,}\s*Original Message', txt)[0]   # just their new words, not the quoted history
    return txt.strip()[:3000]


def kind_of(reply):
    r = (reply or '').lower()
    if re.search(r"\b(not interested|no thanks|no thank you|we('re| are) good|already have|not looking|pass on this|unsubscribe|stop emailing)\b", r): return 'no'
    if re.search(r'\b(rate|rates|price|pricing|cost|charge|budget|how much|per video|quote)\b', r): return 'price'
    if re.search(r'\b(sure|yes|yeah|yep|go ahead|send it|sounds good|love to see|happy to see|would love|let.?s see|absolutely|ok|okay)\b', r): return 'sure'
    return 'question'


def call_slots(lead, n=2):
    """two specific times for a quick call, in THEIR time (Josh: 'I'm free Tuesday at 2PM or Thursday at 4PM'). Setting call_slots overrides."""
    own = (C.load_settings().get('call_slots') or '').strip()
    if own: return own
    off = TZ.get(str(lead.get('country') or '').upper(), -5)
    local = datetime.now(timezone.utc) + timedelta(hours=off); out = []; d = local + timedelta(days=1)
    hours = [14, 16]
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5: out.append(f"{d.strftime('%A')} at {(hours[len(out)] - 1) % 12 + 1} {'PM' if hours[len(out)] >= 12 else 'AM'}")
    return ' or '.join(out) + ' your time'


def reply_text(lead, reply):
    """their reply -> your answer: Claude with your master doc when it can, otherwise your own short templates"""
    import sr_compose as X
    k = kind_of(reply); n = lead.get('first_name') or ''; p = price(lead)
    trial = lead.get('status') in ('pitched', 'client') or bool(lead.get('sample_sent'))   # they've seen the 15-20 s edit
    slots = call_slots(lead); ins = (lead.get('outreach') or {}).get('style') == 'insight'
    tmpl = {'sure': (f"Awesome{', ' + n if n else ''}! I'll put together a quick 15-20 second version so you can see exactly what I mean, and send it over in the next day or two 🙂 "
                     f"Happy to walk you through it on a quick call too. I'm free {slots}." if ins else
                     f"Awesome{', ' + n if n else ''}! I'll get started on it and send it over in the next day or two 🙂 Is there a video you'd like me to use, or should I pick one?"),
            'price': f"Great question! For videos like yours I usually charge around {re.sub(r' per .*$', '', p['text'])} per video ({p.get('monthly', '')} as a monthly setup), depending on length and how much "
                     f"editing it needs. Happy to do the first short sample free so you can see if it's a fit. Want me to send it over?",
            'price_later': f"Good question{', ' + n if n else ''}! It depends on the length and how much editing each video needs. Easiest is I send the 15-20 second edit first so you can see the fit, then we hop on a quick call and I'll give you a price that matches. I'm free {slots}.",
            'no': "Totally understand, thanks for getting back to me! If anything changes down the line, feel free to reach out anytime.",
            'question': f"Thanks for getting back to me{', ' + n if n else ''}! Easiest is a quick call so I can answer properly. I'm free {slots}."}
    try:
        prompt = (X.VOICE + "\nYou are replying, as Ritch (long-form video editor), to a creator who answered his cold email. Use Ritch's rules below. "
                  "Short (under 80 words), warm, human, no sign-off, no subject. If they said yes to the free 15-20 second sample, say you'll send it in a day or two. "
                  + (f"If they ask about price, a fair range for them is {p['text']}, and as an anchor {p.get('monthly', '')} as a regular monthly setup (only give prices if they asked). " if trial else
                     "NO PRICE YET: they haven't seen the free 15-20 second edit. If they ask about price, say it depends on length and complexity, you'll send the edit first so they can see the fit, then a price on a quick call. ") +
                  f"Editor Josh's rule: once they reply, the goal is a quick call. Don't explain what you do or type paragraphs. When it fits (price, questions, or after the edit), offer two specific times: 'I'm free {slots}.' " +
                  ("They answered an insight email ('want me to show you?'): if they said yes, say you'll put together a quick 15-20 second version showing exactly what you meant, send it in a day or two, and offer the call times. " if ins else '') +
                  "If they said sure, either say you'll send the edit in a day or two or ask what style they'd like. If they decline, be gracious in one or two lines.\n"
                  "Ritch's rules:\n" + X._rules()[:6000] + f"\n\nTheir channel: {lead.get('title')} ({lead.get('niche')}). Their reply:\n<<<\n{reply}\n>>>\n"
                  'Reply ONLY with JSON: {"body": ""}')
        m = re.search(r'\{.*\}', X.ask_claude(prompt, 120), re.S)
        b = X.fix(json.loads(m.group(0))['body']).strip()
        if b: return {'body': b, 'kind': k, 'engine': 'claude'}
    except Exception: pass
    return {'body': tmpl['price_later' if k == 'price' and not trial else k], 'kind': k, 'engine': 'template'}


def reply_draft(lead):
    import sr_compose as X
    if not (lead.get('outreach') or {}).get('thread_id'): return {'error': 'No email thread for this lead yet'}
    r = their_last_reply(lead)
    if not r: return {'error': "Couldn't find their reply in the thread"}
    d = reply_text(lead, r)
    did = X.followup_draft(lead, 0, d['body'])
    return dict(d, draft_id=did, their_reply=r[:600])


# =====================================================================================================
# 9) SAMPLE EDIT KIT: the best 90 seconds of their video, downloaded and ready to edit
# =====================================================================================================
def _pick_moment(lead, dur):
    """seconds to start at: Claude picks from the transcript when it can, else ~35% in (past the intro, before the outro)"""
    import sr_compose as X
    tr = lead.get('transcript') or ''
    if tr and dur:
        try:
            prompt = (f"This is the transcript of a {int(dur // 60)}-minute YouTube video. A video editor wants to re-edit a 60-90 second stretch to show the creator "
                      "what his editing would add: pick the most engaging, self-contained moment (a story beat, a reveal, a strong explanation), not the intro or outro. "
                      "Estimate where it starts as a fraction of the video (0-1).\nTranscript:\n" + tr[:12000] + '\nReply ONLY with JSON: {"start_fraction": 0.4, "why": ""}')
            m = re.search(r'\{.*\}', X.ask_claude(prompt, 90, light=True), re.S); d = json.loads(m.group(0))
            f = min(0.85, max(0.08, float(d['start_fraction'])))
            return int(dur * f), d.get('why') or 'picked from the transcript'
        except Exception: pass
    return int(max(30, dur * 0.35)) if dur else 120, 'about a third in (past the intro)'


def sample_kit(lead, log=lambda m: None):
    import sr_compose as X, subprocess
    vid = (lead.get('latest_video') or {}).get('video_id')
    if not vid: return {'error': 'No latest video for this lead'}
    yd, ff = X._tool('yt-dlp'), X._tool('ffmpeg')
    if not yd or not ff: return {'error': 'yt-dlp / ffmpeg missing in C:\\ZXP\\bin'}
    try: X.lead_transcript(lead)
    except Exception: pass
    dur = 0
    try:
        p = subprocess.run([yd] + X._jsrt(yd) + ['--no-warnings', '--print', 'duration', 'https://www.youtube.com/watch?v=' + vid], capture_output=True, text=True, timeout=60, creationflags=X.NOFLAGS)
        dur = float((p.stdout or '0').strip().splitlines()[0])
    except Exception: pass
    start, why = _pick_moment(lead, dur)
    end = start + 95
    safe = re.sub(r'[^\w\- ]', '', lead.get('title') or vid).strip()[:60] or vid
    d = os.path.join(os.path.expanduser('~'), 'Videos', 'SwipeReach Samples', safe); os.makedirs(d, exist_ok=True)
    out = os.path.join(d, f'{safe} - {start // 60}m{start % 60:02d}s.mp4')
    log(f'downloading {start // 60}:{start % 60:02d}-{end // 60}:{end % 60:02d} of their latest video')
    p = subprocess.run([yd] + X._jsrt(yd) + ['--no-warnings', '--no-playlist', '-f', 'bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b',
                        '--merge-output-format', 'mp4', '--download-sections', f'*{start}-{end}', '--force-keyframes-at-cuts', '--ffmpeg-location', ff,
                        '-o', out, '--force-overwrites', 'https://www.youtube.com/watch?v=' + vid], capture_output=True, text=True, timeout=600, creationflags=X.NOFLAGS)
    ok = os.path.exists(out) and os.path.getsize(out) > 100000
    with open(os.path.join(d, 'about this sample.txt'), 'w', encoding='utf-8') as f:
        f.write(f"{lead.get('title')}\nVideo: https://www.youtube.com/watch?v={vid}&t={start}s\nClip: {start // 60}:{start % 60:02d} to {end // 60}:{end % 60:02d} ({why})\n"
                f"Edit 15-20 seconds of this into your best work, then reply in the same Gmail thread.\n\nTranscript:\n{lead.get('transcript') or '(not available)'}\n")
    if not ok: return {'error': 'YouTube blocked the download for this video (' + ((p.stderr or '').strip().splitlines() or [''])[-1][:160] + '). The folder has the link and timestamp.', 'folder': d}
    return {'ok': True, 'folder': d, 'file': out, 'start': start, 'why': why}


# =====================================================================================================
# 17) SPAM CHECK for one email
# =====================================================================================================
SPAMMY = re.compile(r"(?i)\b(free money|guarantee(d)?|100% free|act now|limited time|click here|buy now|risk[- ]free|winner|cash bonus|no obligation|"
                    r"special promotion|best price|cheap|discount|earn \$|make money|increase (your )?(sales|revenue)|dear (sir|madam|friend)|urgent)\b")


def spam_check(subject, body, has_img=False):
    s, b = subject or '', re.sub(r'\[IMAGE\]', '', body or '')
    issues, pts = [], 0
    if SPAMMY.search(s + ' ' + b): issues.append('spammy words: "' + SPAMMY.search(s + ' ' + b).group(0) + '"'); pts += 3
    links = len(re.findall(r'https?://', b))
    if links >= 2: issues.append(f'{links} links (keep it to 0-1 in a first email)'); pts += 2
    elif links == 1: pts += 0.5
    if re.search(r'(bit\.ly|tinyurl|geni\.us|goo\.gl)', b): issues.append('link shortener (looks like spam)'); pts += 3
    if s.isupper() and len(s) > 4: issues.append('subject in ALL CAPS'); pts += 2
    if s.count('!') or b.count('!') > 3: issues.append('too many "!"'); pts += 1
    if re.search(r'\$\d|\d+% off', s + ' ' + b): issues.append('prices or % in a first email'); pts += 1
    w = len(b.split())
    if w > 160: issues.append(f'{w} words (cold emails under ~120 get more replies)'); pts += 1
    if has_img and links: issues.append('picture + link together: pick one'); pts += 1
    if not re.search(r'\b(hey|hi|hello)\b', b[:40], re.I): issues.append('no greeting'); pts += 0.5
    level = 'good' if pts < 1.5 else 'ok' if pts < 3.5 else 'risky'
    return {'level': level, 'issues': issues, 'score': round(pts, 1)}


# =====================================================================================================
# 16) SEND AT THEIR MORNING
# =====================================================================================================
TZ = {'US': -5, 'CA': -5, 'MX': -6, 'BR': -3, 'AR': -3, 'GB': 0, 'UK': 0, 'IE': 0, 'PT': 0, 'ES': 1, 'FR': 1, 'DE': 1, 'NL': 1, 'BE': 1, 'IT': 1, 'CH': 1, 'AT': 1,
      'SE': 1, 'NO': 1, 'DK': 1, 'PL': 1, 'CZ': 1, 'FI': 2, 'GR': 2, 'RO': 2, 'ZA': 2, 'IL': 2, 'TR': 3, 'AE': 4, 'IN': 5.5, 'PK': 5, 'BD': 6, 'TH': 7, 'VN': 7,
      'ID': 7, 'MY': 8, 'SG': 8, 'PH': 8, 'HK': 8, 'CN': 8, 'TW': 8, 'JP': 9, 'KR': 9, 'AU': 10, 'NZ': 12}


def their_morning(lead, hour=9):
    off = TZ.get(str(lead.get('country') or '').upper(), -5)   # unknown: most of your leads are North American
    now = datetime.now(timezone.utc); local = now + timedelta(hours=off)
    t = local.replace(hour=hour, minute=random.randint(0, 40), second=0, microsecond=0)
    if t <= local + timedelta(minutes=10): t += timedelta(days=1)
    if t.weekday() >= 5: t += timedelta(days=7 - t.weekday())   # weekends: Monday morning
    return (t - timedelta(hours=off)).astimezone(timezone.utc)


def queue():
    return list(C.load_settings().get('send_queue') or [])


def schedule(cid, draft_id, at):
    S = C.load_settings(); q = [x for x in (S.get('send_queue') or []) if x['cid'] != cid]
    q.append({'cid': cid, 'draft_id': draft_id, 'at': at.isoformat()}); S['send_queue'] = q; C.save_settings(S)


def unschedule(cid):
    S = C.load_settings(); S['send_queue'] = [x for x in (S.get('send_queue') or []) if x['cid'] != cid]; C.save_settings(S)


def send_due():
    """called every 30 s by the app: sends drafts whose time has come (only while the app is open)"""
    import sr_compose as X
    S = C.load_settings(); q = S.get('send_queue') or []; now = datetime.now(timezone.utc); sent, keep, errs = [], [], []
    for x in q:
        if _dt(x['at']) and _dt(x['at']) <= now:
            ld = next((l for l in C.leads_ro() if l.get('channel_id') == x['cid']), {}) or {}
            if ld.get('status') in ('replied', 'pitched', 'meeting', 'client', 'no_answer', 'bounced', 'not_interested'):
                continue   # they answered (or it ended) since this was timed: drop it, leave the draft for you
            try:
                X.gmail().users().drafts().send(userId='me', body={'id': x['draft_id']}).execute(); sent.append(x['cid'])
            except Exception as e:
                if 'notFound' in str(e) or '404' in str(e): sent.append(x['cid'])   # you sent or deleted it yourself
                else: errs.append(str(e)[:200]); keep.append(x)
        else: keep.append(x)
    if len(keep) != len(q): S = C.load_settings(); S['send_queue'] = keep; C.save_settings(S)
    return {'sent': sent, 'errors': errs}


# =====================================================================================================
# 5, 14) WHAT WORKS: reply rates by niche / size / country / style / subject
# =====================================================================================================
def _size(s):
    s = int(s or 0)
    return '<10k' if s < 10000 else '10-50k' if s < 50000 else '50-150k' if s < 150000 else '150k+'


def insights(min_n=3):
    sent = [l for l in C.leads_ro() if (l.get('outreach') or {}).get('sent_at')]
    def table(key):
        g = {}
        for l in sent:
            k = key(l) or '?'; a = g.setdefault(k, [0, 0]); a[0] += 1; a[1] += l.get('status') in REPLIED
        rows = [{'k': k, 'sent': a[0], 'replied': a[1], 'rate': round(100 * a[1] / a[0])} for k, a in g.items() if a[0] >= min_n]
        return sorted(rows, key=lambda r: (-r['rate'], -r['sent']))
    return {'sent': len(sent), 'replied': sum(1 for l in sent if l.get('status') in REPLIED),
            'niche': table(lambda l: l.get('niche')), 'size': table(lambda l: _size(l.get('subs'))), 'country': table(lambda l: (l.get('country') or '?').upper()),
            'style': table(lambda l: (l.get('outreach') or {}).get('style')), 'subject': table(lambda l: ((l.get('outreach') or {}).get('subject') or '').lower()[:60]),
            'type': table(lambda l: 'Creator' if l.get('mode') == 'creators' else 'Business')}


def niche_boost():
    """+ points for niches that reply more than your average, - for ones that never do (needs a few sends)"""
    ins = insights(min_n=4); avg = (ins['replied'] / ins['sent']) if ins['sent'] else 0
    return {r['k']: max(-10, min(15, (r['rate'] / 100 - avg) * 60)) for r in ins['niche']} if ins['sent'] >= 15 else {}


def winning_subjects():
    return [r['k'] for r in insights(min_n=2)['subject'] if r['replied'] >= 1][:5]


# =====================================================================================================
# 3) TODAY'S LIST
# =====================================================================================================
# ---- fresh uploads: email them while their new video is still new (their RSS feed: free, no YouTube quota) ----
_FRESH = {}   # channel_id -> (checked at, newest long video or None)
_SHORT = {}   # video_id -> True if it's a Short
_FRESH_RUN = [False]
def _rss(cid):
    import html
    req = urllib.request.Request('https://www.youtube.com/feeds/videos.xml?channel_id=' + urllib.parse.quote(cid), headers={'User-Agent': 'Mozilla/5.0'})
    x = urllib.request.urlopen(req, timeout=8).read().decode('utf-8', 'ignore'); E = []
    for m in re.finditer(r'<entry>(.*?)</entry>', x, re.S):
        b = m.group(1); g = lambda rx: (re.search(rx, b, re.S) or [None, ''])[1]
        vid = g(r'<yt:videoId>([^<]+)')
        if vid: E.append({'video_id': vid, 'title': html.unescape(g(r'<title>([^<]*)')), 'published_raw': g(r'<published>([^<]+)'),
                          'views': g(r'<media:statistics views="(\d+)"'), 'thumbnail': f'https://i.ytimg.com/vi/{vid}/mqdefault.jpg'})
    return E
def _is_short(vid):
    """youtube.com/shorts/ID answers 200 for a Short and redirects for a normal video"""
    if vid in _SHORT: return _SHORT[vid]
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k): return None
    try:
        r = urllib.request.build_opener(NoRedirect).open(urllib.request.Request('https://www.youtube.com/shorts/' + vid, method='HEAD', headers={'User-Agent': 'Mozilla/5.0'}), timeout=6)
        v = r.status == 200
    except urllib.error.HTTPError as e: v = False if 300 <= e.code < 400 else None
    except Exception: v = None
    if v is not None: _SHORT[vid] = v
    return bool(v)
def _newest_long(cid):
    E = _rss(cid)
    for e in E[:4]:   # their newest real video (Shorts skipped): that's what the compliment is about
        if not _is_short(e['video_id']): return e
    return None
def freshen(cids, workers=12):
    """check these channels' newest video; leads whose newest video changed get it as their 'latest video'"""
    from concurrent.futures import ThreadPoolExecutor
    todo = [c for c in cids if c and not str(c).startswith('m-') and time.time() - (_FRESH.get(c) or (0,))[0] > 6 * 3600]
    def one(c):
        try: _FRESH[c] = (time.time(), _newest_long(c))
        except Exception: _FRESH[c] = (time.time(), (_FRESH.get(c) or (0, None))[1])
    with ThreadPoolExecutor(workers) as ex: list(ex.map(one, todo))
    upd = {c: _FRESH[c][1] for c in cids if _FRESH.get(c) and _FRESH[c][1]}
    if not upd: return 0
    def f(L):
        n = 0
        for l in L:
            e = upd.get(l.get('channel_id'))
            if not e: continue
            lv = l.get('latest_video') or {}
            if lv.get('video_id') == e['video_id']: continue
            old = _dt(lv.get('published_raw') or lv.get('published')); new = _dt(e['published_raw'])
            if old and new and new <= old: continue
            l['latest_video'] = {'video_id': e['video_id'], 'title': e['title'], 'url': 'https://www.youtube.com/watch?v=' + e['video_id'], 'thumbnail': e['thumbnail'],
                                 'published': e['published_raw'][:10], 'published_raw': e['published_raw'], 'views': e['views'], 'duration': ''}
            n += 1
        return n
    return C.mutate(f)
def freshen_bg(cids):
    if _FRESH_RUN[0]: return
    _FRESH_RUN[0] = True
    def go():
        try: freshen(cids)
        finally: _FRESH_RUN[0] = False
    threading.Thread(target=go, daemon=True).start()

_ROLE_COLD = re.compile(r'^(info|support|sales|admin|office|help|enquiries|inquiries|mail|noreply|orders|billing|service|customerservice)\b')   # a company desk, rarely the creator
_ROLE_OK = re.compile(r'^(contact|hello|hi|team|business|partnerships?|collabs?|booking|management|media|press|marketing)\b')   # usually the creator's own business inbox
def today(n=None, wait=False):
    w = warmup(); goal = int(((C.load_settings().get('ui') or {}).get('goal')) or 30)
    n = n or (w['left'] if w.get('on') else max(0, goal - w['sent_today'])) or 0
    boost = niche_boost(); picks = []
    for l in C.leads_ro():
        if l.get('status', 'new') != 'new' or not l.get('email') or (l.get('email_check') or {}).get('ok') is False: continue
        if l.get('tier') not in ('HIGH', 'MEDIUM'): continue
        r = ' '.join(l.get('reasons') or []); sig = [s[0] for s in (l.get('signals') or [])]
        pts = float(l.get('score') or 0); why = []
        if 'editor_left' in sig or 'not in the latest videos' in r: pts += 25; why.append('their editor seems to have left')
        if 'slowing' in sig or 'may be overwhelmed' in r: pts += 10; why.append('uploads slowing down')
        if (l.get('growth_x') or 0) >= 1.6: pts += 8; why.append(f"recent video at {l['growth_x']}x usual views")
        if 'pays_editor' in sig or 'credits an editor' in r: pts += 6; why.append('already pays an editor')
        if (l.get('fresh') or {}).get('why'): pts += 9; why.append('just started ' + l['fresh']['why'])
        if (l.get('email_check') or {}).get('ok') is True: pts += 3
        if is_agency(l.get('email')): pts -= 12; why.append('agency email (may not reach them)')
        u = (l.get('email') or '').split('@')[0].lower()
        if _ROLE_COLD.match(u): pts -= 8; why.append('shared inbox (info@ / support@): may not reach them')
        elif _ROLE_OK.match(u): pts -= 2
        b = boost.get(l.get('niche'))
        if b:
            pts += b
            if abs(b) >= 3: why.append(f"{l.get('niche')} replies {'more' if b > 0 else 'less'} than average")
        picks.append((pts, l['channel_id'], why))
    # fresh uploads first: check the newest video of the best candidates (free RSS, 6 h cache) and rank by how new it is
    picks.sort(key=lambda x: -x[0]); top = picks[:max(60, 4 * max(0, n))]
    if wait: freshen([p[1] for p in top])
    else: freshen_bg([p[1] for p in top])
    idx = C._index(); now = datetime.now(timezone.utc); out = []
    for pts, cid, why in top:
        l = idx.get(cid) or {}; lv = l.get('latest_video') or {}; d = _dt(lv.get('published_raw') or lv.get('published'))
        if d:
            age = (now - d).total_seconds() / 86400
            if age <= 2: pts += 30; why = ['new video ' + ('today' if age < 1 else 'yesterday') + ': email while it is fresh'] + why
            elif age <= 4: pts += 15; why = [f'new video {int(age)} days ago'] + why
            elif age <= 7: pts += 6; why = ['posted this week'] + why
            elif age > 45 and _FRESH.get(cid) and _FRESH[cid][1]: pts -= 15; why = why + [f'no new video in {int(age)} days']
        out.append((pts, cid, why))
    out.sort(key=lambda x: -x[0])
    return {'ids': [p[1] for p in out[:max(0, n)]], 'why': {p[1]: p[2] for p in out[:max(0, n)]}, 'limit': n, 'warmup': w}


# =====================================================================================================
# 13) DM BACKUP when email gets no answer
# =====================================================================================================
def dm_backups():
    out = []
    for l in C.leads_ro():
        o = l.get('outreach') or {}
        if not (l.get('status') == 'no_answer' or (l.get('status') in ('contacted', 'followup') and len(o.get('followups') or []) >= 3)): continue
        if o.get('dm_tried'): continue
        txt = ' '.join(str(l.get(k) or '') for k in ('contacts', 'about'))
        links = []
        for rx, name in ((r'https?://(?:www\.)?(?:x|twitter)\.com/\w+', 'X'), (r'https?://(?:www\.)?instagram\.com/[\w.]+', 'Instagram'),
                         (r'https?://(?:www\.)?tiktok\.com/@[\w.]+', 'TikTok'), (r'https?://(?:www\.)?discord\.(?:gg|com/invite)/\w+', 'Discord')):
            m = re.search(rx, txt)
            if m: links.append({'where': name, 'url': m.group(0)})
        if not links: continue
        n = l.get('first_name') or ''
        out.append({'cid': l['channel_id'], 'title': l.get('title'), 'links': links,
                    'text': f"Hey{(' ' + n) if n else ''}! Sent you an email a little while back about your videos, not sure if it reached you. "
                            "I work with another creator on long-form and had an idea for a quick 15-20 sec edit of one of yours. Mind if I send it over here?"})
    return out


def dm_done(cid):
    def f(L):
        for x in L:
            if x['channel_id'] == cid: x.setdefault('outreach', {})['dm_tried'] = _today().isoformat()
    C.mutate(f)


# =====================================================================================================
# 20, 21) SAMPLES + TESTIMONIALS for the email
# =====================================================================================================
def _lines(key):
    out = []
    for ln in (C.load_settings().get(key) or '').splitlines():
        parts = [p.strip() for p in ln.split('|')]
        if len(parts) >= 2 and parts[1]: out.append(parts)
    return out


def _match(rows, lead):
    t = ' '.join(str(lead.get(k) or '') for k in ('niche', 'title', 'about')).lower()
    best = None
    for r in rows:
        words = [w for w in re.split(r'[,\s]+', r[0].lower()) if w]
        hit = sum(1 for w in words if w in t)
        if hit and (not best or hit > best[0]): best = (hit, r)
    return best[1] if best else (rows[0] if rows else None)


def sample_for(lead):
    r = _match(_lines('samples'), lead)
    return {'line': f"Here's a recent edit of mine in a similar style: {r[1]}", 'url': r[1], 'label': r[0]} if r else None


def proof_for(lead):
    r = _match(_lines('testimonials'), lead)
    if not r: return None
    who = f' ({r[2]})' if len(r) > 2 and r[2] else ''
    return {'line': f'One of the creators I edit for said: "{r[1]}"{who}'}


def testimonial_due():
    """clients you've worked with for 2+ weeks and haven't asked for a testimonial yet"""
    out = []
    for l in C.leads_ro():
        if l.get('status') not in ('client', 'won') or l.get('testimonial_asked'): continue
        h = [x for x in (l.get('history') or []) if x.get('status') in ('client', 'won')]
        t = _dt(h[-1]['t']) if h else None
        if t and (datetime.now(timezone.utc) - t).days >= 14: out.append({'cid': l['channel_id'], 'title': l.get('title')})
    return out


# =====================================================================================================
# 22) CLIENT CARE
# =====================================================================================================
def client_care():
    out = []
    for l in C.leads_ro():
        if l.get('status') not in ('client', 'won'): continue
        lv = l.get('latest_video') or {}; r = ' '.join(l.get('reasons') or [])
        ideas = []
        if 'mostly Shorts' not in r: ideas.append('Shorts cut from each long video (3-5 per video)')
        if re.search(r'thumbnail', r, re.I) is None: ideas.append('thumbnails, if they make their own')
        m = re.search(r'([\d.]+) long videos/week', r)
        if m and float(m.group(1)) >= 1.5: ideas.append(f'a monthly package ({m.group(1)} videos/week)')
        out.append({'cid': l['channel_id'], 'title': l.get('title'), 'last_upload': lv.get('published') or '', 'ideas': ideas, 'nudge': care_nudge(l)})
    return out

# =====================================================================================================
# EDITOR-TO-EDITOR LEADS (course): busy editors pass on work. Your leads' video descriptions already name their editors.
# =====================================================================================================
_ED_RX = re.compile(r'already credits an editor \((.+?)\) - proven payer')
def editor_leads():
    """every editor credited by your leads, grouped (one editor can cut for several of your leads), with a short message ready.
    The offer is the course's: help with the boring parts (syncing, pulling clips, a first assembly) when they're swamped."""
    ed = {}
    for l in C.leads_ro():
        for r in l.get('reasons') or []:
            m = _ED_RX.search(str(r))
            if not m: continue
            for name in [x.strip(' .,:-') for x in m.group(1).split(',') if x.strip(' .,:-')]:
                e = ed.setdefault(name.lower(), {'name': name, 'channels': [], 'subs': 0})
                if any(c['cid'] == l['channel_id'] for c in e['channels']): continue
                e['channels'].append({'cid': l['channel_id'], 'title': l.get('title') or '', 'subs': int(l.get('subs') or 0), 'video': (l.get('latest_video') or {}).get('title') or ''})
                e['subs'] += int(l.get('subs') or 0)
    done = C.load_settings().get('editor_contacted') or {}
    out = []
    for k, e in ed.items():
        h = e['name'] if e['name'].startswith('@') else ''
        e['url'] = ('https://www.youtube.com/' + h) if h else ('https://www.google.com/search?q=' + urllib.parse.quote(f'"{e["name"]}" video editor'))
        e['contacted'] = done.get(k, '')
        top = max(e['channels'], key=lambda c: c['subs'])
        first = '' if h else e['name'].split()[0]
        vid = re.split(r'\s[|\-–—:]\s|\(|\[', top['video'] or '')[0].strip()
        e['message'] = (f"Hey{' ' + first if first else ''}, saw you edit for {top['title']}" + (f', "{vid}" was so good' if vid and len(vid) <= 60 else '') + ". "
                        "I'm a long-form editor too. If you ever get swamped, I'm happy to take the boring parts off your plate (syncing, pulling clips, a first assembly) "
                        "so you can focus on the fun stuff. Happy to do a small one free so you can see how I work.")
        out.append(e)
    out.sort(key=lambda e: (bool(e['contacted']), -len(e['channels']), -e['subs']))
    return out

def editor_contacted(name, on=True):
    S = C.load_settings(); d = dict(S.get('editor_contacted') or {}); k = (name or '').lower()
    if on: d[k] = datetime.now(timezone.utc).isoformat()[:10]
    else: d.pop(k, None)
    S['editor_contacted'] = d; C.save_settings(S); return True

def care_nudge(l, now=None):
    """the course's client timeline, one step at a time: referral ask (~3 weeks), monthly setup (~1 month), extra work (~2 months),
    rate raise (~3 months). Returns the next one that's due and not done yet, with a message ready to copy."""
    h = [x for x in (l.get('history') or []) if x.get('status') in ('client', 'won')]
    t = _dt(h[0]['t']) if h else None
    if not t: return None
    days = ((now or datetime.now(timezone.utc)) - t).days; done = l.get('care_done') or {}; n = l.get('first_name') or ''
    hi = price(l)['high']
    steps = [(21, 'referral', 'Ask for a referral', f"Really enjoying working on your videos{', ' + n if n else ''}! If you know any other creators who could use an editor, I'd love an intro."),
             (30, 'retainer', 'Offer a monthly setup', f"Hey{' ' + n if n else ''}, loving working on these. Since you're uploading regularly, want to lock in a monthly setup? I'd hold a slot for you every week and it works out a bit cheaper per video."),
             (60, 'upsell', 'Offer extra work', "Also happy to cut 3-4 Shorts from each long video if you want more reach from the same footage. Want me to do that for the next one?"),
             (90, 'raise', 'Raise your rate', f"Hey{' ' + n if n else ''}, quick heads up: from next month my rate for new videos goes to ${hi}. Happy to keep the current rate for your next 2 videos. Really enjoying the work!")]
    for d, k, label, msg in steps:
        if days >= d and k not in done: return {'kind': k, 'label': label, 'text': msg, 'days': days}
    return None


# =====================================================================================================
# 23) WEEKLY REPORT
# =====================================================================================================
def weekly(days=7):
    import sr_brain as B
    now = datetime.now(timezone.utc); since = now - timedelta(days=days); L = C.leads_ro()
    ins = lambda s: (_dt(s) or datetime(1970, 1, 1, tzinfo=timezone.utc)) >= since
    prev = lambda s: since - timedelta(days=days) <= (_dt(s) or datetime(1970, 1, 1, tzinfo=timezone.utc)) < since
    hit = lambda l, sts, f: any(h.get('status') in sts and f(h.get('t')) for h in (l.get('history') or []))
    sent = sum(1 for l in L if ins((l.get('outreach') or {}).get('sent_at')))
    fus = sum(1 for l in L for t in ((l.get('outreach') or {}).get('followups') or []) if ins(t))
    rep = [l for l in L if any(h.get('status') in REPLIED and ins(h.get('t')) for h in (l.get('history') or []))]
    added = sum(1 for l in L if ins(l.get('added')))
    niches = {}
    for l in rep: niches[l.get('niche') or '?'] = niches.get(l.get('niche') or '?', 0) + 1
    try: top = [x['q'] for x in B.summary()['top'][:3]]
    except Exception: top = []
    # scoreboard: this week vs last week, closes, and which email style gets replies (all time: a style needs volume to judge)
    sent_p = sum(1 for l in L if prev((l.get('outreach') or {}).get('sent_at')))
    rep_p = sum(1 for l in L if hit(l, REPLIED, prev))
    closes = [l.get('title') for l in L if hit(l, ('client', 'won'), ins)]
    pitched = sum(1 for l in L if hit(l, ('pitched', 'meeting'), ins))
    st = {}
    for l in L:
        o = l.get('outreach') or {}
        if not o.get('sent_at') or not o.get('style'): continue
        a = st.setdefault(o['style'], [0, 0, 0]); a[0] += 1; a[1] += l.get('status') in REPLIED; a[2] += l.get('status') in ('client', 'won')
    styles = sorted(({'k': k, 'sent': a[0], 'replied': a[1], 'clients': a[2], 'rate': round(100 * a[1] / a[0])} for k, a in st.items()), key=lambda r: (-r['rate'], -r['sent']))
    judged = [r for r in styles if r['sent'] >= 5]
    week_st = {}
    for l in L:
        o = l.get('outreach') or {}
        if ins(o.get('sent_at')) and o.get('style'): week_st[o['style']] = week_st.get(o['style'], 0) + 1
    return {'sent': sent, 'followups': fus, 'replies': len(rep), 'reply_names': [l.get('title') for l in rep][:8], 'new_leads': added,
            'rate': round(100 * len(rep) / sent) if sent else 0, 'best_niches': sorted(niches, key=lambda k: -niches[k])[:3], 'best_searches': top,
            'sent_prev': sent_p, 'replies_prev': rep_p, 'closes': len(closes), 'close_names': closes[:6], 'pitched': pitched,
            'styles': styles, 'best_style': judged[0] if judged else None, 'week_styles': week_st,
            'lookalikes': sum(1 for l in L if ins(l.get('added')) and str(l.get('query') or '').startswith(('lookalike', 'similar to'))),
            'waking': sum(1 for l in L if ins((l.get('fresh') or {}).get('t')))}



# =====================================================================================================
# FRESH-CHANNEL WATCH: leads that just started growing fast or posting more (daily, 1 quota unit per 50 channels)
# =====================================================================================================
WATCH = ('new', 'drafted', 'contacted', 'followup', 'no_answer')

def _days(a, b):
    try: return (datetime.fromisoformat(b[:10]) - datetime.fromisoformat(a[:10])).days
    except Exception: return 0

def fresh_why(h, now, base=None):
    """h: [[date, subs, videos], ...] at least 6 days apart (oldest first); now: today's point. -> reason or ''"""
    why = []
    refs = [p for p in h if 7 <= _days(p[0], now[0]) <= 60 and p[1]]
    if not refs and base and base[1] and 7 <= _days(base[0], now[0]) <= 90: refs = [base]
    if refs and now[1]:
        r = refs[0]; d = _days(r[0], now[0]); gain = now[1] - r[1]
        if r[1] >= 500 and gain >= 500 and gain / r[1] * 30 / d >= 0.15:
            why.append(f"growing fast: subscribers up {round(100 * gain / r[1])}% in {d} days ({_k(r[1])} to {_k(now[1])})")
    pts = [p for p in h if p[2] is not None] + ([now] if now[2] is not None else [])
    if len(pts) >= 3:
        a, b, c = pts[0], pts[-2], pts[-1]
        d_old, d_new = _days(a[0], b[0]), _days(b[0], c[0])
        if d_old >= 6 and d_new >= 5:
            r_old = max((b[2] - a[2]) / d_old, 1 / 30); r_new = (c[2] - b[2]) / d_new
            if r_new * 7 >= 2 and r_new >= 2 * r_old:
                why.append(f"posting more: {c[2] - b[2]} uploads in the last {d_new} days (was about {round(r_old * 7, 1):g} a week)")
    return '; '.join(why)

def _k(n):
    n = int(n or 0)
    return f'{n / 1e6:.1f}M' if n >= 1e6 else f'{n / 1e3:.1f}K' if n >= 1e3 else str(n)

def fresh_watch(max_n=5000):
    L = C.ls(); today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    leads = [l for l in C.leads_ro() if l.get('mode') != 'manual' and l.get('status', 'new') in WATCH and str(l.get('channel_id', '')).startswith('UC')
             and ((l.get('watch') or {}).get('now') or [''])[0] != today][:max_n]
    stats = {}
    try: yt = L.get_youtube_service(0)
    except Exception: return {'checked': 0, 'flagged': []}
    ids = [l['channel_id'] for l in leads]
    for i in range(0, len(ids), 50):
        try: r = yt.channels().list(part='statistics', id=','.join(ids[i:i + 50]), maxResults=50).execute()
        except Exception: continue
        for it in r.get('items', []):
            x = it.get('statistics') or {}
            stats[it['id']] = (None if x.get('hiddenSubscriberCount') else int(x.get('subscriberCount') or 0), int(x.get('videoCount') or 0))
    upd, flagged = {}, []
    for l in leads:
        s = stats.get(l['channel_id'])
        if not s: continue
        w = dict(l.get('watch') or {}); h = list(w.get('h') or []); now = [today, s[0], s[1]]
        base = [str(l.get('added') or '')[:10], int(l.get('subs') or 0), None] if l.get('added') and l.get('subs') else None
        why = fresh_why(h, now, base)
        if not h or _days(h[-1][0], today) >= 6: h.append(now)
        w = {'h': h[-10:], 'now': now}; u = {'watch': w}
        if s[0]: u['subs'] = s[0]
        f = l.get('fresh') or {}
        if why and f.get('why') != why: u['fresh'] = {'why': why, 't': today}; flagged.append({'cid': l['channel_id'], 'title': l.get('title'), 'why': why})
        elif not why and f and _days(f.get('t') or today, today) > 21: u['fresh'] = None
        upd[l['channel_id']] = u
    def fn(Lx):
        for x in Lx:
            if x['channel_id'] in upd:
                for k, v in upd[x['channel_id']].items():
                    if v is None: x.pop(k, None)
                    else: x[k] = v
    if upd: C.mutate(fn)
    return {'checked': len(stats), 'flagged': flagged}
