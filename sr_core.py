"""SwipeReach Studio - lead finding engine.
Finds YouTube channels that (1) likely need an editor and (2) can likely pay, in three modes:
  business  - people who run a business and teach/sell on YouTube (golf, gardening, guitar lessons...)
  creators  - long-form creators (documentary, educational, vlogs, gaming, commentary, storytelling)
  growing   - channels whose recent videos are clearly beating their usual views (the algorithm is pushing them)
Reuses LeadScraper's proven YouTube code (API keys, quota rotation, caching, email extraction)."""
import functools
import zlib, os, time, sys, re, json, copy, gc, threading, shutil, statistics, importlib.util
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.path.expanduser('~'), '.swipereach')
os.makedirs(DATA, exist_ok=True)
LEADS_FILE = os.path.join(DATA, 'leads.json')
SETTINGS_FILE = os.path.join(DATA, 'settings.json')

# ---------- LeadScraper (YouTube client, keys, quota, cache) ----------
_LS = None
def ls():
    global _LS
    if _LS is None:
        cands = [os.environ.get('SR_LEADSCRAPER') or '', os.path.join(HERE, 'LeadScraper', 'LeadScraper.py'), os.path.join(os.path.dirname(HERE), 'LeadScraper', 'LeadScraper.py'),
                 os.path.join(os.path.dirname(os.path.abspath(sys.argv[0] or '.')), 'LeadScraper', 'LeadScraper.py'), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0] or '.'))), 'LeadScraper', 'LeadScraper.py')]
        p = next((c for c in cands if c and os.path.exists(c)), cands[2])   # works from the source folder, the installed .exe and a downloaded update
        if 'LeadScraper' in sys.modules and hasattr(sys.modules['LeadScraper'], '_key_has_headroom'):
            _LS = sys.modules['LeadScraper']
        else:
            spec = importlib.util.spec_from_file_location('LeadScraper', p); m = importlib.util.module_from_spec(spec)
            sys.modules['LeadScraper'] = m
            try: spec.loader.exec_module(m)
            except BaseException as e: sys.modules.pop('LeadScraper', None); raise RuntimeError('YouTube engine failed to load (build 4): ' + repr(e)[:300])   # show the real cause, never a half-loaded module
            if not hasattr(m, '_key_has_headroom'):   # loaded but incomplete: say exactly what was loaded
                sys.modules.pop('LeadScraper', None)
                raise RuntimeError('YouTube engine incomplete (build 4): ' + str(getattr(m, '__file__', p)) + ', ' + str(len(dir(m))) + ' names')
            _LS = m
        for n in ('_EDITOR_CREDIT_RE', '_EDITOR_FALSE'):
            if isinstance(getattr(_LS, n, None), re.Pattern): setattr(_LS, n, Quick(getattr(_LS, n)))
        try: _LS.load_settings()
        except Exception: pass
        try:   # old app throttles to 5 calls/sec; a 1M-quota key handles far more. Only this app's process, old app untouched.
            _LS.SETTINGS['api_max_qps'] = int(load_settings().get('api_qps_safe', 60))   # fast, but under Google's per-minute limit
            _LS._rate_limiter = None
        except Exception: pass
    _fix_reset_clock(_LS)
    _LS._on_rate_limit = _on_rate_limit
    _only_primary(_LS)
    _quota_rollover(_LS)
    return _LS


def _only_primary(L):
    """Use only the Primary (1M quota) key; the small backup keys are never touched (settings 'only_primary_key': false to undo)."""
    if not load_settings().get('only_primary_key', True): return
    if not getattr(L, '_sr_orig_headroom', None): L._sr_orig_headroom = L._key_has_headroom
    orig = L._sr_orig_headroom
    L._key_has_headroom = lambda idx, is_search_call: idx == 0 and orig(idx, is_search_call)
    L.SETTINGS['active_key_index'] = 0


def _fix_reset_clock(L):
    """The old engine works out 'minutes until midnight Pacific' with today's clock offset, so on a day before the US changes
    its clocks it is an hour out (said 3 PM, real reset 4 PM). Use the offset that applies at midnight itself."""
    if getattr(L, '_sr_reset_fixed', False): return
    try:
        def left():
            now = datetime.now(timezone.utc)
            pn = now + L._pacific_offset_for_utc(now)
            mid = (pn + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            utc = mid - L._pacific_offset_for_utc(mid + timedelta(hours=8))
            utc = mid - L._pacific_offset_for_utc(utc)
            return max(0, int((utc - now).total_seconds() / 60))
        L._quota_reset_minutes_left = left; L._sr_reset_fixed = True
    except Exception: pass

def _quota_rollover(L):
    """YouTube resets everyone's quota at midnight Pacific (3-4 pm in Manila). The old engine only reads the day's count when it
    starts, so an app left open past midnight kept yesterday's numbers (and even saved them as today's on close). Reset in place."""
    try:
        day = L._quota_today()
        if getattr(L, '_sr_day', None) is None:
            L._sr_day = day; return
        if day != L._sr_day:
            L._sr_day = day
            with L.quota_file_lock if hasattr(L, 'quota_file_lock') else threading.Lock():
                L.API_QUOTA_USED = 0
                for arr in (L.key_quota_used, L.search_calls_used):
                    for i in range(len(arr)): arr[i] = 0
            try: L._quota_last_save_value = 0
            except Exception: pass
            L.save_daily_quota(0, L.key_quota_used, L.search_calls_used, force=True)
    except Exception: pass

# ---------- niches ----------
from sr_niches import NICHES   # 85 niches / 540+ searches incl. all old SwipeReach keyword lists
VARIANTS = ['{n} tips', '{n} for beginners', '{n} mistakes to avoid', '{n} instructor explains']
_PROBE_T = [0.0]
_SPACE_LK = threading.Lock(); _SPACE_T = [0.0]; SEARCH_GAP = float(os.environ.get('SR_SEARCH_GAP', 0.25))
_GAP = [SEARCH_GAP]   # adaptive: starts fast, slows down the moment Google says 'too fast', speeds back up slowly
def _on_rate_limit():
    _GAP[0] = min(3.0, max(0.5, _GAP[0] * 2))
def _search_ok():
    _GAP[0] = max(SEARCH_GAP, _GAP[0] * 0.97)
def probe_keys(force=False):
    """keys the app has marked as used up: ask YouTube whether they work again (1 quota unit each).
    Google's real reset time doesn't always match the clock (e.g. the day the US changes its clocks), and without this
    a key marked 'used up' stays unused for the rest of the day even after YouTube has reset it."""
    L = ls()
    if not force and time.time() - _PROBE_T[0] < 900: return 0
    _PROBE_T[0] = time.time(); n = 0
    for i in range(len(L.API_KEYS)):
        try:
            if i and load_settings().get('only_primary_key', True): continue
            if L.key_quota_used[i] < L.get_key_quota(i) and L.search_calls_used[i] < L.get_search_cap(i): continue
            yt = L.get_youtube_service(i)
            if L.search_calls_used[i] >= L.get_search_cap(i):   # Google has a separate daily SEARCH limit: test it with a real search (100 units)
                yt.search().list(part='id', q='news', type='channel', maxResults=1).execute()
            else: yt.i18nRegions().list(part='snippet', hl='en_US').execute()
        except Exception: continue
        L.key_quota_used[i] = 1; L.search_calls_used[i] = 0; n += 1
    if n:
        try:
            L.API_QUOTA_USED = sum(L.key_quota_used); L._quota_last_save_value = 0
            L.save_daily_quota(L.API_QUOTA_USED, L.key_quota_used, L.search_calls_used, force=True)
        except Exception: pass
    return n

def _flat(m):
    out = {}
    for g, ns in NICHES[m].items():
        for n, q in ns.items():
            q = list(q)
            # teaching niches: add proven "how-to" phrasings coaches title their videos with (more owners per niche)
            if m == 'business' and '&' not in n and not g.startswith(('Online coaches', 'Small business', 'Experts who teach', 'Money &')) and len(n.split()) <= 2:
                have = {x.lower() for x in q}
                q += [v.format(n=n) for v in VARIANTS if v.format(n=n).lower() not in have]
            out[n] = q
    return out
BUSINESS_NICHES = _flat('business'); CREATOR_NICHES = _flat('creators')
ALL_NICHES = dict(CREATOR_NICHES, **BUSINESS_NICHES)

# Ritch's real work: strategy gaming, educational, talking head, documentary, vlogs -> which proof fits each niche
PROOF_RULES = [('strategy gaming', r'strategy|total war|grand strategy|civilization'), ('gaming', r'gaming|game'),
               ('documentary', r'documentary|essay|history|crime|mystery|mythology|military|film|tv analysis|geopolitics|story'),
               ('vlogs', r'vlog|irl|travel|lifestyle|van|family|outdoor|adventure|food & cooking shows'),
               ('talking head', r'talking head|commentary|opinion|storytime|podcast|career|advice|self improvement'),
               ('educational', r'educat|explained|learning|science|psychology|philosophy|cars|sports analysis|books|business explained|geography|coding|tech')]
def proof_for(niche, mode):
    n = (niche or '').lower()
    for label, rx in PROOF_RULES:
        if re.search(rx, n): return 'strategy gaming' if label == 'gaming' else label
    return 'talking head + educational' if mode != 'creators' else ''

@functools.lru_cache(maxsize=64)
def _lo(t):
    x = t.lower()
    return x if t.isascii() else x.replace('\u0131', 'i').replace('\u017f', 's').replace('\u0307', '')   # the only odd letters a case-insensitive search counts as i / s
def _needs(rx):
    """what every text this pattern can match has in it, read from the pattern itself: a list of word groups, at least one word of each group. [] = can't be said"""
    try:
        import re._parser as P, re._constants as K
    except ImportError: import sre_parse as P, sre_constants as K   # Python 3.10 and older
    MAX = 16
    def exact(seq):
        """all the texts this piece can be, when it's only plain letters (a few choices are fine)"""
        run = {''}
        for op, av in seq:
            if op is K.LITERAL and av < 128: add = {chr(av).lower()}
            elif op is K.IN and all(o is K.LITERAL and a < 128 for o, a in av): add = {chr(a).lower() for _, a in av}
            elif op is K.SUBPATTERN: add = exact(av[3])
            elif op is K.BRANCH:
                bs = [exact(b) for b in av[1]]; add = set().union(*bs) if all(bs) else None
            elif op is K.MAX_REPEAT and av[0] == 0 and av[1] == 1: add = exact(av[2]); add = add and add | {''}
            elif op in (K.AT, K.ASSERT, K.ASSERT_NOT): continue   # takes no room: the letters on both sides still touch
            else: return None
            if not add or len(add) * len(run) > MAX: return None
            run = {x + y for x in run for y in add}
        return run
    good = lambda c: bool(c) and len(c) <= 120 and all(len(x) > 1 or x and not x.isalnum() and x not in ' .' for x in c)
    rate = lambda c: (min(min(map(len, c)), 6), -len(c))
    def need(seq):
        cs, run = [], {''}
        for it in seq:
            add = exact([it])
            if add and len(add) * len(run) <= MAX: run = {x + y for x in run for y in add}; continue
            cs.append(run); run = {''}; op, av = it
            if op is K.SUBPATTERN: cs += need(av[3])
            elif op in (K.MAX_REPEAT, K.MIN_REPEAT, getattr(K, 'POSSESSIVE_REPEAT', None)) and av[0] >= 1: cs += need(av[2])
            elif op is K.BRANCH:
                bs = [max(need(b), key=rate, default=None) for b in av[1]]; cs.append(set().union(*bs) if all(bs) else None)
            elif add: run = add
        cs.append(run)
        return [c for c in cs if good(c)]
    try: ns = need(P.parse(rx.pattern, rx.flags))
    except Exception: return []
    return sorted((tuple(sorted(x for x in w if not any(y != x and y in x for y in w))) for w in ns), key=len)[:4]
class Quick:
    """a pattern that first looks whether any word it needs is in the text at all: same answers, and most texts have none of them.
    A search reads 15 descriptions per channel with hundreds of patterns: it kept Python (and so the window) busy all the time"""
    __slots__ = ('rx', 'need', 'pattern', 'flags')
    def __init__(self, rx): self.rx = rx; self.need = _needs(rx); self.pattern = rx.pattern; self.flags = rx.flags
    def may(self, t):
        if self.need: t = _lo(t)
        for ws in self.need:
            for w in ws:
                if w in t: break
            else: return False
        return True
    def search(self, t, *a): return self.rx.search(t, *a) if self.may(t) else None
    def finditer(self, t, *a): return self.rx.finditer(t, *a) if self.may(t) else iter(())
    def findall(self, t, *a): return self.rx.findall(t, *a) if self.may(t) else []
    def sub(self, by, t, *a): return self.rx.sub(by, t, *a) if self.may(t) else t
    def match(self, t, *a): return self.rx.match(t, *a)
    def fullmatch(self, t, *a): return self.rx.fullmatch(t, *a)
    def split(self, t, *a): return self.rx.split(t, *a)
_OSF = {}
def _fast_list(name):
    """the old detectors, made ~3x faster with the same answers: the text is lowercased once (instead of case-insensitive
    matching 175 times), and a pattern that starts with a plain word is skipped unless that word is in the text at all"""
    if name in _OSF: return _OSF[name]
    def low(p):
        out, i = [], 0
        while i < len(p):
            if p[i] == '\\' and i + 1 < len(p): out.append(p[i:i + 2]); i += 2; continue
            out.append(p[i].lower()); i += 1
        return ''.join(out)
    def alt(p):
        d, i = 0, 0
        while i < len(p):
            c = p[i]
            if c == '\\': i += 2; continue
            if c == '[':
                j = p.find(']', i + 2); i = j + 1 if j > 0 else len(p); continue
            if c == '(': d += 1
            elif c == ')': d -= 1
            elif c == '|' and d == 0: return True
            i += 1
        return False
    def lit(p):
        if alt(p): return ''
        q = p
        while q.startswith('\\b') or q.startswith('^'): q = q[2:] if q.startswith('\\b') else q[1:]
        m = re.match(r"[a-z0-9 '@/:-]+", q)
        if not m: return ''
        w = m.group(0)
        if q[len(w):len(w) + 1] in ('?', '*', '{'): w = w[:-1]
        return w if len(w) >= 3 else ''
    out = []
    for x in getattr(_LS, name, []) or []:
        rx, lab = (x if isinstance(x, tuple) else (x, None))
        try: lp = low(rx.pattern); w = lit(lp); q = re.compile(lp, rx.flags & ~re.IGNORECASE); out.append((Quick(q), w, lab))
        except Exception: out.append((rx, '', lab))   # keep the original if it can't be converted
    _OSF[name] = out
    return out

def old_signals(text):
    """old SwipeReach's money/seller detectors (Patreon, Kajabi, 'book a call', 'I help', '6-figure'...)."""
    L = _LS; hits = []
    if not L or not text: return 0, hits
    try:
        lo = text.lower()
        m = lambda name: [lab for rx, w, lab in _fast_list(name) if (not w or w in lo) and rx.search(lo if not (rx.flags & re.IGNORECASE) else text)]
        for lab in m('MONETIZATION_PATTERNS'):
            if lab not in hits: hits.append(lab)
        seller = len(m('SELLER_INTENT_PHRASES'))
        strong = m('INCOME_SIGNALS_STRONG'); mod = m('INCOME_SIGNALS_MODERATE')
        pts = min(12, 3 * len([h for h in hits if h not in ('Linktree', 'Beacons')])) + min(8, 4 * seller) + min(10, 5 * len(strong)) + min(6, 2 * len(mod))
        if seller: hits.append('seller language')
        hits += strong[:1] + mod[:1]
        return pts, hits
    except Exception: return 0, hits

# the old block lists that clash with what SwipeReach searches for (prepper/homesteading, outdoors, van life, study, language learning)
# or that AVOID_TOPICS already judges properly (politics, religion)
_BLOCK_OFF = {8, 9, 10, 17, 20, 21, 22}
_BLOCK_HARD = {0, 1, 2, 3, 7, 12, 13, 14, 19, 23}   # get-rich, manosphere, crypto, manifestation, conspiracy, MLM, AI art, betting, recaps, reactions
_BLOCK_NOT = {'stock picks', 'market watch', 'market forecast', 'watchlist', 'on chain', 'over under', 'over-under', 'quantum leap', 'quantum jump', 'cabal'}   # investing is welcome (Dec 26); ordinary words: a chainsaw, a woodworking joint, a TV show, a game faction
_COIN_TIP = re.compile(r"(?i)[^\n.!?]*\b(?:donat\w*|tips?|tip jar|support (?:me|us|the channel|my work)|address|wallet|bc1\w+|0x[0-9a-f]{8,})\b[^\n.!?]*")
_COIN = re.compile(r"(?i)bitcoin|\bbtc\b|ethereum|\beth\b|crypto|dogecoin|solana")
def _hit(rx, t):
    """a block word as a word of its own: "ai art" is not in "Thai artist", "ecom" not in "telecom" """
    for m in rx.finditer(t):
        a, b = m.span(); w = m.group(0).strip()
        if a == b or w in _BLOCK_NOT: continue
        if a and t[a].isalnum() and t[a - 1].isalnum(): continue
        if t[b - 1].isalnum() and (re.match(r"[^\W_]*", t[b:]).group(0) not in ('', 's', 'es', 'er', 'ers', 'ing', 'ist', 'ists', 'work', 'works')): continue
        return True
    return False
def blocked_topic(title, about, keywords, titles):
    """is the CHANNEL about it? One ordinary word in one video title ("tapping", "first class", "meal prepping") used to throw a good channel away"""
    about = _COIN_TIP.sub(lambda m: ' ' if _COIN.search(m.group(0)) else m.group(0), about or '')   # "donate Bitcoin: bc1..." is a tip jar, not a crypto channel
    name = (title or '').lower(); own = name + ' ' + (about or '').lower() + ' ' + (keywords or '').lower(); ts = [(t or '').lower() for t in titles]; money = money_channel(title, about, titles)
    for i, (rx, w, _) in enumerate(_fast_list('_EXCLUDE_KW_RES')):
        if i in _BLOCK_OFF: continue
        hard = i in _BLOCK_HARD and not (i == 2 and money)   # an investor who mentions bitcoin twice is not a crypto channel
        if _hit(rx, own if hard else name): return True
        if sum(1 for t in ts if _hit(rx, t)) >= (2 if hard else max(3, len(ts) * 0.35)): return True
    return False

# technical / finance / legal people Ritch doesn't want to edit for
TECH_RE = re.compile(r"(?i)\b(real ?estate(?! (?:photo|video|shoot|drone))|realtor|mortgage|accountant|accounting|bookkeep\w*|cpa|tax(es)? (tips|advice|strateg\w+)|lawyer|attorney|law firm|legal advice|insurance (agent|broker)|day trad\w+|forex|crypto\w*|options trading)\b")
# money coaches, business coaches and investors: a passing word about a house, a tax or a coin doesn't make them an estate agent or a crypto channel
MONEY_RX = re.compile(r"(?i)\b(business (?:coach\w*|owners?|advice|strateg\w+|growth)|entrepreneur\w*|startups?|founders?|grow your business|scale your (?:business|agency)|agency owners?|"
                      r"(?:financial|money|budget|wealth|debt) coach\w*|financial (?:freedom|independence|literacy|advis[eo]rs?|planner|planning)|personal finance|money mindset|(?:build\w*|grow\w*) (?:your )?wealth|"
                      r"invest(?:ing|ors?|ments?)|stock market|stocks|dividends?|etfs?|index funds?|portfolio|wall street|s&p ?500|nasdaq|earnings (?:report|call))\b")
_TECH_HARD = re.compile(r"(?i)\b(day trad\w+|forex|options trading|lawyer|attorney|law firm|legal advice)\b")
_TECH_VID = re.compile(TECH_RE.pattern[:-3] + r"|rental propert\w+|landlords?|airbnb|house flip\w*|flipping houses|bitcoin|btc|ethereum|altcoins?)\b")
def money_channel(title, about, titles):
    ts = [t for t in titles if t]; return bool(MONEY_RX.search((title or '') + ' . ' + (about or '')[:600])) or sum(1 for t in ts if MONEY_RX.search(t)) >= max(3, len(ts) * 0.35)
def tech_topic(title, about, titles):
    """real estate, law, accounting, crypto, day trading: channels Ritch doesn't edit for"""
    title, about = title or '', about or ''
    ts = [t for t in titles if t]
    if not money_channel(title, about, ts): return bool(TECH_RE.search(title + ' ' + about[:600]))
    if TECH_RE.search(title) or _TECH_HARD.search(about[:600]): return True
    return len({m.group(0).lower() for m in TECH_RE.finditer(about[:600])}) >= 2 or sum(1 for t in ts if _TECH_VID.search(t)) >= max(3, len(ts) * 0.35)

NOT_NAMES = set("""canadian american australian british english scottish irish welsh german french italian spanish mexican swedish norwegian danish dutch polish russian ukrainian indian
filipino filipina korean japanese chinese vietnamese thai asian african european latina latino jewish muslim catholic texan californian brazilian portuguese greek turkish swiss austrian belgian finnish
monday tuesday wednesday thursday friday saturday sunday january february march july august september october november december today tomorrow america canada australia england scotland ireland texas florida california london
not also very really currently excited always based from now back going trying in on at with for and but or passionate obsessed proud happy sure sorry glad grateful self certified licensed full part half one two three
youtube youtuber creator artist musician teacher photographer farmer woodworker carpenter engineer nurse doctor writer author designer maker baker gardener traveler traveller mom mum dad mother father grandma wife husband
where what why how when who all it that there their they we you episode season series video videos time everything everyone nobody someone something nothing""".split())
# "I'm Autistic and I paint", "I am Blind", "I'm Building a cabin": what someone is or does, not their name ("Hey Blind,")
_NN = set("""autistic adhd dyslexic blind deaf disabled diabetic vegan vegetarian pescatarian carnivore keto sober gay lesbian bisexual queer trans nonbinary single married divorced widowed pregnant adopted homeless broke poor rich
retired unemployed disabled injured sick ill healthy fit fat skinny tall short old young older younger born raised blessed humbled honored honoured excited thrilled delighted determined dedicated driven curious creative introverted extroverted shy
christian_ catholic protestant buddhist hindu atheist agnostic pagan wiccan mormon amish israeli irish iranian iraqi egyptian moroccan nigerian kenyan ghanaian jamaican cuban colombian peruvian chilean argentinian venezuelan puerto pakistani bangladeshi
indonesian malaysian singaporean taiwanese cambodian nepali hawaiian alaskan european croatian serbian romanian hungarian czech slovak bulgarian lithuanian latvian estonian ukrainian icelandic
pastor captain professor prof father brother sister reverend rev minister rabbi sergeant sgt lieutenant lt colonel major general officer detective president king queen prince princess sir lady lord uncle aunt auntie papa nana granny master sensei judge senator mayor nurse
veteran marine army navy ranger pilot trucker mechanic electrician plumber welder builder contractor architect lawyer attorney accountant therapist psychologist psychiatrist dentist surgeon physician pharmacist vet veterinarian scientist biologist chemist physicist historian
student graduate dropout intern manager director producer filmmaker editor videographer animator illustrator painter potter sculptor knitter quilter crocheter sewist woodturner blacksmith leatherworker mason gamer streamer blogger vlogger podcaster comedian actor actress model dancer singer songwriter
drummer bassist guitarist pianist violinist producer dj rapper cyclist runner climber hiker surfer skater skier snowboarder boxer wrestler golfer bowler angler hunter_ fisherman sailor diver swimmer gymnast athlete bodybuilder powerlifter
homesteader prepper beekeeper rancher cowboy cowgirl chef cook pastry barista bartender butcher florist landscaper arborist collector reader bookworm nerd geek dad mama parent grandpa grandparent stepmom stepdad foster human man woman girl boy guy person nobody
type level part full new brand almost nearly about over under more less most least only even ever never still yet again soon here there then once twice totally absolutely definitely literally basically actually honestly simply truly deeply super pretty quite rather too as like
better best worse worst good great awesome amazing okay ok fine alright ready done finished tired bored lost stuck free busy available open close right wrong serious kidding joking afraid scared worried nervous confident lucky unlucky real""".replace('_', 'x9').split())
def not_a_name(w):
    w = (w or '').lower()
    return w in NOT_NAMES or w in _NN or (w.endswith('ing') and w not in ('ming', 'ling', 'ping', 'ting', 'sterling', 'irving', 'king', 'bing', 'qing', 'ying', 'jing', 'xing', 'ding', 'sing', 'ning')) or bool(re.search(r'(ist|ful|less|ous|able|tion|ment|ness|ology)$', w) and len(w) > 5)
# Real first names (US census plus common names worldwide). Checked on Ritch's own leads: 1 in 2 "names" taken from a channel name was a word: "Hey Off," "Hey Big," "Hey Reclaimed,"
_FIRST = set("""aarohi aaron abbey abbie abby abdul abe abel abhishek abi abigail abraham abram ada adaeze adah adalberto adaline adam adan addie adela adelaida adelaide adele adelia adelina adeline adell adella adelle adena adina aditya adolfo adolph adria adrian adriana adriane adrianna adrianne adrien adriene adrienne afton agatha agnes agnus agripina agueda agustin agustina ahmad ahmed ahmet ai aida aidan
aide aiden aiko aileen ailene aimee ainsley aisha aisling aja ajay aki akiko akilah akira al alaina alaine alan alana alane alanna alayna alba albert alberta albertha albertina albertine alberto albina alda alden aldo alease alec alecia aleen aleida aleisha alejandra alejandrina alejandro aleks alena alene alesha aleshia alesia alessandra alessandro alessia aleta aletha alethea alethia alex alexa
alexander alexandra alexandria alexia alexis alfonso alfonzo alfred alfreda alfredia alfredo ali alia alica alice alicia alida alina aline alisa alise alisha alishia alisia alison alissa alita alix aliza alla allan alleen allegra allen allena allene allie alline allison allyn allyson alma almeda almeta alona alonso alonzo alpha alphonse alphonso alta altagracia altha althea alton alva alvaro
alvera alverta alvin alvina aly alyce alycia alysa alyse alysha alysia alyson alyssa ama amada amado amal amalia aman amanda amber amberly ambrose amee amelia amelie america ami amie amiee amina amir amira amit ammie amos amparo amy an ana anabel analisa anamaria ananya anastacia anastasia andera anders anderson andi andra andre andrea andreas andree andres andrew andria andy anette angad angel
angela angele angelena angeles angelia angelic angelica angelika angelina angeline angelique angelita angella angelo angelyn angie angila angla angle anglea angus anh ania anibal anika anil animesh anisa anisha anissa anita anitra anja anjali anjanette anjelica ankit ankita ann anna annabel annabell annabelle annalee annalisa annalise annamae annamaria annamarie anne anneliese annelle annemarie
annett annetta annette annice annie annika annis annita annmarie anthony antione antionette antoine antoinette anton antone antonetta antonette antonia antonietta antonina antonio antony antwan anya aoife apolonia april apryl ara araceli aracelis aracely arcelia archie ardath ardelia ardell ardella ardelle arden ardis ardith aretha argelia argentina aria ariana ariane arianna arianne arica arie
ariel arielle arjun arla arlean arleen arlen arlena arlene arletha arletta arlette arlie arlinda arline arlo arlyne armand armanda armandina armando armida arminda arnetta arnette arnita arnold arnoldo arnulfo aron arron art arthur artie arturo arun arvilla asa ash asha ashanti ashely ashish ashlea ashlee ashleigh ashley ashli ashlie ashly ashlyn ashton asia asley assunta astrid asuncion athena
aubrey audie audra audrea audrey audria audrie audry august augusta augustina augustine augustus aundrea aura aurea aurelia aurelio aurora aurore austin autumn ava avelina avery avis avril awilda ayako ayana ayanna ayden ayesha ayse azalee azucena azzie babara babette bahar bailey bambi bao barabara barb barbar barbara barbera barbie barbra bari barney barrett barrie barry bart barton basil
basilia bea beata beatrice beatris beatriz beau beaulah bebe becca beckett becki beckie becky bee belen belia belinda belkis bell bella belle belva ben benedict benita benito benjamin bennett bennie benny benoit benton berenice berna bernadette bernadine bernard bernarda bernardina bernardine bernardo berneice bernetta bernice bernie berniece bernita berry bert berta bertha bertie bertram bertrand
beryl bess bessie beth bethanie bethann bethany bethel beto betsey betsy bette bettie bettina betty bettyann bettye beula beulah bev beverlee beverley beverly bianca bibi bilal bill billi billie billy billye birdie birgit bjorn blaine blair blake blanca blanch blanche blondell blossom blythe bo bob bobbi bobbie bobby bobbye bobette bok bong bonita bonnie bonny booker boris boyce boyd brad braden
bradford bradley bradly brady brain branda brande brandee branden brandi brandie brandon brandy brant breana breann breanna breanne bree brenda brendan brendon brenna brent brenton bret brett bri bria brian briana brianna brianne brice bridget bridgett bridgette brigette brigid brigida brigitte brinda britany britney britni britt britta brittaney brittani brittanie brittany britteny brittney
brittni brittny brock broderick brody bronwyn brook brooke brooks bruce bruna brunilda bruno bryan bryana bryanna bryant bryce brycen brynn bryon buck bud buddy buena buffy buford bula bulah bunny burl burma burt burton buster byron caden caitlin caitlyn cal calandra caleb calista callie callum calvin cam camelia camellia cameron cami camie camila camilla camille cammie cammy camryn candace
candance candelaria candi candice candida candie candis candra candy candyce caprice cara caren carey cari caridad carie carin carina carisa carissa carita carl carla carlee carleen carlena carlene carletta carley carli carlie carline carlita carlo carlos carlota carlotta carlton carly carlyn carma carman carmel carmela carmelia carmelina carmelita carmella carmelo carmen carmina carmine carmon
carol carola carolann carole carolee carolin carolina caroline caroll carolyn carolyne carolynn caron caroyln carri carrie carrol carroll carry carson carter cary caryl carylon caryn casandra casey casie casimira casper cass cassandra cassaundra cassey cassi cassidy cassie cassondra cassy catalina catarina caterina catharine catherin catherina catherine cathern catheryn cathey cathi cathie
cathleen cathrine cathryn cathy catina catrice catrina cayla cecelia cecil cecila cecile cecilia cecille cecily ced cedric cedrick celena celesta celeste celestina celestine celia celina celinda celine celsa ceola cesar chad chadwick chae chan chana chance chanda chandra chanel chanell chanelle chang chantal chantay chante chantel chantell chantelle chara charis charise charissa charisse charita
charity charla charleen charlena charlene charles charlesetta charlette charley charlie charline charlott charlotte charlsie charlyn charmain charmaine charolette chas chase chasidy chasity chassidy chastity chau chauncey chaya chelsea chelsey chelsie chen cher chere cheree cherelle cheri cherie cherilyn cherise cherish cherly cherlyn cherri cherrie cherry cherryl chery cheryl cheryle cheryll
chester chet cheyenne chi chia chiara chidi chieko chin china ching chiquita chloe chong chris chrissy christa christal christeen christel christen christena christene christi christia christian christiana christiane christie christin christina christine christinia christoper christopher christy chrystal chu chuck chun chung cian ciara cicely cici ciera cierra cinda cinderella cindi cindie cindy
cinthia cira clair claire clara clare clarence claretha claretta claribel clarice clarinda clarine claris clarisa clarissa clarita clark classie claud claude claudette claudia claudie claudine claudio clay clayton clelia clemencia clement clemente clementina clementine clemmie cleo cleopatra cleora cleotilde cleta cletus cleveland cliff clifford clifton clint clinton clora clorinda clotilde clyde
codi codie cody colby cole coleen coleman colene coletta colette colin colleen collen collene collette collin colton columbus concepcion conception concetta concha conchita connie connor conor conrad constance consuela consuelo contessa cooper cora coral coralee coralie corazon corban cordelia cordell cordia cordie coreen corene coretta corey cori corie corina corine corinna corinne corliss
cornelia cornelius cornell corrie corrin corrina corrine corrinne cortez cortney cory courtney coy craig creola cris criselda crissy crista cristal cristen cristi cristie cristin cristina cristine cristobal cristopher cristy cruz crysta crystal crystle cuc curt curtis cyndi cyndy cynthia cyra cyril cyrstal cyrus cythia dacia dagmar dagny dahlia daiki daina daine daisey daisy dakota dale dalene
dalia dalila dallas dalton damaris damian damien damion damon dan dana danae dane danelle danette dani dania danial danica daniel daniela daniele daniell daniella danielle danika danille danilo danita dann danna dannette danni dannie dannielle danny dante danuta danyel danyell danyelle daphine daphne dara darby darcel darcey darci darcie darcy darell daren daria darin dario darius darla darleen
darlena darlene darline darnell daron darrel darrell darren darrick darrin darron darryl darwin daryl dasha dave david davida davina davis dawid dawn dawna dawne dayle dayna daysi deadra dean deana deandra deandre deandrea deane deangelo deann deanna deanne deb debbi debbie debbra debby debera debi debora deborah debra debrah debroah declan dede dedra dee deeann deeanna deedee deedra deena deepak
deetta deidra deidre deirdre deja del delaine delana delbert delcie delena delfina delia delicia delila delilah delinda delisa dell della delma delmar delmer delmy delois deloise delora deloras delores deloris delorse delpha delphia delphine delsie delta demarcus demetra demetria demetrice demetrius dena denae deneen denese denice denis denise denisha denisse denita denna dennis dennise denny
denver denyse deon deonna derek derick derrick deshawn desirae desire desiree desmond despina dessie destiny detra devin devon devona devora devorah dewayne dewey dewitt dex dexter dia diamond dian diana diane diann dianna dianne dick diedra diedre diego dierdre digna diksha dillon dimitri dimple dina dinah dino dinorah dion dione dionna dionne dipali dirk divina dixie dodie dollie dolly dolores
doloris dom domenic domenica dominga domingo dominic dominica dominick dominique dominque domitila domonique don dona donald donella donetta donette dong donita donn donna donnell donnetta donnette donnie donny donovan donte donya dora dorathy dorcas doreatha doreen dorene doretha dorethea doretta dori doria dorian dorie dorinda dorine doris dorla dorotha dorothea dorothy dorris dorsey dortha
dorthea dorthey dorthy dot dottie dotty doug dougie douglas douglass dov dovie doyle dreama drema drew drucilla drusilla duane duc dudley dulce dulcie duncan dung dusti dustin dusty dwain dwana dwayne dwight dyan dylan dyllon earl earle earlean earleen earlene earlie earline earnest earnestine eartha easter easton eboni ebonie ebony echo ed eda edda eddie eddy edelmira eden edgar edgardo edie
edison edith edmond edmund edmundo edna edra edris eduard eduardo edward edwardo edwin edwina edyth edythe effie efrain efren ehtel eileen eilene ela eladia elaina elaine elana elane elanor elayne elba elbert elda elden eldon eldora eldridge eleanor eleanora eleanore elease elena elene eleni elenor elenora elenore eleonor eleonora eleonore elfreda elfrieda elfriede eli elia eliana elias elicia
elida elidia elif elijah elin elina elinor elinore eliot elisa elisabeth elise eliseo elisha elissa eliz eliza elizabet elizabeth elizbeth elizebeth elke ella ellamae ellan ellen ellena elli ellie elliot elliott ellis ellsworth elly ellyn elma elmer elmira elmo elna elnora elodia elodie elois eloisa eloise elouise eloy elroy elsa else elsie elsy elton elva elvera elvia elvie elvin elvina elvira
elvis elwanda elwood elyse elza ema emanuel emeka emelda emelia emelina emeline emely emerald emerita emerson emery emi emiko emil emile emilee emilia emilie emilio emily emma emmaline emmanuel emmett emmie emmitt emmy emogene emory emre ena enda enedina eneida enid enoch enola enrico enrique enriqueta eoin epifania era erasmo eric erica erich erick ericka erik erika erin erinn erlene erlinda
erline erma ermelinda erminia erna ernest ernestina ernestine ernesto ernie errol ervin erwin eryn esme esmeralda esperanza essie esta esteban estefana estela estell estella estelle ester esther estrella etha ethan ethel ethelene ethelyn ethyl etsuko etta ettie euan eufemia eugena eugene eugenia eugenie eugenio eula eulah eulalia eun euna eunice eura eusebia eusebio eustolia eva evalyn evan
evangelina evangeline eve evelia evelin evelina eveline evelyn evelyne evelynn everett everette evette evia evie evita evon evonne ewa ewan exie ezekiel ezequiel ezra fabian fabiola fae fairy faisal faith fallon fannie fanny farah farrah fatima fatimah faustina faustino fausto faviola fawn fay faye fe federico felecia felica felice felicia felicidad felicita felicitas felipa felipe felisa felisha
felix felton femi feras ferdinand fergus fermin fermina fern fernanda fernande fernando ferne fidel fidela fidelia filiberto filip filomena finn fiona flavia fleta fletcher flo flor flora florance florence florencia florencio florene florentina florentino floretta floria florida florinda florine florrie flossie floy floyd fonda forest forrest foster fran france francene frances francesca francesco
franchesca francie francina francine francis francisca francisco francoise frank frankie franklin franklyn frannie fransisca fred freda fredda freddie freddy frederic frederica frederick fredericka frederik fredia fredric fredrick fredricka freeda freeman freida freja freya frida frieda fritz fumiko gabby gabe gabi gabriel gabriela gabriele gabriella gabrielle gail gala gale galen galina gareth
garfield garland garnet garnett garret garrett garry garth gary gaston gaurav gavin gavyn gay gaye gayla gayle gaylene gaylord gaynell gaynelle gearldine gema gemma gena genaro gene genesis geneva genevie genevieve genevive genia genie genna gennie genny genoveva geoff geoffrey georgann george georgeann georgeanna georgene georgetta georgette georgia georgiana georgiann georgianna georgianne
georgie georgina georgine gerald geraldine geraldo geralyn gerard gerardo gerda geri germaine german gerri gerrit gerry gertha gertie gertrud gertrude gertrudis gertude ghislaine gia gianna gideon gidget gigi gil gilbert gilberte gilberto gilda giles gillian gilma gina ginette ginger ginny gino giorgio giovanna giovanni gisela gisele giselle gita giulia giuseppe giuseppina gladis glady gladys
glayds glen glenda glendora glenn glenna glennie glennis glinda gloria glory glynda glynis golda golden goldie gonzalo gordon grace gracia gracie graciela grady graham graig grant granville grayce grayson grazyna greg gregg gregoria gregorio gregory greta gretchen gretta greyson gricelda grisel griselda grover guadalupe gudrun guillaume guillermina guillermo gus gussie gustavo guy gwen gwenda
gwendolyn gwenn gwyn gwyneth ha hae hai haidar hailey hal haley halina halle halley hallie hamish hamza han hana hang hanh hank hanna hannah hannelore hans hao harlan harland harleigh harley harmony harold harper harriet harriett harriette harris harrison harry harsh haruka harvey hassan hassie hattie haydee hayden hayley haywood hazel heath heather hector hedwig hedy hee heide heidi heidy heike
heiko helaine helen helena helene helga hellen henrietta henriette henrik henry herb herbert heriberto herlinda herma herman hermelinda hermila hermina hermine herminia herschel hershel herta hertha hester hettie hiedi hien hilaria hilario hilary hilda hilde hildegard hildegarde hildred hillary hilma hilton hipolito hiram hiro hiroko hiroshi hisako hitesh hoa hobert holley holli hollie hollis
holly homer honey hong hope horace horacio hortencia hortense hortensia hosea houston howard hoyt hsiu hubert hudson hue huey hugh hugo hui hulda humberto hung hunter huong hussein huy hwa hyacinth hye hyman hyo hyon hyun ian ibrahim ida idalia idell idella iesha ignacia ignacio igor ike ila ilana ilda ileana ileen ilene iliana illa ilona ilse iluminada ima imelda imogen imogene in ina india
indira inell ines inez inga inge ingeborg inger ingrid inocencia iola iona ione ira iraida irena irene irina iris irish irma irmgard irvin irving irwin isa isaac isabel isabell isabella isabelle isadora isaiah isaias isaura isela isiah isidra isidro isis isla ismael isobel israel isreal issac iva ivan ivana ivelisse ivette ivey ivonne ivory ivy izetta izola izzy ja jacalyn jace jacelyn jacinda
jacinta jacinto jack jackeline jackelyn jacki jackie jacklyn jackqueline jackson jaclyn jacob jacqualine jacque jacquelin jacqueline jacquelyn jacquelyne jacquelynn jacques jacquetta jacqui jacquie jacquiline jacquline jacqulyn jada jade jaden jadwiga jae jaime jaimee jaimie jake jaleesa jalisa jama jamaal jamal jamar jame jamee jamel james jamey jami jamie jamika jamila jamison jammie jan jana
janae janay jane janean janee janeen janel janell janella janelle janene janessa janet janeth janett janetta janette janey jani janice janie janiece janina janine janis janise janita jann janna jannet jannette jannie january janyce jaqueline jaquelyn jared jarod jarred jarrett jarrod jarvis jasmin jasmine jason jasper jatin jaunita javier jaxon jaxson jay jayden jaye jaylen jayme jaymie jayna
jayne jayson jazmin jazmine jc jean jeana jeane jeanelle jeanene jeanett jeanetta jeanette jeanice jeanie jeanine jeanmarie jeanna jeanne jeannetta jeannette jeannie jeannine jed jeff jefferey jefferson jeffery jeffie jeffrey jeffry jemma jen jena jenae jene jenee jenell jenelle jenette jeneva jeni jenice jenifer jeniffer jenine jenise jenn jenna jennefer jennell jennette jenni jennie jennifer
jenniffer jennine jenny jens jerald jeraldine jeramy jere jeremiah jeremy jeri jerica jerilyn jerlene jermaine jerold jerome jeromy jerrell jerri jerrica jerrie jerrod jerrold jerry jesenia jesica jesper jess jesse jessenia jessi jessia jessica jessie jessika jestine jesus jesusa jesusita jetta jettie jewel jewell ji jiho jill jillian jim jimmie jimmy jin jina jinny jinyi jisoo jo joan joana joane
joanie joann joanna joanne joannie joaquin joaquina jocelyn jodee jodi jodie jody joe joeann joel joella joelle joellen joesph joetta joette joey johan johana johanna johanne john johna johnathan johnathon johnetta johnette johnie johnna johnnie johnny johnsie johnson joi joie jolanda joleen jolene jolie joline jolyn jolynn jon jona jonah jonas jonathan jonathon jone jonell jonelle jong joni jonie
jonna jonnie jonny jordan jordon jordy jorge jose josef josefa josefina josefine joselyn joseph josephina josephine josette josh joshua josiah josie joslyn jospeh josphine josue jovan jovita joy joya joyce joycelyn joye juan juana juanita jude judi judie judith judson judy jule julee julene jules juli julia julian juliana juliane juliann julianna julianne julie julieann julienne juliet julieta
julietta juliette julio julissa julius jun june jung junie junior junita junko jurgen justa justin justina justine jutta ka kabir kacey kaci kacie kacy kael kai kaila kailee kailyn kaitlin kaitlyn kala kaleigh kaley kali kalina kallie kalyn kam kamala kami kamilah kandace kandi kandice kandis kandra kandy kanesha kanisha kara karan kareem kareen karen karena karey kari karie karim karima karin
karina karine karisa karissa karl karla karlee karleen karlene karly karlyn karma karmen karol karole karoline karolyn karon karren karri karrie karry karthik kary karyl karyn karyna kasandra kasey kasha kashif kasi kasie kassandra kassie kat kate katelin katelyn katelynn katerine kathaleen katharina katharine katharyn kathe katheleen katherin katherina katherine kathern katheryn kathey kathi
kathie kathleen kathlene kathline kathlyn kathrin kathrine kathryn kathryne kathy kathyrn kati katia katie katina katja katlyn katrice katrina kattie katy katya kavita kay kayce kaycee kayden kaye kayla kaylah kaylani kaylee kayleen kayleigh kaylene kaylie kazuko kecia keegan keeley keely keena keenan keesha keiko keila keira keisha keith keitha keli kelle kellee kelley kelli kellie kelly kellye
kelsey kelsi kelsie kelton kelvin kemberly ken kena kenda kendal kendall kendra kendrick keneth kenia kenisha kenji kenna kennedy kenneth kennith kenny kent kenton kenya kenyatta kenyetta kera keren keri kermit kerri kerrie kerry kerstin kerwin kesha keshia keturah kev keva keven kevin khadijah khalid khalilah kia kiana kiara kiera kieran kiersten kiesha kieth kiley kim kimber kimberely kimberlee
kimberley kimberli kimberlie kimberly kimbery kimbra kimi kimiko kimmy kina kindra king kip kira kiran kirby kirk kirsten kirstie kirstin kirsty kisha kit kittie kitty kiyoko kizzie kizzy klara klaus knox kofi komal korey kori kortney kory kourtney kraig kris krishna krissy krista kristal kristan kristeen kristel kristen kristi kristian kristie kristin kristina kristine kristle kristofer
kristopher kristy kristyn krysta krystal krysten krystin krystina krystle krystyna kum kurt kurtis kwame kyla kyle kylee kylie kym kymberly kyoko kyong kyra kyung lacey lachelle lachlan laci lacie lacresha lacy ladawn ladonna lady lael lahoma lai laila laine lajuana lakeesha lakeisha lakendra lakenya lakesha lakeshia lakia lakiesha lakisha lakita lala lamar lamonica lamont lan lana lance landon
lane lanell lanelle lanette lang lani lanie lanita lannie lanny lanora laquanda laquita lara larae laraine laree larhonda larisa larissa larita laronda larraine larry lars larue lasandra lashanda lashandra lashaun lashaunda lashawn lashawna lashawnda lashay lashell lashon lashonda lashunda lasonya lasse latanya latarsha latasha latashia latesha latia laticia latina latisha latonia latonya latoria
latosha latoya latoyia latrice latricia latrina latrisha launa laura lauralee lauran laure laureen laurel lauren laurena laurence laurene lauretta laurette lauri laurice laurie laurinda laurine lauryn lavada lavelle lavenia lavera lavern laverna laverne laveta lavette lavina lavinia lavon lavona lavonda lavone lavonia lavonna lavonne lawana lawanda lawanna lawerence lawrence lawrie lawson layla
layne lazaro le lea leah lean leana leandra leandro leann leanna leanne leanora leatha leatrice lecia leda lee leeann leeanna leeanne leena leesa lei leia leida leif leigh leigha leighann leila leilani leisa leisha lekisha lela lelah leland lelia lemuel len lena lenard lenita lenna lennie lenny lenora lenore leo leola leoma leon leona leonard leonarda leonardo leone leonel leonia leonida leonie
leonila leonor leonora leonore leontine leopoldo leora leota lera leroy les lesa lesha lesia leslee lesley lesli leslie lessie lester leta letha leticia letisha letitia lettie letty levi lew lewis lexi lexie lezlie li lia liam liana liane lianne libbie libby liberty librada lida lidia lien lieselotte ligia lila lili lilia lilian liliana lilla lilli lillia lilliam lillian lilliana lillie lilly lily
lin lina lincoln linda lindsay lindsey lindsy lindy linette ling linh linn linnea linnie lino linsey linwood lionel lisa lisabeth lisandra lisbeth lise lisette lisha lissa lissette lita livia liz liza lizabeth lizbeth lizeth lizette lizzette lizzie lloyd loan logan loida lois loise lola lolita loma lon lona londa long loni lonna lonnie lonny lora loraine loralee lore lorean loree loreen lorelei
loren lorena lorene lorenza lorenzo loreta loretta lorette lori loria loriann lorie lorilee lorina lorinda lorine loris lorita lorna lorraine lorretta lorri lorriane lorrie lorrine lory lottie lou louann louanne louella louetta louie louis louisa louise loura lourdes lourie louvenia love lovella lovetta lovie lowell loyce loyd lu luana luann luanna luanne luba luca lucas luci lucia luciana luciano
lucie lucien lucienne lucila lucile lucilla lucille lucina lucinda lucio lucius lucrecia lucretia lucy ludie ludivina lue luella luetta luigi luis luisa luise lukas luke lula lulu luna lupe lupita lura lurlene lurline luther luvenia luz lyda lydia lyla lyle lyman lyn lynda lyndia lyndon lyndsay lyndsey lynell lynelle lynetta lynette lynn lynna lynne lynnette lynsey lynwood ma mabel mabelle mable
mac machelle macie mack mackenzie macy madalene madaline madalyn maddie maddox maddy madelaine madeleine madelene madeline madelyn madge madie madiha madison madlyn madonna mae maegan mafalda magali magaly magan magaret magda magdalen magdalena magdalene magen maggie magnolia mahalia mai maia maida maile maira maire maisha maisie major majorie makeda malcolm malcom malena malia malik malika
malinda malisa malissa malka mallie mallory malorie malvina mamie mammie man mana manda mandi mandie mandy manie manish manual manuel manuela many mao maple mara maragaret maragret maranda marc marcel marcela marcelene marcelina marceline marcelino marcell marcella marcelle marcellus marcelo marcene marchelle marci marcia marcie marco marcos marcus marcy mardell maree maren marg margaret margareta
margarete margarett margaretta margarette margarita margarite margarito margart margaux marge margene margeret margert margery marget margherita margie margit margo margorie margot margret margrett marguerita marguerite margurite margy marhta mari maria mariah mariam marian mariana marianela mariann marianna marianne mariano maribel maribeth marica maricela maricruz marie mariel mariela mariella
marielle marietta mariette mariko marilee marilou marilu marilyn marilynn marin marina marinda marine mario marion maris marisa marisela marisha marisol marissa marita maritza marius marivel marjorie marjory mark marketta markita markus marla marlana marleen marlen marlena marlene marlin marline marlo marlon marlyn marlys marna marni marnie marquerite marquetta marquis marquita marquitta marry
marsha marshall marta marth martha marti martin martina martine marty marva marvel marvella marvin marvis marx mary marya maryalice maryam maryann maryanna maryanne marybelle marybeth maryellen maryetta maryjane maryjo maryland marylee marylin maryln marylou marylouise marylyn marylynn maryrose masako mason masoud mateo matha mathew mathieu mathilda mathilde matias matija matilda matilde matt
matteo matthew matthieu mattie matty maud maude maudie maura maureen maurice mauricio maurine maurita mauro mavis max maxie maxima maximina maximo maxine maxwell may maya mayank maybell maybelle maye mayme maynard mayola mayra mazie mckenna mckenzie mckinley meagan meaghan mechelle meda mee meg megan meggan meghan meghann mehmet mehul mei meimei mel melaine melani melania melanie melany melba
melda melia melida melina melinda melisa melissa melissia melita mellie mellisa mellissa melodee melodi melodie melody melonie melony melva melvin melvina melynda mendy mercedes mercedez mercy meredith meri merideth meridith merilyn merissa merle merlene merlin merlyn merna merri merrie merrilee merrill merry mertie mervin meryl meta mi mia mica micaela micah micha michael michaela michaele michal
michale micheal michel michele michelina micheline michell michelle michiko mickey micki mickie miesha migdalia mignon miguel miguelina mika mikaela mikayla mike mikel miki mikkel mikki mila milagro milagros milan milda mildred miles milford milissa millard millicent millie milly milo milton mimi min mina minda mindi mindy minerva ming minh minho minna minnie minta miquel mira miranda mireille
mirella mireya miriam mirian mirna miroslav mirta mirtha misaki mischa misha miss missy misti mistie misty mitch mitchel mitchell mitsue mitsuko mittie mitzi mitzie miyoko modesta modesto moe mohamed mohammad mohammed mohit moira moises mollie molly mona monet monica monika monique monnie monroe monserrate monte monty moon mora morgan moriah morris morton mose moses moshe mozell mozella mozelle
muhammad mui muoi murat muriel murray mustafa my myesha myles myong myra myriam myrl myrle myrna myron myrta myrtice myrtie myrtis myrtle myung na nada nadene nadia nadine naida nakesha nakia nakisha nakita nam nan nana nancee nancey nanci nancie nancy nando nanette nannette nannie naoma naomi napoleon narcisa naseem nash natacha natalia natalie natalya natascha natasha natashia nate nathalie
nathan nathanael nathanial nathaniel natisha natividad natosha naveen neal necole ned neda nedra neely neeraj neha neida neil nelda nelia nelida nell nella nelle nellie nelly nelson nena nenita neoma neomi nereida nerissa nery nestor neta nettie neva nevada neville newton nga ngan ngoc ngozi nguyet nia niall niamh nic nichelle nichol nicholas nichole nicholle nick nicki nickie nickolas nickole
nicky nico nicol nicola nicolai nicolas nicolasa nicole nicolette nicolle nida nidhi nidia niesha nieves nigel nikhil niki nikia nikita nikki nikola nikolas nikole nila nilda nils nilsa nina ninfa nisha nita nitesh nitin noah noble nobuko noe noel noelia noella noelle noemi nohemi nola nolan noma nona nora norah norbert norberto noreen norene noriko norine norma norman normand norris nova novella
nu nubia numbers nydia nyla obdulia ocie octavia octavio oda odelia odell odessa odette odilia odis ofelia oisin ok ola olaf oleg olen olene oleta olevia olga oli olimpia olin olinda oliva olive oliver olivia olivier ollie olly olympia oma omar omega omer ona oneida onie onita opal ophelia ora oralee oralia oren oretha orla orlando orpha orval orville oscar ossie osvaldo oswaldo otelia otha otilia
otis otto ouida owen ozell ozella ozie pa pablo padraig page paige paisley palma palmer palmira pam pamala pamela pamelia pamella pamila pamula pandora pankaj pansy paola paolo paris parker parthenia particia pasquale pasty pat patience patria patrica patrice patricia patrick patrik patrina patsy patti pattie patty paul paula paulene pauletta paulette paulina pauline paulita payton paz pearl
pearle pearlene pearlie pearline pearly pedro peg peggie peggy pei penelope penney penni pennie penny percy perla perry pete peter petr petra petrina petronila peyton phebe phil philip philippe phillip phillis philomena phoebe phung phuong phylicia phylis phyliss phyllis pia piedad pierina pierre pilar ping pinkie piotr piper pok polly pooja poornima poppy porfirio porsche porsha porter portia
prashant praveen precious preston pricilla prince princess priscila priscilla priya priyanka priyanshu providencia prudence puneet pura qiana quang queen queenie quentin quiana quincy quinn quintin quinton quyen rabea rachael rachal racheal rachel rachele rachell rachelle rachit racquel rae raeann raechel raelene rafael rafaela raguel rahul raina raisa raj rajab rajat rajesh rakesh raleigh ralph
ramesh ramiro ramon ramona ramonita rana ranae randa randal randall randee randell randi randolph randy ranee raph raphael raquel rashad rasheeda rashida rasmus raul raven ravi ray raye rayford raylene raymon raymond raymonde raymundo rayna rea reagan reanna reatha reba rebbeca rebbecca rebeca rebecca rebecka rebekah reda reece reed reena refugia refugio regan regena regenia reggie regina reginald
regine reginia regis reid reiko reina reinaldo reita rema remedios remi remona ren rena renae renaldo renata renate renato renay renda rene renea renee renetta renita renna ressie reta retha retta reuben reva rex rey reyes reyna reynalda reynaldo reza rhea rheba rhett rhiannon rhoda rhona rhonda ria riah rian ricarda ricardo rich richard richelle richie rick rickey ricki rickie ricky rico
rigoberto rikki rikky riley rima rina risa rishabh rita ritik riva rivka rob robbi robbie robbin robby robbyn robena robert roberta roberto robin robt robyn rocco rochel rochell rochelle rocio rocky rod roderick rodger rodney rodolfo rodrick rodrigo rogelio roger rohan rohit roland rolanda rolande rolando rolf rolland roma romaine roman romana romelia romeo romona ron rona ronald ronda roni ronna
ronni ronnie ronny roosevelt rory rosa rosalba rosalee rosalia rosalie rosalina rosalind rosalinda rosaline rosalva rosalyn rosamaria rosamond rosana rosann rosanna rosanne rosaria rosario rosaura roscoe rose roseann roseanna roseanne roselee roselia roseline rosella roselle roselyn rosemarie rosemary rosena rosenda rosendo rosetta rosette rosia rosie rosina rosio rosita roslyn ross rossana rossie
rosy rowan rowena roxana roxane roxann roxanna roxanne roxie roxy roy royal royce rozanne rozella ruben rubi rubie rubin ruby rubye rudi rudolf rudolph rudy rueben rufina rufus rupert russ russel russell rusty ruth rutha ruthann ruthanne ruthe ruthie ryan ryann ryder rylan ryo sabina sabine sabra sabrina sacha sachiko sachin sade sadia sadie sadye sage sakura sal salena salina salley sallie sally
salome salvador salvatore sam samantha samara samatha samella sami samir samira sammi sammie sammy samual samuel sana sanda sandee sandeep sandi sandie sandra sandy sanford sang sanjay sanjeev sanjuana sanjuanita sanora santa santana santiago santina santo santos saoirse sara sarah sarai saran sari sarika sarina sarita sasha satish satoshi saturnina sau saul saumya saundra savanna savannah sawyer
scarlet scarlett scot scott scottie scotty sean season sebastian sebrina see seema selena selene selin selina selma sena senaida september serafina serena sergey sergio serina serita seth setsuko seun seymour sha shad shae shahar shaina shakia shakira shakita shala shalanda shalon shalonda shameka shamika shan shana shanae shanda shandi shandra shane shaneka shanel shanell shanelle shani shanice
shanika shaniqua shanita shanna shannan shannon shanon shanta shantae shantay shante shantel shantell shantelle shanti shaquana shaquita shara sharan sharda sharee sharell sharen shari sharice sharie sharika sharilyn sharita sharla sharleen sharlene sharmaine sharolyn sharon sharonda sharri sharron sharyl sharyn shasta shaun shauna shaunda shaunna shaunta shaunte shavon shavonda shavonne shawana
shawanda shawanna shawn shawna shawnda shawnee shawnna shawnta shay shayla shayna shayne shea sheba sheena sheila sheilah shela shelba shelby sheldon shelia shella shelley shelli shellie shelly shelton shemeka shemika shena shenika shenita shenna shera sheree sherell sheri sherice sheridan sherie sherika sherill sherilyn sherise sherita sherlene sherley sherly sherlyn sherman sheron sherrell
sherri sherrie sherril sherrill sherron sherry sherryl sherwood shery sheryl sheryll shiela shila shiloh shin shira shirely shirl shirlee shirleen shirlene shirley shirly shivam shizue shizuko shon shona shonda shondra shonna shonta shoshana shreya shruti shu shweta shyla sibyl sid siddhant sidney sienna sierra signe sigrid silas silva silvana silvia sima simon simona simone simonne sina sindy
siobhan sirena siska siu sixta skye skylar slyvia sneha so socorro sofia soila sol solange soledad solomon somayeh somer sommer son sona sonali sondra song sonia sonja sonny sonya soo sook soon sophia sophie sora soraya soren sourabh sparkle spencer spring stacee stacey staci stacia stacie stacy stan stanford stanley stanton star starla starr stasia stefan stefani stefania stefanie stefano stefany
steffanie stella stepanie steph stephaine stephan stephane stephani stephania stephanie stephany stephen stephenie stephine stephnie stephon sterling steve steven stevie stewart stormy stu stuart su suanne sudie sue sueann suellen suk sulema sumiko summer sun sunday sung sunil sunni sunny sunshine suresh susan susana susann susanna susannah susanne sushant susie susy suzan suzann suzanna suzanne
suzette suzi suzie suzy sven svetlana swati sybil syble sydney sydnie syed sylvester sylvia sylvie synthia syreeta ta tabatha tabetha tabitha tad tai taina taisha tajuana takako takashi takisha talia talisha talitha tam tama tamala tamar tamara tamatha tambra tameika tameka tamekia tamela tamera tamesha tami tamica tamie tamika tamiko tamisha tammara tammera tammi tammie tammy tamra tamsyn tana
tandra tandy taneka tanesha tangela tania tanika tanisha tanja tanna tanner tanya tao tara tarah taren tari tariq tarra tarsha tarun taryn tash tasha tashia tashina tasia tatiana tatjana tatsuki tatum tatyana taunya tawana tawanda tawanna tawna tawny tawnya taylor tayna ted teddy teena tegan teisha telma temeka temika tempie temple tena tenesha tenisha tennie tennille teo teodora teodoro teofila
tequila tera tereasa terence teresa terese teresia teresita teressa teri terica terina terisa terra terrance terrell terrence terresa terri terrie terrilyn terry tesha tess tessa tessie tetiana thad thaddeus thalia thanh thao thea theda thelma theo theodora theodore theola theresa therese theresia theressa theron thersa thi thiago thibault thomas thomasena thomasina thomasine thora thresa thu
thurman thuy tia tiana tianna tiara tien tiera tierra tiesha tifany tiffaney tiffani tiffanie tiffany tiffiny tijuana tilda tillie tim timika timmy timothy tina tinisha tiny tisa tish tisha titus tobi tobias tobie toby toccara tod todd toi tolu tom tomas tomasa tomasz tomeka tomi tomika tomiko tommie tommy tommye tomoko tona tonda tonette toney toni tonia tonie tonisha tonita tonja tony tonya tora
tori torie torri torrie tory tosha toshia toshiko tova towanda toya tracee tracey traci tracie tracy tran trang travis treasa treena trena trent trenton tresa tressa tressie treva trevor trey tricia trieu trina trinh trinidad trinity trish trisha trista tristan triston troy trudi trudie trudy trula truman tu tuan tucker tula tunde tung tushar tuyet twana twanda twanna twila twyla ty tyesha tyisha
tyler tynisha tyra tyree tyrell tyron tyrone tyson ula ulrich ulrike ulysses un una ursula usha ute uwe vada val valarie valda valencia valene valentin valentina valentine valeri valeria valerie valery vallie valorie valrie van vance vanda vanesa vanessa vanetta vania vanita vanna vannesa vannessa varun vashti vasiliki vaughn veda velda velia vella velma velva velvet vena venessa venetta venice
venita vennie venus veola vera verda verdell verdie verena vergie verla verlene verlie verline vern verna vernell vernetta vernia vernice vernie vernita vernon verona veronica veronika veronique versie vertie vesta veta vi vicenta vicente vickey vicki vickie vicky victor victoria victorina vida vidal vijay vikas viki vikki vikram viktor vilma vina vinay vince vincent vincenza vincenzo vinita
vinnie vinny viola violet violeta violetta violette virgen virgie virgil virgilio virgina virginia vishal vita vito viv viva vivan vivek vivian viviana vivien vivienne von voncile vonda vonnie wade wai waldo walid walker wallace wally walter walton waltraud wan wanda waneta wanetta wanita ward warner warren wava waylon wayne wei weldon wen wendell wendi wendie wendolyn wendy wenona werner wes
wesley weston whitley whitney wilber wilbert wilbur wilburn wilda wiley wilford wilfred wilfredo wilhelmina wilhemina will willa willard willena willene willetta willette willia william williams willian willie williemae willis willodean willow willy wilma wilmer wilson wilton windy winford winfred winifred winnie winnifred winona winston winter wm wonda woodrow wyatt wynell wynona xander xavier
xenia xiao xiomara xochitl xuan yadira yaeko yael yahaira yajaira yan yana yang yanira yaseen yash yasmin yasmine yassin yasuko yee yelena yemi yen yer yesenia yessenia yetta yevette yi ying yoko yolanda yolande yolando yolonda yon yong yoshie yoshiko youlanda young yu yuette yuk yuki yukiko yuko yulanda yun yung yuonne yuri yuriko yusuf yuto yvette yvone yvonne zac zach zachariah zachary zachery
zack zackary zada zaida zainab zak zana zander zandra zane zara zayden zelda zella zelma zena zenaida zenia zenobia zetta ziggy zina zita zoe zoey zofia zoila zola zoltan zona zonia zora zoraida zula zulema zulma""".split())
_FIRST_WORD = set("""al alpha angel art asia august aura autumn bee bell birdie brooklyn buck buddy bunny candy carolina chan chance chanel charity chase cherish cherry chin clay cliff cruz crystal dakota dallas delta destiny diamond don dot dusty echo emerald faith florida foster freeman gay gene genesis georgia ginger
glory grant guy harmony honey hope houston hunter india israel ivory joy karma kenya kitty lan lane lang les liberty london lore mana maple marquis may melody mercy milan min mint noble nova ocean olive omega pa paris patience pearl pepper phoenix precious queenie rain raven reed rich rod rose royal
rusty sage savanna savannah serenity sha silver sky soo star starr sterling storm stormy summer sunny sydney ta temple trinity tu van vegas velvet venus violet virginia vita von will williams willow""".split())   # names that are also words: "I'm Summer" is a name, "Summer Beauty" + summerbeauty@ isn't proof
_FIRST_NEVER = set("los america an boss brain carry china cookie deal december desire do dung easter else era fairy forest friday german golden ha hang he holiday ima in jam january july junior la lady le legend long love magic major man manual many marine marry master me meta minute miss moon my no november numbers october ok one page power price prince princess queen santa season see shade she so son song soon sparkle spring sun sunday sunshine tequila tiny to tuesday un una unique wednesday winter young".split())
# 21,000 more first names from all over the world (Weronika, Sinem, Kacper, Faisal), from the open names-dataset: common in some country, more often a first than a last name, and never written as an ordinary word in 76,000 channel texts
_MORE_Z = 'c-m}z3AW<86697`!ovgHT8_X13lE|^K$+EdMnsyb-`(fDck2#-Z7G#wWaNJ#T-Lcg6iqmk>!IiZe(2NfP;J4!8`2n-_E1fS;+YS{6c6PX4^=vp`A{y0D)NV7j)!8gx4-h?cnKGKRTIWTX>W{uI8?K}>wc*6dO4Icf84?+9nQ_6xP;k$vmHwNgln57+)3ZJ__^v1Rez}MHcovyoEE#O(<gln^}P*aI@E1w>@&K<c}UHnPQAUbeuO^Rd%DoX>2RLXa5&*hjX$383H1;j_VRNdyF)#NcCh<A@oSAgS7Tl$d)(04yUzTheTjUj{pJV1`GsGcKf!Kq?t^{!9Pp35y0J&jhidKZjt^&B(R6J?$4`v?p|bDOi1n%-;S%hZeXvip%OB46yU|u6^4hizjr}&@V!8)iEF4bw11?tLfhw-R$^JA1JWquuC^Hv=f6w->-455omezha1zgYWW59#;sk8M7`1IN@d*)i$(_Op6FZ=a8hnww=9v^FAI~e$+EAHPu?Gxk29>DhH78hK)^=0Md_-wUbDq`vXuT_7CHe4WJb>4sFFQA<CCO<{Igtv**n66k|la1+6-h*wlEyL8<@6u@EI0h3ITj>v0F<n!@ZQG}q7~c;?8|*RCBgVyKWx>7MA8gTIhaz3<or}G^Y3&Q&Zy%2xv;WIvLfa?%{DHr^WJq-C;}u6?v1?!-1}ux6iY3{X)mCTAi=89;Rb{(Mv9J?UjQ9kT@ocZ?vR$UXg-?&uVIOF(uwPGk#>M8?*e}*g=<qc5eVwpXL*)8UCW|SAjEj%>%xdoJZ3(wxr>4YHn_OnQvF%Xca{|tT?SWmju{FHg4`mnZD^4?{GxJ^LYQH=b+dQYymazB)`!w6w!|@ufc4tK!A=q}Ys<(SS2Rpt476<np>;y%V!MTri)h<T6nTg-q8-K5{Pq^>Z{;|)qgAQ@{;LTIAkIB*#P%X9!CeqwI(-_4in{sK=yi!Tw1}<r~JI7vpHAUIkbF|Sulk#B4(*9uoKU-Y2nz@A#4O@XRb+){}?Luj>C&?pzoFQJVKDD@ykePuWkGGX}Ic!m;<a3#!S&C#^VUJ)UY(ivr+dOznWpA=kCCFd4Gc!PO2J93R?L;+bukW!ykw+VH{R(qhY&Sl3{YNn2JuUX&`<3w;+j%HuY`4A5cBL3`Vj^$T?l|{1JaELLVl_?Zt2+*e{Z!jRV!Lr0^_c9<zut#ahT`jRg?b#JnGUCsx+{;iC&k+?TWp7;sh47eQZ1&8U9{gWhvUs&cf&ds*!8KwhniU^-+Ah=H27;}I>26me~LWL5Cpq{0*hBsxU#)1QU&6<ZQpS$?V0RtwsUqJ=!dbf<6hWenBd&QJ@%&g$_La@kIfm@$pr9hOTJCPZs2K32jVm>IMQ}kl_^?CLlJxXeQ}3fs#B+z6;LI^zA57tObUzMq?ha4L&Hp5;XZS(YOTHfV@Al1lx<O*?ZZzW$lGckm?Ksna?DR%An<2<?N2_OGjGTi;Q54L+Ctldg=F^)$(be`FI|<V0rqi$W~<X^A6?_^Pz`pK%@%_;ptwdHtTe<1S_e{VqG@Ncu>~}#tfy#eThA@@^V-uwe6T&S!LGovck777ANRi(3yplS;$)v%lX?5>5-&KKFwImz7f6MfI2dgzQz;_*SW{D_Eh<*2<a%S1BKEw5g0!t{7gH7{<?uP|b@n&2=>^X71>(yOfJjpX^cya150106jd-+Pd-7Q41x9s$c@1}ks@CjT<Z+&`cqNrE?gnB2K{h32hr=WlZ&<J{ys>KZcNEwNJO~~r@!+0j>=q6dZp2p0KD~o1z+VaUcLKFQy}+vT_jXulGwpXc%L^Q)8CP1NnWZ#L#7ErPq@(`|x`ml{t!?;2RSZceq43LmI~*TygJ9#}y%kipuxX3r#_Uhx2MqMoS}raZuE0{_0F<^u$IiR~_v%cgmd|xgmw3eoCn(;<Ke`<7E2v4+<~U5|W<~4`HGjta+gY1nO{o)Fn236Uddbj+xU+<Z9`hvkai-<5zZQ?k+p;(K#zHNureg;vQ66X>>tbACJn_bb+7PR3`{eRIa}~|RnyoAoPZgvPD+=>kyaOIE+LxnwUbaw>obnRJ50<)lXu0mvxDvh(lvih;i<KVkG#w4ke}YXkk+;X%W_kh1EeOwsNj{v}3l3D^p{1*A>!D+^*d<MI*!`bitWK+hEG;lcBRAiyk~vTiKOUpCkM_>uif6hc6X6+tfhmNf&#W6>r;<Ftm4>COX!@`|Zo_y#l?2&M#e`*e<I6^0%MOmYTh~nat4xE>rf4i4u=oFg(lr&?Otc>h++FTPhWV}dO+Cw39UHskkDaui$$Vz}Z$A8rI74+bKjd*ZZP=)KgLJ@5!8N|aR)#G?-;8Df%*@?Q?^Mei;lRO2j@09lxZk$c%|z$OJSO;MnI^2F54B*~Uao!1KY=%N#yuT=@T*@76!LudfpWtggb7}wZ6v(GleV(4_55WYwlzUpH$&yal9-U2jW*jKxp^?|G{RU5Gjz6hGd36YJ~r6TgkyS-(}GvSZ3-jApqlvC8U6-@u!10_4#p=zOgqF1r3F>BIXG8bCgBm`XEYi5n#%&uYl^0{ZNp54qdbS1x=%X;1Bj!Tsp<wC20iC$;^*?<j>yyA03$=QQ6(MLmVPx}180475iemUR)%z@y{OTvH@<vm*=l{L`GT}zxFgd;muS9%ed0_1+L0f4z^jqb7u0~3hWC$;iVd|qcEkLxv7wRVAEn;&9ey`YNWSck4h#4AP{g{w#}|4%+ppFE@&HGw+-4ecdp!<f@w6wcquU-+x8}4|++-NaWRa0=aRK{P-7RdQwSw+$)Az1$;5UAEg8MztF)}ZIf|-DDnv#e4l3Ik9kSGLxS~nRRp5=GgMw$Vbd+t*4xj^}p<}w_PgSm4X{9yzTh!bo#=g)pB2X3cHY=uAL{&04B>Mumgc9d~rO^i?Y7m-pg@2Z9|<aT4L@fJA-6~n<ROhAH@a<Y{^*#cI7W2>!)iCeIOE#72nJ#A2i^r9G*MY#J3i`^i_0RP@1o+wR84GGQLOK^jq`H?@~scP{dhzDW1X_9bU5ZF-057iZWi%_P5t;S8;WvFlS%F8DlfQoj6p(>rCiJ`9jY|n4nH_?(KD#&xRojvnwrDL(myF##)B;*e>g|uQlBp5D(sW?PGcp!OqkpB$t6DFF0m%M=D85oL`E1hHbx%6ptYTPAT$A)J4$WX#mf-SAx_u*`ddW~3g3u`AhrVCtnc$!Uw?*y9&0kBQ8N34}`kwXk|>%%%p@5!mPBVj>-xro7)r!7&njSAFowiEr_o;%WLM`*C*@=V;ONTm_s*2#n+dOXbu%GdPn!*#FyXL5a>?RUQre0*?$GZn}Z=%X%j-gA%rutz;VOk+dlpmRp7edJffiK`n(gr;!1%n~+uwzApe^3)wQdyS~fLQ{x5M6T5nLGMzjK->}CSMxj2<S~(T!o5NFpR<%3pNNj=6tHe)^dchKD#pNw9cB<=oc;9RPn}dutt;dI8QXq>gSctMu?-Bt&isQk6A$YdW`2a<V3(>_x(IZ0PYKrg+~rw+flTxYMc_ev;sb((XcMZg#LqRKr{nRmvj>4I;Z3wy13dG7`gl|h^=}5$xE-h=#xyhcMlWe4OfIgC>^j0BbN!Xg>uu*x=4#p!%~(MDC_7HJHvHkkK&-~y-DRs*BoHH01vn^5mzdkbZNh=ia5k^F{C-APsfmUu3v71J%`R_|HW2#><$#lkFkq!mH2MSRsaj+bX&32BWE`hzg_(ouqaOy3*j5K85PCokx{{}I*soN0$~?ifF@0-?uoz5&5tejtHK1I%W^letlq-67bxK&|4|cz{1Bc9mEoGdL4#M)#NKVjukf~}mBZ(t&dF09TNxYi}fT#yS37#L}3&hY4%`8PdN3Oc<PG!#Z0?~>{qW&;La!Zl%1H7Os4hzL6_Dp$Up*nnEm)sMgwkWeXP57j0#5d90Dx5ujR=IW%fvi82u)i4z3P__Z5G-l;*P|-mh#!6@rYVY<)}kM9I^hPTmkucQa#cu(Xb>*_3Tteu*~5GyKC3A;a0om1BVl5Zj{d5-A@le^Onz`&Hd`N@*6n+Ocr|!^cNpEXQWWqA9+6?Bx%m{6F>c{9QDOMG`_cAb<*&>SoZ)9Zs5g*Zv9B3>K~(^egj;Z${nnr{m<xk5heyOocrzQbK4`#U|DMn}NDtryv{G!vTVb|^i*1zbBRjuca3JiPkBbElI2O{5klo}lUqbhej2A8V4i>N$%+t}sTo1=*=vD-Y(}KM0k9|@c6XWrSSnv&-t}ISrAKfSB>@u^Twh>5l+dpZF%In!*mkeWdMrPpY*{%I0@GQCicHQ663|Enmg}q4~A*+d`kit9jdAQg4aD*S$n@s%387Xf;hy5Pja$(FSY^MG?esAB5$XiHf{eg?l`)c9Bnsq~J11D#pe@VXy9^Q$*Jj4~tdJRpI!!$l3H4Y=OM1dWdBxYo8GH8E`K`Dx$piYYNL2rIwTEc^`-c#HU+JE@+p^bMW%9Apji30iuCcKuAlvK447IQsrSed(=0muyYxq{mPGxvz_AaE`JjYSyENLK@n8`6GPQ$$E!H9<N&+Ij8a-odipc6EP~Qhe;s!#iuFOreYrI_s45x9o|vsvSJSSll|AGXHU#nHz?Nr-gS8!~TsX<WR#C!tvgi8&YD4p5@3C5(*(J{N9n7yYZh4otzze@KfHCM<bl=dX!_tJS<`h+H*PZ_SYuMZ=;W^umpaLIg8C#;WkMza=!=FH)eb8QyNwV1hyvUbx$5w3#$Ot1s}@54;tJ)@(+$g^Z*=5DkcAz9MluqgP4cda0yDet;O#Z`M!v(E__T>p++u_9EQ__!fCSD(1MqVWuuWvyG8CLauUPWjX|-XjRRCp!uJn+VLGB*?6HxySv@bcb$oe2A286Pv>W>%HC4QHiw$?KVK9S4G8A%)AZBD7^;sDJA1YJpZ#u!SiN_gt>q*Kz;;26#*1~Wa=-or4kd9&)xFHcqkwYr7k8k*c$Y~YaooR*kgM;I0<enP3-Gkx@80#mp2R&WQ!W75GJF*Y5bCkI8B{Ey3cGV&c)H%v{NnY0*!!1GMz)7M532Eu^?3A0|%AIsnJXF1OIqaRZ;mAGbjy@ku?+P)2B6=|^gTzyn7>d}T#d&R2|3Zq*p95zQ(TzPL^En$!wo#c?g<LIiXb4PDNJLP0SCJx&id1$dj(0IYXHLwJr9B;7LH)pfBL?AP%{U&vL+}G&;)%4&o;RKMWU9#}wkqBN<NQhIk`cOo15s9N^o_w`{BU-3a%kqK$Y``iguBo@7AuyLl|+bw!sGNCtA_nKF1R%aJ98$bmkgLZW!*sgp-9Y>S@_lt;6T6~F=u>2Yy-0Z>*`S$R@6kJv6U|3jS2=ET0rN+yFzdi8Qa+Lf<WBd&U~ZVJSfU%1r_$KlW2Q3n3|Qgq^GRh*1dkRpNC2HJq3}<4PYG#eI`nCW+aiphYtYln&hDBw8C;9*9+`~odo1B%m<{hp_h&%fN~~OU%3B2O3~RSFtDohat}Zv9TX&O?o4dYi}GHFpD;5}D>}dfdW4%@`lcS?VPGlyJl<as1((T{F&xrS?$SyxsrKaP)faN`SaYVnoF_S9^hWB3|4=M>qC@hw(_h=O|3RL~_U7DVq)lEBh7F40Y8L&8LM~(ejK{D$WLbfwA*8pVSRgSo_nJjXXc!zAY~BkySHgoDW0b2knbglr>^D5%hvPd0hTu$1*?P8vU1Vlj$i$1K0kf*<X19ba`@*WVQqri5Ab41j-<Vh|J^qP|aap6qu0SgfkcoiGPlJpZeW;D71l19g`*~AmBn9s}_;=42^^vFnTpTCI9EcCI&9Jrq)Out)>_!uOA*7RP;3rT;c=P@CYg0kR4X)@tf3PO54OloGA@qC|EIf~7RN~*P7sIHP)$?!dCVGWO##{Byk%7>+GQiAi7u-bAVCIY6_XSmS+YeQ2A_FhpN^Q|_O)HJsOzU3gf}2@+i%YojILfG^_IROdM$41rExt1h&7UCkV~SYy;p4{w)mA2FfKFMM=i*&Oq>Umg7I?NnkySaVDtN=Q7AmB$^4uzSiDQpw2ieNct|+)i(E%s$jS&OT3joqZDu?PFmErt>A6Blo{m<X(*0(0Ws@%#8;%`Wvn8R!_gKl?4Ve-FA2p8Ne%)053fTUiFT=b|S{2Rwp%5=Olc$%2Ir4yXIl7T8v?y+);-dMod`b`#mRERby2+xo=1vPs%J41~z6<sIl0o=G*V_Uox=>|B(<{M+D>kaQ^xlu-LQeoLkKg?x)lB`IH+o+gkUWrOzq_8A>M73?)5xDHDa04((%iKo9FSx)1Z?_GAHJOlb4*eBzEAn-=v&{4A6ih2NsbM^gbpHq5HY_SF{(Vi<3XjBcJ5E){D1pBnGNULg*vgs>OY*~om(5J&b;#!1dAKCHP`EsNoQC(w`WTB`5ug|QpbHBr5Zf&<dydV1$7Y6m_avlcUIaD~l%QpyK<|TtP+r1>4Ac_bpRpU66wo8;hVu;*)8q9&_F2T)C`WEy&xXK>+5D?yx&z9C3Bw3OjgU=`Zcn6|8MD7>yt5d*;0Rc-8wcBR6RIJ?Zss8&fHIv~BPLj>f5JVC8(rgSRN}K%(&0BB9^q>Fp&3OqQH=`&8~7aq3Q#OA;$WKV2I(6hqbJx~R<)r$6McGkG4OBTLI9e;!(^`>7rKk}ppdVgXv!GD)yU_bMiw241zMwBXI6pefZqqb6c2=lsRx!vN4bQn#pp?Xw`rnjmsu*LNl}lgE0S=OiJ4WfvrW)k^+Cb%c$u+<#|S@?2?fTDX8PAVbPkHaSdMFI38!H86crl0>)eLtq56}6wh)Z35^%*1FE<b1qBQZAk<hxrf<hrP)xY7?Ldjl{pD$s5kwfsCR&|pq(KH7=n1Sb$PXo19uh`=ccCSGZz@z~Vc$@_IQC^PqkAeE=6KGvn=A<n^SUFN(k5}43$ljfKyfn59S|_+rojFSkq7uXBsgc<<i$GKsms-`h?aFK<9G}6CwPH!U9%tQ*kg^Q$_br066T7e!X|j1;<UYdl=@xv8Lv^-4ZT4fe@XlDh5flKL80lHu0xh}MaC%gOndIJZh8}#$z&FBp(Maq3;P^1wXq4Bs*F&1Jo%Q0$0Q4Dw*`fPiOil7q-6qUY!=Tr0s$uy7ad!R4$Wp>9WLP`OrA_TBD>3)s#SDlE(TlD)Lm1>FBLNeUnd_1$H{0$8dA6VS@Ux(f4A&AFd{#}*(G!km?i*r9E;Ey+KreEgaIXu)V?1k}$BnP(l~Krm{7~t$E&_B!HR<pxi-dx0n>SD2Frfn_GANKZ(E|#11|wf|ndBD110-g>S=?u`xe%<Ei1?y){O}(XkD))fUjyZxzS<lvG#(wa$8JAZ)kMZepI|rq?jpdqf39gi`|yi5o;DtZq|yz-cm@zenS8=KA=NwGP3aula6yTT{-ynPM&+!0sXRHid%kyKAPtuX&^O}bP@-I)QI%QQBRF=13EgpMMpo;gJr?5jOl&&I?8w|`MVwCbocKuK*}(Ofh}VKMJX(Z+r~Q>JCNOPrr$TtcdsJ<Y^<0N9Q!&5|iY$xD3)2cC^KC8;P_@C43_%8lCGb87^J$N~4t$9YL%sV^y`V*iol0hKR)>r*(Z-XO8;M)X8+ziEJ)O`VYlQ_y4(<dO>mG&CfcME$E?3U9{yKgVv8z-sU7{u%lTrufJ3*{Q;oAKCt{t^j0SIxeY;f5UN{8o4g9PBz!AFOKG|}=sOahb(y6<bAsH%JVS<L$stDVu60&{`CPaj(ljpHK#5k!j`9nXQgs0q`VEUtO6YHwFQnm}#9-I)G>d9WqA=ZC%2WDHWsgG!Cfybg6h7nFiEtyKM96SL@Weo?&|-NVRmsDscqW0M>gLd-YQ=%eQwOdbcb45PUs#~e(znQ)H_OM{;;Oy>)?f)lgBk`YV;8Df1}_1XbhR+<z9i}V$Gy|E8d_uZq1g&ozv_u}i>(<60na{B}MZCrWme?CpSV*>s7L->a@!MMTiT9;XOmM=I~5!W}5Z0V_@nKuT;l}@Q`B8m{XvoCM+&-mAY|7<!n1Y<NZk3*iNtq7dL*@0g=5>b#oD#Rc?{|f!OYw))lqeLJ>rsHdlXkz#eRH|7iEpe2|V@?*LdrQ5le9*opWJXoesK+h?lY(+Wy4Z=XZb(j?iT#H?0LVMzX<2#zqU+hRJOx<BCG;x!ly~MWeiYh`f3^0$tjL-_f-;s8A(|%vbr^ce6-I^&R|3eOB`ULjV0$~lv+WL;M%t9U!l~(zepE>eX3_Qmcjk513v-PVPNsQ4Kk$kPzHURh(0LF7ohd3iDFjr}vEC?GOvYDxa4-dWkPO!&zoqGkgHU(~Es8e_Jf3hxegnXSk05dajM1T`4AA?o@ZE6=$ZMKz;*n~By{HF=Hw^^bDSb95jmf|Tuf?gZxx~MMAKj~PFcv`I*QNoJq6{Qm+65Yvdk|S;!=^J~+wGZ&K4SCd!w<7jr#^k+(kk&2{(kC)%s=up*GN-}nhYQJeow4QI?4&F`ygPkgVR}>Asm;PvQ+V%K(k;MmbjO-TOezy1vOZBz$;S31@udOZ}rgo^ZvZ?l?kzjVtI4VFHpyPT=VWmz<}^&Bb1P_F%%X`&dPKWdJSY%f3u&C3wC-yqK+w-4o^m<&LdjVXC8(AY#|=V!T>bxb`Zberf++l1P@X4ks<oHP`%rEWvJM4FKPi2PMZpf(!@Ze5FZN@;;!LuhJ$uTm-RQ0C#w$HNq`vE89I5UOT>Yq8Y|caks$Ju<RZ<g93uaVfWTrpvqtM5Tcg#q$8ihr2+F~JK*W5v_4)4_aLkd~fMvQ6QPh~A%?S><xohE%9g7}qHFhLW`q;Zk%6MV;3*knlvAD(wmaxs9r)pW!uL%-E4*}Ew3S??@GXEbB@gSBB8nXBF0nx4L52PlWL04LG9fV{p<Gi8{mSiJn&1wMfh?H^kK2ck&usgT`ZUM1TC7TmIb`p?|fH^k1XqPB*8rnU5ZwHpO$5{}cq|%q_eSI8>2&p_=t`}6jXCk83D+{SZ#QCN@W$beTQWVu_26N^Worp=X?QO!Il0mf={>Kc6S1}J1=_mFAfJr;G6O+U}LR!;~ePYe~3z6<oOOmqzS6%>*N)8#DKY%V<<n3i$n_jz;d+cX%2pwunvu{|<BpkA{CUnIo2J=s@$oL-PCCm$MnAo8B<mE2#^LiC<Yy6866kc958M>@MVGV-8`f@=L3|!ovKnvlTkVg8+!n(7$1m0DZ_fP;nJi-f;29vJdVeLKhfaY?2nA>9)(d;m*a)pGMU1M2K5fp2C!eLE>*dZu{!MW~uzWhSg3w|AMeOVl@QLI9fL)qFp3*ZV%gkiSEBdozh*b(|Tj`oCz0!)&iDz7L+!yFM}iEgl(z(-RjsJ_90Y8&<hR5XpZRpvo1{e*+d&ZUIjE@EIj-bV0~sbq)HB|JuLzMXcv_85XTx+W4D!fpOG9_Xs}A#*Nq${Jy$PS5lX%$ooQE2N4&N#zbD(ku|W{7RD^yAS51;A&=Ao;VE@1UPYCVOkVGv%v|UQWLWQn9{<<LcI6|SSbh9!jJqJ5dyCBY!CaQQGE-PUBRMlgBnFXk=8E|nI~~l<BNRm&U7Vezda4o;z+d2G$2GODh#B^JfpB9_!M-$=;Mf5V|AyT8(HFVVdM)ibXf20$aRX!0&RAA^v1O)!9WX`%TC=M2~ZrEL1)ztvN;0Blvw&07zkWeG*Z<cfU~XuzjrV=W`i#gSdIa%$vDX6XyFb+bUuj{$q5^FaZtQK$&ZvfdS#vC%GpL`I*PD5<}LzTDQ5Pg2)N1kT{){tKL0HB3g^x&%xP=@U&IZS8Tay}jxkkFs2(uXD8kbAnS%wfdo%cEXV}0Nh4O_0v+XEyg!w{D*a~2i+17=)P55}-lpLg5a=GBznINflZpS&y`6>UI{!emzEvxmj&}w{AJujLC&+Ln=1=WV6{$kTz2lNbN{ft7~X$LX=g6bvayd~g^i*vpSgb!WzlPBN=pDkYci-Ln98qxY@;(01+Awy1PC4iASLDuc!JwG3nC@vA7wR*3O*JoLaJ0e2ugKHOPCtyC!p1Hw?daXvaLN>wGEzfLmZ_vTfst8^%n9J|C+gjiegxiab2HxnN6l^Cd1Yn^aqE21fO|Zri_|f9I5Vqaxx--%Ov*Npj$%~2oAm*8bz05qrbj^I-&76xStFUUfXxjCJY*V|}OabSLh<ahXEvAHhVq!DApp!CTx-?MHwZ*_76s<(#b#oXgFys@`0aX9Y@YqK&Lz;5aj*@JKwe|-Srv*Kv;ZCn<rXijPyBwLyn*r%UJ_j*u%F_$WJkolaYuLvQN6UP{Aa?=2e1=Xk$=QTeLnqEPKJCo}Eto4x_?Fpt3u2he?1_9fr~Aq#RK+KWhV+)=Of<qhPQpiyNm&|52B4R@VS#zZ>4}G*g)Yl@4TJ`t8&+P=3)J*z|KT6}f}rb&NMI3MDiipkV2Igw6|PTAveFc6a{b0dDKPfzA`CgJ;bHmS5%PX%$SP3%UYT6MDXT}-flnVtxxibM2oa(e*v@(Z=<PU}eDn~5d8T_$Q=ZHvf+9gCs6uMLZXsQeV!(NSnBqBQoX#`*4)B*BCV^}IwqW(wlpnIM7GA^sp{HijjfDM-id^ko`6IH7rn)1G!VFjL8PP-w#eKoItDGzC2fS2-`V9;6+d@>4T?df5SESt#1h;auxO^jC_#HlW<hOC*A)6Q}MuPXk?-hovr!Roof;k$f)6gY}Odgo&{;vtBP1`$wo}{{HSuubYuCBWg{Y7wK{wM>39K-FV21&)ANwtHEMLr8Ezf9Hwmf=t=I<v&i0eBTB?)d6wq4g|ek%IS}qST+{-cW1_ahSs2o(19H=anUTy!6EyHp>{qnXgO)3KG((+eInJY9{IudvI3yiAipx;LL$rW$0Ai#J8_NthQ~C{9hE7+*<`2Z@%srw{I#ndmVQALJLo>j@2@1hn7iiBzlC%pXfre^Sj|Y5jw+_MFI294CI>CII^f~qNaC<F4on%KJ<|QK%RpG;Z%2^46v^osPg3by5+-GGGGUB41(iX<;t+mJPQQG8q5Y)7`Hg0Kg(<vBhPEwB9U4l3V%c=o51@c9{QYQV%e2Tko!y|J>qNFQfz6L_x(PREdpE7LVGX-=@7aQDULI%zK4blA%NVr%0CI7wWd2epDG4mOc%9*2~Ktd5skDk1&~I^Dy}_ih}>;9Ih9kC0bS6js1{^o#k2bUajVFxE0>wvB|@4R|1&;uc#;RLhvFU8zsLwO?(ZPG0O1XdLV`B}C8oNNj;>jKLlWR_TV*~=Vi+hSGi$v(h9FCj3(6z4I$9v2a@ZqlS5B7}LN~MHXIYdHwD6k@A8_B4lmPsQT^TpWzII?}=#yYs6O7H?Xu>5fZtS;b)*~X^@Mw40BPby^Ov@p+wtbiP413vgi3J~hfkZ?7@RhKMdp;Bx-AX1Do(Fnx9v13m@15i&aGsOA7&$jR(7C2<lqMUMH~}68JDWGJvk}@pgf<V_Ga@d_$nIgpJx~=pOg{q^3&*Sto_JGb2*|1H#QH3IikhGhke@PtQTzL=)vfUeFPIKUNR4b2o_b+DJ+V5r%}%(0k`fThi0<qnXz0NKXy`%R@)+L;Ns)Sv2m~L|&lv9S%DUamY=T914%zd*s~5@;>D%Zu1A@p!Q?{Ef!thUi7XG;a{0wa%NOp$aO0{}JNDsaNp$*``vHA_PDL-rn+s(V=kFHDJ$}}uQgOy6gp&OM<3lezM$!37%>G4=7VNo$<a>s6tkFa@#0LAQTQ1R<T&?d2_arnah0NCdNnFSwl6xNXFvGMP(2s<M5#n3KO3-G+^V9X=hs;@6*4{3*BdK0mYJySI04R?GWQPo%l3KcHWB3ALDFl`E7W`}5O#Lt*zF*j@l9F`c`3k6lKd#BPdtnokiz(%koK+1{Fp`snsunctthylR!=6ikEu2(LDGLne00P6#EoQCV3y+eiYMEr(94^~ZxMT%FC@Pj5FsnawthGUGE-Rc&d9Y7Xl2z|nXvK57jY!@$b!Jx$vD5TrUXd9vbQ~I7IQNc7kC=P#1eqCVMWt1%|)7Nye;GbBZI6oqtIW#n!XQ9fN2&|Vj5`>R}OvyugjV}js&|OeIEoSdE%{s;3%0!9Y&OCj=ZK!(C^S#G!rU^_jXOexWyvz^=k9=k?HriUwP<1mS1s$N`iBmYTKXPKrW#e2q<;-5Vaz)T|jVtqe<PKq(Be2qhWtf;>e95(V{qq51kiLG0-vKAh7ju)6Jw5_jL_m{LPxAJIS6<1&@h!pjUP)V6scaM}0{c}{wjyz8^lEYbMYHmtAV5F!E1j_Hpm6~o%BcY^KB0#Pk!``w$L7HTNJf!x0ZR@W)aBzKqA0e-9`~3Dc$-+*=+%k`wfaIKQ=ah;ll8a`O&bpJUCH_tD6T@T^ukD!eKtti{J|E_#Npg2b@z<!52px#8Y8=mbUnkxtbVC<Un5!`fO$JHbnnzT)*-Nfw-85nldtr(GD>WaLby&ndmL(J$|g0avfHp{ix8t%;WKJ=Nsj6_FYirO^Qxo9*)7P1Wa&plk~LFjws&;cJTya(DuYCMzKqJ8-(ZPeqCa^^O`D=T6|to_)bwt>rJU7ll-bltWB19P2}gF*06B3&jozxH{;L|fVVc5a+nxFaJU#RuZh{aqgNPetU0pXx#m>xg(DA$wN898Tdhy;a%y4c|L}$s-z%N^Nx+yS2Cr6;u1@oSW|L6C!;G`(S-6dcujY8sPu`95!T>mY%RV#hV7V;PLyWrRv0OLsuwS>!x+~c_Spq^1TPk<;RUj^@SB^o!G=4UGdaM_C6SLbZ2br#{9!gtFz(bljg41;;Z(g09zN2I4)8(w~;D{_S6><%9r_H5l})`&mJRocC$E2g4l7w(V5$ej_?Ls@rFA0fat#kI1l3&xyG6ofn`sq>i*x5d&gxHD73qm6)u)xR`2%}wX!;^bNMiWP-%Z@4c|heA&L&8)xajaA)41b3r4C0?;U19vw(!D#g%iWx3~NM2sVqhU2y9MNJnV{l`p=E?rG{_tNk&6bI4Mj{A}cXz3+XHqx;<idr>JLYgiZ&ps;vpV4dy~A}!Dm!LGSgwQaCb<x61UFL^$7>+djyiska03ljyQf)gg9wT5*ledt(iA{vhH7u>-9eDD1*Z@Dq#$NR8z;6Ps9A4{JdCsY!uG(sqJ{S+Fs0S0oak$O_}Mg3R4hWL{q4=w0WXx~o~S0rRdi~Mi)ZzFLXXJ*g$-sspUqyRUMrdR%HZu_gO%6??45tOsqEN*jlYs>gJuZjc3(x<{3ggnUzCzhchPR?=BhC%44)KW?5$+pmdS9e!8=%7N407P;Q?J^0aULp_5t6N6kfHXGjBON#Uha>8*vRs<U)`vbsTvR&zh=&K>MK#ZgGd5h^2+cQ=pDZ*JtBDz$qsAE$H?nq0}9L8U%j%l9i}66bFwD@XkWji)c<jeOHrFuB%=1Bl3?U_U;1Ptv)?+5TP~Uf2pPb**c0J1<#$7he7)v61-jX<|Sdk+ix46n@HRF$=$1oaq4TQO(MqjZ&Mb#p$lUC+mQ;I{g4xpOfcO@vYBTAZLx|)uO`z=fied_p6#`8O8MR+oiZJ%A2MR$1ID;NYG$v{M0O(fqy()r<Q`xsXRJwT(ExG6g|P*AF^OGax(exMd@b0?r2bd(|BOnP5#+u1fU9T24P_C7BR#4Q(>(-!-OMeWya>h?=dxpxnqfDDSan{3*V%TU+%z6EGdeE+5QT__zT3A=1G%_FU@k)NRlS?+_+ZUwP(vUnq3GP>;9huNje8cf`qS>ckNzqm$^cVl+nWP-?rg$+xF{w!Q25}_Cm}9+tL0yvE_R~G*LcAaRnfZ|Yi9OXYpo;cZfJtB38oH}gZ+WY8=z=vMR{V5d+7z>KSkX!iF(P=L?p;b4m&FuY_G(oBIg3|CFxs`;N?dGs1@7gpN~cpEt5p5Mxuk2Xn_ZBn|S8LOhmJ{KIxny=fnmXSBe$U_E9_~iS<&7N>aZT#CcydB}9=Ty2m}Uianj!1<;VM?g}*oSc`f)%S$Bj8UI0m#Oenz7b7c`-l)n{51MJvC+5620*Z`k<U$J%lw{)>$Whcb-c|!`EefmIqjU64-N^W)rmy02Asd&;&vD@1d28h8bzmZQ;8VWooxtHHttkB*l#&VOsjp(iVT8<_D>(tt;vT88Qp1D~)t(|wI;qLoIw05Vi({g37G(zMGU&OUT|nSj!Z#jwmXt{xo<&c$V<3^i`jN6?{h7C4uTdqq!>@^nxY+Mx4LcE}?Ozwg+cpI?E+I`u6$`dN7@0Dt<$nwV6`aTfH&ElaGQNfhez>|1MC{i`Q9-DJPv`$3v|OzWaHpnBQFC6uEtVn>qF5lKEP4%cVD%SD?8BZ3VHTBNxC+@^B#+pdy~lf2NwsD1OA$Z(`9>kSth$5Ry)blTsE-tM>8zJmI`$oP8h%fH3FMPRyjQ$Ln~*4R89fHz+dJkvvCPkKo8;3D3`F7a(8Lx%<PfBNjl|2Z@ZDQ>!#fWYbjm;`&`r8bN$ApxSeMW#(|i)Nmr5Qi$X`;!D_pXkjbEm1NAFNnc|h#1jkp_B-ngQ~_XmcO&P5mIzZ`9Z>~ST&bz4dy*V<jIhcCNZknRhf+MC683X1HepFW^0aecpsy)WQI&_9{!(2X@Yx!*YE|K;vtkk+c#eG_=J5f{xuZ_5c*=Der3vmb3Wv9WUJ4SUF%-3dNf`45b=bF00nOxR<KjTJO>hVqgGNA;d7c}5b`RV)z2HKTys&~!r$+=&+RCdfq?X|MYa^5r_Ue3FTiNhB0iYGpVOuR01p(v!uS*W7?w`8?{rF(fAaHv;M-f3TRQNsA|=R4x^@NX?RRfocOio<Q0LEQ_PBzy#3;K+8~uyCHD;@nY*v!dLZTyI?F$RR*8rM%1~uf^eZpl}Daxc4Z6E7Fd)eFnr=IBI-lqJ(}qGO57SK28+)k8o8q#J;>3^yC1Qg@MK3g2<Rz8f%+vEicPKyTc;-li)+ie6v@!&k{#D;PoJo0GJV=Yu6dpIKH}A6>4SPKQ}{8er!b>O!IVcM)|}#L$9h%^HyT7ub?jV=K({mq4URAH&nALa`47FiQj`uVOyU{*uV>O#DkNEOW7Q_$4}zUVb<h2tt1h{AA)tw8Cp&kUM?{bpni}$66HxHMvyLL0%FI|X2ZZgj-@-B_CrauZc0`rRW>L^?*fTa@!mXZMK=QT1R-i59jmxohwNPsg;tdp}@#fzmVNpy71oH7u{JkOqgr|#U(ug?OuKCv>lV~1$5S?0HUBGuBr5}R67U=RS@&$ae><gC<Pkvgm`I3nZ=baQ#>l04JM-(5$wq8(f<^{)Z!wVo+ysvu_qVpp|3w#_XKL5J~^Z);-*M)W6(-6oBi|Vuk$eEfFI1GuDanDE*;KvTi3F3kJ4as$3@Hf_o0K-5}al?X{MH$R@wb3;KqdoCK!#@DwJ<F{FtFATsAV~?JqW#LAflPdv`QaN42MTB(`pGa6J4whkvpx=JF#IxX1h`yJVgsq2WqDu-Fhw@Sl6s5o+1j+wY@PaD*<a_4$LyT?r|tN$$3<N`i8v4lQRU;yYc>msWGFUUaFal8hCC{v!&Kt~ns#i$URb%`oFT7L29%Lq^tuZhh>5;H#tqIn&BFTOA#fE~U4*YPml4hs5!7rX$3tddGtT6}jpRk<MOo;n8_&A|<ioyj>MwvSGCqmsla*5YKj&{0OZ*w5)05azE0&W-C#kR}03+twQR2ZhgWzu_gW)Pqtp!Qx_YT<2=si;BRtbZdwt+1BY6a=k0sRC)$4a%?w5*}=Nn2)HYK0Kc=X7+podT=np*=5bEw3o>=z<evW6du*1tS|-Q|nL8RRz;BsLDdi+Ho6hLBh&n5K_X~0SGvkh&<N8F^r7n(&S)Kwabhms{|-w2#)dfgfvb&;=Bzn{4lqs4cInP`)0)sY*F2=UOy-SnI=aS3B~cnsq7tW-G94D>9fT!-O(?F^gb`&1ZNN<dYMp$tLk^X12R@8asiwfMnDA4xF^tln1*Qw*|b}v!fc4Y?{qe=%62#S?TLgJKhQ0}mTh9O=)@pf&7^re!?i<~ry%EynpxF&@@@yEC)DP>?JaMAfma~%FtLF;%Z-?<JWm8P5CQ1|`+Ddt6e>G%MM+w>0BWH-7mG*%R_KA%6(e$_a|2L13R3wi_Sk+0_)_?&!$3s_HT|2)Y61n)#t$p(ND$V~vhUu<h2+OVm&BIxg`NI0DXt~K*@T)NQcXl4vTci@<VQF|_tl8NC&v^8AL-OWjCXVwkgG^!-Mx9~=#f7CI+0P!wr_=ZbR#1NdiYBuu5lHVj#uhWYIkrH_P0b#4IF1Gu7UrET4~7Mb&3k4+Af|l-pnnoPVM-??hXW}J_SQ!jGKozW``n-L1!L)BPERr*L1v?SEHsThEL3g<9;BYbW_8W<hZZwnwq{uq7J(?*=VGY5*0cgFYTHYwM+az3s)X+!*AT+i}c!WtqgZxgE>&m8d$yf@UiB_)@T!65x;<i+g6hQvvU?)&kT>C1<^{eBoR?fvIUb;6D%+RTK)lep?J}6iSy!2=`A~sklBOD4=(tnOe{R&NnEO(P+J9XZ6lI$-44Cp*xQX|6hi&X+!qT}piZ;6ui2?>`@A&`xVs>A_n<DOr(*;HsXCZ0P?xf~U>_+${-VY)n=>)ybjdNjV((q@<bu7HAv3kL1&4x@e-jR)nmA0MNUr3Vi02hPz`BUX5;@)xUgI%`My-uSLc-S`o8va1k4h?&yNb`u&=eEhhb1B#zL3+kbYj<1xnmK|uy22w0dyWcweaC)6&uws!rKocWD8gV@w1S;`3mk*A|uUtojd1FwLkv|-VDxI@FH@W45%9Mn)3%Ud@xp~XEgy4@5a>y@PR$W$l^bgcR|$s<Xn)=$%E{2y41*9$ZWa?H1CHJ?SW~U?J8%|L7_tiI(uV%7#p@xe3R}+eYwchb_DrD6*UcSgSoSFXTLuq_fXI8<i1W#viM1b+jAF1waXsqY64mTC=}|l2eGR<K%`(`wuBvI6!9zLgGRW1v{g=I7<l9xTkPPlOa$xOD%)|oZ}9cIF6pR_&Nnv`JfjsY7pNh!kT@2-{F4c6V%&g^g;8-iWAo&<Q>>qvyM=xebNxD$1{=cLJneI5yh>Oi?)jzksriDYUAnXvl?k>)D0~O%9(EJJsy=MY>$gs+R)CTjp~nPE^Tz@X^f(<&HuB-WdjN6V{jD?*kZUB+xjI8xO6&l5>}Z_?Nvl2z!#VV$R-k4FmcK+cm{QWiNZXnq2fWS7ThWX($N@BnHBhfD(~ZOv7y(tV;Yc9UMc_=ptZx}X3{Y(%I}~0SdEugyH33p)ua?4bCOn*+5A^Ven6H)k`VGL4d=LP8wP~j6#6xs#S2duFk=2)0UARpvGz;n^1M}cyH$t3V<eO<2u3sO(EPLu(jQ}eq(ef<I&Qem$PiQ|BlTBeS%6$O~1}>-7DfGHll)JAi8XYOQ;-y6vZh*_;MOZek-nV%(Oa1}SijL#)5`mOBM!{WZ!g9hivB<u3=f#-fU?-fteyuYJ`A7rD`J{pAA+L7TkEry`Jt?oo+#ZWrk7ZS^3(|9m;KnF-A`A{k0?)$YX)2Va5O2=POsX!`{0l0nSiie+7=_TT^_*l*JAt?pfhUvrB42@+rZ@A|%fAfK4){%6Wk&{Cyals#yAjeyoCF!05_!IAGN!t(fh@IHhhASghLeu2>)A~<fBdBEa|%vg>Z$;j2Q&p<8MOakmcJelx&^t#YGT$_Fr|Td2ff`&=uF`<&Ooyup|OL2i689AbWW16te}*&lzotao*Sj<8feyYWVM|+Pc}}z6)k}#SXBx(=cz3_p^pZL3KHz%WZH2Q`^y(hn#uQwaJ^xSqW%hU?U-y%_eABk$>7;>g4(0g5kS>SL}=vqYN29?VXh;l^@N>3NI?~6#6)zt%`FKeX3lX53_6&F`;c#!!|udE{ASAf-twm(SlnxZ1Jj7X0IUB$FDYkqF78Mw`@mkGZl`;q``w3ul=i?To4d8C(b3;#F7-8ynkL{*?eGlf!><#XQOoffCJ+m#;{qRf%}Rv96X{n_Ag8+`@hgGXY^)H@sGaxjCj#>R{oI*Z6C6&B_#g!U+XzsST{h?Xday0`t1VTZfSqAi^W+YZX3)4C5KRrgjwX|!k0GiJ6`d_OoXGgSCdV|934@GH^Ot;mQ6bV?zAGAOGZP)mquiN=sJ%UePAIMsbhL1+ib;bXXpGYA=)*j0a(8Dj%J#&?xhKQvGD6_fa;Tu?gM-??&>ZPgT(b^JADTctpL<@#!sSj9ymzmBeB8^<mtGB?a6dlcbcg4@5@j{5C^C$y@4uK;MgbeW#F2eAD9&~)D1SJz&)IQDjCuR)dFCvdpIZh=58d`Gme#*zw2`hZdSr1&Brf8>ky)j=`UP45ddIvde?B7EFqf7|8cwDXaQUjmVbU?)Xd}?``+`f=fcOna6;dpuDUkV$dD=JTHl)6HJpywv*nJLJe3$Gv*=w6<h5?Pezu?3dJg~?eOAN?mav~Q4>Wi+jk_|qx-)N3^a%YU+u3MCoX5tgY)bsq-f)LLsB|7dbFPvcUVQz2dmL}?t(Ku5rSa&#QcPY=&F;ASB$H7jhh4CTEc+cM{Aq9yLZl;8_Xcua~F)I28A?VC5-V0eQ)LZ~GC^U$PJLQs{Zzu(!zKfrVPvcCy=2L*QTjM>vdg`5Zbd4Wkg(SwGNkddrKk!XZa^WL>RCt#n@m%>!$U4vgI_!5*M2168lH*AoA#AUw?IW9nm)p^qMNS5GhEz!{TP2WW!1I4Tk5${BRWMJ{{RVVd$$AnG%(@jrM-|wvEbw^WEpW}}o()9IbAyu1+nI}xZ2_{3P>YdNesG?l3B0;D2GgOOV&R=QC-0!n<f=6r&4HL1u+pO0d8$`;Q;?LyxDS-$N}g;SIntj<KiI<ciF6XFhuRxq`D$+D)QFsw#Ujpkib~EgfFV!=DbN>zP8hDng@PA4h!@Sg*mflXCk1A*N~N$yau`j6k7cT)^pLh3sK5pe^idba#Fqoc>?QqKr2AaW{2eIw?bVOsJD!x_Wofz*2g*oS9qO<Y2PxI(Afi{q8dLBb-=3*N1i0r_kh5YZ5Qn|7AOJ$oiK#r+^N|)}6^HO-eMJhCX)JZiYi3d_`$IE81B7ut=F=_Soh1^&osE~??mi4>A1u2Q-c&?Bb9Z;@HM%am=T|1eBWPk;?QMUUf97P!y$Y?*34?q98oNQeS}08G^I0$}mDRsEO=z>t(?HoNke#z5&junCTJ_B)uVYF~pnZf}!_2WK>mA1zOPFj%DLDP;__j^Snh|<`)0%Jg+pR~^ZM$-Q<b5+EDn!9uaX7@`gLzC0J^Qf7Y_>V@oIYDmV)2hTV*j-vV8~F}!AZX`X@L%O(^;!JVU*_2^Pbc{O(Ok5QXVu#HPd}g4T^VZ@}igy_t}R^2m=cfBN1#j(hSbZ&OM}ya4<Bv=q48V2D$kUGgHoI0g*+10r$Z&12_kGPikRgC;ZN+uf66iao8f%WPY;glVEfd1aD*zxRaceUMG_G9OyA=8pd4&w@Ax^V^t71RkgE*p4OZpqiFT-Y{ltc1`qR~93U{M_C?`Ry~%>>A$Y={om6xw`TS7@h#NZYNvH9xvwZnFnO;T~@66&WAkgAuuXHReQbMrdaoN-SnsA@UjaKq6mGDts!=XQ78WuFbRBBX#SuNWjQ|Tjt{Dc{|L1{k*BlvYB`-NBX?>A(t)8Eq2KSMWHvm~q!^$SCp8O{7FVT#&YIDa(>C^(y;YE+gZxox9?1DeaI!8#Vfx6l&7Su4Do(aSvIdX>Kz5ir)H|4~MeP;)`|ubt0w*!yLOp=({cL}DU9DT5{#;(YAGz@=Y*lT^T6(7;rj;P;HwHPcGM-<2p<@*oVNZ9`R84T#i1y+cGed`u{!l3EbQJ*gT*+~1cBR~3cKO8Y6RBXSk<^phEX&SPe%$<w?rM>&AeYvrg{F;I8{kQ0(eCoS@>MyP|b1!eQuw-)SN`^m%D3yyR0Qn-(t)^?X!JoQu$YyngXa#ZjB0x$-fr>-2jQ2jwBW#(L!4OVOIR;8yAqY);D;R!EIfU`T(41r0-b|J^!YJmF_yfCtb1wb_djCA)GdIN0TQU@s!E9{`|nds#VZBn}vB)FG=>n)14wwiVPoj7(^0bWaE$_NYdo03yad)nV=BmufPUV!ohk>+wZHf=WPJx0*FEbX;Vx100IQkN_mx1G(`ye@rY%4Yj#Gny||&@0_F@`fY-*zZmUOJrRnA7vMJry{9}=j1Y&_EzIsdIM8NSi4r++!qK3UTP^RF~nwKCr^7HPW1l88ZoPIm8bE`o8}GWYA4<)(w!mH$0)9xMpx$a9c=rGdz3afN0*q98;uf1Dzw=XAd`<5>cHuElJi@uxOVR}xrL2n9bvGY+@H~p2Kq=jdP!uw@VwFfh*?cF;9}-a5`+pKx~<#s1rt>$!s;u)V7uZ@g7>rAXc8yYsS)eww-1F~*{2yj6C8O&1_YEC?U3Br((#J`de0IGL%~dBP)*~+gjku`5KR&*mX!%BT)A=<s;Se80?Se%zVY+u=P!^NoM~x|J*Q`a*Bsk*xFFXtP#)2#ERk13B*c(o^~%T$br(LXNMP9uJgE%Nd2N_gxA9mb@{AMcOp#M$C2VqTHcjCC${O0iC212GH-t#NuOnxo+CQuNaGK}kySqylaXn&3sb9`!UVk%8o(x7icuNErj7OKfRr48^@63*osVvAOpYaB&`2Ts*6F~VVlJDr5m(V#x35Jd}FLwB15x`|c$~d5bhU7CT-f9xSua6Iuu^iuxlq<}GScGE&5U5(*rXP-Gitk{HD{h?nhP=<sA+*JY)j1BVX9=N)R`+AR(vj4(0!^>I5el@DMFPN>F?rH`qigXXFEm+M*C<b+WF~4r3itkw+*y)caw@SjKT~DoNbBHUw_5+gj3Fmkg)0+RoMi&0(?wW4Noo2!m;~Q;t7e{1@x~;G6FW~B&9Vho*l$f;CS}d{#Z=X`eK%xeEr&fgvoQOHY`<s*&8j1@F^(kjy)herM#R*xSAB8NSs^S|i9aDsEZF3DWZ9XwJt`aI1sL4q$WT?YSa^i4(MKmVt#g~Phcl5O^xh_srizV&a8C{pBgJ5st^h<+bQ2kM3B@A79oAt=+jkK+GW7a+pAmDAVx2P^F0hW$2gMc{h7g5<U?YINqyd9EvWf*6bxk7vOBP|9#d?wT=Yjzidely%n^<QaKEhj&{&?n0@Z$wU)ie~vMa^0a@JH}O^;__M6t-qrxQl3!ZSO3X5DUir!xw~-#i~Nf@ftPVwB(pra&s~Kc#C~h{acT?`y@5fB<!-<)ZIs3BeZs5_2b@<;WHF4T^_APpb{;nNOn=uAp?N+!QKN5cqH=*pz!989B)DRIwJRC7&j)S*0=N7PiQQ}e25W_%#EdZzbJ5uLFjaIhExpVm&EVM{=5>EXV*k8Y|nuBy2<-b>y@p{AK~x|=pcJu(AF{ISg?f<GV)J%k)RUJiNET{Q}Avhjwc+^Kvl5!3}q}RriR#&2)Zx=1jdak5U=gp0cbS}v|6-t*r(C6D2At8JB_D0_M!ETG=^v??9hdx0YmRN3krl>AtDVT;{&n9LTwSWGB`U8z2O<V0u{e^BFz6oV~w~3F*U{ou?tI$2UHSI%yh5Rd_E@cac5#qtcx5Lbq%xQVw3mLj>>ivqR;m>t3gc!PM6GaAB8i07f*JeO`=gB1<m3p0upYpS!;&2h7Zwvv7v(o26zJ7EXDA48cW0x#9%_RS6<=Z+VeAjp=KW-S{Xj#BuCtd{!fXT`ie+b!r=;l;k70Wz=zqFBO@si^s@Li??68BLbJgT=HGcG7!y``Cj<h(05S;e<y_^xj}d3{$lmSEvZ95%eXofq%F9^{3zw=7-i0j&$rL$l4sKu4G`+k2WGay6;Sm|-A}^KpA$tm?h)6+}bd^ecDMQpKM6MBW0r1htH}+N{^e@ok^etguP?4_~hLBZw=a`n6%H<UH209q6-wYAhO0gmrcFaM2EgWV#JAd1#P7P|>UZW>bKOUKhHMMeK#e$IzG~N@Dx1F{;Clqy_fX|T;mO~!DY{y>$;X7y2w1h}>J*!D-9vST~G!(#C6UN!?bKlswh1noV>M#!z)L&kRWpbyyDgnSFdf}nzI!$y|rpm{+lX1A0|L>zw_l6v5YUIm{l{5+JFBVZLsk^uy>Q-qS?y7k|lah}Nd)cflZxs;)uxgE(5W-y^`4E^>=a3o>xH>7iOTH3nDV^B3(oG_g^k;#JsnmHS)`gP;=MgE8K7SF|ht&5ZL)C~vpyhL)zj)gyo=DD5Q7y0y-RdK|cnF1uN<>&;su=*IH>c2UQ@?k5yn^7>#mX^m$=kk0g(2;S$a0CuC+t{9O#3zmM5K1#*7;7ZZQ2WCBy2st0@(mfzDavM<?obZ4trz`sN02DjWbYuc-E@``uud)X9^|$Ka-GK!R}d1>Glq-ec&*|n+a|R!@KIAKXz;{@3Z#~t#WERy3Nlg{H)JD|9h_m3hrJ+-UUSfaGHtzz)S8pf?j9}_JBETWEGqU8;oA`hl$hrRKUoti%un6_^(fe=|r{=>BU*T$y>~jBCC;6C_n<r0S_&vt&&lvi{tEdzfCl3^ivQAK2fpBY}8sfjV>mRWrbUy!SQL&rV5d>C?4BqaO*X%?Y?t8MmFc%1WjR9=H>-oK)DMHDQTU%3OWg#&&>0a)ElXR&;EdF9UYX_!$L(dH?2g>Av4-2+#Q4vSGy|d5=F0*g^`~X@$HDCNrb8|1*I4f@T76&d~r4w_B%>RAWAA{T<^s6RPVHz6$&h*5+<^1LE-F-X3;;&W}>k*X%+{7F=I$RxI|r7WI;kAqn>(FLMKlVaWy6%{fZ+jlAk^~v0}BTTQq&gL!TV_%LB7hynRDciZlfc#*uh>(OH~20vz^_P>tRNWL6Fz<*rp(b=WlWSP`}WI9c&~<vA>-tMlk^<2p^NRim12g%Ps))qOCgd1rmt(?IGPte6<uDX7kG*gKrr+4ZBS*9Wrx?3on~()>OqS+Ic!Ocd|O_#IL~&84ae(H*tMN8#DFzeBth&v6Q^MPkVzItQVsuF2g?+3fdG!s<$bfIAg=c9+ZZ(|ZlJasC}rJG1wRB!DFI=YVn;$7iHUqF-N6k$k364OS%b?4fl4x&q*X6D~Qjhj}a%@BrGOu&ko&15`D!;c?+Br_4kVn&emSd*ZW_8xk|=i%0_rz#_>{%Ue{oZra?1%9D4pkc~ZE$T{XT3Oao#>4HVXPM!DV?|q6rXRqwl?@xGrIcs>*;*JN|+@seRU2ml><LpV(%E`S{CETDI3C?KKvZF_;(ZS!rp<W~uT*O<1U(|~V^`wpDEAWu4S+T_`zbH(j5Li#*;agJ7ZyLumMe{%$CQH<K+^6`ZE4jGPlACoVI$uQkEOrAAb(&rxRoCbYsCsrdc?3O_pN+zgyjR(d8amK#<6pn?)OjlnGIZ|hk{}#;d@+=AyeVm;m_^}eB=$*Y@Kk|vM&X>)<$do~d$2cg6@LZ=nn)|smV*!A=nl4peH@Gf$6;)yO;(jj)lK{+Pg&NDnN0G2?5jkdVfGACO`g*`|0W|v=adY!vh^GLV|d1pUciqC&xz_`uS%~`Eu$I`+7(nZ&=RYcRR=Epji;_%0dK%8EM%0*-w9v{QYt|B$hgCSG({u6a{?5L`>0_|l7BDh#QnSC;r+OvnWx3b+dk)`<n@^j;JksFh$;@~XdStHe<Pi}DKANO##I7QKjDT4GQ7^pXUU!FWHY-RAq9exxNkRV>wrT{nse0d!6ZWaC17ESm$c^bk>_|tJP0rPIATUn2K~Q`FQ=eDRg%4hjskunLtmgGQAhCANm1BUM<9GD$gpV`P1dV4RGiGr#FGei;ANV@i5p0Ix6=$fQDf$c-)@|`7`^S65XwbQ&t!FA7cPn1cDdq-XQ;S|0H5rCSL&r_T#|zVE6g+mQ*QBXxUQFd5K*PEr_N(VH*%1>LJNM1JK1qmi5l7`Njf=d?n72(hXMtamBT)=`X9bH`LEtdM-GTScdUJSK8c^gA=ytl_|!lSrBHp4wX=~JBhY{ns!}T-HM*Y5`&4jX_Ot<MA5F#`8-3cj_rH;9g7&(nZ(faRyILZ`bU=T-A+x%89g~I^RoXsdv`0O$4%s@(K69Zb-j@@>vSDEKxVw(MdaHp@KnL5RabX-$a3-NVsfam9rd|CUIbEyY2)i*VuU${y&+?f;U&XoomFMZ%3fI>sHMK(3z&~IeZu4eWJcE?&CWqUxepj|`&Adgbp#}(_b-&yg9LgQ-Dg~8QO@F#me{htoQtHvoBA04TJCVX0e61A^mbjL_kY<r{#FbPQ?5@KWsID$o^NTVg2JxmPN*3M&KN68FMy~2a2efX9NrwA$b8svvd-HeLo+?-~lqZ4wTXasPVjrZS7VG6Z1La$qMR>o6@~R*9M(W>cT)vC5`kv|fd0W500Z?iWQucO26xsP@hf@Na0%Q&ykLMrt&u<*qiMkj%uxFXyad&w+-N!Qn6%r4Bsp_2a7Ik58|8WXl;OueuXMl&n^(VClQz0XHJBeY!@I?)3fEqz{hSf#VX2TnNsNlDbKF5)1oSld@e~>MGJ{7<}#JEfc+Q*IVh(R$iXgeR`t`H$rMU$xcwjzJ0)9b}~20!ozu!Kt&c33J~M!*UXTv={=iMzMBH=|JZY?03ZZwH4BVpIR?Lg+Sfvi4pP<s647Vg<DcayVG~N}6EJ{35Z|L{*|^Pu}tr`*~&-Vj~_CARZ0O+x<E)v72DYmSCT!?^!obfov=so2RmMcEa1RS1?gMM_~cfoF&o*H)ww_tKVbKDQv?fCc;Q(NKEZ9NMH-%MM)&lD|_~rlfmN7SL)M*l@{^Vk2R|3Uir)`>XlU>cQ&pqreZo+K_G%arc^x092Ui!(R)Zbi~5)ddq>hB9?%p6U!G0l=c$J;TGCf$6lswyjt(k~$$PLhZJYM~<pY#^Pq*Y}a?d;eW|0oNs`ddk;^%dT7mn^sy@JeOADxpG;V+``3z(<m2e@0T=$QMlXSHB7nG=f+x@N$6C#5M28i(uJ&3-<CP?I+k<)li&9sB&d>`gZq3r{21v)D`8ciaVlOth#i2P0G&EY(Z&*~*hR6<2b|5)*4rOxk!(h`eM0Ad_pGCi^4#bc0zFLcMV?o4bP;1+|x%8ErPzZL>3y^E*!~FXU$({xW@LQK|N=*_aQ7<}tdxH!nJ%Kk4I*s`auci-?P^B5cRM4DU6MA@8)ICpW`vXw#K8!Sp8f_0puBM(0@o5CQaTBs(61*R^~OGbhIC&Nq$^8;L9$|4L#8xadiU<}8eF+UJ*JCJg?}Log-Gq}>1#<Op>0Q#<zxnDC&h@?nd4^vP6Y(HPaskGWNdCPxV_0T=9{-NHZ0u??4ZP(N9}XG8cZDScQwu=t*KubDM_=*)W-fpQX${cq~E>PrK{TM;7_I_=gLsMYhthHwZ0^EJdc1Rr7xElZoX(#j~YSU&^18uN;AYt)_$Tw%Qt>9gNgq}4P%B=Ma+e<p}DTgAwf6bSq9w8F?wg_4rL$!gIO=|||eFpDtk&@<#t5^@T^INpygjW_=B*-l8wYRZtwPY_sjM_CYI@ju7|hg}GP0LUnkh(~0C&4ZlTy%sN-6MF5i6Y0(ZUcPXM5pHwo!^FQZ&6zP!hz@^4B{#{{yO6|slj<QC$wYXY-WYpP*N;KXE4Lt$TbB8HfEVr=T>`u#)AMMMVlg2#`^X7caO^7#H(OSSJ>*1nSyFh8f**sLaGyX`q2rX^;tmh$g*Mi+nh|+4NsYig7iCuA4U58*20e#ibspfE1WhX$Thz|xsJ{ukw=mR+j2U3}(K00cOR%=qjstlK^I=#L*(CzcihX2Y_#w^(Xpe2v)QQu3r{d`SWABO@_EljvWAtpUGf-7(6oVEKeqmn@HSA>O<Fgv~&`Xg6pI8FH@8CX7h{@Pbj^U|HWPg7}1sq2?^_sAy`6NjL#mDG(+j}tCD~B*-rx`3c8l}=KZlH8$q9qq$d9Y`ThK3V4e-^?NIRUCbmr-<PoNl@!%+R|W>X-NKjY^SIC^q-SR-&O7RS7izJb94vQt@s_(p6%n8o%Q%Josnqfj6Bs+E=X>{5u*tU$mA?+@x=Hl^!}f<ydH9^UT%<*K2!bv3H-bO`^VeX%t=O$YA2pK}32({i4qU5<cDC3^D~1+)ePP>?omihOrrDo-W>pj21h>t}CIhf6@OY-8h(_IPse3TC_O#XdeXd@w8*B5rieLs&kfS4~}OIy1NnDcq1GjQ7@g7x_f(9zLhLk?+ob390wpa3g$3?@}G7df}|OF#NB67>}EdSWD<yU+Qjk({!)=D*mjZWgv^&B<v;V{fE-k8-d*Tcvw%`;(9Or>OKCdI`GSgTrx81==2Ws(CTLbeiK;_Ej8qaiw#vg!uL(Dup-MI0^B%RhdKhUoCQj<CDczi`Y&QY44{IN-k92W*`@y?C)jh^}*64w{VhI|bsttdIonrh*@tMT^{1ll9x#BsIM3O9jupuXc138=uN)a_qYCiQ!dB4DdmgN=ovx2kAC7hXuuHo>eV%f(AXH7ccpBK@M{Drf9NN7KiVI%g92H>pFD6@UQ8BUG~+7SW~#I=g-2kE}Oy1at_9+`{>`@v6$4MlbHYB*qYCaYqF`E0Wf6Ke>2VL^$XHNfivv5BX<t0!VGQoX)Bn#TUYbQB5bNp#))PY>~NykzAM76J{?O9!qshT5DPU0$}mx=pcxVKe~;MTDjx-)^LVCf67oyNQfms9VaQh_Y!T2>=jhK#q@&)P<?Wye6OQgz+dE20Cj9D^k~?&o51>1~OyhiDr`O-bHbWA(2h`Z`<T64}03jhuM1kvVG(nF}CDAgU3xzj+Vd>)r#Ytt8I5<gz(m|uEY7^o&St}i5&-uthA73qOl=-+J}YtpfIgF-9dO~q=hgqipZUE;vRE~n5}zYOF33g=8lsLFgbANE2;T>nFAVT%pc*WeOSUk(~7Cw!|{ot=8?)kLrm&@CP4%RyL#c&>B_DqwpW94MdO<ZVTIL6N#=|6$DHC?W8C;(&jJY0CH%Iikm!_JJz_np<+K+H1Dr$mB>Gb(29U)2jWieB#)n3o!GF8$a|+Ll9-f@M3fZVv2s2Lv$7X#Lo}g5q32K_1R`i7B;qEg!g=TOzA~ryDt=tZI8UVvWAIA-yK_Eo<r_-+fEcW~39Nr)-D~MHN11hYMIns=JFO2f9osgy7JCM9IZlV)<kRk=CYxE-n_|~&8D01p-n1w_~X9ePvz4SM*DVO<>W@mj?M;pe?J=X{Mqv5B6?jC^Jo<k~u#dy7dzIwmy>rvFfSt9_z;8H9A7+kpH%^S(|l_D)jPZ2v&_ZR77!41uCF@ipyiiC$n07v)~$3Gg%JTUY72DF(xN<`_gUY)uwxi#R$Gv%3L&ZG|fp!`+Vn1_zD;yRn&Ht0Y9>tQe^CP7Gq-MHeh0Is;Uk(seH><AB**ShfKCCw_}p=*a{qw`rnfCiq|!&xJSECfP|2D>(~pOh$Ql9#4FkO1N;9^%!93Pd-h$x-||+Z5^w*q&3Gccw=6e2&cDCpGY?$MrOe#kP3#(rq<~!qI(ABcw^}v(DWh$hFV3alf-<k~w%VGW#U6Md2PHR<OEg=F*U+PFR@lKpX&WDDn)aA8<5=#6fqOAPHt=slX>cWD_{*BTCZiCe!215MC-nUW5D3#%7x2+-LPPPZ!<mbrudpo-HRid%025M}d=K^C(!(&n%SmY}aoY$%AdIk#kLYbm#(>5JwLA?6crPOT<*DmTgZ28eNDyBi%<IckutpIqDh+!P#pwS(iw@1l1)4V=g21r^(-h2=gx$_0a54Zs_v8ubziDahP`To`9VLgEgVxoA+;%ZU{q{`7}`^(d#S-EMsgi*Tm4Z(Mj7;*Nk#$GC4}%PQWUo*_VVcEx#g`=U_b)yy(@7JnP}yl%Q982^B?(X5~qPd~Y^)5~$0ARI*cQ7Og#i+TbW5>}>Bu?Q@&Q?DJF;j3s?I_!z{D-`hoP#^a_|AlexXAoFRuqKUydD7u;OQs=B3=gz6Mv#89=3pyED^C3yX-Ym~aPgJPauy>C&qOj!~SO}o^sJUorc4Md`G?9J*Lx`LyzDTK5`HvhA@~5mM&B$bvAX|a5_Kmv)czffs<TxlRJCcXAC)GY_t`{Som;D!xUU&j7L2LIbiin#ewAAlUR_ko>f6v6%Ep(s?asZXAYQbH&1+W1`pZWFPX;st_le~en1WQ(7hwGvO+)cTuS)?=U$Yc)C91!g(;;47*Js$S@_MHI?E-C}0u|Q03z>O#{7}?Zy4~h^@8F!zv|9&?{kN=8KpOTqF3)CLWybCICvc_N{4+D_>gh(QS`5hK{p`#}b;20>5Am1YAMKUMN!DSfmqwXus;sDty)1uIvOH1;<YVXPdnnajgHm(5axrl312?NT|Ygbzz5;)<Y0Mt_435_6IUYlgESGNxuX_dlXYk*{#7lM3qIwG%of{UC_z~QGI8%9<#QmsL03rtU!n|$B=aZZV$6^lw<DDC8IcAk_#e&FrS=MEAF>BO{8ZhWWDM`lCZX{9LUT1Q??#E^YN$vrdCjRNS#WNmF8M^dE$16E-Zy0z`2=sMWB2FMo#Kwoi(?>wk;lu*`D<Ch{GYS+mNMSPuolpgY4j^eH~)&hef&MH(s*htCB_blFM=P<J8xUd2eVJ`Z-EMzPicSa0mKIZT4`06<}O@0^Y#BXc2F8Pr(edzC~RnP0pK7a7S(gr=cD~a(nz`hd7?3K_`XAXq-@-JZ}Uo?SAFYo4~VAEe=KN7Q8Ss)x@LsIZbon}5*#Me8NXmxbY-|F%wxU6ktae=6%-V2brUBdUq&S%8QUT~z;OISMIIwss7`wXvV<xJ^t&wppKfw~@_ry-sWuLtrIsZX-ng4b+~Z2sW*zN;n(j+~*6Sx+C%?_(_~$td}hyav5q<=si~75H~T88C@AIeEr&XG0kY{b9{h91ogCL#hWhCo}6bUIpCX>+Z>?lIumC%5O86ZBQP#C2vj1%&e=C7rRY*26zpa!d;2AMcvV~|J8$+zM~vR9Io(UoG1>h;;e@_C=Y-bG%Qy*MQ^fZ$%ch57RqQ0ce2@er}BzmS;9w-L1HvI3_S_~GGLL2(V4qVAn~-%NU@{cX?{cH>e_;yaOH%>o|C*rZSEHsDQW}K9ZanDv|gdlyEcNxA%H-<*j@mtdJT9CszRN)6tHtt*$)9fXo-mtu3#mc=seOe36aM|t0ZkIQkQoaUOp4Dpdtq(S(=I2dFSf9B2x>`;GGCGtsUOiUQymE(*5pp%fH%@Dk1D_R?fnSRm8&%8Kvh6J!XruVRLpYh0?a~!|^);S0tbPH$~}$jk>)@Ymd1!<DOSb`|LcB6ukMm5>ypX${TU_i}273=F|iII<i{8A~F+znv{t!(cA_4n-gi=HIJASAO3jET&p$#@vgi-swLTPh4jtZNio95e7!Vb;ty|`-ukowRt80c3>o)_io#ZUAmI{bf+qxtNOONaFx?HqC>$S85|=CcGC|c(8Z}}olG>;yqMA;7*cn~8IDL{cxGwptrFiB4hOl=IfWE(ynGngBQ}W{BZ^FFL1EYyt#5wL>@Y3)8!zF5t!DI(c&DCO&sz}2*44P3xZX?9(-y;woYz0~s<&Ywj@Ht=)LUtlnwzIbz4~4^IU{j+S0$AnsdLQcNHA3W<w@f&@5$A=Id}*Hy2$46Z=i9FUM{;G6ER34eBwV~W{y<oEV<Cs#NL=cgbtrxQBy)^Lt6oE`9VEwr*gbVB*6QxKt`A6xbJA4SNl7n~(a_PE$yVHG9{|f-mGNi%DXh(9C48WEat5%gl0XT|Pm<}VKVso6dTr4ECeIV^6n#W;m)Ph3vUGW4;(Y!15Rys67JXP0%V>CZO?nNCl0n&j*(usp!C|vyR9T!QiJ8wv9_@=z0Tp}m6mqA9wS}u@yVj%EjbLU}OIS6JN)%H<l_bq`)OK<X-H<a|BZzjunQeubtyHDJYc+p$ikuxr*5AdcQaON{cPUO7)dMv??=%RxzbcozvdrF?_WIuW&MY8&Ia^9FZ1o>flhzHV)U_DYdFsV1WI<6@qedM?u!In}2386N_=Gu$=$PSbKKVMGMB2eh(@rvxNdZ5LG=k4qZG)|vN)D@IZs8Kk-!a)wV$odH&vHRFwGsjvTIV*Y<!$<~X`6hlsr@EKl7`h|e_BX@dOA>xRA3qQL4@@jH5K&Dv->BI5DFHhVhw(!5~HMgD^R@;iI}te4iw4ToZB6{TTP%<^)^tm%d2WgXKxxT*UpK$9S(*d#Jus#sz^=*1e2V708+B^sjx9|pBmZ+2Z1ss2Ibv(pNDCRP4O#;T3R|Se0q{bjLmoWIDHCcD+yFU&_#Lh&hAHy8lzf~3}fBN-=X!$P=(|2AhuAu!c|{Qb9Kt=!Yg_11TJhj1TSvsEQ{cq5wlxq@3GJNNt(maU&HXs^G>}60tQC6ZTO9CQiGIjlt`j@l3-bK&mJ9cGd8fCqU9}q)8R0!VCDyju7?g2VMIjT+=U+kYQa9?XM=+7IpGlLHo$x9K5_GYG@|#^f2q8KNJpvSN7*9AMq>lGVD<_zAwNllClkudxP!(!v77}>hgtxLc|akALFRY1YhWvWVHp^C!D-XbCxilASPmCxIa_;Sx(nkTMj?I}RNklXVal6ai?mCp6~$1Xi0WadheaOl3=M&Sb%$TL>U{WRNAZ{4*RRd~Lq;u%pzee+Z~aUx#@k2znmArCPRx^E;S(ZhUz4<(bMH4ypa3`>*Xy;6H3C$15J7^lz~>K&w)?=FdDn!ds7?=D97hnQ?%s2f@fiNHi~My@N#_;BbTsaRxiqD%aXogH`-=1~p~cQ@Tw_Ap7v_t&xQ-q&;b4%UFMl(9JQWO_<;}o${}yMVc|%Nm&K!%1lH@PM25<)2&N1dh*4K-|XjEHhxbe_!*d?j{Fs84s)Ve4l{!u&93m_{d0ZyQ6Q^MfGl<|XzMooyMd%U=wTLe<tf!jpU;^B$hN)I7^>|$N#0CA6AoQiS&egXhy&}{X(PdwN(AtIBrA~Kb5-uI9@q-0u-!ZFESPwb2Ovs;TtRDP#gohDb8g~s0DRkM!1DIT_n!-%8e--NGDsab>s(c>&0LrTIX<_IF;kPd7aO7JLWAI`As%<!VY8uu0)bvQ5xx>3dyYxcA*!dO!QbQ-m`k-Iu^x#*-`82||9MFWdq820dvzGu`+HzyDuopuCw&gw><JPKf>MMFO^RvzhFj-DoJeRvA!#Vj`1Ay*=LF|~?g=jbZ{<^OM%8#6j5$6&!u{SOYyd2jv)iS<oX`hh_5m6Xb>cSI3K5dOgN5}*~jx2EwYPJN)shl|b1bh!BpgK}+jTehoUThLHfWISgde7ZQF8NqxH>Tk_A8|9cHmH+yD=h;^=`w$BNsp|*yt4HGN#8H)rDxuYKd*Jkdv!L1X^x?lb)M{HV9y~{NU?!pm=pM)5v)WM(wJV*z?fF3|0(N2btT!<lt8{H~sIge=A%n(<CAp1C&$3JqMd7ueZ8C8P6+7hez|x965c~R_WsF1;J`(Xwc52y027bVZ1-RU(mSGJBh#38_U$!qloP&iFg5DVZ5?Ag{a3o%g1X;Z}oP-E=et4g<ocnKg`?mLpVWY`oEs_tSEN4-lk%ey#-n613nEW6dtgy3_snrYa!ik=&Y7&yRl8wGc3|}M>R2<u02_{Tk_^iXaa28DNR3%_{TCoCPWJU`n>)1TWC(>Z-)Y1I$_R_Mt&d%~EHr6|vlo&&f>;-RCm2A91saeso@|BR*W{4LK5~J(-P_W#45<PUJR&v-qxMD1j<25VwJXB1}qJPqJ#jQYIVINs4^efcjg6(WPfVyxHA`a|;Ujo%W5wA&D#f1vLLCo<_NW^g=$X)Spf@|`ziZ6nVf{MXOPm~;w*E8@_cjgYEWU_*(f#!ka1djSj?hZR-9>7xoIm)j#mlA@5d3hj{&w$@g`~2W*QYLTq>|rTSO3jF^&%JcY2aZQs7PnDKz#%&=>M}cusfkypR`vs^_l%PO0bQQ5rq7^@ch<ltt{bD1Vr0|C%Dar56aZz&gj^rgZVkW-Tp4yuIqcC?1B!VGzPN1-J9HNS?D0{3+DFD_Pt6k#G_Qi@CSh2h6(2lc(rYNvzT}wNt$%3mXaSlOSD_7<xr~8bKd{DdccZh!(AzlFqNqY6O@%_wsVB1cPCYX~Xn~VYFjbwX%Y#_m)lWHuy@k!)mDA`fsP1<7$f&&;4>7|tIjWNhnu@_1qiB*fF0is>jY3KErKSfEcIyOhoWxlXG=Z@;!0BH#|EVG$+-)!E*zY?|vx8ZSg0e#65}`MTzh;M+M~n$zSJ(vuB9Ru3?f(o#6_LM!ZdA=C60Sq-;O$=az&R#y)l2>BpU|R>^&T&n5wOBFI^H`HS76v=8}^Ka8oDbne`!V;tAdCK(?^jfP`w~OV?ON~yel5vG{g|~EJh;YN<PWK9hVyE5<0LWQ;R3~80W=(_?~k@an|ft=U3d5TmPnq$Uo?9KN<<rp@)Z?JbO7qRbHeJF-9R?KiiDD<*#=TST8%#;SJoq9W7=Ds(&HRTaHPIYPgUm$wb3_`^&F569`rJw<m5rE6L=pU}EkC?jue{pZ@kGv?29QhM8qeUgXD$i~4W=lI*1&(4x#QN$Q+E30KiPBMx=MrzmiocODhb<!d=6)oxG8MV|M-L9yP<CC6E#ieM+PesDoYr~C;I*y-Syx<GR7Q4J!knrAtBH}0_r=+LEWS(vs%^62(vx2t@7y^!4soa94S^)4`+9i+)q{Qq>bjZEQ$muQ@+NniQF(#7LT!V<mEq|A}3O)y3E6dW*vL>#MmY4ZAfBR1L>#Fda8keV%G!&M&Uwc}6Ah0dEgBS*QxowsUN-%>bLG&ya8W>5-OkJ_U;<X{5Cj0mQHz3H|I>)mq@$+Mr8Tm>dm<lTNWQXLqY9l6+f?`0+%Pvw-4Xo&!h>4Yy1`z~@bh5Ozf&kV%kojXwJqKqeoS)HcUmusYlpXE#gZulH22$klXE9ehyqoci@lC&N?2g%)8{tCD@MsZmay_mxs9|twY*@sj=khb-uCfMx!Caek@Y70ycK9KgGLkwOdsy2_4-G0!08h=KPu(%(Vs5Iauprxy&^;Fslvwk#H=1izm?*yV$P3#Y2CecSmdFR=kK+EqlVZsmyb>>8_4JWH@S)pY&n7WGKXu*ip4*Tl#fov!uKPRmB+JcG?3J>V84?lxFjN)?pL-oX#255#YuX0k8xOX(PY4y!sTXnh|k=HLWFo4Gn4P_Xv5yf=F3}TU2psYZI1xtM#Lf~AcOJMgezh@$gJeqyRXO7$oG}J@3_TknfCJZ08`)tm1cky{%91_M#6-Finn3R*4HTNdlMKe(LXc&{|IWJ&EQ#hF+hu9=9tN>P&R4}IY?(D|sZjK6cIHwT6_ase?OJT^3n6n#=xNA74wBheg@Rmh-fLl|qcw{?l^QFk#Nt=7;IdY2U-H6go&h7%7ILS!kaFXW35)(P^y&$IN#rI1QghNb<IiA)9#A8JVtAwX&VW`+ARhYjtdB^@0^{I-4Q<!+H04pnM1_%f{g`VC))dN7-8ajhc6Wn)PU(Q!pyr4it6OKveOf=)pO?2|sMY_NbpH|S_vCzn`4&np?`7tm8C$x9|f^xYjuQA7I(j3@H9y{8<PV52W4b4oMP3#I?Rjl-P6nWSwu`9yJCN)8(|I^i(CMJ$-OL!~2ghqf}cR2zC5}L3EY_a;6@x@78{r=S80g#k=@(eLF7MZ1|s&gsK);82tW4uWdlVTQ~6k`c<YOXpCb4bly1V+<YV|x)Eq7Gqb5kjz5w^Y#sb0KqUUXnb0)E2F~fa~cQ64Vt0WfIr>I-6MHPVi#hTH|49U5PTLuImM2{5nin(BWx!3H;m@^QF9Hgn6!F=Nwp+hjA5VZ`M-#!y$BGt+p%~DR5JJF%p6d(%3I3{V#MF$l7tD_{0@@p@q2jNvU#oCQ<$5#z6rIAIwyjDEUwYUuy;L9%cW~`hL_Xj|^N*4O@ND;CHng4hs0-8+TJL+KQsjEZ0?xSp|#Q&FK!S^nh!W-hG#1(MfkH1;Us9ro%7;pDxYxJ-~rUL4Im(I_O33f1&1?7POFiHOU>jh`Worpo`SGfrhP&P~ij?nndtCmp!3Rzj%WyD9C{${k#6>e=E-;C9i)JS`QPYt(qIl7)a5G78m#3a2iDmecwA=C{u5y%7bl-hL=nOQH*cKU=u_{Kyr4%$gBSQiULeh(l<UTPLxZwX1RGLhJr5G*Olpj3j12s<?5&%_!v?A;kE;i@qAN<)>ft!A>WIyDQ~&1F?PzCL~AyD8@ALRjUAHHYj@sn`pPP4N@*8rz|+OvJMgRzL-P$u`5OU-YZ=-M(rv#sUqr$3>z|J=CDC7RXOTM0Pvj}mdPg2=FdAQ4J15}=*p}%5o$?`$*w#$LVnr7Chh_09VFz6K0KKRGyXU%9?J8Y~@AA$7(Jn6DKB8C_DVs_E+x?8xx|#s*wo;DeQVVEl(a&Z`D(?xgVc?g!1P*1vcflIDxMk=x$P=FCb-`eM_mX~n<0L|&j~Br;{vAq{H+Ay{W18!sdw2@{znhbeN9FLj|4|bOWf`|HLi8<;xBb?+y#%v8o4us_xWxoWgzAGEZ*cTrwLaZ)qP^@X<;A1(gRQmXDW!t_Vh62*$nD|!Aj&;;fCceNPdV32nnS>!ph$RXn<jj28f1SfET^=Ixuh!s6LXlDHE4`td!M#k3|>7kCsj!)1lk7|vy?yA?3JlcejGysx;d|I4~j|Pxw_2~3aE9A>;*co*vCP>YlpC2a3j&mIxa-l5X^ax`qMG34|dJqtl9v}-bzwo6<5UQaB+ahGVlHh!U(Zrvvqt8lrii<dnL`|O0zEfAX?Ok#i{DR+i{fD*@riM6thl?zC<*2Uu9o0RemBte8DFQpzFF+gFZCk*9uwh7OI*~n_#8iPD5DmO>Ee^W%JanSi8X3GbuJWrShIb=$N^+y2vBR@*ajj8&Ji@I&<jzU9}2WT*`wU$|AoUQ~z^|(k`5vzAi%~;%w1f&3;~)v&G){&x+89TdCKUWwAdT-WoC_%kAB91q`Gih%L!o)zK#<^WmX-kn{ltOOw0}?mo)qLV4G5J4(wDk>>PSZ7~#ix|C%ZS?<&S_?P}a9sOo_qd8WVeY(ki!evSo{fC{(5N#?$F(6#v?qoRnh$utZTJs~y^iPjDKepgAS^q~#w8{oFf&P>+pvs)5*}Ny0^k((zVo)|#kdAp~Sw+_^U;WK3RxP-60NCF?>+Es*VR`al?E>4wv;i`|TJN+LLhlKRA#I)u-Ey$Ir4&bwNO#;voI2I|`sQdNklK<q1QM@NC*q$WJt(De!u9@ez=@R+!rFqYoT83aK)kYYfkqh~*!$Ab$y80+hK|n$vuA9Wfm`^&V-Zt_^vt9N<ZXRNZ)qi}TebZsfa?4A_024j#DKmu87ZWHu8N)^jv-dDdj8Tm5Gm`D5<Xe|^e3syn2IhClgRkUAY;s+GX9f&TYWQws!4`Yg4uqX@0<2vJ-%>|zE$edSEW@VdZt*^ed(QWi}&m4?uaVB=?9BO?hN~OJ$);uOrN3$U9UbAI$ove+Jz=ip>W?b8T)2}GM(!&Y?>v%wP&CRV`)F$XND*XI;D!LX|Xhqw}XvBeD<!95(!zbo*sjQOWAoC*vXiYt`^Vp?!J_s@7>=+aL%cm#u_Heloq1%ERQvt4lm4&(Av9YsV2LfE#@7Vtw(~A6&jVN70nq2ZxxeptDl`m>3E(?)8_@)LY4h&I~-Ut3nH?gqcfC4%=*q&`HOHD`WOOF+rONiYXGPFGCX!S)0rKxo@FrhXs<7C(frH@RL^b8)IfAa6(S`JRp+kc5HIL$HJ<5yT;UlXFyodeH}!`9r^NIDxr_T3cX0~k6`_$+jr%eb9`J;t^{xDG-qlyRgm-sJMC*^zJ*CO;+LQgBQubL|W)8Wizbb$2;wg7v7pKFP+bF>#(DLtiu{wSR4%G^$1K97gdRuYY+Nq1IB5O`8R<|mCY<3V7a;xmWpZ3cJ54t&n^bYjM@hyI(t*!cOJlE@nSViGTfbGE$oPue{5WVmjNAgsP0S_G#L#@}t_hb{5@8cx@gVHK-OFZ$AyN7B(mltpWkiLtRm(TEn>QMF!REvy#tYb<K|432BJj*_jP}h#E_4!TrxX9SkPS~Xd1V8SYa_LA>?yVE!6O4r+%SMc9d0kMe5dhp<dT7xs80IifIGUb*tU@O<Hlao&W*7v0p^({2iWHUAu6(7|j~YVF2b{?3%@lJVanAZ@sZ{KpidTO*d*`+o7s5r*yKdfyqt7ZsA&%n<H|IHYx8i2eH>0DEyA)RRI`TfCy3?f0#ZAW|v~;FE(TMJKw8Y&Gr$&0wh63qhf}1XK^T7F91|M@0>}{a`30EK*OQd%0KUkXi4N9V?YP?G^KI!tLT`c9WbTjYXa9v2v`m%~S+O8?ickY(R@kB@gq0#JS2>QDE-J|mBhzGz<Ef(ZNNq>2D-#lI9(ZkF_NpnbmO=mZ@<uG4%Kyruhl`~7MLdwW&GN_s@Q}Ih<-A#D}r>tdY*FlaiuhKAs-Mu`m9h%a`*uO9d=?R58&SVqP;HxY8uxtzlD}t>qrq@n#9_je*+k3rU@6YL4%ZH+;NM&*`(6%+BL@#uzW}`#*E2tfJpgS{haht+_@<=;t$~>B?dn=RkI&TS=P)P5vXr=Qij~&BAmG3B`Pq2oRi`~(LTTi26@S$7zYpGXz)xiZwOIHYz!?!v(DNPfHYca7P6HoVW1F(VEr<<qV(ottW9%r6=hFFw((GN9Dfhz-8Hgj6<^%_H^_{safbl;2NvO1Btq1Bc4PK`}!zSCN{SGRfq;*2MKwHU8<(*qO)iVRm9bsD}_9Z8K(gwCW56Z?)9!)#`=wo@XvG%kvd;HkQp+4->?UhaRq*r~OTU^ItjR~f@#qDp}Tr^0m+H%<xhftkZ<2-SrNE<HhkWL6*+>FYne8rv=@!jHG|e?fftz@w;EbJ5oBcv3t?^IWR8A*6W-@wI7vg&~Lk`GeQPCf<iW<z6BvyRY%2uEs9a>{a!Hk<G2y)<J1S)9aX7QcBrB)2-Mri(U}};quO^W~)<L2IlnE<w;pLLNHVrRlkOMI+6italCK?PCs>BwV?`nkKfu6Mf!rEV7rwqhGKRYf80psP=+h4hOW<6E@ksAJ-?#08jC<DGPr0>#%x1sqzOB$!7`b#B8Fg69Uz0HAUUZZXCfE6xXPqRR2@sG^4w8$D~Y7O24+0`C5vWZ!Ok8<`#wdCz8C1gLX1K+re8$Y$v(m!S#<6Ofqb~BKVVZ~dLWzE_+pbe+;&&@2o`nawL1$W*rXIeuQt{H=Iy6=wzl7htPsD4)-?ZO%<aS7t0Fs;t_*RZ5E|-VsmCDDjxbuvL->23jQ4^$sWtN`!_e&V&O2LZB<aqpJ9=5WX0-87l{J-34wLM&CN>I`MQ2-jGnO}ZJ@<`ofE8uf1?lS7yY`(0*c7$T=c=?MwDJY4B$x83U)^2GCflM;Ci8}~7Oq;=+gtmSC)#8?ZL(oonoZe%r@8SKp1>jgTaTWV2CqOmAq^0Qh}7`ka5yo?Yo05yaJkUcYIB>vw!4xGdGx{!P>q2|`YJ{j=obK)->Yc$&-57X*0Qiviv6stOBYXf?Vv0$qhulNh!&N!J}}PI>d*`(C6Sdqx-9A_9-`VWHhtg8T0oY~Ivv9kuEn6y_xT&K7>=V&<4y(#`zyF!JPS0zT6=_Vhp;h~w9+$MXcpqpk*jW~vFs}j7nfn@TFl4NB^+z+Fy1I$&NZ+GBP&(IKpu8xXsSJ2-KPAN?s+1QP~3<fgh}ZNtkxO!2};O9V(`%*JZn}Lu#u-_IrrauZicMRO5SeewvdK1Q7JZ#G#LG9(wom=UJ2WH9aPkiVqDe1Mc(~_DZ27QvhsA;w))O-88<%|1dYTdmIu3sLv@K0R|);iUUa}M4b;~8vc(rMprMa4+Rr3?R>exyosV&{{nw51prgC$&%h@w9x0HsW)C4))~bhFNM%aOfWzQ4SND;|9Yzo}v%s`jd%;5Rim9Rfsy-~Rjo=lpBSIxV`cx;sON5wxyleVgkCA_f$BqoZ`?IJ&c?Gkv>aQ79W1YXqY-l`a^+vBB3q-0P@D4SMNvq&y@0GjZk(q9F3QwQ<=Ps>Z@2!H~evQ9Xdc->MpzH3)GmfF4!aMK5?Y^V`k?0ROalpwcHY-!VK-<lEi5iX{;3wMF!<+s?X+6RkAC@vif15D3lJr1r%iA038g)3tLrR>3i0A>7g@e10^w2h!+h@v}1VrOhrVq2ZE1B-o*_Ou0hNo<yr&XKw?o>{_vmHe<;c4`#e@*E8sPX2*3$vxh175f%pbfqEP3SN;!_1`*Wt4rq*B<j_X&T%?J=;N=oB3TL7Pk|SeadD|&&H`t`Y;&S>M&~D!nFxlI=5$cPU3_}ajxO*LU7c=fD&NZ6O%ftyzS%1HvNCMo|F~*u<k`!OWSNJv74M(`0DhejkeDXWu)8HZIrb_OwdEfcu#MCwK9rJu@ZG0j2p`swu9k0lTYJBtl7b_H^Io$W`yrjg1}`<P|BTw=F+GNNOxGinLv_Xnh`3KQA6UN-H(>pZp#M&2LLc^o3!2#2hsym;LyJWQ~&o-diE#|VOroQ2^VLhcCUcaqm;RLl9#s18SbjU#x%~|n<Gxz%{A?y9<$EE>Z!UxHg6fCW`1TnFcXEFFoY7^yFa0w6l{UxmL-w)BAKOon|6=LUBYL5FZIm7q_)QdG=FO!Li#ln5EyyLxTbwKMQfjD(MbR5(6)lFjdN(eam1Q2rXuWuDZy+pPBEWc?iM2-P;QH;Dn5)c3TkB9h71y9v`NG1oPx<+X!G>&DaYFCS?bg4fOt~|Y4J9(rfwiC7^lq^C#ac|*hu`6t%9{a)>fb)nFYZKMpq;)y0gmvi%Db9o*M3nh+aBg^x*5(MjfE5OJ_0jhEe*c5$&XS{Uc&xpEXM+O?kN_wT+~~BMFOF<4*2|?jIV8tpjw_&|L}BZAL;N+fZ4HVSei@8?hLapC;rO-GemxNzZFCvw3RHp@JF$-RL`>-%iYMr$BFw?iY1ohdG3Z(i*~0J>&smj}8eBrOKegX6b>VTA1u=?aK#UI+fZ{lGVTz;7;zqqG!pdX?8=U`{tor6$A)Kz#7pGBl$sBIc6YQ@-Xe2Bz(06NL80tfBLQLDVz7VtDKM<bl_^h57CgKpm?~Rybn>&9E~W|I6Gwei>Y!aG~F*D9n4E|li2iolSdnk)dgsIlpaCETWBEgEDcRmO0LxCa7)SNr;~LAyhH22h1K%wM#fM&>oYDE%7SUw1>XmL9#<1;;=vAO%r?a=oAgt2*&lK#TRy+)-pR5uaut72`3Fz@1i1(8xB@L}dXBsng7o3x)GPhc1C@0*_lJ2hrz(ZFo7HVonLtpp<9ga9gEN`q<H2m;(DAin^MG~O(@gauk}}c<p6UP*4xG2s*c<ss0Hw-4BlSZ!1z1B*TDNdiNUO5f^hclJg%sJ=2~ELH+9~NSup-07du_b-Qh<aNl}Z|c7}KY~@mtV)jq&CXuAaiZLTv#W)(ym3^`B5dZA}W1oSgNRj*@M6-0z)TVJ1G=X=i37Rlxaalj|cvECAT4p;CFX>7oPAA|JBip$^u=Ehm9!SgwnOp5P#fq|!!DDIn6c0;z1U%ZyP0IeY0$CI&7w@Bm}!G(;%2RjKeRt-e)KJq!B4iww`pGdX>4r3Wb}>a<7|uTm442c%<sH#9T~I~<{g7y@y4UaE6;vw1cl*J}Zex2Q@=z8+a73h~U8<r)#DkZ=w_Q$xeFwws3ls(tv5E4O>RjbfH5?N)uVQ$xu)+HAG+4^u?x7oJcM)HZ#+l=z-X2V+G8ELV-c<UBes-}AY{fy1^{BKxeY@UI;9liwcXHK*@MsB|$MiJU2&O0e8j<)4%RB4P;OS{qdTXPX^z?R|8;4e6b`=+q72$fvPN^IlmLWQ#uB3olXbx)z|~l*Imzo4H0vq%4GUB#2detFQlu-BFAu_en3MrUckdDjtkIqq7mL-XiF9Izdqe6Xzu@4t(Tasmf_hzJN<%?H=g>P!!)apIp^mcw2<ok(Y;5*}9gAo;=l<7m`EvZf+J25m%;^wxq~*_9#~e`@BM@p_f-H*<7m0o;kH`jYe=Jbd|Pg`{&;;)nswFF$KjuhIt*u=P693nUi;6HJiO#>0?n5_Edx^@?L^?Q%EakR|#z^{ry@ldgExt`a<G~m<RN#NqYN2^XQ(Lw!<P9Tjpk^P1+U3m)^5y9Z@4lmUP!OdX3#U{q&{M8%(a(N!p6LRG%O%&2g0;fpYhYYPL7NL+;R^kdc1bLJ?dw$;X6|;$RDxg8QF7$AkXn$z81GSH@K@opoDxKT5g&ol2P$boF|}NTfIk5h3fKX2Pzm;=k-cd)R2xt^a&>*{`<y6;A<q)agwyVimMn5f>ptBP%~7>XWW;4)Lq5xn8YIdK;O}`qXbNJ*ga+pRL|ll|V0BQNgg2!?Kw<0&nEBX7HZY#t?dS_sXIGoWpkO{EHs)`JJxGio;@sXMV_&I_x`?FE7^2#*l}qic??bCK8)X_nsGOPkqIJOwt5A*w4T`dF_FM)7etH&jZ-!OYTj}_@)RC_M2CPyfKf|vp}I?4dfP1B7P86BPQ@s`Z<4Aj4rS7X=2hCBkjL{V*~in-ot@f-Yk6m7(?AdW0-c2Cvc{#3~z2jcoT;E>M_-9=}INSpey+Mf3*F&(6X(}VIv)L;dXyJK-={cZk7V?@tM}m;N=AoH?6ThgRjGCB3K6PGk1dqUdmv&L$p&vcly|ccocQUWV`xErH%GClSKrDQyI7rrqJpVTz?ncGRJX*RRn>;j@_Y+`?4;2W04`&;-w7f-B+-e-?}k@!ZvPFOUSwkt*?U>fPDNMc;1d0jqx;P8)9E+^Xq6#x1$3Z#Pi-;i@3C>O~$B%$jV3kYpyG@nmWvTOXctVAHCqXf=&Y(m9p{<Wkpc|Y5b_4{MB3?V<i$I+iu^_*!Ut%qn*p<uZ<7XNqJ@KF4jv6`#y_CM4dBs4kSy1@;1^o5?x<PLn)6b@BQ$n88mQZsf0=Q`_jOJg|9{opbwU<rN0m{D?BDah50cALX3qY37`Gih_srrb&omWjO;IUWF$X*874N|`I%M49<eDd77j~Zjr1f(qf1xav{!lNH;m~_Yhic!woC50#)I?G1hfLDgV)=S!>K`QVN5%>r-Y0NwN0T>yGcs{L$~FZ9WEMI_S*>k3t(X;iMJVwx*xI~j2Zz~bS1m7LaGyD$}L1u!PkIw7{H=^bih4cASi4S+rQ0advFv;nyYHKneBEMvy+`usL^t-7QsD^)&o0+4J`)mcN&hm<BuFq?KV-9;)gh3N=b2&gyvSMoZY9ALX9YF5@34A4l?w5D7#SH-6H6K<yAK&KrHkQrMQG^bYsUGd(R!{9I~!MH`vtqOBKRvdQhk=YNtO-JFK-KLEx&8)_v?G2iuF4X>6#sfS@iG99--^V-@AMrOL~)x>ExTMZME~s>l|bIu}36Uj5-}GGwxoKsQaT&gR3&Le-5p4z!U#%%e2L8BU7DD&C0}U07(MumWFgdlHsUAt$A#^x#VSG9(1GoV8TB(Kh?S@MGalgQ8&_6Ynp!?Kvu@YXLsB-uQ^EUP4C;H6Q>6NjTRUz}8+w9N}KuKCTuuxs6l9+FehibyWIlA~x(-HwX_a;Y=MHb!JG{v-U0J^Pie#^C=P$h)5UvsrHt(R=a$RCD_uLV`nY7UwPLvF?^`S*9aqku%5NSt7dkWxQN(iA6`$la%GD*z_I0Gf3ec;68*}XT{BwS7G}J(EE~tcF3>4qRC;c#in#70sG6(MI<3XFQ`EhuSG1=WC?eb;%?Y)zrhQA%A;Mq+G&c0>%_pwrx@m!m+&GSbp7oo)+A^bmhw`r{COporQ<HHwme}YR)q=g&$+oi+P~C^{=M;ohZcq)&`2!2+wX?ReYgVm1j;M;7tj%A&U_LQa?@J2YPg<|);dYN2M6J2(z-k5JKT4(bX!!=I?CR(e<X<(w&0JoO{P1Ph*uZJoVD+D^%wY3<fYh6}oi2nS2B2+Fz)R<hZUqeG+ws?<2zwxGwmNY}9#}J+)0O&?2Fw9cYvX5v6m2Qdg9`+et!O8#iUQ8z4$-0z!8C&7zOtaT{(1YN2HM+|M`z7Fo1gd=3+ROE?LL^G&{MQbU#E(RgT`Rudg*0Gdxt|=M)jgHkqI7+?e*$02)^ksadXwg;}6vk$EpcUS(G6sU~^9jkPY8zQ0GTtiV`ufN0Uzy1^jPp1LLsFF2TCmbC#q%48dC=AAD9_?gAN3r--JeHeS8@N&B$vaqD#1aLA}fFrhl)NOtz$4Vb-+w<(Yav9D+YkBQ}P-}TI?6>?Hy;y4SEhi>KD_+{T4f&(SSwyBZaP+1@pl~F#01n-Vruv-za{y~7J#wd4l%8U)r3q1R~jo~@=ZVFPd{wP4NPRbtA3P?pQG}Ni_7OuJoo2f`UgFJKlbh5P5M;UUxI%Ta`uCw)4*%f*3nKE0hz*Y;%emQVdutn6M+%``$FhAZ*B`>&9AL_?#o{tGpQ3R<pRlJv18CKNpgE3kdEbm(8CZXnISdUeCKomwSUwZXIpuO4Y!Jc6x>nS~Sw0SDOsQnv<I0R#a6m1@4VQ>oAE=(RHjx4rVnhhJqkGm;76VPB(lkLrqX0U>06wEc$v$N)FYIKg-TIFx6Acz&ews*xWW{w^p5um^iZvFj*|NL<Jv3AqA&KTNMIi%v_U-@pJ58#DaXCel_AF^F~k}}09Ym`|sV20xO8&#@PlX11(7zX5FvfNtNS`D+>jmg94YB&Qxo9ueI+DKJ?0XFqb3C7ZxH8x}o67)wnF@ee-D%%gIHRysxjX#K)nr?q(G?rAGSUZjEmh|=QJ%CU_)9Mm2Db?Uz6@-u(BI{ps(VKZElat4$gaRPq7?`^##kb0LHy!SC_3N59VT;<3id;0T8|)1-$4vVo*oCl%m0J^y1#`J^;Q%ZrxuQ9h)~m?6kE`8mCr~0V6#vxx*A~K72BmCb)RxI7la+tc3BobgBQ{8LRFji+4#z?rtJ_pM2Z}?aLMj$}Mwk8ZVX1KRb7sx2O!3R+4brWUZNmtq2~cab4p|iSU~GGcoUU_d#WYq{3l~`e_=+bnRuo<1(?Sj6bSFMn^wCYer%c>51y1)Bu7mRtOXTjQU9S=swhs3h9v390%-5(<8#H)pKla#K9_2Rpv4y}9LURjSjErvW*U-Tjr<e_Dx@a2)g{RtT|I)Lz+=rbLSS7yvW9T(+!6iPGU3ozquYJtUZZad77nnv5M6#+_ZuQ|8$T4HnbYl@e48PNqS^N>v1|_txS^P>+J@{ex1O|%Kyd*`&Dx4hk6n;t*`ckY7-cMXipTooQme8XfE<GaGQ>i%xnP;&K7gj8Jz=}-3Uu?F|y8L$I+pNDJ#!|;$;ZyUxn|!{JBWz|~Wjl<6Ix0tal%L;V0ZwQ{>ghgl6h*fg6d!~$Pvuuj01fuY(O75B17#NV5zRun5v!N1d*P_NZl-t%dIaiJ0<@5I(-ZDjn#KluT492k@=Fc!sYFYINJxWBW#m(D`DcjeHW@w!{cS>)hODP|tI*w%%xLhS6{8OiE~Fc__&I6AGR8{@^5$A>?cc2{y9N=pb<-rTn=T9ENN$Qc$7#*o<iH$`9G0|>o>lXf$U#%b1%>95aTmQmkqPUzR&lrwXn2o`g@!Iuusp-W0aD?9orXpQ^@hZa&f0_chX65%fWg$hHeo?-GRIV&=v2ZM1QV-n2>79fr1~5_&L7^k%mViwG*P9_ZwG;Nmbc?ynb~Z@;R$9zKG!e7Cs_%Z5+BGAo>Lhx<QGTpU>4d=zQY{@eLl73z!oX78eylAV*#ivogqH0x>gD_0-TOIZzi|=mdKQs8%BB4qj9h5WYKqBkg#@iIf_%t;5C=SM)3e@qJbi%mcSp$KaOcH4#Hpz_W0AZ7GtgY%_@pxuB*PssfB=^Zk)zAmELpJkmKA$E}Bm2ugaaS2Ey`a=^akm<xNa8k_X*GD|IMO1}2Du>fym(MQsrV2koiB#$B>kI=*k~Z}t?$@`zs3LGWG6mEf!yobWXo&TdXu_AnFV#H@IYj!M%HJ3MLV9XAGpALQ(C32k)^=ha0!Mg_9(#;|Rw?bJ2(J|-~X{w27jbD=E(1S8)y(f<V0WJ!SK?Rvg=w+ei`nX-2@A#Dq`Ail~b*IDjJDy#qeY4eW!4Rf3pQxh`IFfjDC>eqae%_-k{jcP8}0oYZRXrRYobi_h*6jtzn6zk!U4h2P>0LnW>sf_p%jKh-eB&JN#pUtw4Stn6EMT2r?1}6M4BFpJ$v|0U<S$5WMX|5oD&1z1m>l%_24;0=g%+^Qs;7)w&nWD=lX0>^#M7I=kfz%X1x$m5~%vDGCQ-mW4(2`$hP+1Rx793Vc_EM68Y3PZV*nCe8t9%O(u8iZ2cJ3`m0Xok%ADm~M&5MT!I<gCSR8lrPRX1%8{gO7sC?Im%7;|0-{C6`^+_48@JqlJOoDrW(%`8<<yKA*{R7;JUgwCWiP*gI1AkjsrO}|-HFCxB3trDQb!aa)F!`Rl6IF)(Tr|dEG-{Zt4<nX--BBkeUWzORlLx(?IP@=J9KIkB`T_3!OIvp!FY)hbRtHoO)^djc{E6XHGrs#t4!7o7{n+N2-0USZ48Eu}N%GU`!ap9F(HNp7+M}^<u;+KAp4Z&0Q&g5Ug<j-#CoJb!iQOJO&#K}Ro>7`Y_kGE~YCPco=dYg%g=$j?WW-!qZeSzT;s+g7GnMnLTt@LNdC*w9x$c3-@*`O3)W1-&C+Z$P-6!lmh6_Ym=*xESim1dsFH%%cYAcVM7rfurIi2PtS1G4sjKg$pxsQe}EPMt53=Y!u);?$>NlH7q80%&(eU*r9$xGf7F^VrfcK0<G`Ghke^O*Ldtn@PF(2e6Nrt>ZVQO(Ei56*8Bk;G=VokDRJTxe)Lrr54m{t2?ItfI-<%9?K{Dk(DJMM_@gz9#SUc$wIs?{8ONO!YM8|+bk6b3tWFF?YioCQ!}P~xvj^kBzcZwroPmXg&x+BvGUmn&rAp(8t8Mi1$K2tRCVFNVV#X#xN=smuuUmBhZ=jjb=NUm>cdksywOG@g$7ahG&k2d^#h^ENGw%&19EfrCfRH5y}z2Lbo^1(#}M9f<UlpK<XdGOElK4aVZ`lexsTR6XaW38K;I@4g1m32DwJ1c9y+^qkgjcTr|4w9%!KDC|D%HE4yuFhh7JSmPya`Un0|nWti+ox`s6!Hcc%)UdNzDt*$S$57T&$#wJG<#X>hM?hw_>>jFeJmd={J(W5t5_9vc5I-?EqJY(*-uzLWvHNFy$wDA)dkc*MejmFazhdKE|(xzUcLgaEQfv?lQ`5lCTL%W0;&r&pBaUCNyvgQdW^i1FR(K`K#_8%sFsJ(xG#7X(9fPym#vK)*E)nyhz}1A44mim4HuOJ_%`Zl)z;_9wEfbGe;jeEi?;)D+1Zm>TF<eq=l@x1z>392RE+DISw7>ehd4>4EK<bU$0>nv~L*F*E+3?6qae27=7OC2e}5GF(E>x+4+g5UT{9)gl)n0i6ywS&FZH;A%&2jt0_47@DAUnfCVWIyKcLdtqPjjR9qUb!SNLJ;n@bf5PM(&y~@R0ke(monqC`a)IlVLJ&WK>}V*#dxrzVKrK?++6WQG(bPxFwB2s{?mC%{_P;?oy*G|U{V3G5<6WbbPR8^Gg914Ms;@#<hyl5E)34B!gGqcO(7oNjWZrjW7TCK9+`=FjTyu7Q0)ih~*g3nacD8Sb$<PPm`cTL~J+fkHiEy+Sim%q!-QF24wo*=T+_D{P?RH3@MP`Mg2?Op!OmwSw(vB6=Xx7sK5Qf35<hAM2u-~DcMFZSZ8foHv^BU*M!6AH#2TxA$7aMare{`qho2<`sTcr!s&y~op``fKi4b-+}=+z7RReh&yMB!juNF2u#Xi49u0lw7SSdISMQLGhnI-ROex4yu|ov}4oyO6UqZ$Fn?hml;j^3+mr>CU<H;Dgumx`!uWA*^7lI5b7dw+zZ)K_p{;Y;-LBAqp!!@}>NyVg_m7nPs1jec&&21U2C^%?2J!@v~T9FYR^H$;FcG${-r88rP&GG+p-YUZ%}nj1cXviqx|yV{Iv~YN43bu&*rQB=)Uv!0?1?af%gESJfuX6l2#vFdHqb%8ByUWZ37(q_iC9q~KpRQOFib*6Tc2`WCCqR0FA?)j$8hc4kgvaJ4X<JUI;kD6RCQcfE1`4Y*QV*tL`1)|}BV6fLgdvNm616Py6X7?)6Vpxba06})Jw+lrFKy?XIOBU@elB^+_y>$8|LCImrDjb>BMe~Pq}F(+)lb6x3FXrT@>IZ!_~+~JDrwJG1DwGeTyvMO|FR@2}a1Jr*2P>?obGuzsgfyZr}XMDwLi^gHiY~i)aQZ9!sya$52tRrI@bL&Rsdhs@?*%<$nH&F}P%0tL5fBdw6nRnYv9o?cEX|4^X37mV0{iAT(geat4!x}@mwqK!*UiH^U;AQ4u`w~RuD3r=mB(T!*0EpE?mMrOjPWD|tQA{-pOkcE92cLX+A(&(m47gj)UF{7(jqRkfjE?49Ij8A3#VmELssE_zC&d!fT&uEORGT~~Yqc;TUK}~$7_%FOBH~a%YyOb?cuW+ld>=3q*U3A}Bex1TE%dy4d~1Mt9EcW*s7>lj{|U=`WK+}QR$u)IsZjq^T3G?*2JN=ejnZFNrM`i_q+>mV036&ZfSJ0eDy<*YBzBAJJVa{4WAVt^&<#7g>ZE_)I3sQ;>sWVM4F4O~Jat74nba_<S!*+vow?ij8zbIq>WOp44cPByQ6gb_kdvwFatk$uV$+_L0q*WmPHl`{KUx!7M`X9o%{a%2MOTNzI0a}cbkJ}25wX`1Q8aWyFAWeg*t><OAIdg2j(R<T-6R6`<sMkr)5N&@+`<hyfNpw6?$yBeCA$z=bK+oW;AIreqv4Pj?jD_&wDjnMt}Kb&oND1&q{?&Uy2X~D*K6)U$TvyiLl(!%Wa%cNsY33Drs@AnE9YB(evZ6+$R<xf>*fqP)u>Y?gS78ucdka2c0JVKr#mYSu}AcIVm%fNeo%ywr@^34@<&JUHGHvx7fE>DekHH307Q)eX)@4cGy9v#j>dK}Cb^}o8ALAw1*ARz4nWjV(1n^Yyt~*+;7M*Y)oieg7j$F9eS5lL8~-#(jpT{`ppWZ98HbLZPg<Y~>3`J3MZ7;f%6s^24`H=u1P&l8+Xbb=<AEdqeT|Ou#yqI6tQIhpbu%Cn)&yg*c~(A`t$X#cDi<xbtNA9StvvPFIWV6o<m^_OClZ9E=M9$u(Kl>{`%Kxi4%i9hlbfx$jOJuuabZ3oXu=tM13vHiy>E+bX<tXD>cb|7sKxR6WIN;>zHsDl(t~O$K@<u!0xXxB7SJj=_5J&R3RuH|d?TGw+wU3mFooK~Ee+!6=WI|!j<wZ=+M4p(EQk;!qeHBdi2)Al5iZ}sWp7%&Tg0d=|5VN~7<C6AZNq@8Zk%Y-+uT5jopA;~q4XP2iFarlO!ho%I+mIYogK+`H~N#|6>j=don;Lcqj4Iea%@y72;bOex{LDI(zjb^D_|88J7KAB?gR&ZD&5ryM)MmS9+Eu1QQzg0xyX+`(FVG5$YiV!PAH{Kbf(Sp-uKLB<_rr^TG_9rVhcKKh@OJ64*F>T)uxQ}fu3XRkZSN4?6v)~dzSZ=J=nz!kU55pZUxjoKAR=GuIXmz){Ku%eScc{)}T<|?Omfe9^8~KI&IQ@YRSKpsZD=jr^|44kQ=eOlXT$}<n?X$<dzNnkO3!S<%Rd?;O@RliQj3jZL#SEVJ_0@+>8(owRUN~r0qsZuJM@4urE;Gdv!qUuBAMrCrGPkhuU@JXFkH7maf7a1j(4Ne#ZfhTn8n2g@VJCbnKCr`(FA1=&S9czj@4uDE&LZ5K@siRWWBp$1gaZO2k#oT3n;(S-%{GPcUg{nzU*myd*Ki#~QoyOtww~wm82W{nFY^1xGp#=GS6&0x~=jmtjr4P>fLWDR}bMSDtD8yOanpyBK;_7WqrXX%+H}9vP0fN!On80`NZ8O>h)#QYS?7TxE;8J$>$&)*QYOR8$Uyc-6JMyuK}-FJBx*N++xiS%dx1f^el8ux~D5l7ouF<b)c$x#zK2oj1^&Q`Coy{5^Jt*`jXE(*vG+kUnC-oyCY!T8>It7z@5V1!wE*nH0Kl8vmLFzJKfxvS!(15D&5u7AITT2k&IpV1meZpeZ|OVxUoQ6v)tra~bw%dImM6QeS3U!&s*iQhdi-7ECh``-DpG-he-Zz;TdkLir*qxC;7Q%~mS)N1Ev8w_^lHuxIIR6LH`nL6WTvTJWQ~StTGu+`3Rv1U^8VyOXfBYA}JY&%Da7^d7qV_cFLK9Cw>m>UwQNX)SG;eUTo!^8asYL=-1dvi}_C(4KM+<ZL%;i~-x~HqcH4)YmY`YuDg8=^WasF3h|Fs!U!}J>6<a^~3<i8`@5$aBK)=Tm=u<qljlHMw1B<-jkA#^_aa6uI(>?cgBmTKhZJ+IBSCk6?O*4{`%gB5v}V}Pzc80t|JXm;2^8<E3({KuOTD|15B5*fYLuc$6$^(p_vkZ?PqC-Ngx?!D-!Q@=lS2J{dHZboQ&eELi4ji78n`dX2w=zmoidFm8Z8*EB$TsqNJ?wB7mG#O-N>MLQGR>ePv9UGNI~TZqa#L12P}qLiqBgM=ITzy?CKD7NJEGEDnXH7dBezOR~Qa{OKC~QaWj^wtIBWm1@XP<w0cKVhBY#e#b|ZKl|PZu(UJm-PKs$Rf|dMWk4E!Fz-O~OA+K#hN7(!T|$25F<SiQ!2p1j8?3CWEnLE6)D*0v<yI_!U1u1jm*2hmMQ=h@b#1aNt4Z9Nxv1AEsgh&8;(L1|D%227_UQbh2CRPAyn4P7OKI6M)^z3ae$`E$EQ!WBVmdpNENtsZ3qb-ZxAAfs^T1UF@y%+qYTd<_zg#M}Iu+IH)zt<WpfXkWMc4#OHrr@WxB4P&k*Upx{y1DJYGd^-Ew9?%M6eEP`E$b&G)gSvJ9?I|mp;a&tKYkL#rJ*luBl{!tdKm|ba3BNM4#TnL8?_e0b9Wh)8{ahMFR_tTs?i5m>L28p-NNbsuJ#SZS?QM4dC{p*026Sji$>tV1f;Ol)&gmFaXjrL<2!gMYci1aeOLQIIQYyll&d^aUuEW;x9nHjt>iVA~HDoaWL;G!y(p3)INRaCio(?8I>s^Lyw=ni^*f5r-?8;SWnf%9t;S{sak3^1GH5~L&J(n07Ogaq-0SdX(}EM!9bA0KDdR+aOHAFVnlT0u1u-GHfFr~k=wj~pba*n=~QODoMO9Gnct&*IxJLv8yYK0)`E7T2r4o#f_|42lRFC)Ri{cPh_r_X31Uy+TUD`PV5yEpMthGY?20;8h5|2D81cAZAZ56CS8Bg0LSLMM(|DUr)C@v@c$ujY7~On<Cy*quX6sS~M5LChuT*)DjiJC0z{6|!z}Ntogj&9PXdK9ur;8ZZOh*KOT9?0~5kr7J;f4!{O_Plrb27xa<B+Zqjvd3uC}jW@ZL>PW?^w09{S%Huc(>`ng(m$nMsltL=3>{A*BYqy4}Wuam+;U|;3s3hy6UR1A&K?0RizJ6&BB}R#?uLE%q;3wNdBpnTF|CIB~RfV|CW|?vf0vWBMYy-zMO6f8<jgdd?LjKFCV(AhPLTA2noE#mzQ?%qp~FhNKc*1SwIi!UM6p+qhlWZ(oXe4<2EORiXi`SqMn+_A0v4L>7?6yZp;8mcN6%-fJ?$L`zUf-??EQ($LN?=F$39e%h+`zjE6IvtX}oV><kK9Mhm@6Qj$2l<sUB&WGb76tOh9{*#Xf3%EW!sI@P<t&%kiX()HTv<lIPHG+5lDc+2kp2v<X?04P<~jX82-J|_=`R;>Jd_<V3Pyn?J3I2*xkpX8L=G-rg7GPeYIlPCIh(OT);5P2a>_uuB-V1bDBLLfg#@u0wQH#}Nx4I&c&YGtLf)C(1DI8}5MA!;p#ob(XjO$(W8VEv<>)hO29{)$4vMKDgaLg&b)Za38)Ph^n~$~|_ok)|-Mi|R%Q@i{G}GVQur!SCZrYIU$f_d^@ySjQ>*!Ep9t9s^LE?qNULl55I37o!}?cm?^RUfJtv=t{?!olhHfkC$B>l(uP<C`uU`S~TaCmTi<i>E27r^%F;84znWzrQKR;C95@YDsQ@O_2SvB`;`v?+;cz76n`6>BDwrZGXSUR2L4t$A0nK$Hm#z~RM`z0oYBVM7J#8e^&G>9eQz$;VB``+4qL6HM3gaCZ+&+(cpf^6JjB`anVO5Sb_Nsfzl3GOM;C*TlpnRxmv5|~ua-RVE~U^7Bw(Rtjcb=)lB&9o7TD45IV~+>bOT#01*dlYXZMqemfdD~`~pR%+xSwop+X(T^iqjAT!dm3_D&T#=N_ey4=O+}>K5ou{+k|Na{)JOEmKcL4CR$Q`0k?Ce#2|6W%|Enu{&vE6pZxKb*AL*RBF`L-2qm>Q$$Y3I-U$R?}(7xQA<=%r_UD}7^?9v5@EhtPH^>MDp`Sp{>Ue()rN}h*8;(p7$KLtT$x#alWcLJy`<)!xM91#3?s3^oYw-2f*R$|gG0UYB#jVJi|k!;NR4hq)C;vWaxEmCG{+>&TV%r7)DVJ*z6gm1OAr(2T#@Pq=EyrnP!Pkc|Jb8m!y46k93jDmWVTZb_}AE9E{t7h98{K?)P(KKp}$jXZ`E#13y1qHzE)aAQeMNS-Dsm7ekO<;Pdq>z<^O$_XPsE;0yB<C>5$~&<5O9F)2813tHIGmGc8Wglmti#zWO!^4R)l3H#DDqJ0K(SGvZf+KgRPd6iaU~Ms17dfwPO*V3RWJJefsxQ?aEfL5d`w6RvA&4*!9#HVM2f{~?Ahh-2$KnQZ(FkuM{&sw`1_FnhUCbpNAFeH*L}dqkOqS)7d!%J4$4rGt`zwhZVCO35`m>@1kn`db>yPnE-obs4AdWTKCN<`g|XZ(~w`*b0LO`f4F}RTEqghGg?A#_E0|>R2D{fQBMJF#hn@zD#$M=?QI>$d+Mnyh1R-q8XBO^k;3Vi+z<b04TLCkYmKiVKroIvM-5s44nP+unL}(rE|CuT;I0QYFc3S9Hp%9tD!G3SN$~PFua_Wzep8Xn`{r7GA*Ic6jndy7!7I__T|%P0*P`cM5QuDMx8$-mf9CGB$0?kMVq;Bxl-i+riG<;ckYbst=u;RW=44RDp;NfnkZAaW`ho8lJMZ}!K!z5mX3!>oGb+1P9jO6(;P}am<%6Y{93l@X)NWVfwZzr0i{x0A6V3u;7q@^x(tGuYrtk1eWdm+{9xlIbqX#vG^(wdaYP!w?3)m^0p_G0xA3RJIDarai9xL<zv=LwvoD73&|8Q#>rGT^_;0)Qh~jmVt-cr2N{>3iP1F5wwr$jj;O31L5ZN%w3)@&&Sjm58eWkyBk1_chgPw0WtEH>L?P9jL&aSQml}g26Jm9@(^9PF{YJ;7sv!W9?J=_LWoGo~asT-meY3rV?ut5QoSVr}yj+28%rHGRj4mlO8GjKV3kG!=SI&?_@#gkC4bCjl44DpJ_UBsisv$qhy4Q|F;;J|V+1Hib&UOtU61X2h6g0_M7j>6`+UL=C30#O*C)9A=aRaON#0S%ONrCqP1uj|(-h)jp{EyYlfFIb!RLQJYvUdD4eJjXEIZhq0-mpQvBrpif)wzONg9g4vk{hH`!D(4IgaDAJ*RH0kMZ9bI{-EoOh!q;l8&A7Qz_JWD{d=E_C(oESgiqLs(qScmVg?=SygTIMUdDUI4`cwVV--ob^U@3(@SMg9Sp~?{+%ktJq$k4~ma>7GMxc)Jt!$*Rf8+mm+d;;PYUK^Uwj4Ah`_nCiaK=*f?yu5X4ew-~l`}cWdTb|8UU<xN*>w$I|5ruZVnS7?ji`u+?okKaA^1F(;f5t(5>LwW4ID~wFy=8jp^kt67snJb@qsd5&kz(v@Cz~Boj%5tLj-i`&Hv52p06yY>I)U}4E@%#*#Niz-N5l*D9yOJu4w3es4_T%D(L|hYEe^d-dxX&1ff|JC#SgS0ZX2D5N~n*N|1n|ad$7tbTaSz600gi!w*`mBR(V{EF$<hmMJre4BgqtoP>hyG>)&^SFkb0Yt;!b2P)e>f=R#*s%9_FLY!Dw|Ec6{9Gr=QM%66{fCQAoTTZy&NutbVB{zmC&4IP#}r?`%<e`S6lGMZ;JY|?My6+Y8fQ>_Tfh@Xw2C)b4{O%<HABUEobg6XDGm>C`Pt4k)uLCX4dDBo|Z0X1DP&xLHUMym!90+W@Nk%E-gAjiX941V-sS|zY;nd=ULa<$MR<qO%}_zcS9$lT`Gtm#BiHl=jFFg>wrUV6H7R+l}jj#alwEg{Q|C@A~kXhJ|6)Y_tDC_t^A#%Nq`6RXMwmUVNJ@>+^^qt{nM&#w>T^)A5kAWc_OcV{!6+}GGLgeXkYDj1Btix#Ei#41VaZwxkoxMjbTZ?ux-@+@H<e-ON~I&?Svl@FBRhLd}P8d}ttb17l}<j+0YWs2+h)j9o3hS8#jtoi6i@!hBNjjME5(`Y?gz)22%m}{+miRRP-pa|@)D?%J6Ey|5Zgp;9KWJa_@7CUZ3s0na3giiIdio>PCXBsBu2I5I)_-xXSF6tX~h+7nVHOiIu3tj+@ejJ@e=O%q6y!>Yfa$Ot)c-t$bNvd|`v#r*THW_j;9Gag9fMcWCTT$jXyz`xde(saCHq3c|NTHg3<D<D7h<ifOYD5j2P4atCD%z5K%D&9lzwwu!ZMEI~6F@C;`j5&r1H0B}ez2~yhC1(%TrDR3W7OdU9z1;cxBoMT{|4kFqQha0cbDjur9c+{Xpsf-F6wXCTrDkVg?uz;3Eht8K;DWA3_M0-`hk})O4BRFY30&QESbAPtzvU}o0b5bt_edW^^ONM?3wr}-S{5GNB)GAJYMeAGzq|DGLe?y)N01%D>$_5pEb+<+>qa*mi^W-xBGfZGh~&5UxPKnsRWS7$J+bDiD)5E#l>BTbg?P&q%8a2pHh*eH~~2pJ^G@56{P==_YUg!d^sRBI3rJPARH<F%L#0Aia#L}D+=&qbSy7y;k8)5ZK~emg=hG4xnulYnsRb11AH$X*)zg7=~GBQ7NFjo--Vy8;Po)G)1(f6J;8s3DC;s5vWj^#(M-c)!tApYlt$nl0h%uX5<wMcv_OzC%>t>50W!F8tyaq?|4cz)l=J!pbzMz7B%*kz_21)aCg6RAgxq-6rd;%9%39iO`lkZm;U}x*8yFxCpxZgzC4dE5t3TjG?2YDTAO4~45dSn56jI-4M1$JQScPld+4QWZdS1}1M&Y$o!Dc}2co~`Qeb~K4uInnXQ#~S63@)z#Z%DU&o&_t}JsWl2cAIEH|88Y@HeDV%-XPW63#}s2Zzuc1(2w0lp%Znkho8Jn+gDtSLXfyJ?~<z2zbj0jp6ZQMf1`mDHAX*%_mrDs2avzZE9^k;^x^cqQL-y1)J@k%T2bdFlYPG}BdP)#Yer;O;6Na9p%%^*<1gtCSbqLP7Ktg%O#k}H7Lp&8vDPXEwSR-6VvTDqN>jj!O2NQ-kYrlabCXr{ZuZpHiM9q<=GYQ}yFj0bHpOUtc!SOn_E^koL%%g}tkQIE$&eTgt1GdVQ+AtjEtmGwIHqz|H%IRx)!xcy<%thIn9uS72I}yZayp@`ex6Ocg!!u2KL-^{1=Ad$NbJ69(<Aw{BkDOXg#N>e`km))Hb`-UyXq}tWHqrVo=m>@r-`$M;+ZMgygkB<UA5yPBwUg%=ARd&e&;tHh2_@!0EhMR-+7k@Tp*G_T_GJ|mq(EXiuI-&SUlg_bV?175ZyvcYYaUAw=Rb;(*DbNPB~=j-D9?|R3JjO?j*%NO>}*<`)_5mrF~V?=Nzzv`2~wrQJbc~$*Op1S;GyOVSn${={WLF$#TbP91!(Z3_V^^Ptq<L_yTPYmQYx_ZQiG$T0G#w?YEp&^3nj&i`I^$D7`_(@(4MoJW&8k8FxkkAL;S{Q0Yuh2cG=M&LeX=r<qM_NjG@@yBg`-WfOH5<?zu;*dLB>^Do9+^hDf`&PcI=eXmTIEEK1UFd#2X{c484<`STy6fGvbzDL1xcu{cT4R#tR=1P7O#=IfB(ne0Xl=6a-@{ta%;@boALP5Q-6!@+?nM2i-X8RRQDOKm9%RQuGkk%*@nayTlJyQW3<{%)MF3m|M%EE3e(Z~$FSalAwCXTcl5q93s^6`aLbXi<MfgSLuuI&2q?XNhaOrV?{sG>H9M;*EcO2V3W>4PvHv?a2irK3d;8vhX5O?vc}Se(pKDYK}O_JBs>-mt}6qge-JZOayA{jC=+MdOD30gku5lVQ;EH#b>v^P}qubzrks2`Zga6U$Yi0O?rKi-MGteY3{7G2Q)~<sba_l(*La@dJIK)0%$9gI~f!aI2d*KrjXcsa9RB0&X=a<{ia)mVJ6pc%t$0VJce6TCY-oIHYeMT}cRtGRlZ_g2I@-uJ2vN>ba@`ef6Qb)K`sMkc!kW==uB9_n~B)meAOS%;4R_n__9xb?)X;Jl+DIb?w33GB#wEbicN6G|(0b85QFY!ULG@)JE2J&AY2E^Rn@P%?qcg+$lt>wQ*?)qYS$eG@DQmYd4dcHF1-O&Zdkh#=;qv{9a-FG5DyNJ>{_51-4hch2^}luT@A=PBuCjEoo--d?t441a4zXaqi5$Mi=kJD_u?DP&8Z0E}VXLdQ9%{?qR$?^t9=WS}&;0aFQ;h=hd4dE)W#<+-J~`%C=D59YW%u@tJQVFu};OkgANd?f-qr#|zA}v#`d}7{5aG-CGiW?I>xb(T9aDe}7iITbG@QK`obz?g7PzjETA{N2@tyaS#jc%R$%Fehcc^6MFOLGV>dI6!}5-pu_)GJ!1u<r)^H5bQx?FP*>gC9(T$Tp<|{nTEP{8%c?Fj9B(##%n$!!QMPETeMQu<?4Rp16yHe(`40EgEs?>HvVttCV@izekN^?sLD?*lE8=?8J&@tXskseJN-~RWs5lH-v!Zqvo+k%mcK3D*a4N6b6HkUqI`Ak#|1be^``<pBFu^M;uwUW*4KQYCb1^-=c+hY>#T}O1f$wJHZdeDzstFZHXhDI>H5R0Y652z=6$WG?8Ux6x5RYuFZbqnXXh+|j%>`**VL5GTE$9cg>q~P3-_ewEI@Cz(hWn-*x8g4;&f$v5qf(_&m%f@w71td00z7{m-uvkq!qk!nS_xFd8*1-;=;=P&(M_im7FB++$JXw$y_7pJEtkwpU9vI+x+^aAV8cyKy{|ZQgF_;y9p0+bI_qh;DPb?T5l=?5k`U~(UU$Lb;Km8>wm%u}U&mk$R1#1%C-QW>yO>*jN&gGhmk_$bhzLB2$195#4<w1RIEGLR3es2yox6BJwq62HeGZ&=p7{07A=10=#)~RO^%K#lPgg3ni)M0<++{+Y;e$553+L3m2ZkD2;!E6F`W^-fNs>)7vh;8CuF*%<d~deG?2K#tsnVi427W$$1}I4(iHSxDEiv7r*O)z2Y3c0Ja`R=SvkXZUD*GEk=kP_20a56d%){UJClH(I#dN3-abAjxv*O$+O5CNiWM{Qq$dE)RGhccNg0yGg-18~l66)_x`pa$YbK`U`0aWt5#V3>g((zKO%EI17ecYpfAcyq}3SHAFwO{`q`I$Us`aRuJ>Ntf!&w}7Ot(cRUkr(T~rPVQ%p=uk1+aWvA=$`DJBDfERO2b;(zb+;XrF`@PdSry#&Xm7^<mzUb5J1~yq6O=QesQ}_n_1hQ4E5_E#8LTw^LTwu'
_MORE = []
def _more():
    if not _MORE:
        import base64
        S, p = set(), ''
        for w in zlib.decompress(base64.b85decode(_MORE_Z)).decode().split(): p = p[:int(w[0])] + w[1:]; S.add(p)   # each one: how many letters it shares with the one before + the rest
        _MORE.append(S)
    return _MORE[0]
def real_name(n, said=False):
    """is this word safe to greet someone with? said: they wrote "I'm ..." themselves"""
    ps = [plain(p) for p in str(n or '').split('-') if p]
    return bool(ps) and all((p in _FIRST or p in _more()) and p not in _FIRST_NEVER and (said or p not in _FIRST_WORD) for p in ps)
def plain(n):
    """"José" -> "jose", the way it is written in an email address"""
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', (n or '').lower().replace('\u0142', 'l').replace('\u00f8', 'o')) if not unicodedata.combining(c))
def cut_name(fn, text):
    """a saved name that lost its accent ("Jos", "Andr", "Zo"): the whole one from their own text, else ''"""
    if not fn: return ''
    for w in re.findall(r"[^\W\d_]+", text or ''):
        if len(w) > len(fn) and w[:1].isupper() and not w.isascii() and ''.join(c for c in w if c.isascii()).lower() == fn.lower(): return w[:1] + w[1:].lower()
    return ''
_NOT_LAST = set("""eye beauty music fitness golf yoga studio studios design designs home homes life living garden gardens kitchen cooks bakes art arts travel travels tech media films film photography school academy
church homestead farm farms ranch crafts craft creates creations sews quilts guitar piano dance health wellness nutrition style fashion hair makeup nails vlogs tv show channel coaching consulting group company official world store shop tattoo gym""".split())
def clear_name(title, desc='', email='', site=''):
    """a name that is plain to see: kevin@..., a channel called "Monika Hoyt", "Hey, Faye here!". 2 of 3 Great business owners were greeted "Hey there" while their name was right there. -> (name, where)"""
    loc = (email or '').split('@')[0].lower(); parts = re.split(r'[._-]', loc)
    tn = [plain(x) for x in re.findall(r"[A-Z][a-z]{2,}|[A-Z]{3,}|\b[a-z]{3,}", title or '') if real_name(x)]   # "TechToby" with emily@...: that is their assistant, not who the videos are about
    ed = (email or '').split('@')[-1].lower().split('.')[0]; sqt = re.sub(r'[^a-z0-9]', '', plain(title))
    agent = re.search(r'talent|mgmt|agency|manage|influenc|creators?$|represent|marketing|digital|brand|[-]pr$|^pr-', ed) and not (len(ed) >= 4 and (ed in sqt or sqt and sqt in ed))   # jonathan@somethingmarketing.com is their agent, not them
    if not agent and not (parts[0] in tn or _FREEBOX.match((email or '').split('@')[-1].lower())):   # tony@prettygoodagents.com for "Master Samwise": the domain has to be theirs
        host = re.sub(r'^https?://(www\.)?', '', (site or '').lower()).split('/')[0]; words = [x for x in re.split(r'[^a-z0-9]+', re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', title or '').lower()) if len(x) >= 4 or len(x) == 3 and ed.startswith(x)]
        agent = not (host and host.endswith((email or '').split('@')[-1].lower()) or any(x in ed for x in words if x not in ('channel', 'video', 'media', 'the')) or len(ed) >= 4 and (ed in sqt or sqt in ed) or ed == ''.join(x[0] for x in plain(title).split()))
    if re.search(r'mgmt|manag|business|booking|agent|press', loc): agent = True
    if not agent and parts[0].isalpha() and (len(parts[0]) > 2 or parts[0] in plain(title).split()) and real_name(parts[0]) and (not tn or parts[0] in tn) and (len(parts) == 1 or len(parts) == 2 and parts[1].isalpha() and parts[1] not in _NOT_LAST): return parts[0].capitalize(), 'their email address'
    m = re.search(r"\b(?:[Hh]ey|[Hh]i|[Hh]ello)[,!.]? ([A-Z][a-z]{2,11}) here\b", desc or '')
    if m and real_name(m.group(1)): return m.group(1), 'says "' + m.group(1) + ' here"'
    w = re.sub(r'(?i)^(dr\.?|coach|chef) ', '', re.split(r'\s*[,|(:\u2013\u2014]|\s-\s', (title or '').strip())[0]).split()
    if len(w) == 2 and plain(w[0]) != 'ai' and all(re.fullmatch(r"[^\W\d_][^\W\d_'\u2019-]+", x) and x[0].isupper() for x in w) and real_name(w[0]):
        b = w[1].lower()
        if b not in _NOT_LAST and not re.search(r'\b' + re.escape(b) + r'\b', desc or ''): return (w[0].capitalize() if w[0].isupper() else w[0]), 'channel name'   # "Austin Eye": "eye" is an ordinary word in their own text
    m = re.search(r"\b[Ww]ith (?:[Cc]oach |[Dd]r\.? |[Cc]hef )?([A-Z][a-z]{2,11})(?: [A-Z][a-z]+)?\W*$", title or '')   # "To The Point English with Ben"
    if m and real_name(m.group(1)): return m.group(1), 'channel name'
    if len(w) == 3 and w[0].lower() in ('mary', 'jo', 'sarah', 'anna', 'lee', 'billy', 'bobby', 'john', 'jean', 'emma') and w[1].lower() in ('ann', 'anne', 'beth', 'jane', 'lou', 'jo', 'kate', 'paul', 'ray', 'claude', 'jean', 'marie', 'maria', 'joe', 'bob') and all(x[:1].isupper() and x.isalpha() for x in w) and w[2].lower() not in _NOT_LAST: return ' '.join(w[:2]), 'channel name'   # "Mary Ann Ker"
    return '', ''
_TITLED = r"(?:(?:[Cc]oach|[Dd]rs?\.?|[Cc]hef|[Pp]rof(?:essor|\.)?|FM|GM|IM|WGM|Mr\.?|Mrs\.?|Ms\.?) )?"
_WORD = r"[A-Z\u00c0-\u00de\u0141\u015a\u0160\u017d\u010c\u0106][a-z\u00df-\u00ff\u0100-\u017f]{1,14}"
_ROLE = r"(?:owner|founder|co-founder|ceo|host|instructor|teacher|creator|coach|trainer|tutor|therapist|artist|author|photographer|designer|stylist|consultant)"
def person_name(title, desc='', email='', site='', page=''):
    """who runs it, when two things agree: the full name in the channel name and in their address or website, "founded by Jane Doe", or their own website saying "Hi, I'm Jane". -> (name, where)
    Two different people, or a word that could be anything: nothing. "Hey there" is always better than a wrong name"""
    sq = lambda x: re.sub(r'[^a-z0-9]', '', plain(x)); loc, _, dom = (email or '').lower().partition('@'); dom = '' if _FREEBOX.match(dom) else dom
    where = sq(loc) + ' ' + sq(dom.rsplit('.', 1)[0]) + ' ' + sq(re.sub(r'^https?://(www\.)?', '', site or '').split('/')[0].rsplit('.', 1)[0]); txt = (desc or '').replace('\u2019', "'")
    ordinary = lambda w: w.lower() in _NOT_LAST or not_a_name(w) or bool(re.search(r"(?<![\w'@./])" + re.escape(w.lower()) + r"(?![\w'@./])", txt))
    many = lambda a: bool(re.search(r"\b" + re.escape(a) + r"\b(?: [\w'-]+)? (?:&|and|\+) " + _WORD, txt + '\n' + (title or '')) or re.search(_WORD + r"(?: [A-Z][\w'-]+)? (?:&|and|\+) " + re.escape(a) + r"\b", txt + '\n' + (title or '')))
    for i, s in enumerate(re.split(r'\s*[|(:\u2013\u2014)\[\]]\s*|\s-\s|,\s', (title or '').strip())):   # 1) "Rosy Hardy Gardening" + info@rosyhardygardening.com
        m = re.match(_TITLED + r"(" + _WORD + r") (" + _WORD + r")(?=\s|$|')", s.strip())
        if not m or not real_name(m.group(1), sq(loc) == sq(m.group(1)) and sq(m.group(1) + m.group(2)) in where) or ordinary(m.group(2)) or many(m.group(1)): continue
        if sq(m.group(1) + m.group(2)) in where or sq(m.group(2) + m.group(1)) in where or i == 0 and len(s.split()) == 2 + (s.split()[0] != m.group(1)): return m.group(1), 'channel name'
        if re.search(re.escape(m.group(1) + ' ' + m.group(2)), txt): return m.group(1), 'channel name and About'
    m = re.match(r"(" + _WORD + r")['\u2019]s\b", title or '')   # "Kat's Creations"
    if m and real_name(m.group(1)) and len(m.group(1)) > 2 and re.search(r"\bI(?:'m| am| [a-z]+)\b|\bmy\b", txt) and not many(m.group(1)) and (sq(m.group(1)) in where): return m.group(1), 'channel name'
    got = {}
    for m in re.finditer(r"(?<!-)\b(?:[Ff]ounded|[Hh]osted|[Cc]reated|[Rr]un|[Ll]ed|[Tt]aught|[Oo]wned) by " + _TITLED + r"(?:" + _ROLE + r",? )?(" + _WORD + r")\b(?: " + _WORD + r")?|\b(?:[Yy]our|[Tt]he|[Oo]ur) (?:" + _ROLE + r"(?: (?:and|&) )?)+,? " + _TITLED + r"(" + _WORD + r")\b|(?<!-)\b(?:[Oo]wner|[Ff]ounder|[Hh]ost)(?:,|:| is)? " + _TITLED + r"(" + _WORD + r") " + _WORD + r"|\b(" + _WORD + r")(?: " + _WORD + r"){1,2},? (?:is )?(?:the |an? )?(?:[Ff]ounder|[Oo]wner|[Hh]ost)\b", txt):
        w = next(x for x in m.groups() if x)
        if real_name(w): got[w] = got.get(w, 0) + 1
    if len(got) == 1 and not many(next(iter(got))): return next(iter(got)), 'their About names the owner'
    if page:   # 3) their own website
        P = re.sub(r'\s+', ' ', page.replace('\u2019', "'")); got = {}
        for m in re.finditer(r"(?:\b(?:[Hh]i|[Hh]ey|[Hh]ello|HI|HEY|HELLO|[Ww]elcome)(?: there| everyone| friends?| y'all)?\W{1,4}(?:I'm|I am|[Mm]y name is|I'M|my name's|it's) |\b[Mm]y name is |\b[Mm]eet (?:your (?:\w+ )?" + _ROLE + r",? |the (?:owner|founder),? )?|\b(?:[Ff]ounded|[Oo]wned|[Cc]reated) by |(?<!-)\b(?:[Oo]wner|[Ff]ounder)(?: (?:and|&) \w+)?(?:,|:| is)? )" + _TITLED + r"(" + _WORD + r"|[A-Z]{3,12})\b", P):
            w = m.group(1); w = w.capitalize() if w.isupper() else w
            hi = re.match(r'(?i)(hi|hey|hello|welcome)', m.group(0))
            nx = re.match(r" ([\w'-]+)", P[m.end():m.end() + 30])
            if nx and re.search(r'(?i)\b' + re.escape(w + ' ' + nx.group(1)) + r'\b', title or '') and not hi: continue   # "Founder, Liberty Evaluations" is the company
            if re.match(r'(?i)my name is', m.group(0)) and sq(w) not in where and w.lower() not in plain(title).split(): continue   # "My name is Sylvie, I live in Florida": a student
            if re.fullmatch(r'(?i)meet (?:dr\.? |coach |chef )?\S+', m.group(0)) and w.lower() not in plain(title).split() and sq(w) not in where and not re.search(r'(?i)\b(founder|owner|instructor|your (coach|teacher|guide))\b', P[m.end():m.end() + 120]) and len(re.findall(r'(?i)\bmeet ' + re.escape(w) + r'\b', P)) < 2: continue   # "Meet Michelle": a customer's story
            if re.fullmatch(r'(?:Owner|Founder) \S+', m.group(0)) and not re.search(r"(?i)(?:\bour|\bthe|'s) $", P[max(0, m.start() - 5):m.start()]): continue   # "Cynthia, Owner" and then "Courtney is our youngest": a team page
            if not hi and re.match(r" (?:" + _WORD + r" )?(?:&|and) " + _WORD, P[m.end():m.end() + 40]): continue   # "Founded by Heidi and Rod"
            if w in ('Irish', 'Scottish', 'French', 'Spanish', 'German', 'Italian', 'Asian'): continue
            if not hi and len(re.findall(r'\b' + re.escape(w) + r'\b', P, re.I)) < 3 and sq(w) not in where: continue   # "My name is Tom and this course changed my life": a customer
            if real_name(w, True) and not re.match(r" (?:&|and) " + _WORD, P[m.end():m.end() + 30]): got[w] = got.get(w, 0) + (2 if hi else 1)
        T = [w for w in re.findall(r"[A-Z][a-z]{2,}", title or '') if real_name(w) and w not in ('Doctor', 'Nurse', 'Coach')]
        if T: got = {w: n for w, n in got.items() if any(w.lower().startswith(x.lower()[:3]) or x.lower() == w.lower() for x in T)}   # "DrDaveBilliards" and a Tom on the website: that's somebody else
        b = sorted(got.items(), key=lambda x: -x[1])
        if b and (len(b) == 1 or b[0][1] >= 2 * b[1][1] + 1 and sq(b[0][0]) in where): return b[0][0], 'their website: "' + b[0][0] + '"'
    return '', ''
def guess_name(title, desc='', email='', vdesc='', site=''):
    r = _guess_name(title, desc, email, vdesc)
    if r[1] >= 3: return r
    if re.search(r'(?i)\b(congregation|church|ministr\w+|synagogue|temple|hospital|university|institute|foundation|museum)\b', title or ''): return r   # "Beth Ariel Messianic Congregation" is not Beth
    n, src = clear_name(title, desc, email, site)
    if not n: n, src = person_name(title, desc, email, site)
    return (n, 3, src) if n else r
def _guess_name(title, desc='', email='', vdesc=''):
    """best-effort owner first name without AI. returns (name, confidence 0-3, source)"""
    STOP = {'the','coach','golf','your','my','our','this','here','welcome','hi','hey','so','just','a','an','channel','official','tv','pro','pga','dr','mr','mrs','ms',
            'simple','world','class','academy','school','lessons','music','guitar','piano','tennis','studio','team','garden','gardening','fitness','home','best','real',
            'chef','kitchen','life','daily','vlog','show','podcast','media','productions','films','club','shop','store','company','co','inc','ltd','new','free','learn'}
    cand = {}; named = set()   # named: "my name is ...", certain even when the name is rare
    def add(n, pts, src):
        if not n: return
        n = '-'.join(x.capitalize() for x in n.strip(".,!:;'\"-").split('-'))
        if len(n) < 2 or n.lower() in STOP or not_a_name(n) or not n.replace('-', '').isalpha(): return
        c = cand.setdefault(n, [0, src]); c[0] += pts
    tw = re.findall(r"[A-Z\u00c0-\u00de\u0141\u015a\u0160\u017d\u010c\u0106a-z\u00df-\u00ff\u0100-\u017f]+", title or '')   # accents too: "José" was cut to "Jos", and the email started "Hey Jos,"
    both = ((desc or '') + '\n' + (vdesc or '')[:4000]).replace('\u2019', "'")
    for m in re.finditer(r"(\bI'?m|\bI am|\b[Mm]y name is|\b[Mm]y name'?s|\b[Nn]ame'?s|\b[Tt]his is|\b[Ii]t'?s)\s+(?:(?:[Cc]oach|[Dd]r\.?|[Cc]hef|PGA [Pp]ro|pga pro|[Pp]ro|[Pp]astor|[Cc]aptain|[Cc]apt\.?|[Pp]rofessor|[Pp]rof\.?|[Ff]ather|[Bb]rother|[Ss]ister|[Rr]ev(?:erend|\.)?|[Ss]gt\.?|[Mm]rs?\.?|[Mm]s\.?|[Uu]ncle|[Aa]untie?|[Ff]armer|[Rr]anger|[Oo]fficer|[Nn]urse|[Jj]udge) )?([A-Z\u00c0-\u00de\u0141\u015a\u0160\u017d\u010c\u0106][a-z\u00df-\u00ff\u0100-\u017f]{1,14}(?:-[A-Z\u00c0-\u00de\u0141\u015a\u0160\u017d\u010c\u0106][a-z\u00df-\u00ff\u0100-\u017f]{1,10})?)\b(?!-)", both):
        weak = m.group(1).lower()[:2] in ('th', 'it')   # "This is James" is a name, "This is Guitar Hour" / "It's Friday" isn't: needs the email or channel name to agree
        if 'name' in m.group(1).lower() and m.group(2)[:1].isupper(): named.add(plain(m.group(2)))
        add(m.group(2), 1 if weak else 3, 'says "I\'m ' + m.group(2) + '"')
        if weak and re.search(r'(?i)\b' + re.escape(m.group(2)) + r'\b', title or '') and m.group(2) == m.group(2).capitalize() and (title or '').split()[:1] == [m.group(2)]: add(m.group(2), 1, '')
    own_ = set(re.findall(r'[a-z]+', (title or '').lower())); loc_ = (email or '').split('@')[0].lower()
    for m in re.finditer(r"(?i)\b(?:i'?m|i am|my name is)\s+([a-z]{3,14})\b", both):   # "i'm sarah!" typed in small letters: only when the channel name or the email says so too
        w = m.group(1)
        if w == w.lower() and w in own_ and loc_.startswith(w): add(w, 3, 'says "I\'m ' + w.capitalize() + '"')
    for m in re.finditer(r"(?:^|\n)\s*(?:-|—|cheers,?|thanks,?|best,?|love,?)\s*([A-Z][a-z]{2,14})\s*(?:\n|$)", desc or ''):
        add(m.group(1), 1, 'signs off as ' + m.group(1))
    m = re.search(r"\b(?:coach|dr\.?|chef)\s+([A-Z\u00c0-\u00de\u0141\u015a\u0160\u017d\u010c\u0106][a-z\u00df-\u00ff\u0100-\u017f]{2,14})\b", title or '')
    if m: add(m.group(1), 2, 'channel name')
    for i in range(len(tw) - 1):   # "First Last" pairs anywhere in the title, e.g. "WorldClassGolf - Craig Hanson & Dr. Rob Neal"
        a, b = tw[i], tw[i + 1]
        if a[:1].isupper() and b[:1].isupper() and a[1:].islower() and b[1:].islower() and len(a) > 2 and a.lower() not in STOP and b.lower() not in STOP:
            rest = tw[i + 2:]
            add(a, 1, 'channel name')   # a channel name alone is a hint, never enough ("Armchair Analysis")
    loc = (email or '').split('@')[0].lower()
    if loc and not re.match(r'(info|contact|hello|hi|support|team|admin|business|booking|bookings|enquiries|inquiries|mail|office|sales|collab|partnerships?|media|press)\b', loc):
        parts = [p for p in re.split(r'[._\-\d]+', loc) if len(p) > 1]
        for n in list(cand):
            if any(p.startswith(plain(n)) for p in parts): cand[n][0] += 3; cand[n][1] += ' + email'
        if parts and not cand and parts[0].isalpha() and 2 < len(parts[0]) < 12 and len(parts) > 1: add(parts[0], 1, 'email')
    if not cand: return '', 0, ''
    def sure(n, src): return plain(n) in named or real_name(n, src.startswith('says'))
    n, (pts, src) = max(cand.items(), key=lambda kv: (plain(kv[0]) in named, sure(kv[0], kv[1][1]), kv[1][0]))
    if not sure(n, src): pts = 1   # "Hey there," is always better than "Hey Off,"
    return n, min(3, pts), src

# master prompt hard exclusions (AI content, ad mills) - matched in title/description/keywords
EXCLUDE_RE = re.compile(r"(?i)\b(ai[- ]generated|faceless (?:channel|youtube)|ai (?:tools?|avatar|ugc|automation)|chatgpt prompts|ugc ads?|facebook ads?|dropshipping|make money with ai|crypto signals?|forex signals?)\b")
PAY_WORDS = re.compile(r"(?i)\b(online courses?|my course|coaching|1[:-]on[:-]1|private lessons?|book (?:a|your) (?:call|lesson|session|class)|lessons? (?:available|start)|academy|masterclass|membership|patreon|consultation|my (?:shop|store|studio|clinic|gym|school|business|company|bakery|salon|farm)|workshops?|classes|enroll(?:ment)?|programs? (?:is|are) open|join (?:my|the) (?:program|community))\b")
SPONSOR_WORDS = re.compile(r"(?i)(sponsored by|this video is sponsored|thanks to [^.\n]{1,40} for sponsoring|today's sponsor|in partnership with|use (?:my )?code \w+|paid partnership)")
AFFILIATE_WORDS = re.compile(r"(?i)(affiliate link|amazon associate|as an amazon|commission|% off|kit\.co|geni\.us|amzn\.to)")
OWNER_WORDS = re.compile(r"(?i)\b(owner|founder|ceo|instructor|teacher|coach|pro shop|pga|certified|licensed|we help|i help|our team)\b")
SOCIAL = re.compile(r"(?i)(youtube\.com|youtu\.be|instagram\.com|tiktok\.com|twitter\.com|(?<![\w-])x\.com|facebook\.com|(?<![\w-])fb\.com|linktr\.ee|discord\.gg|twitch\.tv|patreon\.com|amzn\.to|amazon\.)")
URL_RE = re.compile(r"https?://[^\s)>\]]+")

PLATFORM_EMAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(patreon|skool|streamlabs|theguardian|nytimes|domain|example|email|youtube|google|apple|amazon|kajabi|teachable|skillest|gumroad|stan|linktree|beacons|substack|squarespace|wix|shopify|paypal|stripe|discord|twitch|tiktok|instagram|facebook|twitter|x|spotify|epidemicsound|artlist|nordvpn|skillshare|audible|bbc|cnn)\.(?:com|co|org|net|gg|io|store|tv|me|live)\b")
WEB_JUNK_EMAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(w3|schema|creativecommons|wordpress|wixpress|sentry|sentry-next|godaddy|cloudflare|gstatic|jquery|github|mozilla|"
                            r"mailchimp|sendgrid|hubspot|zendesk|intercom|automattic|gravatar|jsdelivr|unpkg|fontawesome|adobe|microsoft|w3schools|cookiebot|onetrust)\.(?:com|org|net|io|co)$"
                            r"|^(privacy|legal|abuse|dmca|copyright|webmaster|postmaster|hostmaster|security|gdpr|unsubscribe|bounce|mailer-daemon|no-?reply|donotreply|giving|public-[\w-]+)@")
PLACEHOLDER = re.compile(r"(?i)^john@doe\.com$|^(you|your|name|yourname|email|user|username|someone|test|sample|first\.?last|john\.?doe|abc|xyz)@")
def clean_email(e):
    """strip junk; reject platform/sponsor/placeholder addresses that aren't the creator's"""
    e = re.sub(r'(?i)^(u003e|u003c|>|<|mailto:)+', '', str(e or '').strip()).strip('.,;:)(<>"\'')
    if not re.fullmatch(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', e): return ''
    if PLATFORM_EMAIL.search(e) or PLACEHOLDER.search(e) or WEB_JUNK_EMAIL.search(e): return ''
    return e

# whole names only: "physiofix.com" is not x.com, "bakerskit.com" not kit.co, "chicago.org" not go.
NOT_SITE = re.compile(r"(?i)(bit\.ly|geni\.us|tinyurl|amzn|(?<![\w-])kit\.co\b|linktr|beacons\.ai|shareasale|rstyle|(?<![\w-])go\.|(?<![\w-])click\.|ref=|affiliate|awin|impact\.com|skimlinks|lnk\.to|spoti\.fi|spotify|apple\.com|google\.com|goo\.gl|forms\.|calendly|paypal|ko-fi|buymeacoffee|gofundme|discord|reddit|(?<![\w-])t\.me|(?<![\w-])wa\.me|whatsapp|threads\.net|pinterest|snapchat|soundcloud|bandcamp|steam|epicgames|imdb|wikipedia|medium\.com|substack|onlyfans)")
PLATFORM_SITE = re.compile(r"(?i)(apple\.com|apps\.apple|play\.google|github\.com|linkedin\.com|letterboxd|boxd\.it|goodreads|stan\.store|skool\.com|buymeacoffee|onelink\.me|oia\.bio|shorturl|tinyurl|bit\.ly|link\.amazon|amazon\.|nebula\.tv|patreon|gumroad|teespring|(?<![\w-])spring\.com|merch|kick\.com|streamlabs|journals\.|plos\.org|wikipedia|\.gov\b|maps\.app|forms\.gle|typeform|milanote|libsyn|anchor\.fm|podcasts\.apple|open\.spotify|soundcloud|bandcamp|steam|epicgames|gog\.com|hoyo\.link|sbx\.gg|gamersupps|incogni|drinktrade|nordvpn|surfshark|squarespace\.com|hellofresh|raycon|manscaped|ground\.news|brilliant\.org|audible|skillshare|bbcstudios|facebook\.|teer\.id|trakteer)")
def _tok(x): return {t for t in re.findall(r'[a-z0-9]{3,}', (x or '').lower()) if t not in {'the', 'and', 'with', 'official', 'channel', 'tv', 'com', 'www', 'http', 'https'}}

_EM = re.compile(r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}')
_EM_THEIRS = re.compile(r"(?i)business|inquir|enquir|contact|collab|partnership|sponsorships?\b|work with (?:me|us)|reach (?:me|us|out)|e-?mail (?:me|us)|booking|management|my e-?mail")
_EM_BRAND = re.compile(r"(?i)sponsored by|today'?s sponsor|thanks to [^\n]{1,40} for sponsoring|use (?:my )?code|promo code|\d+ ?% off|discount|free trial|customer|warranty|your order|refund")
_EM_DESK = re.compile(r'(?i)^(support|sales|orders?|billing|help|helpdesk|service|customer[\w-]*|cs|returns|affiliates?|jobs|careers|hr)@')
# someone else's address: who edited it, the guest, the song, a charity. Looked for only in the words right before the address
_EM_CREDIT = re.compile(r"(?i)\b(edit(ed|ing|or)( and \w+)? by\b(?! (me|myself|us)\b)|(video )?editors?\s*[:\-\u2013|]|thumbnails?( art\w*| design\w*)?( by\b|\s*[:\-\u2013|])|music( credits?)?( by\b| from\b|\s*:)|(songs?|soundtrack|track)\s*:|compos(ed by|er)\b|(mixed|filmed|shot|animated|animation|artwork|art|illustrat\w+|graphics|photos?|voice ?over|produced|logo|intro)( \w+)? by\b|"
                        r"(camera|cinematograph\w+|videograph\w+|photographer|dop)( op\w*)?\s*[:\-\u2013|]|guests?('?s)?\s*[:\-\u2013|]|(?<!be )(?<!as )(our|my|today'?s|special) guest\b|(contact|book|e-?mail|reach|hire|find|message) (him|her)\b|donat(e|ions?) to\b|charity\b|animal rescue|copyright (issues|claims?|owner))(?!\s+(me|myself|us|ourselves)\b)")
def rank_emails(about, video_texts=(), title='', website=''):
    """[(points, email)] best first: whose address is it? Before, any company address won over the creator's own gmail,
    so a sponsor's support@ from a video description could be picked as the contact"""
    name = [n for n in _tok(title) if len(n) >= 4] + [x for x in [re.sub(r'[^a-z0-9]', '', (title or '').lower())] if len(x) >= 4]
    dom = re.sub(r'^https?://(www\.)?', '', website or '').split('/')[0].lower()
    P, order = {}, []
    for i, t in enumerate([about or ''] + list(video_texts)):
        for line in (t or '').split('\n'):
            end = 0
            for m in _EM.finditer(line):
                pre = line[max(end, m.start() - 90):m.start()]; end = m.end()
                e = clean_email(m.group(0).strip('.').lower())
                if not e or re.search(r'\.(png|jpe?g|gif|webp|svg)$|no-?reply', e): continue
                if e not in P: P[e] = {'about': False, 'vids': set(), 'ctx': 0}; order.append(e)
                p = P[e]; p['about'] |= i == 0
                if i: p['vids'].add(i)
                if _EM_BRAND.search(line): p['ctx'] = -4
                elif _EM_CREDIT.search(pre) and not any(n in re.sub(r'[^a-z0-9]', '', e.split('@')[0]) for n in name):
                    if p['ctx'] == 0: p['ctx'] = -7   # their editor, guest or musician
                elif _EM_THEIRS.search(line) and p['ctx'] in (0, -7): p['ctx'] = 2
    out = []
    for e in order:
        p = P[e]; u, d = e.split('@'); flat = re.sub(r'[^a-z0-9]', '', u) + ' ' + d
        pts = (4 if any(n in flat for n in name) else 0) + (3 if p['about'] else 0) + (3 if dom and (d == dom or dom.endswith('.' + d)) else 0) + (2 if len(p['vids']) >= 3 else 0) + p['ctx'] - (3 if _EM_DESK.match(e) else 0)
        out.append((pts, e))
    return sorted(out, key=lambda x: -x[0])   # same points: the one mentioned first
def best_email(about, video_texts=(), title='', website=''):
    r = rank_emails(about, video_texts, title, website)
    return r[0][1] if r and r[0][0] >= 0 else ''
def not_theirs(l):
    """the saved address is their editor's, guest's or musician's, by their own text"""
    cur = (l.get('email') or '').lower()
    if not cur: return False
    return dict((e, p) for p, e in rank_emails(l.get('about') or '', (l.get('video_snips') or '').split('\n\n\n'), l.get('title') or '', l.get('website') or '')).get(cur, 0) <= -2 and cur.split('@')[0] in ((l.get('about') or '') + (l.get('video_snips') or '')).lower() and bool(_EM_CREDIT.search((l.get('about') or '') + '\n' + (l.get('video_snips') or '')))
def better_email(l):
    """a saved lead whose address isn't the creator's while their own is in the same text: the right one, else ''"""
    cur = (l.get('email') or '').lower()
    if not cur: return ''
    r = rank_emails(l.get('about') or '', [l.get('video_snips') or ''], l.get('title') or '', l.get('website') or ''); pts = {e: p for p, e in r}
    seen = cur in ((l.get('about') or '') + ' ' + (l.get('video_snips') or '')).lower()   # one you typed or found elsewhere is never touched
    pts.setdefault(cur, -5)
    return r[0][1] if seen and r and r[0][1] != cur and r[0][0] >= pts[cur] + 3 and r[0][0] > 0 else ''

# "lessons at marcusgolf.com": most people type their website without https://, and those counted as having no website and nothing to sell
_BARE_URL = re.compile(r"(?i)(?<![\w@./:-])(?:www\.)?(?:[a-z0-9][a-z0-9-]{1,40}\.){1,2}(?:com|co\.uk|org\.uk|com\.au|net\.au|co\.nz|co\.za|net|org|co|io|ca|ie|uk|us|me|tv|shop|store|studio|academy|school|coach|design|art|life|online|training|fitness|yoga|photography|courses|studio)(?![\w@-])(?:/[^\s)>\],]*)?")
def own_site(desc, vids, title='', email=''):
    """their OWN website: a link whose domain matches their name/handle/email, or one they introduce as their site/courses/shop.
    Sponsors, affiliate links, app stores and platforms are ignored."""
    dom = lambda u: re.sub(r'^https?://(www\.)?', '', u).split('/')[0].lower()
    ok = lambda u: not SOCIAL.search(u) and not NOT_SITE.search(u) and not PLATFORM_SITE.search(u)
    desc = _BARE_URL.sub(lambda m: 'https://' + m.group(0), desc or '')
    name = _tok(title) | _tok((email or '').split('@')[0]); edom = (email or '').split('@')[-1].lower() if '@' in (email or '') else ''
    links = [u.rstrip('.,)') for u in URL_RE.findall(desc) if ok(u)]
    for u in links:   # 1) domain matches their name or their email domain
        d = dom(u); dt = _tok(d.replace('-', ' ').replace('.', ' '))
        if (edom and d.endswith(edom)) or (name and any(n in d for n in name if len(n) >= 4)) or (name & dt): return u.split('?')[0]
    for m in re.finditer(r'(?i)(website|site|courses?|coaching|lessons?|e-?books?|book|shop|store|merch(?:andise)?|academy|program|training|membership|join|plans|classes|patterns|presets|workshops?|sessions?|consultations?|(?:guided )?(?:trips|tours))[^\n]{0,40}?(https?://[^\s)>\]]+)', desc):
        u = m.group(2).rstrip('.,)')   # 2) a link they introduce as their own thing
        if ok(u): return u.split('?')[0].rstrip('!,;')
    return ''

def _old_own_site(desc, vids):
    """their own website: a link in the channel About, or one that repeats across their videos (not affiliate/shorteners/socials)"""
    dom = lambda u: re.sub(r'^https?://(www\.)?', '', u).split('/')[0].lower()
    ok = lambda u: not SOCIAL.search(u) and not NOT_SITE.search(u)
    a = [u.rstrip('.,') for u in URL_RE.findall(desc) if ok(u)]
    if a: return a[0]
    cnt = {}
    for v in vids[:10]:
        for d in {dom(u) for u in URL_RE.findall(v.get('description') or '') if ok(u)}: cnt[d] = cnt.get(d, 0) + 1
    best = max(cnt.items(), key=lambda kv: kv[1], default=(None, 0))
    return 'https://' + best[0] if best[1] >= 3 else ''

_FREEBOX = re.compile(r'^(gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|icloud|me|mac|aol|proton|protonmail|pm|gmx|zoho|mail|fastmail|hey|comcast|verizon|att|sbcglobal|cox|btinternet|sky|bigpond)\.')
def on_site(e, dom):
    """an address on their website that is really theirs: same domain or a free mailbox. Any other company there is the web designer, the theme or a partner"""
    d = (e or '').split('@')[-1].lower(); p = (dom or '').lower().replace('www.', '').split('.')
    root = p[-3] if len(p) >= 3 and len(p[-2]) <= 3 else p[-2] if len(p) >= 2 else p[0]
    return bool(e) and (bool(_FREEBOX.match(d)) or len(root) >= 3 and root in e.lower())
def site_email(url, timeout=6):
    """looks for a contact email on their own website (home, /contact, /about). '' if none. Business owners almost always list one."""
    import urllib.request, html as H
    if not url or not url.startswith('http'): return ''
    base = re.match(r'https?://[^/]+', url).group(0); dom = base.split('//')[1].replace('www.', '').lower()
    try: black = [b.lower() for b in ls().EMAIL_BLACKLIST]
    except Exception: black = []
    # each website is visited once: the answer (email or none) is remembered for 60 days, and a site your antivirus blocks
    # or that doesn't answer is never visited again (Dec 18: Bitdefender flagged two lead sites, and they were retried each time)
    memo = _site_memo(); m0 = memo.get(dom)
    if m0 and (m0.get('blocked') or time.time() - m0.get('t', 0) < 60 * 86400): return (m0.get('e') or '') if on_site(m0.get('e'), dom) else ''
    found = []; first = True
    for path in ('', '/contact', '/contact-us', '/about', '/pages/contact'):
        try:
            req = urllib.request.Request(base + path, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36'})
            page = H.unescape(urllib.request.urlopen(req, timeout=timeout).read(600000).decode('utf-8', 'ignore'))
        except urllib.error.HTTPError:
            first = False; continue   # that page doesn't exist (404): try the next one
        except Exception:
            if first: _site_remember(dom, '', blocked=True); return ''   # blocked by antivirus / firewall, or the site is down: leave it alone
            continue
        first = False
        if re.search(r'(?i)bitdefender|blocked this page', page[:20000]) and len(found) == 0 and path == '':
            _site_remember(dom, '', blocked=True); return ''
        page = re.sub(r'\s*\[\s*at\s*\]\s*|\s+\(at\)\s+', '@', page, flags=re.I)
        for e in re.findall(r'(?:mailto:)?([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})', page):
            e = e.strip('.').lower()
            if re.search(r'\.(png|jpe?g|gif|webp|svg)$', e) or any(b in e for b in black) or 'example.' in e or 'sentry' in e or 'wixpress' in e: continue
            if e not in found and on_site(e, dom): found.append(e)
        if any(dom.split('.')[0] in e for e in found): break
    best = sorted(found, key=lambda e: (dom.split('.')[0] not in e, e.startswith(('noreply', 'no-reply')), len(e)))[0] if found else ''
    _site_remember(dom, best); return best

_SM = {'d': None}; _SM_LOCK = threading.Lock()
def _site_memo():
    with _SM_LOCK:
        if _SM['d'] is None:
            try: _SM['d'] = json.load(open(os.path.join(DATA, 'sites_checked.json'), encoding='utf-8'))
            except Exception: _SM['d'] = {}
        return _SM['d']
def _site_remember(dom, e, blocked=False):
    d = _site_memo()
    with _SM_LOCK:
        d[dom] = {'t': time.time(), 'e': e or '', **({'blocked': True} if blocked else {})}
        try: os.makedirs(DATA, exist_ok=True); write_text(os.path.join(DATA, 'sites_checked.json'), json.dumps(d))
        except Exception: pass

TEAM_ROLES = re.compile(r"(?im)^[^\n]{0,25}?\b(edited|editor|editing|thumbnails?|written|writer|script(?:ed|writer)?|produced|producer|animation|animated|animator|research(?:ed|er)?|motion graphics|sound design|audio|mix(?:ed|ing)|camera|filmed|cinematograph\w*|colou?r(?:ed|ist)?|channel manager|graphics|illustrat\w+|narrat\w+)\b[^\n]{0,6}?(?:by|:|-)\s*\S")
COMPANY = re.compile(r"(?i)\b(media|studios?|network|productions?|official|news|magazine|inc\.?|llc|ltd|gmbh|by the|the athletic|podcasts?\b network|entertainment)\b|\b(our team|we are a team|our writers|our editors|join our team|we're hiring|careers)\b")
def team_signals(info, vids):
    """how many different crew roles they credit + company-run signs -> already has a team?"""
    roles = set()
    for v in vids[:10]:
        for m in TEAM_ROLES.finditer(v.get('description') or ''):
            r = m.group(1).lower()
            r = 'editor' if r.startswith('edit') else 'thumbnails' if r.startswith('thumb') else 'writer' if r.startswith(('writ', 'script')) else 'producer' if r.startswith('produc') else 'animation' if r.startswith('anim') else r
            roles.add(r)
    company = bool(COMPANY.search((info.get('title') or '') + ' ' + (info.get('description') or '')[:800]))
    return roles, company

ORG_RE = re.compile(r"(?i)(&\s*company|\bcompany\b|\buniversity\b|\bcollege\b|\binstitute\b|\bmedicine\b|\bhospital\b|\bbbc\b|\bcnn\b|\bnbc\b|\bpbs\b|\bnews\b|\bfoundation\b|\bministry\b|\bgovernment\b|physics ?wallah|\bpw\b|\bbyju|unacademy|mckinsey|deloitte|stanford|harvard|\bmit\b)")
CARS_RX = re.compile(r"(?i)\b(cars?|car (reviews?|builds?|restoration|detailing|meets?|shows?|vlogs?)|automotive|auto ?detailing|motorcycles?|motorbikes?|moto ?vlogs?|"
                     r"supercars?|hypercars?|jdm|drift(ing)?|mechanics?|dirt ?bikes?|sport ?bikes?|harley|ducati|porsche|ferrari|lamborghini|mustang|corvette|"
                     r"horsepower|dyno|engine swap|project car|car guy|petrolhead|motorsports?|nascar|formula ?1|f1|rally|track day)\b")
# religion: words that settle it on their own, and words that also mean something else ("Faith" is a name, "al pastor" a taco), which need a second one next to them
RELIGION_WHY = 'religion (you skip these)'
_REL_NAME = re.compile(r"(?i)(?:^\W*|\b(?:i'?m|i am|this is|my name is|name'?s|with|by|meet|it'?s|hi|hey|and|&)\s+)(?:faith|christian|christians|christi|trinity)\b(?!\s+(?-i:[a-z]+[^\Ws]\b))(?!\s*(?:$|[|:&-]|and\b|in\b|over\b|for\b|is\b|based|living|life|faith|church|music|worship|women|woman|men|man|mom|teach\w*|apolog\w*|doctrine|history|movies?|films?|books?|bible|talk|walk|youth|family|marriage|parent\w*|dating|reacts?|testimon\w*|podcast|ministr\w*|songs?|perspective|girl|guy|couple|homemak\w*|homeschool\w*|creators?|authors?|artists?))")
_REL_NOT = re.compile(r"(?i)\b(?:(?:al|tacos?(?: de)?) pastor|(?:in )?(?:good|bad|blind) faith|leaps? of faith|faith in humanity|lost faith|faith no more|mirror'?s edge faith|god of war|god of \w+|(?:greek|norse|roman|egyptian|hindu|aztec|sun|sea|war|thunder|moon) gods?|god[- ](?:tier|mode|roll|like|complex)|"
                      r"oh my god|(?:the )?god ?father|lamb of god|lords? of (?:the )?\w+|lord[- ]alge|christian (?:bale|slater|mccaffrey|pulisic|eriksen|dior|louboutin|grey|horner|guzman|wolff?|siriano)|islam makhachev|charlotte church|gods? (?:eater|slayer)|thank god|god (?:loves?|bless(?:es)?) (?:you|u|y'?all)|god damn|for (?:the love of god|christ'?s? sake|god'?s? sake)|spiritual (?:successor|sequel)|church (?:street|road|hill|farm)|"
                      r"(?:the|your|a|an|my) (?:\w+ ){0,2}(?:\w+er'?s|\w+ing|style|fitness|recipe|diy|garden|craft) bible|series bible|bible of (?!god)\w+|abandoned (?:\w+ )?church(?:es)?|church (?:conversion|renovation|restoration|house))\b")
_REL_STRONG = re.compile(r"(?i)\b(?:religio\w*|christian\w*|church|bible|biblical\w*|jesus|yeshua|god'?s (?:word|love|plan|grace|will|kingdom|people|promises?)|word of god|kingdom of god|holy (?:spirit|ghost|bible)|"
                         r"sermons?|prayers?|islam\w*|muslims?|qur'?an|allah|hadith|hindu\w*|bhagavad|buddhis\w*|atheis\w*|apologetics|theolog\w*|catholic\w*|protestant\w*|evangelical\w*|baptist|pentecostal|mormons?|latter[- ]day saints?|"
                         r"jehovah\w*|scriptures?|ministries|devotionals?|discipleship|jesus christ|christ[- ](?:centered|like|follower)|faith[- ]based|faith (?:in|and|&) (?:god|christ|jesus|scripture|family)|"
                         r"walk(?:ing)? (?:in|by) faith|gospel of (?:jesus|matthew|mark|luke|john|christ)|praise (?:and|&) worship|worship (?:songs?|music|leader|team|service)|torah|judaism|shabbat|synagogue)\b")
_REL_WEAK = re.compile(r"(?i)\b(faith|gospel|pastors?|churches|rabbis?|preach(?:er|ers|ing)|worship\w*|christ|god|lord|spiritual\w*|pray(?:ing|s)?|ministry|preach|salvation|psalms?|proverbs|testimony|holy|blessings?|prophe(?:t|cy|tic|cies)|believers?|repent\w*|saints?|disciples?|mosque|rapture|end times)\b")
_REL_GOD = re.compile(r"(?i)\bgod(?: \w+)? (?:says?|said|told|tells?|telling|wants?|sees|knows|gives|allows?|promis\w+|reveal\w*|speaks?|sends?|loves?|leads|removes?|removing|teach\w*)\b|\b(?:trust(?:ing)?|loves?|asked|thank(?:ing|s)?|hear(?:ing)?|serv(?:e|ing)|seek(?:ing)?|man of|woman of|word from|message from) (?:in )?god\b|\bgod[- ]fearing\b")
_REL_LABEL = re.compile(r"(?i)relig|\bfaith\b|christian|\bbibl|church|theolog|islam|muslim|quran|gospel|worship|catholic|judaism|jewish|hindu|buddhis|atheis|apologetic|sermon|ministry|scripture|prayer")
class _Religion:
    """looks like a compiled pattern, so every place that goes through AVOID_TOPICS can use it"""
    pattern = 'religion'
    @staticmethod
    def clean(t): return _REL_NAME.sub(' ', _REL_NOT.sub(' ', (t or '').replace('\u2019', "'")))
    def weak(self, t): t = self.clean(t); return {re.sub(r's$', '', w.lower()) for w in _REL_WEAK.findall(t)} | ({'god speaks'} if _REL_GOD.search(t) else set())
    def search(self, t):
        t = self.clean(t); m = _REL_STRONG.search(t)
        if m: return m
        return _REL_WEAK.search(t) if len(self.weak(t) - {'god'}) >= 2 else None
    def channel(self, title, about, videos, niche='', by_ai=False):
        """is the whole channel about religion? Names and one-off words don't count; several signs together do"""
        if by_ai: return bool(_REL_LABEL.search(niche or ''))   # Claude read their videos: a fitness coach with "faith" in the about text stays
        about = (about or '')[:400]; vt = [v for v in videos or [] if v]
        if self.search(title) or self.search(about): return True
        core = {'faith', 'gospel', 'pastor', 'worship', 'christ', 'god speaks', 'ministry', 'pray', 'praying'}
        w = self.weak((title or '') + ' . ' + about)
        if len(w) >= 2 and w & core: return True
        hard = sum(1 for v in vt if self.search(v)); soft = sum(1 for v in vt if self.weak(v) & core or self.search(v))
        return hard >= max(3, len(vt) * 0.35) or (soft >= max(3, len(vt) * 0.35) and (hard >= 1 or bool(w & core) or (soft >= len(vt) * 0.5 and not re.search(r'(?i)myth|greek|norse|zeus|kratos|pantheon|lore\b', ' '.join([title or '', about] + vt))))) or bool(w & core and hard >= 2)
RELIGION = _Religion()
# Dec 26 (Ritch): money coaching, business coaching and investing are welcome again. What stays out is the get-rich kind
MMO_WHY = 'make money online / side hustles (you skip these)'; TECH_WHY = 'real estate, law, crypto or day trading (you skip these)'
OLD_MONEY_WHY = ('money / business coaching (you skip these)', 'investing / business talk (you skip these)')
class _MakeMoney:
    """looks like a compiled pattern, like RELIGION. "Passive income" once in an investor's about text is not a get-rich channel; "make money online" is"""
    HARD = re.compile(r"(?i)\b(make (?:\w+ )?money (?:online|from home|on autopilot|with ai|while you sleep)|making money online|earn money online|online income|clickfunnels|amazon fba|dropship\w*|affiliate market\w*|smma|get rich quick)\b")
    SOFT = re.compile(r"(?i)\b(passive income|side[- ]?hustl\w*|money[- ]making)\b")
    pattern = 'make money online'
    def search(self, t): t = t or ''; return self.HARD.search(t) or self.SOFT.search(t)
    def channel(self, title, about, videos):
        about = (about or '')[:400]; vt = [v for v in videos or [] if v]
        return bool(self.search(title) or self.HARD.search(about) or len({m.group(0).lower() for m in self.SOFT.finditer(about)}) >= 2 or sum(1 for v in vt if self.search(v)) >= max(3, len(vt) * 0.35))
MMO = _MakeMoney()
SKIP_LABEL = re.compile(r"(?i)real estate|house flipping|\blaw\b|legal|lawyer|crypto|bitcoin|forex|day trading|^trading$|options trading|affiliate market|dropship|make money|making money|side hustle|passive income|accounting")

# ---- the "Business owners" button on the Leads page ----
# The search a lead came from says nothing (12,000 gaming channels were found by "business" searches). Their category and what they say about themselves does.
# channels people watch for fun, news, collecting... and the kinds Ritch skips: never "a business owner", whatever their about text says
_OWN_NOT = re.compile(r"(?i)gam(?:e|es|er|ing)\b|esports|roblox|minecraft|pok[eé]mon|nintendo|rpgs?\b|vtub|streaming|speedrun|simulator|simulation|\bsims?\b|film(?!making)|movies?|\btv\b|televis|cinema|anime|manga|cartoon|comics?\b|star wars|star trek|disney|"
    r"vlog|lifestyle|slow living|entertain|celebrit|pop culture|nostalgia|royal|reality|drama\b|gossip|comed|prank|skit|commentary|reaction|reacting|storytime|stories|storytelling|fiction|horror|paranormal|haunt|ghost|cryptid|crime|myster|murder|police|"
    r"mytholog|folklore|conspirac|documentar|video essay|history|archaeolog|dinosaur|geograph|weather|disaster|news|politic|geopolit|government|society|culture|podcast|interview|review|unbox|haul|deals|coupon|asmr|ambient|mukbang|challenge|trivia|quiz|riddle|"
    r"sports?$|sports? (?:cards|betting|game)|^sport|football|soccer(?! coach)|basketball|baseball|hockey|rugby|cricket$|wrestling|esport|nfl|nba|racing|motorsport|formula|collect|trading cards?|\bcards?\b(?! making)|\btcg\b|toys?\b|dolls?\b|lego|figures|gunpla|diecast|model (?:kit|train|rail|build)|scale model|railway|railroad|trains?\b|theme park|amusement|roller coaster|cruise|"
    r"(?:amateur|ham) radio|tarot|astrolog|horoscop|psychic|spiritualit|divination|gambl|casino|slot|poker|lottery|k-?pop|music (?:react|video)|hip hop|pop music|animal(?:s|ed)?(?: &| rescue|$)|wildlife|nature|space$|astronom|knowledge|hobby|"
    r"real estate|property|house flip|\blaw\b|legal|lawyer|crypto|bitcoin|forex|day trading|^trading|options trading|affiliate|dropship|make money|side hustle|passive income|online income|remote jobs|gig work|relig|faith|christian|bible|church|\bcars?\b|vehicle|automotive|motorcycl|motocross|trucks?\b|truck|kids|parenting|family|\brvs?\b|military|guns?\b|firearm|adult content|cannabis|tax\b|accounting")
_OWN_SELL = re.compile(r"(?i)\b(?:(?:i|we) (?:help|coach|train|teach|mentor|work with) (?:\w+[ ,&-]+){0,5}?(?:people|women|men|clients?|business(?:es)?|owners?|entrepreneurs?|founders?|professionals?|students?|beginners?|adults?|families|homeowners?|individuals|creators?|coaches|artists|freelancers|leaders|teams|companies|athletes|runners|golfers|players|dogs?)\b|"
    r"my (?:own )?(?:\w+ )?(?:business|company|studio|clinic|practice|shop|store|academy|school|salon|bakery|restaurant|caf[eé]|gym|agency|firm|brand|nursery|workshop|online course|courses?|program(?:me)?|coaching|services?|clients?|patients?|students)\b|"
    r"our (?:\w+ )?(?:business|company|studio|clinic|practice|shop|store|academy|school|salon|bakery|restaurant|caf[eé]|gym|agency|firm|nursery|courses?|program(?:me)?s?|coaching|services|clients|customers|patients|students|products|showroom)\b|"
    r"(?:co-?)?founder|co-?owner|owner (?:of|and|&|at)|business owner|(?:i|we) (?:own|run|founded|opened|started) (?:a|an|my|our|the) (?:\w+ ){0,3}(?:business|company|studio|clinic|practice|shop|store|academy|school|salon|bakery|restaurant|gym|agency|firm|farm|brand)|\bceo\b|"
    r"(?:life|business|health|fitness|money|financial|career|vocal|voice|singing|speaking|writing|executive|leadership|mindset|nutrition|running|golf|tennis|swim|strength|performance|online|certified|sleep|adhd|productivity|marketing|sales|relationship|chess|dance|book|creative|confidence|public speaking|communication|english|weight loss) coach(?:ing)?|"
    r"(?:1|one)[ :-]*(?:on|to|:)[ :-]*(?:1|one)|private (?:lessons?|coaching|sessions?|tuition)|online (?:lessons?|courses?|classes|coaching|academy|school|training|program(?:me)?s?|workshops?|store|shop)|book (?:a|an|your|in) (?:free |discovery |strategy )*(?:call|lesson|session|consult\w*|appointment|class)|free (?:consult\w*|discovery call|quote|estimate|training|masterclass|webinar)|work with (?:me|us)\b|"
    r"masterclass|consult(?:ant|ancy|ing|ation)s?|enrol(?:l|ling|lment)?\b|personal trainer|physical therapist|physiotherapist|chiropract\w+|dietiti?an|nutritionist|psychotherapist|licensed (?:\w+ ){0,3}(?:therapist|counsel\w+|psychologist|contractor|electrician|plumber|esthetician|professional)|board[- ]certified|osteopath|dentist|dermatologist|"
    r"certified (?:\w+ ){0,3}(?:trainer|instructor|coach|teacher|planner|advis[eo]r|nutrition\w*)|(?:yoga|pilates|fitness|golf|dance|piano|guitar|violin|music|art|drum|bass|vocal|singing|ski|swim|language|spanish|english|french|german|italian|japanese) (?:teacher|instructor|tutor)|dog trainer|financial (?:advis[eo]r|planner|educator)|wealth (?:manager|advis[eo]r)|portfolio manager|"
    r"contractors?|remodeling company|landscap(?:er|ing) (?:company|business)|we (?:build|install|design|sell|offer|provide|manufacture|specialize)|family[- ](?:owned|run)|small business)\b")
# a job someone had, or who the videos are for, is not a business of their own
_OWN_NO = re.compile(r"(?i)\b(?:my (?:youtube |other |second |main )?(?:channel|patreon)s?|former|ex|retired|quit my|left my|used to (?:be|own|run)|business (?:inquir\w*|enquir\w*|email|contact|only|related)|for (?:all )?business)\b(?: (?:\w+ ){0,3}?(?:founder|ceo|owner|coach|consultant|teacher|trainer))?")
_OWN_YOU = re.compile(r"(?i)\b(?:i|we) (?:help|coach|train|teach|mentor) (?:\w+[ ,&-]+){0,5}?you\b")   # "I help you buy a laptop" is a reviewer, unless they also sell something
_OWN_OUT = re.compile(r"(?i)\b(?:day trad\w*|forex|options? trad\w*|futures trad\w*|prop firm|law firm|attorney|realtor|real estate (?:agent|broker|investor))\b")
_OWN_MEMO = {}
def is_owner(l):
    """does this lead run a business (coach, teacher, expert, trade, shop, company)? Entertainment, news, hobby collecting and the kinds Ritch skips are not"""
    k = (l.get('niche'), l.get('title'), l.get('about'), l.get('reasons')); c = l.get('channel_id'); m = _OWN_MEMO.get(c)
    if m and m[0] == k: return m[1]
    v = _is_owner(*k); _OWN_MEMO[c] = (k, v); return v
def _is_owner(niche, title, about, reasons):
    if _OWN_NOT.search(niche or '') or (niche or '') in SKIP_NICHES: return False
    text = (title or '') + ' . ' + _OWN_NO.sub(' ', (about or '')[:900])
    if _OWN_OUT.search(text) or MMO.HARD.search(text): return False
    if _OWN_SELL.search(text): return True
    r = ' | '.join(str(x) for x in reasons or [])
    if SELLS in r or 'own website' in r:
        if _OWN_YOU.search(text): return True
    return bool(re.search(r"money signals: [^|]*\b(?:Coaching|Consulting|Course|Workshop)", r)) and ('own website' in r or 'runs a business' in r)

# ---- the business score (Ritch, Dec 26: "anyone who has a business, who has the money to pay me", "the scores better be actually accurate", "they better be great") ----
# Great = proof, in their own words, that they sell something of their own + a person who films long videos + no team or editing done elsewhere + an email. Few subscribers don't count against them: the business pays, not the views.
_OFFER = [   # (what they sell, how sure, the words that prove it)
 ('coaching or lessons', 3, r"(?:book|schedule|apply for|sign up for|request|get|claim|grab) (?:a |an |your |my |in )?(?:free |private |paid |complimentary |discovery |strategy |clarity |intro\w* |initial |15[- ]min\w* |30[- ]min\w* |1[ :-]*(?:on|to|:)[ :-]*1 |one[- ]on[- ]one |coaching |virtual |online |personal )*(?:call|consult\w*|lesson|session|appointment|assessment|coaching)\b"),
 ('coaching or lessons', 3, r"\b(?:(?:my|our|offer(?:ing)?|provide|private|personal|online|virtual|live) (?:[\w&'-]+ ){0,3}|1[ :-]*(?:on|to|:)[ :-]*1 (?:\w+ )?|one[- ](?:on|to)[- ]one (?:\w+ )?)(?:coaching|mentoring|mentorship|consult(?:ing|ations?|ancy)|tutoring|lessons|tuition)\b"),
 ('coaching or lessons', 3, r"\b(?:coaching|consult(?:ing|ations?)|private lessons|online lessons|mentorship) (?:with me|program\w*|packages?|sessions?|services?|inquir\w*|available)\b|\b(?:coaching|consult(?:ing|ations?)|lessons|mentorship)[^\n]{0,25}https?://"),
 ('coaching or lessons', 3, r"\bwork (?:with (?:me|us) )?(?:1[ :-]*(?:on|to|:)[ :-]*1|one[- ]on[- ]one|privately|personally|directly)\b|\bwork with (?:me|us)(?: here)?\W{0,6}https?://|calendly\.com/\S+|tidycal\.com/\S+|acuityscheduling\.com\S*"),
 ('a course or program', 3, r"\b(?:my|our) (?:[\w&'-]+ ){0,4}(?:courses?|masterclass(?:es)?|academy|bootcamp|coaching program\w*|training program\w*|membership site|online school|workshops)\b"),
 ('a course or program', 3, r"\b(?:courses?|masterclass|academy|bootcamp|workshops?|program(?:me)?|training)\b[^\n.!?]{0,30}(?:https?://|www\.)|\b(?:enrol|enroll|enrol?lment) (?:in|now|today|is open|here|for)\b|\bonline (?:courses|classes|academy|school)\b"),
 ('a course or program', 3, r"\S*(?:kajabi\.com|teachable\.com|thinkific\.com|podia\.com|skool\.com|mykajabi|udemy\.com/course|systeme\.io)\S*"),
 ('their own products', 3, r"\b(?:my|our) (?:[\w&'-]+ ){0,2}(?:shop|store|products?|product line|book|books|patterns|e-?books?|planners?|templates|app|supplements?|brand|collection|kits?)\b[^\n.!?]{0,40}(?:https?://|www\.|available|on sale|for sale|restock\w*)|\bshop (?:my|our) \w+"),
 ('their own products', 3, r"\S*(?:myshopify\.com|etsy\.com/(?:shop|listing|uk/shop)|\.etsy\.com|gumroad\.com|stan\.store|payhip\.com|ravelry\.com/(?:designers|stores))\S*"),
 ('their own products', 2, r"\bwe (?:sell|ship|manufacture|handcraft|make and sell)\b|\b(?:visit|browse) (?:my|our) (?:[\w&'-]+ ){0,2}(?:shop|store|website|showroom)\b"),
 ('a service or clinic', 3, r"\b(?:my|our) (?:[\w&'-]+ ){0,3}(?:clinic|private practice|practice|salon|gym|agency|firm|bakery|restaurant|caf[eé]|nursery|showroom|clients|patients|customers)\b|\bour (?:[\w&'-]+ ){0,2}studio\b"),
 ('a service or clinic', 3, r"\b(?:free|request an?|get an?) (?:quote|estimate)s?\b|\b(?:i|we) (?:run|own|opened) (?:a|an|my|our) (?:[\w&'-]+ ){0,3}(?:business|company|clinic|practice|studio|salon|gym|agency|firm|bakery|restaurant|caf[eé]|nursery|shop|store)\b"),
 ('a business of their own', 3, r"\b(?-i:(?:[Oo]wner|OWNER|[Ff]ounder|FOUNDER|CEO|[Cc]o-?[Oo]wner|[Cc]o-?[Ff]ounder)(?: ?(?:&|and|/) ?(?:CEO|[Oo]wner|[Ff]ounder|[Cc]reator|[Hh]ead \w+))? (?:of|at|@) ?(?:the |The )?[@A-Z][\w&'.]+)"),
 ('a business of their own', 2, r"\b(?:my|our) (?:[\w&'-]+ ){0,2}(?:company|business)\b|\bwe (?:specialize in|install|serve|treat) (?!vlog|video)|\b(?:owner|co-?owner|founder|co-?founder|ceo) (?:of|at|and)\b(?! this| the channel)|\bbusiness owner\b"),
]
_OFFER = [(w, n, re.compile('(?i)' + rx)) for w, n, rx in _OFFER]
_OFF_W = [('call', 'consult', 'lesson', 'session', 'appointment', 'assessment', 'coaching'), ('coaching', 'mentor', 'consult', 'tutoring', 'lessons', 'tuition'), ('coaching', 'consult', 'lessons', 'mentorship'), ('work ', 'hire me', 'calendly', 'tidycal', 'acuity'),
          ('course', 'masterclass', 'academy', 'bootcamp', 'program', 'membership site', 'online school', 'workshops'), ('http', 'www.', 'enrol', 'online c', 'online a', 'online s'), ('kajabi', 'teachable', 'thinkific', 'podia', 'skool', 'udemy', 'systeme'),
          ('my ', 'our '), ('myshopify', 'etsy', 'gumroad', 'stan.store', 'payhip', 'ravelry'), ('we ', 'visit', 'browse'), ('my ', 'our '), ('quote', 'estimate', ' run ', ' own ', 'opened'), ('owner', 'founder', 'ceo'), ('company', 'business', 'we ', 'owner', 'founder', 'ceo')]   # none of these words = no need to look closer (6 times faster)
assert len(_OFF_W) == len(_OFFER)
_OFFER_NO = re.compile(r"(?i)\b(?:my (?:youtube |other |second |main |gaming )?channel|patreon|business (?:inquir\w*|enquir\w*|email|contact|only)|merch\w*|t-?shirts?|hoodies?|affiliate|discount|% ?off|shopltk\S*|ltk|liketoknow|shopmy|storefront|(?:my|our) picks|shop (?:my|our) (?:look|home|outfit|fave\w*|favou?rites)|(?:use|with) (?:my |the )?code|coupon|promo|amazon\.\w+|amzn\.to|imp\.i\d*\w*|\w+\.(?:sjv|pxf|evyy|7eer|ojrq)\.\w+|sponsor\w*|skillshare|brilliant\.org|squarespace|audible|"
                       r"former(?:ly)?|creator-spring|teespring|redbubble|spreadshirt|teepublic|spri\.ng|fourthwall|bonfire\.com|ex-|retired|used to|quit my|left my|i (?:took|bought|attended|joined)|my favou?rite|wish ?list|wishlist|my (?:camera|desk|setup|kit) )\b")
_HOBBY = re.compile(r"(?i)\b(?:my hobby|as a hobby|just for fun|for fun|i am not a professional|just a (?:simple )?(?:guy|girl|dude|mom|mum|dad)|sharing my journey|my (?:life|journey) (?:as|in)|come along|follow along|day in my life|vlogs?)\b")
def offers(l):
    """what this lead sells of their own, with the words that prove it: [(what, sure 1-3, proof)], surest first. Affiliate links, merch, Patreon and other people's courses don't count"""
    out = {}
    for text, vid in ((l.get('about') or '', 0), (l.get('video_snips') or '', 1)):
        low = text.lower()
        for (what, sure, rx), ws in zip(_OFFER, _OFF_W):
            if not any(x in low for x in ws): continue
            off = 1 if vid and what in ('their own products', 'a business of their own', 'a service or clinic') else 0   # links under a video are often other people's shops; a course or coaching offer there is theirs
            if out.get(what, (0,))[0] >= sure - off: continue
            for m in rx.finditer(text):
                a, b = m.start(), m.end(); line0 = text.rfind('\n', 0, a) + 1; line1 = text.find('\n', b); line1 = len(text) if line1 < 0 else line1
                near = text[max(line0, a - 45):min(line1, b + 45)]
                if _OFFER_NO.search(near): continue
                if what == 'a business of their own' and (l.get('title') or '').strip() and re.sub(r'\W', '', l['title']).lower()[:12] in re.sub(r'\W', '', text[a:b + 40]).lower(): continue   # "owner of <this channel>" proves nothing
                q0 = max(line0, a - 25); q1 = min(line1, b + 45); q = text[q0:q1]
                if q0 > line0: q = q.split(' ', 1)[-1]
                if q1 < line1 and ' ' in q: q = q.rsplit(' ', 1)[0]
                out[what] = (sure - off, re.sub(r'https?://(?:www\.)?|\s+', lambda z: '' if z.group(0).strip() else ' ', q).strip(' -|:>→👉•*"\u201c\u201d')[:110]); break
    return sorted(((w, n, q) for w, (n, q) in out.items()), key=lambda x: -x[1])
_FREEMAIL = re.compile(r"(?i)@(?:gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|icloud|me|mac|aol|proton(?:mail)?|pm|gmx|mail|zoho|btinternet|comcast|sbcglobal|verizon)\.")
_TEAM_R = re.compile(r"already has a team|likely has a team")
_DONE_R = re.compile(r"now outside your filters|very little talking")
_GETRICH = re.compile(r"(?i)(?:sell(?:ing)?|make|making) (?:\w+ ){0,3}digital products?|on autopilot|faceless|without showing your face|side income|ai (?:business|agency) from|start(?:ing)? (?:their own|your own|an?) ai (?:business|agency)|prop firm|funded (?:trader|account)|profitable trader|trading strateg|ai money|money[- ]making|side ?hustle|\bkdp\b|\b(?:make|makes|making|made) \$?\d+k\b|\b(?:make|makes|made|making|earn|earns|earned|earning)\b[^.|\n]{0,24}\$ ?\d[\d,.]*k?\b[^.|\n]{0,8}(?:a|per|/|every) ?(?:month|day|week)")
_BIZ_MEMO = {}
_NEVER = re.compile(r"(?i)real estate|property|house flip|\blaw\b|legal|lawyer|crypto|bitcoin|forex|trading|affiliate|dropship|make money|side hustle|passive income|online income|relig|faith|christian|bible|church|\bcars?\b|vehicle|automotive|motor|truck|kids|parenting|family|military|guns?\b|firearm|politic|geopolit|government|podcast|interview|commentary|celebr|gossip|drama|tax\b|accounting|adult|cannabis|gambl|casino|gam(?:e|es|er|ing)\b|rpgs?\b|esport|speedrun|roblox|minecraft|paranormal|conspirac|ghost|cryptid|news|crime|murder|trivia|quiz|film|movie|\btv\b|reaction|reacting")
def _sells_anyway(l):
    """filed under vlogs, storytelling, sports...: still a business when their own about text sells coaching, a course or a service"""
    n = l.get('niche') or ''
    if not _OWN_NOT.search(n) or _NEVER.search(n) or n in SKIP_NICHES: return False
    t = (l.get('title') or '') + ' . ' + (l.get('about') or '')
    if _OWN_OUT.search(t) or MMO.HARD.search(t): return False
    return any(s >= 3 and w != 'their own products' for w, s, q in offers({'about': l.get('about')}))
def biz_fit(l):
    """None = no business owner. Else {'score', 'tier', 'why': [plain words], 'proof': what they sell in their own words, 'no': [what keeps them from Great]}"""
    k = tuple(l.get(x) for x in ('niche', 'title', 'about', 'reasons', 'website', 'email', 'median_views', 'subs', 'country', 'video_snips', 'latest_video', 'email_check')); c = l.get('channel_id'); m = _BIZ_MEMO.get(c)
    if m and m[0] == k: return m[1]
    v = _biz_fit(l) if l.get('mode') != 'manual' and (is_owner(l) or _sells_anyway(l)) else None; _BIZ_MEMO[c] = (k, v); return v
def _biz_fit(l):
    r = ' | '.join(str(x) for x in l.get('reasons') or []); F = offers(l); W, NO = [], []; about = l.get('about') or ''
    # 1) proof of a paid offer: 45 points
    top = F[0][1] if F else 0; s = {3: 34, 2: 22, 1: 12}.get(top, 0) + (6 if len([f for f in F if f[1] >= 2]) >= 2 else 0) + (5 if l.get('website') or 'own website' in r else 0); s = min(s, 45)
    if F:
        o = [f[0] for f in F if f[0] != 'a business of their own'][:2]; W.append(('sells ' if o[0] != 'a service or clinic' else 'has ') + ' and '.join(o) if o else 'runs a business of their own')
    kinds = [f[0] for f in F if f[1] >= 3]
    if not kinds: NO.append('no clear proof they sell something')
    elif kinds == ['their own products'] and not ((l.get('median_views') or 0) >= 5000 and ('sponsors on' in r or 'own website' in r or l.get('website'))): NO.append('a small shop, little sign of money')
    vt = l.get('video_titles') or []
    if re.search(r'(?i)tarot|astrolog|psychic|horoscope|zodiac', (l.get('niche') or '') + ' ' + (l.get('title') or '') + ' ' + about[:300]): NO.append('tarot and star sign readings: long talks that hardly need editing')
    if _GETRICH.search((l.get('title') or '') + ' ' + about + ' ' + ' '.join(str(t) for t in vt)): NO.append('teaches making money online')
    if re.search(r'(?i)pantyhose|shoeplay|fetish|lingerie try', about): NO.append('sexual content')
    if len(vt) >= 4 and sum('#' in str(t) for t in vt) > len(vt) / 2: NO.append('mostly Shorts lately')
    if l.get('website') or 'own website' in r: W.append('own website')
    # 2) money: 20
    mny = 0; n = re.search(r'sponsors on (\d+)', r); mv = l.get('median_views') or 0
    if re.search(r'credits an editor|pays an editor', r): mny += 8; W.append('already pays an editor')
    if n: mny += 5; W.append(f'sponsors on {n.group(1)} recent videos')
    elif 'has a sponsor' in r: mny += 3
    em = (l.get('email') or '').strip()
    if em and not _FREEMAIL.search(em): mny += 5
    mny += 8 if mv >= 10000 else 6 if mv >= 3000 else 4 if mv >= 1000 else 2 if mv >= 300 else 0
    if mv >= 1000: W.append(f'about {int(mv):,} views a video')
    if str(l.get('country') or '').upper() in HIGH_PAY_COUNTRIES: mny += 4
    s += min(mny, 20)
    # 3) needs an editor: 20
    nd = 6; m = re.search(r'([\d.]+) long videos/week', r); up = re.search(r'(\d+)\+? uploads in 60 days', r)
    if 'no editor credited' in r: nd += 4
    if m and 'ideal' in r: nd += 6; W.append(f'{m.group(1)} long videos a week')
    elif up and int(up.group(1)) >= 2: nd += 3
    if 'may be overwhelmed' in r or 'not in the latest' in r: nd += 4; W.append('their editor may have left' if 'not in the latest' in r else 'uploads slowing down')
    if 'room to improve' in r: nd += 2
    s += min(nd, 20)
    # 4) can be reached: 15
    if em and (l.get('email_check') or {}).get('ok') is not False: s += 15 if not re.match(r'(?i)(?:info|support|hello|contact|admin|office|sales|press|help|team)@', em) else 11
    else: NO.append('no email found')
    # what rules out Great, however many points
    try: age = (_now().date() - datetime.fromisoformat(str((l.get('latest_video') or {}).get('published'))[:10]).date()).days
    except Exception: age = 999
    if age > 60: NO.append('no new video for two months'); s -= 8
    if _TEAM_R.search(r): NO.append('already has a team'); s -= 12
    if 'too much volume' in r: NO.append('posts too many long videos a week'); s -= 10
    if 'usually lower budgets' in r: NO.append('usually lower budgets'); s -= 12
    if _DONE_R.search(r): NO.append('outside your filters'); s = min(s, 30)
    if not m and not (up and int(up.group(1)) >= 2): NO.append('rarely posts')
    if mv < 200: NO.append('almost nobody watches yet'); s -= 6
    if _HOBBY.search(about[:500]) and top < 3: NO.append('reads like a hobby'); s -= 8
    s = max(0, min(100, round(s))); tier = 'HIGH' if s >= GREAT and not NO else 'MEDIUM' if s >= 42 else 'LOW'
    if tier != 'HIGH': s = min(s, GREAT - 1)
    return {'score': s, 'tier': tier, 'why': W, 'proof': F[0][2] if F else '', 'offers': [f[0] for f in F], 'no': NO}
GREAT = 72
_EARN = re.compile(r"(?i)(?:patreon\.com/\S+|sponsored by [^\n]+|thanks to [^\n]{1,40} for sponsoring|today'?s sponsor|ko-fi\.com/\S+|/join\b|(?:my|our|the) (?:merch|store|shop)\b[^\n]*https?://\S+|edited by[^\n]+|editor ?[:-][^\n]+)")
def creator_fit(l):
    """creator channels, as strict but with their own proof: Great needs something that shows the channel earns money. High views alone don't. Scored apart from the business owners"""
    r = ' | '.join(str(x) for x in l.get('reasons') or []); ms = ' '.join(re.findall(r'money signals: ([^|]*)', r)); W, NO = [], []
    n = re.search(r'sponsors on (\d+) recent', r)
    if n: W.append(f'sponsors on {n.group(1)} recent videos')
    elif 'has a sponsor' in r: W.append('has a sponsor')
    if FANS in r or re.search(r'Patreon|Membership|Paid Subscription', ms): W.append('fans pay for a Patreon or membership')
    if 'Merch/Shop' in ms: W.append('sells merch')
    F = [f for f in offers(l) if f[1] >= 2]
    if F: W.append('sells ' + F[0][0])
    if re.search(r'credits an editor|pays an editor', r): W.append('already pays an editor')
    m = _EARN.search((l.get('video_snips') or '') + '\n' + (l.get('about') or '')); q = F[0][2] if F else ''
    if m and not q: q = re.sub(r'https?://(?:www\.)?|\s+', lambda z: '' if z.group(0).strip() else ' ', m.string[max(m.string.rfind('\n', 0, m.start()) + 1, m.start() - 40):m.end()]).strip(' -|:>→👉•*')[:110]
    if not W: NO.append('no proof the channel earns money')
    if not l.get('email'): NO.append('no email found')
    s = int(l.get('score') or 0); tier = l.get('tier')
    if tier == 'HIGH' and NO[:1] == ['no proof the channel earns money']: tier, s = 'MEDIUM', min(s, 61)   # a missing email doesn't make a channel worse, only unreachable: the list already puts those last
    return {'score': s, 'tier': tier, 'why': W, 'proof': q, 'offers': [], 'no': NO}
RATE_V = 2
def _rate_key(l):
    v = str((l.get('latest_video') or {}).get('published') or '')[:10]
    try: old = (_now().date() - datetime.fromisoformat(v).date()).days > 60
    except Exception: old = True
    return zlib.crc32(repr((RATE_V, old, l.get('about'), l.get('video_snips'), l.get('reasons'), l.get('niche'), l.get('email'), l.get('website'), l.get('median_views'), (l.get('email_check') or {}).get('ok'), l.get('title'))).encode('utf-8', 'replace'))
def rate(l, base=None):
    """the final score of a lead -> what to save on it, or {} when nothing it depends on has changed. base = its fresh score from analyze(); saved leads keep theirs in 'base'"""
    if l.get('mode') == 'manual': return {}
    k = _rate_key(l)
    if base is None and l.get('rated') == k: return {}
    b = base or l.get('base') or [l.get('score') or 0, l.get('tier')]; x = dict(l, score=b[0], tier=b[1]); f = biz_fit(x)
    if f and 'outside your filters' in ' '.join(str(r) for r in l.get('reasons') or []): f = None   # your own filters win: it stays where it was
    kind = 'biz' if f else ''
    if not f and base is None and b[1] != 'HIGH' and not l.get('fit'): return {}   # an ordinary creator lead keeps its score: nothing to write
    f = f or creator_fit(x)
    return {'rated': k, 'base': list(b), 'score': f['score'], 'tier': f['tier'], 'fit': {'k': kind, 'why': f['why'][:5], 'proof': f['proof'], 'no': f['no'][:3]}}
def rate_all(nap=0.0, stop=lambda: False):
    """every lead not worked on yet, by the current rules. The first time takes a minute in the background, after that only leads that changed"""
    ids = [l['channel_id'] for l in leads_ro() if (l.get('status') or 'new') in ('new', 'skip')]; idx = _index(); n = 0
    for i in range(0, len(ids), 400):
        if stop(): break
        U = {}
        for c in ids[i:i + 400]:
            l = idx.get(c)
            if l:
                u = rate(l)
                if u: U[c] = u
            if nap: time.sleep(nap)
        if U:
            def f(L, U=U):
                for x in L:
                    if x['channel_id'] in U and (x.get('status') or 'new') in ('new', 'skip'): x.update(U[x['channel_id']])
            mutate(f, U); n += len(U)
            idx = _index()
    return n
AVOID_TOPICS = [
    (CARS_RX, 'cars / motorcycles (you skip these)'),   # Ritsu, Dec 10
    # Ritch's picks, Oct 31: no podcasts, no military history, no family channels. Dec 26: money coaching, business coaching and investing are welcome again, get-rich channels are not
    (MMO, MMO_WHY),
    (re.compile(r"(?i)\b(podcast|pod cast|full episode)\b"), 'podcast (you skip these)'),
    (re.compile(r"(?i)\b(ww1|ww2|wwii|world war|military history|warfare|wehrmacht|nazis?|third reich|vietnam war|korean war|war documentary|"
                r"battle of (the )?\w+|d-day|tank battles?|fighter jets?)\b"), 'military / war history (you skip these)'),
    (re.compile(r"(?i)\b(family vlogs?|family channel|our family|mom of \d+|dad of \d+|mum of \d+|family of \d+|homeschool\w*|our kids|kids react)\b"), 'family channel (you skip these)'),
    (re.compile(r"(?i)\b(politics?|political|democrats?|republicans?|liberals?|conservatives?|trump|biden|maga|leftist|right[- ]wing|left[- ]wing|elections?|congress|parliament|socialism|communism|woke)\b"), 'politics (you skip these)'),
    (RELIGION, RELIGION_WHY),
    (re.compile(r"(?i)\b(drama|spill(ing)? the tea|tea time|exposing|got cancel(l)?ed|callout|scandal|downfall of|gossip)\b"), 'drama / tea (you skip these)'),
    (re.compile(r"(?i)\b(gore|gory|graphic violence|disturbing footage|real death|brutal kill|dismember\w*|autopsy|crime scene photos)\b"), 'gore (you skip these)'),
    (re.compile(r"(?i)\b(nsfw|onlyfans|sexy|thirst trap|hentai|lewd|adult content|stripper|fetish|shoeplay|pantyhose)\b|18\+"), 'sexual content (you skip these)')]
for _d in (BUSINESS_NICHES, CREATOR_NICHES, ALL_NICHES):   # searches that only find channels on your skip list waste quota
    for _n in list(_d): _d[_n] = [q for q in _d[_n] if not any(rx.search(q) for rx, _ in AVOID_TOPICS)]
DRAMA_RX = next(rx for rx, why in AVOID_TOPICS if why.startswith('drama'))
KIDS_CONTENT = re.compile(r"(?i)\b(nursery rhymes?|kids songs?|songs for (kids|children|toddlers|babies)|for (toddlers|preschoolers|babies)|baby songs?|wheels on the bus|abc song|phonics song|learn colou?rs|kids cartoons?|cartoons? for kids|toddler learning|preschool|for kids|kids & toddlers|for children)\b")
KIDS_GAMING = re.compile(r"(?i)\b(roblox|minecraft|fortnite|(?<!wolf )among us|fall guys|poppy playtime|skibidi|gacha|brookhaven|bedwars|blox ?fruits|pet simulator|toca|bluey|fnaf|five nights|garten of banban)\b")
NATIVE_EN = {'US', 'GB', 'UK', 'CA', 'AU', 'NZ', 'IE'}
EN_OK_ABROAD = {'DE', 'NL', 'CH', 'NO', 'SE', 'DK', 'FI', 'IS', 'BE', 'LU', 'AT', 'FR', 'ES', 'IT', 'PT', 'GR', 'PL', 'CZ', 'EE', 'SI', 'MT', 'CY',
                'SG', 'HK', 'JP', 'KR', 'TW', 'IL', 'AE', 'QA', 'ZA'}   # English-speaking creators living here: budgets are fine   # Ritch: native-English countries only (unknown country is kept)
LOW_BUDGET_COUNTRIES = {'IN', 'PK', 'BD', 'NP', 'LK', 'ID', 'NG', 'EG', 'KE', 'GH', 'ET', 'VN', 'MM', 'KH', 'TR', 'IR', 'IQ', 'DZ', 'MA'}
HIGH_PAY_COUNTRIES = {'US', 'GB', 'CA', 'AU', 'NZ', 'IE', 'DE', 'NL', 'CH', 'NO', 'SE', 'DK'}
def _now(): return datetime.now(timezone.utc)
def _days(iso):
    try: return (_now() - datetime.fromisoformat(iso.replace('Z', '+00:00'))).total_seconds() / 86400
    except Exception: return 9999

# ---------- store ----------
_lock = threading.RLock()   # one writer at a time: searches, email finder, Gmail check and clicks never overwrite each other
BACKUPS = os.path.join(DATA, 'backups')
class LeadsFileDamaged(Exception): pass
def _read(p):
    """all leads from a file, one lead at a time. One json.load of a 340 MB file froze the window for seconds: nothing else in the app could run until it was done"""
    was = gc.isenabled(); gc.disable()   # tens of thousands of new objects made Python look for garbage again and again while loading
    try:
        with open(p, 'rb') as f:
            if f.readline().strip() == b'[':   # one lead per line (how it's saved now)
                out, end, sep, buf = [], False, True, []
                def take():   # 40 leads at a time: they share their field names (200 MB less memory), and the window still gets its turn every few ms
                    if buf:
                        x = json.loads(b'[' + b','.join(buf) + b']')
                        if len(x) != len(buf): raise ValueError('damaged')
                        out.extend(x); buf.clear()
                for ln in f:
                    ln = ln.strip()
                    if end or not ln:
                        if ln: raise ValueError('text after the end')
                        continue
                    if ln == b']': end = True; continue
                    if not sep: raise ValueError('comma missing')
                    sep = ln.endswith(b','); buf.append(ln[:-1] if sep else ln)
                    if len(buf) >= 40: take()
                take()
                if not end: raise ValueError('cut off')
                return out
            f.seek(0); txt = f.read().decode('utf-8')
        n = len(txt); ws = json.decoder.WHITESPACE.match; i = ws(txt, 0).end()
        if txt[i:i + 1] != '[': raise ValueError('not a list')
        out, one = [], json.JSONDecoder().raw_decode; i = ws(txt, i + 1).end()
        if txt[i:i + 1] != ']':
            while True:
                x, i = one(txt, i); out.append(x); i = ws(txt, i).end(); c = txt[i:i + 1]
                if c == ']': break
                if c != ',': raise ValueError('damaged')
                i = ws(txt, i + 1).end()
        if ws(txt, i + 1).end() != n: raise ValueError('text after the end')
        return out
    finally:
        if was: gc.enable()
_LIVE = {'L': None, 'idx': None, 'pos': None, 'disk': None}   # the one in-memory list of leads; the disk copy follows it
_FILE = {'order': None, 'since': set()}   # the leads as they stand in leads.json, line by line, and which changed after it was written: a save copies the lines that didn't change
def _disk_key():
    try: st = os.stat(LEADS_FILE); return (st.st_mtime_ns, st.st_size)
    except Exception: return None
def _read_disk():
    if not os.path.exists(LEADS_FILE):
        if not os.path.exists(LEADS_FILE + '.damaged') and not os.path.exists(LEADS_FILE + '.bak'): return []   # really the first start
    try: return _read(LEADS_FILE)
    except Exception:
        # damaged (e.g. PC shut down mid-save): fall back to the last good copy, never treat it as "no leads"
        cands = [LEADS_FILE + '.bak'] + sorted((os.path.join(BACKUPS, f) for f in (os.listdir(BACKUPS) if os.path.isdir(BACKUPS) else [])), reverse=True)
        for p in cands:
            try:
                d = _read(p)
                try: os.replace(LEADS_FILE, LEADS_FILE + '.damaged'); shutil.copyfile(p, LEADS_FILE)   # put the good copy in its place: with no file there, the next look found "no leads" and saved that
                except Exception: pass
                return d
            except Exception: continue
        raise LeadsFileDamaged('leads.json is damaged and no backup could be read')
JOURNAL = LEADS_FILE + '.journal'   # small changes are appended here (milliseconds); leads.json is rewritten only now and then
def _replay(L, note=None):
    """apply the change journal on top of leads.json (a cut-off last line from a crash is skipped). note(changed, removed) hears which leads it touched"""
    if not os.path.exists(JOURNAL): return L
    pos = {l.get('channel_id'): i for i, l in enumerate(L)}; dead = set(); hit, gone = set(), set()
    with open(JOURNAL, encoding='utf-8') as f:
        for line in f:
            try: r = json.loads(line)
            except Exception: continue
            if not isinstance(r, dict): continue   # junk line: never stop the app from opening
            if isinstance(r.get('l'), dict):
                l = r['l']; c = l.get('channel_id'); i = pos.get(c); hit.add(c); gone.discard(c)
                if i is None or i in dead: pos[c] = len(L); L.append(l)
                else: L[i] = l
            elif isinstance(r.get('d'), str):
                i = pos.pop(r['d'], None); hit.discard(r['d']); gone.add(r['d'])
                if i is not None: dead.add(i)
    if note: note(hit, gone)
    return [l for i, l in enumerate(L) if i not in dead] if dead else L
def loaded():
    """are the leads in memory yet? (the window opens before that, with the saved view)"""
    return _LIVE['L'] is not None
def _live():
    """the live list. Re-read only if the file was changed by something else (a fix script) and we have nothing unsaved."""
    if _LIVE['L'] is not None and (_PEND['t'] or _disk_key() == _LIVE['disk']): return _LIVE['L']   # no waiting for a save or a background job just to look
    with _lock:
        k = _disk_key()
        if _LIVE['L'] is None or (not _PEND['t'] and k != _LIVE['disk']):
            first = _LIVE['L'] is None
            if not first:   # the file was damaged or taken away while the app is open: what's in memory is the newest good copy, write it back
                try: L0 = _read(LEADS_FILE)
                except Exception:
                    _DIRTY['full'] = True; _LIVE['disk'] = k; _schedule(); return _LIVE['L']
            else: L0 = _read_disk()
            order = [l.get('channel_id') for l in L0]; same = k is not None and _disk_key() == k   # not same: a backup was put in its place
            _FILE['order'] = order if same and len(set(order)) == len(order) and None not in order else None
            hit, gone = set(), set()
            L = _replay(L0, lambda h, g: (hit.update(h), gone.update(g)))
            _FILE['since'] = set(hit); _LIVE['disk'] = k if same else _disk_key(); _LIVE['L'] = L; _LIVE['idx'] = _LIVE['pos'] = None
            if first and same:   # version 0 = leads.json exactly as it is on disk: the saved view the window opened with only needs what the journal changed
                if hit or gone: _changed(hit, gone)
            else: _rebuilt()
            gc.freeze()   # the leads stay for as long as the app is open: Python's clean-up no longer walks through millions of values each time (up to a second, everything stopped)
        return _LIVE['L']
def load_leads():
    """your own copy of all leads (safe to change; save with save_leads). Prefer leads_ro/mutate: they don't copy."""
    import pickle
    return pickle.loads(pickle.dumps(_live(), protocol=pickle.HIGHEST_PROTOCOL))
SEARCHING = [0]   # >0 while a search runs: background jobs step aside
_RO_N = [0]   # bumps every time the leads change (the page uses it to skip re-sending the list)
_VER = {}   # channel_id -> version it last changed in; _GONE = [(version, removed channel_id)]; _STRUCT = older versions than this can't be updated, only sent whole
_GONE = []; _STRUCT = [0]
def _changed(cids, gone=()):
    _RO_N[0] += 1; v = _RO_N[0]
    for c in cids: _VER[c] = v
    for c in gone: _VER.pop(c, None); _GONE.append((v, c))
def ver(cid): return (_STRUCT[0], _VER.get(cid, 0))
def _rebuilt(): _RO_N[0] += 1; _STRUCT[0] = _RO_N[0]; _VER.clear(); _GONE.clear()
def changes(v0):
    """what changed after version v0: (channel_ids, removed ids), or None = too long ago, everything"""
    with _lock:
        if v0 < _STRUCT[0] or v0 > _RO_N[0]: return None
        return [c for c, v in _VER.items() if v > v0], [c for v, c in _GONE if v > v0 and c not in _VER]
def leads_ro():
    """all leads, read-only and instant (no copy). NEVER change what it returns; use mutate()/patch()."""
    return _live()
_TL = {'v': None, 'st': {}, 'n': {}, 'w': set(), 'm': set()}; _TLL = threading.Lock()
def _tally():
    """how many leads per status, and who you've done anything with: only looks at what changed since last time (70,000 leads were counted again after every click)"""
    with _TLL:
        with _lock: L = leads_ro(); v = _RO_N[0]; idx = _index(); ch = changes(_TL['v']) if _TL['v'] is not None else None; todo = [(l.get('channel_id'), l) for l in L] if ch is None else [(c, idx.get(c)) for c in ch[0] + ch[1]]
        if ch is None: _TL.update(st={}, n={}, w=set(), m=set())
        st, n, w, m = _TL['st'], _TL['n'], _TL['w'], _TL['m']
        for c, l in todo:
            if c in st:
                o = st.pop(c); n[o] -= 1; w.discard(c); m.discard(c)
                if not n[o]: del n[o]
            if l is None: continue
            s = st[c] = l.get('status', 'new'); n[s] = n.get(s, 0) + 1
            if s not in ('new', 'skip') or l.get('outreach') or l.get('history') or l.get('replied_at'): w.add(c)
            if s == 'new' and l.get('email'): m.add(c)
        _TL['v'] = v; return dict(n), list(w), list(m)
_KEPT = {}   # name -> which leads pass a test, kept up to date
def kept(name, test, key=None, order=True):
    """the leads for which test(lead) is true, in list order: everyone is looked at once, after that only the ones that changed. test may only look at the lead itself;
    if it depends on something else (a date), give that as key. order=False: in any order, for counting. Read-only, like leads_ro"""
    with _TLL:
        K = _KEPT.get(name)
        with _lock: L = leads_ro(); v = _RO_N[0]; idx = _index(); ch = changes(K['v']) if K and K['key'] == key else None; todo = list(L) if ch is None else None
        if ch is None: K = _KEPT[name] = {'key': key, 'ids': {l.get('channel_id') for l in todo if test(l)}}
        else:
            for c in ch[0] + ch[1]:
                l = idx.get(c)
                if l is not None and test(l): K['ids'].add(c)
                else: K['ids'].discard(c)
        K['v'] = v; w = list(K['ids'])
    if order: return _ordered(w)
    idx = _index(); return [idx[c] for c in w if c in idx]
def _ordered(w):
    idx = _index(); pos = _pos(); w = [c for c in w if c in pos and c in idx]; w.sort(key=pos.__getitem__); return [idx[c] for c in w]
def counts(): return _tally()[0]
def worked():
    """the leads you've done anything with (written, sent, answered, skipped by hand...), in list order. Read-only, like leads_ro. The others can't have sent emails, replies or clients"""
    return _pick(1)
def mailable():
    """new leads with an email address, in list order"""
    return _pick(2)
def _pick(i):
    return _ordered(_tally()[i])
def _index():
    L = _live(); x = _LIVE['idx']
    if x is None:
        with _lock: L = _live(); x = _LIVE['idx'] = {l.get('channel_id'): l for l in L}
    return x
def _pos():
    with _lock:
        if _LIVE['pos'] is None: _LIVE['pos'] = {l.get('channel_id'): i for i, l in enumerate(_live())}
        return _LIVE['pos']
def get_lead(cid):
    """one lead (your own copy, safe to change), without copying all of them"""
    import copy
    l = _index().get(cid)
    return copy.deepcopy(l) if l is not None else None
_TOPIC_GENERIC = {'Lifestyle (sociology)', 'Entertainment', 'Knowledge', 'Society', 'Hobby'}
def topic_niches(ids):
    """YouTube's own topic for each channel ({channel_id: niche}); 1 quota unit per 50 channels"""
    out = {}; ids = [i for i in ids if i]
    try: yt = ls().get_youtube_service(0)
    except Exception: return out
    for i in range(0, len(ids), 50):
        try: r = yt.channels().list(part='topicDetails', id=','.join(ids[i:i + 50]), maxResults=50).execute()
        except Exception: continue
        for it in r.get('items', []):
            cats = [u.rsplit('/', 1)[-1].replace('_', ' ').replace('%27', "'") for u in (it.get('topicDetails') or {}).get('topicCategories', [])]
            t = ([c for c in cats if c not in _TOPIC_GENERIC] or cats or [None])[0]
            if t: out[it['id']] = t.lower()
    return out
def topic_lists(ids):
    """all of YouTube's topics for each channel ({channel_id: ['Strategy video game', ...]}); 1 quota unit per 50 channels"""
    out = {}; ids = [i for i in dict.fromkeys(ids) if i]
    try: yt = ls().get_youtube_service(0)
    except Exception: return out
    for i in range(0, len(ids), 50):
        try: r = yt.channels().list(part='topicDetails', id=','.join(ids[i:i + 50]), maxResults=50).execute()
        except Exception: continue
        for it in r.get('items', []):
            out[it['id']] = [u.rsplit('/', 1)[-1].replace('_', ' ').replace('%27', "'") for u in (it.get('topicDetails') or {}).get('topicCategories', [])]
    return out
def relabel(l, topics=None, titles=None):
    """fields that give a lead its real category (from its own videos + YouTube's topic; the search is only a tie-breaker)"""
    import sr_category as K
    if l.get('niche_lock') or l.get('mode') == 'manual': return {}
    sn = l.get('search_niche')
    if sn is None: sn = l.get('niche_old') or l.get('niche') or ''
    tp = topics if topics is not None else (l.get('yt_topics') or [])
    if l.get('niche_ai'):   # Claude already read this channel: its answer stands
        u = {'search_niche': sn}
        if topics is not None: u['yt_topics'] = topics
        return u
    lab, conf, why = K.classify(l.get('title') or '', l.get('about') or '', titles or l.get('video_titles') or [], tp, sn, l.get('query') or '')
    u = {'niche': lab, 'search_niche': sn, 'niche_conf': conf, 'niche_why': why}
    if topics is not None: u['yt_topics'] = topics
    if lab != l.get('niche'): u['proof'] = proof_for(lab, l.get('mode', 'business'))
    return u
def _tag_new_soon(ids):
    """new leads: add YouTube's topics a moment after they're added and re-check the category with them"""
    def run():
        T = topic_lists(ids)
        if not T: return
        def f(L):
            for l in L:
                t = T.get(l.get('channel_id'))
                if t is not None: l.update(relabel(l, t))
        mutate(f, T)
    threading.Thread(target=run, daemon=True).start()
def ai_categorize(n=40):
    """Claude (Haiku) reads ~40 channels' video titles + About + YouTube topics and names their category. -> leads done.
    Raises when no AI is available (the caller retries later)."""
    import sr_category as K, sr_compose as X
    todo = [l for l in leads_ro() if l.get('mode') != 'manual' and not l.get('niche_lock') and not l.get('niche_ai') and (l.get('title') or l.get('video_titles'))]
    if not todo: return 0
    todo.sort(key=lambda l: ((l.get('status') or 'new') != 'new', l.get('niche_conf') or 0))
    batch = [get_lead(l['channel_id']) or l for l in todo[:n]]
    txt, eng = X.ask_ai(K.ai_prompt(batch), timeout=150, light=True)
    got = K.ai_parse(txt, len(batch))
    if not got: raise RuntimeError('Claude gave no categories')
    upd = {}
    for i, l in enumerate(batch):
        lab = got.get(i)
        if not lab: continue
        u = {'niche': lab, 'niche_ai': eng or 'claude', 'niche_why': 'Claude read their videos', 'niche_conf': 0.95}
        if lab in ('cars', 'motorcycles') and (l.get('status') or 'new') == 'new': u.update(status='skip', hidden_why='cars / motorcycles (you skip these)')
        elif (l.get('status') or 'new') == 'new' and RELIGION.channel('', '', [], lab, True): u.update(status='skip', hidden_why=RELIGION_WHY)   # Claude read their videos: they're about religion
        elif (l.get('status') or 'new') == 'new' and SKIP_LABEL.search(lab): u.update(status='skip', hidden_why=MMO_WHY if MMO.search(lab) else TECH_WHY)   # found by a money or investing search, but it's one of the kinds you still skip
        if lab != l.get('niche'): u['proof'] = proof_for(lab, l.get('mode', 'business'))
        upd[l['channel_id']] = u
    def f(Lx):
        for x in Lx:
            if x['channel_id'] in upd and not x.get('niche_lock'): x.update(upd[x['channel_id']])
    if upd: mutate(f, upd); sheet_mark()
    return len(upd)
def hide_avoided(only=None):
    """leads you haven't contacted that are about a topic you skip (cars / motorcycles...): moved to Skipped, never deleted"""
    def f(L):
        n = 0
        for l in L:
            if (l.get('status') or 'new') != 'new' or l.get('mode') == 'manual': continue
            vt = [t for t in (l.get('video_titles') or []) if t]
            for rx, why in AVOID_TOPICS:
                if only and why != only: continue
                if rx is RELIGION: hit = rx.channel(l.get('title'), about_self(l.get('about')), vt, l.get('niche'), True) if l.get('niche_ai') else False   # not read by Claude yet: it does that within minutes and hides it then
                elif rx is MMO: hit = rx.channel(l.get('title'), about_self(l.get('about')), vt)
                else: hit = (str(l.get('niche') or '') in ('cars', 'motorcycles') and rx is CARS_RX) or rx.search((l.get('title') or '') + ' ' + (l.get('about') or '')[:400]) or (vt and sum(1 for t in vt if rx.search(t)) >= max(3, len(vt) * 0.35))
                if hit:
                    l['status'] = 'skip'; l['hidden_why'] = why; l.setdefault('history', []).append({'t': _now().isoformat()[:19], 'status': 'skip'}); n += 1; break
        return n
    n = mutate(f); sheet_mark(); return n
def money_back():
    """Ritch, Dec 26: money coaching, business coaching and investing are welcome again. Leads the app hid only for that come back as To email.
    One you skipped by hand (a second "skip" in its history) or that breaks another rule stays in Skipped. -> (ids that came back, ids to score again)"""
    back, again = [], []
    def f(L):
        for l in L:
            if l.get('mode') == 'manual': continue
            if l.get('status') == 'skip' and l.get('hidden_why') in OLD_MONEY_WHY:
                if sum(1 for h in l.get('history') or [] if h.get('status') == 'skip') != 1 or l.get('outreach'): continue
                why = still_skipped(l)
                if why: l['hidden_why'] = why; continue
                l['status'] = 'new'; l['hidden_why'] = None; l.setdefault('history', []).append({'t': _now().isoformat()[:19], 'status': 'new', 'via': 'money and investing allowed'}); back.append(l['channel_id'])
            elif (l.get('status') or 'new') != 'new' or not any('now outside your filters' in str(r) and any(w in str(r) for w in OLD_MONEY_WHY) for r in l.get('reasons') or []): continue
            again.append(l['channel_id'])
        return len(back)
    mutate(f)
    if back: sheet_mark()
    return back, again
def still_skipped(l):
    """the rule (other than the old money / investing ones) that keeps this lead out, or ''"""
    t, about, vt, n = l.get('title') or '', about_self(l.get('about')), [x for x in l.get('video_titles') or [] if x], str(l.get('niche') or '')
    if n in SKIP_NICHES: return SKIP_NICHES[n]
    if SKIP_LABEL.search(n): return MMO_WHY if MMO.search(n) else TECH_WHY
    if tech_topic(t, about, vt): return TECH_WHY
    for rx, why in AVOID_TOPICS:
        if rx is RELIGION: hit = rx.channel(t, about, vt, n, bool(l.get('niche_ai')))
        elif rx is MMO: hit = rx.channel(t, about, vt)
        elif rx in (CARS_RX, DRAMA_RX): hit = rx.search(t) or len({str(m).lower() for m in rx.findall(about[:400])}) >= 2 or sum(1 for x in vt if rx.search(x)) >= max(3, len(vt) * 0.35)
        else: hit = rx.search(t + ' ' + about[:400]) or sum(1 for x in vt if rx.search(x)) >= max(3, len(vt) * 0.35)
        if hit: return why
    return ''
def fix_categories(fetch=True, progress=None):
    """one-time: give every saved lead an accurate category. Backs up leads.json first (never deleted)."""
    try:
        flush_leads()
    except Exception: pass
    bak = LEADS_FILE + '.before_categories2' if os.path.exists(LEADS_FILE + '.before_categories') else LEADS_FILE + '.before_categories'
    try:
        if os.path.exists(LEADS_FILE) and not os.path.exists(bak): shutil.copy2(LEADS_FILE, bak)
    except Exception: pass
    leads = [l for l in leads_ro() if l.get('mode') != 'manual' and not l.get('niche_lock')]
    T = topic_lists([l['channel_id'] for l in leads if 'yt_topics' not in l]) if fetch else {}
    L = ls(); upd = {}
    for i, l in enumerate(leads):
        titles = None
        try:
            vids = L.load_cached_videos(l['channel_id'], 15)
            if vids: titles = [v.get('title') or '' for v in vids]
        except Exception: pass
        u = relabel(l, T.get(l['channel_id']), titles)
        if u: upd[l['channel_id']] = u
        if progress and i % 200 == 0: progress(i, len(leads))
    changed = sum(1 for l in leads if upd.get(l['channel_id'], {}).get('niche', l.get('niche')) != l.get('niche'))
    def f(Lx):
        for x in Lx:
            if x['channel_id'] in upd: x.update(upd[x['channel_id']])
    mutate(f, upd); sheet_mark()
    return {'checked': len(leads), 'changed': changed, 'backup': bak}
def _append(new):
    """new leads at the end of the list (skips ones you have). -> the ones added"""
    with _lock:
        L = _live(); idx = _index(); pos = _pos(); add = []
        for l in new:
            c = l['channel_id']
            if c in idx: continue
            pos[c] = len(L); L.append(l); idx[c] = l; add.append(c)
        if add: _touched(add)
        return add
def add_leads(new):
    """several new leads in ONE save (a search finds them in bursts: one write instead of one per lead)"""
    if not new: return 0
    n = len(_append(new))
    if n: _tag_new_soon([l.get('channel_id') for l in new if l.get('mode') != 'manual'])
    return n
def remove_leads(ids):
    """take leads out of the list. -> the removed leads"""
    ids = set(ids)
    with _lock:
        L = _live(); gone = [l for l in L if l.get('channel_id') in ids]
        if gone:
            L[:] = [l for l in L if l.get('channel_id') not in ids]; _LIVE['idx'] = _LIVE['pos'] = None
            _touched((), {l.get('channel_id') for l in gone})
        return gone
_BAK_T = [0.0]; _PEND = {'t': None}
_DIRTY = {'full': False, 'cids': set(), 'dead': set()}   # what the next write has to put on disk
_D, _Li = dict, list
def _nest(l):
    return [(k, v.copy(), tuple(len(x) for x in v.values() if x.__class__ is _Li or x.__class__ is _D)) if v.__class__ is _D else (k, len(v))
            for k, v in l.items() if v.__class__ is _D or v.__class__ is _Li]
def _fp(l):
    """snapshot of one lead: a shallow copy, plus copies/sizes of the lists and dicts inside it (catches history.append and the like)"""
    return (l.copy(), _nest(l))
def _same(l, s): return s is not None and l == s[0] and _nest(l) == s[1]
def save_leads(L):
    """replace all leads. The app sees it at once; the disk write happens a moment later in the background (several quick changes = one write)."""
    if not isinstance(L, list): return
    with _lock:
        _LIVE['L'] = L; _LIVE['idx'] = _LIVE['pos'] = None; _DIRTY['full'] = True; _rebuilt(); _schedule()
def _schedule():
    if not _PEND['t']:
        _PEND['t'] = threading.Timer(0.5, flush_leads); _PEND['t'].daemon = True; _PEND['t'].start()
ON_FULL = [None]   # called after leads.json was written: the app saves the view its window opens with
_enc = json.JSONEncoder(separators=(',', ':')).encode
def _lines(L, idx, order, since):
    """leads.json line by line. A lead that didn't change is copied from the file as it is: only the changed ones are written anew"""
    if order:
        rank = {c: i for i, c in enumerate(order)}; last = -1; n = len(L)   # leads after the first new (or removed and put back) one go to the end, in the order you see them
        for i, l in enumerate(L):
            k = rank.get(l.get('channel_id'), -1)
            if k <= last: n = i; break
            last = k
        tail = {l.get('channel_id') for l in L[n:]}
        with open(LEADS_FILE, 'rb') as f:
            if f.readline().strip() != b'[': raise ValueError('old layout')
            for c in order:
                ln = f.readline().strip(); l = idx.get(c)
                if l is None or c in tail: continue   # removed, or comes later
                if c in since: yield c, _enc(l).encode(); continue
                if ln[-1:] == b',': ln = ln[:-1]
                if ln[:1] != b'{' or ln[-1:] != b'}' or c.encode() not in ln: raise ValueError('not the file we wrote')
                yield c, ln
            if f.readline().strip() != b']': raise ValueError('not the file we wrote')
        for l in L[n:]: yield l.get('channel_id'), _enc(l).encode()
    else:
        for l in L: yield l.get('channel_id'), _enc(l).encode()
def _write_full(L=None, closing=False):
    with _WLK:
        with _lock:   # a picture of now: what changes while this is written goes to the journal afterwards
            L = list(_live() if L is None else L); idx = {l.get('channel_id'): l for l in L}
            order, since = _FILE['order'], set(_FILE['since']); _FILE['since'] = set(); ver = _RO_N[0]
            if _DIRTY['full'] or len(idx) != len(L): order = None
            else: since |= _DIRTY['cids']
        try:   # once: the file as the older versions wrote it stays next to the new one
            keep = LEADS_FILE + '.before_v161'
            if not os.path.exists(keep) and os.path.exists(LEADS_FILE):
                with open(LEADS_FILE, 'rb') as f: old = f.read(2) == b'[{'
                if old: shutil.copyfile(LEADS_FILE, keep + '.tmp'); os.replace(keep + '.tmp', keep)
        except OSError: pass
        tmp = LEADS_FILE + '.tmp'
        def put(order):
            buf = []; wrote = []
            with open(tmp, 'wb', buffering=1 << 20) as f:
                f.write(b'[')
                for c, ln in _lines(L, idx, order, since):
                    buf.append(ln); wrote.append(c)
                    if len(buf) >= 100: f.write((b',\n' if len(wrote) > len(buf) else b'\n') + b',\n'.join(buf)); buf = []
                if buf: f.write((b',\n' if len(wrote) > len(buf) else b'\n') + b',\n'.join(buf))
                f.write(b'\n]'); f.flush(); os.fsync(f.fileno())
            if len(wrote) != len(L): raise ValueError('wrong number of leads')
            return wrote
        try:
            try: wrote = put(order)
            except (ValueError, FileNotFoundError):
                if not order: raise
                wrote = put(None)   # anything unexpected in the old file: write every lead from memory
            _finish_full(L, wrote if len(idx) == len(L) and None not in idx else None, tmp, closing, ver)
        except BaseException:
            with _lock: _FILE['since'] |= since
            raise
def _finish_full(L, order, tmp, closing, ver):
    bak = LEADS_FILE + '.bak'
    with _lock:
        swap(tmp, LEADS_FILE)
        try: os.remove(JOURNAL)
        except FileNotFoundError: pass
        except Exception:   # busy (antivirus, backup tool): empty it instead, or its old changes would undo this save at the next start
            try: open(JOURNAL, 'w').close()
            except Exception: pass
        _LIVE['disk'] = _disk_key(); _FILE['order'] = order
    if ON_FULL[0]:
        try: ON_FULL[0](L, ver, _LIVE['disk'])
        except Exception: pass   # only makes the next start faster
    try:   # last good copy = this save, not the one before it (that one could be thousands of leads behind). Never replaced by a list half its size
        if (time.time() - _BAK_T[0] > 600 or closing) and (not os.path.exists(bak) or os.path.getsize(LEADS_FILE) > os.path.getsize(bak) * 0.5):
            shutil.copyfile(LEADS_FILE, bak + '.tmp'); os.replace(bak + '.tmp', bak); _BAK_T[0] = time.time()
    except Exception: pass
    try:   # one dated backup per day, keep 14
        day = os.path.join(BACKUPS, f'leads-{_now().strftime("%Y-%m-%d")}.json')
        if not os.path.exists(day):
            os.makedirs(BACKUPS, exist_ok=True); shutil.copyfile(LEADS_FILE, day)
            for old in sorted(os.listdir(BACKUPS))[:-14]: os.remove(os.path.join(BACKUPS, old))
    except Exception: pass
_WLK = threading.RLock()   # one save at a time; _lock (short) guards the list itself, so clicks never wait for the disk
SAVE_BAD = [None]; ON_SAVE = [None]   # the app shows "the disk is full" once, and "saved again" when it works
def flush_leads(compact=False):
    """a write that fails (disk full, file locked) keeps its changes and tries again every few seconds. They used to count as saved"""
    keep = {'full': False, 'cids': set(), 'dead': set()}
    try: _flush(compact, keep)
    except OSError as e:
        with _lock:
            _DIRTY['full'] = _DIRTY['full'] or keep['full']; _DIRTY['cids'] |= keep['cids']; _DIRTY['dead'] |= keep['dead']
            if _PEND['t']: _PEND['t'].cancel()
            _PEND['t'] = threading.Timer(5, flush_leads); _PEND['t'].daemon = True
            try: _PEND['t'].start()
            except RuntimeError: pass   # the app is closing
        first = not SAVE_BAD[0]; SAVE_BAD[0] = str(e)
        if first and ON_SAVE[0]: ON_SAVE[0](str(e))
        return
    if SAVE_BAD[0]:
        SAVE_BAD[0] = None
        if ON_SAVE[0]: ON_SAVE[0](None)
def _flush(compact, took):
    """write what changed. Normally: append the changed leads to the journal (a few KB, instant). The whole
    leads.json is rewritten only when the list was replaced/reordered, when the journal gets big, or when the app closes."""
    with _WLK:
        with _lock:
            if not _PEND['t'] and not compact: return
            _PEND['t'] = None; L = _LIVE['L']
            if L is None: return
            jsz = os.path.getsize(JOURNAL) if os.path.exists(JOURNAL) else 0
            full = _DIRTY['full'] or not os.path.exists(LEADS_FILE) or jsz > 40e6 or (compact and (jsz or _DIRTY['cids'] or _DIRTY['dead']))
            if not full:
                idx = _index(); lines = [json.dumps({'d': c}) for c in _DIRTY['dead']]; cids = [c for c in _DIRTY['cids'] if c in idx]
                if len(cids) > 1: pos = _pos(); cids.sort(key=lambda c: pos.get(c, 0))   # in list order, so new leads come back in the same order
                lines += ['{"l":' + _enc(idx[c]) + '}' for c in cids]
            else:
                if _DIRTY['full']: _FILE['order'] = None
                _FILE['since'] |= _DIRTY['cids']
            took.update(full=_DIRTY['full'], cids=_DIRTY['cids'], dead=_DIRTY['dead'])   # exactly what this write is about: goes back if it fails
            _DIRTY['full'] = False; _DIRTY['cids'] = set(); _DIRTY['dead'] = set()
        if not full:
            if lines:
                with open(JOURNAL, 'a+b') as f:   # a cut-off last line (PC died mid-write) must not swallow this one
                    f.seek(0, 2); cut = False
                    if f.tell():
                        f.seek(-1, 2); cut = f.read(1) != b'\n'; f.seek(0, 2)
                    f.write((('\n' if cut else '') + '\n'.join(lines) + '\n').encode('utf-8')); f.flush(); os.fsync(f.fileno())
                with _lock: _FILE['since'] |= took['cids']
            return
        _write_full(L, compact)
def _view_ok():
    """does the saved list the window opens with belong to this leads.json?"""
    try:
        with open(LEADS_FILE + '.view', encoding='utf-8') as f: return tuple(json.loads(f.readline()).get('key') or ()) == _disk_key()
    except Exception: return False
def close_leads():
    """the app closes. Everything is on disk already except the last half second. A small journal may stay for next time (the start reads it in no time);
    a big one, or no fresh backup copy of today: write leads.json anew (5 seconds)"""
    flush_leads()
    try:
        day = os.path.join(BACKUPS, f'leads-{_now().strftime("%Y-%m-%d")}.json')
        if not SAVE_BAD[0] and not _DIRTY['full'] and os.path.getsize(JOURNAL) < 3e6 and os.path.exists(day) and os.path.getmtime(LEADS_FILE + '.bak') >= os.path.getmtime(LEADS_FILE) and _view_ok(): return
    except OSError: pass   # no journal: nothing to do in a full save either
    flush_leads(compact=True)
    if not _view_ok() and ON_FULL[0] and _LIVE['L'] is not None and not SAVE_BAD[0]: _DIRTY['full'] = True; flush_leads(compact=True)   # nothing changed, but the window has no saved list to open with
import atexit; atexit.register(lambda: flush_leads(compact=True))   # never lose the last change when the app closes; leaves one tidy leads.json

def _touched(cids, dead=()):
    """these leads changed / went away: save them and tell the page"""
    _DIRTY['cids'].update(cids); _DIRTY['dead'].update(dead); _DIRTY['cids'].difference_update(dead)
    _changed(cids, dead); _schedule()
def mutate(fn, ids=None):
    """change leads in place. ids = the leads fn is about: it gets a list of only those, so a click or a background job never goes
    through the whole list (with 70,000 leads that took seconds, and every button waited for it).
    Without ids: fn(list) may do anything, and every lead is compared before and after. Only for one-time clean-ups."""
    with _lock:
        if ids is not None:
            idx = _index(); sub = [idx[c] for c in dict.fromkeys(ids) if c in idx]
            if len(sub) <= 1000: before = [copy.deepcopy(l) for l in sub]; same = lambda l, b: l == b
            else: before = [_fp(l) for l in sub]; same = _same
            r = fn(sub); ch = [l.get('channel_id') for l, b in zip(sub, before) if not same(l, b)]
            if ch: _touched(ch)
            return r
        L = _live(); before = {id(l): (l, _fp(l)) for l in L}
        r = fn(L)
        now = {id(l) for l in L}; ch = [l.get('channel_id') for l in L if id(l) not in before or not _same(l, before[id(l)][1])]
        live = {l.get('channel_id') for l in L}; dead = {x[0].get('channel_id') for i, x in before.items() if i not in now} - live
        if not ch and not dead: return r
        _LIVE['idx'] = _LIVE['pos'] = None; _touched(ch, dead); return r
def patch(cid, **kw):
    with _lock:
        l = _index().get(cid)
        if l is None: return None
        l.update(kw); _touched([cid]); return l
def add_lead(lead):
    ok = bool(_append([lead]))
    if ok and lead.get('mode') != 'manual': _tag_new_soon([lead['channel_id']])
    return ok
DEFAULT_SOURCES = [{'name': 'Cold email', 'on': True}, {'name': 'YT Jobs', 'on': True}, {'name': 'Actively Hiring', 'on': False},
                   {'name': 'Discord', 'on': False}, {'name': 'OLJ', 'on': False}, {'name': 'X', 'on': False}, {'name': 'Referral', 'on': False}, {'name': 'Other', 'on': False}]
_SCACHE = {}; _SBAK_T = [0.0]
def _read_settings():
    """the settings file as text. Busy for a moment (virus scanner, backup tool): wait. Damaged (the PC died mid-save): the last good copy.
    Before, both meant "no settings", and the next save wrote that over your samples, timed emails and Gmail choice"""
    good = lambda t: isinstance(json.loads(t), dict)
    for i in range(12):
        try:
            with open(SETTINGS_FILE, encoding='utf-8') as f: txt = f.read()
        except FileNotFoundError: break
        except OSError: time.sleep(0.03 * (i + 1)); continue
        except ValueError: txt = ''   # not even text
        try:
            if good(txt): return txt
        except ValueError: pass
        try: shutil.copyfile(SETTINGS_FILE, SETTINGS_FILE + '.damaged')
        except OSError: pass
        break
    else:
        if _SCACHE.get('txt'): return _SCACHE['txt']   # still busy: what it said last time
    try:
        with open(SETTINGS_FILE + '.bak', encoding='utf-8') as f: txt = f.read()
        if good(txt): return txt
    except (OSError, ValueError): pass
    return _SCACHE.get('txt') if os.path.exists(SETTINGS_FILE) and _SCACHE.get('txt') else None
def yt_auto():
    """may SwipeReach ask YouTube's website for captions by itself? Off since 27 Dec: YouTube's terms forbid it and it got Ritch's connection limited. Ritch pastes the transcript instead"""
    return load_settings().get('yt_auto') is True
def yt_down():
    """video pictures and clips downloaded with yt-dlp: off since 27 Dec (against YouTube's terms, and the reads YouTube minds most)"""
    return load_settings().get('yt_down') is True
def load_settings():
    d = {'v': 12, 'min_subs': 1000, 'max_subs': 300000, 'cr_min_subs': 20000, 'cr_max_subs': 400000, 'cr_min_views': 10000, 'cr_need_money': True, 'max_searches': 12, 'per_query': 50, 'days_recent': 120, 'min_tier': 'MEDIUM', 'sources': [dict(x) for x in DEFAULT_SOURCES]}
    # read cache: settings are loaded hundreds of times a second in loops over 30,000 leads; the file is only re-read when it changed
    try: st = os.stat(SETTINGS_FILE); fk = (st.st_mtime_ns, st.st_size, st.st_ino)
    except Exception: fk = None
    hit = _SCACHE.get('k') == fk and fk is not None
    if hit: d.update(json.loads(_SCACHE['txt']))
    else:
        try:
            txt = _read_settings(); fd = json.loads(txt)
            if isinstance(fd, dict): d.update(fd); _SCACHE.update(k=fk, txt=txt, base=None)
        except Exception: _SCACHE.update(k=None)
    base = _SCACHE.get('base') if hit and _SCACHE.get('base') else json.dumps(d, sort_keys=True, default=str)   # as on disk: the version upgrades below count as changes, so the next save keeps them
    if _SCACHE.get('k') == fk and fk is not None: _SCACHE['base'] = base
    if int(d.get('v', 1)) in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11): d['v'] = 12; d['_rescore'] = True   # v7: red-flag rule + niche labels; v12: views + money for every lead, no kids / family
    if int(d.get('v', 1)) < 2:   # v2: goldilocks sizes (big established channels usually already have a team)
        d['cr_max_subs'] = min(int(d.get('cr_max_subs', 400000)), 400000); d['max_subs'] = min(int(d.get('max_subs', 300000)), 300000)
        d['cr_min_subs'] = max(int(d.get('cr_min_subs', 20000)), 20000) if int(d.get('cr_min_subs', 30000)) == 30000 else int(d.get('cr_min_subs'))
        d['v'] = 6; d['_rescore'] = True
        try: save_settings(d)
        except Exception: pass
    if not d.get('small_biz_v1'):   # Dec 26 (Ritch: business owners "have the most money even with little subs"): smaller business channels are looked at too. Once: your own number is left alone
        d['small_biz_v1'] = 1
        if int(d.get('min_subs') or 0) == 1000: d['min_subs'] = 300
    return _Settings(d, base)
class _Settings(dict):
    """settings as loaded, plus a snapshot: saving writes only what YOU changed, on top of what's on disk now.
    Many parts of the app load, change one thing and save (Gmail check, timed sends, clicks); with whole-file saves
    the slower one silently undid the other's change."""
    def __init__(self, d, snap=None): super().__init__(d); self._snap = snap or json.dumps(d, sort_keys=True, default=str)
def write_text(p, txt):
    """write a small file all-or-nothing: a crash or full disk mid-write leaves the old file, never a cut-off one"""
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: f.write(txt); f.flush(); os.fsync(f.fileno())
    swap(tmp, p)
def swap(tmp, p):
    """os.replace, but Windows refuses it for a moment while a virus scanner or backup has the file open: try again for ~2 s"""
    for i in range(12):
        try: return os.replace(tmp, p)
        except PermissionError:
            if i == 11: raise
            time.sleep(0.03 * (i + 1))
def save_settings(d):
    with _lock:   # atomic, so a crash mid-save can't wipe your settings
        snap = getattr(d, '_snap', None)
        if snap is not None:
            old, cur = json.loads(snap), {}
            try:
                cur = json.loads(_read_settings() or '{}')
            except Exception: cur = {}
            enc = lambda v: json.dumps(v, sort_keys=True, default=str)
            for k in set(old) | set(d):
                if k not in d: cur.pop(k, None)
                elif k not in old or enc(old[k]) != enc(d[k]): cur[k] = d[k]
            out = cur
        else: out = d
        tmp = SETTINGS_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f: json.dump(out, f, indent=1); f.flush(); os.fsync(f.fileno())
        swap(tmp, SETTINGS_FILE)
        try:   # the last good copy, at most once a minute
            if time.time() - _SBAK_T[0] > 60 or not os.path.exists(SETTINGS_FILE + '.bak'): shutil.copyfile(SETTINGS_FILE, SETTINGS_FILE + '.bak.tmp'); os.replace(SETTINGS_FILE + '.bak.tmp', SETTINGS_FILE + '.bak'); _SBAK_T[0] = time.time()
        except OSError: pass
        if snap is not None: d._snap = json.dumps(dict(d), sort_keys=True, default=str)   # saving the same copy again writes only newer changes

# ---------- scoring ----------
_NOT_EDITOR = re.compile(r"(?i)\b(?:cap ?cut|luma ?fusion|you ?cut|kine ?master|in ?shot|clipchamp|movavi|fcpx|vn|obs|ai|mii maker|high-effort|premiere|adobe|filmora|wondershare|davinci|resolve|final cut|imovie|vegas|after effects|photoshop|canva|insta(?:gram)?|tik ?tok|facebook|twitter|youtube|discord|patreon|twitch|"
                         r"audio|music|software|https?|www|sold|introduction|intro|outro|contact|business|email|links?|apologies|used|join|fainted|free|download|subscribe|follow|hours?|minutes?|today|"
                         r"for|of|is|can|here|my|it|this|that|with|from|and|to|in|on)\b")
_ED_TAIL = re.compile(r'\s+(?:https?\b.*|www\b.*|and|from|with|at|of|for|by|on|in)$')   # "Oxana and": the name ran on into the next word
def real_editor(name, title=''):
    """is the name after "edited by" somebody they pay? Not a program ("CapCut PC"), a stray word ("Used my") or the channel itself"""
    name = _ED_TAIL.sub('', (name or '').strip()); flat = lambda t: re.sub(r'[\W_]+', '', (t or '').lower())
    if not name or (name[0] != '@' and _NOT_EDITOR.search(name)): return False
    a, b = flat(name), flat(title)
    return len(a) >= 2 and not (b and (a == b or (len(a) >= 4 and (b.startswith(a) or a.startswith(b) and len(b) >= 4))))
@functools.lru_cache(maxsize=256)
def _ed_in(d): return ls().editor_credits([{'description': d}])   # asked three times for the same video
def editor_credits(vids, title=''):
    """(how many videos credit a real editor, their names)"""
    n, who = 0, []
    for v in vids or []:
        k, names = _ed_in(str((v or {}).get('description') or '')); names = [_ED_TAIL.sub('', x) for x in names if real_editor(x, title)]
        if k and names:
            n += 1; who += [x for x in names if x not in who]
    return n, who
_ED_TXT = re.compile(r'(credits an editor|credited an editor|pays an editor) \(([^)]*)\)')
def best_niches(leads, min_n=60, top=6):
    """{mode: {niche: '1 in 7'}}: the niches whose searches gave the most good leads you can email, best first"""
    N = {}
    for l in leads:
        k = l.get('search_niche') or l.get('niche')
        if not k or l.get('mode') == 'manual': continue
        a = N.setdefault(k, [0, 0]); a[0] += 1; a[1] += l.get('tier') == 'HIGH' and bool(l.get('email'))
    rate = {k: a[1] / a[0] for k, a in N.items() if a[0] >= min_n and a[1] >= 5}; allr = sum(a[1] for a in N.values()) / max(1, sum(a[0] for a in N.values())); out = {}
    for m, gs in NICHES.items():
        names = {n for ns in gs.values() for n in ns}
        ks = sorted((k for k in rate if k in names and rate[k] >= 1.2 * allr), key=lambda k: -rate[k])[:top]
        if len(ks) >= 3: out[m] = {k: f'1 in {max(1, round(1 / rate[k]))}' for k in ks}
    return out
SELLS, FANS = 'sells courses/lessons/services', 'has a Patreon or paid membership'
_NOT_SP = re.compile(r"(?i)\b(?:not|never|isn'?t)\b[^.\n]{0,25}(?:sponsored by|in partnership with|paid partnership)")   # "not sponsored by ..."
def really_sells(t):
    """a course, lessons, a shop...: not only a Patreon or a community their viewers pay for"""
    return any(not re.match(r'(?i)patreon|membership|join (?:my|the) community', m.group(0)) for m in PAY_WORDS.finditer(t or ''))
def _sells_fix(l, t):
    x = (l.get('about') or '') + ' ' + (l.get('video_snips') or ''); r = ' '.join(l.get('reasons') or [])
    if really_sells(x) or re.search(r'\b(?:Course|Coaching|Consulting|Workshop)', r): return t
    return FANS if PAY_WORDS.search(x) or re.search(r'Patreon|Membership', r) else t
def is_slow(usual, gap): return gap >= max(2.2 * usual, usual + 6)
def slow_text(usual, gap): return f"used to upload {'every day' if usual <= 1 else f'about every {usual} days'}, nothing for {gap} days: may be overwhelmed"
_SLOW_OLD = re.compile(r'used to upload every ~(\d+) days, now \d+ days: may be overwhelmed')
def _slow_fix(l, t):
    """a saved "uploads slowing down": still true counted from their newest video when the channel was checked? '' = it wasn't"""
    m = _SLOW_OLD.search(t)
    if not m: return t
    try: gap = (datetime.fromisoformat(str(l.get('added'))[:10]) - datetime.fromisoformat(str((l.get('latest_video') or {}).get('published'))[:10])).days
    except Exception: return ''
    return slow_text(int(m.group(1)), gap) if is_slow(int(m.group(1)), gap) else ''
def fix_fit(l):
    """a saved lead by today's rules, from its own saved reasons: made-up editors out, and a business nobody watches is not a top lead. True = changed"""
    R, S, left, ch, slow = [], [], False, False, False
    def clean(t):
        if t == SELLS: return _sells_fix(l, t)
        if _SLOW_OLD.search(t): return _slow_fix(l, t)
        m = _ED_TXT.search(t)
        if not m: return t
        names = [x.strip() for x in m.group(2).split(',') if x.strip()]; ok = list(dict.fromkeys(_ED_TAIL.sub('', x) for x in names if real_editor(x, l.get('title'))))
        return t if ok == names else (t[:m.start(2)] + ', '.join(ok) + t[m.end(2):] if ok else '')
    for r in l.get('reasons') or []:
        c = clean(str(r)); ch |= c != r
        if c: R.append(c)
        elif 'may be overwhelmed' in r: slow = True
        elif 'not in the latest' not in r: R.append('no editor credited')
        else: left = True
    for s in l.get('signals') or []:
        c = clean(str(s[1])) if len(s) > 1 else ''
        if c or len(s) < 2: S.append([s[0], c] if len(s) > 1 else s); ch |= len(s) > 1 and c != s[1]
        else: ch = True
    score, tier = l.get('score') or 0, l.get('tier')
    if left: score = max(0, score - 10)
    if slow: score = max(0, score - 4)   # what the wrong signal had added
    if tier == 'HIGH' and l.get('mode') != 'manual' and (l.get('median_views') or 0) < 300 and not Run.creator(l.get('mode'), l.get('search_niche') or l.get('niche')):
        score = min(score, 61)
        if 'very few views per video' not in R: R.append('very few views per video')
    if tier == 'HIGH' and score < 62: tier = 'MEDIUM'
    if not ch and score == (l.get('score') or 0) and tier == l.get('tier'): return False
    l.update(reasons=list(dict.fromkeys(R)), signals=S, score=score, tier=tier); return True
# a company / institution says so about ITSELF; "I left my company", "learned it in college", "join my newsletter for news" is a person
ORG_ABOUT = re.compile(r"(?i)\b(?:(?:we are|we're|is|as) (?:an?|the) (?:[\w'&,-]+ ){0,5}(?:company|university|college|institute|foundation|hospital|news (?:network|channel|outlet|site)|ministry|corporation)\b|"
                       r"official (?:youtube )?(?:channel|page|account) (?:of|for) (?:the )?(?:[\w'&,-]+ ){0,5}(?:company|university|college|institute|foundation|hospital|news|ministry|government)\b|"
                       r"(?:university|college|institute|ministry|hospital|foundation) of \w+(?:'s)? (?:official|channel|youtube)|our company\b|breaking news|latest news|news (?:network|organi[sz]ation|outlet|channel)|"
                       r"physics ?wallah|byju|unacademy|mckinsey|deloitte)")
_SMALL_CO = re.compile(r"(?i)company\W*$")
_NEGATED = re.compile(r"(?i)\b(?:no|not|never|without|zero|isn'?t|aren'?t|don'?t|former|formerly|ex|quit|left|retired|used to|instead of|tired of|avoid(?:ing)?)\b[\s-]+(?:[\w'-]+[\s,]+){0,3}?(?=(?:ai|legal|tax|real|lawyer|attorney|account|book|mortgage|insur|crypto|forex|stock|day|cpa|realtor|car|mechanic|motor|drama|scandal|gossip|politic|religio|podcast|facebook|faceless|dropship)\w*)(?:[\w'-]+)(?: (?:estate|advice|agent|broker|generated|market|tools?|ads?|trad\w+))?")
def about_self(about):
    """the about text without what they say they are NOT: "no drama, no politics", "this is not legal advice", "former accountant" """
    return _NEGATED.sub(' ', re.sub(r'(?i)mortgage[- ]free', ' ', about or ''))
_LOOPS = re.compile(r"(?i)\b(?:(?:rain|ocean|nature|sleep|forest|water|fan|thunder\w*|wave|fire\w*) sounds?|(?:white|brown|pink) noise|\(?\b\d+ ?(?:hours?|hrs?)\)?(?= of (?:rain|sleep|relax|calm|sooth|music|nature|ocean|water|white|brown))|[(\[]\d+ ?(?:hours?|hrs?)[)\]]|lo-?fi|playlist|(?:study|chill\w*|relax\w*|sleep|cafe|jazz|meditation|focus|ambient) (?:beats|music|mix)|soundscapes?|for sleep(?:ing)?)\b")
_SONGS = re.compile(r"(?i)\(?\b(?:official (?:music |lyrics? )?(?:video|audio|visuali[sz]er)|lyrics? video|visuali[sz]er\)|provided to youtube)")
_EDITORS = re.compile(r"(?i)\b(?:video[- ]edit(?:ing|ors?)|post[- ]production|(?:edit(?:ing)? (?:in|with) )?(?:premiere pro|davinci resolve|final cut pro))\b")
_EDIT_T = re.compile(r"(?i)\b(?:edit(?:ing|ors?|s)? (?:youtube |my |your )?(?:videos?|workflow|breakdown|for (?:youtube|creators))|video edit\w*|retention editing|premiere(?: pro)?|davinci|final cut|after effects|transitions?|color grading|editing (?:tips|workflow|breakdown|tutorial))\b")
for _n in ('PAY_WORDS', 'SPONSOR_WORDS', 'AFFILIATE_WORDS', 'OWNER_WORDS', '_NOT_SP', 'TEAM_ROLES', '_COIN_TIP', '_COIN'): globals()[_n] = Quick(globals()[_n])
def analyze(info, vids, mode, rules=None):
    """Returns dict with score 0-100, tier, reasons, needs/pay/growth parts. Pure function (tested)."""
    desc = (info.get('description') or '') + ' ' + (info.get('keywords') or '')
    vdesc = ' '.join((v.get('description') or '') for v in vids[:10])
    title = info.get('title') or ''
    try: subs = int(info.get('subscriber_count') or 0)
    except Exception: subs = 0
    R, X = [], []   # reasons, exclusion reasons
    long_v = [v for v in vids if (v.get('duration_seconds') or 0) >= 480 or v.get('was_live')]   # long-form = 8+ minutes
    shorts = [v for v in vids if 0 < (v.get('duration_seconds') or 0) < 61]
    recent = [v for v in vids if _days(v.get('published_raw') or '') <= 60]
    last_days = min([_days(v.get('published_raw') or '') for v in vids] or [9999])
    views = [int(v.get('views') or 0) for v in long_v] or [int(v.get('views') or 0) for v in vids]
    med = statistics.median(views) if views else 0
    about = about_self(info.get('description'))
    ai_ = [m.lower() for m in EXCLUDE_RE.findall(title + ' ' + about)]; ai_t = sum(1 for v in vids if EXCLUDE_RE.search(v.get('title') or ''))
    if EXCLUDE_RE.search(title) or [m for m in ai_ if not m.startswith('ai tool')] or ai_t >= 2: X.append('AI/ads content (excluded)')
    if tech_topic(title, about, [v.get('title') for v in vids]): X.append('technical/finance/legal niche (excluded)')
    alltxt = title + ' ' + ' '.join(v.get('title', '') for v in vids[:10])
    nonlatin = sum(1 for ch in alltxt if ord(ch) > 0x24F and ch.isalpha()) / max(1, sum(1 for ch in alltxt if ch.isalpha()))
    lang_rx = r'(?i)\b(hindi|urdu|bangla|bengali|tamil|telugu|malayalam|marathi|kannada|tagalog|t[üu]rk[çc]e|bahasa|español|portugu[eê]s|deutsch|fran[çc]ais|arabic|nepali)\b(?! (?:calligraphy|coffee|food|recipes?|cooking|cuisine|bread|desserts?|sweets|style|tea|design|patterns?|art)\b)'
    if nonlatin > 0.15 or re.search(lang_rx, title) or sum(1 for v in vids[:10] if re.search(lang_rx, v.get('title') or '')) >= 2:   # one "Arabic coffee" video isn't an Arabic channel
        X.append('not an English channel')
    org = ORG_RE.search(title) or ORG_ABOUT.search(about[:300])
    if org and mode == 'business' and subs <= 100000 and _SMALL_CO.search(org.group(0)) and not [m for rx, t in ((ORG_RE, title), (ORG_ABOUT, about[:300])) for m in rx.finditer(t) if not _SMALL_CO.search(m.group(0))]: org = None   # a small company is a business that can pay (Ritch, Dec 26)
    if org: X.append('company / institution channel (in-house team)')
    for rx, why in AVOID_TOPICS:   # topics Ritch doesn't edit: channel name/about, or a big share of recent videos
        if rx is RELIGION:
            if rx.channel(title, about, [v.get('title') for v in vids]): X.append(why); break
            continue
        if rx is MMO:
            if rx.channel(title, about, [v.get('title') for v in vids]): X.append(why); break
            continue
        hits = sum(1 for v in vids if rx.search(v.get('title') or ''))
        inab = {str(m).lower() for m in rx.findall(about[:400])} if rx in (CARS_RX, DRAMA_RX) else rx.search(about[:400])   # "mechanics of a hinge", "drama lessons", "Sewing at tea time": one word in the about text isn't the topic
        if rx.search(title) or (len(inab) >= 2 if isinstance(inab, set) else inab) or (vids and hits >= max(3, len(vids) * 0.35)): X.append(why); break
    kids = sum(1 for v in vids if KIDS_GAMING.search(v.get('title') or '')) + (3 if KIDS_GAMING.search(title) else 0)
    if vids and kids >= max(3, len(vids) * 0.4): X.append('kids / over-edited gaming (Roblox, Minecraft, Fortnite...)')
    kc = sum(1 for v in vids if KIDS_CONTENT.search(v.get('title') or '')) + (3 if KIDS_CONTENT.search(title + ' ' + (info.get('description') or '')[:400]) else 0)
    if kc >= max(2, len(vids) * 0.3) or info.get('made_for_kids'): X.append("made for kids (nursery rhymes / kids songs: low pay, not long-form)")
    try:
        lang = ls().detect_language(title + ' ' + (info.get('description') or '') + ' ' + ' '.join(v.get('title', '') for v in vids[:8]))
        if lang not in ('English', 'Unknown'): X.append(f'not English ({lang})')
    except Exception: pass
    if not vids or last_days > 90: X.append('inactive 90+ days')
    elif vids and len([v for v in vids if ((v.get('duration_seconds') or 0) >= 300 or v.get('was_live')) and _days(v.get('published_raw') or '') <= 60]) < 2: X.append('fewer than 1 long video a month')
    cc0 = str(info.get('country') or '').upper()
    if cc0 and cc0 not in ('N/A', 'NONE') and cc0 not in NATIVE_EN:
        if cc0 in EN_OK_ABROAD: R.append(f'based in {cc0} (English channel)')
        else: X.append(f'based in {cc0} (not a native-English country)')
    try:   # old-school: views flat or falling for 6+ months
        aged_ = sorted(((_days(v.get('published_raw') or ''), int(v.get('views') or 0)) for v in (long_v or vids)), key=lambda x: x[0])
        aged_ = [x for x in aged_ if x[0] >= 30]
        if len(aged_) >= 8 and aged_[-1][0] >= 180:
            rec_ = statistics.median(v for _, v in aged_[:5]); old_ = statistics.median(v for _, v in aged_[5:])
            if old_ and rec_ <= 0.45 * old_: X.append(f'views falling for 6+ months (recent videos at {rec_ / old_:.1f}x their older ones)')
            elif old_ and rec_ <= 0.8 * old_: R.append(f'views a bit down lately ({rec_ / old_:.1f}x their older videos)')
    except Exception: pass
    if vids and len(shorts) > len(vids) * 0.5 and len([v for v in vids if (v.get('duration_seconds') or 0) >= 300 or v.get('was_live')]) < 2: X.append('mostly Shorts')
    if vids and not [v for v in vids if (v.get('duration_seconds') or 0) >= 300 or v.get('was_live')]: X.append('no long-form videos')
    clipish = sum(1 for v in vids if re.search(r'(?i)\b(compilation|best moments|funniest moments|highlights?|clips?|full (?:movie|match|episode)|reupload|#shorts)\b', v.get('title') or ''))
    if vids and clipish >= max(3, len(vids) * 0.5): X.append('clips/compilation channel (short-form clipping work)')
    if vids and sum(1 for v in vids if _LOOPS.search(v.get('title') or '')) >= max(3, len(vids) * 0.4) and statistics.median((v.get('duration_seconds') or 0) for v in vids) >= 2700: X.append('sleep sounds / music mixes (nothing to edit)')
    if vids and sum(1 for v in vids if _SONGS.search(v.get('title') or '')) >= max(3, len(vids) * 0.3): X.append('music artist (songs, not videos to edit)')
    if _EDITORS.search(title) or (_EDITORS.search(about[:400]) and sum(1 for v in vids if _EDIT_T.search(v.get('title') or '')) >= max(3, len(vids) * 0.3)): X.append('edits videos themselves (an editor or editing agency)')
    # needs help: active long-form uploader, no editor credited
    needs = 0
    if len(recent) >= 2: needs += 15; R.append(f"{len(recent)}{'+' if len(recent) >= len(vids) and len(vids) >= 15 else ''} uploads in 60 days")
    elif recent: needs += 6
    if len(long_v) >= max(3, len(vids) * 0.5): needs += 10
    try: ed_n, ed_who = editor_credits(vids, title)
    except Exception: ed_n, ed_who = 0, []
    if ed_n: R.append('already credits an editor (' + ', '.join(ed_who[:2]) + ') - proven payer')
    else: needs += 10; R.append('no editor credited')
    try:   # timing: their editor just left / uploads slowing down (they need help NOW)
        import sr_boost; SIG = sr_boost.signals(info, vids)
    except Exception: SIG = []
    for k_, why_ in SIG:
        if k_ == 'editor_left': needs += 14; R.insert(0, why_)
        elif k_ == 'slowing': needs += 6; R.append(why_)
    # can pay
    pay = 0
    site = own_site(info.get('description') or '', vids, title, '')
    if site: pay += 12; R.append('own website')
    if PAY_WORDS.search(desc) or PAY_WORDS.search(vdesc): pay += 12; R.append(SELLS if really_sells(desc + ' ' + vdesc) else FANS)
    sponsors = len([v for v in vids[:10] if SPONSOR_WORDS.search(_NOT_SP.sub(' ', v.get('description') or ''))])
    if sponsors >= 2: pay += 14; R.append(f'sponsors on {sponsors} recent videos')
    elif sponsors: pay += 8; R.append('has a sponsor')
    elif AFFILIATE_WORDS.search(vdesc): pay += 3
    if mode == 'business' and OWNER_WORDS.search(desc): pay += 6; R.append('runs a business')
    op, oh = old_signals(desc + ' ' + vdesc)
    if blocked_topic(title, info.get('description'), info.get('keywords'), [v.get('title') for v in vids[:15]]): X.append('guru/get-rich content (excluded)')
    if op: pay += op; R.append('money signals: ' + ', '.join(dict.fromkeys(oh[:4])))
    if ed_n: pay += 10
    cc = str(info.get('country') or '').upper()
    if cc in HIGH_PAY_COUNTRIES:
        pay += 5
        if cc not in EN_OK_ABROAD: R.append(f"based in {cc}")   # those already say "based in DE (English channel)"
    elif cc in LOW_BUDGET_COUNTRIES: pay -= 12; R.append(f"based in {cc} (usually lower budgets)")
    if subs >= 10000: pay += 8
    elif subs >= 3000: pay += 4
    if med >= 5000: pay += 8; R.append(f'~{int(med):,} views per video')
    elif med >= 1000: pay += 4
    # workload: long-form uploads per week from the sample (master prompt: avoid 5+/week, daily output)
    lf_dates = sorted(_days(v.get('published_raw') or '') for v in long_v)
    if len(lf_dates) >= 4:
        span = max(1.0, lf_dates[-1] - lf_dates[0]); per_week = (len(lf_dates) - 1) / span * 7
        if per_week > 5: cap_work = True; R.append(f'~{per_week:.0f} long videos/week (too much volume)')
        else: cap_work = False
        if 0.7 <= per_week <= 3: needs += 5; R.append(f'{per_week:.1f} long videos/week (ideal workload)')
    else: cap_work = False
    # goldilocks: big enough to pay, not so established they already have a team, with room to improve
    roles, company = team_signals(info, vids); size = 0; cap = None
    creator_like = mode == 'creators' or bool(rules and rules.get('creator'))
    lo_s, hi_s, big = (20000, 250000, 600000) if creator_like else (2000, 120000, 400000)
    if lo_s <= subs <= hi_s: size = 10; R.append('sweet-spot size')
    elif subs > big: size = -8; cap = 'MEDIUM'; R.append(f'big channel ({subs:,} subs), likely has a team')
    elif subs > hi_s: size = -6
    if cap_work: cap = 'MEDIUM'
    if len(roles) >= 3 or (company and len(roles) >= 1):
        needs -= 15; cap = 'MEDIUM'; R.append('already has a team (' + ', '.join(sorted(roles)[:3]) + (', company channel' if company else '') + ')')
    elif company: needs -= 8; R.append('company/brand channel')
    if subs >= 10000 and med and med < subs * 0.04: needs += 6; R.append('views low for their size (room to improve)')
    # growth: recent videos vs the channel's usual
    growth, gx = 0, 0.0
    aged = [(int(v.get('views') or 0), _days(v.get('published_raw') or '')) for v in (long_v or vids)]
    aged = [x for x, d in aged if d >= 5]   # a 2-day-old video hasn't had time to get its views yet
    if len(aged) >= 6:
        rv = aged[:3]; base = statistics.median(aged[3:]) or 1
        gx = max(rv) / base
        if gx >= 3: growth = 20; R.append(f'recent video at {gx:.1f}x usual views (algorithm push)')
        elif gx >= 1.6: growth = 10; R.append(f'recent videos up {gx:.1f}x')
    # 100 = needs 40 + can-pay 45 + growth 15 (growing mode: 30/40/30), capped parts so scores spread out instead of all hitting 100
    # 100 points: needs an editor 35 + can pay 40 + growth 15 + size fit 10 (growing mode: 25 / 35 / 30 / 10)
    nP = min(max(needs, 0), 46) / 46; pP = min(pay, 60) / 60; gP = growth / 20; zP = max(size, 0) / 10
    if mode == 'growing': score = nP * 25 + pP * 35 + gP * 30 + zP * 10
    else: score = nP * 35 + pP * 40 + gP * 15 + zP * 10
    score = max(0, min(100, score + min(size, 0)))   # size penalties still subtract
    if mode == 'growing' and gx < 1.6: X.append('not growing right now')
    if rules and rules.get('creator'):
        # creators must earn enough to keep an editor: real views + sponsors / paid community / merch / an editor already paid
        money = sponsors > 0 or bool(ed_n) or bool(site) or bool(PAY_WORDS.search(desc) or PAY_WORDS.search(vdesc)) or bool(AFFILIATE_WORDS.search(vdesc)) or any(h in ('Patreon', 'Membership', 'Merch/Shop', 'Sponsorships', 'Course', 'Paid Subscription') for h in oh)
        need_v = min(int(rules.get('min_views') or 0), max(3000, int(subs * 0.05)))
        if med < need_v: X.append(f'under {need_v:,} views per video')
        if rules.get('need_money') and not money: X.append('no sponsors or paid products yet')
        elif money: pass   # money is a gate for creators; sponsors already count in 'can pay'
    if not creator_like:
        # Ritch, Dec 18 ("much better leads, the ones that actually work for me"): every lead needs real views and a way to pay an editor
        money_b = sponsors > 0 or bool(ed_n) or bool(site) or bool(PAY_WORDS.search(desc) or PAY_WORDS.search(vdesc)) or bool(AFFILIATE_WORDS.search(vdesc)) or any(h in ('Patreon', 'Membership', 'Merch/Shop', 'Sponsorships', 'Course', 'Paid Subscription') for h in oh)
        need_b = max(1000, min(5000, int(subs * 0.03)))
        if med < 300: cap = 'MEDIUM'; R.append('very few views per video')   # sells something, but 60 people watch: an editor changes nothing for them yet
        if med < need_b and not (site or PAY_WORDS.search(desc) or really_sells(vdesc)): X.append(f'under {need_b:,} views per video')   # a business owner selling lessons/services pays from the business, not the views
        if not money_b: X.append('no sponsors or paid products yet')
    tier = 'EXCLUDED' if X else ('HIGH' if score >= 62 else 'MEDIUM' if score >= 42 else 'LOW')
    if cap == 'MEDIUM':
        score = min(score, 61)
        if tier == 'HIGH': tier = 'MEDIUM'
    # several red flags together (big + team, low budget + daily volume...) = not worth your time, whatever else it scores
    flags = [r for r in R if re.search(r'likely has a team|already has a team|company/brand channel|usually lower budgets|too much volume', r)]
    if len(flags) >= 2 and tier in ('HIGH', 'MEDIUM'): tier = 'LOW'; score = min(score, 41)
    return {'signals': SIG, 'score': round(score), 'tier': tier, 'reasons': R, 'excluded': X, 'needs': needs, 'pay': pay, 'growth_x': round(gx, 1),
            'median_views': int(med), 'subs': subs, 'website': site, 'last_upload_days': round(last_days)}

_NTOK = {}
_NGEN = set("""video videos channel channels youtube explained explain tips guide how why what with your for the and best beginners beginner lesson lessons
review reviews series documentary essay story stories vlog analysis deep dive full course long form show life day journey building build""".split())
def _ntoks(n):
    if n not in _NTOK:
        _NTOK[n] = {w for q in ALL_NICHES.get(n, []) for w in re.findall(r'[a-z]{4,}', q.lower()) if w not in _NGEN} | {w for w in re.findall(r'[a-z]{4,}', n.lower()) if w not in _NGEN}
    return _NTOK[n]
def fit_niche(niche, mode, info, vids):
    """the niche label = the search that found them, unless their own videos clearly belong to another niche
    (e.g. an investing podcast found by a hiking search)"""
    return niche   # the word-count re-guess mislabelled most leads (generic words pulled them into personal finance); Fix_Niches.bat sets YouTube's own topic instead
    words = re.findall(r'[a-z]{4,}', ((info.get('title') or '') + ' ' + (info.get('description') or '')[:600] + ' ' + ' '.join(v.get('title') or '' for v in vids[:12])).lower())
    if not words or niche not in ALL_NICHES: return niche
    cnt = {}
    for w in words + re.findall(r'[a-z]{4,}', (info.get('title') or '').lower()):   # their channel name counts double
        cnt[w] = cnt.get(w, 0) + 1
    score = lambda n: sum(min(cnt.get(w, 0), 3) for w in _ntoks(n))
    mine = score(niche)
    if mine >= 2: return niche
    pool = CREATOR_NICHES if mode in ('creators', 'growing') else BUSINESS_NICHES
    best = max(pool, key=score, default=niche)
    return best if score(best) >= 3 and score(best) >= mine + 2 else niche

# categories Ritch doesn't edit (Oct 31: no family channels; Dec 18: kids & toys / parenting leads got through the title checks)
SKIP_NICHES = {'kids & toys': 'kids & toys channel (you skip these)', 'parenting & family': 'family / parenting channel (you skip these)'}

def lead_from(info, vids, a, mode, niche, query):
    L = ls(); search_niche = niche; ncf, nwhy = None, ''
    try:
        import sr_category as K
        niche, ncf, nwhy = K.classify(info.get('title') or '', info.get('description') or '', [v.get('title') or '' for v in vids[:15]], [], search_niche, query)
    except Exception: niche = search_niche
    text = (info.get('description') or '') + '\n' + '\n'.join((v.get('description') or '') for v in vids[:10])
    email = None; contacts = ''
    try: email = best_email(info.get('description') or '', [v.get('description') or '' for v in vids[:10]], info.get('title') or '')
    except Exception: pass
    try: contacts = L.build_contact_info(text, do_linktree=False, channel_bio=info.get('description') or '') or ''   # IG/X/LinkedIn; Linktree + website are looked up in the background
    except Exception: pass
    email = clean_email(email) or None
    site2 = own_site(info.get('description') or '', vids, info.get('title') or '', email or '')
    if site2: a['website'] = site2
    vd = '\n'.join((v.get('description') or '')[:600] for v in vids[:6])
    fn, fc, fs = guess_name(info.get('title') or '', info.get('description') or '', email or '', vd, site2 or '')
    lv = next((v for v in vids if (v.get('duration_seconds') or 0) >= 240 or v.get('was_live')), vids[0] if vids else {})
    cu = info.get('custom_url') or ''
    url = f"https://www.youtube.com/{cu}" if cu and cu.startswith('@') else f"https://www.youtube.com/channel/{info.get('channel_id')}"
    return {'id': info.get('channel_id'), 'channel_id': info.get('channel_id'), 'title': info.get('title'), 'url': url, 'handle': cu,
            'photo': info.get('photo', ''), 'country': info.get('country'), 'mode': mode, 'niche': niche, 'search_niche': search_niche, 'niche_conf': ncf, 'niche_why': nwhy, 'query': query,
            'subs': a['subs'], 'median_views': a['median_views'], 'score': a['score'], 'tier': a['tier'], 'reasons': a['reasons'],
            'growth_x': a['growth_x'], 'signals': a.get('signals') or [], 'website': a['website'], 'email': email or '', 'email_hidden_check': not email,
            'latest_video': {k: lv.get(k) for k in ('video_id', 'title', 'url', 'thumbnail', 'published', 'views', 'duration')} if lv else {},
            'status': 'new', 'history': [], 'added': _now().isoformat()[:19],
            'contacts': contacts, 'proof': proof_for(niche, mode), 'about': (info.get('description') or '')[:1500], 'video_titles': [v.get('title') for v in vids[:8]],
            'video_snips': vd[:2500], 'first_name': fn if fc >= 3 else '', 'name_guess': {'name': fn, 'conf': fc, 'src': fs}}

# ---------- search ----------
def sheet_mark():
    """tell the sheet syncer something changed (batched write a few seconds later)"""
    try:
        import sr_sheet; sr_sheet.AUTO.mark()
    except Exception: pass

def enrich(l):
    """slow web lookups done AFTER the lead is saved, so they never hold up a search: Linktree pages + their own website for an email"""
    if l.get('email'): return None
    L = ls(); email = None
    try:
        lt = re.findall(r'https?://(?:www\.)?linktr\.ee/[\w.\-]+', (l.get('about') or '') + ' ' + (l.get('contacts') or ''))
        for u in lt[:1]:
            for x in (L.fetch_linktree(u) or []):
                m = re.search(r'mailto:([\w.+-]+@[\w-]+\.[\w.-]+)', str(x)) or re.search(r'[\w.+-]+@[\w-]+\.[\w.-]+', str(x))
                if m: email = m.group(1) if m.lastindex else m.group(0); break
    except Exception: pass
    if not email and l.get('website') and load_settings().get('site_email', True):
        try: email = site_email(l['website']) or None
        except Exception: pass
    email = clean_email(email)
    if not email: return None
    def f(L):
        for x in L:
            if x['channel_id'] == l['channel_id'] and not x.get('email'): x['email'] = email
    mutate(f, [l['channel_id']])
    return email

def rescore_leads(fetch=True, progress=None, pause=lambda: False, only=None):
    """re-score saved leads with the current rules. Uses saved channel data, and fetches it again when it has expired
    (about 3 quota units per lead). Also re-checks email, website and first name with the stricter rules."""
    from concurrent.futures import ThreadPoolExecutor
    L = ls(); S = load_settings(); leads = [dict(x) for x in leads_ro() if x.get('mode') != 'manual' and (only is None or x.get('channel_id') in only)]; upd = {}; changed = [0]; done = [0]
    run = Run()
    def one(l):
        cid = l['channel_id']
        while pause(): time.sleep(2)   # a search is running: it gets the whole PC + YouTube connection
        try:
            info = L.load_cached_channel(cid) or (L.get_channel_info(cid) if fetch else None)
            vids = L.load_cached_videos(cid, 15)
            if vids is None and fetch: vids = run.videos(cid, 15)
            if not info or not vids: return
            cr = Run.creator(l.get('mode'), l.get('search_niche') or l.get('niche'))
            a = analyze(info, vids, l.get('mode', 'business'), {'creator': cr, 'min_views': S.get('cr_min_views', 0), 'need_money': S.get('cr_need_money', True)} if cr else None)
            tier = a['tier'] if a['tier'] in ('HIGH', 'MEDIUM') else 'LOW'
            try: nu = relabel(l, None, [v.get('title') or '' for v in vids])
            except Exception: nu = {}
            u = dict(score=min(a['score'], 30) if a['excluded'] else a['score'], tier=tier, growth_x=a['growth_x'],   # outside your filters: sinks to the bottom
                      signals=a.get('signals') or [], median_views=a['median_views'], subs=a['subs'] or l.get('subs'),
                     reasons=a['reasons'] + (['now outside your filters: ' + '; '.join(a['excluded'])] if a['excluded'] else []))
            u.update(nu)
            sk = SKIP_NICHES.get(u.get('niche') or l.get('niche'))
            if sk: u['score'] = min(u['score'], 30); u['tier'] = 'LOW'; u['reasons'] = u['reasons'] + ['now outside your filters: ' + sk]
            em = l.get('email') or ''
            if em and not clean_email(em): u['email'] = ''          # platform / sponsor / placeholder address
            elif em: u['email'] = clean_email(em)
            u['website'] = own_site(info.get('description') or '', vids, info.get('title') or '', u.get('email', em))
            g = l.get('name_guess') or {}
            if l.get('first_name') and l['first_name'] == g.get('name') and not str(g.get('src', '')).startswith('Claude'):
                vd = '\n'.join((v.get('description') or '')[:600] for v in vids[:6])
                fn, fc, fs = guess_name(info.get('title') or '', info.get('description') or '', u.get('email', em), vd)
                u['first_name'] = fn if fc >= 3 else ''; u['name_guess'] = {'name': fn, 'conf': fc, 'src': fs}
            u.update(rate(dict(l, **u), [u['score'], u['tier']]))
            if u['tier'] != l.get('tier'): changed[0] += 1
            upd[cid] = u
        finally:
            done[0] += 1
            if progress and done[0] % 20 == 0: progress(done[0], len(leads))
    with ThreadPoolExecutor(max_workers=16) as ex: list(ex.map(one, leads))
    def f(Lx):
        for x in Lx:
            if x['channel_id'] in upd: x.update(upd[x['channel_id']])
    mutate(f, upd); sheet_mark()
    return changed[0]

def sheet_row(l):
    t = str(l.get('title') or '').replace('"', "'")
    return {'Channel': f'=HYPERLINK("{l.get("url")}","{t}")', 'ChannelId': l.get('channel_id'), 'Title': l.get('title'),
            'Subs': str(l.get('subs') or ''), 'Avg Views': str(l.get('median_views') or ''), 'Engagement': '', 'Upload Freq': next((r for r in l.get('reasons', []) if 'uploads in' in r), ''),
            'Last Upload': str((l.get('latest_video') or {}).get('published') or '')[:10], 'Est. Revenue/Video': '',
            'Fit': {'HIGH': 'HIGH', 'MEDIUM': 'MODERATE'}.get(l.get('tier'), 'LOW'), 'Reason': ' · '.join(l.get('reasons', [])[:5]),
            'Contact': ' | '.join(x for x in (l.get('email'), l.get('website'), l.get('contacts')) if x)[:400], 'Date': _now().strftime('%Y-%m-%d'),
            'Genre': l.get('niche', ''), 'Country': l.get('country') or 'N/A', 'Channel Age': '', 'Monetization Signals': next((r[15:] for r in l.get('reasons', []) if r.startswith('money signals')), ''),
            'Notes': f"SwipeReach Studio · score {l.get('score')}" + (f" · growth {l.get('growth_x')}x" if (l.get('growth_x') or 0) >= 1.6 else ''), 'Avg Dur': '', 'Consistency': ''}

def push_sheet(l):
    """same Google Sheet + columns + HIGH/MODERATE fit as old SwipeReach"""
    try: r = ls().push_single_row_to_sheets(sheet_row(l))
    except Exception as e: return {'status': 'error', 'reason': str(e)}
    return r or {}

# ---------- two-way status sync with the sheet (V2 tab, column A = Status) ----------
TO_SHEET = {'contacted': 'First Outreach Sent', 'followup': 'Follow Up', 'meeting': 'Accepted Meeting', 'no_answer': 'No Answer',
            'denied': 'Denied', 'client': 'Client', 'new': 'N/A', 'drafted': 'N/A'}
FROM_SHEET = {'First Outreach Sent': 'contacted', 'Follow Up': 'followup', 'Accepted Meeting': 'meeting', 'No Answer': 'no_answer', 'Denied': 'denied', 'Client': 'client'}
_sheet_lock = threading.Lock()
def _sheet():
    L = ls(); svc = L._get_sheets_service()
    if svc is None: raise RuntimeError('Google Sheets not available')
    tab = L._resolve_sheet_tab_title(svc, L.GSHEETS_SPREADSHEET_ID, L.GSHEETS_TAB_NAME)
    if not tab: raise RuntimeError('sheet tab not found')
    return L, svc, tab

def _rows(svc, L, tab):
    r = svc.spreadsheets().values().get(spreadsheetId=L.GSHEETS_SPREADSHEET_ID, range=f"'{tab}'!A:B", valueRenderOption='FORMULA').execute()
    return r.get('values', [])

def _row_of(rows, l):
    keys = [k for k in (l.get('channel_id'), (l.get('handle') or '').lower() if (l.get('handle') or '').startswith('@') else None, l.get('url')) if k]
    pats = [re.compile(re.escape(k.lower().rstrip('/')) + r'(?![\w.-])') for k in keys]   # exact: @c11 must not match @c111
    for i, r in enumerate(rows):
        b = str(r[1] if len(r) > 1 else '').lower()
        if any(p.search(b) for p in pats): return i + 1
    return None

def sheet_update(l, status=None, contact=None):
    """change this lead's Status (col A) / Contact (col K) in the sheet; adds the row first if it isn't there"""
    with _sheet_lock:
        L, svc, tab = _sheet(); rows = _rows(svc, L, tab); n = _row_of(rows, l)
        if not n:
            push_sheet(l); rows = _rows(svc, L, tab); n = _row_of(rows, l)
            if not n: return False
        data = []
        if status and TO_SHEET.get(status): data.append({'range': f"'{tab}'!A{n}", 'values': [[TO_SHEET[status]]]})
        if contact: data.append({'range': f"'{tab}'!K{n}", 'values': [[contact]]})
        if data: svc.spreadsheets().values().batchUpdate(spreadsheetId=L.GSHEETS_SPREADSHEET_ID, body={'valueInputOption': 'USER_ENTERED', 'data': data}).execute()
        return True

def sheet_pull(leads):
    """statuses you changed in the sheet -> app. returns number changed"""
    L, svc, tab = _sheet(); rows = _rows(svc, L, tab); ch = 0; leads = [dict(x) for x in leads]; changes = {}
    for l in leads:
        n = _row_of(rows, l)
        if not n: continue
        st = FROM_SHEET.get(str(rows[n - 1][0] if rows[n - 1] else '').strip())
        if st and st != l.get('status') and not (st == 'followup' and l.get('status') in ('contacted', 'replied')) and not (st == 'contacted' and l.get('status') in ('replied', 'followup')):
            l['status'] = st; ch += 1; changes[l['channel_id']] = st
    if changes:
        def f(Lx):
            for x in Lx:
                if x['channel_id'] in changes: x['status'] = changes[x['channel_id']]
        mutate(f, changes)
    return ch

def sheet_selftest(leads):
    """read-only health check of the real sheet + a no-change write to prove write access"""
    out = {'steps': []}
    def step(ok, msg): out['steps'].append({'ok': bool(ok), 'msg': msg}); return ok
    try: L, svc, tab = _sheet()
    except Exception as e: step(False, f'Could not connect: {e}'); return out
    step(True, f'Connected to the sheet, tab "{tab}"')
    try:
        hdr = svc.spreadsheets().values().get(spreadsheetId=L.GSHEETS_SPREADSHEET_ID, range=f"'{tab}'!A1:S1").execute().get('values', [[]])
        hdr = [h.strip() for h in (hdr[0] if hdr else [])]
        want = list(getattr(L, 'GSHEETS_COLUMNS', []))
        miss = [c for c in want if c not in hdr]
        step(not miss, 'Columns match' if not miss else 'Header row is different from what the app writes. Missing: ' + ', '.join(miss[:6]) + f' (sheet has: {", ".join(hdr[:8])}...)')
        rows = _rows(svc, L, tab); step(True, f'{max(0, len(rows) - 1)} rows in the sheet')
        mine = [l for l in leads if l.get('mode') != 'manual']; found = sum(1 for l in mine if _row_of(rows, l))
        step(True, f'{found} of your {len(mine)} app leads are in the sheet' + (' (use Leads > Send to Sheet for the rest)' if found < len(mine) else ''))
        bad = [r[0] for r in rows[1:] if r and r[0] and r[0] not in list(TO_SHEET.values()) + ['N/A', '']]
        if bad: step(False, f'{len(bad)} rows use a status the app does not know: ' + ', '.join(sorted(set(bad))[:5]))
        a1 = rows[0][0] if rows and rows[0] else 'Status'
        svc.spreadsheets().values().update(spreadsheetId=L.GSHEETS_SPREADSHEET_ID, range=f"'{tab}'!A1", valueInputOption='RAW', body={'values': [[a1]]}).execute()
        step(True, 'Write access OK (nothing was changed)')
    except Exception as e: step(False, f'Error: {e}')
    return out

USED_FILE = os.path.join(DATA, 'used_queries.json')
VAR_FILE = os.path.join(DATA, 'query_variants.json')
# (sort order, region, older window): run 1 = the usual search, later runs look elsewhere
VARIANTS = [('relevance', None, False), ('date', 'US', False), ('viewCount', 'GB', False), ('relevance', 'CA', False),
            ('relevance', None, True), ('date', 'AU', False), ('viewCount', 'US', True), ('relevance', 'GB', True)]
_VAR_LK = threading.Lock()
# keep going until the quota runs out: when every search has been run, run them all again a different way
REFILL = [(o, r, w) for w in (0, 1, 2, 3, 4, 5) for r in (None, 'US', 'GB', 'CA', 'AU', 'NZ', 'IE') for o in ('relevance', 'date', 'viewCount', 'rating')]
def next_variants(qs):
    """picks the next variant for each search and remembers it (so the next run looks somewhere new again)"""
    with _VAR_LK:
        try: d = json.load(open(VAR_FILE, encoding='utf-8'))
        except Exception: d = {}
        out = {}
        for q in qs:
            k = q.lower(); n = int(d.get(k, 0)); out[k] = n % len(VARIANTS); d[k] = n + 1
        try: write_text(VAR_FILE, json.dumps(d))
        except Exception: pass
        return out
def plan_queries(niches, custom=None, budget=12, tired=True):
    """custom first, then round-robin across niches, preferring searches you haven't run lately (so every run finds new people).
    tired: when that isn't enough to fill the budget, the resting ones run too (keep going has its own rounds for them)"""
    try: used = json.load(open(USED_FILE, encoding='utf-8'))
    except Exception: used = {}
    out = [('custom', q.strip()) for q in (custom or []) if q.strip()]
    import sr_brain as B   # proven searches first, then ones not run lately; retired ones (found nothing twice) last
    spare = []
    def order(n):
        qs = list(dict.fromkeys(list(ALL_NICHES.get(n, [])) + B.pool(n)))
        live = [q for q in qs if not B.weak(q)] or qs
        if tired: spare.append([(n, q) for q in sorted((q for q in qs if q not in live and B.value(q) >= 0), key=lambda q: -B.rank(q))])
        return [(n, q) for q in sorted(live, key=lambda q: (-round(B.rank(q), 1), used.get(q.lower(), '')))]
    lists = [order(n) for n in niches]
    for ls_ in (lists, spare):
        i = 0
        while len(out) < budget and any(ls_):
            l = ls_[i % len(ls_)]
            if l: out.append(l.pop(0))
            i += 1
    out = out[:budget]
    for _, q in out: used[q.lower()] = _now().isoformat()[:19]
    try: write_text(USED_FILE, json.dumps(used))   # all-or-nothing: a cut-off file forgot which searches ran (repeats waste YouTube quota)
    except Exception: pass
    return out

_THINK = threading.Lock()   # 48 channels are fetched at once but scored one after the other: Python does one thing at a time anyway, and the window waits behind one, not behind 48
class Run:
    def __init__(self, on_event=None):
        self.skips = {}; self._sk_lock = threading.Lock(); self._miss = threading.local(); self._unchecked = set()
        self.stop = False; self.quota_out = False; self.sheet_ids = set(); self.sheet_handles = set(); self._handles = {}; self.ev = on_event or (lambda kind, data: None)
    def log(self, m): self.ev('log', m)
    _net_lk = threading.Lock(); _net_down = False; _net_n = 0
    @staticmethod
    def online():
        import socket
        for h in ('www.googleapis.com', 'www.youtube.com'):
            try: socket.create_connection((h, 443), 4).close(); return True
            except OSError: pass
        return False
    def wait_net(self):
        """after a failed YouTube call: True = the internet was down and is back now, so do that call again. False = the call itself failed (or Stop)."""
        if self.stop: return False
        n = self._net_n
        if not self._net_down and self.online(): return n != self._net_n
        with self._net_lk:   # one of the workers looks, the others wait here
            if n != self._net_n: return not self.stop   # another worker already waited it out
            if not self._net_down and not self.stop:
                self._net_down = True; self.ev('net', False); self.log('no internet: waiting for it to come back')
            while self._net_down and not self.stop:
                if self.online(): self._net_down = False; self._net_n += 1; self.ev('net', True); self.log('internet is back, carrying on')
                else:
                    for _ in range(10):
                        if self.stop: break
                        time.sleep(0.5)
        return not self.stop
    def skip(self, why):
        k = re.sub(r'\s*\((?!excluded\))[^)]*\)', '', str(why)).strip()
        k = re.sub(r'based in [A-Z]{2}\b', 'based in a non-English country', k); k = re.sub(r'not English \(.*', 'not English', k)
        k = re.sub(r'[\d,]+', 'N', k) if k.startswith('under ') else k
        with self._sk_lock: self.skips[k] = self.skips.get(k, 0) + 1
    def skip_report(self, extra=None):
        top = sorted(self.skips.items(), key=lambda x: -x[1])
        try:
            d = os.environ.get('SR_LOG_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs'); os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, 'find.log'), 'a', encoding='utf-8') as f: f.write(json.dumps(dict(extra or {}, t=_now().isoformat()[:19], skips=dict(top))) + '\n')
        except Exception: pass
        return [{'why': k, 'n': n} for k, n in top[:8]]

    def find(self, mode, niches, custom_queries=None, settings=None):
        """searches -> cheap subscriber prefilter -> full checks, all in parallel.
        keep_going: after the planned searches, keeps fetching next pages and searches mined from your best new leads
        until you press Stop, nothing new turns up, or the day's quota is nearly used."""
        L = ls(); S = dict(load_settings(), **(settings or {}))
        existing = {l['channel_id'] for l in leads_ro()}
        try: processed = set(L.load_processed_ids()) if hasattr(L, 'load_processed_ids') else set()
        except Exception: processed = set()
        import sr_brain as B
        try:
            left0 = self._quota_left()
            if left0 is not None and left0 < int(S.get('quota_reserve', 20000)) + 5000:
                k = probe_keys(force=True)
                if k: self.log(f'YouTube has reset {k} key{"s" if k > 1 else ""} early: back in use')
        except Exception: pass
        try:
            B.credit_winners(leads_ro())   # people who replied: the searches that found them get boosted
            if any(n in CREATOR_NICHES for n in niches): threading.Thread(target=B.refresh_trends, args=(self.log,), daemon=True).start()   # once a day, ~8 quota units, never makes the search wait
        except Exception as e: self.log(f'search brain: {e}')
        queries = plan_queries(niches, custom_queries, int(S['max_searches']), tired=not S.get('keep_going'))
        keep = bool(S.get('keep_going')); reserve = int(S.get('quota_reserve', 20000))
        after = (_now() - timedelta(days=30 if mode == 'growing' else int(S['days_recent']))).strftime('%Y-%m-%dT%H:%M:%SZ')
        found, lock = [], threading.Lock(); cnt = {'checked': 0, 'searches': 0}
        self.sheet_ids, self.sheet_handles = set(), set()
        if S.get('sheet_push', True):
            try:   # channels already in your sheet (old V2 tab + SwipeReach Studio tab) are never "new"
                import sr_sheet; self.sheet_ids, self.sheet_handles = sr_sheet.known_ids()
                self.log(f'skipping {len(self.sheet_ids) + len(self.sheet_handles)} channels already in your sheet')
            except Exception as e: self.log(f'could not read your sheet for duplicates: {e}')
        claimed = set(existing) | set(processed) | self.sheet_ids; used_q = {q.lower() for _, q in queries}
        try: self._var = next_variants([q for _, q in queries])
        except Exception: self._var = {}
        self._days = int(S['days_recent'])
        self.log(f'{len(queries)} searches planned' + (' then keep going until you stop' if keep else ''))
        from concurrent.futures import ThreadPoolExecutor, as_completed, wait
        sp, cp, ep = ThreadPoolExecutor(max_workers=16), ThreadPoolExecutor(max_workers=48), ThreadPoolExecutor(max_workers=6)   # network-bound: more at once = faster
        def enrich_bg(lead):
            e = enrich(lead)
            if e:
                lead['email'] = e; lead.update(rate(lead)); self.ev('lead_update', {'channel_id': lead['channel_id'], 'email': e, 'score': lead['score'], 'tier': lead['tier'], 'fit': lead.get('fit')})
                sheet_mark()
        # mode 'both': each search uses the rules of the list its niche came from (your own searches use business rules)
        m_of = (lambda n: 'creators' if n in CREATOR_NICHES else 'business') if mode == 'both' else (lambda n: mode)
        cfuts = []; buf = []; buf_t = [time.time()]
        def flush_buf():   # saving 6,000+ leads takes a moment: save new ones in batches, not one by one
            if buf: add_leads(list(buf)); buf.clear(); sheet_mark()
            buf_t[0] = time.time()
        def rest():
            with lock: flush_buf()
        self.save_rest = rest   # a search that breaks off still saves its last few
        def on_lead(f, q=None, c=None):
            if f.cancelled() or c in self._unchecked: return   # you pressed Stop, or YouTube gave no answer, before this channel was checked
            lead = f.result()
            with lock:
                B.checked(q, lead)
                cnt['checked'] += 1
                if cnt['checked'] % 10 == 0: self.ev('checked', cnt['checked'])
                if not lead: return
                found.append(lead); self.ev('lead', lead)
                buf.append(lead)
                if len(buf) >= 15 or time.time() - buf_t[0] > 3: flush_buf()
            if not lead.get('email') and (lead.get('website') or 'linktr' in (lead.get('about') or '')): ep.submit(enrich_bg, lead)
        def do_search(niche, q, tok, dur, page, var=None):
            """one search + its subscriber prefilter, all inside the worker (so searches never queue behind each other)"""
            if self.stop or self.quota_out: return niche, q, [], [], None, dur, page, var
            with _SPACE_LK:   # at most ~1 search a second (6,000 units/min): Google's per-minute limit never trips
                w = _SPACE_T[0] + _GAP[0] - time.time()
                if w > 0: time.sleep(w)
                _SPACE_T[0] = time.time()
            self._miss.bad = False; cids, nxt = self._search(q, after, m_of(niche), 50, dur, tok, var); _search_ok()
            if not self._miss.bad: B.ran(q)   # YouTube said no (limit, error page): that says nothing about the search
            with lock: new = [c for c in dict.fromkeys(cids) if c not in claimed]; claimed.update(new)
            new = self._prefilter(new, self.creator(m_of(niche), niche), S) if new else []
            return niche, q, cids, new, nxt, dur, page, var
        # creators often post 20+ min videos: alternate medium (4-20 min) and long (20+ min) searches
        from collections import deque
        from concurrent.futures import FIRST_COMPLETED
        queue = deque((n, q, None, 'long' if (n in CREATOR_NICHES and n not in BUSINESS_NICHES and i % 2) else 'medium', 1) for i, (n, q) in enumerate(queries))
        pending = set(); self.quota_out = False; mined_at = [0]; dry_new = [0]; last_quota = [time.time()]; deep = [1]
        pool = list(dict.fromkeys(queries)); rnd = [0]; rnd_new = [0]; dry_rounds = [0]; saved_t = [time.time()]
        for n_ in niches:   # every search of the niches you picked, not just this run's planned ones
            for q_ in list(ALL_NICHES.get(n_, [])) + B.pool(n_): pool.append((n_, q_))
        pool = list(dict.fromkeys(pool))
        def refill():
            """out of searches: run the whole pool again a new way (sort order, country, an older date window). Never runs dry."""
            dry_rounds[0] = dry_rounds[0] + 1 if not rnd_new[0] else 0; rnd_new[0] = 0
            if dry_rounds[0] >= len(REFILL): return 0   # every way tried, nothing new anywhere
            rnd[0] += 1; v = REFILL[(rnd[0] + int(time.time() // 86400)) % len(REFILL)]
            with lock: extra = list(pool)
            extra.sort(key=lambda x: -B.rank(x[1]))   # the day's searches are limited: the ones that find great leads go first
            good = [x for x in extra if x[0] == 'custom' or not B.weak(x[1])]; rest = len(extra) - len(good)
            if good and rnd[0] % 4: extra = good   # ones that keep finding nothing only get another go every 4th round
            else: rest = 0
            queue.extend((n_, q_, None, 'long' if (n_ in CREATOR_NICHES and n_ not in BUSINESS_NICHES and i % 2) else 'medium', 1, v) for i, (n_, q_) in enumerate(extra))
            self.log(f'round {rnd[0] + 1}: running {"your best" if rest else "all"} {len(extra)} searches again ({v[0]} order' + (f', {v[1]}' if v[1] else '') + (f', videos from {v[2]} windows back' if v[2] else '') + ')' + (f', leaving out {rest} that keep finding nothing' if rest else ''))
            return len(extra)
        def top_up():   # keep every search slot busy: no waiting for a whole "round" to finish
            while queue and len(pending) < 16 and not self.stop and not self.quota_out:
                pending.add(sp.submit(do_search, *queue.popleft()))
        def mine():   # new searches from the best leads found so far (no pause: searches keep running meanwhile)
            with lock: fresh = found[mined_at[0]:]; mined_at[0] = len(found)
            got = self._mine(fresh, used_q)
            with lock: pool.extend((n_, q_) for n_, q_, *_ in got if (n_, q_) not in pool)
            for n_, q_, *_ in got: B.learn(q_, n_, 'your best new leads')
            if got: self.log(f'{len(got)} new searches from your best new leads'); B.save()
            queue.extend((n_, q_, None, d_, 1) for n_, q_, _, d_ in got)
            return len(got)
        top_up()
        while not self.stop:
            if not pending:
                if not keep: break
                wait(cfuts); mine()   # out of searches: learn from the last checks, then go again a new way
                if not queue and not refill(): self.log('every search has been run every way and nothing new turns up, stopping'); break
                top_up(); continue
            done, _ = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            if time.time() - saved_t[0] > 120: saved_t[0] = time.time(); B.save()   # a search can run for hours: a power cut keeps what it learned
            for f in done:
                pending.discard(f)
                niche, q, cids, new, nxt, dur, page, var = f.result(); cnt['searches'] += 1; deep[0] = max(deep[0], page); rnd_new[0] += len(new)
                self.log(f'"{q}"' + (f' (page {page})' if page > 1 else '') + f': {len(cids)} channels, {len(new)} worth checking')
                self.ev('progress', {'i': cnt['searches'], 'n': len(queries) if not keep else 0, 'q': q, 'done': cnt['searches'] if not keep else 0, 'total': len(queries) + 1, 'round': deep[0]})
                for c in new:
                    fu = cp.submit(self._safe_check, c, m_of(niche), niche, q, S); fu.add_done_callback(lambda f, q=q, c=c: on_lead(f, q, c)); cfuts.append(fu)
                dry_new[0] = 0 if new else dry_new[0] + 1
                if keep and nxt and len(cids) >= 20 and len(new) >= 2: queue.append((niche, q, nxt, dur, page + 1, var))   # next page only if this page still found new people (searches are limited to 10,000/day)
            if self.quota_out: self.log('YouTube quota used up for today, stopping'); break
            if keep:
                if len(found) - mined_at[0] >= 8: mine()
                if time.time() - last_quota[0] > 4:   # fast searches burn quota quickly: check often
                    last_quota[0] = time.time(); left = self._quota_left()
                    if left is not None and left < reserve: self.log(f'stopping: only {left:,} quota left today (keeping {reserve:,} spare)'); break
                if dry_new[0] >= 60:   # this way of searching is used up: skip to the next way instead of stopping
                    dry_new[0] = 0; queue.clear()
                    if not refill(): self.log('every search has been run every way and nothing new turns up, stopping'); break
                with lock:
                    if time.time() - buf_t[0] > 3: flush_buf()
            top_up()
        sp.shutdown(wait=False, cancel_futures=True); cp.shutdown(wait=True, cancel_futures=self.stop)   # waits for running checks + their callbacks
        ep.shutdown(wait=not self.stop, cancel_futures=self.stop)   # email lookups finish unless you pressed Stop
        with lock: flush_buf()
        try:
            for q_, n_, src in B.phrases([l for l in found if l.get('tier') == 'HIGH']): B.learn(q_, n_, src)
            B.save()
        except Exception: pass
        left = self._quota_left(); low_q = left is not None and left < 1000   # not known is not the same as used up
        skips = self.skip_report({'mode': mode, 'searches': cnt['searches'], 'checked': cnt['checked'], 'found': len(found)})
        self.ev('done', {'checked': cnt['checked'], 'found': len(found), 'stopped': self.stop, 'searches': cnt['searches'], 'quota_out': bool(self.quota_out or low_q), 'skips': skips,
                         'resets_in_min': ls()._quota_reset_minutes_left() if hasattr(ls(), '_quota_reset_minutes_left') else None})
        return found

    def _quota_left(self):
        try:
            L = ls(); i = int(L.SETTINGS.get('active_key_index', 0) or 0)
            return sum(max(0, L.get_key_quota(k) - L.key_quota_used[k]) for k in range(len(L.API_KEYS)))
        except Exception: return None

    def _mine(self, leads, used):
        """new searches from what your best new leads actually title their videos (real phrases they repeat)"""
        import sr_brain as B
        out = []
        for q, n, src in B.phrases(sorted((l for l in leads if l.get('tier') == 'HIGH'), key=lambda x: -x.get('score', 0))[:15]):
            if q.lower() not in used and B._ok(q): used.add(q.lower()); out.append((n or 'mined', q, None, 'medium'))
        return out[:20]

    def _safe_check(self, c, mode, niche, q, S):
        if self.stop: self._unchecked.add(c); return None
        for go in range(4):
            try: return self.check(c, mode, niche, q, S)
            except Exception as e:
                if go < 3 and not re.search(r'(?i)quota|exhaust|all keys', str(e)) and self.wait_net(): continue
                self.log(f'check failed {c}: {e}'); self._unchecked.add(c); return None

    def _prefilter(self, cids, cr, S):
        """one channels.list call per 50 ids (1 unit) to drop channels outside the subscriber range"""
        if not cids: return []
        L = ls(); lo, hi = self.sub_range(S, cr); keep = []
        for i in range(0, len(cids), 50):
            chunk = cids[i:i + 50]
            try:
                r = L.execute_with_rotation(lambda yt, ids=','.join(chunk): yt.channels().list(part='snippet,statistics,brandingSettings', id=ids, maxResults=50).execute(), 1)
                stats = {}
                self._handles = getattr(self, '_handles', {})
                for it in (r or {}).get('items', []):
                    stats[it['id']] = it.get('statistics', {}); self._handles[it['id']] = (it.get('snippet') or {}).get('customUrl', '')
                    try: self._seed(it)   # full channel info from the same 1-unit call, so the check needs no extra request
                    except Exception: pass
            except Exception: keep += chunk; continue
            for c in chunk:
                st = stats.get(c)
                if st is None: continue
                h = (getattr(self, '_handles', {}) or {}).get(c, '')
                if h and h.lower() in getattr(self, 'sheet_handles', set()): continue   # already in your sheet
                if st.get('hiddenSubscriberCount'): keep.append(c); continue
                try: n = int(st.get('subscriberCount') or 0)
                except Exception: n = 0
                if lo <= n <= hi: keep.append(c)
        return keep

    def _seed(self, ch):
        L = ls(); sn = ch.get('snippet', {}); st = ch.get('statistics', {}); br = ch.get('brandingSettings', {}).get('channel', {})
        th = sn.get('thumbnails', {}); photo = (th.get('high') or th.get('medium') or th.get('default') or {}).get('url', '')
        L.save_cached_channel(ch['id'], {'title': sn.get('title', 'N/A'), 'description': sn.get('description', ''), 'custom_url': sn.get('customUrl', 'N/A'),
            'published_at': sn.get('publishedAt', 'N/A'), 'country': sn.get('country', 'N/A'), 'subscriber_count': st.get('subscriberCount', 'Hidden'),
            'video_count': st.get('videoCount', '0'), 'view_count': st.get('viewCount', '0'), 'keywords': br.get('keywords', ''), 'channel_id': ch['id'],
            'featured_channels': br.get('featuredChannelsUrls', []), 'photo': photo})

    def videos(self, cid, n=15):
        """same output as the old get_recent_videos_detailed, minus its global lock (which made every channel wait in one line)"""
        L = ls()
        c = L.load_cached_videos(cid, n)
        if c is not None: return [v for v in c if not v.get('was_live')]   # lists saved by older versions can still hold a video that wasn't out yet
        try:
            pr = L.execute_with_rotation(lambda yt: yt.playlistItems().list(part='contentDetails', playlistId='UU' + cid[2:], maxResults=n).execute(), 1)
        except Exception as e:
            if '404' in str(e) or 'playlistNotFound' in str(e): L.save_cached_videos(cid, n, []); return []
            raise
        ids = [i['contentDetails']['videoId'] for i in (pr or {}).get('items', []) if i.get('contentDetails', {}).get('videoId')]
        if not ids: L.save_cached_videos(cid, n, []); return []
        vr = L.execute_with_rotation(lambda yt: yt.videos().list(part='snippet,statistics,contentDetails', id=','.join(ids)).execute(), 1)
        out = []
        for v in (vr or {}).get('items', []):
            dur = L.parse_duration(v['contentDetails'].get('duration', 'PT0S')); sn = v['snippet']; d = sn.get('description', '')
            if sn.get('liveBroadcastContent', 'none') in ('live', 'upcoming'): continue   # not out yet: nobody can have "just watched" it, and its 0 views aren't real
            out.append({'video_id': v['id'], 'title': sn['title'], 'url': f"https://www.youtube.com/watch?v={v['id']}", 'published_raw': sn['publishedAt'],
                        'published': sn['publishedAt'][:10], 'views': v['statistics'].get('viewCount', '0'), 'likes': v['statistics'].get('likeCount', '0'),
                        'comments': v['statistics'].get('commentCount', '0'), 'duration_seconds': dur, 'duration': L.format_duration_human(dur),
                        'thumbnail': sn['thumbnails'].get('medium', {}).get('url', ''), 'description': d[:1000], 'tags': sn.get('tags', [])[:20], 'was_live': False})
        out.sort(key=lambda x: x['published_raw'], reverse=True)
        if out: L.save_cached_videos(cid, n, out)
        return out

    def _check_many(self, cids, mode, niche, q, S):
        """checks channels 4 at a time (same as old SwipeReach's worker count), yields (cid, lead|None) as they finish"""
        from concurrent.futures import ThreadPoolExecutor, as_completed
        def one(c):
            if self.stop: return c, None
            return c, self._safe_check(c, mode, niche, q, S)
        with ThreadPoolExecutor(max_workers=48) as ex:
            futs = [ex.submit(one, c) for c in cids]
            for f in as_completed(futs):
                yield f.result()

    def similar(self, cid, S=None, limit=40):
        """lookalikes of a lead you liked: its featured channels + topic searches (old SwipeReach 'Discover similar')"""
        L = ls(); S = dict(load_settings(), **(S or {}))
        seed = dict(next((l for l in leads_ro() if l['channel_id'] == cid), {})); info = L.get_channel_info(cid) or {}
        vids = self.videos(cid, 15) or []
        existing = {l['channel_id'] for l in leads_ro()}
        try: processed = set(L.load_processed_ids())
        except Exception: processed = set()
        ids = []
        for f in info.get('featured_channels') or []:
            m = re.search(r'UC[\w-]{22}', f)
            if m: ids.append(m.group(0))
        try: qs = L.extract_topic_queries(info, [v.get('title', '') for v in vids], [])[1:1 + max(2, int(S.get('max_searches', 12)) // 2)]   # [0] is their own name
        except Exception: qs = []
        after = (_now() - timedelta(days=int(S['days_recent']))).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.log(f'similar to {info.get("title")}: {len(ids)} featured channels, {len(qs)} searches')
        mode, niche = seed.get('mode', 'business'), seed.get('search_niche') or seed.get('niche', 'similar')
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:   # all topic searches at once
            for i, r in enumerate(ex.map(lambda q: self._search(q, after, mode, 50)[0], qs)):
                ids += r; self.ev('progress', {'i': i + 1, 'n': len(qs), 'q': qs[i], 'done': i + 1, 'total': len(qs) + 1})
        cand = [c for c in dict.fromkeys(ids) if c != cid and c not in existing and c not in processed]
        cr = self.creator('creators' if mode == 'creators' else 'business', niche)
        cand = self._prefilter(cand, cr, S)[:max(limit, 120)]
        found, checked = [], 0
        for c, lead in self._check_many(cand, 'business' if mode == 'growing' else mode, niche, 'similar to ' + (info.get('title') or ''), S):
            checked += 1
            if lead:
                found.append(lead); self.ev('lead', lead)
                add_lead(lead); sheet_mark()
            if self.stop: break
        self.ev('done', {'checked': checked, 'found': len(found), 'stopped': self.stop})
        return found

    def _search(self, q, after, mode, n, dur='medium', page=None, var=None):
        """returns (channel ids, next page token). var = (order, region, window): window k = the k-th date window before the usual one"""
        L = ls()
        def req(yt):   # one search costs 100 units whatever maxResults is, so always take 50
            order, region, older = VARIANTS[getattr(self, '_var', {}).get(q.lower(), 0)]
            win = 1 if older else 0
            if var: order, region, win = var
            kw = dict(part='snippet', q=q, type='video', maxResults=50, publishedAfter=after,
                      order='viewCount' if mode == 'growing' else order, relevanceLanguage='en', videoDuration=dur)
            if region: kw['regionCode'] = region
            if win and mode != 'growing':
                try:
                    a_ = datetime.strptime(after, '%Y-%m-%dT%H:%M:%SZ'); days = getattr(self, '_days', 60)
                    kw['publishedBefore'] = (a_ - timedelta(days=days * (win - 1))).strftime('%Y-%m-%dT%H:%M:%SZ'); kw['publishedAfter'] = (a_ - timedelta(days=days * win)).strftime('%Y-%m-%dT%H:%M:%SZ')
                except Exception: pass
            elif older and mode != 'growing' and False:   # the window before the usual one: same niche, people the recent search never shows
                try:
                    a_ = datetime.strptime(after, '%Y-%m-%dT%H:%M:%SZ'); days = getattr(self, '_days', 60)
                    kw['publishedBefore'] = after; kw['publishedAfter'] = (a_ - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')
                except Exception: pass
            if page: kw['pageToken'] = page
            return yt.search().list(**kw).execute()
        try:
            for go in range(4):
                try: r = L.execute_with_rotation(req, 100); break
                except Exception as e:   # Wi-Fi gone or PC just woke up: keep this search and run it again, don't lose it
                    if go == 3 or re.search(r'(?i)quota|exhaust|all keys', str(e)) or not self.wait_net(): raise
        except Exception as e:
            self.log(f'search failed: {e}'); self._miss.bad = True
            if re.search(r'(?i)quota|exhaust|all keys', str(e)): self.quota_out = True
            return [], None
        out = []
        for it in (r or {}).get('items', []):
            c = (it.get('snippet') or {}).get('channelId')
            if c and c not in out: out.append(c)
        return out, (r or {}).get('nextPageToken')

    @staticmethod
    def creator(mode, niche): return mode == 'creators' or (mode == 'growing' and niche in CREATOR_NICHES and niche not in BUSINESS_NICHES)
    @staticmethod
    def sub_range(S, cr): return (int(S['cr_min_subs']), int(S['cr_max_subs'])) if cr else (int(S['min_subs']), int(S['max_subs']))

    def check(self, cid, mode, niche, q, S):
        L = ls(); cr = self.creator(mode, niche)
        info = L.get_channel_info(cid)
        if not info: self.skip('channel could not be read'); return None
        try: subs = int(info.get('subscriber_count') or 0)
        except Exception: subs = 0
        lo, hi = self.sub_range(S, cr)
        if subs and not (lo <= subs <= hi): self.skip('outside your subscriber range'); return None
        cc_ = str(info.get('country') or '').upper()
        if cc_ and cc_ not in ('N/A', 'NONE') and cc_ not in NATIVE_EN and cc_ not in EN_OK_ABROAD: self.skip(f'based in {cc_} (not a native-English country)'); return None   # known already: no need to spend quota on their videos
        vids = self.videos(cid, 15) or []
        with _THINK: a = analyze(info, vids, mode, {'creator': cr, 'min_views': S.get('cr_min_views', 0), 'need_money': S.get('cr_need_money', True)} if cr else None)
        if a['tier'] == 'EXCLUDED':
            soft = mode == 'business' and all(x.startswith(('no sponsors or paid', 'under ')) for x in a['excluded'])   # a clinic or a contractor with few views and no sponsor is still a business: their own words decide
            if soft:
                with _THINK: lead = lead_from(info, vids, a, mode, niche, q); lead.update(rate(lead, [min(a['score'], 41), 'LOW']))
                if lead['fit']['k'] == 'biz' and lead['tier'] != 'LOW' and 'no clear proof they sell something' not in lead['fit']['no'] and lead.get('niche') not in SKIP_NICHES and (S.get('min_tier') != 'HIGH' or lead['tier'] == 'HIGH'): return lead
            for x in a['excluded'][:3]: self.skip(x)
            return None
        weak = a['tier'] == 'LOW' and (mode != 'business' or a['score'] < 32)   # a business that can clearly pay gets a second look below
        if weak: self.skip('weak fit (score under 42)'); return None
        with _THINK: lead = lead_from(info, vids, a, mode, niche, q); lead.update(rate(lead, [a['score'], a['tier']]))
        if mode == 'business' and lead['fit']['k'] != 'biz' and lead['tier'] != 'HIGH': self.skip('no business seen (a hobby or creator channel)'); return None   # Ritch, Dec 26: "i just really wanna do business people"
        if lead['tier'] == 'LOW': self.skip('weak fit (score under 42)'); return None
        if S.get('min_tier') == 'HIGH' and lead['tier'] != 'HIGH': self.skip('only "Great" leads wanted (Setup)'); return None
        if lead.get('niche') in SKIP_NICHES: self.skip(SKIP_NICHES[lead['niche']]); return None
        return lead
