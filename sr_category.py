"""Accurate lead categories (v47).

The search that found a channel is a weak hint: a "piano lessons" search also returns vlogs, podcasts and gaming channels.
The category here comes from the channel itself: what share of its video titles are about a topic, its name, its About text
and YouTube's own topic for the channel. The search niche is only a small tie-breaker. Pure Python, no quota, ~0.2 ms a lead.
"""
import re

# label, parent (or None), keywords (word-boundary regex, plural 's' allowed), YouTube topics, weight
# weight < 1 = vague words (vlog, review, explained) that should only win when nothing specific matches
_C = [
    # ---- gaming ----
    ('gaming', None, r"gaming|gameplay|let'?s play|playthrough|walkthrough|speedrun|gamer|video ?game|ps[45]|playstation|xbox|nintendo|switch 2|steam deck|"
        r"minecraft|fortnite|roblox|gta ?[v56]?|pokemon|zelda|mario|genshin|league of legends|valorant|overwatch|apex legends|game review|indie game|"
        r"modded|boss fight|dlc|patch notes|tier list", ['Video game culture', 'Action game', 'Action-adventure game', 'Casual game', 'Puzzle video game',
        'Racing video game', 'Sports game', 'Music video game'], 1),
    ('strategy games', 'gaming', r"total war|civilization|civ ?(?:5|6|7|vi|vii)|hearts of iron|hoi ?4|stellaris|crusader kings|ck3|europa universalis|eu ?[45]|"
        r"paradox|age of empires|aoe ?[24]|rts|4x|grand strategy|city ?builder|cities:? skylines|factorio|rimworld|xcom|starcraft|anno \d+|manor lords|frostpunk|"
        r"timberborn|victoria 3|bannerlord|mount ?& ?blade|company of heroes|warhammer 3|strategy game|colony sim|dwarf fortress|oxygen not included|satisfactory|"
        r"kerbal|banished|tropico|age of wonders|endless legend|humankind|polytopia|they are billions|terra invicta", ['Strategy video game', 'Simulation video game'], 1),
    ('RPGs', 'gaming', r"rpg|baldur'?s gate|bg3|elden ring|dark souls|soulslike|souls ?like|bloodborne|sekiro|skyrim|elder scrolls|witcher|final fantasy|persona \d|"
        r"diablo|path of exile|poe ?2?|cyberpunk|dragon age|mass effect|fallout|starfield|divinity|pathfinder|kingdom come|lies of p|monster hunter|jrpg|crpg|"
        r"dragon'?s dogma|dungeons? (?:&|and) dragons|d&d|dnd|tabletop", ['Role-playing video game'], 1),
    ('horror games', 'gaming', r"horror game|scary game|fnaf|five nights|resident evil|silent hill|outlast|phasmophobia|lethal company|amnesia|dead space|"
        r"alien isolation|poppy playtime|indie horror|survival horror", [], 1),
    ('shooter games', 'gaming', r"fps|call of duty|cod|warzone|battlefield|counter.?strike|cs2|csgo|escape from tarkov|tarkov|arma ?[34]?|squad|ready or not|"
        r"rainbow six|r6|halo|destiny 2|helldivers|hunt showdown|delta force|the finals|insurgency|hell let loose", [], 1),
    ('Minecraft', 'gaming', r"minecraft|hypixel|bedwars|skyblock|hardcore minecraft|redstone", [], 1),
    ('survival games', 'gaming', r"survival game|7 days to die|valheim|rust|ark|dayz|subnautica|the forest|sons of the forest|project zomboid|don'?t starve|"
        r"grounded|palworld|enshrouded|green hell|raft", [], 1),
    # ---- music ----
    ('music', None, r"music|song|songs|cover|album|band|musician|beat|beats|official video|lyric|lyrics|live session|acoustic|concert|chords",
        ['Music', 'Pop music', 'Rock music', 'Hip hop music', 'Electronic music', 'Classical music', 'Jazz', 'Country music', 'Rhythm and blues',
         'Soul music', 'Reggae', 'Independent music', 'Christian music', 'Music of Latin America', 'Music of Asia'], 1),
    ('guitar', 'music', r"guitar|guitarist|fingerstyle|riffs?|fretboard|pedalboard|stratocaster|telecaster|les paul|fender|gibson|guitar lesson|solo lesson", [], 1),
    ('piano', 'music', r"piano|pianist|keyboard lesson|synthesia|grand piano|keys tutorial", [], 1),
    ('drums', 'music', r"drums?|drummer|drumming|drum lesson|drum cover", [], 1),
    ('singing', 'music', r"singing|vocals?|vocal coach|voice lesson|sing better|how to sing|vocal range", [], 1),
    ('music production', 'music', r"music production|producer|beat ?making|fl studio|ableton|logic pro|mixing|mastering|daw|synths?|serum|sample pack|making a beat", [], 1),
    ('violin & strings', 'music', r"violin|violinist|cello|cellist|viola|fiddle", [], 1),
    ('ukulele', 'music', r"ukulele|uke", [], 1),
    # ---- food ----
    ('cooking', None, r"recipes?|cooking|cook|dinner|meals?|kitchen|chef|meal prep|easy recipe|what i eat|homemade|one pot|air fryer|pasta|soup|curry|stir fry|"
        r"breakfast|lunch ideas", ['Food'], 1),
    ('baking', 'cooking', r"baking|bake|bread|sourdough|cakes?|cookies?|pastry|pastries|desserts?|cupcakes?|croissants?|pie crust|cake decorating", [], 1),
    ('BBQ & grilling', 'cooking', r"bbq|barbecue|grill|grilling|griddle|smoker|brisket|smoked|pellet grill|blackstone|ribs|pulled pork", [], 1),
    ('coffee', 'cooking', r"coffee|espresso|latte|barista|pour over|cappuccino|coffee roasting", [], 1),
    ('cocktails & drinks', 'cooking', r"cocktails?|wine|bartend(?:er|ing)|whiske?y|mixology|beer|homebrew|brewing|bourbon|sommelier", [], 1),
    ('food reviews', 'cooking', r"food review|mukbang|taste test|street food|trying every|fast food|rating every|food tour", [], 1),
    # ---- home & outdoors ----
    ('gardening', None, r"garden|gardening|gardener|plants?|raised beds?|compost|seeds?|seedlings?|houseplants?|harvest|tomato(?:es)?|permaculture|greenhouse|"
        r"grow your own|growing food|vegetable garden|lawn|landscaping|pruning|flowers?", [], 1),
    ('homesteading & farming', None, r"homestead|homesteading|off.?grid|chickens?|goats?|farm life|self.?sufficient|farming|farmer|tractor|cattle|ranch|"
        r"livestock|small farm|pigs|sheep|beekeeping|bees|honey", [], 1),
    ('woodworking', None, r"woodworking|woodworker|wood ?shop|furniture|cnc|lathe|wood ?turning|joinery|dovetail|table saw|epoxy table|router table|hand tools", [], 1),
    ('DIY & home renovation', None, r"diy|renovation|renovating|remodel|home improvement|house build|tiling|tile|drywall|plumbing|plumber|electrician|wiring|"
        r"contractor|construction|framing|roofing|flooring|bathroom remodel|kitchen remodel|fixer upper|tiny house|cabin build", [], 1),
    ('welding & metalwork', None, r"weld|welding|welder|blacksmith|blacksmithing|metalwork|forging|machinist|machining|knife making|bladesmith", [], 1),
    ('cars', None, r"cars?|automotive|engine|detailing|mechanic|trucks?|supercar|jdm|drift|drifting|turbo|horsepower|dyno|car review|test drive|ev|tesla|"
        r"porsche|bmw|mustang|corvette|project car|car build|wrench", ['Vehicle', 'Motorsport'], 1),
    ('motorcycles', 'cars', r"motorcycles?|motorbike|motovlog|moto vlog|harley|ducati|dirt bike|sportbike|adventure bike", [], 1),
    ('restoration & repair', None, r"restoration|restore|restoring|repair|repairing|rusty|broken|fixing|refurbish", [], 0.8),
    ('cleaning & organizing', None, r"cleaning|clean with me|pressure washing|power washing|organiz(?:e|ing|ation)|declutter|decluttering|deep clean|carpet cleaning", [], 1),
    ('interior design', None, r"interior design|home decor|decor|room makeover|apartment makeover|decorating|home tour|styling tips for home", [], 1),
    ('real estate', None, r"real estate|realtor|propert(?:y|ies)|house flipping|flip(?:ping)? houses|rental propert|landlord|airbnb host|home buying|mortgage", [], 1),
    ('travel', None, r"travel|travelling|traveling|trip|travel vlog|visiting|backpacking|abroad|tourist|itinerary|expat|hotel|first time in",
        ['Tourism'], 1),
    ('van life & RV', 'travel', r"van ?life|campervan|camper van|rv life|full.?time rv|overland|overlanding|skoolie|living in a van|truck camper", [], 1),
    ('hiking & camping', None, r"hiking|hike|camping|camp|thru.?hike|trail|bushcraft|wild camping|survival skills|backcountry|tent|outdoors|wilderness|mountaineering|climbing", [], 1),
    ('fishing', None, r"fishing|bass fishing|fly fishing|angler|catch and cook|kayak fishing|carp|trout|ice fishing", [], 1),
    ('hunting', None, r"hunting|hunt|deer|elk|bow hunting|duck hunting|hunter", ['Hunting'], 1),
    ('boats & sailing', None, r"sailing|sailboat|boat|yacht|liveaboard|catamaran", [], 1),
    ('nature & wildlife', None, r"wildlife|animals?|nature documentary|birds?|bird ?watching|birding|insects?|ocean life|safari|reptiles?|snakes?", [], 0.9),
    # ---- body & mind ----
    ('fitness', None, r"workouts?|fitness|gym|bodybuilding|strength training|weight loss|lose weight|calisthenics|home workout|crossfit|powerlifting|"
        r"hypertrophy|muscle|abs|fat loss|personal trainer|squat|deadlift|bench press|hiit|cardio", ['Physical fitness'], 1),
    ('yoga & pilates', 'fitness', r"yoga|pilates|stretching|stretch routine|mobility|flexibility", [], 1),
    ('running', 'fitness', r"running|marathon|runner|ultramarathon|ultra marathon|half marathon|triathlon|5k|10k|trail running", [], 1),
    ('nutrition', None, r"nutrition|nutritionist|dietitian|diet|keto|vegan|healthy eating|protein|fasting|carnivore|calories|gut health|supplements?|plant.?based|what i eat in a day", [], 1),
    ('health & medicine', None, r"doctor|nurse|medical|medicine|physical therapy|physio|physiotherapist|chiropractor|dentist|pain relief|injury|posture|"
        r"back pain|knee pain|surgery|symptoms|disease|cancer|diabetes|heart health|longevity", ['Health', 'Medicine'], 1),
    ('mental health', None, r"mental health|anxiety|therapy|therapist|depression|adhd|autism|trauma|meditation|mindfulness|narcissis|burnout|healing|counsell?or", [], 1),
    ('beauty & makeup', None, r"makeup|skincare|skin care|beauty|hair ?style|haircut|nails|nail art|hairstylist|barber|lashes|grwm|get ready with me", ['Physical attractiveness'], 1),
    ('fashion', None, r"fashion|outfits?|thrift|thrifting|haul|streetwear|sneakers?|lookbook|capsule wardrobe|what i wore|menswear", ['Fashion'], 1),
    # ---- money & work ----
    ('personal finance', None, r"personal finance|budget|budgeting|debt|save money|saving money|financial independence|fire movement|retire early|retirement|"
        r"credit score|credit cards?|paycheck|net worth|frugal|money tips|financial", [], 1),
    ('investing', 'personal finance', r"investing|investor|stocks?|stock market|dividends?|crypto|bitcoin|ethereum|trading|trader|etfs?|options trading|"
        r"forex|day trading|portfolio|s&p 500|index funds?", [], 1),
    ('business', None, r"business|entrepreneur|entrepreneurship|startup|small business|ecommerce|e-commerce|amazon fba|side hustle|marketing|agency|sales|"
        r"shopify|founder|ceo|make money online|passive income|dropshipping|freelanc", ['Business'], 1),
    ('self improvement', None, r"self improvement|self-improvement|productivity|habits?|motivation|motivational|discipline|mindset|morning routine|stoic|stoicism|"
        r"confidence|success|goals?|dopamine|life advice|how to be|become the best", [], 0.9),
    # ---- learning & stories ----
    ('history', None, r"history|historical|ancient|medieval|ww ?[12i]+|world war|empires?|roman|rome|civil war|napoleon|vikings?|egypt|greece|ottoman|"
        r"dynasty|kingdom|battle of|military history|cold war|byzantine|samurai|mongols?|aztecs?|knights?|crusades?|century", ['Military', 'History'], 1),
    ('true crime & mystery', None, r"true crime|murders?|crimes?|unsolved|myster(?:y|ies)|disappearance|serial killers?|cold case|missing|detective|"
        r"investigation|killer|kidnapp|heist|scam|conspiracy|creepy|paranormal|haunted|ghost", [], 1),
    ('mythology & folklore', None, r"mythology|myths?|folklore|legends?|gods|norse|greek myth|egyptian gods|cryptids?|creatures", [], 1),
    ('science', None, r"science|physics|chemistry|biology|experiments?|scientists?|quantum|evolution|dna|molecules?|science explained|math|mathematics", [], 1),
    ('space', 'science', r"space|nasa|astronomy|planets?|universe|black holes?|telescope|spacex|rockets?|galax(?:y|ies)|mars|moon landing|cosmos|astrophotography", [], 1),
    ('tech', None, r"tech|technology|iphone|android|smartphones?|laptops?|pc build|gaming pc|gadgets?|unboxing|apple|samsung|pixel|macbook|ipad|setup tour|"
        r"desk setup|ai tools|chatgpt|artificial intelligence|gpu|cpu|nvidia|smart home|headphones|keyboard", ['Technology'], 1),
    ('coding', 'tech', r"coding|programming|programmer|python|javascript|developer|software|web development|web dev|react|coding tutorial|data science|"
        r"machine learning|linux|devops|leetcode|game dev|gamedev|unity|unreal engine|godot", [], 1),
    ('psychology & philosophy', None, r"psychology|philosophy|philosopher|human behavior|dark psychology|nietzsche|existential|consciousness|the mind|"
        r"cognitive|socrates|plato|carl jung|jung", [], 1),
    ('geography & maps', None, r"geography|maps?|countries|borders|flags|why .* exists|population|cities of", [], 0.9),
    ('engineering', None, r"engineering|engineer|how it'?s made|machines?|bridges?|megaprojects?|aviation|planes?|airplanes?|aircraft|trains?|railway|ships?|"
        r"submarines?|tanks?|how .* works|inventions?|factory|nuclear|military tech|disasters?", [], 0.9),
    ('language learning', None, r"learn (?:spanish|english|french|japanese|korean|german|italian|chinese|mandarin|portuguese|arabic|russian)|language learning|"
        r"polyglot|fluent|fluency|grammar|vocabulary|esl|ielts|toefl|pronunciation|phrases|speak (?:english|spanish)", [], 1),
    ('books & writing', None, r"books?|reading|booktube|novels?|author|writing|writer|book review|reading vlog|fantasy books|tbr|publishing|screenwriting|poetry", [], 1),
    ('education', None, r"explained|learn|lessons?|tutorial|course|study|studying|teacher|teaching|exam|students?|homework|school|college|university|tips for beginners", [], 0.6),
    ('politics & news', None, r"politics|political|news|election|government|geopolitics|president|congress|parliament|democrats?|republicans?|trump|biden|policy|economy",
        ['Politics'], 1),
    ('religion & faith', None, r"bible|jesus|christ|church|faith|christian|god|prayer|sermon|gospel|scripture|islam|muslim|quran|catholic|pastor|worship|spiritual",
        ['Religion', 'Christianity', 'Islam'], 1),
    ('law', None, r"lawyer|legal|attorney|court|lawsuit|judge|law school|the law", [], 1),
    ('parenting & family', None, r"parenting|parents?|mom|mum|dad|baby|babies|toddlers?|kids|family vlog|pregnan(?:cy|t)|homeschool|motherhood|fatherhood|newborn|child", [], 0.9),
    ('pets & animals', None, r"dogs?|puppy|puppies|cats?|kittens?|pets?|aquarium|fish tank|parrot|hamster|rabbit|reptile|vet|veterinarian", ['Pet'], 1),
    ('dog training', 'pets & animals', r"dog training|dog trainer|obedience|reactive dog|puppy training|leash|recall training|service dog|k9", [], 1),
    ('horses', 'pets & animals', r"horses?|equestrian|horse riding|dressage|show jumping|barrel racing|farrier", ['Horse'], 1),
    ('photography & filmmaking', None, r"photography|photographer|cameras?|lens|lenses|filmmaking|filmmaker|cinematic|cinematography|video editing|editing|premiere pro|"
        r"davinci|after effects|sony a7|canon|nikon|drone|youtube tips|grow on youtube|thumbnail", [], 1),
    ('art & drawing', None, r"drawing|draw|painting|paint|art|artist|sketch|sketching|sketchbook|watercolou?r|illustration|procreate|digital art|animation|"
        r"animator|oil painting|acrylic|portrait|comic|character design", [], 1),
    ('crafts', None, r"sewing|knitting|knit|crochet|pottery|ceramics|crafts?|crafting|embroidery|quilting|quilt|resin|jewelry making|cosplay|leather ?work|"
        r"candle making|soap making|scrapbook|miniatures?|lego|3d print(?:ing|er)?", [], 1),
    ('chess', None, r"chess|magnus|grandmaster|chess openings?|gotham", [], 1),
    ('magic & cardistry', None, r"magic tricks?|magician|cardistry|card tricks?|illusion|mentalism", [], 1),
    ('tattoos', None, r"tattoos?|tattoo artist|tattooing|ink", [], 1),
    ('film & TV', None, r"movies?|films?|tv shows?|trailer|netflix|marvel|star wars|cinema|film analysis|ending explained|box office|disney|hbo|series review|"
        r"oscars?|director|horror movies?|sitcom", ['Film', 'Television program', 'Action film', 'Horror film', 'Comedy film', 'Drama film', 'Thriller film'], 1),
    ('anime & manga', 'film & TV', r"anime|manga|one piece|naruto|dragon ball|jujutsu|demon slayer|attack on titan|chainsaw man|bleach", [], 1),
    ('commentary', None, r"commentary|drama|react|reacting|reaction|exposed|cancell?ed|internet|youtubers?|rant|tiktok|influencers?|cringe|the problem with", [], 0.8),
    ('podcast & interviews', None, r"podcast|interview|episode|ep ?\d+|#\d+|conversation|talk show|with guest|q ?& ?a|full episode|sits down", [], 0.8),
    ('comedy', None, r"comedy|funny|sketch|sketches|skits?|pranks?|stand.?up|parody|memes?|comedian|try not to laugh|satire", ['Humour'], 1),
    ('challenges & experiments', None, r"challenge|i tried|24 hours|survived|\$\d+ vs|for 100 days|100 days|experiment|testing|last to leave|i spent", [], 0.8),
    ('reviews', None, r"reviews?|unboxing|vs\.?|comparison|worth it|buying guide|best .* under|tested|first impressions|honest review", [], 0.6),
    ('vlogs & lifestyle', None, r"vlog|vlogs|day in (?:the|my) life|my life|routine|week in my life|life update|a day with|weekly vlog|apartment|moving|aesthetic|"
        r"slow living|cozy|productive day|living alone|reset", ['Lifestyle (sociology)'], 0.8),
    ('documentary', None, r"documentary|docuseries|the story of|the rise and fall|what happened to|the truth about|how .* became|inside the", [], 0.7),
    ('video essays', None, r"video essay|essay|analysis|deep dive|why .* is|the genius of|the problem with|a love letter", [], 0.7),
    ('sports', None, r"sports?|football|soccer|basketball|nba|nfl|baseball|mlb|hockey|nhl|tennis|cricket|rugby|volleyball|f1|formula 1|premier league|athlete|highlights",
        ['Sport', 'Association football', 'American football', 'Basketball', 'Baseball', 'Ice hockey', 'Tennis', 'Cricket', 'Rugby football',
         'Volleyball', 'Professional wrestling', 'Wrestling'], 1),
    ('golf', 'sports', r"golf|golfer|golf swing|putting|pga|driver distance|golf course|golf lesson|short game", ['Golf'], 1),
    ('martial arts', 'sports', r"martial arts|karate|bjj|jiu.?jitsu|mma|boxing|boxer|muay thai|judo|ufc|kickboxing|self.?defen[cs]e|taekwondo|grappling",
        ['Boxing', 'Mixed martial arts'], 1),
    ('cycling', 'sports', r"cycling|cyclist|bikes?|mtb|mountain bik(?:e|ing)|gravel|road bike|bikepacking|ebike", [], 1),
    ('board sports', 'sports', r"skate|skateboard|skateboarding|surf|surfing|snowboard|snowboarding|ski|skiing|wakeboard", [], 1),
    ('ASMR', None, r"asmr|tingles|whisper|relaxing sounds", [], 1),
    ('kids & toys', None, r"nursery rhymes?|kids songs?|for kids|toys?|toy review|cartoon|cocomelon|learning for toddlers|preschool", [], 1),
    ('aviation', 'engineering', r"aviation|pilot|cockpit|airline|flight sim|flight simulator|boeing|airbus|cessna|private jet|air traffic", [], 1),
    ('guns & shooting', None, r"guns?|firearms?|rifles?|pistols?|handguns?|shooting range|ar.?15|ammo|glock|concealed carry|suppressor", [], 1),
]

CATS = {}
for _lab, _par, _kw, _tp, _w in _C:
    CATS[_lab] = {'parent': _par, 'rx': re.compile(r"(?<![\w'])(?:" + _kw + r")s?(?![\w])", re.I), 'topics': set(_tp), 'w': _w}
LABELS = sorted(CATS)
_TOPIC_TO = {}
for _lab, c in CATS.items():
    for t in c['topics']: _TOPIC_TO.setdefault(t.lower(), []).append(_lab)
_KIDS = {}
for _lab, c in CATS.items():
    if c['parent']: _KIDS.setdefault(c['parent'], []).append(_lab)
GENERIC_TOPICS = {'lifestyle (sociology)', 'entertainment', 'knowledge', 'society', 'hobby'}


def _norm_topic(u):
    return str(u).rsplit('/', 1)[-1].replace('_', ' ').replace('%27', "'").strip()


def _hits(rx, s):
    return len(rx.findall(s)) if s else 0


_PRIOR = {}
def prior_of(text):
    """the category a search label / query points to (only a small tie-breaker)"""
    t = (text or '').strip().lower()
    if not t: return None
    if t in _PRIOR: return _PRIOR[t]
    if t in CATS: _PRIOR[t] = t; return t
    best, bs = None, 0
    for lab, c in CATS.items():
        s = _hits(c['rx'], t) * c['w'] + (0.3 if c['parent'] else 0) * bool(_hits(c['rx'], t))   # "piano lessons" -> piano, not music
        if s > bs: best, bs = lab, s
    _PRIOR[t] = best
    return best


def _search_text(niche):
    """search niche name + a few of its searches (its words say what it was looking for)"""
    try:
        import sr_core
        qs = sr_core.ALL_NICHES.get(niche) or []
    except Exception:
        qs = []
    return ' '.join([niche or ''] + list(qs)[:6])


def classify(title='', about='', video_titles=None, topics=None, search_niche='', query=''):
    """-> (label, confidence 0-1, why). Never raises."""
    try:
        return _classify(title or '', about or '', [t for t in (video_titles or []) if t][:20], topics or [], search_niche or '', query or '')
    except Exception:
        return (search_niche or 'other'), 0.0, 'kept the search label'


def _classify(title, about, vts, topics, search_niche, query):
    about = about[:1200]
    n = len(vts); den = max(4, n)
    tops = [_norm_topic(t) for t in topics]
    tl = [t.lower() for t in tops]
    pri = prior_of(search_niche) if search_niche in CATS else prior_of(_search_text(search_niche)) if search_niche else None
    qpri = prior_of(query) if query and not query.startswith(('similar to', 'lookalike')) else None
    S, W = {}, {}
    for lab, c in CATS.items():
        rx = c['rx']
        tv = sum(1 for v in vts if rx.search(v))
        nm = 1 if rx.search(title) else 0
        ab = min(_hits(rx, about), 4)
        tp = 1 if any(t in c['topics'] or t.lower() in {x.lower() for x in c['topics']} for t in tops) else 0
        if tp and tl and all(t in GENERIC_TOPICS for t in tl if t in {x.lower() for x in c['topics']}): tp = 0.4   # Lifestyle (sociology) alone is a weak hint
        s = (6.0 * tv / den + 2.5 * nm + 0.6 * ab) * c['w'] + 3.0 * tp
        if s <= 0: continue
        if lab == pri: s += 1.2
        if lab == qpri: s += 0.6
        S[lab] = s; W[lab] = (tv, nm, ab, tp)
    if not S:   # nothing matched: YouTube's topic, never a search label their videos don't back up
        t = next((x for x in tops if x.lower() not in GENERIC_TOPICS), None)
        lab = (_TOPIC_TO.get(t.lower(), [None])[0] if t else None) or 'general'
        return lab, 0.1, "YouTube's topic" if lab != 'general' else 'not sure yet'
    # a sub-category's evidence also counts for its parent ("strategy games" titles are gaming titles)
    tot = dict(S)
    for p, kids in _KIDS.items():
        k = max((S.get(x, 0) for x in kids), default=0)
        if k: tot[p] = max(S.get(p, 0), 0) + 0.6 * k
    best = max(tot, key=tot.get)
    if best in _KIDS:   # prefer the specific one when its evidence is solid
        kid = max(_KIDS[best], key=lambda x: S.get(x, 0))
        if S.get(kid, 0) >= 2.4 and S.get(kid, 0) >= 0.5 * tot[best]: best = kid
    bs = tot.get(best, S.get(best, 0))
    second = max((v for k, v in tot.items() if k != best and k != CATS[best]['parent'] and CATS[k]['parent'] != best), default=0)
    if bs < 1.8:
        lab = pri if pri in S else best
        return lab, 0.25, 'weak signal'
    conf = max(0.3, min(0.98, (bs - second) / (bs + 0.5) + min(bs, 8) / 16))
    tv, nm, ab, tp = W.get(best, (0, 0, 0, 0))
    why = []
    if tv: why.append(f'{tv} of {n} video titles')
    if nm: why.append('channel name')
    if ab: why.append('About text')
    if tp: why.append("YouTube's topic")
    return best, round(conf, 2), ', '.join(why) or 'related videos'


def lead_label(l, topics=None):
    """classify a saved lead from what it already holds (no quota)"""
    sn = l.get('search_niche')
    if sn is None: sn = l.get('niche_old') or l.get('niche') or ''
    return classify(l.get('title') or '', l.get('about') or '', l.get('video_titles') or [], topics if topics is not None else (l.get('yt_topics') or []),
                    sn, l.get('query') or '')


# ---- Claude double-check (Haiku, about 40 channels per call): the final word on categories ----
def ai_prompt(leads):
    rows = []
    for i, l in enumerate(leads):
        vt = ' | '.join((t or '')[:70] for t in (l.get('video_titles') or [])[:8])
        ab = re.sub(r'\s+', ' ', l.get('about') or '')[:220]
        rows.append(f"{i}. NAME: {(l.get('title') or '')[:60]}\n   ABOUT: {ab}\n   VIDEOS: {vt}\n   YOUTUBE TOPICS: {', '.join(l.get('yt_topics') or []) or '-'}")
    return ("Give each YouTube channel below the category that best describes what its videos are actually about.\n"
            "Pick from this list when one fits: " + ', '.join(LABELS) + ".\n"
            "If none fits, write a short plain category of 1-3 lowercase words (e.g. 'self-publishing', 'car reviews'). Judge by the VIDEOS first, then NAME and ABOUT. "
            "Ignore sponsors and generic words.\nAnswer ONLY with JSON: {\"0\": \"category\", \"1\": \"category\", ...}\n\n" + '\n'.join(rows))

def ai_parse(txt, n):
    import json
    m = re.search(r'\{[\s\S]*\}', txt or '')
    if not m: return {}
    try: d = json.loads(m.group(0))
    except Exception: return {}
    out = {}
    for k, v in d.items():
        try: i = int(k)
        except Exception: continue
        v = re.sub(r'[^\w &\-\']', '', str(v or '')).strip()[:40]
        if 0 <= i < n and v:
            hit = next((x for x in LABELS if x.lower() == v.lower()), None)
            out[i] = hit or v.lower()
    return out
