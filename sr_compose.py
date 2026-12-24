"""SwipeReach phase 2: AI email (Claude Pro via claude CLI -> Ollama -> template),
master-doc rule checker, selfie monitor composite, Gmail drafts, 1-2-2 follow-ups."""
import os, time, re, json, unicodedata, shutil, subprocess, urllib.request, urllib.error, base64, io
from datetime import datetime, timedelta, timezone
import sr_core as C
HERE = os.path.dirname(os.path.abspath(__file__))
MASTER = os.path.join(HERE, 'master_prompt.txt')
CLAUDE_MODEL = 'claude-sonnet-5-6'          # Sonnet, not Opus: lighter on your Pro limits
OLD_MODEL = 'claude-sonnet-5-5'   # used if this account or an older Claude install doesn't have the new one
_NOMODEL = r'(?i)issue with the selected model|model[^.\n]{0,60}(not found|not exist|not available|no access|not have access|invalid|unknown)|(invalid|unknown|unrecognized) model|not_found_error[^\n]{0,80}model'
NOFLAGS = 0x08000000 if os.name == 'nt' else 0  # no console window popping up on Windows

PKGS = {'google_auth_oauthlib': 'google-auth-oauthlib', 'googleapiclient': 'google-api-python-client', 'google.oauth2': 'google-auth', 'PIL': 'Pillow', 'youtube_transcript_api': 'youtube-transcript-api'}
def ensure(*mods):
    """installs missing libraries into the SAME Python the app runs on (fixes 'No module named ...')"""
    import importlib, sys
    miss = []
    for m in mods:
        try: importlib.import_module(m)
        except ImportError: miss.append(PKGS.get(m, m))
    if not miss: return
    if getattr(sys, 'frozen', False): raise RuntimeError('Missing in this build: ' + ', '.join(miss))   # the .exe has no pip
    exe = sys.executable
    if exe.lower().endswith('pythonw.exe'): exe = exe[:-11] + 'python.exe'
    p = subprocess.run([exe, '-m', 'pip', 'install', '--disable-pip-version-check', '-q'] + miss, capture_output=True, text=True, timeout=300, creationflags=NOFLAGS)
    importlib.invalidate_caches()
    for m in mods:
        try: importlib.import_module(m)
        except ImportError: raise RuntimeError(f'Could not install {PKGS.get(m, m)}: ' + (p.stderr or p.stdout or '').strip()[-200:])

def _py():
    import sys
    exe = sys.executable
    return exe[:-11] + 'python.exe' if exe.lower().endswith('pythonw.exe') else exe

GOOGLE_PKGS = ['google-auth', 'google-auth-oauthlib', 'google-api-python-client', 'google-auth-httplib2']
def google_ok():
    """checks the Google libraries in a fresh Python (the app's own process may have old versions loaded)"""
    import sys
    if getattr(sys, 'frozen', False): return True, ''   # bundled in the .exe
    p = subprocess.run([_py(), '-c', 'import googleapiclient.discovery, google_auth_oauthlib.flow, google.oauth2.credentials, google.auth.transport.requests'],
                       capture_output=True, text=True, timeout=60, creationflags=NOFLAGS)
    return p.returncode == 0, (p.stderr or '').strip()[-300:]

def fix_google():
    """upgrade the whole Google set together so versions match (fixes 'has no attribute CredentialsWithRegionalAccessBoundary')"""
    p = subprocess.run([_py(), '-m', 'pip', 'install', '-U', '--disable-pip-version-check', '-q'] + GOOGLE_PKGS, capture_output=True, text=True, timeout=600, creationflags=NOFLAGS)
    ok, err = google_ok()
    return ok, (err or (p.stderr or '')[-300:])

DOCS = os.path.join(C.DATA, 'docs')   # your editable copies (Setup > Your master docs); bundled ones are the fallback
DEFAULT_NOTES = ("CURRENT CLIENT: Ritch's only current client is a long-term strategy gaming channel. Keep the proof line VAGUE about the niche/format: "
                 "say 'I edit long-form videos for a creator right now' (never 'educational', 'documentary', 'gaming' etc. as current client work, never 'a couple/few creators'). "
                 "Optional once: 'their videos regularly reach 50k+ views' (the channel's audience, never a result Ritch caused). Never name the client or link their videos.")
def _doc(name, bundled=None):
    for p in (os.path.join(DOCS, name), bundled or os.path.join(HERE, name)):
        try:
            with open(p, encoding='utf-8') as f: return f.read()
        except Exception: pass
    return ''
NOTE_ADDS = [('RATE:', "RATE: Ritch charges per video and discusses the price with each person. Never put a number in a first message, cold email or job reply. If a post asks for a rate, say it's per video and he's happy to talk it through based on the footage and style."),
             ('SIGNATURE:', "SIGNATURE: Ritch's Gmail signature is added in Gmail, never write a sign-off or signature in the body."),
             ('AVOID TOPICS:', "AVOID TOPICS: Ritch doesn't edit politics, religion, drama/tea, gore or sexual content. If a job post is mainly about these, verdict SKIP.")]
def notes():
    p = os.path.join(DOCS, 'my_notes.txt')
    if not os.path.exists(p):
        try: os.makedirs(DOCS, exist_ok=True); C.write_text(p, DEFAULT_NOTES)
        except Exception: return DEFAULT_NOTES
    t = _doc('my_notes.txt'); add = [line for key, line in NOTE_ADDS if key not in t]
    if add:   # new standing rules from Ritch, added once (he can edit them in Setup)
        t = t.rstrip() + '\n\n' + '\n\n'.join(add)
        try: C.write_text(p, t)   # your own notes: never leave them half-written
        except Exception: pass
    return t
def _rules():
    """sections 7-10 of your Ritch master doc (outreach, awareness, first message, follow-ups), read fresh each time so edits apply"""
    d = _doc('ritch_master_doc.txt')
    m = re.search(r'(?ms)^7\. Outreach principles.*?(?=^11\. )', d)
    return m.group(0) if m else _doc('outreach_rules.txt')
# only the parts of your master prompt a task needs (sending all of it every time burns ~3x the tokens for the same email)
COLD_SECTIONS = ('ROLE', 'TASK B', 'LENGTH BY PLATFORM', 'PROOF OVER PROMISE', 'READ THE PERSON', 'DEFAULT EMAIL FLOW', 'ALWAYS TRUE', 'GREETINGS',
                 "DON'T RESTATE", 'PSYCHOLOGICAL FRAMING', 'VOICE RULES', "RITCH'S CLIENT PROOF")
def _sections(text, keep):
    parts = re.split(r'(?m)^(?=[A-Z][A-Z0-9 \'\u2019\u2014\-/()&:,.]{3,}$)', text)
    out = [x for x in parts if x.strip() and x.lstrip().upper().startswith(keep)]
    return '\n'.join(out) if len(out) >= 4 else text   # headings changed? fall back to everything
def _master(keep=None):
    t = _doc('master_prompt.txt', MASTER)
    if keep: t = _sections(t, keep)
    return t + "\n\n===== RITCH'S CURRENT NOTES (highest priority, override everything above) =====\n" + notes()

# ---------------- transcript (same captions YouTube's CC button shows) ----------------
def transcript(video_id, max_chars=3000):
    """first few minutes + a bit of the middle of the video, '' if it has none; through the shared caption reader: no second request for a video already read, and none at all while YouTube is blocking (None)"""
    import sr_research as RS
    if not video_id: return ''
    segs = RS.segments(video_id)
    if not segs: return None if RS.blocked_for() else ''
    clean = lambda part: re.sub(r'\s+', ' ', re.sub(r'\[[^\]]{0,30}\]|>>', ' ', ' '.join(x[1] for x in part))).strip()
    end = segs[-1][0] or 1; opening = clean([x for x in segs if x[0] <= 240]); middle = clean([x for x in segs if end * 0.45 <= x[0] <= end * 0.45 + 90])
    return '[opening] ' + opening[:int(max_chars * 0.7)] + (' [middle of the video] ' + middle[:int(max_chars * 0.3)] if middle else '')

def lead_transcript(lead):
    lv = lead.get('latest_video') or {}
    if lead.get('transcript_vid') == lv.get('video_id') and lead.get('transcript') is not None: return lead['transcript']
    t = transcript(lv.get('video_id'))
    if t is None: return ''   # YouTube is blocking: ask again later, don't remember 'no captions'
    lead['transcript'] = t; lead['transcript_vid'] = lv.get('video_id'); return t

# ---------------- prompt ----------------
STYLES = {
 'ask': ("ASK-FIRST cold email (the default for cold, ~45 words, hard max 60). Structure: Hey [Name], / I like [one specific thing they do], especially in your recent video about [topic or moment]. "
         "/ one short clause that the pic below is their video up on my screen / Would you mind if I sent over a 20-second edit of one of your videos? Just reply \"sure\". "
         "No links, no proof line, no portfolio. Subject: 'quick question about [video title]' style, lowercase, under 45 chars."),
 'proof': ("PROOF cold email (~55 words, hard max 70). Structure: Hey [Name], / one specific observation about a recent video (a real moment) / "
           "one-line proof mirroring their format ('I edit long-form [format] videos for a couple of creators, so figured I'd reach out') + mention the pic of their video on my screen in a few words / "
           "Here's one that's close to your style: [closest sample link from the link pool, else portfolio] / If you're not looking for help right now, all good. Just reply with a 👍 if you'd be open to chatting. "
           "Subject: lowercase, specific to them, under 45 chars ('quick one about [video title]', 'your [series] series')."),
}
# best of both: Flick's visual hook + specific compliment + one-word reply, run through Malice's rules
# (match how aware they are, relevance before ask, easy out, no copy-paste wording, proof only if you have it)
STYLES['best'] = (
 "BEST-OF-BOTH: you write ONLY the opening lines. The app adds the greeting, the picture and Ritch's fixed closing himself.\n"
 "\"body\" = 1-2 short sentences, max 35 words, that open the email right after 'Hey [name],'. Sound like a real person who just watched their "
 "latest video and genuinely liked something in it: warm, casual, a little personality, like a quick message to a creator you follow. "
 "Start naturally ('Just watched your ___ video,' / 'Loved your ___ video,' / 'Your ___ video was so good,') then name ONE real, specific moment or habit "
 "from it (paraphrase the transcript, never invent) and say why it's great in plain words. Use 'I love how' / 'such a good' energy, not analysis: "
 "never describe their video like a review or explain its structure ('leaves room for', 'is easy to follow because'). "
 "If SITUATION says they're hiring, open with that instead: 'Saw you're looking for an editor for the channel,' plus the specific compliment.\n"
 "Do NOT mention editing, yourself, the picture, or ask anything: the closing does that. No 'especially this part'. No em-dashes.\n"
 "SUBJECTS: 3 different ones under 40 chars, lowercase, no emojis, no '!': plain and specific ('your cute house video'), curiosity "
 "('quick idea for your channel'), or a question ('still editing these yourself?'). Never 'Opportunity', 'Collaboration', 'Video editing services'. "
 "Best one in \"subject\", all 3 in \"subjects\".")
# deep research: same shape as best-of-both (your greeting, picture and closing go around it), but the opener comes from
# the research brief (9 videos read) and names one exact moment with its time
STYLES['deep'] = (
 "DEEP RESEARCH: you write ONLY the opener. The app adds 'Hey [name],', the picture and Ritch's fixed closing (which is where he says he edits).\n"
 "Write it the way Editor Josh teaches: PRAISE, then INSIGHT, then CURIOSITY, warm and human, like a real fan who's been watching for a while. "
 "Never abrupt, never clipped, never a diagnosis.\n"
 "\"body\" = 3-4 flowing sentences, 40-60 words (the whole email must stay under 120):\n"
 "1) PRAISE (1-2 sentences): a genuine, specific reaction as a viewer to their latest video, with real enthusiasm. Name one concrete thing "
 "(a moment, a habit, how they explain or react) and how it felt to watch: 'Just watched your ___ video and ___ was so good', "
 "'the way you ___ is insanely immersive', 'your reactions really draw people in'. Paraphrase the transcript or brief, never invent.\n"
 "2) INSIGHT (1 sentence): something you can only notice by following the channel, said with admiration: what their best videos have in common, "
 "how the newer ones have grown since the early days, or what viewers keep saying (journey / change_over_time / viewers_say). "
 "e.g. 'It's cool seeing how much tighter your videos have gotten since the early ___ ones.'\n"
 "3) CURIOSITY (1 sentence): one soft idea for what they could gain, from curiosity_line / leverage_point, as a possibility not a flaw: "
 "'I could see ___ pulling even more people in', 'I think there's a chance ___ could make those moments hit even harder'.\n"
 "Somewhere in the opener, add ONE casual, human hint that you've watched more than one video, worded freshly each time "
 "(e.g. 'ended up going down a rabbit hole on your channel', 'went back to some of your older stuff too', 'crazy seeing how far it's come since the early videos'). "
 "Never list or count what you watched ('3 popular, 3 oldest', '9 videos'), never say 'I checked' or 'I researched'. Don't say you're an editor, don't mention the picture, no questions. "
 "No em-dashes, no client names. TIMES_RULE\n"
 "If SITUATION says they're hiring, start with 'Saw you're looking for an editor for the channel,' then the praise.\n"
 "SUBJECTS: 'your [specific video topic] video' style: lowercase, under 40 chars, no numbers, no question mark, no emojis, no '!'. "
 "Best one in \"subject\", 3 different ones in \"subjects\".\n"
 "SOURCES: also return \"sources\": one entry per claim in your opener, [{\"claim\": \"the words you used\", \"video\": \"exact title it came from, or 'viewer comments' / 'channel history'\"}], so Ritch can check every line before a reply or a call.")
# insight only: Editor Josh's outreach lesson word for word: personal reference, praise, ONE insight, a curious invite.
# No pitch, no offer of an edit (that's for warm leads), no 'I'm an editor', no price. Built from the deep research brief.
STYLES['insight'] = (
 "INSIGHT ONLY (Editor Josh's outreach formula). The app adds 'Hey [name],' and puts the picture of their video between your two parts.\n"
 "\"body\" = the opener, 2-3 warm sentences, 30-50 words: 1) PERSONAL REFERENCE + PRAISE: a real, specific reaction to their latest video as a viewer "
 "('Just finished your ___ video,' / 'Your ___ video was so good,') naming one concrete strength from the brief. 2) INSIGHT: the ONE pattern from the brief's "
 "leverage_point / weak_spots, said gently and specifically as something you noticed, never as a flaw list ('the only spot where it slows down is ___', "
 "'the loop you set up early doesn't fully pay off before the next scene'). Paraphrase the brief, never invent.\n"
 "\"invite\" = ONE short curious invitation, max 20 words, that hints you have an idea without explaining it, ending in a question: "
 "'I have an idea that keeps that tension building without forcing the pace. Want me to show you?' / 'I know a clean way to keep the focus on the takeaway. Want to see it?'\n"
 "NEVER pitch editing, never offer an edit or a sample, never say you're an editor, never mention price, links, your clients or your availability. No em-dashes. TIMES_RULE\n"
 "SUBJECTS: curiosity + specificity about THEM, never about you, lowercase, under 45 chars, no emojis, no '!': 'noticed something in your last upload', "
 "'saw something subtle in your [topic] video', 'something in your intro pacing'. Best one in \"subject\", 3 different ones in \"subjects\".\n"
 "SOURCES: also return \"sources\": [{\"claim\": \"\", \"video\": \"exact title, or 'viewer comments' / 'channel history'\"}] for every claim.")
INVITES = ["I have an idea that could make that part hit even harder. Want me to show you?", "I know a simple way to keep that energy going the whole way through. Want to see it?",
           "I have a small idea for that spot that could keep more people watching. Want me to show you what I mean?"]
def insight_body(lead, opener, invite):
    n = called(lead.get('first_name'))
    opener = re.sub(r'(?is)^\s*(hey|hi|hello)\b[^,\n]*,\s*', '', opener or '').strip()
    opener = re.sub(r'(?i)\s*\[IMAGE\]\s*', ' ', opener).strip()
    invite = (invite or '').strip() or _pick(lead, INVITES, 'inv')
    return f"Hey{' ' + n if n else ''},\n\n{opener}\n\n[IMAGE]\n\n{invite}"
# Editor Josh's 7-minute method: 9 videos in 3 groups, ONE checkable difference between them, a short email built on it,
# your selfie, and a tiny ask. No pitch, no trial edit, no price. The same prompt can be pasted into free Claude (paste_prompt).
SEVEN_ASK = "Want me to send the 3 spots I'd tighten?"
def seven_ask(): return (_doc('seven_ask.txt') or '').strip() or SEVEN_ASK
SEVEN_RULES = (
 "EMAIL RULES (Editor Josh's 7-minute method):\n"
 "- Build the whole email on ONE specific observation: the clearest difference between their most popular, newest and oldest videos "
 "(the measured differences and the research observation are the best source). Say it as something you noticed, kindly, never as a list of flaws.\n"
 "- Shape: 'Hey [first name],' / 1-3 short sentences, max 55 words: a real reference to their latest video, then the observation / the picture of their video on my screen / the ask, word for word: ASK_LINE\n"
 "- Whole email under 80 words. Sound like a person who watched their stuff, not a report. Never count or list what you watched ('3 popular, 3 oldest', '9 videos'), never 'I researched/analysed'.\n"
 "- No offer of a trial or sample edit, no price, no links, no 'I'm an editor', no client names, no promises of views, no em-dashes, no sign-off.\n"
 "- Only use facts in the data. Never invent a moment, a number or a time.\n"
 "- SUBJECT: lowercase, under 40 chars, specific to them, no '!' or emojis (e.g. 'your intros vs your hits', 'noticed something in your [topic] videos').\n")
def _seven_data(lead, full=False):
    R = lead.get('research') or {}; b = R.get('brief') or {}; cm = R.get('comments') or {}
    d = {'channel': lead.get('title'), 'niche': lead.get('niche'), 'subs': lead.get('subs'), 'first_name_set_by_ritch': lead.get('first_name') or '',
         'latest_video': (lead.get('latest_video') or {}).get('title'), 'about': (lead.get('about') or '')[:600]}
    d['videos (group, title, views, length, uploaded, seconds until the topic starts, words a minute)'] = [
        f"{v.get('group')}: \"{v.get('title')}\" | {v.get('views') or 0:,} views | {_mmss(v.get('dur'))} | {v.get('published')} | topic at {_mmss(v.get('hook')) if v.get('hook') is not None else '?'} | {v.get('wpm') or '?'} wpm"
        + (f" | note: {v.get('note')}" if v.get('note') else '') for v in (R.get('videos') or [])]
    cp = R.get('compare') or {}
    if cp: d['groups measured'] = cp.get('groups'); d['upload gap (days) now vs early'] = cp.get('upload_gap_days'); d['measured differences (strongest first)'] = [x.get('text') for x in cp.get('differences') or []]
    ai = R.get('engine') != 'no-ai'
    for k in (('summary', 'observation', 'spots', 'strengths', 'money', 'journey', 'change_over_time', 'viewers_say', 'personality', 'has_editor') if ai else ('money', 'observation', 'spots')):
        v = b.get(k)
        if isinstance(v, dict): v = {a: c for a, c in v.items() if a not in ('video_id', 'seconds', 'from')}
        if isinstance(v, list): v = [{a: c for a, c in x.items() if a not in ('video_id', 'seconds')} if isinstance(x, dict) else x for x in v]
        if v and not (isinstance(v, str) and v.lower().startswith('unclear')): d[k if ai else 'measured ' + k] = v
    vc = [c.get('text') for c in (cm.get('asks') or []) + (cm.get('editing_praise') or []) + (cm.get('complaints') or [])][:6]
    if vc: d['viewer comments on the latest video'] = vc
    if full:   # free Claude does the reading itself: give it the timed caption excerpts too
        d['caption excerpts ([m:ss] lines)'] = {f"{v.get('group')}: {v.get('title')}": (v.get('excerpt') or ('(no captions) ' + (v.get('desc') or '')[:300]))[:1600] for v in (R.get('videos') or [])}
    return d
def transcripts_text(lead):
    """all 9 transcripts as plain text (not JSON-escaped) for the free-Claude prompt: first 4 minutes word for word + 4 later minutes"""
    V = (lead.get('research') or {}).get('videos') or []
    out = [f"TRANSCRIPTS OF ALL {len(V)} VIDEOS (lines stamped [m:ss]; the first 4 minutes word for word, then about a minute at 25%, 45%, 65% and 85% of the video):"]
    for v in V:
        t = v.get('transcript') or v.get('excerpt') or ''
        head = f"=== {(v.get('group') or '').upper()}: \"{v.get('title')}\" | {v.get('views') or 0:,} views | {_mmss(v.get('dur'))} long | {v.get('published')}"
        out.append(head + "\n" + (t[:6500] if t else '(no captions on this video) ' + (v.get('desc') or '')[:300]))
    return '\n\n'.join(out)
def _mmss(sec):
    try: sec = int(sec); return f'{sec // 60}:{sec % 60:02d}'
    except Exception: return '?'
def seven_prompt(lead, extra=''):
    """what the app sends to Claude for a 7-minute email: Claude writes only the opener (the app adds the greeting, picture and ask)"""
    return ("You write cold outreach emails for Ritch, a long-form YouTube video editor. Voice: upbeat, warm and human, short sentences, natural contractions, like a creator who enjoys their stuff, never a report.\n" + SEVEN_RULES.replace('ASK_LINE', '"' + seven_ask() + '"') +
            "The app adds 'Hey [name],', the picture and the ask itself: \"body\" is ONLY the 1-3 sentences in between.\n" + NAME_RULES +
            (("Extra notes from Ritch: " + extra + "\n") if extra else '') +
            "DATA (real, from their channel):\n" + json.dumps(_seven_data(lead), ensure_ascii=False, indent=1) +
            "\nReply ONLY with JSON: {\"subject\": \"\", \"subjects\": [\"\", \"\", \"\"], \"body\": \"\", "
            "\"check\": {\"video\": \"exact title where Ritch can verify the observation\", \"time\": \"m:ss\", \"what\": \"what he'll see there\"}, "
            "\"sources\": [{\"claim\": \"\", \"video\": \"exact title, or 'channel numbers'\"}], \"first_name\": \"\", \"name_evidence\": \"\"}")
def paste_prompt(lead):
    """the whole 7-minute email as one prompt to paste into free Claude when your plan is used up or signed out"""
    n = called(lead.get('first_name'))
    return ("Write a short cold email for me. I'm Ritch, a long-form YouTube video editor. I gathered this research on a creator's channel: "
            "their 3 newest, 3 most popular and 3 oldest videos, with YouTube's numbers and timed captions.\n\n" + SEVEN_RULES.replace('ASK_LINE', '"' + seven_ask() + '"') +
            "- Write it as: 'Hey " + (n or '[first name, only if you are sure, else just Hey]') + ",' then the sentences, then the line [IMAGE] on its own (my selfie with their video goes there), then the ask.\n\n"
            "RESEARCH DATA:\n" + json.dumps(_seven_data(lead), ensure_ascii=False, indent=1) + "\n\n" + transcripts_text(lead) +
            "\n\nReply with exactly:\nSUBJECT: ...\nEMAIL:\n...\nCHECK IT: the video title + m:ss where I can verify the observation, and what I'll see there\n"
            "3 SPOTS I'D TIGHTEN: three lines 'video - m:ss - what', times only from the caption excerpts")
def seven_body(lead, opener):
    n = called(lead.get('first_name'))
    opener = re.sub(r'(?is)^\s*(hey|hi|hello)\b[^,\n]*,\s*', '', opener or '').strip()
    opener = re.sub(r'(?i)\s*\[IMAGE\]\s*', ' ', opener).strip()
    opener = re.sub(r'\s*' + re.escape(seven_ask()) + r'\s*$', '', opener).strip()
    return f"Hey{' ' + n if n else ''},\n\n{opener}\n\n[IMAGE]\n\n{seven_ask()}"
def seven_check(lead, d=None):
    """where Ritch verifies the email's claim in 60 seconds: {video, video_id, seconds, what, url} + the 3 spots"""
    R = lead.get('research') or {}; b = R.get('brief') or {}; V = R.get('videos') or []
    c = dict((d or {}).get('check') or {}) if isinstance((d or {}).get('check'), dict) else {}
    ob = b.get('observation') or {}
    if not c.get('video'): c = {'video': ob.get('video'), 'time': ob.get('time'), 'what': ob.get('check') or ob.get('text')}
    v = next((x for x in V if (x.get('title') or '').strip().lower() == str(c.get('video') or '').strip().lower()), None)
    out = {}
    if v:
        sec = 0
        try:
            p = [int(x) for x in str(c.get('time') or '').split(':')]; sec = p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]
        except Exception: sec = 0
        out = {'video': v['title'], 'video_id': v['id'], 'group': v.get('group'), 'seconds': sec, 'time': _mmss(sec), 'what': str(c.get('what') or '')[:200],
               'url': f"https://www.youtube.com/watch?v={v['id']}" + (f'&t={sec}s' if sec else '')}
    sp = [dict(x, url=f"https://www.youtube.com/watch?v={x['video_id']}" + (f"&t={x.get('seconds')}s" if x.get('seconds') else '')) for x in (b.get('spots') or []) if isinstance(x, dict) and x.get('video_id')]
    return {'claim': out, 'spots': sp[:3], 'observation': ob.get('text') or ''}
def seven_local(lead):
    """no AI: the email straight from the measured difference"""
    R = lead.get('research') or {}; ob = (R.get('brief') or {}).get('observation') or {}
    st = _topic(lead); vid = f'"{st}" video' if st else 'latest video'
    t = str(ob.get('text') or '').strip()
    if t:
        t = re.sub(r'^the hits\b', 'your biggest videos', t); t = re.sub(r'\bthe hits\b', 'your biggest ones', t)
        t = re.sub(r'\bthe newest uploads\b', 'the newer ones', t); t = re.sub(r'^the newest uploads?\b', 'your newest upload', t)
        op = _pick(lead, [f"Just watched your {vid} and went back through some of your older ones too.", f"Caught your {vid} and ended up going through your channel after."], 's7') + f" Noticed {t}."
    else: op = f"Just watched your {vid} and went back through some of your older ones too, really enjoyed them."
    return {'subject': (f'your {st.lower()} video' if st and not re.search(r'\d|\?', st) and len(st) < 30 else 'noticed something in your videos'), 'body': seven_body(lead, op),
            'sources': [{'claim': t, 'video': ob.get('video') or 'channel numbers'}] if t else [], 'from_research': bool(R.get('brief'))}
# ---------- the locked cold email ("winner", Ritch 12 Dec): outreach/best-cold-email.md "FINAL TEMPLATE, LOCKED" ----------
# Filled from the research's winner fields (sr_research.winner): no AI call here, so it's instant and works with Claude out.
# A/B: variant B = the same email + a portfolio PS (only when you have a sample link in Setup). No sign-off: your Gmail signature closes it.
WINNER_ASK = 'Want to see what I mean?'   # Josh style (Ritch 13 Dec): hint at the fix, no pitch; "another creator" moved to the reply after they say yes
WINNER_FIX = 'and I think one small change to the first 20 seconds could bring that pull back.'
_DIFF = {'hook': 'it takes longer to get going', 'pacing': 'it moves differently', 'personality': 'it opens differently', 'repetition': 'it circles back more',
         'payoff': 'it holds the payoff back longer'}
WINNER_PULL = 'I pulled it into my timeline and have an idea to bring that back:'
STRENGTH_PULL = 'I pulled your latest one into my timeline and have an idea to make the first 20 seconds even tighter:'
STRENGTH_ASK = 'I\'m editing for another creator right now but have space for one more. Want me to send it? Just reply "sure". If not, no worries.'
def views_words(x):
    """57.4 -> 'over 50x your usual views': a person rounds, a spreadsheet doesn't"""
    try: x = float(x or 0)
    except Exception: x = 0
    if x >= 10: return f'over {int(x // 10 * 10)}x your usual views'
    if x >= 3: return f'about {int(round(x))}x your usual views'
    if x >= 2: return 'way more views than usual'
    return ''
_IRR = {'be': 'is', 'are': 'is', "aren't": "isn't", 'have': 'has', 'do': 'does', 'go': 'goes', 'say': 'says'}
_ADV = {'always', 'never', 'often', 'just', 'also', 'still', 'really', 'actually', 'even', 'usually', 'almost', 'clearly', 'straight', 'instantly'}
_LYV = {'rely', 'apply', 'reply', 'supply', 'imply', 'multiply', 'fly', 'comply'}
# only these are conjugated after "and": 'mix humor and history' must not become 'histories'
_VERBS = set("""add admit animate answer ask back balance blend break bring build call capture carry catch celebrate change chat check choose close combine come compare connect cook cover crack create cut deliver demonstrate describe
dive do draw drive drop earn end engage entertain escalate explain explore express feel fill film find finish fix focus follow frame get give go grab guide have hit hold hook include introduce invite involve joke jump keep
kick land laugh launch lay lead lean leave let list look make mix move name narrate open paint pick play point pose prove pull push put raise react read reveal ride roll run say see sell send set share shift show sit solve speak spell
stack start state stay stick stop string sum switch defend pay tease stack hint hide offer promise rewind dig flip nail return present remind repeat respond spend spot skip strip suggest swap tackle unpack unfold visit watch welcome wonder deepen escalate recap recreate replace take talk teach tease tell test throw tie trace trim try turn use walk warn weave win work wrap write""".split())
_ADJ = {'clear', 'great', 'good', 'strong', 'calm', 'honest', 'nice', 'amazing', 'perfect', 'raw', 'tight', 'warm', 'beautiful', 'excellent', 'solid', 'natural', 'real', 'genuine', 'simple', 'fast', 'quick', 'quiet', 'fantastic', 'incredible', 'brilliant', 'smart', 'clever', 'dry', 'instant', 'immediate', 'crisp', 'sharp', 'smooth', 'steady', 'relatable', 'funny', 'bold', 'vivid', 'constant', 'specific',
        'high', 'low', 'deadpan', 'personal', 'short', 'punchy', 'dramatic', 'emotional', 'visual', 'playful', 'casual', 'friendly', 'confident', 'cinematic', 'detailed', 'practical', 'unique', 'consistent', 'tense', 'long', 'rich'}
_ADJ_RX = re.compile(r'-(?:driven|paced|based|focused|led|heavy|filled|packed|style|energy)$|(?:ful|ous)$')   # curiosity-driven, fast-paced, suspenseful
_MASS = {'storytelling', 'pacing', 'energy', 'editing', 'humor', 'humour', 'audio', 'music', 'advice', 'footage', 'momentum', 'tension', 'suspense', 'honesty', 'curiosity', 'detail', 'sound', 'narration', 'delivery', 'lighting', 'camerawork', 'emotion', 'personality', 'charm', 'proof'}
_PAST = {'had', 'made', 'was', 'were', 'did', 'got', 'kept', 'went', 'took', 'gave', 'felt', 'said', 'told', 'held', 'drew', 'threw', 'brought', 'caught', 'built', 'began', 'came', 'ran', 'won', 'left', 'showed', 'found', 'knew', 'led', 'met', 'stuck', 'can', 'could', 'will', 'would', 'should', 'may', 'might', 'must'}
def third_person(vp):
    """'jump straight to the next drill' -> 'jumps straight ...' (Ritch's tone: 'Your 5AM routine video jumps straight from one exercise to the next')"""
    def conj(w):
        lw = w.lower()
        if lw in _IRR: return _IRR[lw]
        if lw in _PAST or lw.endswith('ed') and lw not in ('need', 'feed', 'speed', 'proceed', 'succeed', 'exceed', 'embed', 'shed', 'bleed', 'seed', 'heed'): return w   # 'made me laugh'
        if lw in ('is', 'has', 'does') or (re.search(r'[^s]s$', lw) and lw != 'focus'): return w   # already 'shows'
        if re.search(r'(s|sh|ch|x|z|(?<!dem)(?<!vide)o)$', lw): return w + 'es'
        if re.search(r'[^aeiou]y$', lw): return w[:-1] + 'ies'
        return w + 's'
    def ing(w):
        if w.endswith('ie'): return w[:-2] + 'ying'
        if w.endswith('e') and not w.endswith(('ee', 'ye', 'oe')) and w != 'be': return w[:-1] + 'ing'
        return w + (w[-1] if re.fullmatch(r'[^aeiou]*[aeiou][^aeiouwxy]|begin|admit', w) else '') + 'ing'
    ws = str(vp or '').strip(' .!,;:').split()
    if not ws: return ''
    w0 = ws[0].lower()   # not a verb: "the way you explain things", "your calm voice", "great storytelling"
    adj = lambda w: w in _ADJ or bool(_ADJ_RX.search(w))
    if w0 == 'your' and any(w.lower() in _VERBS for w in ws[2:-1]): return 'works because ' + ' '.join([w0] + ws[1:])   # 'your honest reactions make it feel live'
    if w0 in ('the', 'your', 'how'): return 'works because of ' + ' '.join([w0] + ws[1:])
    if w0 in ('a', 'an'): return 'has ' + ' '.join([w0] + ws[1:])
    if adj(w0) and len(ws) == 1: return 'is ' + w0
    if w0 in _MASS and w0 not in ('detail', 'sound', 'proof'): return 'has ' + ' '.join([w0] + ws[1:])
    if adj(w0) and ws[1].lower() not in ('up', 'out', 'the', 'away', 'and'):
        k = 1
        while k < len(ws) - 1 and adj(ws[k].lower()): k += 1
        n0 = ws[k].lower().strip(',.'); return 'has ' + ('' if n0 in _MASS or n0.endswith('s') else 'an ' if w0[0] in 'aeiou' or w0 == 'honest' else 'a ') + ' '.join([w0] + ws[1:])
    if len(ws[0]) > 1 and ws[0][1:].islower(): ws[0] = ws[0][0].lower() + ws[0][1:]
    if ws[0] in ("don't", 'don\u2019t'): return "doesn't " + ' '.join(ws[1:])
    if ws[0] == 'do' and ws[1:2] == ['not']: return 'does ' + ' '.join(ws[1:])
    k = 0   # 'always start with ...' -> 'always starts with ...': the verb comes after the adverb
    while k < len(ws) - 1 and (ws[k] in _ADV or (ws[k].endswith('ly') and ws[k] not in _LYV)): k += 1
    if ws[k].endswith('ing') and ws[k] not in ('bring', 'sing', 'string', 'swing', 'ring', 'fling', 'cling'): return 'is great at ' + ' '.join(ws)
    if re.search(r'(?i)\b(each other|yourself|yourselves)\b', ' '.join(ws)) and k == 0 and ws[0].lower() in _VERBS | {'poke'} and not re.search(r' (?:and|then) ', ' '.join(ws)):   # a video can't "joke with each other": the people do
        return 'has you ' + ' '.join([ing(ws[0].lower())] + ws[1:])
    ws[k] = conj(ws[k])
    for i in range(k + 1, len(ws) - 1):
        if (ws[i] == 'and' and ws[i + 1] in _VERBS and (i + 2 < len(ws))) or (ws[i] == 'then' and (ws[i + 1] in _VERBS or ws[i + 1] in ('rewind', 'reset', 'zoom', 'slow', 'follow', 'land'))): ws[i + 1] = conj(ws[i + 1])
        elif ws[i].endswith(',') and ws[i + 1] in _VERBS and i + 2 < len(ws) and ws[i + 2] != 'and' and not ws[i + 1].endswith(',') and re.search(r' (?:and|then) ', ' ' + ' '.join(ws[i + 2:])): ws[i + 1] = conj(ws[i + 1])   # 'state the stakes, stack reasons and close on a twist'
    return ' '.join(ws)
_LOUD = set("""a i the this that these my our your you we me us not no never ever always only all every one two first last best worst most more less new old big huge tiny real true free full fast slow easy hard cheap rich poor broke
hour hours day days week weeks month year years night today now live home house car food game war life work world money truth secret crazy insane wild epic quit stop start dont don try tried made make buy sell build built need want love hate
how why what when where who and or but for from with without in on at to of up out down off over under again back alone wrong right finally exactly must can cant will wont did does is are was were be been good bad great super very so too just it its if""".split())
def say_topic(t, title=''):
    """'quitting kdp video' -> 'quitting KDP': no doubled 'video' / 'your', acronyms written the way their title writes them"""
    t = re.sub(r'(?i)^(your|the|a|an|their|my|our)\s+', '', re.sub(r'\s+', ' ', str(t or '')).strip()); t = re.sub(r'(?i)\s+videos?$', '', t)
    tw = re.findall(r"[A-Za-z0-9]+", str(title or '')); caps = [w for w in tw if len(w) > 1 and w.isupper() and re.search('[A-Z]', w)]
    t = re.sub(r'[A-Za-z]+', lambda x: _PROPER.get(x.group(0), x.group(0)), t)   # 'learning english' -> 'learning English'
    if len(caps) * 2 >= max(1, sum(1 for w in tw if len(w) > 1)): return t   # a shouted title says nothing about acronyms
    m = {w.lower(): w for w in caps if len(w) <= 5 and w.lower() not in _LOUD}   # "24 HOURS in the Woods": loud, not an acronym
    return re.sub(r"[A-Za-z0-9]+", lambda x: m.get(x.group(0).lower(), x.group(0)), t)
_PROPER = {w.lower(): w for w in ('English Spanish French German Italian Portuguese Japanese Chinese Korean Russian Arabic Hindi Dutch American British European Asian African Alaska America Japan China Korea India Europe Africa Australia Canada Mexico Brazil '
    'Philippines Thailand Vietnam Bali Paris London Tokyo Rome Italy Spain France Germany Greece Egypt Texas Florida California Christmas Halloween NVIDIA AMD YouTube TikTok Instagram Facebook Google Amazon iPhone iPad MacBook Photoshop Minecraft Roblox Fortnite Pokemon Netflix Disney ChatGPT').split()}
def called(n):
    """the name the way a person writes it: a name typed 'marcus' or shown as 'MARCUS' is 'Hey Marcus'. AJ, KSI and McKay stay"""
    n = re.sub(r'\s+', ' ', str(n or '')).strip()
    if n.islower(): return re.sub(r"(?<![\w'\u2019])[^\W\d_]\w*", lambda m: m.group(0) if m.group(0) == 'and' else m.group(0).capitalize(), n)
    return re.sub(r'[^\W\d_]{4,}', lambda m: m.group(0).capitalize(), n) if n.isupper() else n
def winner_para(W):
    """Josh style (Ritch 13 Dec): praise what their hit does, say the newest is different, hint at one small fix. No numbers, no titles over and over"""
    import sr_research as RS
    pt = say_topic(W.get('popular_topic'), W.get('popular_title'))
    if pt and re.match(r"(?i)(how(?! to\b)|why|what|when|where|who|i|i'm|we|is|are|can|do|does|did|if|should|would|could|was|were|will(?= (?:you|i|we|it|this|they|the)\b))\b", pt): pt, W = '', dict(W, popular_title=W.get('popular_title') or pt)   # a sentence, not a topic: "Your How I quit my job video"
    if pt and re.search(r"(?i)\b(my|your|our)\b", pt) and W.get('popular_title'): pt = ''   # "Your reacting to your worst swings video"
    hit = f'Your {pt} video' if pt else f'Your video "{body_title(W.get("popular_title"))}"'
    if W.get('mode') == 'strength':
        return f"{hit} {third_person(W.get('strength') or 'get to the point fast')}" + (", and your latest one does the same, so the foundation is already strong." if W.get('same') else ", so the foundation is already strong.") + \
            " I think one small change to the first 20 seconds of the latest one could make it even tighter."
    if W.get('mode') == 'single':
        return "Your newest one is solid, but it takes a while to get going, and I think one small change to the first 20 seconds could fix that."
    st = RS.clean_strength(re.sub(r"^(you|they|he|she)\s+", '', str(W.get('strength') or ''), flags=re.I)) or 'get into it'
    return f"{hit} {third_person(st)}. Your newest one is solid, but {_DIFF.get(W.get('leverage') or '', 'it opens differently')}, {WINNER_FIX}"

def _subj_title(t):
    t0 = re.sub(r'\s+', ' ', str(t or '')).strip(); t = body_title(t0)
    if len(t0) <= 34 and t == t0: return t
    if len(t) <= 34: return t
    st = _short_title(t0)
    return st if st and len(st) <= 34 else re.sub(r'(?i)([\s,]+(in|for|with|and|or|the|a|an|of|to|on|at|from|under|by|my|no|&|\d+))+$', '', t[:32].rsplit(' ', 1)[0]).rstrip(' ,-')
def portfolio_link(lead):
    try:
        import sr_boost
        r = sr_boost.sample_for(lead) or {}
        return r.get('url') or ''
    except Exception: return ''
def ab_variant(lead):
    """A = the winner, B = winner + portfolio PS. Half the leads each (fixed per channel), B only when there is a link to show"""
    if C.load_settings().get('ab_test', True) is False or not portfolio_link(lead): return 'A'
    import hashlib
    return 'B' if int(hashlib.md5(str(lead.get('channel_id') or '').encode()).hexdigest(), 16) % 2 else 'A'
def body_title(t):
    """a title short enough to read in an email: cut at | - ( [, drop hashtags and emojis, max ~60 chars at a word"""
    import html as _h
    t0 = re.sub(r'["\u201c\u201d]', "'", re.sub(r'\s+', ' ', _h.unescape(str(t or '')))).strip()   # it goes between " ": a quote inside becomes '
    t = re.sub(r'#\w*[^\W\d_]\w*', '', t0)   # hashtags (#shorts), not episode numbers (#3)
    t = ''.join(' ' if ord(c) > 0xFFFF or unicodedata.category(c) in ('So', 'Cs') else '' if 0xFE00 <= ord(c) <= 0xFE0F or ord(c) == 0x200D else c for c in t)   # a space: "RESET[emoji]working" was glued together
    t = re.sub(r'\s+', ' ', re.sub(r'(?<!\w)\*+([^*]+)\*+', r'\1', t)).strip()
    t = re.sub(r'(?<=\w)\s+(?=[!?,]+(?:\s|$))', '', t)
    t = re.sub(r'(?i)^live\s*[-:|\u2013\u2014]\s*(?=\w)', '', t) or t
    ep = re.sub(r'(?i)^(?:(?:episode|ep|part|pt)\b\.?\s*#?\d+|#\d+)\s*[-:|.\u2013\u2014]\s*(?=\w)', '', t)   # '#47 - Why Sleep Matters' -> 'Why Sleep Matters'
    if len(ep.split()) >= 2: t = ep
    cut = re.split(r'\s[|\-\u2013\u2014]\s|\s*\(|\s*\[|\s*\||\s//', t)[0].strip(' -,|'); cut = cut if re.search(r'\b[A-Z]\.[A-Z]\.$', cut) else cut.strip('.')   # 'Why I left the U.S.' keeps its dot
    if len(cut) >= 8 and len(cut.split()) >= 2: t = cut
    if len(t) > 60:   # stop where they paused, not in the middle of a thought
        for rx in (r'[.!?\u2026:\u2014](?=\s|\w)', r'[,;](?=\s)'):
            p = [m.start() for m in re.finditer(rx, t[:60]) if m.start() >= (35 if ',' in rx else 14) and len(t[:m.start()].split()) >= 3 and not (t[m.start()] == '.' and re.search(r'(?:\b\w|\b(?:vs|mr|mrs|dr|st|no|ft|ep|jr))$|\d$', t[:m.start()], re.I)) and not (t[m.start()] in ':,' and re.search(r'\d$', t[:m.start()]) and t[m.start() + 1:m.start() + 2].isdigit())]
            if p: t = t[:p[-1] + (t[p[-1]] in '!?')].rstrip(' .&,-'); break
    if len(t) > 60: t = re.sub(r'(?i)(\s+(in|for|with|and|or|the|a|an|of|to|on|at|from|under|by|my|no|&|is|it|only|one|its|their|your|our|his|her|this|that|\d+))+$', '', t[:60].rsplit(' ', 1)[0].rstrip(' -.,:|'))
    return t or t0
def shorten_titles(lead, text, subject=False):
    """free Claude copies the research titles whole: put the short form in quotes instead (same as the local email)"""
    V = ((lead or {}).get('research') or {}).get('videos') or []
    for v in sorted(V, key=lambda x: -len(x.get('title') or '')):
        full = re.sub(r'\s+', ' ', str(v.get('title') or '')).strip()
        if not full: continue
        short = _subj_title(full) if subject else body_title(full)
        if short == full: continue
        for a, b in (('"', '"'), ('\u201c', '\u201d')): text = text.replace(a + full + b, a + short + b)
    return text
def winner_fields(lead):
    if (lead.get('note_w') or {}).get('mode') == 'note': return lead['note_w']   # this lead's email was written from what Ritch noticed
    return ((lead.get('research') or {}).get('brief') or {}).get('winner') or {}
WINNER_SUBJECTS = ['Saw something in your latest upload', 'Noticed something in your latest upload', 'Something I saw in your newest video', 'Quick thought on your latest upload']
_VARY = [('is solid, but', ['is solid, but', 'is really good, but', 'is strong too, but']),
         ('I think one small change', ['I think one small change', 'I think one small tweak', "I've got a feeling one small change"]),
         ('Just watched your newest one, and', ['Just watched your newest one, and', 'I was just watching your newest one, and', 'Just got through your newest one, and']),
         ('make it hit even harder', ['make it hit even harder', 'make it land even better', 'make it even stronger'])]
def _vpick(lead, salt, n):
    import hashlib
    return int(hashlib.md5((salt + str((lead or {}).get('channel_id') or '')).encode()).hexdigest(), 16) % n
def vary(lead, body):
    """same email, same meaning, a few words different per channel: 30 identical emails a day look like a mass mailing to Gmail. Fixed per channel"""
    alone = body.startswith('Your newest one')   # nothing was praised before it, so not "strong too"
    for a, ways in _VARY: body = body.replace(a, ways[_vpick(lead, a, len(ways))].replace(' too,', ',' if alone else ' too,'), 1)
    return body
def winner_subjects(lead):
    """this channel's subject first, the others behind "another" """
    k = _vpick(lead, 'subject', len(WINNER_SUBJECTS)); return WINNER_SUBJECTS[k:] + WINNER_SUBJECTS[:k]
def winner_email(lead, variant=None):
    W = winner_fields(lead)
    if not W or W.get('skip'): return None
    n = called(lead.get('first_name')); R0 = W['recent_title']; v = variant or ab_variant(lead)
    body = f"Hey {n or 'there'},\n\n{vary(lead, winner_para(W))}\n\n[IMAGE]\n\n{WINNER_ASK}"
    link = portfolio_link(lead) if v == 'B' else ''
    if link: body += f"\n\nPS. Portfolio: {link}"
    else: v = 'A'
    return {'subject': winner_subjects(lead)[0], 'body': body, 'variant': v}
def _fit(t, n):
    t = body_title(t)
    return t if len(t) <= n else (t[:n].rsplit(' ', 1)[0].rstrip(' -.,:|') or t[:n])
def winner_subject(W):
    """Josh style: curiosity about them, under 45 characters"""
    return 'Saw something in your latest upload'

def winner_check(lead):
    """the two places to check in 60 seconds before sending: the hit at X and their latest at Y"""
    W = winner_fields(lead)
    if not W or W.get('skip'): return {}
    u = lambda i, t: f"https://www.youtube.com/watch?v={i}" + (f'&t={t}s' if t else '')
    return {'claim': {'video': W['recent_title'], 'video_id': W['recent_id'], 'seconds': W.get('y') or 0, 'time': _mmss(W['y']) if W.get('y') is not None else 'start',
                      'what': 'where it shows up in their newest' if W.get('y') is not None else 'their newest: ' + (W.get('strength') or W.get('recent_change') or ''), 'url': u(W['recent_id'], W.get('y'))},
            'claim2': {} if not W.get('popular_id') else {'video': W['popular_title'], 'video_id': W['popular_id'], 'seconds': W.get('x') or 0, 'time': _mmss(W['x']) if W.get('x') is not None else 'start',
                       'what': 'the hit: ' + W.get('strength', ''), 'url': u(W['popular_id'], W.get('x'))},
            'spots': [], 'observation': W.get('paragraph', ''), 'trial_fix': trial_plan(W), 'why': W.get('why', '')}
def trial_plan(W):
    """Trial plan on the lead: what the 20 s re-cut does and the exact line it uses in their newest video (Ritch: never promise what I can't edit)"""
    fx = str(W.get('trial_fix') or ''); tl = W.get('trial_line') or {}
    if tl.get('text'): fx = (fx + ' · ' if fx else '') + f"Trial plan: use the line at {tl.get('time') or _mmss(tl.get('seconds') or 0)} in their newest: \u201c{tl['text']}\u201d"
    return fx
def trial_block(lead):
    """what AssetFlow's Trial edit reads from the clipboard after they say "sure": their newest video and what the 20 s re-cut should do"""
    W = winner_fields(lead)
    if not W or W.get('skip'): return ''
    return ("SWIPEREACH_TRIAL\nchannel=" + str(lead.get('title') or '').replace('\n', ' ') + "\nurl=https://www.youtube.com/watch?v=" + W['recent_id'] + "\ntitle=" + W['recent_title'] +
            "\nhook=" + (str(W['y']) if W.get('y') is not None else '') + "\nline=" + (str((W.get('trial_line') or {}).get('seconds', '')) + ' ' + str((W.get('trial_line') or {}).get('text', '')).replace('\n', ' ') if W.get('trial_line') else '') + "\nleverage=" + str(W.get('leverage') or '') + "\nfix=" + str(W.get('trial_fix') or '') +
            "\nreference=" + (("https://www.youtube.com/watch?v=" + W['popular_id'] + (f"&t={W['x']}s" if W.get('x') else '')) if W.get('popular_id') else '') + "\nreference_title=" + (W.get('popular_title') or '') + "\n")
def parse_answer(text):
    """free Claude's reply pasted back: {subject, body, check_text, trial_fix} or {skip: why} or {error}"""
    t = re.sub(r'```[a-z]*', '', str(text or '')).replace('\r\n', '\n').replace('**', '').strip()
    if not t: return {'error': 'Nothing pasted'}
    first = next((x.strip() for x in t.split('\n') if x.strip()), '')
    if re.match(r'(?i)^skip\b', first): return {'skip': re.sub(r'(?i)^skip\b[\s:.,-]*', '', t).strip()[:300] or 'free Claude found no clear strength'}
    m = re.search(r'(?im)^\s*subject(?: line)?\s*:\s*(.+?)\s*$', t); subj = m.group(1).strip() if m else ''
    end = re.search(r'(?im)^\s*(check it|trial fix|3 spots|spots i\'d tighten|---|notes?:)', t)
    m2 = re.search(r'(?im)^\s*email\s*:\s*$', t)
    start = m2.end() if m2 else (re.search(r'(?im)^\s*(hey|hi|hello)\b', t) or re.search(r'(?im)^\s*subject.*$', t) or re.match('', t)).start()
    if not m2 and m and start <= m.start(): start = m.end()
    body = t[start:end.start() if end and end.start() > start else len(t)].strip()
    body = re.sub(r'\n{3,}', '\n\n', body)
    if not re.search(r'(?im)^\s*(hey|hi|hello)\b', body): return {'error': "Couldn't find the email in what you pasted (it should start with Hey)"}
    g = lambda k: (re.search(r'(?ims)^\s*' + k + r'\s*:\s*(.+?)(?=^\s*[A-Z][A-Z \']{3,}:|\Z)', t) or [None, ''])[1].strip()
    return {'subject': subj.strip('"\'') if subj.count('"') == 2 and subj.startswith('"') and subj.endswith('"') else subj, 'body': body, 'check_text': g('CHECK IT'), 'trial_fix': (g('TRIAL FIX') + (' · Trial plan: ' + g('TRIAL LINE') if g('TRIAL LINE') else '')).strip()}
def winner_paste_prompt(lead):
    n = called(lead.get('first_name'))
    return ("Write a cold email for me. I'm Ritch, a long-form YouTube video editor. Below is research on a creator's channel: their 3 newest, 3 most popular and 3 oldest videos, "
            "with YouTube's numbers and timed captions.\n\nSTEP 1: score all 5 strengths, in this order: hook speed, pacing, personality, repetition, payoff. For each, count how many of the 3 popular videos show it and how many of the 3 newest lack it or show it late. "
            "Use the first that shows in at least 2 of the 3 popular videos and is missing or late in at least 2 of the 3 newest.\n"
            "EDITABLE ONLY: never pick an angle you can't show in a 20 second re-cut of the newest video. It needs real material in that video's transcript: a line to move to the open (hook, personality, stance), a talking stretch to tighten (pacing), the repeated takes (repetition), or a payoff moment to tease (payoff). If it isn't there, move on to the next angle.\n"
            "STEP 2: write it in this shape (3 sentences, hint at the fix, never explain it, no numbers, no pitch):\n\n"
            "Subject: Saw something in your latest upload\n\nHey " + (n or 'there') + ",\n\n"
            "Your {POPULAR_TOPIC} video {WHAT IT DOES, e.g. grabs people right away with a bold stance}. Your newest one is solid, but {HOW IT DIFFERS, in a few words, e.g. it opens differently}, " + WINNER_FIX + "\n\n[IMAGE]\n\n" + WINNER_ASK + "\n\n"
            "If no angle passes but the newest video takes a while to get going: 'Your newest one is solid, but it takes a while to get going, and I think one small change to the first 20 seconds could fix that.' "
            "If that doesn't hold either, don't skip: 'Your {POPULAR_TOPIC} video {THE STRENGTH IT REALLY HAS}, and your latest one does the same, so the foundation is already strong. I think one small change to the first 20 seconds of the latest one could make it even tighter.' "
            "(drop 'and your latest one does the same' unless it's true). Reply SKIP only if you couldn't read the captions at all.\n"
            "Rules: name the popular video by its topic in 2-4 plain words (e.g. 'your quitting KDP video'), never its full title. No links, no price, no sign-off (my Gmail signature closes it), no em-dashes, only facts from the data.\n\n"
            "RESEARCH DATA:\n" + json.dumps(_seven_data(lead), ensure_ascii=False, indent=1) + "\n\n" + transcripts_text(lead) +
            "\n\nAfter the email, add: CHECK IT: the popular video + m:ss and the recent video + m:ss where I can verify it. TRIAL FIX: what the 20 second re-cut of the recent video's opening should do. TRIAL LINE: m:ss + the exact words from the newest video's transcript that the re-cut uses.")
# ---------- "one line" email (Ritch 22 Dec): he watches 30 seconds and types what he noticed; the email is written around it. Works while YouTube blocks captions ----------
def spoken_time(t):
    """'until 0:20' -> 'until about 20 seconds in': no m:ss in an email"""
    def f(m):
        p = [int(x) for x in m.group(0).split(':')]; s = p[0] * 60 + p[1] if len(p) == 2 else p[0] * 3600 + p[1] * 60 + p[2]
        if s == 0: return 'the start'
        if s < 60: return f'about {s} seconds in'
        if s < 75: return 'about a minute in'
        if s < 105: return 'about a minute and a half in'
        n = int(s / 60 + 0.5); return f"about {n} minutes in"
    t = re.sub(r'\b\d{1,2}(?::\d{2}){1,2}\b(?:\s+in\b)?', f, t)
    return re.sub(r'\b(about|around|like|at) about\b', 'about', t)
def note_seconds(t):
    m = re.search(r'\b(\d{1,2}(?::\d{2}){1,2})\b', t or '')
    if m:
        p = [int(x) for x in m.group(1).split(':')]; return p[0] * 60 + p[1] if len(p) == 2 else p[0] * 3600 + p[1] * 60 + p[2]
    m = re.search(r'\b(\d{1,3})\s*(?:s|sec|secs|seconds?)\b', t or '', re.I)
    return int(m.group(1)) if m else None
_NOTE_WAYS = [   # no AI: common notes said as a sentence to them ({t} = when)
 (r'^(?!.*\b(?:great|good|nice|strong|love\w*|solid|fast)\s+(?:intro|start|hook|opening|beginning)\b)(?!.*\b(?:sponsor|ad read|better|instead)\b)(?=.*\b(intro|start|hook|opening|beginning)\b)(?=.*(slow|long|drag|weak|late|bor|takes|too much|\bsec|\d:\d\d))', None),
 (r'^no (hook|intro)\b|(hello|greeting|welcom\w*).{0,30}(sec|min|long|\d)|(talks?|talking) about (the|his|her|their) channel', None),
 (r'captions?.{0,25}(sync|off|late|early|behind)|(sync|behind).{0,20}(captions?|subtitles?)', 'the captions run a little out of sync{t}'),
 (r'(text|captions?|subtitles?|titles? on).{0,30}(hard|small|read|tiny)', 'the text on screen is a little hard to read{t}'),
 (r'transition', 'the transitions pull a bit of attention away from you{t}'),
 (r'\bzoom', 'the zooms pull a bit of attention away from you{t}'),
 (r'logo|title card|intro animation', 'the logo plays before you get into it'),
 (r'(sponsor|\bad\b|ad read).{0,25}(early|soon|\d)', 'the sponsor part comes in pretty early'),
 (r'volume|(audio|sound) (jumps|levels?)|(quiet|loud) (and|then) (quiet|loud)', 'the volume goes up and down a little{t}'),
 (r'jump cuts?|(rough|choppy|harsh|too many|many) cuts?|cuts? (feel|are|is) (rough|choppy|harsh|fast)|too choppy', 'some of the cuts feel a little rough{t}'),
 (r'(talks?|speaks?|goes|too) (too |so |really )?(fast|quick)', "it moves really fast, so a few points don't get time to land{t}"),
 (r'(payoff|best part|good part).{0,30}(end|late|minutes?|\d)', 'the best part comes pretty late'),
 (r'colou?rs?\b.{0,20}(flat|dull|off|washed)', 'the colors look a little flat{t}'),
 (r'dead air|silen|long pause|awkward pause|\bgaps?\b', 'there are a few quiet gaps{t}'),
 (r'repeat|repetiti|says? .{0,20}(twice|again)', 'a few points come up more than once{t}'),
 (r'music.{0,25}(loud|cover|over)|loud music|(hear|hard).{0,25}music', 'the music sits a little loud over your voice{t}'),
 (r'\becho|reverb|hollow', 'your voice has a bit of echo{t}'),
 (r'\bum+s?\b|\buh+s?\b|filler', 'there are quite a few filler words{t}'),
 (r'b[- ]?roll|same (shot|angle)|static|no visuals|visuals', 'it stays on the same shot for quite a while{t}'),
 (r'ramb|talks? too|too much talk|off[- ]topic|tangent', 'it takes a few detours before getting to the point{t}'),
 (r'(?=.*\b(middle|halfway)\b)(?=.*(slow|drag|bor|long))', 'the pace slows down a little in the middle'),
 (r'slow|drag|pac(e|ing)|bor(ing|ed)|\b(no|few|needs?|more) (more )?cuts?\b', 'the pace slows down a little{t}'),
]
_NOTE_NOT_EDIT = re.compile(r'(?i)\bthumbnails?\b|\btitle\b|\bcamera\b(?!.*(cut|angle|shak))|\blighting\b|\bhair|\bshirt|\bbackground\b|\baccent\b')
_NOTE_RUDE = re.compile(r'(?i)\b(he|she|they|their|his|her|bad|ugly|terrible|awful|annoying|sucks?|cringe|boring|stupid)\b')
def _note_middle(note):
    """the note as a sentence, without AI. '' when it can't be said nicely to them as typed"""
    n = re.sub(r'\s+', ' ', note).strip().rstrip('.!,; '); s = note_seconds(note)
    n1 = re.sub(r'\b(\d{1,2}:\d{2})\s*(?:-|\u2013|to|until|till)\s*\d{1,2}:\d{2}\b', r'\1', n)
    praise = re.search(r'(?i)\b(love|loved|like|liked|great|nice|good|amazing|awesome|best|enjoyed)\b', n) and not re.search(r"(?i)\b(but|too|slow\w*|drag\w*|loud|long|not|no|don'?t|needs?)\b", n)
    opening = bool(re.search(r'(?i)\b(intro|start|starts|open|opens|opening|hook|beginning|first)\b', n)) if s is None or re.search(r'(?i)\bintro|\bhook', n) else s <= 60
    fin = lambda o: 'I think one small change ' + ('to the first 20 seconds ' if o else 'to that part ' if s is not None else '') + 'could make it hit even harder.'
    own = lambda: f"Just watched your newest one, and I noticed {spoken_time(n1[0].lower() + n1[1:] if n1[0] != 'I' else n1)}. {fin(opening)}"
    if len(n.split()) >= 6 and re.search(r'(?i)\byour?\b', n) and not _NOTE_RUDE.search(n): return own()   # already said to them
    if praise:
        if not re.match(r'(?i)i (really )?(love|like|enjoy)', n): return ''
        return f"Just watched your newest one, and I{spoken_time(re.sub(r'(?i)^i', '', n1))}. I think one small change to the first 20 seconds could make it hit even harder."
    for rx, say in _NOTE_WAYS:
        if not re.search(rx, n, re.I | re.S): continue
        if say is None: x = f"it takes about {s if s < 60 else 'a minute' if s < 75 else 'a minute and a half' if s < 105 else str(int(s / 60 + 0.5)) + ' minutes'}{' seconds' if s < 60 else ''} to really get going" if s and s >= 5 else 'it takes a little while to get going'; opening = True
        else:
            if 'middle' in say: opening = False
            x = say.format(t='' if s is None else ' ' + (spoken_time(f'{s // 60}:{s % 60:02d}') if s else 'right at the start'))
        return f"Just watched your newest one, and I noticed {x}. {fin(opening)}"
    return own() if len(n.split()) >= 5 and re.search(r"(?i)\byour?\b|\bit\b", n) and not _NOTE_RUDE.search(n) else ''
def _note_ok(b, note, lead):
    """Claude only words Ritch's note: no number, time, link, question or pitch that he didn't type"""
    src = (spoken_time(note) + ' ' + note + ' ' + str((lead.get('latest_video') or {}).get('title') or '')).lower()
    if not b or not 8 <= len(b.split()) <= 65 or '?' in b or re.search(r'https?://|\b\d{1,2}:\d{2}\b|\[', b): return False
    if any(d not in src and d != '20' for d in re.findall(r'\d+', b)): return False
    return not re.search(r"(?i)\b(i'?m an? (video )?editor|i edit\b|hire|per video|free (edit|sample|trial))\b", b)
def note_email(lead, note):
    note = re.sub(r'\s+', ' ', str(note or '')).strip()[:300]; lv = lead.get('latest_video') or {}
    mid, eng, warn, fx, more = '', 'template', '', '', ''
    if _NOTE_NOT_EDIT.search(note) and len(note.split()) < 7: return {'error': "An edit can't change that, so the email couldn't promise anything. Type something about the intro, pacing, cuts, sound or visuals"}
    try:
        raw, eng = ask_ai("Ritch, a long-form YouTube video editor, just watched a creator's newest video and typed one thing they noticed. Write the middle of a short cold email around exactly that.\n"
            "- 2 short sentences, max 45 words together. Warm, casual, like a person who watched it.\n"
            "- Sentence 1: what was noticed, said kindly, addressed to 'you/your', about 'your newest one' or the video's topic in 2-4 words. If the note praises something, praise it.\n"
            "- Last sentence: 'I think one small change to the first 20 seconds could ...' (or 'to that part' when the note isn't about the opening). Hint, never explain the fix.\n"
            "- Use ONLY the note and the title. Never add a detail, number, feeling of viewers or moment that isn't in the note. Say times in words ('about 20 seconds'), never m:ss.\n"
            "- No greeting, no question, no pitch, no links, no em-dashes, never say you are an editor. Turn blunt words into kind ones: 'boring' is 'the pace slows down a little', never an insult.\n"
            "- The note may be shorthand or say he/she/they: you still talk TO the creator.\n"
            "- If the note is too vague to point at anything ('it was ok'), or an edit can't change it (thumbnail, camera, looks, topic), don't write: reply {\"more\": \"what to look for instead, max 14 words, said to Ritch\"}.\n\n"
            "VIDEO TITLE: " + json.dumps(lv.get('title') or '', ensure_ascii=False) + "\nNOTE: " + json.dumps(note, ensure_ascii=False) +
            '\n\nReply ONLY with JSON: {"body": "", "fix": "what a 20 second re-cut would do about it, max 12 words"}', timeout=90)
        d = json.loads(re.search(r'\{.*\}', raw, re.S).group(0)); more = str(d.get('more') or '').strip()[:140] if not d.get('body') else ''; mid = fix(re.sub(r'\s+', ' ', str(d.get('body') or '')).strip()); fx = str(d.get('fix') or '').strip()[:140]
        if more: return {'error': 'That note is too thin for an email. ' + more}
        if not _note_ok(mid, note, lead): mid = ''; warn = "Claude's wording added something you didn't say, so this is the plain version"
    except Exception as e: warn = str(e)[:160]
    if not mid:
        mid = _note_middle(note); eng = 'template'
        if not mid: return {'error': 'Claude is not available to word that. Type it the way you would say it to them, like "your intro takes 20 seconds to get going"'}
    n = called(lead.get('first_name')); subj = winner_subjects(lead)[0]; mid = vary(lead, mid) if eng == 'template' else mid; body = f"Hey {n or 'there'},\n\n{mid}\n\n[IMAGE]\n\n{WINNER_ASK}"
    W = {'mode': 'note', 'from': 'ritch', 'leverage': 'your note', 'strength': '', 'x': None, 'y': note_seconds(note), 'recent_title': lv.get('title') or '', 'recent_id': lv.get('video_id') or '', 'recent_change': note,
         'popular_title': '', 'popular_id': '', 'popular_views_x': None, 'trial_line': None, 'trial_fix': fx or 'fix what you noticed: ' + note, 'paragraph': '', 'evidence': '', 'why': 'Written from what you noticed: ' + note}
    L2 = dict(lead, note_w=W)
    return {'subject': subj, 'subjects': winner_subjects(lead), 'body': body, 'engine': eng, 'warning': warn, 'style': 'winner', 'note_w': W, 'sources': [], 'check': winner_check(L2), 'issues': check(subj, body, lead, 'winner')}
_TIMES_ON = "TIMES: you may name the brief's best_moment with its time in sentence 2 ('the bit at 3:12 where ___'), only a time that's in the brief. No time in subjects."
_TIMES_OFF = "TIMES: never write a timestamp or exact time anywhere (no 'at 3:12', no 'm:ss'), in the body or the subjects."
def deep_times(): return bool(C.load_settings().get('deep_times'))
# the closing has to fit the picture: a frame from their video = "here's what I'd do", your selfie with it open in Premiere = you've already started
# one closing for every picture (frame or selfie): curiosity about "specific stuff" in THEIR video (Flick), a free tiny preview
# (reciprocity), proof + scarcity in one line, the reply made obvious, and an easy out (Malice)
BEST_CLOSE = ("There's some specific stuff in this video I can see working really well with my editing. "
              "Mind if I send over a quick 15-20 second edit showing how it'd look?\n\n"
              "I'm working with another creator right now and have room for one more, so just reply \"sure\" and I'll send it over.\n\n"
              "If you've got editing covered, no worries!")
BEST_CLOSE_SELFIE = BEST_CLOSE
_OLD_CLOSES = [BEST_CLOSE.replace("I'm working with another creator", "I'm editing for another creator"),
               "I'm currently editing for another creator right now and have room for another, and I'd love to cut a quick 15-20 second edit "
               "from this video to show you what I'd do with it.\n\nJust reply \"sure\" and I'll send it over.\n\nIf you've got editing covered, no worries!",
               "I'm currently editing for another creator right now and have room for another, so I'd love to finish a quick 15-20 second edit "
               "of this and send it your way.\n\nJust reply \"sure\" and it's yours.\n\nIf you've got editing covered, no worries!",
               "I'm currently editing for another creator right now and have room for another, and I'd like to cut a 15-20 second edit of one of yours.\n\n"
               "Just reply \"sure\" and I'll send it over.\n\nIf you've got editing covered, no worries!"]
BEST_CLOSE_HIRING = ("I'm working with another creator right now and have room for one more. Are you still looking? "
                     "Happy to cut a 15-20 second edit of one of yours first so you can see how I work.\n\nIf you've already found someone, no worries!")
def _with(t):
    """'working with' a creator, never 'editing for' / 'working for' one (also fixes saved copies of the closing)"""
    t = re.sub(r"\bI'?m (currently )?(editing|working) for (another|a|one) creator", r"I'm working with \3 creator", t or '')
    return re.sub(r"\bI (edit|work)( long-?form)? for (another|a|one) creator", lambda m: "I work with " + m.group(3) + " creator" + (" on long-form" if m.group(2) else ''), t)
_BUSY_LINE = re.compile(r"I'm working with (another|a|one) creator right now and have room for (one more|another)(, so just|\. Just| so just) reply", re.I)
def _busy(t):
    """your Setup switch: the 'working with another creator' line goes out only while you really have a client"""
    if C.load_settings().get('have_client', True) is not False: return t
    t = _BUSY_LINE.sub('Just reply', t)
    return re.sub(r"I'm working with (another|a|one) creator right now and have room for (one more|another)\. ?", '', t)
def best_close(lead): return _busy(_best_close(lead))
def _best_close(lead):
    """your own closing, word for word (edit docs/best_closing.txt, best_closing_selfie.txt or best_closing_hiring.txt to change it)"""
    if situation(lead)['awareness'].startswith('hiring'): return _with(_doc('best_closing_hiring.txt').strip() or BEST_CLOSE_HIRING)
    if _img_mode(lead) == 'selfie': return _with(_doc('best_closing_selfie.txt').strip() or BEST_CLOSE_SELFIE)
    return _with(_doc('best_closing.txt').strip() or BEST_CLOSE)
def fit_picture(lead, body):
    """you switched between frame and selfie after writing: swap the closing (and the Premiere line) so the email matches the picture"""
    b = (body or '').replace('So I pulled it up in Premiere:\n\n', '')
    for c in [BEST_CLOSE, _doc('best_closing.txt').strip(), _doc('best_closing_selfie.txt').strip(), _with(_doc('best_closing.txt').strip()), _with(_doc('best_closing_selfie.txt').strip())] + _OLD_CLOSES:
        if c and c in b: return b.replace(c, best_close(lead))
        if c and _busy(c) in b and _busy(c) != c: return b.replace(_busy(c), best_close(lead))
    return body

def best_body(lead, opener):
    n = called(lead.get('first_name'))
    opener = re.sub(r'(?is)^\s*(hey|hi|hello)\b[^,\n]*,\s*', '', opener or '').strip()
    opener = re.sub(r'(?i)\s*\[IMAGE\]\s*', ' ', opener).strip()
    return f"Hey{' ' + n if n else ''},\n\n{opener}\n\n[IMAGE]\n\n{best_close(lead)}"

VOICE = ("VOICE (applies to everything you write for Ritch): upbeat, warm and human, like a friendly creator who just enjoyed their stuff. "
  "Never flat, formal, sad or robotic. Short sentences, natural contractions, a bit of genuine enthusiasm ('I love how', 'so good', 'such a smart'), "
  "never over the top or salesy. The mood to match, word for word in spirit:\n"
  "<<Hey Sarah,\nJust watched your cute house video, I love how you leave little gaps for the swish and beep parts so kids can shout along.\n[IMAGE]\n"
  "There's some specific stuff in this video I can see working really well with my editing. Mind if I send over a quick 15-20 second edit showing how it'd look?\n"
  "I'm working with another creator right now and have room for one more, so just reply \"sure\" and I'll send it over.\nIf you've got editing covered, no worries!>>\n"
  "Bad (too dead): 'The wheels on the bus song in your video leaves room for the swish and beep parts, so it's easy for kids to join in.' "
  "That describes the video like a report. Always react to it like a person.\n")

def _img_mode(lead):
    return (lead.get('selfie_params') or {}).get('mode') or C.load_settings().get('img_mode') or 'selfie'

def situation(lead):
    """what we know about where this person is (Malice's levels of awareness) so the 'best' style can adapt"""
    txt = ' '.join([lead.get('about') or '', ' '.join(lead.get('reasons') or []), lead.get('source') or '', lead.get('notes') or ''])
    hiring = bool(re.search(r"(?i)job post|hiring|looking for (an? )?(video )?editor|need(s|ing)? (an? )?editor|editor wanted", txt))
    team = bool(re.search(r"(?i)has a team|already has|edited by|editor:|our editors?|likely has a team", txt))
    links = bool(re.search(r'https?://', _doc('my_notes.txt') or ''))
    subs = lead.get('subs') or 0
    return {'awareness': 'hiring / looking for an editor (be direct)' if hiring else 'not looking (lead with relevance, easy out)',
            'already_has_editor_or_team': team, 'kind': 'business owner' if lead.get('mode') == 'business' else 'creator',
            'size': 'small' if subs < 20000 else 'mid' if subs < 250000 else 'big', 'first_name_known': bool(lead.get('first_name')),
            'ritch_has_sample_links': links}

def _winners():
    """subject lines that already got replies (learned from your own results)"""
    try:
        import sr_boost; w = sr_boost.winning_subjects()
        return ("Subject lines that already got REPLIES from creators (match their feel, don't copy word for word): " + '; '.join(w) + "\n") if w else ''
    except Exception: return ''

def build_prompt(lead, mode='OPEN', extra='', style='ask'):
    lv = lead.get('latest_video') or {}
    facts = {
        'channel': lead.get('title'), 'niche': lead.get('niche'), 'subs': lead.get('subs'),
        'latest_video_title': lv.get('title'), 'latest_video_url': lv.get('url'),
        'why_they_fit': lead.get('reasons'), 'website': lead.get('website'),
        'kind': 'business owner who teaches/sells' if lead.get('mode') == 'business' else 'youtube creator',
        'first_name_set_by_ritch': lead.get('first_name') or '',
        'channel_about': (lead.get('about') or '')[:1200], 'recent_video_titles': lead.get('video_titles') or [],
        'their_email': lead.get('email') or '', 'other_contacts': (lead.get('contacts') or '')[:300],
        'latest_video_transcript_excerpt': lead.get('transcript') or '(not available, go off the title)',
    }
    if style in ('best', 'deep', 'insight'): facts['SITUATION'] = situation(lead)
    if style in ('deep', 'insight'):
        R = lead.get('research') or {}; b = R.get('brief') or {}
        keys = ('summary', 'journey', 'change_over_time', 'viewers_say', 'strengths', 'personality', 'curiosity_line') + (('best_moment',) if deep_times() else ())
        facts['RESEARCH_BRIEF (from going through their channel)'] = {k: b.get(k) for k in keys if b.get(k)}
        cm = R.get('comments') or {}
        vc = [c.get('text') for c in (cm.get('asks') or []) + (cm.get('editing_praise') or []) + (cm.get('complaints') or [])][:6]
        if vc: facts['viewer_comments (latest video: requests, praise, complaints)'] = vc
        if cm.get('positive'): facts['happy_comments_count (of ' + str(cm.get('read') or '?') + ' read)'] = cm['positive']
        if not b.get('curiosity_line') and b.get('leverage_point'): facts['RESEARCH_BRIEF (from going through their channel)']['leverage_point (hint at it lightly and kindly, never as a flaw)'] = b['leverage_point']
        facts['videos_read'] = [f"{v.get('group')}: {v.get('title')}" for v in (R.get('videos') or [])]
    return (_master(COLD_SECTIONS) + "\n\n" +   # the outreach doc's cold-email ideas are written into the STYLE below (saves ~5k tokens)
        "\n\n=====\n" + VOICE + "TASK: COLD OUTREACH EMAIL (they are not hiring). CAPACITY MODE: " + mode + ".\nSTYLE: " + (STYLES[style].replace('TIMES_RULE', _TIMES_ON if deep_times() else _TIMES_OFF) if style in ('deep', 'insight') else STYLES.get(style, STYLES['ask'])) + "\n"
        "Lead facts (real, use only these, never invent):\n" + json.dumps(facts, ensure_ascii=False, indent=1) +
        "\nThe specific detail must come from their latest video: if the transcript excerpt is there, tie it to ONE real moment, habit or point from it "
        "(paraphrase, never invent anything not in it). Generic praise ('love your content', 'great videos') is banned. Readable in 10 seconds. "
        "PROOF: follow RITCH'S CURRENT NOTES for the current-client line (vague, true, no names). For a sample link pick the closest one from the link pool, else the portfolio.\n"
        "A pic of their video up on Ritch's monitor is attached (the visual hook): mention it in a few words only. "
        "Short lines, one easy ask, no em-dashes, no sign-off, no self-intro, no client names, no promises of views/retention.\n"
        + (("Extra notes from Ritch: " + extra + "\n") if extra else '')
        + NAME_RULES +
        "Greet with the first name if you found one (\"Hey Sarah,\"), otherwise just \"Hey,\". If Ritch set a first name, use exactly that.\n"
        + (("A pic of their video on Ritch's monitor goes where you put [IMAGE].\n" if _img_mode(lead) != 'frame' else
             "PICTURE OVERRIDE: the picture is just a still frame from their video (no monitor, no selfie). Introduce it as that moment, e.g. 'this bit here:' "
             "or 'especially this part:', never mention a screen or monitor. Still put [IMAGE] alone on its own line.\n") if style in ('ask', 'proof') else '') +
        _winners() + "Reply ONLY with JSON: {\"subject\": \"...\", " + ('\"subjects\": [\"\", \"\", \"\"], ' if style in ('best', 'deep', 'insight') else '') + "\"body\": \"...\", " + ('\"invite\": \"...\", ' if style == 'insight' else '') + ('\"sources\": [{\"claim\": \"\", \"video\": \"\"}], ' if style in ('deep', 'insight') else '') + "\"first_name\": \"\", \"name_evidence\": \"\"}")

NAME_RULES = ("FIRST NAME: work out the channel owner's real first name from the evidence (channel name like 'Rick Shiels Golf', 'I'm Sarah' in the about text, "
              "sign-offs, the email address like craig@..., 'Coach X'/'Dr. X' where X is clearly a first name, names in video titles). "
              "Only return it if the evidence is solid; a surname ('Coach Lockey') or a brand is NOT a first name. When unsure return \"\". "
              "If two hosts, pick the one matching the email, else the first listed.\n")

def find_name(lead, engine='auto'):
    facts = {'channel': lead.get('title'), 'handle': lead.get('handle'), 'email': lead.get('email'), 'about': (lead.get('about') or '')[:1500],
             'recent_video_titles': lead.get('video_titles'), 'video_description_snippets': (lead.get('video_snips') or '')[:2000], 'other_contacts': (lead.get('contacts') or '')[:300]}
    prompt = NAME_RULES + "Evidence:\n" + json.dumps(facts, ensure_ascii=False, indent=1) + '\nReply ONLY with JSON: {"first_name": "", "evidence": "", "confidence": "high|medium|low"}'
    errs = []
    for e in ({'auto': ['claude', 'ollama'], 'claude': ['claude'], 'ollama': ['ollama']}.get(engine) or ['claude']):
        try:
            m = re.search(r'\{.*\}', ask_claude(prompt, 90, light=True) if e == 'claude' else ask_ollama(prompt), re.S)
            d = json.loads(m.group(0)); n = (re.sub(r"[^\w\-' ]|[\d_]", '', d.get('first_name') or '').strip().split(' ') or [''])[0]   # keeps accents: Zoë was saved as Zo
            return {'first_name': (n.capitalize() if n.islower() or n.isupper() and len(n) > 2 else n), 'evidence': d.get('evidence', ''), 'confidence': d.get('confidence', ''), 'engine': e}
        except Exception as x: errs.append(f'{e}: {x}')
    g = C.guess_name(lead.get('title') or '', lead.get('about') or '', lead.get('email') or '', lead.get('video_snips') or '')
    return {'first_name': g[0] if g[1] >= 2 else '', 'evidence': g[2] + ' (no AI: ' + '; '.join(errs) + ')', 'confidence': ['', 'low', 'medium', 'high'][g[1]], 'engine': 'guess'}

def _parse(txt):
    m = re.search(r'\{.*\}', txt or '', re.S)
    if not m: return None
    try:
        d = json.loads(m.group(0))
        if d.get('subject') and d.get('body'):
            return {'subject': d['subject'].strip(), 'body': d['body'].strip(), 'first_name': (d.get('first_name') or '').strip(), 'name_evidence': d.get('name_evidence') or '', 'subjects': [str(x).strip() for x in (d.get('subjects') or []) if str(x).strip()], 'sources': [s for s in (d.get('sources') or []) if isinstance(s, dict) and s.get('claim')][:6]}
    except Exception: return None

# ---------------- engines ----------------
_CLI = {}
def claude_cli():
    if _CLI.get('p') and os.path.exists(_CLI['p']): return _CLI['p']
    p = _claude_cli()
    if p: _CLI['p'] = p
    return p

def _claude_cli():
    p = shutil.which('claude') or shutil.which('claude.cmd') or shutil.which('claude.exe')
    if p: return p
    home = os.path.expanduser('~')
    for c in (os.path.join(os.environ.get('APPDATA', ''), 'npm', 'claude.cmd'), os.path.join(home, '.local', 'bin', 'claude.exe'),
              os.path.join(home, '.claude', 'local', 'claude.cmd'), os.path.join(home, '.local', 'bin', 'claude')):
        if c and os.path.exists(c): return c
    return None

_SIGNIN_MSG = "Claude is signed out on this PC (it's separate from the Claude app), so emails use the plain template. Click Sign in to Claude at the top of SwipeReach."
def _signin_file(): return os.path.join(C.DATA, 'claude_signin.json')
def signin_needed(on=None):
    """remembers 'Claude is signed out' (also across restarts) so the app says so up front and stops waiting on Claude for every lead"""
    if on is None:
        if 'signin' not in _CLI:
            try: _CLI['signin'] = bool(json.load(open(_signin_file(), encoding='utf-8')).get('needed'))
            except Exception: _CLI['signin'] = False
        return _CLI['signin']
    if _CLI.get('signin') == on and on is False: return on
    _CLI['signin'] = on; _CLI.pop('status', None)
    try:
        if on: C.write_text(_signin_file(), json.dumps({'needed': True, 't': time.time()}))
        elif os.path.exists(_signin_file()): os.remove(_signin_file())
    except Exception: pass
    return on

def _cl_env():
    env = dict(os.environ); env.pop('ANTHROPIC_API_KEY', None)   # force your Pro login, never a paid key
    return env

def claude_status(fresh=False):
    """installed + signed in? Uses 'claude auth status' (reads the saved login, no tokens used). After a real 'signed out'
    failure it keeps saying so until a tiny test call works again (auth status alone can't see a dead login)."""
    exe = claude_cli()
    if not exe: return {'installed': False, 'ok': False}
    c = _CLI.get('status'); ttl = 15 if signin_needed() else 900
    if not fresh and c and c[0] == exe and time.time() - c[1] < ttl: return c[2]
    r = {'installed': True, 'ok': True, 'signin': False}
    try:
        p = subprocess.run([exe, 'auth', 'status'], capture_output=True, text=True, timeout=15, creationflags=NOFLAGS, env=_cl_env(), cwd=C.DATA)
        out = (p.stdout or '').strip(); d = None
        if '{' in out:
            try: d = json.loads(out[out.index('{'):out.rindex('}') + 1])
            except Exception: d = None
        if d is not None:
            meth = str(d.get('authMethod') or '').lower()
            if d.get('loggedIn') is False or meth == 'none': r.update(ok=False, signin=True)
            r['account'] = d.get('email') or d.get('account') or ''
        elif p.returncode == 1 and re.search(r'(?i)not (logged|signed) in|log ?in', (p.stderr or '') + out): r.update(ok=False, signin=True)
    except Exception: pass   # older Claude without 'auth status': go by real calls only
    if r['ok'] and signin_needed():   # it failed for real before: one tiny Haiku call tells us if the new login works
        try: ask_claude('Reply with the single word OK.', timeout=60, light=True, probe=True); signin_needed(False)
        except Exception as e:
            if signin_needed(): r.update(ok=False, signin=True)
            else: r['error'] = str(e)[:200]
    _CLI['status'] = (exe, time.time(), r)
    return r

def install_claude():
    """Sign in to Claude: opens a small window that runs 'claude auth login' (a browser tab opens, you click Authorize, the window
    closes by itself). Installs Claude first only if it isn't there yet. Older Claude: falls back to the /login screen."""
    if os.name != 'nt': raise RuntimeError('Windows only')
    _CLI.pop('status', None); _CL_OFF[0] = 0; _CLI['lasttry'] = 0
    say = "Write-Host ''; Write-Host 'Type /login and press Enter, sign in with your Claude Pro account in the browser, then type /exit and close this window.' -Fore Green; "
    exe = claude_cli()
    q = lambda x: "'" + x.replace("'", "''") + "'"
    login = ("Write-Host 'Signing in to Claude for SwipeReach. A browser tab opens: pick your Claude Pro account and click Authorize.' -Fore Green; "
             "& $c auth login --claudeai; if ($LASTEXITCODE -eq 0) { Write-Host 'Signed in. You can go back to SwipeReach (this window closes itself).' -Fore Green; Start-Sleep 4; exit } "
             "else { " + say + "& $c }")
    if exe: ps = "$c = " + q(exe) + "; " + login
    else: ps = ("irm https://claude.ai/install.ps1 | iex; $env:Path += ';' + $env:USERPROFILE + '\\.local\\bin'; "
                "$c = (Get-Command claude -ErrorAction SilentlyContinue).Source; if (-not $c) { $c = $env:USERPROFILE + '\\.local\\bin\\claude.exe' }; " + login)
    subprocess.Popen(['cmd', '/c', 'start', 'Sign in to Claude', 'powershell', '-NoExit', '-ExecutionPolicy', 'Bypass', '-Command', ps])
    return True

LIGHT_MODEL = 'claude-haiku-5-5'   # small lookups (first names): Haiku is plenty and far lighter on your limits
SYSTEM = "You write and analyse cold outreach for Ritch, a long-form video editor. Follow the user's instructions exactly and reply only in the format asked for."
_CL_OFF = [0.0]
def ask_claude(prompt, timeout=180, light=False, probe=False):
    if not probe and signin_needed() and time.time() - _CLI.get('lasttry', 0) < 60: raise RuntimeError(_SIGNIN_MSG)   # known signed out: answer at once, no 2-5 s wait per lead
    _CLI['lasttry'] = time.time()
    if time.time() < _CL_OFF[0]: raise RuntimeError("Claude's Pro limit is used up for now (it resets after a few hours)")   # don't wait on it again and again
    exe = claude_cli()
    if not exe: raise RuntimeError('Claude not installed yet (Setup > Install Claude)')
    env = _cl_env()
    # lean call: our own short system prompt instead of Claude Code's big one, no tools, no MCP servers, no skills, no saved session,
    # one turn. Same answer quality, a fraction of the tokens per email.
    args = [exe, '-p', '--model', LIGHT_MODEL if light else CLAUDE_MODEL, '--output-format', 'text', '--system-prompt', SYSTEM, '--tools', '',
            '--strict-mcp-config', '--disable-slash-commands', '--no-session-persistence', '--max-turns', '1']
    if not light: args += ['--effort', 'medium']
    run = lambda a: subprocess.run(a, input=prompt, capture_output=True, text=True, encoding='utf-8', timeout=timeout, env=env, creationflags=NOFLAGS, cwd=C.DATA)  # neutral folder: Claude never touches your files
    p = run(args)
    if p.returncode != 0 and not light and CLAUDE_MODEL != OLD_MODEL and re.search(_NOMODEL, (p.stderr or '') + (p.stdout or '')):
        _ailog(f'{CLAUDE_MODEL} is not available here, using {OLD_MODEL}'); globals()['CLAUDE_MODEL'] = OLD_MODEL   # for this session; tried again next start
        args[args.index('--model') + 1] = OLD_MODEL; p = run(args)
    if p.returncode != 0 and re.search(r'(?i)unknown option|unknown argument|invalid (value|option)|not supported|effort', p.stderr or ''):
        p = run(args[:args.index('--system-prompt')])   # older Claude install: plain call still works
    if p.returncode != 0 and re.search(r'(?i)no stdin data received|input must be provided', (p.stderr or '') + (p.stdout or '')):
        _ailog('claude got no prompt on stdin (PC busy?): trying once more'); time.sleep(1); p = run(args)   # Dec 18 log: one call lost its prompt; a retry is enough
    if p.returncode != 0:
        m = (p.stderr or p.stdout or 'claude failed').strip()
        if re.search(r'(?i)usage limit|limit reached|rate.?limit|quota|out of (credits|usage)|5-hour|weekly limit', m): m = "Claude's Pro limit is used up for now (it resets after a few hours)"; _CL_OFF[0] = time.time() + 1800; signin_needed(False)
        elif re.search(r'(?i)not logged in|please (run )?/?log ?in|invalid api key|oauth (token|session) (has )?expired|failed to authenticate|could not be refreshed|credentials? (not found|missing|expired)', m):
            m = _SIGNIN_MSG + ' Claude said: ' + m[:120]; signin_needed(True)
        else: m = 'Claude said: ' + m   # the real message, never a guess
        _ailog('claude call failed (exit ' + str(p.returncode) + '): ' + (p.stderr or p.stdout or '').strip()[:500])
        raise RuntimeError(m[:400])
    if signin_needed() and not probe: signin_needed(False)
    return p.stdout

def api_key():
    return (C.load_settings().get('anthropic_key') or os.environ.get('ANTHROPIC_API_KEY') or '').strip()
def ask_api(prompt, timeout=180, light=False):
    """backup engine: your own Anthropic API key (Setup > Backup AI). Same models, billed to the key, not your Pro plan."""
    k = api_key()
    if not k: raise RuntimeError('no backup API key (Setup > Backup AI)')
    ensure('anthropic'); import anthropic
    cl = anthropic.Anthropic(api_key=k, timeout=timeout, max_retries=1)
    try:
        r = cl.messages.create(model=LIGHT_MODEL if light else CLAUDE_MODEL, max_tokens=8000, system=SYSTEM,
                               output_config={'effort': 'low' if light else 'medium'}, messages=[{'role': 'user', 'content': prompt}])
    except anthropic.AuthenticationError: raise RuntimeError('the backup API key was rejected (check it in Setup > Backup AI)')
    except anthropic.NotFoundError:
        if light or CLAUDE_MODEL == OLD_MODEL: raise RuntimeError('the backup API key has no access to this model')
        globals()['CLAUDE_MODEL'] = OLD_MODEL; return ask_api(prompt, timeout, light)
    except anthropic.PermissionDeniedError: raise RuntimeError('the backup API key has no access to this model')
    except anthropic.RateLimitError: raise RuntimeError('the backup API key hit its rate limit, try again in a minute')
    except anthropic.APIStatusError as e: raise RuntimeError(f'backup API error {e.status_code}: {str(e.message)[:160]}')
    except anthropic.APIConnectionError: raise RuntimeError('no internet connection for the backup API')
    if r.stop_reason == 'refusal': raise RuntimeError('the backup API declined this one')
    return ''.join(b.text for b in r.content if b.type == 'text')
ENGINE_NAMES = {'claude': 'Claude Sonnet (your Pro plan)', 'api': 'Claude Sonnet (backup API key)', 'ollama': 'Ollama (local)', 'template': 'No-AI template', 'no-ai': 'No AI'}
def ask_ai(prompt, timeout=180, light=False):
    """Claude on your plan, then your backup API key. Returns (text, engine). Raises with every reason when both fail (never silent)."""
    errs = []
    for e, f in (('claude', ask_claude), ('api', ask_api)):
        if e == 'api' and not api_key(): continue
        try: return f(prompt, timeout=timeout, light=light), e
        except Exception as x: errs.append(f'{e}: {x}')
    raise RuntimeError('; '.join(errs) or 'no AI available')
def ask_ollama(prompt, model=None, timeout=240):
    model = model or C.load_settings().get('ollama_model') or 'llama3.1:8b'
    req = urllib.request.Request('http://127.0.0.1:11434/api/generate',
        data=json.dumps({'model': model, 'prompt': prompt, 'stream': False, 'format': 'json'}).encode(),
        headers={'Content-Type': 'application/json'})
    try: return json.loads(urllib.request.urlopen(req, timeout=timeout).read())['response']
    except urllib.error.HTTPError as e: raise RuntimeError(f'Ollama: model "{model}" missing? ({e.code})')
    except urllib.error.URLError: raise RuntimeError('Ollama is not running')

def _short_title(t):
    """a video title a person would actually say out loud: cut at | - ( : #, drop emojis, and give up (None) if it's still long or shouty"""
    t = re.sub(r'#\S+', '', t or ''); t = re.split(r'\s[|\-\u2013\u2014:]\s|\(|\[', t)[0]
    t = re.sub(r'\s+', ' ', re.sub(r'[^\w\s\'&$,.?!-]', '', t)).strip(' -.,')
    if not t or len(t) > 38 or len(t.split()) > 7 or (sum(c.isupper() for c in t) > len(t) * 0.5 and len(t) > 8): return None
    return t

def _pick(lead, opts, salt=''):
    """same lead -> same choice, different leads -> different wording (so emails don't look templated)"""
    import hashlib
    h = int(hashlib.md5(((lead.get('channel_id') or '') + salt).encode()).hexdigest(), 16)
    return opts[h % len(opts)]
def _topic(lead):
    st = _short_title((lead.get('latest_video') or {}).get('title'))
    return st
def warm_opener(lead):
    """no-AI opener in Josh's order (praise, insight, curiosity), each line chosen from what the research really found. Returns (text, sources)."""
    R = lead.get('research') or {}; b = R.get('brief') or {}; L = b.get('_local') or {}; M = R.get('measure') or {}; CM = R.get('comments') or {}
    st = _topic(lead); vid = f'"{st}" video' if st else 'latest video'; src = []
    lv = (lead.get('latest_video') or {}).get('title') or 'their latest video'
    # 1) praise: a warm viewer reaction, with the comments when they back it up
    if CM.get('asks'):
        p = _pick(lead, [f"Just watched your {vid} and really enjoyed it, no wonder the comments are already asking for more.",
                         f"Your {vid} was such a good watch, and I can see why people in the comments want more of it."], 'p')
        src.append({'claim': 'the comments are asking for more', 'video': lv})
    elif CM.get('editing_praise') or L.get('positive', 0) >= 5:
        p = _pick(lead, [f"Just watched your {vid} and really enjoyed it, I can see why the comments are loving it.",
                         f"Your {vid} was such a good watch, the comments are full of people loving it too."], 'p')
        src.append({'claim': 'the comments are loving it', 'video': lv})
    else:
        p = _pick(lead, [f"Just watched your {vid} and really enjoyed it.", f"Your {vid} was such a good watch.",
                         f"Just caught your {vid}, really enjoyed that one."], 'p')
    # 2) insight, with one casual hint that you've seen more than one video
    lead_in = _pick(lead, ["Ended up going down a rabbit hole on your channel after,", "Went back to some of your older stuff too,",
                           "Had a look back through some of your older videos too,"], 'i')
    ch = L.get('change') or ''; pop = _short_title(L.get('popular_title') or '')
    if ch == 'shorter': i = f"{lead_in} crazy seeing how much tighter the newer ones are compared to the early days."
    elif ch == 'longer': i = f"{lead_in} cool seeing how much deeper the newer ones go compared to the early videos."
    elif ch == 'grown': i = f"{lead_in} crazy seeing how far the channel has come since the early videos."
    elif pop: i = f"{lead_in} and I can totally see why {pop} took off."
    else: i = f"{lead_in} love seeing how much the channel has grown."
    if ch or pop: src.append({'claim': i.split(',', 1)[-1].strip(), 'video': 'channel history' if ch else (L.get('popular_title') or '')})
    # 3) curiosity: a soft idea for what they'd gain, from what the captions measured
    ta = M.get('topic_at') or 0; tp = st.lower() if st else 'main'
    if ta and ta >= 60: idea = f"getting to the {tp} part a little sooner"
    elif M.get('greeting_intro'): idea = "jumping straight into the good stuff in the first few seconds"
    elif (M.get('dead_air_count') or 0) >= 3: idea = "tightening up a few of the pauses"
    elif (M.get('ums_per_min') or 0) >= 3: idea = "a slightly snappier cut"
    elif CM.get('complaints'): idea = "evening out the audio a little"
    else: idea = "a punchier first 30 seconds"
    c = _pick(lead, [f"I could see {idea} pulling even more people in.", f"I think there's a chance {idea} could make it hit even harder.",
                     f"I could see {idea} keeping even more people watching to the end."], 'c')
    if M: src.append({'claim': idea, 'video': lv + ' (measured from its captions)'})
    return p + ' ' + i + ' ' + c, src
def template(lead):
    """no AI: with research, the warm three-part opener built from what it found (see warm_opener); without, a plain warm line."""
    R = lead.get('research') or {}
    if R.get('brief') or R.get('measure') or R.get('videos'):
        op, src = warm_opener(lead); st = _topic(lead)
        return {'subject': (f'your {st.lower()} video' if st and not re.search(r'\d|\?', st) else 'your latest video'), 'body': best_body(lead, op), 'sources': src, 'from_research': True}
    return _template_plain(lead)
def _template_plain(lead):
    """no AI (Claude limit reached, offline...): still a ready-to-send email in your voice, with your exact closing.
    Long or messy titles are NOT quoted (that reads robotic): it just says 'your latest video'."""
    st = _short_title((lead.get('latest_video') or {}).get('title'))
    opener = f'Just watched your "{st}" video, really enjoyed it!' if st else 'Just watched your latest video, really enjoyed it!'
    return {'subject': st.lower() if st and len(st) < 30 else 'your latest video', 'body': best_body(lead, opener)}

def write_email(lead, mode='OPEN', extra='', engine='auto', style='ask'):
    """returns {'subject','body','engine','issues','warning','transcript'}"""
    if style == 'winner':
        W = winner_fields(lead)
        off = (lead.get('research') or {}).get('ai_off') or ''
        if W.get('skip') and off and (lead.get('research') or {}).get('captions'):   # their videos were read, Claude just wasn't there: not a reason to skip them
            return {'error': "No email written, because Claude wasn't available: " + re.sub(r'^claude: ', '', off).rstrip('. ') + '. Write it again when Claude is back, or type one thing you noticed', 'skip': False}
        if W.get('skip') and not (lead.get('research') or {}).get('captions') and 'YouTube was slow' in str((lead.get('research') or {}).get('note') or ''): return {'error': 'No email written: YouTube was too slow to give their captions. Try again in a few minutes', 'skip': False}
        if W.get('skip'): return {'error': 'Skip this lead: ' + W['skip'] + '. A made-up observation is worse than no email.', 'skip': True}
        d = winner_email(lead)
        if not d: return {'error': 'No research yet for this lead', 'skip': False}
        eng = (lead.get('research') or {}).get('engine') or 'template'
        d.update(engine='claude' if eng in ('claude', 'api') else 'template', research_engine=eng, check=winner_check(lead), sources=[], subjects=winner_subjects(lead), style='winner',
                 issues=check(d['subject'], d['body'], lead, 'winner'), warning=((lead.get('research') or {}).get('ai_off') or '') if eng == 'no-ai' else '', winner=W, paste_prompt=winner_paste_prompt(lead) if eng == 'no-ai' else '')
        return d
    if engine != 'template': lead_transcript(lead)
    prompt = seven_prompt(lead, extra) if style == 'seven' else build_prompt(lead, mode, extra, style); errs = []
    order = {'auto': ['claude'] + (['api'] if api_key() else []) + ['ollama'], 'claude': ['claude'], 'api': ['api'], 'ollama': ['ollama'], 'template': []}[engine]
    for e in order:
        try:
            d = _parse(ask_claude(prompt) if e == 'claude' else ask_api(prompt) if e == 'api' else ask_ollama(prompt))
            if d:
                d['body'] = fix(d['body']); d['subject'] = fix(d['subject'])
                if style == 'seven':
                    if d.get('first_name') and not lead.get('first_name'): lead = dict(lead, first_name=d['first_name'])
                    d['body'] = seven_body(lead, d['body']); d['subjects'] = [fix(str(x)) for x in (d.get('subjects') or []) if x][:3] or [d['subject']]
                    d['check'] = seven_check(lead, d)
                elif style in ('best', 'deep', 'insight'):   # Claude wrote only the opener: your greeting, picture and closing go around it
                    if d.get('first_name') and not lead.get('first_name'): lead = dict(lead, first_name=d['first_name'])
                    d['body'] = insight_body(lead, d['body'], fix(str(d.get('invite') or ''))) if style == 'insight' else best_body(lead, d['body'])
                    d['subjects'] = [fix(str(x)) for x in (d.get('subjects') or []) if x][:3] or [d['subject']]
                d.update(engine=e, issues=check(d['subject'], d['body'], lead, style), warning='; '.join(errs), transcript=bool(lead.get('transcript')), style=style); return d
            errs.append(e + ': unreadable reply')
        except Exception as x: errs.append(f'{e}: {x}')
    _ailog(f"{lead.get('title') or lead.get('channel_id')}: AI didn't write it, used the template. " + ('; '.join(errs) or 'no AI engine chosen'))
    if style == 'seven':
        d = seven_local(lead); d['check'] = seven_check(lead); d['paste_prompt'] = paste_prompt(lead)
        d.update(engine='template', issues=check(d['subject'], d['body'], lead, 'seven'), warning='; '.join(errs) or 'no AI engine chosen', style='seven'); return d
    d = template(lead)
    if style == 'insight' and d.get('from_research'):   # no AI: same warm opener, Josh's curious invite instead of your closing
        d['body'] = insight_body(lead, warm_opener(lead)[0], ''); d['subject'] = 'noticed something in your last upload'
        d.update(engine='template', issues=check(d['subject'], d['body'], lead, 'insight'), warning='; '.join(errs) or 'no AI engine chosen', style='insight'); return d
    d.update(engine='template', issues=check(d['subject'], d['body'], lead, 'deep' if d.get('from_research') else 'best'), warning='; '.join(errs) or 'no AI engine chosen', style='deep' if d.get('from_research') else 'best'); return d

def _ailog(msg):
    """logs/ai.log: why an email fell back to the no-AI template (Claude limit, not logged in, offline...)"""
    try:
        d = os.environ.get('SR_LOG_DIR') or os.path.join(HERE, 'logs'); os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'ai.log'), 'a', encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + msg[:600] + '\n')
    except Exception: pass

# ---------------- master-doc rule checker ----------------
BANNED = [(r'no pressure', '"no pressure" is banned'), (r'wishing you the best', '"wishing you the best" is banned'),
          (r'exactly the kind of thing I enjoy', 'banned phrase'), (r'flexible hours', 'never "flexible hours"'),
          (r"\bI'?m a (long-?form |professional )?(video )?editor\b|\bmy name is\b|\bI'?m Ritch\b|years of experience", 'no self-intro'),
          (r"\blove your content\b|\bgreat content\b|\byour videos are (good|great|awesome)\b|\bbig fan\b", 'generic praise, use one specific detail'),
          (r"\binterested in my services\b|\bvideo editing services\b", 'sounds like a sales email'),
          (r"\b(a )?(couple|few) (of )?(other )?(creators|channels|clients)\b", 'you have one client: say "a creator"'),
          (r"\bedit\w* (long-?form )?(educational|documentary|talking[- ]head|vlog|gaming|strategy[- ]gaming|commentary)\b[^.]{0,40}\bfor (a|one|another) (creator|client|channel)", 'keep your client vague: "I edit long-form videos for a creator"'),
          (r'\b\d+(\.\d+)?\s*%|\bgrew (a|the|my)\b|\b\d+k views\b|increase(d)? (your )?(views|retention)|maximi[sz]e retention', 'no outcome/view claims'),
          (r'^(best|cheers|thanks|regards)?,?\s*\n?\s*ritch\s*$', 'no sign-off (signature is automatic)')]
LIMITS = {'winner': (25, 80, 'Josh style: about 45 words, 3 sentences'), 'seven': (25, 80, '7-minute email under 80 words'), 'insight': (30, 95, 'insight only ~60-80 words'), 'best': (40, 120, 'best-of-both ~70-100 words'), 'deep': (70, 125, 'deep research ~100 words, under 120'), 'flick': (70, 160, 'Flick-style ~120 words'), 'ask': (25, 60, 'ask-first ~45 words'), 'proof': (30, 75, 'cold ~55, under ~70 words'), 'warm': (35, 95, 'warm email 50-90 words'),
          'dm': (12, 45, 'warm DM ~35 words'), 'followup': (3, 40, 'follow-up under 2 sentences')}
def fix(t):  # silent safe fixes
    return re.sub(r'\s*[\u2014\u2013]\s*', ', ', t or '').replace(' ,', ',')

def check(subject, body, lead=None, style='ask'):
    """Ritch's concise outreach system: length by message type, subject rules, banned phrases, one easy ask"""
    out = []; w = len(re.findall(r"\b\w[\w']*\b", body)); lo, hi, lab = LIMITS.get(style, LIMITS['proof'])
    if w > hi: out.append(f'too long ({w} words, {lab})')
    if w < lo: out.append(f'very short ({w} words, {lab})')
    if '\u2014' in body + subject: out.append('em-dash')
    if subject:
        if len(subject) > 60: out.append('subject over 60 chars')
        elif len(subject) > 45: out.append('subject over 45 chars (cuts off on mobile)')
        if style != 'flick' and re.fullmatch(r'\s*(application|inquiry|hello|hi|opportunity|collaboration|video editing services)\s*', subject, re.I): out.append('subject looks like spam')
        if style != 'flick' and ('!' in subject or re.search(r'[\U0001F300-\U0001FAFF]', subject)): out.append('no "!" or emojis in subject')
        if style in ('ask', 'proof') and re.search(r'[A-Z]{4,}', subject): out.append('no ALL CAPS in subject')
    body = re.sub(r'\[IMAGE\]', '', body)
    for rx, msg in BANNED:
        if style == 'flick' and msg in ('no self-intro',): continue   # "I'm a video editor" is part of the Flick template
        if re.search(rx, body, re.I | re.M): out.append(msg)
    links = re.findall(r'https?://\S+', body)
    if len(links) > 2: out.append(f'{len(links)} links (one, two max)')
    if style == 'proof' and not links: out.append('add one matching sample link')
    if style == 'ask' and links: out.append('ask-first has no links')
    if style == 'winner':
        if len(links) > (1 if 'PS. Portfolio:' in body else 0): out.append('no links in email 1 (the portfolio goes in follow-up 1)')
        if not body.rstrip().endswith(('Want to see what I mean?',)) and 'PS. Portfolio:' not in body: out.append('end with the ask: Want to see what I mean?')
        if re.search(r'\b\d{1,2}:\d{2}\b', body): out.append('no m:ss times in the email')
    if style in ('best', 'deep', 'insight', 'seven') and links: out.append('no links in a first cold email (send samples once they reply)')
    if style in ('insight', 'seven'):   # Josh: never pitch editing in the first message
        if re.search(r"\b(i'?m an? (video )?editor|i edit\b|my editing|send (you |over )?(a |an )?(quick |short )?(edit|sample)|15-20 second|hire me|work together)\b", body, re.I): out.append('insight only: no pitch, no offer of an edit')
        if body.count('?') > 1: out.append('one question only (the invite)')
        if style == 'seven' and re.search(r"\b(trial|free) (edit|sample|video)\b", body, re.I): out.append('no trial edit in a 7-minute email')
        if style == 'seven' and re.search(r'\b(3|three|9|nine) (most )?(popular|recent|oldest|newest|of your) |\b(checked|researched|analy[sz]ed|studied) (out )?(\w+ )?(of )?your (videos|channel)\b', body, re.I): out.append("don't say you checked their videos, show it")
    if style in ('ask', 'proof', 'best', 'deep', 'flick', 'insight', 'seven', 'winner'):   # course rules for cold emails
        if re.search(r'\$\s?\d|\b\d+\s?(usd|dollars|bucks)\b|\bmy rates?\b|\bper video\b', body, re.I): out.append('no price in a cold email (talk price once they reply)')
        if re.search(r"\b(available immediately|hope this isn'?t too much|sorry to bother|sorry for (the|this) (long )?email|i know you'?re (very |really )?busy|any chance you'?d|i'?d really appreciate (it|any)|please (consider|give me a chance)|desperate)\b", body, re.I):
            out.append('sounds needy (cut the apology / "available immediately")')
    if style == 'deep':
        if not deep_times() and re.search(r'\b\d{1,2}:\d{2}\b', body + ' ' + (subject or '')): out.append('timestamp in a deep research email (they are off in Setup)')
        if body.count('?') > 1: out.append('one question only (the ask)')
        if subject and re.search(r'\d|\?', subject): out.append('subject: no numbers or question mark')
        if re.search(r'\b(3|three|9|nine) (most )?(popular|recent|oldest|newest|of your) |\b(checked|researched|analy[sz]ed|studied) (out )?(\w+ )?(of )?your (videos|channel)\b', body, re.I): out.append("don't say you checked their videos, show it")
    if style in ('ask', 'proof', 'flick', 'best', 'deep', 'insight', 'seven', 'winner') and not re.search(r'\?|reply|👍|sure', body[-260:], re.I): out.append('end with one easy ask')
    if style == 'flick' and re.search(r'\{(name|niche|compliment|video)\}', body): out.append('a field is still empty')
    if lead and re.search(r'\bstart right away\b', body, re.I) and C.load_settings().get('capacity', 'OPEN') != 'OPEN':
        out.append('"start right away" only in OPEN mode')
    return out

# ---------------- selfie composite ----------------
def _coeffs(dst, src):
    """perspective coeffs mapping output(dst quad) -> input(src rect), pure python"""
    A, B = [], []
    for (x, y), (u, v) in zip(dst, src):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); B.append(u)
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y]); B.append(v)
    n = 8; M = [A[i] + [B[i]] for i in range(n)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c])); M[c], M[p] = M[p], M[c]
        for r in range(n):
            if r != c:
                f = M[r][c] / M[c][c]; M[r] = [a - f * b for a, b in zip(M[r], M[c])]
    return [M[i][n] / M[i][i] for i in range(n)]

FX_DEFAULT = {'brightness': 1.0, 'contrast': 0.95, 'saturation': 0.97, 'glow': 0.1, 'soft': 0.6, 'reflect': 0.06, 'match': 0.5, 'grain': 1.0, 'falloff': 0.7,
              'temp': 0.0, 'tint': 0.0, 'g_temp': 0.0, 'g_tint': 0.0, 'g_bright': 1.0, 'g_contrast': 1.0, 'g_sat': 1.0}

def source_urls(lead):
    """images you can put on the monitor. Real frames from the video first (they look like you're actually editing it),
    then YouTube's own stills, then the thumbnail."""
    vid = (lead.get('latest_video') or {}).get('video_id')
    if not vid: return []
    return ([{'id': f'frame{i}', 'label': lab, 'urls': [], 'frame': i} for i, lab in ((1, 'Frame: early'), (2, 'Frame: middle'), (3, 'Frame: late'))] +
            [{'id': f'hq{i}', 'label': 'Still ' + str(i), 'urls': [f'https://i.ytimg.com/vi/{vid}/maxres{i}.jpg', f'https://i.ytimg.com/vi/{vid}/sd{i}.jpg', f'https://i.ytimg.com/vi/{vid}/hq{i}.jpg']} for i in (1, 2, 3)] +
            [{'id': 'thumb', 'label': 'Thumbnail', 'urls': [f'https://i.ytimg.com/vi/{vid}/maxresdefault.jpg', f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg']}])

def _fetch(urls):
    for u in urls:
        try:
            b = urllib.request.urlopen(u, timeout=15).read()
            if len(b) > 2000: return b
        except Exception: pass
    return None

def _tool(name):
    """ffmpeg / yt-dlp: the copies in C:\\ZXP\\bin first, then anything on PATH"""
    import shutil
    for d in (os.path.join(os.path.dirname(HERE), 'bin'), HERE, os.path.join(C.DATA, 'bin')):
        for n in (name + '.exe', name):
            if os.path.isfile(os.path.join(d, n)): return os.path.join(d, n)
    return shutil.which(name)

def _crop_bars(b):
    """YouTube stills come letterboxed (black bars): cut them off so only the picture goes on your monitor"""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(b)).convert('RGB'); g = im.convert('L').point(lambda v: 255 if v > 18 else 0)
        box = g.getbbox()
        if box and (box[2] - box[0]) * (box[3] - box[1]) < im.width * im.height * 0.97 and (box[2] - box[0]) > im.width * 0.5:
            o = io.BytesIO(); im.crop(box).save(o, 'JPEG', quality=93); return o.getvalue()
    except Exception: pass
    return b

_STREAM = {}; _SFAIL = {}; _FBLOCK = {}; import threading as _th; _LOCKS = {}; _LK = _th.Lock()
from concurrent.futures import ThreadPoolExecutor as _TPE
_FRAME_POOL = _TPE(max_workers=6)   # frames for several leads grab side by side
def _vlock(vid):
    with _LK: return _LOCKS.setdefault(vid, _th.Lock())

def _stream(vid):
    """the video's direct stream link (+ length). yt-dlp is the slow bit (~3-5 s), so the answer is kept in memory AND on disk
    until YouTube's link expires: reopening a lead, or the app, skips it."""
    st = _STREAM.get(vid)
    if st and st[2] > time.time() + 120: return st
    if time.time() - _SFAIL.get(vid, 0) < 600: return None   # just failed: don't make every tile wait for it again
    with _vlock(vid):
        if time.time() - _SFAIL.get(vid, 0) < 600: return None
        st = _STREAM.get(vid)
        if st and st[2] > time.time() + 120: return st
        f = os.path.join(C.DATA, 'frames', vid + '.stream.json')
        try:
            d = json.load(open(f, encoding='utf-8'))
            if d['exp'] > time.time() + 120 and d.get('hdr') is not None: st = _STREAM[vid] = (d['dur'], d['url'], d['exp'], d['hdr']); return st
        except Exception: pass
        args = ['--no-warnings', '--no-playlist', '-f', 'bv*[height<=720][ext=mp4]/bv*[height<=720]/b[height<=720]/b/bv*/best',
                '--print', 'duration', '--print', 'urls', '--print', '%(http_headers)j', 'https://www.youtube.com/watch?v=' + vid]
        ls, errs = [], []
        for cmd in _ytdlp_cmds():
            try:
                p = subprocess.run(cmd + args, capture_output=True, text=True, timeout=60, creationflags=NOFLAGS)
                ls = [x.strip() for x in (p.stdout or '').splitlines() if x.strip() and not x.startswith('WARNING')]
                if len(ls) >= 2 and ls[1].startswith(('http', 'file:', '/')): break
                errs.append(f"{cmd[0]}: {(p.stderr or p.stdout or '').strip()[-400:]}"); ls = []
            except Exception as e: errs.append(f'{cmd[0]}: {e}')
        if len(ls) < 2:
            _flog(f'{vid}: no stream link\n  ' + '\n  '.join(errs)); _SFAIL[vid] = time.time(); return None
        try: dur = float(ls[0])
        except Exception: dur = 600.0
        url = ls[1].split('\n')[0]; m = re.search(r'[?&/]expire[=/](\d+)', url)
        try: hdr = json.loads(next(x for x in ls[2:] if x.startswith('{')))
        except Exception: hdr = {}
        exp = int(m.group(1)) if m else time.time() + 3 * 3600
        st = _STREAM[vid] = (dur, url, exp, hdr)
        try: C.write_text(f, json.dumps({'dur': dur, 'url': url, 'exp': exp, 'hdr': hdr}))
        except Exception: pass
        return st

def _noisy(t):
    """error text without the page-long YouTube links, keeping the part that says what went wrong"""
    t = re.sub(r'https?://\S+', '<link>', str(t or '')); t = re.sub(r'\s+', ' ', t).strip()
    return t[:500]

def _flog(msg):
    """frame problems go to SwipeReach\\logs\\frames.log so they can be fixed (YouTube changes things often)"""
    try:
        d = os.environ.get('SR_LOG_DIR') or os.path.join(HERE, 'logs'); os.makedirs(d, exist_ok=True); fp = os.path.join(d, 'frames.log')
        if os.path.exists(fp) and os.path.getsize(fp) > 400_000:   # keep it small: last ~100KB only
            t = open(fp, encoding='utf-8', errors='ignore').read()[-100_000:]; open(fp, 'w', encoding='utf-8').write(t)
        with open(fp, 'a', encoding='utf-8') as f: f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + msg[-600:] + '\n')
    except Exception: pass

# Since late 2025 YouTube only hands full-quality, readable video links to yt-dlp when it can run YouTube's JavaScript.
# Without a JS runtime (Deno, or Node 20+) links come back limited and the frame reads get 403 Forbidden.
_JS = {}
def _jsrt(yd=None):
    """extra yt-dlp args that point it at Deno (preferred) or Node. [] if neither is here, or this yt-dlp is too old for the flag."""
    if 'a' in _JS: return list(_JS['a'])
    a = []
    dn = _tool('deno'); nd = shutil.which('node')
    if dn: a = ['--js-runtimes', 'deno:' + dn]
    elif nd: a = ['--js-runtimes', 'node:' + nd]
    if a and yd:
        try:
            h = subprocess.run([yd, '--help'], capture_output=True, text=True, timeout=30, creationflags=NOFLAGS).stdout or ''
            if '--js-runtimes' not in h: a = []
        except Exception: pass
    _JS['a'] = a
    return list(a)

def js_helper_status():
    """for Setup: can YouTube frames work? (Deno/Node present)"""
    st = _JS.get('get') or {}
    return {'deno': bool(_tool('deno')), 'node': bool(shutil.which('node')), 'getting': st.get('state') == 'getting', 'error': st.get('error', '')}

def get_js_helper():
    """Setup > Video stills > Get helper: downloads Deno (official GitHub release, SHA-256 checked) next to yt-dlp. ~43 MB, runs in the background."""
    if _tool('deno'): return {'ok': True}
    if (_JS.get('get') or {}).get('state') == 'getting': return {'ok': True, 'getting': True}
    if os.name != 'nt': return {'error': 'Windows only'}
    _JS['get'] = {'state': 'getting'}
    def run():
        import zipfile, hashlib, tempfile
        try:
            base = 'https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip'
            ua = {'User-Agent': 'SwipeReach'}
            data = urllib.request.urlopen(urllib.request.Request(base, headers=ua), timeout=300).read()
            want = re.search(r'[0-9a-fA-F]{64}', urllib.request.urlopen(urllib.request.Request(base + '.sha256sum', headers=ua), timeout=60).read().decode('utf-8', 'ignore'))
            if not want or hashlib.sha256(data).hexdigest().lower() != want.group(0).lower(): raise RuntimeError('download check failed, try again')
            dest = os.path.join(os.path.dirname(HERE), 'bin')   # same places _tool() looks: C:\ZXP\bin, else the data folder
            try: os.makedirs(dest, exist_ok=True); open(os.path.join(dest, '.w'), 'w').close(); os.remove(os.path.join(dest, '.w'))
            except Exception: dest = os.path.join(C.DATA, 'bin'); os.makedirs(dest, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                tmp = os.path.join(dest, 'deno.exe.part'); open(tmp, 'wb').write(z.read('deno.exe')); os.replace(tmp, os.path.join(dest, 'deno.exe'))
            _JS.pop('a', None); _SFAIL.clear(); _FBLOCK.clear(); _JS['get'] = {'state': 'done'}
        except Exception as e:
            _JS['get'] = {'state': 'error', 'error': str(e)[:200]}
    _th.Thread(target=run, daemon=True).start()
    return {'ok': True, 'getting': True}

_YT_UPDATED = [False]
def _ytdlp_cmds():
    """yt-dlp breaks whenever YouTube changes: try the bundled exe, and if it fails, the always-current pip version
    (installed/updated automatically into the app's Python) and a self-updated exe"""
    import sys
    out = []; yd = _tool('yt-dlp')
    if yd: out.append([yd] + _jsrt(yd))
    def py():
        exe = sys.executable
        if exe.lower().endswith('pythonw.exe'): exe = exe[:-11] + 'python.exe'
        if not _YT_UPDATED[0] and not getattr(sys, 'frozen', False):   # update yt-dlp in the background (never makes you wait); the next try uses the fresh one
            _YT_UPDATED[0] = True
            def upd():
                try: subprocess.run([exe, '-m', 'pip', 'install', '-U', '-q', '--disable-pip-version-check', 'yt-dlp[default]'], capture_output=True, timeout=300, creationflags=NOFLAGS)
                except Exception: pass
                if yd:
                    try: subprocess.run([yd, '-U'], capture_output=True, timeout=120, creationflags=NOFLAGS)
                    except Exception: pass
                _SFAIL.clear()
            _th.Thread(target=upd, daemon=True).start()
        return [exe, '-m', 'yt_dlp'] + _jsrt()
    class Lazy(list):   # only installs/updates if the bundled exe actually failed
        def __iter__(self):
            yield from list.__iter__(self)
            try:
                import importlib.util
                if importlib.util.find_spec('yt_dlp'): yield py()
                else: py()   # not installed yet: start installing it in the background, don't wait
            except Exception: pass
    return Lazy(out)

def real_frame(lead, i=1):
    """a real 720p frame from their latest video (no download: ffmpeg jumps to the moment and decodes one keyframe).
    Skips black / blank moments (fades, title cards). Cached on disk so the editor and the email use the same frame."""
    vid = (lead.get('latest_video') or {}).get('video_id')
    if not vid: return None
    d = os.path.join(C.DATA, 'frames'); os.makedirs(d, exist_ok=True); out = _fpath(lead, i); mt = _moment_t(lead) if i == 1 else None
    if os.path.exists(out) and os.path.getsize(out) > 5000: return open(out, 'rb').read()
    ff = _tool('ffmpeg')
    if not ff: return None
    if time.time() - _FBLOCK.get(vid, 0) < 1800: return None   # YouTube just blocked this video: answer instantly instead of waiting minutes again
    st = _stream(vid)
    if not st: return None
    dur, url = st[0], st[1]; hdr = st[3] if len(st) > 3 else {}
    # YouTube refuses (403) a stream link requested without the same browser headers yt-dlp used to get it
    hargs = (['-user_agent', hdr['User-Agent']] if hdr.get('User-Agent') else []) + \
            (['-headers', ''.join(f'{k}: {v}\r\n' for k, v in hdr.items() if k != 'User-Agent')] if len(hdr) > 1 else [])
    if not url.startswith('http'): hargs = []
    from PIL import Image, ImageStat
    best = None; tmp = out + f'.{_th.get_ident()}.tmp.jpg'
    for k in range(4):   # try a few nearby moments, keep the first one with real picture in it
        t = (mt + 1 + k * 1.5) if mt is not None else max(5.0, dur * ({1: .22, 2: .48, 3: .72}.get(i, .4) + k * .04))
        r = subprocess.run([ff, '-hide_banner', '-loglevel', 'error'] + hargs + ['-ss', f'{t:.1f}', '-noaccurate_seek', '-skip_frame', 'nokey', '-i', url,
                            '-an', '-sn', '-dn', '-frames:v', '1', '-q:v', '2', '-y', tmp], capture_output=True, timeout=45, creationflags=NOFLAGS)
        if (r.returncode or not os.path.exists(tmp)) and k == 0:   # refused (403 / empty): one quick try letting yt-dlp fetch 2 seconds itself
            r = _frame_via_ytdlp(vid, t, tmp, ff) or r
        if r.returncode or not os.path.exists(tmp):
            _flog(f'{vid} frame {i}@{t:.0f}s: ffmpeg ' + _noisy((r.stderr or b'').decode('utf-8', 'ignore') if isinstance(r.stderr, bytes) else str(r.stderr or '')))
            if not best: _FBLOCK[vid] = time.time(); _STREAM.pop(vid, None)   # blocked: stop here (no more minute-long retries); other tiles answer instantly
            break
        im = Image.open(tmp).convert('L'); s_ = ImageStat.Stat(im); score = s_.stddev[0] + min(s_.mean[0], 90) / 3
        if not best or score > best[0]: best = (score, open(tmp, 'rb').read())
        if s_.mean[0] > 35 and s_.stddev[0] > 30: break
    try: os.remove(tmp)
    except Exception: pass
    if not best: return None
    b = _crop_bars(best[1]); open(out, 'wb').write(b); return b

def _frame_via_ytdlp(vid, t, out, ff):
    """fallback when YouTube blocks direct reads: yt-dlp downloads just 2 seconds around the moment (it handles YouTube's
    protections), then ffmpeg takes one frame from that tiny clip"""
    clip = out + '.clip.mp4'
    if time.time() - _FBLOCK.get(vid, 0) < 1800: return None
    for cmd in list(_ytdlp_cmds())[:1]:   # one quick try only
        try:
            p_ = subprocess.run(cmd + ['--no-warnings', '--no-playlist', '-f', 'bv*[height<=720][ext=mp4]/bv*[height<=720]/b[height<=720]/18/b',
                                  '--download-sections', f'*{t:.0f}-{t + 2:.0f}', '--ffmpeg-location', ff, '-o', clip, '--force-overwrites',
                                  'https://www.youtube.com/watch?v=' + vid], capture_output=True, text=True, timeout=30, creationflags=NOFLAGS)   # 2 s of video: a working read takes ~5-10 s; Dec 18 log: blocked reads hung 75 s and held up the next lead's frames
            if not (os.path.exists(clip) and os.path.getsize(clip) > 1000): _flog(f'{vid}: yt-dlp clip got nothing: ' + _noisy(p_.stderr or p_.stdout or ''))
            if os.path.exists(clip) and os.path.getsize(clip) > 1000:
                r = subprocess.run([ff, '-hide_banner', '-loglevel', 'error', '-i', clip, '-frames:v', '1', '-q:v', '2', '-y', out], capture_output=True, timeout=30, creationflags=NOFLAGS)
                try: os.remove(clip)
                except Exception: pass
                return r
        except Exception as e:
            _flog(f'{vid}: yt-dlp clip fallback ' + _noisy(str(e)))
            if 'timed out' in str(e): _FBLOCK[vid] = time.time()   # blocked for this video: YouTube's own stills are used, no more waiting
    return None

def prefetch_frames(lead):
    """grab all 3 frames for a lead in the background, side by side, so they're ready before you look"""
    if not (lead.get('latest_video') or {}).get('video_id'): return
    for i in (1, 2, 3): _FRAME_POOL.submit(lambda i=i: real_frame(lead, i))

def small_jpg(b, w=360):
    """tile-sized copy for the picker (a 720p frame is ~10x bigger than a tile needs)"""
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(b)).convert('RGB')
        if im.width > w: im = im.resize((w, int(im.height * w / im.width)), Image.LANCZOS)
        o = io.BytesIO(); im.save(o, 'JPEG', quality=82); return o.getvalue()
    except Exception: return b

def _moment_t(lead):
    """seconds of the research's best moment, if it's in their latest video (the email names it, so the picture shows it)"""
    W = lead.get('note_w') or {}   # one-line email about 3:10: the picture shows 3:10
    if W.get('recent_id') and W.get('recent_id') == (lead.get('latest_video') or {}).get('video_id') and isinstance(W.get('y'), int): return W['y']
    bm = ((lead.get('research') or {}).get('brief') or {}).get('best_moment') or {}
    if bm.get('video_id') and bm.get('video_id') == (lead.get('latest_video') or {}).get('video_id') and isinstance(bm.get('seconds'), int): return bm['seconds']
    return None
def _fpath(lead, i):
    vid = (lead.get('latest_video') or {}).get('video_id'); mt = _moment_t(lead) if i == 1 else None
    return os.path.join(C.DATA, 'frames', f'{vid}_{i}.jpg' if mt is None else f'{vid}_1m{mt}.jpg')
def frame_ready(lead, i=1):
    vid = (lead.get('latest_video') or {}).get('video_id')
    p = _fpath(lead, i)
    return bool(vid) and os.path.exists(p) and os.path.getsize(p) > 5000

_TB = {}
def thumb_bytes(lead, src='frame1', wait=False):
    """the picture for the screen/email. Instant: a real frame if it's already grabbed, otherwise YouTube's own still of the
    same moment right now (frame keeps grabbing in the background and replaces it when ready). wait=True blocks for the frame."""
    src = src or 'frame1'
    if str(src).startswith('file:'):
        try: return open(src[5:], 'rb').read()
        except Exception: return None
    S = source_urls(lead)
    near = 'hq' + src[5:] if src.startswith('frame') else ''   # same moment as YouTube's own still
    order = [x for x in S if x['id'] == src] + [x for x in S if x['id'] == near] + [x for x in S if x['id'] not in (src, near)]
    for s_ in order:
        if s_.get('frame'):
            if frame_ready(lead, s_['frame']) or wait:
                try: b = real_frame(lead, s_['frame'])
                except Exception: b = None
                if b: return b
            else: _FRAME_POOL.submit(real_frame, lead, s_['frame'])
            continue
        k = (s_['urls'][0] if s_['urls'] else '')
        b = _TB.get(k)
        if b is None:
            b = _fetch(s_['urls']); b = _crop_bars(b) if b and s_['id'] != 'thumb' else b
            if b: _TB[k] = b
        if b: return b
    lv = lead.get('latest_video') or {}
    return _fetch([lv['thumbnail']]) if lv.get('thumbnail') else None

def _grade(im, temp=0.0, tint=0.0, bright=1.0, contrast=1.0, sat=1.0):
    """colour grade: temperature (-1 cool/blue .. +1 warm/orange), tint (-1 green .. +1 magenta), then brightness/contrast/saturation"""
    from PIL import ImageEnhance
    temp, tint = float(temp or 0), float(tint or 0)
    if temp or tint:
        r, g, b = im.split()
        r = r.point(lambda v: min(255, int(v * (1 + 0.14 * temp + 0.03 * tint))))
        g = g.point(lambda v: min(255, int(v * (1 - 0.09 * tint + 0.02 * temp))))
        b = b.point(lambda v: min(255, int(v * (1 - 0.14 * temp + 0.03 * tint))))
        from PIL import Image as _I; im = _I.merge('RGB', (r, g, b))
    if float(bright) != 1: im = ImageEnhance.Brightness(im).enhance(float(bright))
    if float(contrast) != 1: im = ImageEnhance.Contrast(im).enhance(float(contrast))
    if float(sat) != 1: im = ImageEnhance.Color(im).enhance(float(sat))
    return im

def _camera_match(bg, warped, mask, quad, fx, stats=None, full=None):
    """make the pasted frame look PHOTOGRAPHED by the same camera instead of pasted on:
    1) colour + exposure pulled toward what the real screen looked like in your photo (white balance, brightness, contrast)
    2) the real screen's brightness falloff (viewing angle, panel unevenness) multiplied in
    3) the photo's own sensor grain added, so the screen isn't cleaner than everything around it"""
    import numpy as np
    from PIL import Image, ImageFilter
    B = np.asarray(bg, np.float32); W = np.asarray(warped, np.float32); M = np.asarray(mask, np.float32) / 255.0
    inside = M > 0.98
    if inside.sum() < 50: return warped
    a = float(fx.get('match', 0.5))
    if a > 0:
        # exposure: the real screen's brightness in your photo (not its colours: those belong to whatever was on it)
        lo, lw = B[inside].mean(), W[inside].mean() + 1e-3
        W = W * (1 + a * 0.5 * (lo / lw - 1))
        # camera white balance: the photo's overall tint (a cool camera makes screens look bluer, and so on)
        g = stats['mean'] if stats else B.reshape(-1, 3).mean(0); wb = g / (g.mean() + 1e-3)
        W = W * (1 + a * 0.6 * (wb - 1))[None, None, :]
    # brightness falloff across the real screen (very blurred luminance, so UI detail doesn't print through)
    r = max(4, int(max(full or bg.size) / 40))
    L = Image.fromarray(B.mean(2).astype(np.uint8)).filter(ImageFilter.GaussianBlur(r))
    Lm = np.asarray(Image.fromarray((M * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(r)), np.float32) / 255.0 + 1e-3
    Ln = np.asarray(L, np.float32) / Lm
    ref = Ln[inside].mean() + 1e-3
    fall = np.clip(Ln / ref, 0.8, 1.15) ** float(fx.get('falloff', 0.7))
    W = W * fall[..., None]
    # sensor grain measured from the photo itself
    if stats: sigma = stats['noise'] * float(fx.get('grain', 1.0))
    else:
        hp = B.mean(2) - np.asarray(Image.fromarray(B.mean(2).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2)), np.float32)
        sigma = float(np.median(np.abs(hp))) * 1.25 * float(fx.get('grain', 1.0))
    if sigma > 0.2: W = W + np.random.default_rng(7).normal(0, sigma, W.shape[:2])[..., None]
    return Image.fromarray(np.clip(W, 0, 255).astype(np.uint8))

_BASE = {}
def _base_img(path):
    """your desk photo, opened, turned the right way up and shrunk to 1600px ONCE (decoding a 12MP phone photo is the slow part)"""
    from PIL import Image, ImageOps
    k = (path, os.path.getmtime(path))
    if _BASE.get('k') != k:
        im = Image.open(path); im = ImageOps.exif_transpose(im).convert('RGB'); f = 1.0
        if im.width > 1600: f = 1600 / im.width; im = im.resize((1600, int(im.height * f)), Image.LANCZOS)
        import numpy as np
        from PIL import ImageFilter
        A = np.asarray(im, np.float32); Lg = A.mean(2)
        hp = Lg - np.asarray(Image.fromarray(Lg.astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2)), np.float32)
        _BASE.clear(); _BASE.update(k=k, im=im, f=f, stats={'mean': A.reshape(-1, 3).mean(0), 'noise': float(np.median(np.abs(hp))) * 1.25})
    return _BASE['im'].copy(), _BASE['f']

def keep_selfie(p):
    """check that the photo opens, then keep our own copy: moving or deleting the original later doesn't break the emails"""
    ensure('PIL'); from PIL import Image
    data = open(p, 'rb').read(); Image.open(io.BytesIO(data)).convert('RGB')   # a damaged file stops here, before anything is replaced
    q = os.path.join(C.DATA, 'my_selfie' + (os.path.splitext(p)[1].lower() or '.jpg'))
    if os.path.abspath(q) != os.path.abspath(p):
        with open(q + '.part', 'wb') as f: f.write(data)
        os.replace(q + '.part', q)
    return q
def selfie(lead, out_dir=None, params=None, preview_w=None):
    """your desk photo with their video on the monitor. params: quad (4 corners), src (frame1-3/hq1-3/thumb/file:path), fx sliders"""
    ensure('PIL'); from PIL import Image, ImageFilter, ImageEnhance, ImageChops
    S = C.load_settings(); base = S.get('selfie_path') or os.path.join(C.DATA, 'selfie.jpg')
    P = dict(lead.get('selfie_params') or {}, **(params or {}))
    if (P.get('mode') or S.get('img_mode') or 'frame') == 'frame':   # no selfie: just a clean frame from their video
        tb = thumb_bytes(lead, P.get('src') or 'frame1')
        if not tb: raise RuntimeError('Could not grab a frame from their video')
        im = Image.open(io.BytesIO(tb)).convert('RGB')
        if im.width > 1280: im = im.resize((1280, int(im.height * 1280 / im.width)), Image.LANCZOS)
        if preview_w and im.width > preview_w: im = im.resize((preview_w, int(im.height * preview_w / im.width)), Image.LANCZOS)
        out_dir = out_dir or os.path.join(C.DATA, 'selfies'); os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, re.sub(r'\W+', '_', lead.get('channel_id', 'x')) + '_frame' + ('_prev' if preview_w else '') + '.jpg'); im.save(p, quality=92)
        return p
    quad = P.get('quad') or S.get('monitor'); fx = {**FX_DEFAULT, **(S.get('selfie_fx') or {}), **(P.get('fx') or {})}
    if not os.path.exists(base): raise RuntimeError('No selfie yet: Setup > Your selfie')
    if not quad or len(quad) != 4: raise RuntimeError('Mark the 4 monitor corners first (Setup > Your selfie)')
    tb = thumb_bytes(lead, P.get('src') or 'frame1')
    if not tb: raise RuntimeError('Could not download that image from YouTube')
    import hashlib
    key = hashlib.md5(json.dumps([base, os.path.getmtime(base), quad, fx, P.get('src') or 'frame1', len(tb), preview_w], sort_keys=True, default=str).encode()).hexdigest()[:12]
    out_dir = out_dir or os.path.join(C.DATA, 'selfies'); os.makedirs(out_dir, exist_ok=True)
    cached = os.path.join(out_dir, re.sub(r'\W+', '_', lead.get('channel_id', 'x')) + '_' + key + '.jpg')
    if os.path.exists(cached): return cached   # same photo, corners, look and frame as last time: already made
    bg, bscale = _base_img(base); sh = Image.open(io.BytesIO(tb)).convert('RGB')
    pre = re.sub(r'\W+', '_', lead.get('channel_id', 'x')) + '_'
    try:   # keep only the latest few renders per lead
        old = sorted((os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.startswith(pre)), key=os.path.getmtime)[:-8]
        for f in old: os.remove(f)
    except Exception: pass
    quad = [(x * bscale, y * bscale) for x, y in quad]   # corners are saved on the full photo; we work on the 1600px copy
    q = [tuple(map(float, p)) for p in quad]
    if preview_w and bg.width > preview_w * 1.5:   # editor preview: work at screen size so it comes back in a blink
        f = preview_w * 1.5 / bg.width; bg = bg.resize((int(bg.width * f), int(bg.height * f)), Image.LANCZOS); q = [(x * f, y * f) for x, y in q]
    # shrink the frame to about the size it really covers in the photo first: a big sharp image squeezed into a small
    # screen looks crisper than the camera could ever capture (the #1 "this is edited" tell)
    side = max(((q[1][0] - q[0][0]) ** 2 + (q[1][1] - q[0][1]) ** 2) ** .5, ((q[2][0] - q[3][0]) ** 2 + (q[2][1] - q[3][1]) ** 2) ** .5)
    tw = int(max(64, min(sh.width, side * 1.15)))
    sh = sh.resize((tw, max(36, int(sh.height * tw / sh.width))), Image.LANCZOS)
    sh = ImageEnhance.Brightness(sh).enhance(float(fx['brightness']))
    sh = ImageEnhance.Contrast(sh).enhance(float(fx['contrast']))
    sh = ImageEnhance.Color(sh).enhance(float(fx['saturation']))
    sh = _grade(sh, fx.get('temp', 0), fx.get('tint', 0))   # the screen image on its own
    # only the area around the screen is worked on (blur, glow, grain): ~10x less work than the whole photo
    full = bg; FW, FH = full.size; big = max(FW, FH)
    pad = int(big / 50 * 2.5) + 6
    xs, ys = [p[0] for p in q], [p[1] for p in q]
    box = (max(0, int(min(xs)) - pad), max(0, int(min(ys)) - pad), min(FW, int(max(xs)) + pad), min(FH, int(max(ys)) + pad))
    bg = full.crop(box); qc = [(x - box[0], y - box[1]) for x, y in q]
    w, h = sh.size
    co = _coeffs(qc, [(0, 0), (w, 0), (w, h), (0, h)])
    warped = sh.transform(bg.size, Image.PERSPECTIVE, co, Image.BICUBIC)
    scale = big / 1500.0   # blur/feather sized to the photo, so the sliders mean the same on any camera
    if float(fx['soft']) > 0: warped = warped.filter(ImageFilter.GaussianBlur(float(fx['soft']) * scale))
    mask = Image.new('L', (w, h), 255).transform(bg.size, Image.PERSPECTIVE, co, Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.6 * scale + 0.3))
    try: warped = _camera_match(bg, warped, mask, qc, fx, _BASE.get('stats'), (FW, FH))
    except Exception as e: print('camera match skipped:', e)
    if float(fx['reflect']) > 0:   # keep a bit of the real screen (reflections, glare) showing through
        warped = Image.blend(warped, bg, float(fx['reflect']))
    if float(fx['glow']) > 0:      # light spilling from the screen
        glow = warped.filter(ImageFilter.GaussianBlur(big / 60))
        gm = mask.filter(ImageFilter.GaussianBlur(big / 50)).point(lambda v: int(v * float(fx['glow'])))
        bg = Image.composite(ImageChops.screen(bg, glow), bg, gm)
    bg.paste(warped, (0, 0), mask)
    full.paste(bg, box[:2]); bg = full
    bg = _grade(bg, fx.get('g_temp', 0), fx.get('g_tint', 0), fx.get('g_bright', 1), fx.get('g_contrast', 1), fx.get('g_sat', 1))   # whole photo: selfie + screen together
    if preview_w and bg.width > preview_w: bg = bg.resize((preview_w, int(bg.height * preview_w / bg.width)), Image.LANCZOS)
    bg.save(cached, quality=88, optimize=False); return cached

# ---------------- Flick-style email (fields + template) ----------------
FLICK_SUBJECTS = ['An opportunity for you', 'An opportunity for you 👀', 'An opportunity for you, {name}', '{name}, an opportunity for you']
FLICK_TEMPLATE = """Hey {name},

I've been looking for an extra person to help with the following... and I noticed you're going at it within the {niche} niche.

I like {compliment}, especially in your recent video about {video}:

[IMAGE]

I'd love to help you make videos like this hit even harder (and save you time in the process).

I'm a video editor, and there's some specific stuff in this video I can see would work really well with my editing. Would you mind me sending over a 15-20 second edit, showing how it would look on your video?

Just reply with a "sure!" and I'll send a video of me and the edit.

(But only if you're open to a good editor who'll actually help with your channel 😉)"""

def template_text():
    t = _doc('email_template.txt')
    return t if '{compliment}' in t else FLICK_TEMPLATE

def fill(fields, template=None):
    f = {k: (fields.get(k) or '').strip() for k in ('name', 'niche', 'compliment', 'video')}
    body = (template or template_text())
    if not f['name']: body = body.replace('Hey {name},', 'Hey,').replace(', {name}', '').replace('{name}, ', '')
    for k, v in f.items(): body = body.replace('{' + k + '}', v)
    return body

def subject_for(fields, i=0):
    n = (fields.get('name') or '').strip(); opts = [x for x in FLICK_SUBJECTS if n or '{name}' not in x]
    return opts[i % len(opts)].replace('{name}', n)

FIELD_RULES = ("Write the 4 fields for Ritch's outreach email template (Flick Edits style). Give 3 different options for each, best first.\n"
  "- name: the owner's real first name only if the evidence is solid (see FIRST NAME rules), else \"\" for all 3.\n"
  "- niche: short lowercase phrase for what the channel is about, as a viewer would say it: 'golf coaching', 'vibe coding and ai tools', 'souls-like lore'. 2-5 words. Fits 'going at it within the ___ niche'.\n"
  "- compliment: a genuine, specific habit or strength from their videos, starting with 'your' or 'how you': 'your honesty about the prompts you use', "
  "'how you break a swing down into one simple fix', 'how you leave little gaps so kids can shout along'. It should read like genuine admiration, never a description. Base it on the transcript if given. 4-12 words, lowercase, no exclamation marks, never generic ('your content', 'your videos').\n"
  "- video: what their latest video is about in plain lowercase words (not the clickbait title): 'vibe coding an animated app with claude', 'fixing a slice with one grip change'. 4-12 words. Fits 'your recent video about ___'.\n"
  "No em-dashes. Never invent anything not supported by the facts.\n")

def write_fields(lead, engine='auto'):
    """3 suggestions for each field (Claude), with a no-AI fallback"""
    if engine != 'template': lead_transcript(lead)
    lv = lead.get('latest_video') or {}
    facts = {'channel': lead.get('title'), 'niche_hint': lead.get('niche'), 'about': (lead.get('about') or '')[:1200], 'email': lead.get('email'),
             'latest_video_title': lv.get('title'), 'recent_video_titles': lead.get('video_titles') or [],
             'latest_video_transcript_excerpt': lead.get('transcript') or '(not available)', 'first_name_set_by_ritch': lead.get('first_name') or ''}
    prompt = (VOICE + FIELD_RULES + NAME_RULES + "Facts:\n" + json.dumps(facts, ensure_ascii=False, indent=1) +
              '\nReply ONLY with JSON: {"name": ["","",""], "niche": ["","",""], "compliment": ["","",""], "video": ["","",""]}')
    errs = []
    for e in ({'auto': ['claude', 'ollama'], 'claude': ['claude'], 'ollama': ['ollama']}.get(engine) or []):
        try:
            m = re.search(r'\{.*\}', ask_claude(prompt) if e == 'claude' else ask_ollama(prompt), re.S)
            d = json.loads(m.group(0)); out = {}
            for k in ('name', 'niche', 'compliment', 'video'):
                v = d.get(k) or []; v = [v] if isinstance(v, str) else v
                out[k] = [fix(str(x)).strip().rstrip('.!') for x in v][:3] or ['']
            if lead.get('first_name'): out['name'] = [lead['first_name']] + [x for x in out['name'] if x != lead['first_name']][:2]
            return {'fields': out, 'engine': e, 'transcript': bool(lead.get('transcript')), 'warning': '; '.join(errs)}
        except Exception as x: errs.append(f'{e}: {x}')
    title = re.sub(r'[^\w\s\'-]', '', lv.get('title') or 'your latest video').strip().lower()
    return {'fields': {'name': [lead.get('first_name') or ''], 'niche': [(lead.get('niche') or 'your').lower()],
                       'compliment': ['how clearly you explain things', 'how easy you make it to follow along', 'your no-fluff style'],
                       'video': [title]}, 'engine': 'template', 'warning': '; '.join(errs)}

def pic_name(lead):
    """'image.jpg': the same plain name Gmail gives any picture you paste in. A name built from their video title reads as
    auto-generated; 'noname' (no name at all) reads as odd. The ordinary default is the least noticeable."""
    return 'image.jpg'

def email_file(lead):
    """the email-sized picture (under ~95KB) saved as a file, made from the cached render: instant after the first time"""
    p = selfie(lead); out = os.path.join(os.path.dirname(p), 'email_' + os.path.basename(p))
    if not os.path.exists(out): open(out, 'wb').write(email_jpg(p))
    return out

def copy_image(path):
    """put the picture on the Windows clipboard so you can paste it into Gmail with Ctrl+V.
    Done in-process through the Windows clipboard API (instant); PowerShell only as a fallback."""
    if os.name != 'nt': raise RuntimeError('clipboard images need Windows')
    try:
        import ctypes
        from ctypes import wintypes
        from PIL import Image
        o = io.BytesIO(); Image.open(path).convert('RGB').save(o, 'BMP'); dib = o.getvalue()[14:]   # BMP minus its file header = CF_DIB
        k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
        k32.GlobalAlloc.restype = wintypes.HGLOBAL; k32.GlobalLock.restype = ctypes.c_void_p; k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        for _ in range(10):
            if u32.OpenClipboard(None): break
            time.sleep(0.05)
        else: raise RuntimeError('clipboard busy')
        try:
            u32.EmptyClipboard()
            h = k32.GlobalAlloc(0x0002, len(dib)); ptr = k32.GlobalLock(h); ctypes.memmove(ptr, dib, len(dib)); k32.GlobalUnlock(h)
            if not u32.SetClipboardData(8, h): raise RuntimeError('SetClipboardData failed')   # 8 = CF_DIB
        finally: u32.CloseClipboard()
        return
    except Exception: pass
    ps = f"Add-Type -AssemblyName System.Windows.Forms,System.Drawing; [System.Windows.Forms.Clipboard]::SetImage([System.Drawing.Image]::FromFile('{path.replace(chr(39), chr(39)*2)}'))"
    subprocess.run(['powershell', '-NoProfile', '-STA', '-Command', ps], capture_output=True, timeout=30, creationflags=NOFLAGS)

# ---------------- Gmail drafts ----------------
SCOPES = ['https://www.googleapis.com/auth/gmail.compose', 'https://www.googleapis.com/auth/gmail.readonly']
_GM = {}
def gmail():
    """Gmail connection. The login (credentials) is kept in memory so each click skips reading + refreshing the token;
    the light service wrapper is made fresh per call because it isn't safe to share between threads"""
    cr = _GM.get('cr')
    if cr and cr.valid:
        from googleapiclient.discovery import build
        return build('gmail', 'v1', credentials=cr, cache_discovery=False)
    return _gmail_build()

def _gmail_build():
    ensure('google_auth_oauthlib', 'googleapiclient', 'google.oauth2')
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
        from googleapiclient.discovery import build
    except (ImportError, AttributeError):
        ok, err = fix_google()
        raise RuntimeError('Updated your Google libraries so they match. Close SwipeReach and open it again, then click Connect Gmail.' if ok else 'Google libraries need updating and it failed: ' + err)
    tok = os.path.join(C.DATA, 'gmail_token.json'); cs = os.path.join(C.DATA, 'gmail_client.json')
    cr = Credentials.from_authorized_user_file(tok, SCOPES) if os.path.exists(tok) else None
    if not cr or not cr.valid:
        if cr and cr.expired and cr.refresh_token:
            try: cr.refresh(Request())
            except Exception as e:
                if not re.search(r'(?i)invalid_grant|expired|revoked|unauthori[sz]ed|invalid_client', str(e)):
                    raise RuntimeError("Couldn't reach Google to refresh Gmail (internet?): " + str(e)[:120])
                cr = None
        if cr and cr.valid: pass
        else:
            if not os.path.exists(cs): raise RuntimeError('Gmail not set up: put your Google OAuth client file at ' + cs)
            if not _GM.get('interactive'):   # never pop a Google login from a background check (it would wait forever and block Check Gmail)
                _GM['okc'] = (False, time.time())
                raise RuntimeError('Gmail is signed out: click Reconnect Gmail at the top of SwipeReach')
            cr = InstalledAppFlow.from_client_secrets_file(cs, SCOPES).run_local_server(port=0, timeout_seconds=300)
        C.write_text(tok, cr.to_json())   # all-or-nothing: a cut-off token file meant signing in to Gmail again
    _GM['cr'] = cr; _GM['okc'] = (True, time.time())
    return build('gmail', 'v1', credentials=cr, cache_discovery=False)

def gmail_ok():
    """True / False (signed out) / None (unknown: no internet). Never opens a browser. Cached 10 min."""
    if not os.path.exists(os.path.join(C.DATA, 'gmail_token.json')): return False
    c = _GM.get('okc')
    if c and time.time() - c[1] < 600: return c[0]
    try: _gmail_build(); return True
    except Exception as e:
        if 'signed out' in str(e): return False
        return None

_EJ = {}
def email_jpg(path, limit=95_000):
    k = (path, os.path.getmtime(path))
    if k not in _EJ:
        if len(_EJ) > 50: _EJ.clear()
        _EJ[k] = _email_jpg(path, limit)
    return _EJ[k]

def _email_jpg(path, limit=95_000):
    """the picture as it goes in the email: 960px wide (sharp on phones and retina, shown at 480px) and under ~95KB,
    the size deliverability guides recommend for one inline image in a cold email"""
    from PIL import Image
    im = Image.open(path).convert('RGB')
    if im.width > 960: im = im.resize((960, int(im.height * 960 / im.width)), Image.LANCZOS)
    for q in (82, 76, 70, 64, 58, 52):
        o = io.BytesIO(); im.save(o, 'JPEG', quality=q, optimize=True, progressive=True)
        if o.tell() <= limit: break
        if q == 64 and im.width > 760: im = im.resize((760, int(im.height * 760 / im.width)), Image.LANCZOS)
    return o.getvalue()

def one_image(body):
    """[IMAGE] always on a line of its own and only once, however it was typed: otherwise the word itself would go out in the email"""
    parts = re.split(r'(?i)\s*\[\s*image\s*\]\s*', body or '')
    if len(parts) < 2: return body or ''
    return (parts[0] + '\n\n[IMAGE]\n\n' + '\n\n'.join(x for x in parts[1:] if x.strip())).strip()

def _mime(to, subject, body, img=None, thread_hdr=None, alt='a moment from your latest video', fname='video.jpg', sig=''):
    """plain + HTML email; the picture sits INLINE under the first lines (the 'visual hook'), not as an attachment.
    sig = your Gmail signature HTML, added at the bottom exactly like Gmail does (div class gmail_signature)"""
    from email.message import EmailMessage
    from email.utils import make_msgid
    import html as H
    m = EmailMessage(); m['To'] = to; m['Subject'] = subject
    if thread_hdr: m['In-Reply-To'] = m['References'] = thread_hdr
    body = one_image(body)
    plain = re.sub(r'\n*\[IMAGE\]\n*', '\n\n', body).strip()
    if sig:
        st = re.sub(r'(?i)<br\s*/?>|</(p|div)>', '\n', sig); st = H.unescape(re.sub(r'<[^>]+>', '', st)).strip()
        if st: plain += '\n\n' + re.sub(r'\n{3,}', '\n\n', st)
    m.set_content(plain)
    if img or sig:
        cid = make_msgid(domain='swipereach') if img else None
        paras = [p for p in re.split(r'\n\s*\n', body.strip()) if p.strip()]
        lnk = lambda t: re.sub(r'(https?://\S+)', r'<a href="\1">\1</a>', H.escape(t)).replace('\n', '<br>')
        k = next((i for i, p in enumerate(paras) if p.strip() == '[IMAGE]'), None)   # picture exactly where the template says
        if k is not None: paras.pop(k)
        else: k = min(2, len(paras))   # greeting + detail line, then the picture
        pic = f'<p><img src="cid:{cid[1:-1]}" alt="{H.escape(alt)}" width="480" style="max-width:480px;width:100%;border-radius:8px"></p>' if img else ''
        htm = ''.join(f'<p>{lnk(p)}</p>' for p in paras[:k]) + pic + ''.join(f'<p>{lnk(p)}</p>' for p in paras[k:])
        if sig: htm += f'<br><div dir="ltr" class="gmail_signature">{sig}</div>'
        m.add_alternative(f'<div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5">{htm}</div>', subtype='html')
        if img: m.get_payload()[1].add_related(email_jpg(img), maintype='image', subtype='jpeg', cid=cid, filename=fname, disposition='inline')
    return base64.urlsafe_b64encode(m.as_bytes()).decode()

_SIG = {}
def signature(svc=None):
    """your Gmail signature (Settings > Signature). Gmail only adds it when YOU press Compose, never to drafts made by an app,
    so we add the exact same one ourselves. Read once and kept."""
    mine = (C.load_settings().get('signature_html') or '').strip()
    if mine: return '' if mine == '-' else mine   # the one you pasted in Setup wins ('-' = no signature)
    if 'html' in _SIG and time.time() - _SIG['t'] < 3600: return _SIG['html']
    html = ''
    try:
        svc = svc or gmail(); me = _me(svc)
        sa = svc.users().settings().sendAs().list(userId='me').execute().get('sendAs', [])
        a = next((x for x in sa if (x.get('sendAsEmail') or '').lower() == me), None) or next((x for x in sa if x.get('isDefault')), None) or {}
        html = a.get('signature') or ''
    except Exception: html = _SIG.get('html', '')
    _SIG.update(html=html, t=time.time()); return html

def make_draft(lead, subject, body, img=None, draft_id=None):
    """one draft per lead: opening it again UPDATES the same Gmail draft instead of piling up copies in Drafts"""
    if not lead.get('email'): raise RuntimeError('This lead has no email yet')
    svc = gmail()
    msg = {'raw': _mime(lead['email'], subject, body, img, alt=('your video on my screen' if _img_mode(lead) == 'selfie' else 'a moment from your latest video'),
                        fname=pic_name(lead), sig=signature(svc))}
    d = None
    if draft_id:
        try: d = svc.users().drafts().update(userId='me', id=draft_id, body={'id': draft_id, 'message': msg}).execute()
        except Exception: d = None   # you deleted or sent it: make a fresh one
    if d is None: d = svc.users().drafts().create(userId='me', body={'message': msg}).execute()
    return {'draft_id': d['id'], 'thread_id': d['message'].get('threadId'), 'message_id': d['message']['id']}

# ---------------- follow-ups (Malice 1-2-2) ----------------
STAGE_A = [1, 2, 2]   # days after previous touch
import random
FU_VARIANTS = {   # Ritch's own follow-ups (stage A, no reply yet: 3 max, 1-2-2 days). Main wording first, one light variation so it never reads templated.
 'ask': [   # cold ask-first: they were asked "can I send a 20-second edit?"
   [lambda n: "Bumping this up in case it got buried", lambda n: "Bumping this up in case it got buried"],
   [lambda n: "Happy to just send the 20-second edit over if that's easier, just say the word", lambda n: "If it's easier, I can just send the 20-second edit over so you can see what I mean"],
   [lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch", lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch"]],
 'proof': [   # cold with a sample link
   [lambda n: "Bumping this up in case it got buried", lambda n: "Bumping this up in case it got buried"],
   [lambda n: "Happy to do a quick 20-second edit of one of your videos if that makes it an easier call", lambda n: "If it helps, I can do a quick 20-second edit of one of your videos first so you can see the style"],
   [lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch", lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch"]],
 'dm': [   # Discord / X / job-site chat: casual, lowercase, no "emails"
   [lambda n: "bumping this up in case it got buried", lambda n: "bumping this up in case it got buried"],
   [lambda n: "happy to start with a quick trial if that makes it an easier call", lambda n: "happy to start with a quick trial on a short section if that makes it easier"],
   [lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch", lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch"]],
 'warm': [   # job posts / they were hiring
   [lambda n: "Bumping this up in case it got buried", lambda n: "Bumping this up in case it got buried"],
   [lambda n: "Happy to start with a quick trial if that makes it an easier call", lambda n: "Happy to start with a quick trial on a short section if that makes it an easier call"],
   [lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch", lambda n: "One last note, if the timing works out down the line, feel free to reach out anytime!\n\n- Ritch"]],
}
FU_STYLE = {'flick': 'ask', 'best': 'ask', 'deep': 'ask', 'insight': 'ask'}   # both offered a 15-20 second edit, so the ask-first follow-ups fit
def winner_fu(i, lead):
    """the locked follow-ups (Malice cadence: next day, then every 2 days, 3 max, same thread): portfolio in the first one"""
    lead = lead or {}; n = called(lead.get('first_name')); W = winner_fields(lead); link = portfolio_link(lead)
    if i == 0: return f"Just bumping this up in case it got buried{', ' + n if n else ''}." + (f" Portfolio if you want context first: {link}" if link else '')
    if i == 1: return f'Happy to just send the 20 seconds of "{_subj_title(W.get("recent_title"))}" so you can see it, no call needed.' if W.get('recent_title') else 'Happy to just send the 20 second version so you can see it, no call needed.'
    return "If the timing works out down the line, feel free to reach out anytime. Genuinely think this could be a good fit."
def fu_text(i, name='', style='ask', lead=None):
    if style == 'winner': return winner_fu(i, lead)
    if style in ('best', 'deep') and lead and situation(lead)['awareness'].startswith('hiring'): style = 'warm'   # that email asked "still looking?"
    style = FU_STYLE.get(style, style)
    t = random.choice(FU_VARIANTS.get(style, FU_VARIANTS['ask'])[min(i, 2)])(name if i == 0 else '')
    nl = fu_new_line(lead) if i == 1 and style in ('ask', 'proof', 'warm') else ''
    return (nl + '\n\n' + t) if nl else t

def fu_new_line(lead):
    """the course: every follow-up adds something new. Follow-up 2 opens with a fresh compliment about a DIFFERENT video,
    written during the deep research (never 'just following up')"""
    b = ((lead or {}).get('research') or {}).get('brief') or {}
    s = re.sub(r'\s+', ' ', str(b.get('followup_line') or '')).strip()
    if not s or len(s) > 220 or re.search(r'\b(edit|editing|editor)\b', s, re.I): return ''
    return fix(s)
FU_TEXT = [lambda n, i=i: fu_text(i, n) for i in range(3)]

def due(lead, now=None):
    """returns follow-up index due (0..2) or None"""
    now = now or datetime.now(timezone.utc); o = lead.get('outreach') or {}
    if lead.get('status') not in ('contacted', 'followup') or not o.get('sent_at'): return None
    n = len(o.get('followups', []))
    if n >= len(STAGE_A): return None
    try: last = datetime.fromisoformat(str(o['followups'][-1] if n else o['sent_at']).replace('Z', '+00:00'))
    except (ValueError, TypeError): return None   # one damaged date must not break the home screen (state() counts due follow-ups over every lead)
    if last.tzinfo is None: last = last.replace(tzinfo=timezone.utc)
    return n if now - last >= timedelta(days=STAGE_A[n]) - timedelta(hours=2) else None

# Stage B (they replied, then went quiet) and C (you gave a price, then quiet): up to 5, 1-2-2-2-2 days, never skip the stage
STAGE_BC = [1, 2, 2, 2, 2]
BC_VARIANTS = {
 'replied': [lambda n: "just checking in on this?", lambda n: "does that work for you?", lambda n: f"{n}?" if n else "any thoughts on this?",
             lambda n: "checking in on this, if now's not a good time, all good, just let me know", lambda n: "still keen to help with this whenever you're ready, anything you need from me?"],
 'pitched': [lambda n: "just checking if that works for you?", lambda n: "let me know if that rate works or not, happy to discuss",
             lambda n: "are you still looking to get this video done?", lambda n: f"{n}?" if n else "any thoughts on the rate?", lambda n: "no worries if the timing's off, just let me know either way"]}
def bc_text(stage, i, name=''):
    return BC_VARIANTS['pitched' if stage == 'pitched' else 'replied'][min(i, 4)](name or '')

_SR = {}
def inbound_threads(days=14):
    """conversations someone wrote to you in lately (one list call per 500 mails): finds the reply that comes weeks after the last follow-up"""
    svc = gmail(); out, tok = set(), None
    for _ in range(20):
        r = svc.users().messages().list(userId='me', q=f'-in:sent -in:drafts -in:spam -in:trash newer_than:{days}d', maxResults=500, pageToken=tok).execute()
        out.update(m['threadId'] for m in r.get('messages', []) if m.get('threadId')); tok = r.get('nextPageToken')
        if not tok: break
    return out
_IN = {}   # message id -> their address ('' = automatic, or yours): each mail is looked at once
def wrote_lately(days=4, known=()):
    """addresses that sent you a mail in a conversation the app doesn't follow. Someone who answers in a new email was only noticed when their
    next follow-up came up, up to two days later"""
    svc = gmail(); me = _me(svc); ids = []
    r = svc.users().messages().list(userId='me', q=f'-in:sent -in:drafts -in:spam -in:trash newer_than:{days}d', maxResults=300).execute()
    ids = [m['id'] for m in r.get('messages', []) if m.get('threadId') not in known]; new = [i for i in ids if i not in _IN]
    def cb(rid, m, exc):
        if exc is not None or not m: return
        f = next((h['value'] for h in (m.get('payload') or {}).get('headers', []) if h['name'].lower() == 'from'), ''); a = re.findall(r'[\w.+\'-]+@[\w.-]+\w', f)
        _IN[rid] = '' if is_mine(m, me) or is_auto(m) or not a else a[-1].lower()
    for k in range(0, len(new), 50):
        b = svc.new_batch_http_request(callback=cb)
        for i in new[k:k + 50]: b.add(svc.users().messages().get(userId='me', id=i, format='metadata', metadataHeaders=AUTO_HDRS), request_id=i)
        b.execute()
    return {_IN[i] for i in ids if _IN.get(i)}
def sent_recipients(days=90):
    """everyone you've emailed from Gmail in the last ~3 months, in a handful of calls (one list + batched header reads).
    Lets Check Gmail look up only the leads you actually emailed, instead of searching Gmail once per lead (2000 leads = minutes)."""
    if _SR.get('t') and time.time() - _SR['t'] < 120: return _SR['set']
    svc = gmail(); ids, tok = [], None
    while len(ids) < 2000:
        r = svc.users().messages().list(userId='me', q=f'in:sent newer_than:{days}d', maxResults=500, pageToken=tok).execute()
        ids += [m['id'] for m in r.get('messages', [])]; tok = r.get('nextPageToken')
        if not tok: break
    out = set()
    def cb(_id, resp, err):
        if err or not resp: return
        for h in resp.get('payload', {}).get('headers', []):
            if h['name'].lower() in ('to', 'cc', 'bcc'): out.update(e.lower() for e in re.findall(r'[\w.+-]+@[\w-]+\.[\w.-]+', h['value']))
    if not hasattr(svc, 'new_batch_http_request'):
        for mid in ids: cb(mid, svc.users().messages().get(userId='me', id=mid, format='metadata', metadataHeaders=['To', 'Cc', 'Bcc']).execute(), None)
        _SR.update(t=time.time(), set=out); return out
    for i in range(0, len(ids), 90):
        b = svc.new_batch_http_request(callback=cb)
        for mid in ids[i:i + 90]: b.add(svc.users().messages().get(userId='me', id=mid, format='metadata', metadataHeaders=['To', 'Cc', 'Bcc']))
        b.execute()
    _SR.update(t=time.time(), set=out); return out

def find_sent_thread(email):
    """the newest email YOU sent to this address (sent from Gmail yourself, not through the app) -> (thread_id, sent_time, subject)"""
    if not email: return None
    svc = gmail()
    r = svc.users().messages().list(userId='me', q=f'in:sent to:{email}', maxResults=5).execute().get('messages', [])
    if not r: return None
    oldest = None
    for m in r:   # the thread of the most recent sent message; its first message is your initial email
        full = svc.users().messages().get(userId='me', id=m['id'], format='metadata', metadataHeaders=['Subject']).execute()
        t = datetime.fromtimestamp(int(full.get('internalDate', 0)) / 1000, timezone.utc)
        subj = next((h['value'] for h in full['payload']['headers'] if h['name'] == 'Subject'), '')
        if oldest is None or t > oldest[1]: oldest = (full['threadId'], t, subj)
    if not oldest: return None
    # read the whole conversation: your first email, follow-ups you already sent, and whether they replied
    me = svc.users().getProfile(userId='me').execute()['emailAddress'].lower()
    th = svc.users().threads().get(userId='me', id=oldest[0], format='metadata', metadataHeaders=AUTO_HDRS).execute()
    ts = lambda m: datetime.fromtimestamp(int(m.get('internalDate', 0)) / 1000, timezone.utc)
    msgs = [m for m in th['messages'] if 'DRAFT' not in m.get('labelIds', [])]
    frm = lambda m: next((h['value'] for h in m['payload']['headers'] if h['name'] == 'From'), '').lower()
    mine = [ts(m) for m in msgs if is_mine(m, me)]; theirs = [m for m in msgs if not is_mine(m, me) and not is_auto(m)]
    first = msgs[0] if msgs else None
    subj = next((h['value'] for h in (first or {}).get('payload', {}).get('headers', []) if h['name'] == 'Subject'), oldest[2])
    return {'thread_id': oldest[0], 'sent_at': (mine[0] if mine else oldest[1]).isoformat(), 'subject': subj,
            'followups': [t.isoformat() for t in mine[1:]], 'replied': bool(theirs)}

AUTO_FROM = re.compile(r'(?i)mailer-daemon|postmaster|no-?reply|noreply|do-not-reply|notifications?@|(?:^|[<+.\-])bounces?[+@\-]')   # not "Bounce Studio <hi@bouncestudio.com>"
AUTO_SUBJ = re.compile(r'(?i)^(automatic reply|auto[- ]?reply|out of (the )?office|ooo\b|delivery status notification|undeliverable|mail delivery (failed|subsystem)|returned mail|delivery (has )?failed|autoreply)')
AUTO_HDRS = ['From', 'Subject', 'Auto-Submitted', 'X-Autoreply', 'X-Autorespond', 'Precedence']
def is_auto(m):
    """an automatic message (out of office, "thanks, we'll get back to you", bounce): never a reply. Many autoresponders keep "Re: <your subject>",
    so the subject alone missed them and they counted as a reply (follow-ups stopped for someone who never answered)"""
    h = {x['name'].lower(): x['value'] for x in (m.get('payload') or {}).get('headers', [])}
    if AUTO_FROM.search(h.get('from', '')) or AUTO_SUBJ.search(re.sub(r'(?i)^((re|fwd?|aw|sv)\s*:\s*)+', '', h.get('subject', ''))): return True
    a = h.get('auto-submitted', '').strip().lower()
    if a and a != 'no': return True
    if 'x-autoreply' in h or 'x-autorespond' in h: return True
    return h.get('precedence', '').strip().lower() in ('auto_reply', 'bulk', 'junk')
def is_mine(m, me):
    """a message you sent: Gmail labels it SENT whatever address it went out from. Matching only your main address in From took your own
    emails for their replies when Gmail sends from another "Send mail as" address (status Replied the moment you send)"""
    if 'SENT' in (m.get('labelIds') or []): return True
    return bool(me) and me in next((h['value'] for h in (m.get('payload') or {}).get('headers', []) if h['name'] == 'From'), '').lower()
_ME = {}
def _me(svc):
    if 'e' not in _ME: _ME['e'] = svc.users().getProfile(userId='me').execute()['emailAddress'].lower()
    return _ME['e']

_TC = {}   # thread id -> (time, thread) filled by prefetch_threads, used once by thread_info
def prefetch_threads(ids):
    """Check Gmail speed-up: fetch many threads in Gmail batch requests (50 per round trip) instead of one call each.
    Any thread that fails here is simply fetched the normal way later."""
    ids = [i for i in dict.fromkeys(ids) if i]
    if len(ids) < 2: return 0
    svc = gmail(); _me(svc); got = [0]
    def cb(rid, resp, exc):
        if exc is None and resp: _TC[rid] = (time.time(), resp); got[0] += 1
    for k in range(0, len(ids), 50):
        b = svc.new_batch_http_request(callback=cb)
        for i in ids[k:k + 50]: b.add(svc.users().threads().get(userId='me', id=i, format='metadata', metadataHeaders=AUTO_HDRS), request_id=i)
        b.execute()
    return got[0]

def thread_info(lead):
    """the real state of this lead's Gmail thread: your sent messages (with real send times), their real replies,
    bounces and auto-replies (out of office) ignored, drafts waiting"""
    o = lead.get('outreach') or {}
    c = _TC.pop(o['thread_id'], None)
    if c and time.time() - c[0] < 120 and 'e' in _ME: t = c[1]; me = _ME['e']
    else:
        svc = gmail(); me = _me(svc)
        t = svc.users().threads().get(userId='me', id=o['thread_id'], format='metadata', metadataHeaders=AUTO_HDRS).execute()
    hdr = lambda m, k: next((h['value'] for h in m.get('payload', {}).get('headers', []) if h['name'] == k), '')
    late = lambda m: re.search(r'(?i)\(delay|delayed|still (being )?(trying|retried)|\bwarning\b', hdr(m, 'Subject'))   # "Delivery Status Notification (Delay)": Gmail is still trying, the address may be fine
    bounced = any(not late(m) and (re.search(r'(?i)mailer-daemon|postmaster', hdr(m, 'From')) or re.search(r'(?i)delivery status notification|undeliverable|delivery (has )?failed|address not found', hdr(m, 'Subject')))
                  for m in t['messages'])
    msgs = [m for m in t['messages'] if 'DRAFT' not in m.get('labelIds', [])
            and not (not is_mine(m, me) and is_auto(m))]
    has_draft = any('DRAFT' in m.get('labelIds', []) for m in t['messages'])
    ts = lambda m: datetime.fromtimestamp(int(m.get('internalDate', 0)) / 1000, timezone.utc)
    dts = [ts(m) for m in t['messages'] if 'DRAFT' in m.get('labelIds', []) and m.get('internalDate')]
    mine = [ts(m) for m in msgs if is_mine(m, me)]
    theirs = [ts(m) for m in msgs if not is_mine(m, me)]
    if not msgs: return {'has_draft': has_draft, 'last_me': True, 'last_t': None, 'their_last_t': None, 'mine': [], 'theirs': [], 'bounced': bounced}
    return {'has_draft': has_draft, 'draft_t': max(dts) if dts else None, 'last_me': is_mine(msgs[-1], me), 'last_t': ts(msgs[-1]),
            'their_last_t': theirs[-1] if theirs else None, 'mine': mine, 'theirs': theirs, 'bounced': bounced}

_EL = {}
def elsewhere(lead, every=0):
    """they answered with a new email (or changed the subject, so Gmail made a new conversation): the thread itself shows nothing and a
    "just bumping this up" went to someone who had answered. -> the thread id of their newest real email since yours, or None"""
    e, o = (lead.get('email') or '').strip().lower(), lead.get('outreach') or {}; k = lead.get('channel_id')
    if not e or not o.get('sent_at') or time.time() - _EL.get(k, 0) < every: return None
    svc = gmail(); at = datetime.fromisoformat(str(o['sent_at']).replace('Z', '+00:00')); at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    r = svc.users().messages().list(userId='me', q=f'from:{e} -in:sent -in:drafts -in:spam -in:trash after:{int(at.timestamp())}', maxResults=10).execute().get('messages', [])
    _EL[k] = time.time(); me = _me(svc)
    for x in r:
        if x.get('threadId') == o.get('thread_id'): continue
        m = svc.users().messages().get(userId='me', id=x['id'], format='metadata', metadataHeaders=AUTO_HDRS + ['List-Unsubscribe']).execute()
        if is_mine(m, me) or is_auto(m) or any(h['name'].lower() == 'list-unsubscribe' for h in (m.get('payload') or {}).get('headers', [])): continue   # their newsletter is not an answer
        return x['threadId']
    return None
def answer_to(msgs, me, default):
    """who to write to in this conversation: whoever wrote back last (their other address, their assistant), else the address you emailed"""
    for m in reversed(msgs):
        if 'DRAFT' in m.get('labelIds', []) or is_mine(m, me) or is_auto(m): continue
        h = {x['name'].lower(): x['value'] for x in (m.get('payload') or {}).get('headers', [])}
        for v in (h.get('reply-to'), h.get('from')):   # "Mia, assistant <team@x.com>"
            a = re.findall(r'<([^<>\s]+@[^<>\s]+\.[^<>\s]+)>', v or '') or re.findall(r'^\s*([^<>\s,]+@[^<>\s,]+\.[^<>\s,]+)\s*$', v or '')
            if a: return a[-1]
        return default
    return default
def followup_draft(lead, i, text=None, draft_id=None):
    """a draft in this lead's conversation; draft_id = write it over that one (an outdated nudge)"""
    o = lead['outreach']; svc = gmail()
    t = svc.users().threads().get(userId='me', id=o['thread_id'], format='metadata', metadataHeaders=['Message-ID', 'Reply-To'] + AUTO_HDRS).execute()
    last = ([m for m in t['messages'] if 'DRAFT' not in m.get('labelIds', [])] or t['messages'])[-1]   # not another draft: an answer must hang under a mail they have
    hdrs = {h['name']: h['value'] for h in last['payload']['headers']}
    subj = hdrs.get('Subject', o.get('subject', '')); subj = subj if subj.lower().startswith('re:') else 'Re: ' + subj
    raw = _mime(answer_to(t['messages'], _me(svc), lead['email']), subj, text or fu_text(i, called(lead.get('first_name')), o.get('style') or 'ask', lead), None, hdrs.get('Message-ID'))
    msg = {'message': {'raw': raw, 'threadId': o['thread_id']}}
    if draft_id:
        try: return svc.users().drafts().update(userId='me', id=draft_id, body=dict(msg, id=draft_id)).execute()['id']
        except Exception: pass   # sent or deleted meanwhile
    return svc.users().drafts().create(userId='me', body=msg).execute()['id']

def check_thread(lead):
    """'replied' if anyone other than me wrote in the thread, 'sent' if my draft went out, else 'draft'"""
    svc = gmail(); o = lead.get('outreach') or {}
    me = svc.users().getProfile(userId='me').execute()['emailAddress'].lower()
    t = svc.users().threads().get(userId='me', id=o['thread_id'], format='metadata', metadataHeaders=AUTO_HDRS + ['Date']).execute()
    st = 'draft'; has_draft = any('DRAFT' in m.get('labelIds', []) for m in t['messages'])   # all of them: a reply drafted after theirs was missed
    for m in t['messages']:
        if 'DRAFT' in m.get('labelIds', []): has_draft = True; continue
        if not is_mine(m, me):
            if is_auto(m): continue   # out of office / bounce: not a reply
            return 'replied', has_draft
        st = 'sent'
    return st, has_draft

# ---------------- warm: job posts (YTJobs / Discord paste) ----------------
def triage_job(text, mode='OPEN', engine='auto'):
    prompt = (_master() + "\n\n=====\nTASK A+B for ONE pasted job post (YTJobs or Discord). CAPACITY MODE: " + mode +
        ".\n\n===== RITCH'S CONCISE OUTREACH SYSTEM =====\n" + _rules() + "\n=====\n"
        + VOICE + "Apply hard exclusions, workload filter, rate sanity check and staleness. If it fits, also write the application using the WARM formulas above "
        "(email 50-90 words, ~120 only if they asked numbered questions; Discord/DM ~35 words, no subject) "
        "(email or DM depending on where it was posted).\nToday is " + time.strftime('%A %d %B %Y') + ": work out from that how old the post is.\nPost:\n<<<\n" + text[:8000] + "\n>>>\n"
        'Reply ONLY with JSON: {"verdict":"APPLY|MAYBE|SKIP","why":"one or two lines","rate":"effective hourly or TBD",'
        '"contact":"email/discord handle/where to reply if visible, else empty","subject":"","body":""}')
    errs = []
    for e in ({'auto': ['claude', 'ollama'], 'claude': ['claude'], 'ollama': ['ollama']}.get(engine) or []):
        try:
            m = re.search(r'\{.*\}', ask_claude(prompt) if e == 'claude' else ask_ollama(prompt), re.S)
            d = json.loads(m.group(0)); d['body'] = fix(str(d.get('body') or '')); d['subject'] = fix(str(d.get('subject') or ''))
            v = re.match(r'\W*(APPLY|MAYBE|SKIP)\b', str(d.get('verdict') or '').upper()); d['verdict'] = v.group(1) if v else '?'   # 'Skip - shorts only' said "Couldn't check this one"
            d['engine'] = e; d['issues'] = check(d.get('subject') or '', d['body'], None, 'warm' if d.get('subject') else 'dm') if d['body'] else []; return d
        except Exception as x: errs.append(f'{e}: {x}')
    return {'verdict': '?', 'why': 'No AI available: ' + '; '.join(errs), 'body': '', 'subject': '', 'engine': 'none', 'issues': []}

def extract_contacts(text):
    text = str(text or '')   # "tom (at) tomcooks (dot) com" and "tom at gmail dot com" are how people hide their address from bots
    plain = re.sub(r'(?i)\s*[\[({<]\s*at\s*[\])}>]\s*', '@', re.sub(r'(?i)\s*[\[({<]\s*dot\s*[\])}>]\s*', '.', text))
    plain = re.sub(r'(?i)\b([\w.+-]+)\s+at\s+(gmail|outlook|hotmail|yahoo|icloud|proton(?:mail)?)(?:\s+dot\s+|\.)(com|me)\b', r'\1@\2.\3', plain)
    em = list({x.lower(): x for x in re.findall(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', plain)}.values()); em.sort(key=str.lower)   # "mail me at a@b.com." kept the full stop: an address that bounces
    yt = sorted(set(re.findall(r'(?:youtube\.com/(?:@[\w.-]*\w|channel/[\w-]+|c/[\w.-]+)|youtu\.be/[\w-]+)', text)))
    dc = sorted(set(re.findall(r'(?:discord(?:app)?\.com/users/\d+|(?<![\w./-])@[\w.]{1,31}\w(?:#\d{4})?|(?<![\w@.#])[\w.]{2,32}#\d{4}(?!\w))', text)))
    dc += [x for x in re.findall(r"(?i)\bdiscord(?: (?:name|user(?:name)?|tag|id|handle))?(?: is)?\s*[:=-]\s*([a-z0-9_.]{2,31}[a-z0-9_])(?![\w@/:#])", text) if x.lower() not in ('dm', 'me', 'or', 'yes', 'the', 'only', 'https', 'http', 'send', 'message') and '@' + x not in dc]
    dc = [x for x in dc if x.lower() not in ('@everyone', '@here')]   # that's the whole server, not a person
    fm = sorted(set(u.rstrip('.,)') for u in re.findall(r'(?i)https?://(?:forms\.gle|docs\.google\.com/forms|(?:[\w-]+\.)?typeform\.com|tally\.so|airtable\.com|(?:form\.)?jotform\.com|(?:[\w-]+\.)?fillout\.com)/[^\s)>\]"\']+', text)))
    return {'emails': em, 'youtube': yt, 'discord': dc, 'forms': fm}
