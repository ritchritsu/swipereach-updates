"""SwipeReach boosters: more emails, safer sending, warmer leads, faster replies, and what's working.
Everything here is extra: if any piece fails, the rest of the app carries on as before."""
import copy, heapq, json, os, re, time, threading, urllib.request, urllib.parse, random, string
from datetime import datetime, timedelta, timezone

import sr_core as C

import logging; log = logging.getLogger("sr")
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
SOCIAL = re.compile(r"(?i)(youtube\.com|youtu\.be|instagram\.com|tiktok\.com|twitter\.com|(?<![\w-])x\.com|facebook\.com|threads\.net|discord|twitch\.tv|"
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


# ---- their own website, read like a visitor: home, then the pages it calls contact / about / meet ... (26 Dec). Only what a visitor can see: no scripts, no hidden or protected addresses, no guesses
_SITE_PAGE = re.compile(r"(?i)contact|about|impressum|imprint|kontakt|\bmeet\b|story|who-?(?:we|i)|\bbio\b|work-?with|get-?in-?touch|connect|\bteam\b|coach|founder|instructor")
_NOT_PAGE = re.compile(r"(?i)\.(?:pdf|jpe?g|png|zip|mp4)$|/(?:blog|product|cart|checkout|login|account|tag|category|collections?|news|events?|shop)/|^(?:mailto|tel|javascript|#)|privacy|terms|cookie")
_LOW_BOX = re.compile(r"(?i)^(?:orders?|returns?|billing|accounts?|careers?|jobs?|hr|recruit\w*|wholesale|donat\w*|invoices?|refunds?|affiliates?|wedding\w*|store|shop|legal|data|dpo)@")
_BOILER = re.compile(r"(?i)@(?:mysite|yoursite|yourdomain|yourcompany|company|mail|mailservice|site|website|business|address|test|abc|demo|acme|sample|domainname|mydomain|gmail\.co|.*\.(?:local|png|jpg))\.|^(?:mymail|yourmail|youremail|your\.?name|name|firstname|jane\.?doe|johnsmith|janesmith|you|me)@")
_SITES = {}; _ROB = {}
def _robots(base):
    """may a visitor's program read this site? (robots.txt)"""
    if base not in _ROB:
        import urllib.robotparser as RP
        r = RP.RobotFileParser()
        try: r.parse(_get(base + '/robots.txt', timeout=6, limit=60000).splitlines())
        except Exception: r = None   # none, or no answer: allowed
        _ROB[base] = r
    return _ROB[base]
def _html(url, timeout=8):
    """(where it ended up, page) for a web page, ('', '') for anything else"""
    r = urllib.request.urlopen(urllib.request.Request(url, headers=dict(UA, **{'Accept-Language': 'en-US,en;q=0.9', 'Accept': 'text/html,*/*;q=0.5'})), timeout=timeout)
    if 'html' not in (r.headers.get('Content-Type') or 'html'): return '', ''
    return r.geturl(), r.read(900000).decode('utf-8', 'ignore')
def _visible(page):
    """what a visitor reads, with the mailto: addresses kept"""
    import html as H
    p = re.sub(r'(?is)<(script|style|noscript|template|svg)\b.*?</\1>|<!--.*?-->', ' ', page)
    p = re.sub(r'(?i)<a\b[^>]*?href=["\']mailto:([^"\'?]+)[^>]*>', lambda m: ' ' + urllib.parse.unquote(m.group(1)) + ' ', p)
    return re.sub(r'[ \t\r\f]+', ' ', H.unescape(re.sub(r'(?s)<[^>]+>', ' ', re.sub(r'(?i)<(?:br|/p|/div|/h\d|/li|/section)[^>]*>', '\n', p))))
def read_site(url, pages=5):
    """{'dom', 'text': {page: what a visitor reads}, 'links': links out, 'html': home page} of one website, once per run"""
    m = re.match(r'https?://[^/\s?#]+', url or '')
    if not m: return None
    base = m.group(0); key = re.sub(r'^https?://(www\.)?', '', base).lower()
    if key in _SITES: return _SITES[key]
    while len(_SITES) > 80: _SITES.pop(next(iter(_SITES)), None)   # whole pages: not kept for ever
    out = _SITES[key] = {'dom': key, 'text': {}, 'links': [], 'html': '', 'contact': set()}; rb = _robots(base); ok = lambda u: rb is None or rb.can_fetch('*', u)
    todo = [base + '/'] + ([url.split('#')[0]] if len(url.split('?')[0].rstrip('/')) > len(base) else [])
    while todo and len(out['text']) < pages:
        u = todo.pop(0)
        if u in out['text'] or not ok(u): continue
        try: end, page = _html(u)
        except Exception as e:
            if not out['text'] and not isinstance(e, urllib.error.HTTPError): break   # down, or your antivirus blocks it: leave it alone
            continue
        if not page or re.search(r'(?i)bitdefender|blocked this page', page[:20000]): break
        host = re.sub(r'^https?://(www\.)?', '', end).split('/')[0].lower()
        if not out['text']: out['dom'] = host; base = re.match(r'https?://[^/?#]+', end).group(0)
        elif host != out['dom']: continue
        out['text'][u] = _visible(page)[:120000]; deep = u.rstrip('/') != re.match(r'https?://[^/?#]+', u).group(0) and u == url.split('#')[0]   # the one page they linked to: on a course platform or a sponsor's site it names them, the rest doesn't
        if deep: out['deep'] = u
        else: out['html'] += page[:400000]
        for h, t in re.findall(r'(?is)<a\b[^>]*?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page):
            v = urllib.parse.urljoin(end, h.strip()).split('#')[0]; hv = re.sub(r'^https?://(www\.)?', '', v).split('/')[0].lower()
            if hv != out['dom']: out['links'].append(v); continue
            t = re.sub(r'<[^>]+>|\s+', ' ', t).strip()
            if re.search(r'(?i)contact|kontakt|impressum|imprint|touch', v[len(base):] + ' ' + t[:40]): out['contact'].add(v)
            if v not in todo and v not in out['text'] and not _NOT_PAGE.search(h) and not _NOT_PAGE.search(v[len(base):]) and _SITE_PAGE.search(v[len(base):] + ' ' + t[:40]): todo.append(v)
        todo.sort(key=lambda x: 0 if re.search(r'(?i)contact|kontakt|touch', x) else 1 if re.search(r'(?i)impressum|imprint', x) else 2 if re.search(r'(?i)about|meet|story|bio', x) else 3)
        time.sleep(0.6)
    return out
def is_theirs(S, lead):
    """is this website really theirs? It carries their name, links back to their channel, or names the channel. A sponsor's site has an address too, but not theirs"""
    sq = lambda x: re.sub(r'[^a-z0-9]', '', C.plain(x)); root = sq(S['dom'].rsplit('.', 1)[0]); T = sq(re.sub(r'(?i)\b(official|channel|tv|the|llc|inc)\b', '', lead.get('title') or '')); H = sq(str(lead.get('handle') or '').lstrip('@')); h = S['html'].lower()
    if len(root) >= 5 and (T and (root in T or T in root and len(T) >= 5) or H and (root in H or H in root and len(H) >= 5)): return 'same name'
    if str(lead.get('channel_id') or '-').lower() in h or H and re.search(r'youtube\.com/(?:@|c/|user/)?' + re.escape(str(lead.get('handle')).lstrip('@').lower()) + r'(?![\w-])', h): return 'links to their channel'
    t = re.sub(r'\s+', ' ', lead.get('title') or '').strip().lower()
    if len(t) >= 8 and ' ' in t and t in ' '.join(x for u, x in S['text'].items() if u != S.get('deep')).lower(): return 'names their channel'
    return ''
def site_links(lead, extra=()):
    """(their own websites to try, their link pages), best first. extra = links from their channel page"""
    X = [u if u.startswith('http') else 'https://' + u for u in extra]; txt = str(lead.get('about') or '') + '\n' + str(lead.get('contacts') or ''); txt = C._BARE_URL.sub(lambda m: ' https://' + m.group(0), re.sub(r'\S+@\S+', ' ', txt))
    A = [lead.get('website') or ''] + X + [u.rstrip('.,)!;"\'') for u in URL.findall(txt)] + [u.rstrip('.,)!;"\'') for u in URL.findall(str(lead.get('video_snips') or ''))]; bio, own, seen = [], [], set()
    for u in A:
        if not u.startswith('http') or '@' in u.split('/')[2]: continue
        if BIO.match(u):
            if u not in bio: bio.append(u)
            continue
        d = re.sub(r'^https?://(www\.)?', '', u).split('/')[0].lower()
        if d in seen or SOCIAL.search(u) or C.SOCIAL.search(u) or C.NOT_SITE.search(u) or C.PLATFORM_SITE.search(d) or re.search(r'(?i)(^|\.)(etsy|udemy|tidd|shorturl|calendly|google|notion|canva|zoom|eventbrite|teachable|skillest|whop|payhip|streamyard|linktw|ebay|walmart|aliexpress|temu|epidemicsound|artlist|tubebuddy|vidiq|squarespace|wix|shopify|hostinger|bluehost|nordvpn)\.', '.' + d): continue
        seen.add(d); own.append(u)
    return own, bio
def deep_email(lead, extra=(), sites=4):
    """a contact address they published on their own website or link page -> {'email', 'page' where a visitor sees it, 'why' the site is theirs, 'site', 'name' the owner gives there, 'name_src'}"""
    own, bio = site_links(lead, extra); out = {}; tried = 0
    for u in bio[:2]:
        if not (_robots(re.match(r'https?://[^/]+', u).group(0)) is None or _robots(re.match(r'https?://[^/]+', u).group(0)).can_fetch('*', u)): continue
        try: end, page = _html(u)
        except Exception: continue
        e = _best([x for x in emails_in(_visible(page)) if not _BOILER.search(x) and not _LOW_BOX.search(x)], lead)
        if e: out = {'email': e, 'page': u, 'why': 'their own link page', 'site': ''}; break
        more = site_links({'about': ' '.join(x for x in re.findall(r'href=["\'](https?://[^"\']+)', page))})[0]; own += [x for x in more if x not in own][:3]
    for u in own[:sites + 2]:
        if tried >= sites or out.get('email') and out.get('name'): break
        S = read_site(u); tried += 1
        if not S or not S['text']: continue
        why = is_theirs(S, lead)
        if not why or why == 'names their channel': continue   # a place they once worked with, or a guest page: 4 of 12 such addresses were somebody else's
        out.setdefault('site', '') ; out['site'] = out['site'] or re.match(r'https?://[^/]+', u).group(0)
        if not out.get('name') and why != 'names their channel':   # monday.com says "mastering monday" too, the people on it are customers
            n, src = C.person_name(lead.get('title') or '', lead.get('about') or '', lead.get('email') or out.get('email') or '', out['site'], '\n'.join(S['text'].values()))
            if n: out['name'], out['name_src'] = n, src
        if not out.get('email'):
            got = {}
            for p, t in S['text'].items():
                for e in emails_in(t):
                    if e not in got and C.on_site(e, S['dom']) and not _BOILER.search(e) and not C.WEB_JUNK_EMAIL.search(e): got[e] = p
            near = lambda e: any(w in re.sub(r'[^a-z0-9]', '', C.plain(e.split('@')[0])) for w in C._tok(C.plain((lead.get('title') or '') + ' ' + (lead.get('first_name') or out.get('name') or '') + ' ' + re.sub(r'[.-]', ' ', S['dom']))) if len(w) >= 4)
            free = [e for e in got if C._FREEBOX.match(e.split('@')[1])]
            for e in [e for e in free if not near(e) and got[e] not in S['contact'] and not (len(got) == 1 and got[e].rstrip('/').count('/') == 2)]: got.pop(e); free.remove(e)   # a partner's or a customer's mailbox on some page
            if len(free) > 2: got = {e: p for e, p in got.items() if e not in free}   # a list of members or customers, not a contact address
            e = _best([e for e in got if not _LOW_BOX.search(e)] or [], lead)
            if e: out.update(email=e, page=got[e], why=why)
    return out


def find_email(lead, deep=True):
    """(email, where) or ('', '')"""
    text = ' '.join(str(lead.get(k) or '') for k in ('about', 'video_snips', 'contacts'))
    text += ' ' + str((lead.get('latest_video') or {}).get('description') or '')
    e = C.best_email(deobfuscate(' '.join(str(lead.get(k) or '') for k in ('about', 'contacts'))), [deobfuscate(str(lead.get('video_snips') or '')), deobfuscate(str((lead.get('latest_video') or {}).get('description') or ''))], lead.get('title') or '', lead.get('website') or '')
    if e and emails_in(e): return e, 'their YouTube text'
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
                e = _best([x for x in emails_in(_get(base + p)) if C.on_site(x, base.split('//')[1])], lead)
                if e: return e, 'their website'
        except Exception: pass
    if (lead.get('fit') or {}).get('k') == 'biz':   # a business owner: their contact and about pages, read properly
        try: r = deep_email(lead)
        except Exception as e: log.info('their website: %s', e); r = {}
        if r.get('name') and not (lead.get('first_name') or '').strip(): _NAMES[lead.get('channel_id')] = (r['name'], r.get('name_src') or 'their website')
        if r.get('email'): return r['email'], 'on ' + re.sub(r'^https?://(www\.)?', '', r['page'])[:80]
    return '', ''
_NAMES = {}   # first names seen while looking for an address, saved with it
def site_name(lead):
    """the owner's first name from their own website, ('', '') when it isn't clear"""
    for u in site_links(lead)[0][:2]:
        try:
            S = read_site(u)
            if S and S['text'] and is_theirs(S, lead) not in ('', 'names their channel'):
                n, src = C.person_name(lead.get('title') or '', lead.get('about') or '', lead.get('email') or '', u, '\n'.join(S['text'].values()))
                if n: return n, src
        except Exception as e: log.info('name on their website: %s', e)
    return '', ''


_JOB = {'running': False, 'stop': False}


def find_emails(progress=lambda d: None, stop=None, max_leads=None, pause=lambda: False):
    """background sweep over every lead with no email (no YouTube quota). Retries a lead at most every 14 days."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if _JOB['running']: return {'busy': True}
    _JOB.update(running=True, stop=False)
    try:
        cut = (_today() - timedelta(days=14)).isoformat()
        todo = [l for l in C.leads_ro() if not l.get('email') and l.get('status', 'new') in ('new', 'skip') and ((l.get('email_searched') or '') < cut or (l.get('fit') or {}).get('k') == 'biz' and not l.get('site_read'))]   # site_read: once more for business owners, their contact pages are read since 177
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
    day = _today().isoformat(); cks = {c: check_email(r[0]) for c, r in got.items() if r[0]}   # asks the internet: before the change, or every button waits for the answers
    def f(L):
        for x in L:
            r = got.get(x['channel_id'])
            if not r: continue
            x['email_searched'] = day
            if (x.get('fit') or {}).get('k') == 'biz': x['site_read'] = day
            nm = _NAMES.pop(x['channel_id'], None)
            if nm and not (x.get('first_name') or '').strip(): x['first_name'] = nm[0]; x['name_guess'] = {'name': nm[0], 'conf': 3, 'src': nm[1]}
            if r[0] and not x.get('email'):
                x['email'] = r[0]; x['email_src'] = r[1]; x['email_found_on'] = day
                x['email_check'] = cks[x['channel_id']]
    C.mutate(f, got)


# =====================================================================================================
# 4) EMAIL CHECK: can this address actually receive mail? (syntax, typos, no-reply, domain has mail servers)
# =====================================================================================================
BIG = {'gmail.com', 'googlemail.com', 'outlook.com', 'hotmail.com', 'live.com', 'msn.com', 'yahoo.com', 'icloud.com', 'me.com', 'mac.com', 'aol.com',
       'proton.me', 'protonmail.com', 'gmx.com', 'gmx.de', 'zoho.com', 'yandex.com', 'mail.com', 'hotmail.co.uk', 'yahoo.co.uk', 'outlook.co.uk', 'fastmail.com'}
TYPO = {'gmial.com': 'gmail.com', 'gamil.com': 'gmail.com', 'gmai.com': 'gmail.com', 'gmail.co': 'gmail.com', 'gmail.con': 'gmail.com', 'gnail.com': 'gmail.com',
        'hotmial.com': 'hotmail.com', 'hotmail.co': 'hotmail.com', 'yahooo.com': 'yahoo.com', 'yaho.com': 'yahoo.com', 'gmal.com': 'gmail.com', 'gmil.com': 'gmail.com', 'gmaill.com': 'gmail.com', 'gmaik.com': 'gmail.com', 'gmail.cm': 'gmail.com', 'gmail.om': 'gmail.com', 'gmail.comm': 'gmail.com', 'gmail.net': 'gmail.com', 'gmail.org': 'gmail.com',
        'hotmai.com': 'hotmail.com', 'hotmail.con': 'hotmail.com', 'yahoo.con': 'yahoo.com', 'outlook.con': 'outlook.com', 'outlook.co': 'outlook.com', 'icloud.con': 'icloud.com', 'icloud.co': 'icloud.com', 'outlok.com': 'outlook.com', 'iclod.com': 'icloud.com'}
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
    L = C._LIVE['L'] or C.leads_ro()   # asked once per lead: no look at the disk each time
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


def check_lead(l):
    """check_email, but an address that already bounced for this lead stays bad (its domain alone looks fine)"""
    e = (l.get('email') or '').strip()
    if e.lower() in (l.get('bounced_to') or []): return {'ok': False, 'why': 'your email to this address came back, try another one', 'email': e}
    return check_email(e)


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
        for l, r in zip(todo, ex.map(check_lead, todo)): res[l['channel_id']] = r
    def f(L):
        for x in L:
            if x['channel_id'] in res: x['email_check'] = res[x['channel_id']]
    C.mutate(f, res)
    return {'checked': len(todo), 'bad': sum(1 for r in res.values() if r.get('ok') is False)}


# =====================================================================================================
# 15) WARM-UP AUTOPILOT: how many cold emails today, for a new sending account
# =====================================================================================================
WARMUP = [0, 5, 10, 15, 20, 25]   # per day, by week (week 1 = normal emails only)


def sent_today(first=False, drafts=True):
    """every cold email that left today (what the warm-up counts). first=True: only first emails, what the daily goal counts"""
    t = _today(); n = 0
    for l in C.worked():
        if l.get('test_of'): continue
        o = l.get('outreach') or {}
        for s in [o.get('sent_at')] + ([] if first else list(o.get('followups') or [])):
            d = _dt(s) if s else None
            if d and d.astimezone().date() == t: n += 1
        d = _dt(o.get('draft_at')) if drafts and l.get('status') == 'drafted' else None
        if d and d.astimezone().date() == t: n += 1   # opened today, about to be sent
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
        ed = lambda v: C.editor_credits(v, (info or {}).get('title') or '')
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
            now_gap = (datetime.now(timezone.utc) - ds[0]).days   # since their newest one: an older break counted too, so people who posted today were "slowing down"
            if usual <= 14 and C.is_slow(usual, now_gap) and now_gap <= 75: out.append(('slowing', C.slow_text(usual, now_gap)))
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


def _link(u):
    """the same page, however the link was copied"""
    u = re.sub(r'^(?i:https?)://(?i:www\.|old\.|m\.)?', '', str(u or '').strip()); u = re.sub(r'(?i)^youtu\.be/([\w-]+).*', r'youtube.com/watch?v=\1', u)
    page, _, q = u.partition('#')[0].partition('?')
    q = '&'.join(sorted(x for x in q.split('&') if x and not re.match(r'(?i)(utm\w*|si|feature|share\w*|ref\w*|t|fbclid|gclid|context|pp|igsh)(=|$)', x)))   # tracking bits; "watch?v=..." is what tells two videos apart
    return page.rstrip('/').lower() + ('?' + q if q else '')


def radar(limit=40):
    S = C.load_settings(); seen = set(S.get('radar_seen') or []); posts, errs = [], []
    for sub, q in RADAR:
        url = f'https://www.reddit.com/r/{sub}/search.json?' + urllib.parse.urlencode({'q': q, 'restrict_sr': 1, 'sort': 'new', 't': 'week', 'limit': 25})
        try: d = json.loads(_get(url, timeout=10, limit=4000000, headers={'User-Agent': 'SwipeReachStudio/1.0 (job radar)'}))   # 25 long posts are more than 250 KB: cut off, the answer couldn't be read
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
    mine = {_link(l.get('url')) for l in C.leads_ro() if l.get('mode') == 'manual' and l.get('url')}
    for p in out: p['mine'] = _link(p['url']) in mine   # you already wrote to this one
    S = C.load_settings()   # again: reading Reddit takes a while, and what you changed in Setup meanwhile was put back to the old value
    S['radar_seen'] = (list(S.get('radar_seen') or []) + [p['id'] for p in out if p['id'] not in seen])[-2000:]; C.save_settings(S)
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
        real = mins; mins = mins if mins <= 30 else min(45, 30 + (mins - 30) * 0.25)   # a 3-hour stream isn't 18x the work: it came out at $1,000+ a video for a 900-view channel
        f = ((lo + hi) / 2) / 200.0; adj = (mins - 11.5) * (10 if mins > 11.5 else 15) * f
        adj = max(adj, -0.45 * lo); lo, hi = lo + adj, hi + adj
        if abs(mins - 11.5) >= 2: why.append(f'their videos run ~{round(real)} min' + (', so agree on the length first' if real > 45 else ''))
        mins = real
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
    if not t and create:   # turned off and on again: the same name, or the phone keeps listening to the old one and hears nothing
        t = S.get('ntfy_last') or 'swipereach-' + ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(12)); S['ntfy_topic'] = t; C.save_settings(S)
    return t


def notify(title, msg, url=None):
    t = C.load_settings().get('ntfy_topic')
    if not t: return False
    try:
        h = {'Title': title if title.isascii() else '=?UTF-8?B?' + __import__('base64').b64encode(title.encode('utf-8')).decode() + '?=', 'Tags': 'tada'}   # names with accents or emoji lost those letters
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
        return _html_text(base64.urlsafe_b64decode(payload['body']['data'] + '==').decode('utf-8', 'ignore'))
    return ''


def _html_text(h):
    """an HTML-only email as plain lines, without the quoted email under it (Gmail/Outlook/Apple put it in a quote block; tags stripped
    to one line used to keep the whole quoted original, so words in YOUR email decided how their reply was read)"""
    import html as _h
    h = re.split(r'(?is)<div[^>]*class="[^"]*gmail_quote|<blockquote|<div[^>]*id="(appendonsend|divRplyFwdMsg)"|<hr\b', h)[0]
    h = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', h)
    h = re.sub(r'(?i)<br\s*/?>|</(p|div|li|tr|h\d)>', '\n', h)
    return _h.unescape(re.sub(r'<[^>]+>', ' ', h))


_QUOTE = re.compile(r'(?ms)^\s*On\b[^\n]{0,200}(\n[^\n]{0,200}){0,2}?wrote:\s*$|^\s*>|^-{2,}\s*Original Message|^_{8,}\s*$|^From:[^\n]*\n(Sent|Date):|^Sent from my ')
def _new_words(txt):
    """just their new words, not the quoted history or "Sent from my iPhone" """
    return _QUOTE.split(txt or '', maxsplit=1)[0].strip()


def talk(lead, n=8):
    """the conversation so far, oldest first: [('you' | 'them', words)], drafts and auto-replies left out"""
    import sr_compose as X
    svc = X.gmail(); me = X._me(svc)
    t = svc.users().threads().get(userId='me', id=lead['outreach']['thread_id'], format='full').execute()
    return [('you' if X.is_mine(m, me) else 'them', _new_words(_text_of(m.get('payload')))[:700]) for m in t['messages'] if 'DRAFT' not in m.get('labelIds', []) and (X.is_mine(m, me) or not X.is_auto(m))][-n:]
def old_nudge(lead):
    """they wrote again while one of the app's own nudges ("does that work for you?") was still in Drafts: its draft id, so your answer takes its place. Anything you typed yourself is never touched"""
    import sr_compose as X
    svc = X.gmail(); me = X._me(svc)
    t = svc.users().threads().get(userId='me', id=lead['outreach']['thread_id'], format='full').execute(); ms = t['messages']
    real = [m for m in ms if 'DRAFT' not in m.get('labelIds', []) and not X.is_auto(m)]; dr = [m for m in ms if 'DRAFT' in m.get('labelIds', [])]
    if not real or X.is_mine(real[-1], me) or len(dr) != 1 or not dr[0].get('id'): return None
    n = lead.get('first_name') or ''; own = {X.fix(v(n)).strip().lower() for vs in X.BC_VARIANTS.values() for v in vs} | {v(n).strip().lower() for vs in X.BC_VARIANTS.values() for v in vs}
    if _new_words(_text_of(dr[0].get('payload'))).strip().lower() not in own: return None
    tok = None
    for _ in range(10):
        r = svc.users().drafts().list(userId='me', maxResults=500, pageToken=tok).execute(); tok = r.get('nextPageToken')
        d = next((d['id'] for d in r.get('drafts') or [] if (d.get('message') or {}).get('id') == dr[0]['id']), None)
        if d or not tok: return d
def their_last_reply(lead):
    import sr_compose as X
    svc = X.gmail(); me = X._me(svc); o = lead.get('outreach') or {}
    t = svc.users().threads().get(userId='me', id=o['thread_id'], format='full').execute(); X.own_first(t)
    hdr = lambda m, k: next((h['value'] for h in m.get('payload', {}).get('headers', []) if h['name'] == k), '')
    theirs = [m for m in t['messages'] if 'DRAFT' not in m.get('labelIds', []) and not X.is_mine(m, me) and not X.is_auto(m)]
    if not theirs: return ''
    txt = _text_of(theirs[-1].get('payload'))
    return _new_words(txt)[:3000]


_NO = re.compile(r"\b(not (really )?interested|no,? (thanks|thank you|thx|ty)|no thx|thanks,? but no|(thanks|thank you),? but (i|we)('m| am|'re| are)? ?(good|ok|okay|fine|set)|"
                 r"not (right )?now|not at (the|this) (moment|time)|maybe (later|another time|in the future)|(we|i)('ll| will)? pass|pass on (this|it|that)|"
                 r"(we|i)('re| are|'m| am) (good|all set|set|fine)(,? thanks| for now|\s*[.!]?\s*$)|already (have|got|work with)|(edit|do) (my|our) own|not looking|not for (me|us)|"
                 r"not (a )?(good )?fit|not sure (this|it|that)('s| is| would be)? ?(for (me|us)|a (good )?fit|right for)|isn'?t (for (me|us)|a (good )?fit)|not in (the|our) budget|can'?t afford|unsubscribe|remove me|take me off|stop (emailing|messaging|contacting)|don'?t (email|contact|message)|"
                 r"^\W*no\W*$|^\W*not really\W*$|^\W*no[,.!]\s)")
_NOT_SURE = re.compile(r"\bnot (so |really |too |quite )?(sure|ok|okay|keen|convinced)\b|\bno ok\b")
# "Want to see what I mean?" gets "like what?" / "what did you have in mind?" more than "sure": that's a yes to being shown
_CURIOUS = re.compile(r"\bwhat (change|tweak|do you mean|do you have in mind|did you (have in mind|notice|see|spot|mean)|would you (change|do|tweak|suggest))\b|\bwhat('s| is) (the|this|that|your) (small |one |little )?(change|idea|tweak|suggestion)\b|"
                      r"^\W*(what is it|like what|how so|do tell|such as|explain|please explain|of course)\W*$|\btell me more\b(?! about (you|your|what you)\b)|\blike what\?|\ball ears\b|\bi'?m listening\b|\blet'?s hear\b|\bhear more\b")
# more ways people say no: "I have an editor", "nah", "my husband edits them", "please stop" were read as questions, so they got an answer draft and nudges
_NO2 = re.compile(r"^\W*((lol|haha|sorry|um|hmm)\W+)?(no|nope|nah|naw)\W*($|\s(i'?m|we'?re|not|thx|ty|sorry)\b)|^\W*(nope|nah|naw)\b|\b(we|i)('re| are|'m| am) all set\b|\b(please|just) stop\b(?! by)|\bleave me alone\b|^\W*(this is )?(spam|a? ?scam)\W*$|\bstop (spamming|this)\b|"
                  r"\bdon'?t (really |currently |actually )?(need|want) (an? |any |your |more |the |this\b|it\b)?(new |video )?(editor|editors|editing|edits|help|services?|\W*$)|\bdon'?t have (the|a|any|enough) (budget|money|funds)\b|"
                  r"\b(happy|content|satisfied) with (my|our|how|the way|what i|what we) |\b(love|enjoy|like|prefer) (to edit|editing|doing)\b[^.?!]{0,25}\b(my|our|it|them)|\b(edit|do) (it|them|everything|all of it|(all )?(of )?(my|our) (own )?(videos|stuff|editing)) (all )?(myself|ourselves)\b|\bi edit (it |them |everything )?myself\b|\bdo all (of )?my own\b")
_HAS = re.compile(r"\b(i|we)('ve| have|'ve got| have got| got)( already)? (an?|my|our|two|a great|a good)( own| full[- ]time| in[- ]house| regular| great| good| dedicated)* (editor|editors|editing team|team|guy)\b|\b(husband|wife|son|daughter|brother|sister|friend|partner|team|cousin) (already )?(edits|does (it|the edit\w*|my edit\w*|all))\b")
_OPEN = re.compile(r"\bbut\b.*\b(open|curious|interested|send|show|see|leaving|leaves|left|quit|looking for|love to|happy to)\b")
_YES2 = re.compile(r"^\W*(yes|yeah)?\W*(please|fire away|hit me( up)?|def(initely)?|y|love to|by all means|of course i do|feel free|shoot|bring it on|\U0001F44C|\U0001F64C|\U0001F64F|\U0001F525)\W*$|\b(yup|yess+|yea|yah)\b|\b(definitely|certainly)\b(?!,? not)|\b(always|totally|very) (open|happy|keen|up) (to|for)\b|"
                   r"\bwhat('s| is) wrong\b|\bwhat do you see\b|^\W*(can|could) you (please )?explain what you mean\W*$|\bgot my attention\b|\bplease share\b|\b(can|could|may) i see (it|that|what|them)\b|\bpermission granted\b")
# v121: 88 everyday answers tried, 40 were read as "a question": a no then got an answer draft and nudges, a yes got no trial clock
_NO3 = re.compile(r"\b(not|aren'?t|ain'?t) (currently |really |actively |even )?(taking on|hiring|outsourcing|accepting|in the market)\b|\b(don'?t|do not|never) (currently |really )?(outsource|hire|use editors)\b|\bfully staffed\b|\b(do|keep|handle|edit)\w* (it |them |this |that |everything |all |our editing |my editing )*in[- ]?house\b|"
                  r"\b(stick|sticking|stay|staying) with (my|our|what|how|the way)\b|\bkeep (doing|editing|handling) (it|them|this|my|our|everything)\b|\bno need\b(?! to\b)|^\W*(it'?s |that'?s )?not necessary\b|\b(to|will|must|'ll|gonna|respectfully|politely) (have to |respectfully |politely )*decline\b|"
                  r"\b(my|our) (editor|team|husband|wife|son|daughter|brother|sister|friend|partner|guy) (already )?(handles|does|takes care of|edits)\b|\bi'?m (ok|okay|fine|good),? (but )?(thanks|thank you|thx)\b|\b(thanks|thank you|appreciate (it|that|the \w+)),? but (no|nah)\b|"
                  r"\bretired from\b|\b(quit|leaving|left|done with) youtube\b|\bno longer (make|making|do|doing|post|posting|upload|uploading|active)\b|\bbut i (like|love|prefer) (my|how|it|the way)\b|^\W*((i'?ll|i'?m gonna|gonna|we'?ll|hard|easy) )*pass\W*$|"
                  r"\bcan'?t (right now|at the moment|at this time|take (this|it|you|anyone|anything) on|commit)\b|\b(i'?d|i would|we'?d) rather (not|keep|do|stay|edit)\b|"
                  r"\b(got|have) (it|this|that|everything) covered\b|\bno budget\b(?![^?]*\?)|^\W*(sorry\W+)?wrong (person|email|address)\b|\bdon'?t want to (see|hear|know|change)\b|^\W*(yeah\W+)?i don'?t think so\b|\bafraid not\b|\bunfortunately,? (not|no)\b|^\W*(maybe |perhaps )?next (year|month)\W*$|"
                  r"\bnot in need\b|^\W*(we'?re |i'?m |it'?s )?all good( here)?\b(?!,? (send|show))|\bnot my thing\b|\bprefer not\b|\bnot something (i|we) (need|want|do)\b|\bnot (currently |really )?taking (any|on|offers)\b|\b(i|we) (work|edit) alone\b|\b(already|currently) (working|work) with\b|\bnothing personal\b[^?]*\bno\b")
_YES3 = re.compile(r"\bi('?d| do| would| really)* (want|like|love) to (see|hear|know|take a look|have a look)\b(?! (at )?(your|about|more about|who|how you|some))|^\W*i (would|do)\W*$|^\W*(s[i\u00ed]|oui|ja|claro|sim|da)\b[\s\W]*(claro|por favor|bitte|please|s'il (te|vous) pla[i\u00ee]t)?\W*$|"
                   r"^\W*((ok|okay|hey|hi|hm+|oh)\W+)?(which (part|video|one|bit|moment|section)|what (part|bit|section|moment))\b(?! of the (world|country))|\bdo you have (an?|any) examples?\b|\ball for (it|that|this|feedback|improv\w+)\b|\bfeedback is (always |very )?(welcome|appreciated)\b|"
                   r"\b(i'?m|we'?re|i am|we are) (always |very |pretty )?open to (it|that|this|feedback|ideas|suggestions|seeing|hearing|a look)\b|\b(let me|happy to|glad to|i'?ll|i can|i could) (take|have) a look\b(?! at (your|you))|^\W*(okie|okey)[ -]?dokie?\b|\bsend (away|them|yours?)\b(?! portfolio| website| rates?)|\bi'?m game\b|\b(what|how) (exactly |specifically )?would (you|that|it) (do|fix|change|improve|look|work|edit|approach)\b|\bgood with (that|this|it)\b|\bi(ntrigued|'?m intrigued)\b|\bhit me with\b|^\W*(oh\W+)?(really\W+)?tell me\W*$|^\W*(go|proceed|continue|elaborate)\W*$")
# v128: answers to a job application, and short answers in other languages: 46 of 66 were read as "a question" ("the position has been filled" got nudges)
_NO4 = re.compile(r"\b(been|already|is|was|now) (now )?filled\b|\b(found|hired|chose|chosen|picked|selected|went with|going with|go with|gone with) (someone|somebody|another|an editor|a different|a new editor|other)\b|\balready (hired|found (one|someone))\b|"
                  r"\b(won'?t|will not|not|unable to|can'?t) (be )?(moving|move|proceed|proceeding|going|continue|continuing) (forward|ahead|with your)\b|\bdifferent direction\b|\b(role|position|job|spot|opening|vacancy)( is| has been| was)?( now)? (closed|filled|taken)\b|"
                  r"\bno longer (hiring|looking|need|searching|open|accepting)\b|\b(not|aren'?t) what (we|i)('re| are|'m| am) (looking|after)\b|"
                  r"\b(ended up|decided on) (hiring|going with|choosing)\b|\b(decided|chosen) not to (move|go|proceed|continue)\b|\bapplications? (are|is)( now)? closed\b|\b(fully|all) staffed\b|\bstaffed up\b|\bya ten(go|emos) (un |una )?editor|\bd[ée]j[àa] un (monteur|[ée]diteur)|\b(schon|bereits) (einen|eine) (editor|cutter)|\bj[áa] ten(ho|emos) (um )?editor|"
                  r"\bno,? gracias\b|\bnon,? merci\b|^\W*(no,? (gracias|grazie)|n[ãa]o,? obrigad[oa]|non,? merci|nein\b|nee\b|nie,? dzi|kein(e)? interesse|(je ne suis )?pas int[ée]ress|no me interesa|no estoy interesad|n[ãa]o (tenho interesse|estou interessad))")
_STILL = re.compile(r"\b(haven'?t|hasn'?t|not|isn'?t|aren'?t|didn'?t|before|until|if)\b[^.!?]{0,25}\b(filled|found|find|hired?|chosen?|picked|closed|decided|taken)\b|\bstill (open|looking|hiring|available)\b")
_YES4 = re.compile(r"\b(do|up for|give you|start with|open to|forward with|send|like|offer you|try)\b[^.?!]{0,20}\b(trial|test (edit|project|video|clip)|sample edit)\b(?! cost)|"
                   r"^\W*(s[ií],? (claro|por favor|gracias)|s[ií]\W*$|claro\b(?! que no)|por supuesto|dale\W*$|certo\W*$|va bene|me interesa\b|([çc]a )?m'int[ée]resse\b|sim\b|oui\b|bien s[ûu]r|avec plaisir|ja\b(?!,? aber)|gerne\b)")
_PRICE4 = re.compile(r"\b(cu[áa]nto (cuesta|cobras?|vale|es|ser[íi]a)|combien|was kostet|wie ?viel|quanto (custa|cobra|costa|fica)|wat kost|hoeveel)\b")
_AVAIL = re.compile(r"\bare you (still |also )?(free|available)\b(?= (to|on|at|for a|this|next|today|tomorrow|now|later|mon|tue|wed|thu|fri|sat|sun))")
_NO5 = re.compile(r"^\W*(yeah|yea|ya|oh|um+|eh|lol|haha)[\s,.]+(no|nah|nope)\b(?!,? (problem|worries|go|send|show))|\b(fuck|piss|bugger|sod|back) off\b|\bget lost\b|\bgo away\b|\b(it'?s|that'?s|gonna be|will be) a (hard |firm |polite )?no\b|\b(hard|firm) no\b|"
                  r"\bbut (i|we) (really |actually |just |do )?(enjoy|love|like|prefer) (editing|doing|to edit|to do)\b")
_YES5 = re.compile(r"^\W*(down|ya+|bet|sur|shure|yeh|ye|aight|alright|fine|cool|perfect|deal)\W*$|\b(can'?t|won'?t|wouldn'?t|couldn'?t|doesn'?t) hurt to (look|see|try|hear|take)\b|\b(i'?d|i would|we'?d|we would) be (totally |very |more than |definitely )?(open|down|up|happy|glad|willing) (to|for) (see|seeing|hear|hearing|look|looking|a look|take|taking|it|that)\b|\bworth a (look|try|shot)\b")
_PRICE5 = re.compile(r"\b(fees?|(the|a|any) catch)\b[^.!]*\?|\bwhat'?s the catch\b|^\W*whats the catch\W*$")
_THUMB = re.compile(r'[\s\W]*(\U0001F44D[\U0001F3FB-\U0001F3FF]?|:\+1:|\(y\))[\s\W]*')
# ---- a clear no = never emailed again (Ritch's email promises it). "I edit them myself" or "maybe later" ends the follow-ups too, but isn't a clear no
_CLEAR = re.compile(r"^\W*((hi|hey|hello|sorry|um+|lol|haha)( ritch)?\W+)?(no|nope|nah|naw|non|nein|nee)\W*$|\bno,? (thanks|thank you|thx|ty|gracias|grazie)\b|\bnon,? merci\b|\bn[ãa]o,? obrigad|\bnein,? danke|\b(thanks|thank you),? but no\b|\bnot (really |at all )?interested\b|\b(not|isn'?t|never) (really |a (good )?fit )?for (me|us)\b|"
                    r"\bnot (a )?(good )?fit\b|\bunsubscribe\b|\bremove (me|us|my)\b|\btake (me|us) off\b|\b(please|just) stop\b(?! by)|\bstop (emailing|messaging|contacting|spamming|writing|this)\b|\b(don'?t|do not|never) (e-?mail|contact|message|write)\b|\bleave (me|us) alone\b|\b(fuck|piss|bugger|sod|back) off\b|\bget lost\b|\bgo away\b|"
                    r"^\W*(this is )?(spam|a? ?scam)\W*$|\b(we|i)('ll| will)? pass\b|\b(respectfully|politely) (decline|pass)\b|\bto decline\b|\bno need\b(?! to\b)|\ball set\b|\b(hard|firm) no\b|\bit'?s a no\b|\bnot for me\b")
def clear_no(reply):
    r = (reply or '').lower().replace('\u2019', "'").strip()
    return bool(_CLEAR.search(r)) and not _OPEN.search(r) and not re.search(r"\b(send (it|that|me|over)|show me|let me see|go ahead)\b", r)
NO_MSG = "They said no, and your email promised to leave it there, so SwipeReach doesn't write to them again"
_NOL = threading.Lock(); _NOS = [0.0, set()]
def said_no(lead):
    """this person said a clear no (to any lead with this address, also one that is deleted by now)"""
    em = str((lead or {}).get('email') or '').strip().lower()
    if (lead or {}).get('no_more'): return True
    if not em or (lead or {}).get('test_of'): return False   # a test copy has your own address
    if time.time() - _NOS[0] > 3:   # asked for every lead on today's list: one look every few seconds
        _NOS[:] = [time.time(), set(C.load_settings().get('no_more') or []) | {str(l.get('email') or '').strip().lower() for l in C.worked() if l.get('status') == 'denied' and not l.get('test_of')}]
    return em in _NOS[1]
def never_again(lead, on=True):
    """keep (or take back) a clear no: on the lead, and by address so a deleted or second lead can't bring them back"""
    C.patch(lead['channel_id'], no_more=datetime.now(timezone.utc).isoformat()[:19] if on else None)
    if on: unschedule(lead['channel_id'])
    em = str(lead.get('email') or '').strip().lower(); _NOS[0] = 0.0
    if not em or lead.get('test_of'): return
    with _NOL:
        S = C.load_settings(); N = [x for x in (S.get('no_more') or []) if x != em] + ([em] if on else []); S['no_more'] = N; C.save_settings(S)
def last_fu(lead):
    """what the newest follow-up they got was about: next | time | editor | bye, '' = none sent"""
    o = lead.get('outreach') or {}; n = len(o.get('followups') or [])
    return (o.get('fu_kinds') or {}).get(str(n - 1), '') if n else ''
def bare_no(lead, reply):
    """just "No" to "Do you do all the editing yourself?": most likely someone else edits, maybe a no to you. Nothing more goes out by itself and no answer is drafted: you read it"""
    return last_fu(lead) == 'time' and bool(re.fullmatch(r"\W*(no|nope|nah|not all( of it)?)\W*", (reply or '').lower()))
_WANTS = re.compile(r"\b(sure|send|show|see|(20|twenty)[- ]?sec\w*|version|love (that|it|to)|sounds|interested|go ahead|please|why not|curious|ok|okay)\b")
def read_reply(lead, reply):
    """kind_of, knowing what was asked. "Do you do all the editing yourself?" gets "yes, just me", "I do it all myself" or a bare "no": an answer, not a yes and not a no"""
    k = kind_of(reply, (lead.get('outreach') or {}).get('style')); r = (reply or '').lower()
    if last_fu(lead) == 'time' and (k == 'no' and (not clear_no(reply) or bare_no(lead, reply)) or k == 'sure' and not _WANTS.search(r)): return 'question'
    return k
def kind_of(reply, style=''):
    """_kind plus the thumbs up: the older emails said "not looking? just reply with a 👍"; "Want to see what I mean?" + 👍 is a yes"""
    r = (reply or '').lower().replace('\u2019', "'").strip()
    if _THUMB.fullmatch(r) and style in ('winner', 'seven', 'insight', 'best', 'deep'): return 'sure'
    k = _kind(reply)
    if k == 'no': return k
    if _NO5.search(r) and not _OPEN.search(r) and not re.search(r"\b(send (it|that|me|over)|show me|let me see|go ahead)\b", r): return 'no'
    if k == 'question' and _PRICE5.search(r): return 'price'
    if k == 'question' and _YES5.search(_NOT_SURE.sub(' ', r)): return 'sure'
    if any(_NO4.search(x) for x in re.findall(r'[^.!?\n]+[.!?\n]?', r) if not re.match(r'\W*(have|has|did|do|does|is|are|was|were|why|who|what|how|when|if)\b.*\?\W*$', x)) and not _STILL.search(r) and not _OPEN.search(r): return 'no'
    if k == 'price' and _AVAIL.search(r) and _kind(_AVAIL.sub(' ', r)) != 'price': k = 'question'   # "are you free Monday?" is not about money
    if k == 'question' and _PRICE4.search(r): return 'price'
    if k == 'question' and _YES4.search(r): return 'sure'
    if _NO3.search(r) and not _OPEN.search(r) and not (k == 'sure' and re.match(r"\W*(yes|absolutely|definitely|sure)\b(?!,? (but|no))", r)) and not re.search(r"\b(send (it|that|me|over)|show me|let me see|go ahead)\b", r): return 'no'
    if k == 'question' and re.search(r"\b(is|are) (this|it|that|you) (a )?(paid|paying)\b", r): return 'price'
    if _NO2.search(r) and not (k == 'sure' and _OPEN.search(r)): return 'no'
    if _HAS.search(r) and not _OPEN.search(r) and k != 'sure': return 'no'
    if k == 'question' and not _AVAIL.search(r) and re.search(r"\b(is|are) (this|it|that|you) (really |actually )?(doing (this|it) )?(for )?free\b", r): return 'price'
    if k == 'question' and (_YES2.search(_NOT_SURE.sub(' ', r)) or _YES3.search(_NOT_SURE.sub(' ', r))): return 'sure'
    return k
def _kind(reply):
    """what their answer means. 'no' first: a no read as a yes drafted "Awesome! I'll get started" to someone who said "not sure this is for me"
    (the template is what goes out while Claude is signed out), and a no read as a question got follow-up nudges"""
    r = (reply or '').lower().replace('\u2019', "'").strip()
    if _NO.search(r) or re.fullmatch(r'[\s\W]*(\U0001F44D[\U0001F3FB-\U0001F3FF]?|:\+1:|\(y\))[\s\W]*', r): return 'no'   # a lone 👍 answers your own "not looking? just reply with a 👍'
    if re.search(r'\b(rate|rates|price|pricing|cost|costs|charge|budget|how much|per video|quote)\b', r): return 'price'
    r2 = _NOT_SURE.sub(' ', r)   # "not sure" / "not ok" are not a yes
    ask = re.search(r"\b(send (it|that|me|over|the)|show me|let me see|let.?s see|go ahead|go for it|please do|do it|go on|i'?m down|down for it)\b", r2)
    if re.search(r"\b(i know|i'?m aware|been meaning to|working on it)\b", r2) and not ask: return 'question'   # "yeah I know, I've been meaning to fix it" agrees with you, it doesn't ask for the edit
    if ask or _CURIOUS.search(r2) or re.search(r"\b(sure|yes|yeah|yep|sounds good|love to see|happy to see|would love|i'?d love (that|it|to)|absolutely|ok|okay|why not|sounds (cool|great|fun|interesting|awesome)|"
                         r"(that|it) (would|'?d) be (great|cool|awesome|nice|sick|amazing)|i'?m (interested|curious|keen)|interested|curious)\b", r2): return 'sure'
    return 'question'


def call_slots(lead, n=2):
    """two specific times for a quick call, in THEIR time (Josh: 'I'm free Tuesday at 2PM or Thursday at 4PM'). Setting call_slots overrides."""
    own = (C.load_settings().get('call_slots') or '').strip()
    if own: return own
    off = tz_of(lead)
    local = datetime.now(timezone.utc) + timedelta(hours=off); out = []; d = local + timedelta(days=1)
    hours = [14, 16]
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5: out.append(f"{d.strftime('%A')} at {(hours[len(out)] - 1) % 12 + 1} {'PM' if hours[len(out)] >= 12 else 'AM'}")
    return ' or '.join(out) + ' your time'


_ASKS = [   # what they actually asked, for the answers written without Claude ("Who is this?" got "easiest is a quick call so I can answer properly")
    ('work', r"\b(portfolio|(examples?|samples?) of (your|the|any|some|past|previous) ?\w* ?(work|edits?|editing|videos?)|(your|past|previous|other) (work|edits)\b|show ?reel|your reel|(any|some|have) (examples|samples)\b)"),
    ('auto', r"\b(automated|(is|are) (this|you) (an? )?(ai|bot|real|spam|scam)|mass (email|mail)|chat ?gpt|real person)\b"),
    ('who', r"\bwho('?s| is| are) (this|you)\b|\bdo i know you\b|\bhave we met\b|\bwhat do you do\b"),
    ('found', r"\bhow('?d| did) you (find|come across|hear about|discover|get)\b|\bwhere did you (find|get)\b"),
    ('manager', r"\b(talk|speak|reach out|write|go|contact|email|check|message) ?(to|with|through)? my (manager|agent|assistant|team|management|producer|partner|husband|wife)\b|\bmy (manager|agent|assistant|management|producer) (handles|takes care|deals|does|will)\b"),
    ('free', r"\bfree\b"),
    ('which', r"\b(which|what) (part|bit|moment|section|change|tweak|video)\b|\bwhat (do|did) you mean\b|\bwhat('?s| is| was) (it|that|the (change|tweak|idea))\b|\bwhat (did you (see|notice)|would you change)\b"),
    ('call', r"\b(a|quick|do|have|on|jump on a|the) (call|zoom|chat)\b|\bcall me\b")]
def asked(reply):
    """which plain question they asked, '' when none of these"""
    r = (reply or '').lower().replace('\u2019', "'")
    return next((k for k, p in _ASKS if re.search(p, r)), '')
def plain_answer(lead, reply, kind, slots, which):
    """a short answer to what they asked, without Claude; None = the usual template fits"""
    import sr_compose as X
    a = asked(reply); n = lead.get('first_name') or ''; hi = f"Hey{' ' + n if n else ''}! "
    if kind == 'question' and not a and last_fu(lead) == 'time' and not lead.get('sample_sent') and not re.search(r'\?|\b(editor|team|husband|wife|assistant|agency)\b', reply or '', re.I): return "Makes sense, thanks for telling me! Want me to send you that 20 second version, so you can see how your next one could start?"   # "yes, it's just me"
    seen = bool(lead.get('sample_sent')) or lead.get('status') in ('pitched', 'client')
    if kind == 'no' or not a or seen: return None
    offer = f"Want me to put together a quick 15-20 second version of {which} so you can see what I mean?"
    if (lead.get('outreach') or {}).get('style') == 'warm' or lead.get('mode') == 'manual': offer = "Happy to start with a quick trial on a short section if that makes it an easier call."   # they were hiring: no "your newest one"
    elif kind == 'sure' and a != 'work': offer = f"I'll put together a quick 15-20 second version of {which} so you can see what I mean 🙂"   # they said yes already
    if a == 'work':
        u = X.portfolio_link(lead); return hi + (f"Here's some of my work: {u}\n\n" if u else "Easiest way to show you is on your own video. ") + offer
    if kind == 'price': return hi + f"The short 15-20 second version is free, no strings. If you like it, we can hop on a quick call and I'll give you a price that fits. Want me to put it together?" if a == 'free' else None
    if a in ('who', 'auto'): return hi + f"I'm Ritch, I edit long-form YouTube videos. {offer}"
    if a == 'found': return hi + f"I came across your channel on YouTube. I edit long-form videos, so I always notice how they open. {offer}"
    if a == 'manager' and '@' not in (reply or ''): return hi + "Happy to go through them. What's the best email to reach them at?"
    if a == 'which' and (lead.get('outreach') or {}).get('style') == 'winner':
        here = '' if X.winner_fields(lead).get('mode') == 'note' else "It's the opening, the first 20 seconds or so. "
        if re.search(r'(which|what) video', (reply or '').lower()): here = (f'The one called "{X._subj_title(t)}". ' if (t := (emailed_video(lead) or {}).get('title')) else '')
        return hi + here + f"It's easier to show than explain, so I'll put together a quick 15-20 second version of {which} and send it over in the next day or two 🙂"
    if a == 'call' and kind != 'sure': return hi + f"Happy to! I'm free {slots}. If you had another time in mind, just tell me and I'll see if I can make it work."
    return None
def reply_text(lead, reply, convo=None):
    """their reply -> your answer: Claude with your master doc when it can, otherwise your own short templates"""
    import sr_compose as X
    k = read_reply(lead, reply); n = lead.get('first_name') or ''; p = price(lead)
    trial = lead.get('status') in ('pitched', 'meeting', 'client') or bool(lead.get('sample_sent'))   # they've seen the 15-20 s edit
    who = [w for w, _ in convo or []]; later = 'them' in who and 'you' in who[who.index('them'):]   # you answered them before: this is a conversation now, not the first yes
    busy = C.load_settings().get('have_client', True) is not False   # your Setup switch: the 'another creator' line only while it's true
    slots = call_slots(lead); ins = (lead.get('outreach') or {}).get('style') == 'insight'
    bz = "I'm editing for another creator right now, but I can fit yours in this week. " if busy else ''; W = X.winner_fields(lead)
    ev = emailed_video(lead); moved = ev is not lead.get('latest_video') and ev.get('title')   # they posted again since your email: "your newest one" would be another video
    pt = W.get('mode') == 'point'; which = f"your {W['topic']} video" if pt and W.get('topic') else f'"{X._subj_title(ev["title"])}"' if (moved or pt) and ev.get('title') else 'your newest one'
    skip_ = {str(lead.get('email') or '').lower()}; ref = next((e for e in re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]*\w', reply or '') if e.lower() not in skip_), '')   # "email my manager at ..."
    to_ = f", and I'll send it to {ref}" if ref and re.search(r'(?i)\b(?:to|at)\s+(?:me at\s+)?' + re.escape(ref), reply or '') else ''   # "send it to my manager at bob@..."
    call_ = re.search(r'(?i)\b(?:call|zoom|chat|meet|meeting)\b', reply or '') and re.search(r'(?i)\b(?:free|available|when|hop on|jump on|schedule|book|can we|could we|let\'?s|want to)\b', reply or '') and not re.search(r'(?i)\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b|\btomorrow\b|\d ?(?:am|pm)\b', reply or '')   # they named a time: don't answer with other ones
    tmpl = {'sure': (f"Awesome{', ' + n if n else ''}! I'll put together a quick 15-20 second version so you can see exactly what I mean, and send it over in the next day or two 🙂 "
                     f"Happy to walk you through it on a quick call too. I'm free {slots}." if ins else
                     (f"Awesome{', ' + n if n else ''}! {bz}I'll put together a quick 15-20 second version of {which} so you can see exactly what I mean{to_} 🙂"
                      if (lead.get('outreach') or {}).get('style') == 'winner' else
                      f"Awesome{', ' + n if n else ''}! I'll get started on it and send it over in the next day or two 🙂 Is there a video you'd like me to use, or should I pick one?")),
            'price': f"Great question! For videos like yours I usually charge around {re.sub(r' per .*$', '', p['text'])} per video ({p.get('monthly', '')} as a monthly setup), depending on length and how much "
                     f"editing it needs. Easiest is a quick 10-minute call so I can give you an exact number. I'm free {slots}.",
            'price_later': f"Good question{', ' + n if n else ''}! It depends on the length and how much editing each video needs. Easiest is I {'do a quick trial on a short section' if (lead.get('outreach') or {}).get('style') == 'warm' or lead.get('mode') == 'manual' else 'send the 15-20 second edit'} first so you can see the fit, then we hop on a quick call and I'll give you a price that matches. I'm free {slots}.",
            'no': "Totally understand, thanks for getting back to me! If anything changes down the line, feel free to reach out anytime.",
            'question': f"Perfect, thank you{', ' + n if n else ''}! I'll reach out to them there." if ref else f"Absolutely{', ' + n if n else ''}! I'm free {slots}. Does either of those work for you?" if call_ else f"Thanks for getting back to me{', ' + n if n else ''}! Easiest is a quick call so I can answer properly. I'm free {slots}."}
    try:
        prompt = (X.VOICE + "\nYou are replying, as Ritch (long-form video editor), to a creator who answered his cold email. Use Ritch's rules below. "
                  "Short (under 80 words), warm, human, no sign-off, no subject. If they said yes to the free 15-20 second sample, say you'll send it in a day or two. "
                  + (f"If they ask about price, a fair range for them is {p['text']}, and as an anchor {p.get('monthly', '')} as a regular monthly setup (only give prices if they asked). " if trial else
                     "NO PRICE YET: they haven't seen the free 15-20 second edit. If they ask about price, say it depends on length and complexity, you'll send the edit first so they can see the fit, then a price on a quick call. ") +
                  f"Editor Josh's rule: once they reply, the goal is a quick call. Don't explain what you do or type paragraphs. When it fits (price, questions, or after the edit), offer two specific times: 'I'm free {slots}.' " +
                  ("They answered an insight email ('want me to show you?'): if they said yes, say you'll put together a quick 15-20 second version showing exactly what you meant, send it in a day or two, and offer the call times. " if ins and not later and not trial else '') +
                  "If they said sure, either say you'll send the edit in a day or two or ask what style they'd like. If they decline, be gracious in one or two lines. Answer what they actually asked first, in one plain sentence: who you are (Ritch, a long-form video editor), how you found them (came across the channel on YouTube), which part you meant. If they ask whether it's automated, just say who you are; never claim the email was typed by hand. Never make up a client, a result, a number or a link. If they send you to a manager without an address, ask for the best email.\n"
                  + (f"They asked for your work: include this link: {X.portfolio_link(lead)}\n" if asked(reply) == 'work' and X.portfolio_link(lead) else '')
                  + (f"They gave another address to write to ({ref}): thank them in one line and say you'll reach out there. Don't pitch.\n" if ref else '')
                  + (("They answered " + ('your follow-up "Do you do all the editing yourself?", so a yes only means they edit themselves: ask if you should send the 20 second version, so they can see how their next video could start. The first email asked ' if last_fu(lead) == 'time' and k != 'sure' else '') + "'Want me to send you a 20 second version?': their best point comes late and the version opens with it. If they said yes, " if pt else "They answered 'Want to see what I mean?' about the first 20 seconds of their newest video. If they said yes, ") + ('include this line: "' + bz.strip() + '" and ' if busy else 'never say you are working with other creators, and ') + "say you'll send a quick 15-20 second version of " + (which + '.' if pt else f'their video {which} (they posted a newer one since, so name this one).' if moved else 'their newest one.') + (f" What the email pointed at: {W.get('recent_change') or W.get('trial_fix')}. If they ask what you mean, answer with that in one plain sentence." if W.get('recent_change') or W.get('trial_fix') else '') + "\n" if (lead.get('outreach') or {}).get('style') == 'winner' and not later and not trial else '') +
                  (("You already sent the free 15-20 second edit: never offer it again. If they like it, suggest a quick 10-minute call, then the price. " if lead.get('sample_sent') else '') + ("You already gave them a price. " if lead.get('status') == 'pitched' else '') if trial else '') +
                  ("\nTHIS IS NOT THEIR FIRST ANSWER, and this wins over the rules above. The conversation so far, oldest first:\n<<<\n" + '\n---\n'.join(('RITCH: ' if w == 'you' else 'THEM: ') + x for w, x in convo) + "\n>>>\nAnswer only their newest message, in line with what was already said. Don't introduce yourself again, don't repeat an offer or a line that is already there, and never say something was done or sent unless the conversation shows it.\n" if later else '') +
                  "Ritch's rules:\n" + X._rules()[:6000] + f"\n\nTheir channel: {lead.get('title')} ({lead.get('niche')}). Their reply:\n<<<\n{reply}\n>>>\n"
                  'Reply ONLY with JSON: {"body": ""}')
        m = re.search(r'\{.*\}', X.ask_claude(prompt, 120), re.S)
        b = X.fix(json.loads(m.group(0))['body']).strip()
        if b: return {'body': b, 'kind': k, 'engine': 'claude'}
    except Exception: pass
    own = plain_answer(lead, reply, k, slots, which)
    if (later or trial) and k in ('sure', 'question') and not own:
        hi = f"Awesome{', ' + n if n else ''}! " if k == 'sure' else ''; loved = re.search(r"\b(lov(e|ed|ing)|like(d)? (it|this|that)|(looks|was|is|it's|that's) (really |so |very )?(good|great|amazing|awesome|cool|sick|fire|perfect)|amazing|awesome|incredible|fantastic)\b", (reply or '').lower())
        if lead.get('status') in ('pitched', 'client') and k == 'sure': own = hi + "Happy to get started. Which video should I take first?"
        elif trial and (k == 'sure' or loved): own = f"Glad you liked it{', ' + n if n else ''}! Want to hop on a quick 10-minute call this week? I'd love to hear what you need, then I'll send a price that fits. I'm free {slots}." if loved else hi + f"Want to hop on a quick 10-minute call this week? I'd love to hear what you need, then I'll send a price that fits. I'm free {slots}."
        elif k == 'sure': own = hi + "I'm on it, I'll send it over as soon as it's ready 🙂"
    if own: return {'body': own, 'kind': k, 'engine': 'template'}
    return {'body': tmpl['price_later' if k == 'price' and not trial else k], 'kind': k, 'engine': 'template'}


def reply_draft(lead):
    import sr_compose as X
    if not (lead.get('outreach') or {}).get('thread_id'): return {'error': 'No email thread for this lead yet'}
    if said_no(lead): return {'error': NO_MSG}
    r = their_last_reply(lead)
    if not r: return {'error': "Couldn't find their reply in the thread"}
    try: convo = talk(lead)
    except Exception: convo = None
    d = reply_text(lead, r, convo)
    try: old = old_nudge(lead)
    except Exception: old = None
    did = X.followup_draft(lead, 0, d['body'], old)
    return dict(d, draft_id=did, their_reply=r[:600])


# =====================================================================================================
# 9) SAMPLE EDIT KIT: the best 90 seconds of their video, downloaded and ready to edit
# =====================================================================================================
def promised(lead):
    """(start, end, why) of the part of the newest video the email promised to re-cut. Before, the clip was a random stretch a third in,
    so the first 20 seconds the email talks about weren't even in it"""
    import sr_compose as X
    W = X.winner_fields(lead)
    if not W or W.get('skip') or W.get('mode') != 'point' and W.get('recent_id') != (lead.get('latest_video') or {}).get('video_id'): return None
    t = (W.get('trial_line') or {}).get('seconds'); y = W.get('y'); far = max([int(x) for x in (t, y) if x is not None] or [0])
    if W.get('mode') == 'note' and (y or 0) > 90: return max(0, int(y) - 15), int(y) + 80, 'the part you noticed'
    return 0, max(95, min(far + 30, 300)), 'the opening, what your email promised' + (f', up to the line at {far // 60}:{far % 60:02d} it needs' if far > 65 else '')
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


def emailed_video(lead):
    """the video the email was about. "Latest video" moves on when they post again (or the email used another recent one on purpose),
    and the clip then came from a video the email never mentioned"""
    import sr_compose as X
    W = X.winner_fields(lead); lv = lead.get('latest_video') or {}
    if (lead.get('outreach') or {}).get('style', 'winner') != 'winner' or not W or W.get('skip') or not W.get('recent_id') or W['recent_id'] == lv.get('video_id'): return lv
    return {'video_id': W['recent_id'], 'title': W.get('recent_title') or ''}
_GONE = re.compile(r'(?i)private video|video unavailable|has been removed|members[- ]only|join this channel|been terminated|not available in your country|premieres? in|live event')
NO_CLIP = "SwipeReach doesn't download from YouTube any more. Ask them for the video file, the quality is better too"
def sample_kit(lead, log=lambda m: None):
    import sr_compose as X, subprocess
    lead = dict(lead, latest_video=emailed_video(lead))
    vid = (lead.get('latest_video') or {}).get('video_id')
    if not vid: return {'error': "there's no YouTube video saved for this lead, so there is nothing to clip. Ask them which video to use"}
    if not C.yt_down(): return {'error': NO_CLIP}
    yd, ff = X._tool('yt-dlp'), X._tool('ffmpeg')
    if not yd or not ff: return {'error': "Two helper programs are missing (yt-dlp and ffmpeg, in C:\\ZXP\\bin), so the clip can't be downloaded"}
    try: X.lead_transcript(lead)
    except Exception: pass
    dur = 0
    try:
        p = subprocess.run([yd] + X._jsrt(yd) + ['--no-warnings', '--print', 'duration', 'https://www.youtube.com/watch?v=' + vid], capture_output=True, text=True, timeout=60, creationflags=X.NOFLAGS)
        dur = float((p.stdout or '0').strip().splitlines()[0])
    except Exception: pass
    pr = promised(lead)
    if pr: start, end, why = pr
    else: start, why = _pick_moment(lead, dur); end = start + 95
    safe = re.sub(r'[^\w\- ]', '', lead.get('title') or vid).strip()[:60] or vid
    d = os.path.join(os.path.expanduser('~'), 'Videos', 'SwipeReach Samples', safe); os.makedirs(d, exist_ok=True)
    out = os.path.join(d, f'{safe} - {start // 60}m{start % 60:02d}s.mp4')
    log(f'downloading {start // 60}:{start % 60:02d}-{end // 60}:{end % 60:02d} of their video')
    def get():
        try: return subprocess.run([yd] + X._jsrt(yd) + ['--no-warnings', '--no-playlist', '-f', 'bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b',
                        '--merge-output-format', 'mp4', '--download-sections', f'*{start}-{end}', '--force-keyframes-at-cuts', '--ffmpeg-location', ff,
                        '-o', out, '--force-overwrites', 'https://www.youtube.com/watch?v=' + vid], capture_output=True, text=True, timeout=600, creationflags=X.NOFLAGS)
        except subprocess.TimeoutExpired: return subprocess.CompletedProcess([], 1, '', 'it took more than 10 minutes')
    have = lambda p: p.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 100000   # an older clip still in the folder is not this download
    p = get(); ok = have(p); err = ((p.stderr or '').strip().splitlines() or [''])[-1]
    if not ok and not _GONE.search(err) and 'more than 10 minutes' not in err:   # YouTube changes and the downloader needs its update: update it and try once more
        log('updating the video downloader and trying again')
        try: subprocess.run([yd, '-U'], capture_output=True, timeout=120, creationflags=X.NOFLAGS)
        except Exception: pass
        p = get(); ok = have(p); err = ((p.stderr or '').strip().splitlines() or [''])[-1]
    with open(os.path.join(d, 'about this sample.txt'), 'w', encoding='utf-8') as f:
        f.write(f"{lead.get('title')}\nVideo: https://www.youtube.com/watch?v={vid}&t={start}s\nClip: {start // 60}:{start % 60:02d} to {end // 60}:{end % 60:02d} ({why})\n"
                f"Edit 15-20 seconds of this into your best work, then reply in the same Gmail thread.\n" + (f"What to do: {X.trial_plan(X.winner_fields(lead))}\n" if pr else '') + f"\nTranscript:\n{lead.get('transcript') or '(not available)'}\n")
    if not ok: __import__('logging').getLogger('sr').warning('clip: %s', err[:300])
    if not ok: return {'error': ('That video is private, removed or members-only now' if _GONE.search(err) else 'YouTube is asking this PC to prove it is not a bot. Try again in an hour' if 'not a bot' in err else 'YouTube refused the download just now. Try again in a few minutes') + '. The folder that opened has the link and the timestamp.', 'folder': d}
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


_DST_N = {'US', 'CA', 'GB', 'UK', 'IE', 'PT', 'ES', 'FR', 'DE', 'NL', 'BE', 'IT', 'CH', 'AT', 'SE', 'NO', 'DK', 'PL', 'CZ', 'FI', 'GR', 'RO', 'IL'}
def tz_of(lead, now=None):
    cc = str((lead or {}).get('country') or '').upper(); now = now or datetime.now(timezone.utc); off = TZ.get(cc, -5)   # unknown: most of your leads are North American
    summer = (4 <= now.month <= 10) if cc in _DST_N or cc not in TZ else (now.month >= 10 or now.month <= 3) if cc in ('AU', 'NZ') else False
    return off + (1 if summer else 0)
def awake_there(lead, now=None):
    """a weekday between 7 AM and 8 PM their time"""
    now = now or datetime.now(timezone.utc); t = now + timedelta(hours=tz_of(lead, now)); return t.weekday() < 5 and 7 <= t.hour < 20
def their_morning(lead, hour=9):
    off = tz_of(lead)
    now = datetime.now(timezone.utc); local = now + timedelta(hours=off)
    t = local.replace(hour=hour, minute=random.randint(0, 40), second=0, microsecond=0)
    if t <= local + timedelta(minutes=10): t += timedelta(days=1)
    if t.weekday() >= 5: t += timedelta(days=7 - t.weekday())   # weekends: Monday morning
    return (t - timedelta(hours=off)).astimezone(timezone.utc)


def after_testing(now=None):
    """testing mode went off: emails whose time passed meanwhile never leave in a pile. Each gets a new time: their next morning, at least 10 minutes after any other"""
    now = now or datetime.now(timezone.utc); idx = _idx(); gap = timedelta(minutes=10); new = {}
    with _QLK:
        S = C.load_settings(); q = S.get('send_queue') or []; late = [x for x in q if not _dt(x['at']) or _dt(x['at']) <= now + timedelta(minutes=10)]
        if late:
            taken = sorted(_dt(x['at']) for x in q if x not in late)
            for x in late:
                t = their_morning(idx.get(x['cid']) or {})
                while any(abs(t - y) < gap for y in taken): t += timedelta(minutes=random.randint(3, 8))
                taken.append(t); new[x['cid']] = t.isoformat()
            S['send_queue'] = [dict(x, at=new[x['cid']]) if x['cid'] in new else x for x in q]
        a = dict(S.get('autosend') or {})
        if a.get('on'): a['next'] = (now + timedelta(minutes=random.uniform(*AUTO_GAP))).isoformat(); S['autosend'] = a
        if late or a.get('on'): C.save_settings(S)
    if new:
        def f(L):
            for l in L:
                if l.get('channel_id') in new and (l.get('outreach') or {}).get('fu_at'): l['outreach']['fu_at'] = new[l['channel_id']]
            return True
        C.mutate(f, list(new))
    return len(new)
def _idx(): return C._index() if C.leads_ro() is not None else {}


def queue():
    """every email that will go out by itself: timed ones, and the ones you approved for automatic sending (auto=True, with about when)"""
    return list(C.load_settings().get('send_queue') or []) + auto_line()


_QLK = threading.RLock()   # the send queue is changed from the Gmail check, clicks and the 30 s sender: one at a time
def schedule(cid, draft_id, at):
  with _QLK:
    S = C.load_settings(); q = [x for x in (S.get('send_queue') or []) if x['cid'] != cid]
    q.append({'cid': cid, 'draft_id': draft_id, 'at': at.isoformat()}); S['send_queue'] = q
    if S.get('auto_queue'): S['auto_queue'] = [x for x in S['auto_queue'] if x['cid'] != cid]   # a fixed time replaces automatic sending, never both
    C.save_settings(S)


def unschedule(cid):
  with _QLK:
    S = C.load_settings(); q = S.get('send_queue') or []; a = S.get('auto_queue') or []
    S['send_queue'] = [x for x in q if x['cid'] != cid]; S['auto_queue'] = [x for x in a if x['cid'] != cid]
    if len(S['send_queue']) < len(q) or len(S['auto_queue']) < len(a): C.save_settings(S)


# ---------- automatic sending: emails you read and approved leave one by one ----------
AUTO_RAMP = [5, 10, 15, 20]   # first emails a day, by week since you turned it on. A personal Gmail that suddenly sends a lot gets flagged
AUTO_GAP = (9, 20)            # minutes between two of them, a different number each time
AUTO_HOURS = (8, 18)          # only on weekdays, in the creator's daytime


def auto_cfg(S=None): return dict((S or C.load_settings()).get('autosend') or {})


def auto_save(**kw):
    with _QLK: S = C.load_settings(); S['autosend'] = dict(S.get('autosend') or {}, **kw); C.save_settings(S); return S['autosend']


def auto_limit(day=None):
    a = auto_cfg(); d = _dt(a.get('start')); wk = max(0, ((day or _today()) - d.astimezone().date()).days // 7) if d else 0
    return min(int(a.get('max') or 20), AUTO_RAMP[min(wk, len(AUTO_RAMP) - 1)])


def auto_left():
    """how many more may leave today: every first email counts, also the ones you sent by hand. A warm-up that is on wins"""
    a = auto_cfg(); n = max(sent_today(True, drafts=False), int(a.get('n') or 0) if a.get('day') == _today().isoformat() else 0)
    left = auto_limit() - n; w = warmup()
    if w.get('on'): left = min(left, w['limit'] - sent_today(drafts=False))
    return max(0, left)


def auto_awake(lead, now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc); t = now + timedelta(hours=tz_of(lead, now)); return t.weekday() < 5 and AUTO_HOURS[0] <= t.hour < AUTO_HOURS[1]


def auto_line(now=None):
    """the approved emails in order, each with about when it leaves ('at' is None while automatic sending is off)"""
    S = C.load_settings(); q = S.get('auto_queue') or []; a = auto_cfg(S)
    if not q: return []
    if not a.get('on'): return [dict(x, at=None, auto=True) for x in q]
    now = now or datetime.now(timezone.utc); nx = _dt(a.get('next')); start = max(now + timedelta(minutes=1), nx or now); used, per, out = [], {_today(): auto_limit() - auto_left()}, []
    gap = timedelta(minutes=sum(AUTO_GAP) / 2); idx = C._index() if C.leads_ro() is not None else {}
    for x in q:
        l = idx.get(x['cid']) or {}; t = start
        for _ in range(3000):
            d = t.astimezone().date()
            if per.get(d, 0) >= auto_limit(d): t = datetime.combine(d + timedelta(days=1), datetime.min.time()).astimezone(); continue
            if not auto_awake(l, t): t += timedelta(minutes=15); continue
            c = next((u for u in used if abs(u - t) < gap), None)
            if c: t = c + gap; continue
            break
        used.append(t); d = t.astimezone().date(); per[d] = per.get(d, 0) + 1; out.append(dict(x, at=t.astimezone(timezone.utc).isoformat(), auto=True))
    return out


def auto_add(cid, draft_id, text):
    unschedule(cid)
    with _QLK: S = C.load_settings(); S['auto_queue'] = (S.get('auto_queue') or []) + [{'cid': cid, 'draft_id': draft_id, 'text': text}]; C.save_settings(S)


def auto_set(on, most=None):
    a = auto_cfg(); now = datetime.now(timezone.utc); last = _dt(a.get('last') or a.get('start'))
    kw = {'on': bool(on), 'paused': ''}
    if most: kw['max'] = max(1, min(AUTO_RAMP[-1], int(most)))
    if on and not a.get('on'):
        kw['since'] = now.isoformat()   # bounces from before don't stop it again
        if not last or now - last > timedelta(days=14): kw['start'] = now.isoformat()   # new, or a long break: from 5 a day again
    return auto_save(**kw)


def auto_bounces(days=7):
    """addresses that came back this week, since you last turned it on"""
    a = auto_cfg(); since = max([x for x in (_dt(a.get('since')), datetime.now(timezone.utc) - timedelta(days=days)) if x]); n = 0
    for l in C.worked():
        d = _dt((l.get('outreach') or {}).get('sent_at'))
        if l.get('status') == 'bounced' and d and d >= since: n += 1
    return n


def auto_pick(now=None):
    """the next approved email that may leave right now, or None. Emails whose lead changed are taken out of the line"""
    now = now or datetime.now(timezone.utc); S = C.load_settings(); a = auto_cfg(S); q = S.get('auto_queue') or []
    if not a.get('on') or not q: return None
    nx = _dt(a.get('next'))
    if nx and now < nx <= now + timedelta(hours=3): return None   # further away than that = the PC clock was changed
    if not auto_left(): return None
    idx = C._index()
    for x in q:
        l = idx.get(x['cid']) or {}
        if l.get('status') != 'drafted' or said_no(l): unschedule(x['cid']); continue   # sent by hand, answered, skipped or deleted
        if auto_awake(l, now): return x


def auto_state():
    S = C.load_settings(); a = auto_cfg(S); idx = C._index() if C.leads_ro() is not None else {}
    return {'on': bool(a.get('on')), 'max': int(a.get('max') or 20), 'limit': auto_limit(), 'left': auto_left(), 'paused': a.get('paused') or '', 'ramp': AUTO_RAMP,
            'items': [{'cid': x['cid'], 'at': x['at'], 'title': (idx.get(x['cid']) or {}).get('title') or ''} for x in auto_line()]}


def send_due(limit=2):
    """called every 30 s by the app: sends drafts whose time has come (only while the app is open)"""
    import sr_compose as X
    S = C.load_settings(); q = S.get('send_queue') or []; now = datetime.now(timezone.utc); sent, keep, errs, done, moved, tries, stopped, names = [], [], [], set(), [], {}, [], []
    hold = X.testing()
    for x in sorted(q, key=lambda x: x.get('tries') or 0):   # one that keeps failing goes to the back: two bad ones used to hold up every other timed email
        if _dt(x['at']) and _dt(x['at']) <= now:
            ld = next((l for l in C.leads_ro() if l.get('channel_id') == x['cid']), {}) or {}
            if hold and not ld.get('test_of'): keep.append(x); continue   # testing mode: real emails wait, untouched
            if ld.get('status') not in ('drafted', 'contacted', 'followup') or said_no(ld):
                done.add((x['cid'], x['draft_id'])); continue   # they answered, or you skipped / deleted / took them back since this was timed: drop it, the draft stays in Gmail
            if now - _dt(x['at']) > timedelta(minutes=90) and not awake_there(ld, now) and not x.get('moved'):   # SwipeReach was closed at 9 AM their time: not in the middle of their night, but once their next morning (after one move it goes out whenever the app is open)
                moved.append(dict(x, at=their_morning(ld).isoformat(), moved=True)); continue
            if len(sent) + len(errs) >= limit: keep.append(x); continue   # 30 at once in the same second looks like a mass mailing: 2 every 30 seconds
            if ld.get('status') in ('contacted', 'followup'):   # a timed follow-up: not to someone who answered in a new email
                try: el = X.elsewhere(ld)
                except Exception: el = None
                if el: X._EL.pop(x['cid'], None); done.add((x['cid'], x['draft_id'])); continue   # the Gmail check moves them to Replied
                try:   # their uploads, counted again on the day it goes out
                    ld = copy.deepcopy(ld)
                    if X.fresh_fu(ld, x['draft_id']): C.patch(x['cid'], outreach=ld['outreach'])
                except X.VideoDown: C.patch(x['cid'], outreach=ld['outreach']); done.add((x['cid'], x['draft_id'])); continue   # their video is gone: it stays in Drafts, unsent
                except Exception as e: log.info('follow-up not refreshed: %s', e)
            try:
                X.send_draft_id(x['draft_id']); sent.append(x['cid']); names.append(ld.get('title') or ''); done.add((x['cid'], x['draft_id']))
            except X.Held: keep.append(x)   # switched on in the last second
            except Exception as e:
                if 'notFound' in str(e) or '404' in str(e): done.add((x['cid'], x['draft_id']))   # you sent or deleted it yourself: the Gmail check says which
                else:
                    k = (x['cid'], x['draft_id']); bad = bool(re.search(r'(?i)HttpError 400|invalid to header|recipient address', str(e))); errs.append(str(e)[:200]); tries[k] = (x.get('tries') or 0) + 1
                    if bad and tries[k] >= 3: done.add(k); tries.pop(k); stopped.append({'cid': x['cid'], 'title': ld.get('title') or '', 'error': str(e)[:200]})   # Gmail refuses this one for good: stop and say so
                    else: keep.append(x)
        else: keep.append(x)
    if done:   # take out only what was handled here: a reply (unschedule) or a new timing made during the sends stays as it is now
        with _QLK: S = C.load_settings(); S['send_queue'] = [x for x in (S.get('send_queue') or []) if (x['cid'], x['draft_id']) not in done]; C.save_settings(S)
    if tries:
        with _QLK: S = C.load_settings(); S['send_queue'] = [dict(x, tries=tries[(x['cid'], x['draft_id'])]) if (x['cid'], x['draft_id']) in tries else x for x in (S.get('send_queue') or [])]; C.save_settings(S)
    if stopped:   # it is an ordinary draft again: Follow-ups says "send it"
        ids = {x['cid'] for x in stopped}
        C.mutate(lambda L: [l['outreach'].pop('fu_at', None) for l in L if l.get('channel_id') in ids and l.get('outreach')] and None, ids)
    if moved:
        with _QLK:
            S = C.load_settings(); mv = {(x['cid'], x['draft_id']): x for x in moved}; S['send_queue'] = [mv.get((x['cid'], x['draft_id']), x) for x in (S.get('send_queue') or [])]; C.save_settings(S)
        def f(L):   # the Follow-ups page shows the new time
            for l in L:
                for (c, _), x in mv.items():
                    if l.get('channel_id') == c and (l.get('outreach') or {}).get('fu_at'): l['outreach']['fu_at'] = x['at']
        C.mutate(f, [c for c, _ in mv])
    return {'sent': sent, 'names': names, 'errors': errs, 'moved': len(moved), 'stopped': stopped}


# =====================================================================================================
# 5, 14) WHAT WORKS: reply rates by niche / size / country / style / subject
# =====================================================================================================
def _size(s):
    s = int(s or 0)
    return '<10k' if s < 10000 else '10-50k' if s < 50000 else '50-150k' if s < 150000 else '150k+'


EARLY = ('new', 'drafted', 'contacted', 'followup')
def wrote_back(l):
    """they answered at some point. "No thanks" is an answer too: those counted as never replied. Put back to an earlier step = it was a wrong click"""
    s = l.get('status') or 'new'
    return s in REPLIED or s not in EARLY and bool(l.get('replied_at') or any(h.get('status') in REPLIED for h in l.get('history') or []))


def insights(min_n=3):
    sent = [l for l in C.worked() if not l.get('test_of') and (l.get('outreach') or {}).get('sent_at') and l.get('status') != 'bounced']   # an email that came back never got a chance: same as the Pipeline numbers
    def table(key):
        g = {}
        for l in sent:
            k = key(l) or '?'; a = g.setdefault(k, [0, 0]); a[0] += 1; a[1] += wrote_back(l)
        rows = [{'k': k, 'sent': a[0], 'replied': a[1], 'rate': round(100 * a[1] / a[0])} for k, a in g.items() if a[0] >= min_n]
        return sorted(rows, key=lambda r: (-r['rate'], -r['sent']))
    return {'sent': len(sent), 'replied': sum(1 for l in sent if wrote_back(l)),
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
    """their 15 newest uploads through YouTube's official API (2 units). It was the RSS feed plus a look at youtube.com for every video: automatic visits to the website, which YouTube's terms don't allow (27 Dec)"""
    L = C.ls(); pr = L.execute_with_rotation(lambda yt: yt.playlistItems().list(part='contentDetails', playlistId='UU' + cid[2:], maxResults=15).execute(), 1)
    ids = [i['contentDetails']['videoId'] for i in (pr or {}).get('items', []) if (i.get('contentDetails') or {}).get('videoId')]
    if not ids: return []
    vr = L.execute_with_rotation(lambda yt: yt.videos().list(part='snippet,statistics,contentDetails', id=','.join(ids)).execute(), 1); E = []
    for v in (vr or {}).get('items', []):
        sn = v.get('snippet') or {}; up = sn.get('liveBroadcastContent', 'none') in ('live', 'upcoming')
        _SHORT[v['id']] = not up and int(L.parse_duration((v.get('contentDetails') or {}).get('duration', 'PT0S')) or 0) <= 180   # Shorts are 3 minutes at most
        E.append({'desc': (sn.get('description') or '')[:1500], 'video_id': v['id'], 'title': sn.get('title', ''), 'published_raw': sn.get('publishedAt', ''),
                  'views': '0' if up else str((v.get('statistics') or {}).get('viewCount') or '1'), 'thumbnail': f"https://i.ytimg.com/vi/{v['id']}/mqdefault.jpg"})
    return sorted(E, key=lambda e: e['published_raw'], reverse=True)
def _is_short(vid):
    """3 minutes or less, from the same answer. None = not known"""
    return _SHORT.get(vid)
_FEED = {}   # channel -> (read at, feed): a follow-up asks twice in the same minute
def _feed(lead):
    cid = str(lead.get('test_of') or lead.get('channel_id') or '')
    if not re.match(r'UC[\w-]{20,}$', cid): return []
    if time.time() - _FEED.get(cid, (0,))[0] > 600: _FEED[cid] = (time.time(), _rss(cid))
    return _FEED[cid][1]
def upload_facts(lead):
    """their uploads right now, from the free feed (no Claude, no quota): {'ages': days since each long video, 'full': how many days back we can see, 'editor': credited}.
    {} = couldn't look, so nothing is claimed"""
    try:
        E = [e for e in _feed(lead) if str(e.get('views')) != '0' and _dt(e['published_raw'])]; now = datetime.now(timezone.utc)
        if not E: return {}
        lives = set((lead.get('research') or {}).get('lives') or []); ages = []
        age = lambda e: (now - _dt(e['published_raw'])).total_seconds() / 86400
        E.sort(key=age)
        for e in E:
            a = age(e)
            if a > 28: break
            s = _is_short(e['video_id'])
            if s is None: return {}
            if s or e['video_id'] in lives: continue
            ages.append(a)
        ed = False
        try: ed = bool(C.editor_credits([{'description': e.get('desc') or ''} for e in E], lead.get('title') or '')[0])
        except Exception: pass
        return {'ages': ages, 'full': 999 if len(E) < 15 else age(E[-1]), 'editor': ed}
    except Exception as e: log.info('uploads for the follow-up: %s', e); return {}
def video_up(lead, vid):
    """is the video of the first email still public? Their feed first, then YouTube's own API (1 unit). No answer = nothing says it changed"""
    try:
        if any(e['video_id'] == vid for e in _feed(lead)): return True
    except Exception: pass
    try: r = C.ls().execute_with_rotation(lambda yt: yt.videos().list(part='status', id=vid).execute(), 1)
    except Exception as e: log.info('is that video still up: %s', e); return True
    if not isinstance(r, dict) or 'items' not in r: return True
    return any((v.get('status') or {}).get('privacyStatus') != 'private' for v in r['items'])
def _newest_long(cid):
    E = _rss(cid); known = ((C._index().get(cid) or {}).get('latest_video') or {}).get('video_id')
    for e in E:   # their newest real video (Shorts skipped): that's what the compliment is about. All 15, not 4: someone who posts a Short a day hid their new long video, and the email called an older one "your newest one"
        if str(e.get('views')) == '0': continue   # a scheduled live / premiere that hasn't happened yet (Dec 18 log: 'This live event will begin in 36 hours', so no picture for the email)
        if e['video_id'] == known: return e   # nothing newer than what we have
        s = _is_short(e['video_id'])
        if s is None: raise RuntimeError('YouTube did not answer')   # don't guess: a Short must not become "your newest one"
        if not s: return e
    return None
def freshen(cids, workers=12):
    """check these channels' newest video; leads whose newest video changed get it as their 'latest video'"""
    from concurrent.futures import ThreadPoolExecutor
    todo = [c for c in cids if c and not str(c).startswith('m-') and time.time() - (_FRESH.get(c) or (0,))[0] > 6 * 3600]
    def one(c):
        try: _FRESH[c] = (time.time(), _newest_long(c))
        except Exception: _FRESH[c] = (time.time(), (_FRESH.get(c) or (0, None))[1])
    with ThreadPoolExecutor(workers) as ex: list(ex.map(one, todo))
    idx = C._index(); cur = lambda c: ((idx.get(c) or {}).get('latest_video') or {}).get('video_id')
    upd = {c: _FRESH[c][1] for c in cids if _FRESH.get(c) and _FRESH[c][1] and _FRESH[c][1]['video_id'] != cur(c)}   # nothing new = don't go through the whole list (this runs on every lead you open)
    if not upd: return 0
    def f(L):
        n = 0
        for l in L:
            e = upd.get(l.get('channel_id'))
            if not e: continue
            lv = l.get('latest_video') or {}
            if lv.get('video_id') == e['video_id']: continue
            old = _dt(lv.get('published_raw') or lv.get('published')); new = _dt(e['published_raw'])
            if old and new and new <= old and str(lv.get('views')) != '0': continue   # an upcoming live saved earlier is always replaced by a real video
            l['latest_video'] = {'video_id': e['video_id'], 'title': e['title'], 'url': 'https://www.youtube.com/watch?v=' + e['video_id'], 'thumbnail': e['thumbnail'],
                                 'published': e['published_raw'][:10], 'published_raw': e['published_raw'], 'views': e['views'], 'duration': ''}
            n += 1
        return n
    return C.mutate(f, upd)
def old_style(l):
    """a saved first email from before the current style (the current one always asks "Want me to send you a 20 second version")"""
    import sr_compose as X
    b = (l.get('draft') or {}).get('body') or ''
    return bool(b.strip()) and l.get('mode') != 'manual' and X.WINNER_ASK.lower() not in b.lower()
def newer_than_email(l):
    """their newest video when it came out AFTER this email was written about another one ('your newest one' would be wrong), else None"""
    import sr_compose as X
    W = X.winner_fields(l); lv = l.get('latest_video') or {}; new = lv.get('video_id')
    if not W or W.get('skip') or not new or not W.get('recent_id') or W['recent_id'] == new or W.get('mode') == 'point': return None   # the main email names the video by its topic, so it stays true
    if (l.get('note_w') or {}).get('mode') != 'note' and new in [v.get('id') for v in ((l.get('research') or {}).get('videos') or [])]: return None   # known when it was written: it picked another recent one on purpose
    if new in ((l.get('research') or {}).get('lives') or []): return None   # a live stream: the email is about their newest edited video
    return lv
def freshen_bg(cids):
    if _FRESH_RUN[0]: return
    _FRESH_RUN[0] = True
    def go():
        try: freshen(cids)
        finally: _FRESH_RUN[0] = False
    threading.Thread(target=go, daemon=True).start()

_ROLE_COLD = re.compile(r'^(info|support|sales|admin|office|help|enquiries|inquiries|mail|noreply|orders|billing|service|customerservice)\b')   # a company desk, rarely the creator
_ROLE_OK = re.compile(r'^(contact|hello|hi|team|business|partnerships?|collabs?|booking|management|media|press|marketing)\b')   # usually the creator's own business inbox
_TB = {}
def _today_pts(l):
    """how good this lead is to email, from its own numbers. -> (points, reasons) or None = never on today's list"""
    if l.get('status', 'new') != 'new' or not l.get('email') or (l.get('email_check') or {}).get('ok') is False or said_no(l): return None
    if l.get('tier') not in ('HIGH', 'MEDIUM') or l.get('niche') in C.SKIP_NICHES or l.get('niche') in ('affiliate marketing', 'cars', 'motorcycles', 'military'): return None   # kinds of channels you skip: never on the list for today
    r = ' '.join(l.get('reasons') or []); sig = [s[0] for s in (l.get('signals') or [])]
    pts = float(l.get('score') or 0); why = []
    mv = l.get('median_views') or 0   # real views first: "their editor left" put channels with 90 views a video at the top
    if (l.get('fit') or {}).get('k') == 'biz' and l.get('tier') == 'HIGH': pass   # a business pays from what it sells: few views don't push it down
    elif mv and not (l.get('draft') or {}).get('body'): pts -= 90 if mv < 1000 else 30 if mv < 2500 else 12 if mv < 5000 else 0
    if (l.get('draft') or {}).get('body'):   # finished work first, but only when it can really go out as it is
        if old_style(l): why.append('has an email in your earlier style: write a new one')
        elif newer_than_email(l): why.append('email written, but they posted a newer video since: write it again')
        else: pts += 45; why.append('email already written: read it and send')
    elif l.get('skip_reason'): pts -= 30
    if 'editor_left' in sig or 'not in the latest videos' in r: pts += 25; why.append('their editor seems to have left')
    if 'slowing' in sig or 'may be overwhelmed' in r: pts += 10; why.append('uploads slowing down')
    if (l.get('growth_x') or 0) >= 1.6: pts += 8; why.append(f"recent video at {l['growth_x']}x usual views" if l['growth_x'] <= 20 else 'recent video far above their usual views')
    if 'pays_editor' in sig or 'credits an editor' in r: pts += 6
    if ('pays_editor' in sig or 'credits an editor' in r) and 'their editor seems to have left' not in why: why.append('already pays an editor')
    if (l.get('fresh') or {}).get('why'): pts += 9; why.append('just started ' + l['fresh']['why'])
    if (l.get('email_check') or {}).get('ok') is True: pts += 3
    if is_agency(l.get('email')): pts -= 12; why.append('agency email (may not reach them)')
    u = (l.get('email') or '').split('@')[0].lower()
    if _ROLE_COLD.match(u): pts -= 8; why.append('shared inbox (info@ / support@): may not reach them')
    elif _ROLE_OK.match(u): pts -= 2
    return pts, why
def today(n=None, wait=False, biz=False):
    """biz = only business owners (the "Business owners" button on the Leads page)"""
    w = warmup(); goal = int(((C.load_settings().get('ui') or {}).get('goal')) or 30)
    if not w.get('on'): w = dict(w, sent_today=sent_today(True))   # 30 automatic follow-ups are not 30 new people
    n = n or (w['left'] if w.get('on') else max(0, goal - w['sent_today'])) or 0
    boost = niche_boost(); picks = []
    for l in C.mailable():
        c = l['channel_id']; v = C.ver(c); h = _TB.get(c)
        if h is None or h[0] != v: h = _TB[c] = (v, _today_pts(l))   # worked out again only when the lead changed
        if h[1] is None or biz and not ((l.get('fit') or {}).get('k') == 'biz' or C.is_owner(l)): continue
        own = (l.get('fit') or {}).get('k') == 'biz' or C.is_owner(l)
        if l.get('tier') != 'HIGH' and not (l.get('draft') or {}).get('body'): continue   # Ritch, Dec 26: he only wants to email the great ones
        why = h[1][1]; F = l.get('fit') or {}
        if F.get('why'): why = [x for x in F['why'][:2] if x not in why] + why
        picks.append((h[1][0] + (boost.get(l.get('niche')) or 0) + 100 * own, c, why))   # business owners first, creators after them
    # fresh uploads first: check the newest video of the best candidates (free RSS, 6 h cache) and rank by how new it is
    top = heapq.nlargest(max(60, 4 * max(0, n)), picks, key=lambda x: x[0])   # only the best few are needed, not all 25,000 in order
    if wait: freshen([p[1] for p in top])
    else: freshen_bg([p[1] for p in top])
    idx = C._index(); now = datetime.now(timezone.utc); out = []
    for pts, cid, why in top:
        l = idx.get(cid) or {}; b = boost.get(l.get('niche')) or 0; why = why + [f"{l.get('niche')} replies {'more' if b > 0 else 'less'} than average"] if abs(b) >= 3 else list(why)
        lv = l.get('latest_video') or {}; d = _dt(lv.get('published_raw') or lv.get('published'))
        if d:
            age = (now - d).total_seconds() / 86400
            if age <= 7 and 'uploads slowing down' in why: pts -= 10; why = [w for w in why if w != 'uploads slowing down']   # they just posted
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
    import sr_compose as X
    out = []
    for l in C.worked():
        o = l.get('outreach') or {}
        if not (l.get('status') == 'no_answer' or (l.get('status') in ('contacted', 'followup') and len(o.get('followups') or []) >= X.fu_max(l))): continue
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
    C.mutate(f, [cid])


# =====================================================================================================
# 20, 21) SAMPLES + TESTIMONIALS for the email
# =====================================================================================================
_URL = re.compile(r'(?i)^(?:https?://\S+|(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?)$')
_SMALL = {'and', 'or', 'the', 'of', 'for', 'a', 'an', 'in', 'to', 'my', 'with', 'videos', 'video', 'channel', 'channels', 'youtube'}


def read_line(key, ln):
    """one line of the Samples / Testimonials box -> [niche words, link or quote, who], or a text that says what is missing.
    Forgiving: a link alone works for every niche, and it doesn't matter which side of the | the link is on"""
    parts = [p.strip() for p in ln.split('|')]
    if key == 'samples':
        k = next((i for i, p in enumerate(parts) if _URL.match(p)), None)
        if k is None:
            m = re.search(r'https?://[^\s|]+', ln)   # "golf https://youtu.be/x", without the |
            if not m: return 'no link in this line, so it is not used'
            return [re.sub(r'[\s|,:-]+$', '', ln[:m.start()]).strip(), m.group(0).rstrip(',;')]
        url = parts[k] if re.match(r'(?i)https?://', parts[k]) else 'https://' + parts[k]
        return [' '.join(p for i, p in enumerate(parts) if i != k and p), url]
    if len(parts) == 1: parts = [''] + parts
    parts[1] = parts[1].strip('"\u201c\u201d ')
    return parts if parts[1] else 'nothing between the | signs, so it is not used'


def _lines(key):
    rows = [read_line(key, ln) for ln in (C.load_settings().get(key) or '').splitlines() if ln.strip()]
    return [r for r in rows if isinstance(r, list)]


def lists_check(samples, testimonials):
    """how each line was understood, shown under the boxes in Setup"""
    out = {}
    for key, text in (('samples', samples), ('testimonials', testimonials)):
        rows = [read_line(key, ln) for ln in (text or '').splitlines() if ln.strip()]
        out[key] = [{'ok': True, 'niche': r[0], 'text': r[1], 'who': r[2] if len(r) > 2 else ''} if isinstance(r, list) else {'ok': False, 'why': r} for r in rows]
    return out


def _match(rows, lead):
    """(row, does it really fit their niche). Their niche counts more than their name, and their name more than their About text"""
    T = [(w, str(lead.get(k) or '').lower()) for k, w in (('niche', 9), ('title', 3), ('about', 1))]
    best = None
    for r in rows:
        hit = 0
        for w in {w for w in re.split(r'[,\s/&]+', r[0].lower()) if w and w not in _SMALL}:
            rx = re.compile(r'(?<!\w)' + re.escape(w) + (r'' if len(w) >= 5 else r'(?:e?s|ing|ers?)?(?!\w)'))   # "art" is not in "started"
            hit += next((p for p, t in T if rx.search(t)), 0)
        if hit and (not best or hit > best[0]): best = (hit, r)
    if best: return best[1], True
    return next((r for r in rows if not r[0]), rows[0] if rows else None), False


def sample_for(lead):
    r, fits = _match(_lines('samples'), lead)
    return {'line': f"Here's a recent edit of mine{' in a similar style' if fits else ''}: {r[1]}", 'url': r[1], 'label': r[0] or 'any niche'} if r else None


def proof_for(lead):
    r, _ = _match(_lines('testimonials'), lead)
    if not r: return None
    who = f' ({r[2]})' if len(r) > 2 and r[2] else ''
    return {'line': f'One of the creators I edit for said: "{r[1]}"{who}'}


def testimonial_due():
    """clients you've worked with for 2+ weeks and haven't asked for a testimonial yet"""
    out = []
    for l in C.worked():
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
    for l in C.worked():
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
    for l in C.kept('editors', lambda l: any('credits an editor' in str(r) for r in l.get('reasons') or [])):
        for r in l.get('reasons') or []:
            if 'credits an editor' not in str(r): continue
            m = _ED_RX.search(str(r))
            if not m: continue
            names = [x for x in (C._ED_TAIL.sub('', x.strip(' .,:-')) for x in m.group(1).split(',')) if C.real_editor(x, l.get('title'))]
            names = [x for x in names if not any(y != x and y.lower().startswith(x.lower()) for y in names)]   # "Phill De" next to "Phill Deacon": the cut-off one goes
            for name in names:
                plain = name[0] != '@' and ' ' not in name and name.istitle()   # just "Ryan": two channels with a Ryan are two people
                e = ed.setdefault(name.lower() + (' ' + l['channel_id'] if plain else ''), {'name': name, 'channels': [], 'subs': 0})
                if any(c['cid'] == l['channel_id'] for c in e['channels']): continue
                e['channels'].append({'cid': l['channel_id'], 'title': l.get('title') or '', 'subs': int(l.get('subs') or 0), 'video': (l.get('latest_video') or {}).get('title') or ''})
                e['subs'] += int(l.get('subs') or 0)
    done = C.load_settings().get('editor_contacted') or {}
    out = []
    for k, e in ed.items():
        h = e['name'] if e['name'].startswith('@') else ''
        e['url'] = ('https://www.youtube.com/' + h) if h else ('https://www.google.com/search?q=' + urllib.parse.quote(f'"{e["name"]}" video editor'))
        e['contacted'] = done.get(e['name'].lower(), '')
        top = max(e['channels'], key=lambda c: c['subs'])
        first = '' if h else e['name'].split()[0]
        vid = re.split(r'\s[|\-–—:]\s|\(|\[', top['video'] or '')[0].strip()
        e['message'] = (f"Hey{' ' + first if first else ''}, saw you edit for {top['title']}" + (f', "{vid}" was so good' if vid and len(vid) <= 60 else '') + ". "
                        "I'm a long-form editor too. If you ever get swamped, I'm happy to take the boring parts off your plate (syncing, pulling clips, a first assembly) "
                        "so you can focus on the fun stuff. Happy to do a small one free so you can see how I work.")
        out.append(e)
    easy = lambda e: 0 if e['name'][0] == '@' else 1 if ' ' in e['name'] else 2   # one click to their channel first, a bare first name (hard to find) last
    out.sort(key=lambda e: (bool(e['contacted']), easy(e), -len(e['channels']), -e['subs']))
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
    now = datetime.now(timezone.utc); since = now - timedelta(days=days); L = C.worked()
    ins = lambda s: (_dt(s) or datetime(1970, 1, 1, tzinfo=timezone.utc)) >= since
    prev = lambda s: since - timedelta(days=days) <= (_dt(s) or datetime(1970, 1, 1, tzinfo=timezone.utc)) < since
    hit = lambda l, sts, f: any(h.get('status') in sts and f(h.get('t')) for h in (l.get('history') or []))
    sent = sum(1 for l in L if ins((l.get('outreach') or {}).get('sent_at')))
    fus = sum(1 for l in L for t in ((l.get('outreach') or {}).get('followups') or []) if ins(t))
    def first(l):   # when they first wrote back. Sending your price or booking a call a week later isn't a second reply. replied_at: replies found in Gmail (not always in the history)
        t = [d for d in map(_dt, [l.get('replied_at')] + [h.get('t') for h in l.get('history') or [] if h.get('status') in REPLIED]) if d]
        return min(t).isoformat() if t else None
    got = lambda l, f: wrote_back(l) and f(first(l))
    rep = [l for l in L if got(l, ins)]
    cut = since.astimezone(timezone.utc).isoformat()[:19]; added = look = waking = 0
    for l in C.kept('week', lambda l, day=cut[:10]: str(l.get('added') or '')[:10] >= day or bool(l.get('fresh')), key=cut[:10], order=False):   # new this week, or something new going on. Dates compared as text: much faster
        if str(l.get('added') or '')[:19] >= cut:
            added += 1; look += str(l.get('query') or '').startswith(('lookalike', 'similar to'))
        f_ = l.get('fresh')
        if f_ and ins(f_.get('t')): waking += 1
    niches = {}
    for l in rep: niches[l.get('niche') or '?'] = niches.get(l.get('niche') or '?', 0) + 1
    try: top = [x['q'] for x in B.summary()['top'][:3]]
    except Exception: top = []
    # scoreboard: this week vs last week, closes, and which email style gets replies (all time: a style needs volume to judge)
    sent_p = sum(1 for l in L if prev((l.get('outreach') or {}).get('sent_at')))
    rep_p = sum(1 for l in L if got(l, prev))
    closes = [l.get('title') for l in L if l.get('status') in ('client', 'won') and hit(l, ('client', 'won'), ins)]
    pitched = sum(1 for l in L if l.get('status') in ('pitched', 'client', 'won', 'denied', 'no_answer') and hit(l, ('pitched',), ins))
    st = {}
    for l in L:
        o = l.get('outreach') or {}
        if not o.get('sent_at') or not o.get('style') or l.get('status') == 'bounced': continue
        a = st.setdefault(o['style'], [0, 0, 0]); a[0] += 1; a[1] += wrote_back(l); a[2] += l.get('status') in ('client', 'won')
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
            'lookalikes': look,
            'waking': waking}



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
    if upd: C.mutate(fn, upd)
    return {'checked': len(stats), 'flagged': flagged}
