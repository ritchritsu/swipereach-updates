"""SwipeReach Studio - lead finding engine.
Finds YouTube channels that (1) likely need an editor and (2) can likely pay, in three modes:
  business  - people who run a business and teach/sell on YouTube (golf, gardening, guitar lessons...)
  creators  - long-form creators (documentary, educational, vlogs, gaming, commentary, storytelling)
  growing   - channels whose recent videos are clearly beating their usual views (the algorithm is pushing them)
Reuses LeadScraper's proven YouTube code (API keys, quota rotation, caching, email extraction)."""
import os, time, sys, re, json, time, threading, shutil, statistics, importlib.util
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
        try: lp = low(rx.pattern); out.append((re.compile(lp, rx.flags & ~re.IGNORECASE), lit(lp), lab))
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
_BLOCK_NOT = {'on chain', 'over under', 'over-under', 'quantum leap', 'quantum jump', 'cabal'}   # ordinary words: a chainsaw, a woodworking joint, a TV show, a game faction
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
    name = (title or '').lower(); own = name + ' ' + (about or '').lower() + ' ' + (keywords or '').lower(); ts = [(t or '').lower() for t in titles]
    for i, (rx, w, _) in enumerate(_fast_list('_EXCLUDE_KW_RES')):
        if i in _BLOCK_OFF: continue
        hard = i in _BLOCK_HARD
        if _hit(rx, own if hard else name): return True
        if sum(1 for t in ts if _hit(rx, t)) >= (2 if hard else max(3, len(ts) * 0.35)): return True
    return False

# technical / finance / legal people Ritch doesn't want to edit for
TECH_RE = re.compile(r"(?i)\b(real ?estate(?! (?:photo|video|shoot|drone))|realtor|mortgage|accountant|accounting|bookkeep\w*|cpa|tax(es)? (tips|advice|strateg\w+)|lawyer|attorney|law firm|legal advice|insurance (agent|broker)|day trad\w+|forex|crypto\w*|stock market|options trading)\b")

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
def real_name(n, said=False):
    """is this word safe to greet someone with? said: they wrote "I'm ..." themselves"""
    ps = [plain(p) for p in str(n or '').split('-') if p]
    return bool(ps) and all(p in _FIRST and p not in _FIRST_NEVER and (said or p not in _FIRST_WORD) for p in ps)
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
def guess_name(title, desc='', email='', vdesc=''):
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

PLATFORM_EMAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(patreon|skool|streamlabs|theguardian|nytimes|domain|example|email|youtube|google|apple|amazon|kajabi|teachable|gumroad|stan|linktree|beacons|substack|squarespace|wix|shopify|paypal|stripe|discord|twitch|tiktok|instagram|facebook|twitter|x|spotify|epidemicsound|artlist|nordvpn|skillshare|audible|bbc|cnn)\.(?:com|co|org|net|gg|io|store|tv|me|live)\b")
WEB_JUNK_EMAIL = re.compile(r"(?i)@(?:[\w-]+\.)*(w3|schema|creativecommons|wordpress|wixpress|sentry|sentry-next|godaddy|cloudflare|gstatic|jquery|github|mozilla|"
                            r"mailchimp|sendgrid|hubspot|zendesk|intercom|automattic|gravatar|jsdelivr|unpkg|fontawesome|adobe|microsoft|w3schools|cookiebot|onetrust)\.(?:com|org|net|io|co)$"
                            r"|^(privacy|legal|abuse|dmca|copyright|webmaster|postmaster|hostmaster|security|gdpr|unsubscribe|bounce|mailer-daemon|no-?reply|donotreply|giving|public-[\w-]+)@")
PLACEHOLDER = re.compile(r"(?i)^(you|your|name|yourname|email|user|username|someone|test|sample|first\.?last|john\.?doe|abc|xyz)@")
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
AVOID_TOPICS = [
    (CARS_RX, 'cars / motorcycles (you skip these)'),   # Ritsu, Dec 10
    # Ritch's picks, Oct 31: no money/business coaching, no stock/investing talk, no podcasts, no military history, no family channels
    (re.compile(r"(?i)\b(make money online|passive income|side hustles?|business coach(ing)?|scale your (business|agency)|high[- ]ticket|agency owners?|marketing agency|"
                r"clickfunnels|amazon fba|copywriting|financial coach(ing)?|money coach(ing)?|money mindset|entrepreneurs?(hip)?|startup founders?|grow your business)\b"), 'money / business coaching (you skip these)'),
    (re.compile(r"(?i)\b(stock market|stocks? to buy|stock (analysis|picks?)|value investing|dividend stocks?|wall street|investor'?s podcast|earnings (report|call)|"
                r"portfolio update|buy the dip|s&p ?500|nasdaq|warren buffett|business explained)\b"), 'investing / business talk (you skip these)'),
    (re.compile(r"(?i)\b(podcast|pod cast|full episode)\b"), 'podcast (you skip these)'),
    (re.compile(r"(?i)\b(ww1|ww2|wwii|world war|military history|warfare|wehrmacht|nazis?|third reich|vietnam war|korean war|war documentary|"
                r"battle of (the )?\w+|d-day|tank battles?|fighter jets?)\b"), 'military / war history (you skip these)'),
    (re.compile(r"(?i)\b(family vlogs?|family channel|our family|mom of \d+|dad of \d+|mum of \d+|family of \d+|homeschool\w*|our kids|kids react)\b"), 'family channel (you skip these)'),
    (re.compile(r"(?i)\b(politics?|political|democrats?|republicans?|liberals?|conservatives?|trump|biden|maga|leftist|right[- ]wing|left[- ]wing|elections?|congress|parliament|socialism|communism|woke)\b"), 'politics (you skip these)'),
    (re.compile(r"(?i)\b(religio\w*|christian\w*|church|bible|jesus|god's|sermon|prayer|islam\w*|muslim|quran|allah|hindu\w*|buddhis\w*|atheis\w*|apologetics|theology|catholic|scripture)\b"), 'religion (you skip these)'),
    (re.compile(r"(?i)\b(drama|spill(ing)? the tea|tea time|exposing|got cancel(l)?ed|callout|scandal|downfall of|gossip)\b"), 'drama / tea (you skip these)'),
    (re.compile(r"(?i)\b(gore|gory|graphic violence|disturbing footage|real death|brutal kill|dismember\w*|autopsy|crime scene photos)\b"), 'gore (you skip these)'),
    (re.compile(r"(?i)\b(nsfw|onlyfans|sexy|thirst trap|hentai|lewd|adult content|stripper|fetish)\b|18\+"), 'sexual content (you skip these)')]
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
    with open(p, encoding='utf-8') as f: d = json.load(f)
    if not isinstance(d, list): raise ValueError('not a list')
    return d
_LIVE = {'L': None, 'idx': None, 'disk': None}   # the one in-memory list of leads; the disk copy follows it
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
def _replay(L):
    """apply the change journal on top of leads.json (a cut-off last line from a crash is skipped)"""
    if not os.path.exists(JOURNAL): return L
    pos = {l.get('channel_id'): i for i, l in enumerate(L)}; dead = set()
    with open(JOURNAL, encoding='utf-8') as f:
        for line in f:
            try: r = json.loads(line)
            except Exception: continue
            if not isinstance(r, dict): continue   # junk line: never stop the app from opening
            if isinstance(r.get('l'), dict):
                l = r['l']; c = l.get('channel_id'); i = pos.get(c)
                if i is None or i in dead: pos[c] = len(L); L.append(l)
                else: L[i] = l
            elif isinstance(r.get('d'), str):
                i = pos.pop(r['d'], None)
                if i is not None: dead.add(i)
    return [l for i, l in enumerate(L) if i not in dead] if dead else L
def _live():
    """the live list. Re-read only if the file was changed by something else (a fix script) and we have nothing unsaved."""
    with _lock:
        k = _disk_key()
        if _LIVE['L'] is None or (not _PEND['t'] and k != _LIVE['disk']):
            first = _LIVE['L'] is None
            if not first:   # the file was damaged or taken away while the app is open: what's in memory is the newest good copy, write it back
                try: _read(LEADS_FILE)
                except Exception:
                    _DIRTY['full'] = True; _LIVE['disk'] = k; _schedule(); return _LIVE['L']
            _LIVE['L'] = _replay(_read_disk()); _LIVE['disk'] = _disk_key() if k is None or not os.path.exists(LEADS_FILE) or _disk_key() != k else k; _LIVE['idx'] = None; _FP.clear(); _bump()
            if first: threading.Timer(3.0, lambda: mutate(lambda L: None)).start()   # change-check snapshots ready before the first sync needs them
        return _LIVE['L']
def load_leads():
    """your own copy of all leads (safe to change; save with save_leads). Prefer leads_ro/mutate: they don't copy."""
    import pickle
    return pickle.loads(pickle.dumps(_live(), protocol=pickle.HIGHEST_PROTOCOL))
SEARCHING = [0]   # >0 while a search runs: background jobs step aside
_RO_N = [0]   # bumps every time the leads change (the page uses it to skip re-sending the list)
_CHG = []   # (version, channel_id) for single-lead edits, or (version, None) = everything may have changed: the page then gets only what changed
def _bump(cid=None):
    _RO_N[0] += 1; _CHG.append((_RO_N[0], cid)); del _CHG[:-500]
def leads_ro():
    """all leads, read-only and instant (no copy). NEVER change what it returns; use mutate()/patch()."""
    return _live()
def _index():
    if _LIVE['idx'] is None: _LIVE['idx'] = {l.get('channel_id'): l for l in _live()}
    return _LIVE['idx']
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
        mutate(f)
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
        if lab != l.get('niche'): u['proof'] = proof_for(lab, l.get('mode', 'business'))
        upd[l['channel_id']] = u
    def f(Lx):
        for x in Lx:
            if x['channel_id'] in upd and not x.get('niche_lock'): x.update(upd[x['channel_id']])
    if upd: mutate(f); sheet_mark()
    return len(upd)
def hide_avoided():
    """leads you haven't contacted that are about a topic you skip (cars / motorcycles...): moved to Skipped, never deleted"""
    def f(L):
        n = 0
        for l in L:
            if (l.get('status') or 'new') != 'new' or l.get('mode') == 'manual': continue
            vt = [t for t in (l.get('video_titles') or []) if t]
            for rx, why in AVOID_TOPICS:
                if (str(l.get('niche') or '') in ('cars', 'motorcycles') and rx is CARS_RX) or rx.search((l.get('title') or '') + ' ' + (l.get('about') or '')[:400]) or (vt and sum(1 for t in vt if rx.search(t)) >= max(3, len(vt) * 0.35)):
                    l['status'] = 'skip'; l['hidden_why'] = why; l.setdefault('history', []).append({'t': _now().isoformat()[:19], 'status': 'skip'}); n += 1; break
        return n
    n = mutate(f); sheet_mark(); return n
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
    mutate(f); sheet_mark()
    return {'checked': len(leads), 'changed': changed, 'backup': bak}
def add_leads(new):
    """several new leads in ONE save (a search finds them in bursts: one write instead of one per lead)"""
    if not new: return 0
    def f(L):
        have = {x['channel_id'] for x in L}; n = 0
        for l in new:
            if l['channel_id'] not in have: L.append(l); have.add(l['channel_id']); n += 1
        return n
    n = mutate(f)
    if n: _tag_new_soon([l.get('channel_id') for l in new if l.get('mode') != 'manual'])
    return n
_BAK_T = [0.0]; _PEND = {'t': None}
_DIRTY = {'full': False, 'cids': set(), 'dead': set()}   # what the next write has to put on disk
_FP = {}   # id(lead) -> snapshot as of the last change check (tells mutate() which leads it really changed)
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
        _LIVE['L'] = L; _LIVE['idx'] = None; _FP.clear(); _DIRTY['full'] = True; _bump(); _schedule()
def _schedule():
    if not _PEND['t']:
        _PEND['t'] = threading.Timer(0.5, flush_leads); _PEND['t'].daemon = True; _PEND['t'].start()
def _write_full(L, closing=False):
    data = json.dumps(L, separators=(',', ':'))
    tmp = LEADS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f: f.write(data); f.flush(); os.fsync(f.fileno())
    bak = LEADS_FILE + '.bak'
    with _lock:
        swap(tmp, LEADS_FILE)
        try: os.remove(JOURNAL)
        except FileNotFoundError: pass
        except Exception:   # busy (antivirus, backup tool): empty it instead, or its old changes would undo this save at the next start
            try: open(JOURNAL, 'w').close()
            except Exception: pass
        _LIVE['disk'] = _disk_key()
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
    """write what changed. Normally: append the changed leads to the journal (a few KB, instant). The whole 200 MB
    leads.json is rewritten only when the list was replaced/reordered, when the journal gets big, or when the app closes."""
    with _lock:
        if not _PEND['t'] and not compact: return
        _PEND['t'] = None; L = _LIVE['L']
        if L is None: return
        jsz = os.path.getsize(JOURNAL) if os.path.exists(JOURNAL) else 0
        full = _DIRTY['full'] or not os.path.exists(LEADS_FILE) or jsz > 40e6 or (compact and (jsz or _DIRTY['cids'] or _DIRTY['dead']))
        if not full:
            idx = _index(); lines = [json.dumps({'d': c}) for c in _DIRTY['dead']]
            pos = {l.get('channel_id'): i for i, l in enumerate(L)}   # in list order, so new leads come back in the same order
            lines += [json.dumps({'l': idx[c]}, separators=(',', ':')) for c in sorted((c for c in _DIRTY['cids'] if c in idx), key=lambda c: pos.get(c, 0))]
        took.update(full=full, cids=_DIRTY['cids'], dead=_DIRTY['dead'])   # exactly what this write is about: goes back if it fails
        _DIRTY['full'] = False; _DIRTY['cids'] = set(); _DIRTY['dead'] = set()
        if not full:
            if lines:
                with open(JOURNAL, 'a+b') as f:   # a cut-off last line (PC died mid-write) must not swallow this one
                    f.seek(0, 2); cut = False
                    if f.tell():
                        f.seek(-1, 2); cut = f.read(1) != b'\n'; f.seek(0, 2)
                    f.write((('\n' if cut else '') + '\n'.join(lines) + '\n').encode('utf-8')); f.flush(); os.fsync(f.fileno())
            return
    _write_full(L, compact)
import atexit; atexit.register(lambda: flush_leads(compact=True))   # never lose the last change when the app closes; leaves one tidy leads.json

def mutate(fn):
    """change leads in place: fn(list) edits the live list; no copying of 30,000 leads per click.
    Afterwards only the leads that really changed are saved and sent to the page (a sync that changes nothing costs nothing)."""
    with _lock:
        L = _live()
        if not _FP or len(_FP) != len(L): _FP.clear(); _FP.update((id(l), _fp(l)) for l in L)
        before = {id(l): l.get('channel_id') for l in L}
        r = fn(L)
        now = set(); changed = []
        for l in L:
            i = id(l); now.add(i)
            if not _same(l, _FP.get(i)): _FP[i] = _fp(l); changed.append(l.get('channel_id'))
        dead = [c for i, c in before.items() if i not in now]
        for i in [i for i in _FP if i not in now]: del _FP[i]
        if not changed and not dead: return r
        _LIVE['idx'] = None
        live_ids = {l.get('channel_id') for l in L}
        _DIRTY['dead'].update(c for c in dead if c not in live_ids); _DIRTY['cids'].update(changed)
        if dead or len(changed) > 2000: _bump()   # huge changes / removals: the page reloads the list
        else:
            for c in changed: _bump(c)
        _schedule(); return r
def patch(cid, **kw):
    with _lock:
        l = _index().get(cid)
        if l is None or l not in _live(): return mutate(lambda L: next((x.update(kw) or x for x in L if x['channel_id'] == cid), None))
        l.update(kw); _FP[id(l)] = _fp(l); _DIRTY['cids'].add(cid); _bump(cid); _schedule(); return l
def add_lead(lead):
    def f(L):
        if lead['channel_id'] in {x['channel_id'] for x in L}: return False
        L.append(lead); return True
    ok = mutate(f)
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
def editor_credits(vids, title=''):
    """(how many videos credit a real editor, their names)"""
    n, who = 0, []
    for v in vids or []:
        k, names = ls().editor_credits([v]); names = [_ED_TAIL.sub('', x) for x in names if real_editor(x, title)]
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
_NEGATED = re.compile(r"(?i)\b(?:no|not|never|without|zero|isn'?t|aren'?t|don'?t|former|formerly|ex|quit|left|retired|used to|instead of|tired of|avoid(?:ing)?)\b[\s-]+(?:[\w'-]+[\s,]+){0,3}?(?=(?:ai|legal|tax|real|lawyer|attorney|account|book|mortgage|insur|crypto|forex|stock|day|cpa|realtor|car|mechanic|motor|drama|scandal|gossip|politic|religio|podcast|facebook|faceless|dropship)\w*)(?:[\w'-]+)(?: (?:estate|advice|agent|broker|generated|market|tools?|ads?|trad\w+))?")
def about_self(about):
    """the about text without what they say they are NOT: "no drama, no politics", "this is not legal advice", "former accountant" """
    return _NEGATED.sub(' ', re.sub(r'(?i)mortgage[- ]free', ' ', about or ''))
_LOOPS = re.compile(r"(?i)\b(?:(?:rain|ocean|nature|sleep|forest|water|fan|thunder\w*|wave|fire\w*) sounds?|(?:white|brown|pink) noise|\(?\b\d+ ?(?:hours?|hrs?)\)?(?= of (?:rain|sleep|relax|calm|sooth|music|nature|ocean|water|white|brown))|[(\[]\d+ ?(?:hours?|hrs?)[)\]]|lo-?fi|playlist|(?:study|chill\w*|relax\w*|sleep|cafe|jazz|meditation|focus|ambient) (?:beats|music|mix)|soundscapes?|for sleep(?:ing)?)\b")
_SONGS = re.compile(r"(?i)\(?\b(?:official (?:music |lyrics? )?(?:video|audio|visuali[sz]er)|lyrics? video|visuali[sz]er\)|provided to youtube)")
_EDITORS = re.compile(r"(?i)\b(?:video[- ]edit(?:ing|ors?)|post[- ]production|(?:edit(?:ing)? (?:in|with) )?(?:premiere pro|davinci resolve|final cut pro))\b")
_EDIT_T = re.compile(r"(?i)\b(?:edit(?:ing|ors?|s)? (?:youtube |my |your )?(?:videos?|workflow|breakdown|for (?:youtube|creators))|video edit\w*|retention editing|premiere(?: pro)?|davinci|final cut|after effects|transitions?|color grading|editing (?:tips|workflow|breakdown|tutorial))\b")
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
    if TECH_RE.search(title + ' ' + about[:600]): X.append('technical/finance/legal niche (excluded)')
    alltxt = title + ' ' + ' '.join(v.get('title', '') for v in vids[:10])
    nonlatin = sum(1 for ch in alltxt if ord(ch) > 0x24F and ch.isalpha()) / max(1, sum(1 for ch in alltxt if ch.isalpha()))
    lang_rx = r'(?i)\b(hindi|urdu|bangla|bengali|tamil|telugu|malayalam|marathi|kannada|tagalog|t[üu]rk[çc]e|bahasa|español|portugu[eê]s|deutsch|fran[çc]ais|arabic|nepali)\b(?! (?:calligraphy|coffee|food|recipes?|cooking|cuisine|bread|desserts?|sweets|style|tea|design|patterns?|art)\b)'
    if nonlatin > 0.15 or re.search(lang_rx, title) or sum(1 for v in vids[:10] if re.search(lang_rx, v.get('title') or '')) >= 2:   # one "Arabic coffee" video isn't an Arabic channel
        X.append('not an English channel')
    if ORG_RE.search(title) or ORG_ABOUT.search(about[:300]): X.append('company / institution channel (in-house team)')
    for rx, why in AVOID_TOPICS:   # topics Ritch doesn't edit: channel name/about, or a big share of recent videos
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
        if med < need_b and not (site or PAY_WORDS.search(desc)): X.append(f'under {need_b:,} views per video')   # a business owner selling lessons/services pays from the business, not the views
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
    fn, fc, fs = guess_name(info.get('title') or '', info.get('description') or '', email or '', vd)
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
    mutate(f)
    return email

def rescore_leads(fetch=True, progress=None, pause=lambda: False):
    """re-score saved leads with the current rules. Uses saved channel data, and fetches it again when it has expired
    (about 3 quota units per lead). Also re-checks email, website and first name with the stricter rules."""
    from concurrent.futures import ThreadPoolExecutor
    L = ls(); S = load_settings(); leads = [dict(x) for x in leads_ro() if x.get('mode') != 'manual']; upd = {}; changed = [0]; done = [0]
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
            if tier != l.get('tier'): changed[0] += 1
            upd[cid] = u
        finally:
            done[0] += 1
            if progress and done[0] % 20 == 0: progress(done[0], len(leads))
    with ThreadPoolExecutor(max_workers=16) as ex: list(ex.map(one, leads))
    def f(Lx):
        for x in Lx:
            if x['channel_id'] in upd: x.update(upd[x['channel_id']])
    mutate(f); sheet_mark()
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
        mutate(f)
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
                lead['email'] = e; self.ev('lead_update', {'channel_id': lead['channel_id'], 'email': e})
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
        vids = self.videos(cid, 15) or []
        a = analyze(info, vids, mode, {'creator': cr, 'min_views': S.get('cr_min_views', 0), 'need_money': S.get('cr_need_money', True)} if cr else None)
        if a['tier'] == 'EXCLUDED':
            for x in a['excluded'][:3]: self.skip(x)
            return None
        if a['tier'] == 'LOW': self.skip('weak fit (score under 42)'); return None
        if S.get('min_tier') == 'HIGH' and a['tier'] != 'HIGH': self.skip('only "Great" leads wanted (Setup)'); return None
        lead = lead_from(info, vids, a, mode, niche, q)
        if lead.get('niche') in SKIP_NICHES: self.skip(SKIP_NICHES[lead['niche']]); return None
        return lead
