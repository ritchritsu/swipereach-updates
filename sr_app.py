"""SwipeReach Studio - desktop app (pywebview). Start with Start_SwipeReach.bat"""
import sys, os
FROZEN = getattr(sys, 'frozen', False)
if FROZEN and len(sys.argv) > 1 and sys.argv[1] in ('-m', '-c'): sys.exit(0)   # the installed .exe was asked to run "python -m pip ..." / "python -c": never open another window
def _only_one(k, u, find, last_error, sleep, tries=40):
    """one SwipeReach at a time, however it was started (two of them write the same leads file and both draft the follow-ups).
    Already open: show that window. Still closing: wait for it. Returns the lock, or None = don't start"""
    for _ in range(tries):
        h = k.CreateMutexW(None, False, 'SwipeReachStudioSingle')
        if last_error() != 183: return h or True
        if h: k.CloseHandle(h)
        w = find()
        if w:
            if u.IsIconic(w): u.ShowWindow(w, 9)
            u.SetForegroundWindow(w); return None
        sleep(0.25)
    u.MessageBoxW(None, 'SwipeReach is still running in the background. Restart the PC, or end it in Task Manager, then open it again.', 'SwipeReach', 0x40); return None
if __name__ == '__main__' and os.name == 'nt':
    try:
        import ctypes, time as _t
        from ctypes import wintypes as _w
        _k = ctypes.WinDLL('kernel32', use_last_error=True); _u = ctypes.WinDLL('user32')
        _k.CreateMutexW.restype = _w.HANDLE; _k.CreateMutexW.argtypes = [_w.LPVOID, _w.BOOL, _w.LPCWSTR]; _k.CloseHandle.argtypes = [_w.HANDLE]
        _EN = ctypes.WINFUNCTYPE(_w.BOOL, _w.HWND, _w.LPARAM); _u.EnumWindows.argtypes = [_EN, _w.LPARAM]; _u.GetWindowTextW.argtypes = [_w.HWND, _w.LPWSTR, ctypes.c_int]
        def _find():
            import re; got = []
            def cb(w, _):
                b = ctypes.create_unicode_buffer(80); _u.GetWindowTextW(w, b, 80)
                if _u.IsWindowVisible(w) and re.fullmatch(r'SwipeReach Studio( \(build \d+\))?', b.value): got.append(w)
                return True
            _u.EnumWindows(_EN(cb), 0); return got[0] if got else None
        for _f in (_u.IsIconic, _u.SetForegroundWindow, _u.IsWindowVisible): _f.argtypes = [_w.HWND]
        _u.ShowWindow.argtypes = [_w.HWND, ctypes.c_int]
        _mx = _only_one(_k, _u, _find, ctypes.get_last_error, _t.sleep)
    except Exception: _mx = True   # never keep the app from opening because of this check
    if _mx is None: sys.exit(0)
for _n in ('stdout', 'stderr'):
    if getattr(sys, _n, None) is None: setattr(sys, _n, open(os.devnull, 'w', encoding='utf-8'))
import json, time, re, threading, shutil, urllib.request, webbrowser, logging, traceback
import sr_core as C, sr_compose as X, sr_sheet as SH, base64
import sr_boost as BO
import sr_research as RS
import webview
HERE = os.path.dirname(os.path.abspath(__file__))
os.makedirs(C.DATA, exist_ok=True)
import logging.handlers
try:   # capped: 2 MB x 2 files, so the log never grows forever
    _lh = logging.handlers.RotatingFileHandler(os.path.join(C.DATA, 'swipereach.log'), maxBytes=2_000_000, backupCount=1, encoding='utf-8')
    logging.basicConfig(handlers=[_lh], level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
except Exception:
    logging.basicConfig(filename=os.path.join(C.DATA, 'swipereach.log'), level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('sr')
WIN = None
API = None
def _OPEN():   # pywebview 5/6 renamed this
    fd = getattr(webview, 'FileDialog', None)
    return fd.OPEN if fd is not None else getattr(webview, 'OPEN_DIALOG', 10)

def _saving(err):
    if err: log.error('leads not saved: %s', err); push('error', 'Your changes can\'t be saved right now: ' + ('your disk is full. Free up some space.' if re.search(r'(?i)no space|Errno 28|WinError 112|disk full', err) else 'another program is using the file.') + ' SwipeReach keeps them and tries again every 5 seconds, so leave it open')
    else: push('notice', 'Everything is saved again')
C.ON_SAVE[0] = _saving
_PQ = []; _PL = threading.Lock(); _PT = [None]
def push(kind, data):
    """events for the page are queued and sent together 5x a second: a fast search makes hundreds per second, and sending
    each one to the window separately would make the search wait on the screen"""
    try: item = '[%s,%s]' % (json.dumps(kind), json.dumps(data, ensure_ascii=False))
    except Exception: return
    with _PL:
        _PQ.append(item)
        if _PT[0] is None or not _PT[0].is_alive():
            _PT[0] = threading.Thread(target=_push_loop, daemon=True); _PT[0].start()
def _push_loop():
    while True:
        time.sleep(0.2)
        with _PL:
            batch = _PQ[:]; _PQ.clear()
        if not batch: continue
        try: WIN.evaluate_js('SR.many([%s])' % ','.join(batch))
        except Exception: pass

_TIDY = ('fix_emails_v2', 'fix_emails_v4', 'fix_names_v4', 'fix_names_v2', 'fix_drafts_v4', 'fix_fit_v2')   # the one-time clean-ups in _preload
WHATSNEW = 28   # bump when the What's new panel gets new items: it shows once per bump

_LOOK_LK = threading.Lock(); _LOOK_Q = set()
def stay_awake(on):
    """a long search stopped halfway because Windows put the PC to sleep. While a search runs (and only on mains power) the PC stays on; the screen may still turn off.
    Windows ties this to the calling thread, so the search's own thread switches it on and off"""
    try:
        import ctypes
        k = ctypes.windll.kernel32
        if on:
            st = (ctypes.c_ubyte * 12)()   # first byte: 0 = on battery
            if k.GetSystemPowerStatus(ctypes.byref(st)) and st[0] == 0: return False
        k.SetThreadExecutionState(ctypes.c_uint(0x80000001 if on else 0x80000000)); return True
    except Exception: return False   # not Windows

class Api:
    def __init__(self): self.run = None
    def look(self):
        """the first thing the window asks for: your colours, and whether a one-time clean-up runs now. Reads only the small settings file, so it answers while the leads are still loading"""
        S = C.load_settings(); return {'theme': S.get('theme') or '', 'layout': S.get('layout') or '', 'tidy': os.path.exists(C.LEADS_FILE) and not all(S.get(k) for k in _TIDY)}
    def state(self):
        S = C.load_settings(); L = C.leads_ro()
        counts = {}
        for l in L: counts[l.get('status', 'new')] = counts.get(l.get('status', 'new'), 0) + 1
        groups = {m: {g: {n: len(C.ALL_NICHES.get(n, q)) for n, q in ns.items()} for g, ns in gs.items()} for m, gs in C.NICHES.items()}
        due = sum(1 for l in L if X.due(l) is not None)
        try: due += sum(1 for d in self.dm_followups() if d.get('due'))
        except Exception: pass
        return {'settings': S, 'groups': groups, 'best': C.best_niches(L), 'counts': counts, 'total': len(L), 'due': due, 'running': bool(self.run)}
    def setup_status(self, fresh=False):
        S = C.load_settings(); cs = X.claude_status(True) if fresh else X.claude_status()
        ol = False
        try: urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=0.6); ol = True
        except Exception: pass
        return {'claude': cs, 'model': X.CLAUDE_MODEL, 'selfie': bool(S.get('selfie_path') and os.path.exists(S['selfie_path'])),
                'monitor': bool(S.get('monitor') and len(S['monitor']) == 4),
                'theme': S.get('theme', 'classic'), 'layout': S.get('layout', 'sidebar'), 'gmail_client': os.path.exists(os.path.join(C.DATA, 'gmail_client.json')), 'gmail_token': os.path.exists(os.path.join(C.DATA, 'gmail_token.json')), 'gmail_ok': X.gmail_ok(), 'js': X.js_helper_status(), 'write_ahead': S.get('write_ahead') is not False, 'deep_times': bool(S.get('deep_times')), 'have_client': S.get('have_client', True) is not False, 'api_key': bool(X.api_key()), 'api_key_hint': ('…' + X.api_key()[-4:]) if X.api_key() else '', 'whatsnew': WHATSNEW, 'whatsnew_seen': int(S.get('whatsnew_seen') or 0), 'researched': any(l.get('research') for l in C.leads_ro()),
                'ollama': ol, 'capacity': S.get('capacity', 'OPEN'), 'gmail_account': S.get('gmail_account') or X._ME.get('e') or ''}
    def whatsnew_seen(self, v=None):
        S = C.load_settings(); S['whatsnew_seen'] = int(v or WHATSNEW); C.save_settings(S); return True
    def sample_sent(self, cid, on=True):
        """you sent them the free 15-20 s edit: the next step is a short call, then the price"""
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        by_dm = str(cid).startswith('m-') and not (l.get('outreach') or {}).get('thread_id')   # Gmail never tells us they were answered
        self._save(cid, sample_sent=bool(on), sample_sent_at=(C._now().isoformat() if on else None), **({'answered': True} if on and by_dm else {})); return {'ok': True}
    def i_answered(self, cid):
        """you answered someone outside Gmail (Discord, X, a job site)"""
        if not self._lead(cid): return {'error': "That lead isn't in your list any more"}
        self._save(cid, answered=True); return {'ok': True}
    def health(self):
        """Setup > Check everything: every engine and sign-in at once, each with what it means and the one fix"""
        out = []
        def add(name, ok, msg, fix=''): out.append({'name': name, 'ok': ok, 'msg': msg, 'fix': fix})
        try:
            cs = X.claude_status(True)
            if not cs.get('installed'): add('Claude (your Pro plan)', False, 'Not installed', 'install')
            elif cs.get('ok'):
                try: X.ask_claude('Reply with just: OK', timeout=60, light=True, probe=True); add('Claude (your Pro plan)', True, 'Signed in and answering')
                except Exception as e: add('Claude (your Pro plan)', False, str(e)[:160], 'signin' if X.signin_needed() else '')
            else: add('Claude (your Pro plan)', False, 'Signed out', 'signin')
        except Exception as e: add('Claude (your Pro plan)', False, str(e)[:160])
        if X.api_key():
            r = self.test_api(); add('Backup API key', bool(r.get('ok')), 'Works' if r.get('ok') else r.get('error', ''), '' if r.get('ok') else 'apikey')
        else: add('Backup API key', None, 'Not set (optional). Without it, emails fall back to no-AI ones built from the research.', 'apikey')
        try:
            g = X.gmail_ok(); add('Gmail', bool(g), 'Connected' if g else 'Signed out: drafts and reply checks are paused', '' if g else 'gmail')
        except Exception as e: add('Gmail', False, str(e)[:160], 'gmail')
        q = self.quota()
        if q.get('error'): add('YouTube', False, q['error'][:160])
        else:
            k = (q.get('keys') or [{}])[q.get('active', 0) if q.get('active', 0) < len(q.get('keys') or []) else 0]
            left = (k.get('quota') or 0) - (k.get('used') or 0)
            add('YouTube', left > 500, f"{max(left, 0):,} quota units left today" + (f", resets in {q['resets_in_min'] // 60} h" if q.get('resets_in_min') else ''))
        j = X.js_helper_status(); add('Real video stills', bool(j.get('deno') or j.get('node')), 'Ready' if (j.get('deno') or j.get('node')) else 'Helper missing: emails use YouTube preview pictures', '' if (j.get('deno') or j.get('node')) else 'js')
        return out
    def set_api_key(self, k):
        S = C.load_settings(); S['anthropic_key'] = (k or '').strip(); C.save_settings(S); return True
    def test_api(self):
        try: t = X.ask_api('Reply with just: OK', timeout=60, light=True); return {'ok': True, 'reply': (t or '').strip()[:40]}
        except Exception as e: return {'error': str(e)}
    def set_layout(self, t):
        S = C.load_settings(); S['layout'] = str(t)[:20]; C.save_settings(S); return True
    def set_theme(self, t):
        S = C.load_settings(); S['theme'] = str(t)[:20]; C.save_settings(S); return True
    def set_have_client(self, on):
        S = C.load_settings(); S['have_client'] = bool(on); C.save_settings(S); return True
    def set_deep_times(self, on):
        S = C.load_settings(); S['deep_times'] = bool(on); C.save_settings(S); return True
    def set_write_ahead(self, on):
        S = C.load_settings(); S['write_ahead'] = bool(on); C.save_settings(S); return True
    def get_js_helper(self):
        try: return X.get_js_helper()
        except Exception as e: return {'error': str(e)}
    def install_claude(self):
        try: return X.install_claude()
        except Exception as e: return {'error': str(e)}
    def import_gmail_client(self):
        r = WIN.create_file_dialog(_OPEN(), file_types=('Google OAuth client (*.json)',))
        if not r: return None
        p = r[0] if isinstance(r, (list, tuple)) else r
        try:
            d = json.load(open(p, encoding='utf-8'))
            if 'installed' not in d and 'web' not in d: return {'error': 'That is not the Gmail login file from Google Cloud. Its name usually starts with client_secret and ends with .json'}
            shutil.copy(p, os.path.join(C.DATA, 'gmail_client.json')); return {'ok': True}
        except Exception as e: return {'error': str(e)}
    def connect_gmail(self):
        try:
            X._GM['interactive'] = True; X._GM.pop('cr', None); X._GM.pop('okc', None); X.gmail(); return {'ok': True}
        except Exception as e: return {'error': str(e)}
        finally: X._GM['interactive'] = False
    def find(self, mode, niches, custom, settings, growing=False):
        if growing: mode = 'growing'
        if self.run: return {'error': 'A search is already running'}
        S = C.load_settings(); S.update({k: v for k, v in (settings or {}).items() if v not in (None, '')}); C.save_settings(S)
        self.run = C.Run(push); C.SEARCHING[0] = 1
        def go():
            try:
                stay_awake(True); C.ls()   # loads the YouTube engine (first time takes a few seconds)
                t0 = time.time(); found = self.run.find(mode, niches or [], [q for q in (custom or '').splitlines() if q.strip()], S)
                if time.time() - t0 > 600: BO.notify('Search finished', f"{len(found or [])} new leads found. Open SwipeReach > Leads > Today.")
            except Exception as e:
                log.error(traceback.format_exc()); push('error', str(e))
                self._broke()
            finally: stay_awake(False); self.run = None; C.SEARCHING[0] = 0; self._after_run()
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def _broke(self):
        """the search hit an error: keep what it found, stop its helpers, and say so (it used to say you stopped it)"""
        try: self.run.stop = True; getattr(self.run, 'save_rest', lambda: None)()
        except Exception as e: log.warning('broken search: %s', e)
        push('done', {'checked': 0, 'found': 0, 'failed': True})
    def _after_run(self):
        try: L = C.ls(); L.save_daily_quota(L.API_QUOTA_USED, L.key_quota_used, L.search_calls_used, force=True)
        except Exception: pass
        push('quota', self.quota())
    def quota(self):
        """today's YouTube usage on the same keys/counters as old SwipeReach"""
        try:
            L = C.ls(); idx = int(getattr(L, 'SETTINGS', {}).get('active_key_index', getattr(L, 'ACTIVE_KEY_INDEX', 0)) or 0)
            keys = [{'label': c.get('label'), 'quota': L.get_key_quota(i), 'used': (L.key_quota_used[i] if i < len(L.key_quota_used) else 0),
                     'search_cap': L.get_search_cap(i), 'searches': (L.search_calls_used[i] if i < len(L.search_calls_used) else 0)} for i, c in enumerate(L.API_KEY_CONFIGS)]
            q = {'active': idx, 'keys': keys}; self._log_usage(q)
            return {'active': idx, 'keys': keys, 'resets_in_min': L._quota_reset_minutes_left() if hasattr(L, '_quota_reset_minutes_left') else None}
        except Exception as e: return {'error': str(e)}
    # ---- YouTube quota grant: when it ends, when to reapply, and a usage history to quote in the renewal form ----
    GRANT_DEFAULT = {'start': '2026-10-22', 'months': 6}
    _last_log = {}
    def _log_usage(self, q):
        """remember the most units / searches used each (Pacific) day, so the renewal form can quote real numbers"""
        try:
            L = C.ls(); day = str(L._quota_today()); used = sum(k['used'] for k in q.get('keys', [])); srch = sum(k['searches'] for k in q.get('keys', []))
            if Api._last_log.get('day') == day and used - Api._last_log.get('used', 0) < 5000: return
            Api._last_log = {'day': day, 'used': used}
            S = C.load_settings(); h = S.setdefault('yt_usage', {})
            if used > h.get(day, {}).get('units', -1): h[day] = {'units': used, 'searches': srch}
            for d in sorted(h)[:-400]: h.pop(d, None)
            C.save_settings(S)
        except Exception: pass
    def quota_grant(self):
        S = C.load_settings(); g = dict(Api.GRANT_DEFAULT, **(S.get('yt_grant') or {}))
        try:
            start = C.datetime.fromisoformat(g['start']).date(); months = int(g['months'])
            end = start.replace(year=start.year + (start.month - 1 + months) // 12, month=(start.month - 1 + months) % 12 + 1)
        except Exception: return {'error': 'Bad date'}
        today = C._now().date(); left = (end - today).days; apply_from = end - C.timedelta(days=90)
        h = S.get('yt_usage') or {}; vals = [v['units'] for v in h.values() if v.get('units')]
        return {'start': start.isoformat(), 'months': months, 'end': end.isoformat(), 'days_left': left, 'apply_from': apply_from.isoformat(),
                'apply_now': today >= apply_from, 'days': len(vals), 'avg_units': int(sum(vals) / len(vals)) if vals else 0, 'peak_units': max(vals) if vals else 0,
                'avg_searches': int(sum(v.get('searches', 0) for v in h.values()) / len(h)) if h else 0}
    def set_quota_grant(self, start, months):
        try: C.datetime.fromisoformat(start); months = int(months)
        except Exception: return {'error': 'Use a date like 2026-10-22'}
        S = C.load_settings(); S['yt_grant'] = {'start': start, 'months': months}; C.save_settings(S); return self.quota_grant()
    def search_brain(self):
        try:
            import sr_brain; return sr_brain.summary()
        except Exception as e: return {'error': str(e)}
    # =============== boosters (sr_boost) ===============
    def find_emails(self):
        """look for missing emails on link-in-bio pages and their websites (no YouTube quota), in the background"""
        if BO._JOB['running']: return {'busy': True}
        def go():
            try:
                r = BO.find_emails(progress=lambda d: push('emails', d), pause=lambda: bool(API and API.run)); push('emails_done', r)
            except Exception as e: log.error(traceback.format_exc()); push('emails_done', {'error': str(e)})
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def stop_emails(self): BO._JOB['stop'] = True; return True
    def check_emails(self):
        def go():
            try: push('checked_emails', BO.check_all())
            except Exception as e: push('checked_emails', {'error': str(e)})
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def email_check(self, cid):
        l = self._lead(cid) or {}
        if not l.get('email'): return {'ok': None, 'why': 'no email'}
        r = BO.check_lead(l); self._save(cid, email_check=r); return r
    def warmup(self): return BO.warmup()
    def set_warmup(self, start):
        try: return BO.set_warmup(start or None)
        except Exception: return {'error': 'Use a date like 2026-10-31'}
    def lookalikes(self):
        if self.run: return {'error': 'A search is already running'}
        self.run = C.Run(push); C.SEARCHING[0] = 1
        def go():
            try: C.ls(); BO.lookalikes(self.run)
            except Exception as e: log.error(traceback.format_exc()); push('error', str(e)); self._broke()
            finally: self.run = None; C.SEARCHING[0] = 0; self._after_run()
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def radar(self):
        try: return BO.radar()
        except Exception as e: return {'errors': [str(e)], 'posts': []}
    def price(self, cid): return BO.price(self._lead(cid) or {})
    def ntfy(self, create=False):
        t = BO.ntfy_topic(create); return {'topic': t, 'url': f'https://ntfy.sh/{t}' if t else ''}
    def ntfy_test(self):
        return {'ok': BO.notify('SwipeReach', 'Phone alerts work! You will get one here when someone replies.')}
    def ntfy_off(self):
        S = C.load_settings(); S['ntfy_last'] = S.pop('ntfy_topic', None) or S.get('ntfy_last'); C.save_settings(S); return True
    _RD = {}; _RDL = threading.Lock()
    def reply_draft(self, cid):
        l = self._lead(cid) or {}
        with self._RDL:
            if self._RD.get(cid) == 'busy': return {'error': 'Already writing it, one moment'}
            again = time.time() - (self._RD.get(cid) or 0) < 60; self._RD[cid] = 'busy'
        t = 0
        try:
            if not again and (l.get('outreach') or {}).get('thread_id'):   # the app often drafted it already when their reply came in: a second draft in the same conversation is easy to send by mistake
                try: has = X.check_thread(l)[1] and not BO.old_nudge(l)
                except Exception: has = bool(l.get('reply_drafted'))
                if has: t = time.time(); self.open_drafts(cid=cid); return {'error': 'Your reply is already in Gmail Drafts, opened. Click again to write a second one'}
            r = BO.reply_draft(l)
            if r.get('draft_id'): self._save(cid, reply_drafted=True); self.open_drafts(cid=cid)
            return r
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)}
        finally: self._RD[cid] = t
    _KIT = set()
    def sample_kit(self, cid):
        l = self._lead(cid) or {}
        if cid in self._KIT: return {'busy': True}   # a second click wrote the same file at the same time
        self._KIT.add(cid)
        def go():
            try:
                r = BO.sample_kit(l, log=lambda m: push('log', m))
                if r.get('ok'): self._save(cid, kit={'folder': r.get('folder'), 'at': C._now().isoformat()[:19]})   # the lead remembers its clip, also after a restart
                if r.get('folder'):
                    try: os.startfile(r['folder'])
                    except Exception: pass
                push('kit', dict(r, title=l.get('title'), cid=cid))
            except Exception as e: log.error(traceback.format_exc()); push('kit', {'error': str(e), 'title': l.get('title'), 'cid': cid})
            finally: self._KIT.discard(cid)
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def open_kit(self, cid):
        f = ((self._lead(cid) or {}).get('kit') or {}).get('folder')
        if not f or not os.path.isdir(f) or not any(x.endswith('.mp4') for x in os.listdir(f)): self._save(cid, kit=None); return False   # moved or deleted: get it again
        try: os.startfile(f)
        except Exception: pass
        return True
    def spam_check(self, subject, body, img=False): return BO.spam_check(subject, body, img)
    def schedule_send(self, cid, subject, body, with_selfie, style='best', force=False):
        """make the Gmail draft now, send it at ~9am their time (the app has to be open then)"""
        l = self._lead(cid) or {}
        if not l.get('email'): return {'error': 'Add their email first'}
        if not (subject or '').strip() or not re.sub(r'(?i)\[\s*image\s*\]', '', body or '').strip(): return {'error': 'Write the email first'}
        with self._SNL:
            if cid in self._SN: return {'error': 'Already sending this one'}   # its 8 seconds to undo are running: timing it too would send it twice
        no = self._send_stop(cid, l, self._is_me(l['email']), force, warm=False) or self._sent_already(cid, l)
        if no: return no
        if not force and style == 'winner' and self.check_newest(cid).get('email_old'):   # same as Send now
            t = ((self._lead(cid) or {}).get('latest_video') or {}).get('title') or ''
            return {'error': f'They posted a newer video since this was written ("{t[:60]}"), so "your newest one" is wrong now. Write it again, or click Send at 9am again to send it anyway', 'dup': True}
        r = self.draft(cid, subject, body, with_selfie, style, True)
        if not r.get('ok'): return r
        if r.get('note'): return {'error': "Not scheduled: the picture couldn't be made. Pick another one, or untick the picture. The email is in your Gmail Drafts"}   # it used to go out at 9am without the picture
        o = (self._lead(cid) or {}).get('outreach') or {}
        if r.get('test') or not o.get('draft_id'): return {'error': 'Scheduling needs a real lead (not a test to yourself)'}
        at = BO.their_morning(l); BO.schedule(cid, o['draft_id'], at)
        return {'ok': True, 'at': at.isoformat(), 'local': at.astimezone().strftime('%a %d %b, %I:%M %p'), 'country': l.get('country') or 'unknown (US time)'}
    def unschedule(self, cid): BO.unschedule(cid); return True
    def send_queue(self): return BO.queue()
    def insights(self): return BO.insights()
    def today(self): return BO.today()
    def dm_backups(self): return BO.dm_backups()
    def dm_backup_done(self, cid): BO.dm_done(cid); return True
    def extras(self, cid):
        l = self._lead(cid) or {}
        return {'sample': BO.sample_for(l), 'proof': BO.proof_for(l), 'price': BO.price(l), 'check': l.get('email_check'),
                'scheduled': next((x for x in BO.queue() if x['cid'] == cid), None),
                'old_text': bool((l.get('outreach') or {}).get('text')) and l['outreach']['text'] != _text_id((l.get('draft') or {}).get('subject'), (l.get('draft') or {}).get('body'), l.get('email'))}   # edited here after it was timed: Gmail still holds the text from before
    def save_lists(self, samples, testimonials):
        S = C.load_settings(); S['samples'] = samples or ''; S['testimonials'] = testimonials or ''; C.save_settings(S); return BO.lists_check(samples, testimonials)
    def lists(self):
        S = C.load_settings(); return {'samples': S.get('samples') or '', 'testimonials': S.get('testimonials') or '', 'check': BO.lists_check(S.get('samples'), S.get('testimonials'))}
    def testimonial_due(self): return BO.testimonial_due()
    def testimonial_asked(self, cid): self._save(cid, testimonial_asked=C._now().isoformat()[:10]); return True
    def client_care(self): return BO.client_care()
    def editor_leads(self): return BO.editor_leads()
    def editor_contacted(self, name, on=True): return BO.editor_contacted(name, on)
    def care_done(self, cid, kind):
        l = self._lead(cid) or {}; self._save(cid, care_done=dict(l.get('care_done') or {}, **{kind: C._now().isoformat()[:10]})); return True
    def weekly(self): return BO.weekly()
    def stop(self):
        if self.run: self.run.stop = True
        return True
    HEAVY = ('transcript', 'video_snips', 'about', 'video_titles', 'transcript_vid', '_sheet', 'fields', 'proof', 'email_hidden_check', 'research', 'watch', 'yt_topics')   # research loads when you open the lead
    def leads(self):
        """the list only needs the summary: the big text (transcript, about, video text) stays behind until you open a lead"""
        return [Api._slim(l) for l in C.leads_ro()]
    _SLIM = [None, None]
    @staticmethod
    def _slim(l):
        d = {k: x for k, x in l.items() if k not in Api.HEAVY}
        if (l.get('research') or {}).get('brief'): d['researched'] = True
        return d
    def leads_v(self, v=None):
        """the list only when it changed since version v; after a click on one lead, only that lead (30,000 leads is ~40MB: never resend it for one change)"""
        L = C.leads_ro(); cur = str(C._RO_N[0])
        if v == cur: return {'same': True, 'v': cur}
        try:
            v0 = int(v); ch = [c for n, c in C._CHG if n > v0]
            if v0 >= C._CHG[0][0] - 1 and ch and None not in ch and len(ch) == C._RO_N[0] - v0:
                idx = C._index(); return {'v': cur, 'delta': [Api._slim(idx[c]) for c in dict.fromkeys(ch) if c in idx]}
        except Exception: pass
        if Api._SLIM[0] != cur: Api._SLIM[:] = [cur, [Api._slim(l) for l in L]]
        return {'v': cur, 'leads': Api._SLIM[1]}
    def maybe_name(self, name, src=''): return C.real_name(name, str(src).startswith('says'))   # a guess worth showing: a first name, not "Tech"
    def lead(self, cid):
        return self._lead(cid) or {}
    def set_status(self, cid, status):
        x = C.leads_ro() and C._index().get(cid)
        if not x: return True
        dm = {'answered': status != 'replied'} if status in ('replied', 'meeting', 'pitched', 'client') and str(cid).startswith('m-') and not (x.get('outreach') or {}).get('thread_id') else {}   # outside Gmail: you tell the app when you answered
        lead = C.patch(cid, status=status, **dm, history=(x.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': status}])
        lead = dict(lead) if lead else None
        if status not in ('drafted', 'contacted', 'followup'): BO.unschedule(cid)   # skipped or taken back: a timed email must not go out any more
        if lead: self._sheet_bg(lead, status=status)
        if status in ('replied', 'pitched', 'meeting', 'client', 'won'): self._auto_look(cid)
        return True
    def _sheet_bg(self, lead=None, status=None, contact=None):
        SH.AUTO.mark()   # batched two-way sync with the SwipeReach Studio tab a few seconds later
    def add_manual(self, d):
        """track a lead that didn't come from Find (YT Jobs post, Discord, referral...)"""
        import uuid
        d = d or {}; now = C._now().isoformat()[:19]; st = d.get('status') or 'contacted'; em = (d.get('email') or '').strip().lower()
        x = next((x for x in C.leads_ro() if em and (x.get('email') or '').lower() == em), None) if d.get('ask') else None
        if x and not self._is_me(em): return {'dup': x['channel_id'], 'title': x.get('title') or ''}   # the same person twice = every follow-up twice
        url = (d.get('url') or '').strip()
        if url and not re.match(r'(?i)https?://', url) and re.match(r'[\w-]+(\.[\w-]+)+(/|$)', url): url = 'https://' + url   # pasted without https: the Open button did nothing
        x = next((x for x in C.leads_ro() if x.get('url') and BO._link(x['url']) == BO._link(url)), None) if d.get('ask') and url else None
        if x: return {'dup': x['channel_id'], 'title': x.get('title') or '', 'by': 'link'}
        l = {'id': 'm-' + uuid.uuid4().hex[:10], 'channel_id': 'm-' + uuid.uuid4().hex[:10], 'title': (d.get('title') or 'Untitled').strip()[:120],
             'url': url, 'photo': '', 'mode': 'manual', 'niche': d.get('niche') or '', 'source': d.get('source') or 'Other',
             'subs': 0, 'median_views': 0, 'score': 0, 'tier': 'MANUAL', 'reasons': [d['notes']] if d.get('notes') else [], 'email': (d.get('email') or '').strip(),
             'status': st, 'history': [{'t': now, 'status': st}], 'added': now, 'draft': {'subject': d.get('subject') or '', 'body': d.get('body') or ''}}
        C.add_lead(l); return l
    def set_source(self, cid, source):
        self._save(cid, source=source); return True
    def save_sources(self, sources):
        S = C.load_settings(); S['sources'] = sources; C.save_settings(S); return True
    def save_prefs(self, prefs):
        S = C.load_settings(); f = (prefs or {}).pop('filters', None) or {}
        S.update({k: v for k, v in f.items() if k in ('min_subs', 'max_subs', 'min_tier', 'max_searches', 'cr_min_subs', 'cr_max_subs', 'cr_min_views') and v not in (None, '', 0)})
        for b in ('sheet_push', 'cr_need_money'):
            if b in f: S[b] = bool(f[b])
        S['ui'] = prefs; C.save_settings(S); return True
    def prefetch(self, cid, imgs=True, transcript=True):
        """when you open a lead: grab its transcript in the background so Write with AI starts straight away"""
        def go():
            try:
                l = self._lead(cid)
                if transcript and not X._GM.get('cr') and os.path.exists(os.path.join(C.DATA, 'gmail_token.json')):
                    threading.Thread(target=lambda: X.signature(), daemon=True).start()   # Gmail login + your signature ready before you click Open in Gmail
                if l and imgs: X.prefetch_frames(l)   # frames start grabbing right away, in parallel with the transcript
                if l and transcript and l.get('transcript') is None:
                    X.lead_transcript(l); self._save(cid, transcript=l.get('transcript'), transcript_vid=l.get('transcript_vid'))
            except Exception: pass
        threading.Thread(target=go, daemon=True).start(); return True
    def docs(self):
        X.notes()
        out = {}
        for n, lab in (('master_prompt.txt', 'Master prompt'), ('ritch_master_doc.txt', 'Ritch master doc')):
            p = os.path.join(X.DOCS, n); txt = X._doc(n, X.MASTER if n == 'master_prompt.txt' else None)
            out[n] = {'label': lab, 'custom': os.path.exists(p), 'words': len(txt.split()),
                      'updated': time.strftime('%b %d', time.localtime(os.path.getmtime(p))) if os.path.exists(p) else 'built-in copy'}
        out['notes'] = X.notes(); return out
    def replace_doc(self, name):
        if name not in ('master_prompt.txt', 'ritch_master_doc.txt'): return {'error': 'unknown doc'}
        r = WIN.create_file_dialog(_OPEN(), file_types=('Text or Word (*.txt;*.md;*.docx)', 'All files (*.*)'))
        if not r: return None
        p = r[0] if isinstance(r, (list, tuple)) else r
        try:
            if p.lower().endswith('.docx'):
                import zipfile, html; txt = html.unescape(re.sub(r'[ \t]+', ' ', re.sub(r'<[^>]+>', '', re.sub(r'<w:(?:tab|br)\b[^>]*>', ' ', zipfile.ZipFile(p).read('word/document.xml').decode('utf-8', 'ignore').replace('</w:p>', '\n')))))
            else:
                b = open(p, 'rb').read()
                if b[:4] in (b'%PDF', b'PK\x03\x04', b'\xd0\xcf\x11\xe0', b'{\\rt') or b[:2] not in (b'\xff\xfe', b'\xfe\xff') and b'\0' in b[:4000]:   # its bytes would have become Claude's rules
                    return {'error': 'That file is not plain text. Open it, choose Save as, pick Word (.docx) or Text (.txt), and choose that one here'}
                try: txt = b.decode('utf-16' if b[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig')
                except UnicodeDecodeError: txt = b.decode('cp1252', 'replace')   # Notepad's older "ANSI" files
                txt = txt.replace('\r\n', '\n')
            if len(txt.split()) < 200: return {'error': 'That file looks too short to be your doc'}
            os.makedirs(X.DOCS, exist_ok=True); dst = os.path.join(X.DOCS, name)
            if os.path.exists(dst): shutil.copyfile(dst, dst + '.before')   # the one it replaces, in case the wrong file was picked
            C.write_text(dst, txt)
            return {'ok': True, 'words': len(txt.split())}
        except Exception as e: return {'error': str(e)}
    def save_notes(self, txt):
        try: os.makedirs(X.DOCS, exist_ok=True); C.write_text(os.path.join(X.DOCS, 'my_notes.txt'), txt or ''); return True
        except Exception as e: return {'error': "Your notes couldn't be saved: " + str(e)}
    def rescore(self):
        try: return {'changed': C.rescore_leads()}
        except Exception as e: return {'error': str(e)}
    def dm_followups(self):
        """leads you message outside Gmail (Discord, X, YT Jobs chat): which follow-up is due today + ready-to-paste text"""
        out = []; now = C._now(); _T = {f: ([C.timedelta(minutes=x) if f else _d(x) for x in X.STAGE_A], C.timedelta(minutes=2) if f else _d(2)) for f in (False, True)}; on = C.load_settings().get('fu_test')   # timings once, not per lead
        for l in C.leads_ro():   # read only
            o = l.get('outreach') or {}
            if o.get('thread_id') or l.get('status') not in ('contacted', 'followup'): continue
            t0 = o.get('sent_at') or next((h['t'] for h in l.get('history', []) if h.get('status') in ('contacted', 'drafted')), None) or l.get('added')
            fus = o.get('followups', []); n = len(fus); D, D2 = _T[bool(on and _fast(l))]
            try:
                last = C.datetime.fromisoformat((fus[-1] if fus else t0).replace('Z', '+00:00'))
                if last.tzinfo is None: last = last.replace(tzinfo=C.timezone.utc)
            except Exception: continue
            if n >= 3:
                if now - last >= D2: out.append({'channel_id': l['channel_id'], 'title': l['title'], 'done': True})
                continue
            due_in = (last + D[n] - now).total_seconds() / 3600
            out.append({'channel_id': l['channel_id'], 'title': l['title'], 'source': l.get('source') or 'Other', 'url': l.get('url'), 'n': n,
                        'due': due_in <= 2, 'due_in_h': round(due_in), 'text': X.fu_text(n, l.get('first_name') or '', 'warm' if l.get('email') else 'dm')})
        return out
    def dm_sent(self, cid):
        """you sent the follow-up yourself in Discord/X/etc: log it so the next one is timed from now"""
        def f(L):
            for l in L:
                if l['channel_id'] == cid:
                    o = l.setdefault('outreach', {}); o.setdefault('sent_at', next((h['t'] for h in l.get('history', []) if h.get('status') == 'contacted'), C._now().isoformat()))
                    o.setdefault('followups', []).append(C._now().isoformat()); l['status'] = 'followup'
                    if len(o['followups']) >= 3: o['last_fu'] = C._now().isoformat()
                    return dict(l)
        l = C.mutate(f)
        if l: self._sheet_bg(l, status='followup')
        return True
    # ---------- Flick-style compose ----------
    def fields(self, cid, engine='auto'):
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        try:
            d = X.write_fields(l, engine or 'auto')
            self._save(cid, fields_sugg=d['fields'], transcript=l.get('transcript'), transcript_vid=l.get('transcript_vid'))
            if d['fields'].get('name') and d['fields']['name'][0] and not l.get('first_name'):
                self._save(cid, first_name=d['fields']['name'][0], name_guess={'name': d['fields']['name'][0], 'conf': 3, 'src': 'Claude'})
            return d
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)}
    def email_template(self):
        return {'template': X.template_text(), 'subjects': X.FLICK_SUBJECTS, 'default': X.FLICK_TEMPLATE}
    def save_template(self, txt):
        os.makedirs(X.DOCS, exist_ok=True)
        p = os.path.join(X.DOCS, 'email_template.txt')
        if not txt or txt.strip() == X.FLICK_TEMPLATE.strip():
            try: os.replace(p, p + '.old')
            except Exception: pass
        else: C.write_text(p, txt)
        return True
    def selfie_sources(self, cid):
        l = self._lead(cid) or {}
        return {'sources': [{'id': s['id'], 'label': s['label'], 'url': (s['urls'][-1] if s['urls'] else None), 'hi': (s['urls'][0] if s['urls'] else None)} for s in X.source_urls(l)],
                'params': l.get('selfie_params') or {}, 'fx': dict(X.FX_DEFAULT, **(C.load_settings().get('selfie_fx') or {}))}
    def selfie_preview(self, cid, params, w=1200):
        """the exact final look (camera match, grain, falloff) at editor size, so what you see is what gets sent"""
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        try:
            p = X.selfie(l, params=params or {}, preview_w=int(w or 1200))
            return {'img': 'data:image/jpeg;base64,' + base64.b64encode(open(p, 'rb').read()).decode()}
        except Exception as e: return {'error': str(e)}
    def set_img(self, cid, mode, src=None, make_default=False):
        """pick what goes in the email: 'selfie' (your desk photo with their video on screen) or 'frame' (just a frame from their video)"""
        l = self._lead(cid) or {}; P = dict(l.get('selfie_params') or {}, mode=mode)
        if src: P['src'] = src
        self._save(cid, selfie_params=P)
        if make_default: S = C.load_settings(); S['img_mode'] = mode; C.save_settings(S)
        return {'ok': True}   # the picture itself is rendered by selfie_render (so switching is instant)
    def fit_picture(self, cid, body):
        return {'body': X.fit_picture(self._lead(cid) or {}, body)}
    def selfie_src_img(self, cid, sid, small=False):
        """a real video frame (or a still with its black bars cut off) for the editor, as an image the page can show"""
        l = self._lead(cid) or {}
        try:
            b = X.real_frame(l, int(sid[5:])) if str(sid).startswith('frame') else None
            if not b and not str(sid).startswith('frame'):
                src = next((x for x in X.source_urls(l) if x['id'] == sid), None); b = X._fetch(src['urls']) if src else None
                b = X._crop_bars(b) if b and sid != 'thumb' else b
            return {'img': 'data:image/jpeg;base64,' + base64.b64encode(X.small_jpg(b) if small else b).decode()} if b else {'error': ('YouTube blocked frames for this video. Use the Thumbnail or another picture' if str(sid).startswith('frame') else 'Not available for this video')}
        except Exception as e: return {'error': str(e)}
    def save_selfie_fx(self, fx):
        S = C.load_settings(); S['selfie_fx'] = fx or {}; C.save_settings(S); return True
    def _gmail_account(self):
        """which Google account to open Gmail in: the one you set in Setup, else the one connected for drafts/tracking (remembered)"""
        S = C.load_settings(); a = (S.get('gmail_account') or '').strip()
        if a: return a
        a = X._ME.get('e') or ''
        if not a and os.path.exists(os.path.join(C.DATA, 'gmail_token.json')):
            try: a = X._me(X.gmail())
            except Exception: a = ''
        if a: S['gmail_account'] = a; C.save_settings(S)
        return a
    def set_signature(self, html):
        """your chosen signature (pasted in Setup). Gmail's API only hands apps the DEFAULT signature, so a 2nd one has to come from here"""
        import html as H
        h = (html or '').strip()
        h = re.sub(r'(?is)<(script|style|iframe|object|embed)[^>]*>.*?</\1>', '', h); h = re.sub(r'''(?i)\son\w+\s*=\s*("[^"]*"|'[^']*')''', '', h)
        S = C.load_settings(); S['signature_html'] = h; C.save_settings(S); X._SIG.clear(); return True
    def get_signature(self):
        S = C.load_settings(); h = S.get('signature_html') or ''
        if not h:
            try: h = X.signature()
            except Exception: h = ''
        return {'html': h, 'custom': bool(S.get('signature_html'))}
    def open_drafts(self, auto=False, cid=None):
        tid = ((self._lead(cid) or {}).get('outreach') or {}).get('thread_id') if cid else None
        if tid:   # your answer waits at the bottom of that conversation: straight there, not to a list of all drafts
            au = self._gmail_account(); au = f'?authuser={au}' if au else ''
            threading.Thread(target=lambda: webbrowser.open(f'https://mail.google.com/mail/{au}#all/{tid}'), daemon=True).start(); return True
        # auto=True (opened by a follow-up, not by you clicking): only once per 10 minutes, so Gmail tabs don't pile up
        if auto:
            if time.time() - getattr(Api, '_drafts_t', 0) < 600: return False
        Api._drafts_t = time.time()
        au = self._gmail_account(); au = f'?authuser={au}' if au else ''
        threading.Thread(target=lambda: webbrowser.open(f'https://mail.google.com/mail/{au}#drafts'), daemon=True).start(); return True
    def set_gmail_account(self, a):
        S = C.load_settings(); S['gmail_account'] = (a or '').strip(); C.save_settings(S); return True
    def _send_stop(self, cid, l, test=False, force=False, warm=True):
        """reasons to stop before an email goes out (dead address, warm-up limit, same owner already emailed). None = go; a second click sends anyway"""
        if force or test: return None
        ck = l.get('email_check') or {}
        if ck.get('email') != l['email']: ck = dict(BO.check_lead(l), email=l['email']); self._save(cid, email_check=ck)
        if ck.get('ok') is False:
            return {'error': f"{l['email']}: {ck.get('why')}. Bounces hurt your sending account. Fix the email, or click again to send anyway.", 'dup': True}
        w = BO.warmup() if warm else {}
        if w.get('on') and w.get('left') == 0:
            return {'error': f"That's today's warm-up limit ({w['limit']} emails). More could get the new account flagged. Click again to send anyway.", 'dup': True}
        em = l['email'].lower()
        dup = next((x for x in C.leads_ro() if x['channel_id'] != cid and (x.get('email') or '').lower() == em and x.get('outreach')), None)
        if dup: return {'error': f"You already emailed {l['email']} for \"{dup['title']}\" (same owner?). Click again to send anyway.", 'dup': True}
    def _sent_already(self, cid, l):
        """you pressed Send in Gmail and the app hasn't noticed yet: never send a second copy"""
        if l.get('status') != 'drafted' or not (l.get('outreach') or {}).get('thread_id'): return None
        try: st = X.check_thread(l)[0]
        except Exception: return None   # that draft is gone, or Gmail is away (then making the draft says why)
        if st not in ('sent', 'replied'): return None
        BO.unschedule(cid); self.i_sent_it(cid)
        return {'error': 'This one already went out from Gmail, so it was not sent again. Marked as sent', 'refresh': True}
    def check_newest(self, cid):
        """when you open a lead: did they post a new video since it was found? (free feed, asked at most every 6 h)"""
        l0 = ((self._lead(cid) or {}).get('latest_video') or {}).get('video_id')
        try: BO.freshen([cid])
        except Exception: return {}
        l = self._lead(cid) or {}; lv = l.get('latest_video') or {}
        old = bool((l.get('draft') or {}).get('body')) and l.get('status', 'new') in ('new', 'drafted', 'skip') and BO.newer_than_email(l)
        return {'changed': lv.get('video_id') != l0, 'latest_video': lv, 'email_old': bool(old)}
    UNDO_S = 8
    _SN = {}; _SNL = threading.Lock()
    def send_now(self, cid, subject, body, with_selfie, style='winner', force=False):
        """Send from the lead panel, no trip to Gmail: makes the same Gmail draft (picture + signature inside), waits 8 s for Undo, then sends that draft.
        Closing the app in those 8 s just leaves it in Gmail Drafts."""
        l = self._lead(cid) or {}
        if not l.get('email'): return {'error': 'Add their email first'}
        if not (subject or '').strip() or not re.sub(r'(?i)\[\s*image\s*\]', '', body or '').strip(): return {'error': 'Write the email first'}
        if not os.path.exists(os.path.join(C.DATA, 'gmail_token.json')): return {'error': 'Connect Gmail in Setup first, then Send works from here'}
        test = self._is_me(l['email'])
        if not test and l.get('status', 'new') not in ('new', 'drafted', 'skip'): return {'error': "You already emailed this lead. Follow-ups are on the Follow-ups page"}
        no = self._send_stop(cid, l, test, force) or (None if test else self._sent_already(cid, l))
        if no: return no
        if not test and not force and style == 'winner' and self.check_newest(cid).get('email_old'):
            t = ((self._lead(cid) or {}).get('latest_video') or {}).get('title') or ''
            return {'error': f'They posted a newer video since this was written ("{t[:60]}"), so "your newest one" is wrong now. Write it again, or click Send now again to send it anyway', 'dup': True}
        with self._SNL:
            if cid in self._SN: return {'error': 'Already sending this one'}
            self._SN[cid] = None
        ok = False
        try:
            BO.unschedule(cid)   # timed for 9am before: this replaces it, never both
            r = self.draft(cid, subject, body, with_selfie, style, True)
            if not r.get('ok'): return r
            if r.get('note'): return {'error': "Not sent: the picture couldn't be made. Pick another one, or untick the picture. The email is in your Gmail Drafts"}
            l = self._lead(cid) or {}; did = l.get('test_draft') if test else (l.get('outreach') or {}).get('draft_id')
            if not did: return {'error': "Not sent: Gmail didn't return the draft. Try Open in Gmail"}
            t = threading.Timer(self.UNDO_S, self._send_go, (cid, did, test, l.get('title') or '', False, time.time())); t.daemon = True
            with self._SNL: self._SN[cid] = t
            ok = True; t.start(); return {'ok': True, 'test': test, 'secs': self.UNDO_S, 'to': l['email']}
        finally:
            if not ok:
                with self._SNL: self._SN.pop(cid, None)
    def undo_send(self, cid):
        with self._SNL: t = self._SN.pop(cid, None)
        if not t: return {'late': True}
        t.cancel(); return {'ok': True}
    def send_draft(self, cid):
        """Follow-ups page: send the draft that is waiting in Gmail (first email or nudge). Looks for a reply first, 8 s to undo"""
        l = self._lead(cid) or {}; o = l.get('outreach') or {}
        if not o.get('thread_id'): return {'error': "Can't find this email in Gmail. Use Open Drafts"}
        with self._SNL:
            if cid in self._SN: return {'error': 'Already sending this one'}
            self._SN[cid] = None
        ok = False
        try:
            first = l.get('status') == 'drafted'
            st, has = X.check_thread(l)
            if st == 'replied': threading.Thread(target=self.sync_gmail, daemon=True).start(); return {'error': 'They already replied, so this was not sent. Answer them instead', 'refresh': True}
            try: el = not first and X.elsewhere(l)
            except Exception as e: el = None; log.info('answer in a new email: %s', e)
            if el: X._EL.pop(cid, None); threading.Thread(target=self.sync_gmail, daemon=True).start(); return {'error': 'They already answered in a new email, so this was not sent. Answer them instead', 'refresh': True}
            if not has or (first and st == 'sent'): threading.Thread(target=self.sync_gmail, daemon=True).start(); return {'error': 'That draft already went out (or was deleted). Updating the list', 'refresh': True}
            w = BO.warmup() if first else {}
            if w.get('on') and w.get('left') == 0: return {'error': f"That's today's warm-up limit ({w['limit']} emails). Send it tomorrow"}
            svc = X.gmail(); tok = None; did = None
            for _ in range(10):
                r = svc.users().drafts().list(userId='me', maxResults=500, pageToken=tok).execute()
                did = next((d['id'] for d in r.get('drafts') or [] if (d.get('message') or {}).get('threadId') == o['thread_id']), None); tok = r.get('nextPageToken')
                if did or not tok: break
            if not did: return {'error': "Can't find that draft in Gmail. Use Open Drafts"}
            text = ''
            if not first:   # a nudge is short: show it in the Undo message
                import html as H
                text = H.unescape(str((svc.users().drafts().get(userId='me', id=did, format='metadata').execute().get('message') or {}).get('snippet') or ''))[:140]
            BO.unschedule(cid)
            t = threading.Timer(self.UNDO_S, self._send_go, (cid, did, False, l.get('title') or '', not first, time.time())); t.daemon = True
            with self._SNL: self._SN[cid] = t
            ok = True; t.start(); return {'ok': True, 'secs': self.UNDO_S, 'text': text}
        except Exception as e:
            log.error('send draft: %s', traceback.format_exc()[-300:]); return {'error': 'Not sent: ' + str(e)[:140]}
        finally:
            if not ok:
                with self._SNL: self._SN.pop(cid, None)
    def send_test(self, cid, subject, body, with_selfie):
        """the same email, picture and signature, sent to your own address. The lead isn't touched"""
        l = self._lead(cid) or {}
        if not l: return {'error': "That lead isn't in your list any more"}
        if not re.sub(r'(?i)\[\s*image\s*\]', '', body or '').strip(): return {'error': 'Write the email first'}
        if not os.path.exists(os.path.join(C.DATA, 'gmail_token.json')): return {'error': 'Connect Gmail in Setup first'}
        try:
            me = X._me(X.gmail()); img = X.selfie(l) if with_selfie else None
            d = X.make_draft(dict(l, email=me), subject, X.fix(body), img, None)
            X.gmail().users().drafts().send(userId='me', body={'id': d['draft_id']}).execute(); return {'ok': True, 'to': me}
        except Exception as e: log.error('send test: %s', traceback.format_exc()[-300:]); return {'error': 'Not sent: ' + str(e)[:140]}
    _GOING = set()
    def _stop_search(self):
        r = self.run
        if r: r.stop = True
    def _finish_search(self, wait=20):
        """window closed during a search: let it stop properly, so the last leads and what it learned about each search are saved.
        (Before, the queued checks kept running with no window, and opening the app again said it was still running)"""
        end = time.time() + wait
        while time.time() < end:
            r = self.run
            if not r: return True
            r.stop = True; time.sleep(0.1)
        return False
    def _finish_sends(self, wait=25):
        """window closed during the Undo countdown: you pressed Send, so it still goes out (before, it silently stayed a draft)"""
        end = time.time() + wait
        while time.time() < end:
            with self._SNL: ts = [t for t in self._SN.values() if t]; busy = bool(self._SN or self._GOING)
            if not busy: return True
            for t in ts:
                t.cancel()
                try: t.function(*t.args)   # does nothing when the countdown just ran out and it is going by itself
                except Exception: log.error(traceback.format_exc())
            time.sleep(0.1)
        return False
    def _send_go(self, cid, *a, **k):
        with self._SNL:
            if not self._SN.pop(cid, None): return   # Undo was pressed
            self._GOING.add(cid)
        try: return self._send_out(cid, *a, **k)
        finally:
            with self._SNL: self._GOING.discard(cid)
    def _send_out(self, cid, did, test, title, nudge=False, t0=None):
        l = self._lead(cid)
        if t0 and time.time() - t0 > self.UNDO_S + 60:   # the PC slept during the countdown: they may have replied, or you changed your mind
            return push('sent_now', {'cid': cid, 'title': title, 'error': 'the PC went to sleep before it was sent'})
        if not test and (not l or l.get('status') in ('skip', 'removed')):   # deleted or skipped during the countdown
            return push('sent_now', {'cid': cid, 'title': title, 'error': 'you skipped or deleted this lead'})
        try: X.gmail().users().drafts().send(userId='me', body={'id': did}).execute()
        except Exception as e:
            log.error('send now: %s', traceback.format_exc()[-300:]); went = False
            try: st, has = ('', True) if test else X.check_thread(self._lead(cid) or {}); went = (not has and st == 'sent') if nudge else st == 'sent'   # the connection dropped AFTER Gmail sent it: don't invite a second copy
            except Exception: pass
            if not went:
                m = 'Gmail is signed out: click Reconnect Gmail at the top' if re.search(r'(?i)invalid_grant|signed out|unauthori[sz]ed|invalid credentials', str(e)) else str(e)[:120]
                return push('sent_now', {'cid': cid, 'title': title, 'error': m})
        try:
            if test: self._save(cid, test_draft=None)
            elif nudge:
                def f(L):   # the Gmail check fills in the exact time a moment later
                    for x in L:
                        if x['channel_id'] == cid:
                            o = x.setdefault('outreach', {}); o.setdefault('followups', []).append(C._now().isoformat()); o['next_due'] = None
                            for k in ('fu_ready', 'fu_at'): o.pop(k, None)
                            return True
                C.mutate(f); threading.Thread(target=lambda: (time.sleep(5), self.sync_gmail()), daemon=True).start()
            else: self.i_sent_it(cid)
        except Exception: log.error(traceback.format_exc())   # it's sent: the Gmail check marks it on its next round
        push('sent_now', {'cid': cid, 'title': title, 'test': test, 'nudge': nudge})
    def find_mail(self, cid):
        """emailed them outside the app: Gmail opens on everything to and from their address"""
        from urllib.parse import quote
        e = ((self._lead(cid) or {}).get('email') or '').strip()
        if not e: return {'error': 'Add their email first'}
        au = self._gmail_account(); au = f'?authuser={au}' if au else ''
        threading.Thread(target=lambda: webbrowser.open(f'https://mail.google.com/mail/{au}#search/{quote(e)}'), daemon=True).start(); return {'ok': True}
    def open_in_gmail(self, cid, subject, body, with_selfie, style='flick', force=False, conv=False):
        """instant, like the old SwipeReach: Gmail's compose window opens straight away with everything filled in,
        and the picture is put on your clipboard a moment later, so you click where it says and press Ctrl+V.
        (Setting gmail_mode='draft' instead makes a real Gmail draft with the picture already inside; slower.)"""
        l = self._lead(cid) or {}
        if not l.get('email'): return {'error': 'Add their email first'}
        test = self._is_me(l['email']) if X._GM.get('cr') else False
        if not test and (l.get('status') in ('contacted', 'followup', 'replied', 'pitched', 'meeting', 'client') or conv and (l.get('outreach') or {}).get('thread_id')):   # already in a conversation: a new cold draft here replaced their thread, and the app forgot the reply and the follow-ups
            tid = (l.get('outreach') or {}).get('thread_id')
            if tid:
                au = self._gmail_account(); au = f'?authuser={au}' if au else ''
                threading.Thread(target=lambda: webbrowser.open(f'https://mail.google.com/mail/{au}#all/{tid}'), daemon=True).start(); return {'ok': True, 'opened': 'thread'}
            if not force: return {'error': 'You already emailed them. Click again to write a new first email anyway.', 'dup': True}
        if not test and not force and l.get('status') == 'bounced': return {'error': f"{l['email']} came back: that address doesn't work. Type another one first (or click again to use it anyway)", 'dup': True}
        no = self._send_stop(cid, l, test, force)
        if no: return no
        # Gmail connected: a real draft with the picture already inside (a compose link can't carry a picture).
        # Not connected (or gmail_mode='compose'): compose window + picture on your clipboard to paste.
        if C.load_settings().get('gmail_mode', 'draft') != 'compose' and os.path.exists(os.path.join(C.DATA, 'gmail_token.json')):
            r = self.draft(cid, subject, body, with_selfie, style, True)
            if r.get('ok'):
                mid = r.get('message_id') or ((self._lead(cid) or {}).get('outreach') or {}).get('message_id')
                au = self._gmail_account(); au = f'?authuser={au}' if au else ''
                threading.Thread(target=lambda: webbrowser.open(f"https://mail.google.com/mail/{au}#drafts?compose={mid}" if mid else f'https://mail.google.com/mail/{au}#drafts'), daemon=True).start()
                r['opened'] = 'draft'
            return r
        import urllib.parse as U
        has_img = with_selfie and '[IMAGE]' in (body or '')
        body = X.one_image(body); clean = re.sub(r'\n*\[IMAGE\]\n*', '\n\n(press Ctrl+V here for the picture)\n\n' if with_selfie else '\n\n', body or '').strip()
        acct = self._gmail_account()   # your outreach Gmail, not whichever Google account the browser opens by default (e.g. school)
        q = ({'authuser': acct} if acct else {}) | {'view': 'cm', 'fs': '1', 'tf': '1', 'to': l['email'], 'su': subject or '', 'body': clean}
        url = 'https://mail.google.com/mail/?' + U.urlencode(q, quote_via=U.quote)
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()   # the browser opens while we carry on
        if with_selfie:
            def clip():
                try: X.copy_image(X.email_file(l))
                except Exception as e: log.error(f'clipboard picture: {e}')
            threading.Thread(target=clip, daemon=True).start()
        if not test:
            o = dict(l.get('outreach') or {}, subject=subject, style=style or 'ask', draft_at=C._now().isoformat()); o.setdefault('followups', [])
            self._save(cid, status='drafted', draft={'subject': subject, 'body': body}, outreach=o)   # style + subject: right follow-ups, the Gmail check finds the thread, stats by style
        return {'ok': True, 'opened': 'compose', 'test': test, 'acct': acct,
                'note': 'Picture copied: click on "(press Ctrl+V here for the picture)" and paste' if with_selfie else ''}
    def i_sent_it(self, cid):
        """you pressed Send in Gmail: mark it now (Gmail check also confirms it and links the conversation for follow-ups)"""
        if self._is_me((self._lead(cid) or {}).get('email')): return {'ok': True, 'test': True}
        def f(L):
            for l in L:
                if l['channel_id'] == cid:
                    if l.get('status') in ('replied', 'pitched', 'meeting', 'client'): return None   # they already wrote back: never back to Emailed
                    o = l.setdefault('outreach', {}); o.setdefault('sent_at', C._now().isoformat()); o.setdefault('followups', [])
                    l['status'] = 'contacted'; l.setdefault('history', []).append({'t': C._now().isoformat()[:19], 'status': 'contacted'}); return dict(l)
        l = C.mutate(f)
        if l: self._sheet_bg(l)
        threading.Thread(target=lambda: (time.sleep(20), self.sync_gmail()), daemon=True).start()   # pick up the thread for follow-ups
        return True
    def selfie_pick_file(self):
        r = WIN.create_file_dialog(_OPEN(), file_types=('Images (*.jpg;*.jpeg;*.png;*.webp)',))
        if not r: return None
        p = r[0] if isinstance(r, (list, tuple)) else r
        ext = os.path.splitext(p)[1].lower().strip('.') or 'jpeg'
        return {'src': 'file:' + p, 'img': f'data:image/{"jpeg" if ext == "jpg" else ext};base64,' + base64.b64encode(open(p, 'rb').read()).decode()}
    def selfie_render(self, cid, params, make_default=False):
        """final full-quality render (what goes in the email) with your corners, image and realism settings"""
        l = self._lead(cid)
        try:
            p = X.selfie(l, params=params or {})
            self._save(cid, selfie_params=params or {})
            if make_default:
                S = C.load_settings()
                if (params or {}).get('quad'): S['monitor'] = params['quad']
                if (params or {}).get('fx'): S['selfie_fx'] = params['fx']
                C.save_settings(S)
            src = (dict(l.get('selfie_params') or {}, **(params or {}))).get('src') or 'frame1'
            up = str(src).startswith('frame') and not X.frame_ready(l, int(src[5:] or 1))   # showing YouTube's still for now, real frame on its way
            threading.Thread(target=lambda: X.email_jpg(p), daemon=True).start()   # email-sized copy ready before you click Open in Gmail
            return {'path': p, 'img': 'data:image/jpeg;base64,' + base64.b64encode(open(p, 'rb').read()).decode(), 'upgrade': up, 'src': src}
        except Exception as e: return {'error': str(e)}
    def find_email(self, cid):
        l = self._lead(cid) or {}
        e = C.site_email(l.get('website') or '')
        if e: self.update_lead(cid, {'email': e})
        return {'email': e}
    def sheet_test(self):
        try: return SH.selftest()
        except Exception as e: return {'steps': [{'ok': False, 'msg': str(e)}]}
    def pull_sheet(self):
        if not C.load_settings().get('sheet_push', True): return {'changed': 0}
        try: r = SH.sync(); return {'changed': r['pulled'], **r}
        except Exception as e: return {'error': str(e)}
    def restore_sheet(self):
        try: n = SH.restore(); return {'restored': n}
        except Exception as e: return {'error': str(e)}
    def remove(self, cid):
        C.mutate(lambda L: L.__setitem__(slice(None), [l for l in L if l['channel_id'] != cid]))
        try: C.ls().save_processed_id(cid)   # never suggested again
        except Exception: pass
        return True
    def delete(self, cids):
        """delete one or more leads (also never suggested again). returns them so Undo can put them back"""
        ids = set(cids or []); gone = []
        def f(L):
            keep = []
            for l in L: (gone if l['channel_id'] in ids else keep).append(l)
            L[:] = keep
        C.mutate(f)
        try:
            Ls = C.ls()
            for c in ids: Ls.save_processed_id(c)
        except Exception: pass
        C.sheet_mark(); return {'deleted': len(gone), 'leads': gone}
    def undo_delete(self, leads):
        n = C.add_leads([l for l in leads or [] if l.get('channel_id')])   # all at once: one by one went through the whole list for each (minutes for a few thousand)
        C.sheet_mark(); return {'restored': n}
    def open(self, url):
        if str(url).startswith('http'): webbrowser.open(url)
        return True

    # ---------- phase 2: compose / gmail / follow-ups / jobs ----------
    def _lead(self, cid): return C.get_lead(cid)
    def _save(self, cid, **kw):
        C.patch(cid, **kw)
    def update_lead(self, cid, fields):
        ok = {k: v for k, v in (fields or {}).items() if k in ('email', 'first_name', 'notes', 'draft', 'fields')}
        old = self._lead(cid) or {}
        self._save(cid, **ok)
        if 'email' in ok and ok['email'] != (old.get('email') or ''): self._save(cid, email_check=None)   # the tick belonged to the old address
        if ok.get('email') and old.get('status') == 'bounced' and ok['email'].lower() not in (old.get('bounced_to') or [(old.get('email') or '').lower()]):   # a new address after a bounce: you can email them again
            BO.unschedule(cid)
            self._save(cid, status='new', outreach=None, history=(old.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'new', 'via': 'new address'}],
                       bounced_to=old.get('bounced_to') or [(old.get('email') or '').lower()]); self._sheet_bg(old, status='new')
        if ok.get('email') and ok['email'] != old.get('email'):
            l = self._lead(cid)
            if not l: return True   # deleted meanwhile
            self._sheet_bg(l, contact=' | '.join(x for x in (l.get('email'), l.get('website'), l.get('contacts')) if x)[:400])
        return True
    def engines(self):
        return {'claude': bool(X.claude_cli()), 'model': X.CLAUDE_MODEL, 'capacity': C.load_settings().get('capacity', 'OPEN')}
    def _research(self, cid, force=False):
        """runs (or reuses) the deep research for a lead and saves it on the lead; progress goes to the open lead panel"""
        l = self._lead(cid)
        if not l: raise RuntimeError("That lead isn't in your list any more")
        try: R = RS.research(l, force, log=lambda m: push('research_step', {'cid': cid, 'msg': m}))
        except Exception: push('research_off', {'cid': cid}); raise   # the panel stops saying "Researching…"
        if R is not (l.get('research') or None): self._save(cid, research=R); push('research_done', {'cid': cid, 'research': R})
        return R
    def research(self, cid, force=False):
        try: return {'ok': True, 'research': self._research(cid, bool(force))}
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)}
    _PW = {}; _PWL = threading.Lock(); _PWQ = []; _PWN = 0; _PWT = None   # cid -> Event (being prepared now), queue, worker running (0/1), retry timer
    def prewrite(self, cids, style='best'):
        """Write ahead: while you read one lead, Claude writes the emails for it and the next one in the background, so they're
        already there when you open them (Write with AI takes 20-60 s). One lead at a time (Ritch said no to two at once), only leads with an email
        and nothing written yet."""
        return self._prewrite(cids, style)
    def _prewrite_later(self, cids, style, tries):
        """YouTube is blocking captions: pick these leads up again when it lets go (3 tries), instead of writing from titles"""
        if tries >= 3 or not cids: return
        with self._PWL:
            if self._PWT: self._PWT.cancel()
            t = self._PWT = threading.Timer((RS.blocked_for() or 100) + 20, lambda: self._prewrite(cids, style, tries + 1)); t.daemon = True
        t.start()
    def _prewrite(self, cids, style, tries=0):
        S = C.load_settings()
        if S.get('write_ahead') is False: return {'skip': 'off'}
        if style == 'flick': return {'skip': 'flick style fills fields, nothing to write ahead'}
        cids = [cids] if isinstance(cids, str) else list(cids or [])[:3]
        def need(cid):
            l = self._lead(cid)
            return l if l and l.get('email') and not (l.get('draft') or {}).get('body') and l.get('status', 'new') == 'new' else None
        def ready(): return bool(X.api_key()) or not (X.signin_needed() or time.time() < X._CL_OFF[0] or not X.claude_cli())
        if not ready(): return {'skip': 'claude unavailable'}
        deep = style in ('deep', 'insight', 'seven', 'winner')
        if deep and RS.blocked_for(): self._prewrite_later(cids, style, tries); return {'skip': 'captions blocked'}
        with self._PWL:
            self._PWQ = [c for c in cids if c not in self._PW]   # newest wish replaces the old queue
            new = min(1 - self._PWN, len(self._PWQ)); self._PWN += max(new, 0)
            def go():
                while True:
                    with self._PWL:
                        if not self._PWQ: self._PWN -= 1; return
                        cid = self._PWQ.pop(0)
                        if cid in self._PW: continue
                        ev = self._PW[cid] = threading.Event()
                    try:
                        l = need(cid)
                        if not l or not ready(): continue
                        if self.check_newest(cid).get('changed'): l = need(cid) or l   # found days ago: write about the video that's newest today
                        if deep: self._research(cid); l = self._lead(cid) or l
                        l = dict(l, note_w=None); d = X.write_email(l, S.get('capacity', 'OPEN'), '', 'claude', style or 'best')
                        if d.get('error'):   # winner style: the pattern doesn't hold: say so when you open the lead (Skip is highlighted)
                            if d.get('skip') and not ((self._lead(cid) or {}).get('draft') or {}).get('body'): self._save(cid, skip_reason=d['error'][:300])
                            continue
                        if d.get('engine') not in ('claude', 'api'): continue
                        now = self._lead(cid) or {}
                        if (now.get('draft') or {}).get('body'): continue   # you wrote or typed one meanwhile: yours wins
                        kw = {'note_w': None, 'draft': {'subject': d['subject'], 'body': d['body'], 'subjects': d.get('subjects') or [], 'sources': d.get('sources') or [], 'check': d.get('check') or {}, 'engine': d.get('engine'), 'ahead': True},
                              'transcript': now.get('transcript') or l.get('transcript'), 'transcript_vid': now.get('transcript_vid') or l.get('transcript_vid')}
                        if d.get('first_name') and not now.get('first_name'): kw['first_name'] = d['first_name']; kw['name_guess'] = {'name': d['first_name'], 'conf': 3, 'src': 'Claude: ' + d.get('name_evidence', '')}
                        self._save(cid, **kw)
                        push('prewritten', {'cid': cid, 'd': {k: d.get(k) for k in ('subject', 'body', 'subjects', 'engine', 'issues', 'transcript', 'first_name', 'name_evidence', 'style')}})
                    except (RS.CaptionsBlocked, RS.Offline):
                        with self._PWL: rest = [cid] + self._PWQ; self._PWQ = []
                        self._prewrite_later(rest, style, tries)
                    except Exception: log.warning('write ahead: %s', traceback.format_exc()[-300:])
                    finally:
                        with self._PWL: self._PW.pop(cid, None)
                        ev.set()
        for _ in range(max(new, 0)): threading.Thread(target=go, daemon=True).start()
        return {'ok': True}
    def write(self, cid, extra, engine, style='ask'):
        ev = self._PW.get(cid)
        if ev and not (extra or '').strip() and engine in ('auto', 'claude', None, ''):   # already being written ahead: wait for that one instead of starting over
            ev.wait(150); l = self._lead(cid) or {}; dr = l.get('draft') or {}
            if dr.get('ahead') and dr.get('body'):
                return {'subject': dr['subject'], 'body': dr['body'], 'subjects': dr.get('subjects') or [], 'sources': dr.get('sources') or [], 'check': dr.get('check') or {}, 'engine': dr.get('engine') or 'claude', 'transcript': bool(l.get('transcript')),
                        'issues': X.check(dr['subject'], dr['body'], l, style or 'best'), 'warning': '', 'style': style, 'first_name': l.get('first_name') or ''}
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        try:
            rerr = ''
            if style in ('deep', 'insight', 'seven', 'winner') and (engine != 'template' or style == 'winner'):
                try: self._research(cid); l = self._lead(cid) or l
                except RS.CaptionsBlocked as e:
                    if style == 'winner': self._prewrite_later([cid], style, 0); return {'error': str(e), 'blocked': True}
                    style = 'best'; rerr = str(e)
                except Exception as e:
                    if style == 'winner': log.warning('research failed: %s', e); return {'error': 'No email written: ' + str(e)[:200]}   # one kind of email only: no guess from the title
                    style = 'best'; rerr = 'Research failed (' + str(e)[:120] + '), so this is a best-of-both email'; log.warning('research failed: %s', e)
            l = dict(l, note_w=None)   # a researched email replaces the one-line one
            d = X.write_email(l, C.load_settings().get('capacity', 'OPEN'), extra or '', engine or 'auto', style or 'ask')
            if d.get('error'):
                if d.get('skip'): self._save(cid, skip_reason=d['error'][:300])
                return d
            if d.get('engine') == 'template' and not d.get('from_research') and style not in ('seven', 'winner') and engine != 'template' and C.load_settings().get('fallback_research', True) is not False:
                try:
                    self._research(cid); l = self._lead(cid) or l
                    d2 = X.write_email(l, C.load_settings().get('capacity', 'OPEN'), extra or '', 'template', 'insight' if style == 'insight' else 'deep')
                    if d2.get('from_research'): d2['warning'] = d.get('warning', ''); d = d2
                except Exception as e: log.warning('fallback research failed: %s', e); d['warning'] = (d.get('warning', '') + '; research without AI also failed: ' + str(e)[:120]).strip('; ')
            if rerr: d['warning'] = (rerr + '; ' + d.get('warning', '')).strip('; ')
            kw = {'skip_reason': None, 'note_w': None, 'draft': {'subject': d['subject'], 'body': d['body'], 'sources': d.get('sources') or [], 'check': d.get('check') or {}, 'engine': d.get('engine')}, 'transcript': l.get('transcript'), 'transcript_vid': l.get('transcript_vid')}
            if d.get('first_name') and not l.get('first_name'): kw['first_name'] = d['first_name']; kw['name_guess'] = {'name': d['first_name'], 'conf': 3, 'src': 'Claude: ' + d.get('name_evidence', '')}
            self._save(cid, **kw); return d
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)}
    def write_note(self, cid, note):
        """'one line' email: Ritch types one thing they noticed, the email is written around it (no captions or research needed)"""
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        note = re.sub(r'\s+', ' ', str(note or '')).strip()
        if len(note.split()) < 2: return {'error': 'Type a few words about what you noticed, like "the intro drags until 0:20"'}
        if not (l.get('latest_video') or {}).get('video_id'): return {'error': "This lead has no newest video saved, so there's nothing to point at"}
        try:
            d = X.note_email(l, note)
            if d.get('error'): return d
            self._save(cid, skip_reason=None, noticed=note[:300], note_w=d['note_w'], draft={'subject': d['subject'], 'body': d['body'], 'subjects': d['subjects'], 'sources': [], 'check': d['check'], 'engine': d['engine'], 'note': True})
            return d
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)[:200]}
    def ab_stats(self):
        """the A/B test of the locked email: A = winner, B = winner + portfolio PS. Counted from what really went out."""
        R = {v: {'sent': 0, 'replied': 0, 'sure': 0, 'clients': 0} for v in ('A', 'B')}
        for l in C.leads_ro():
            o = l.get('outreach') or {}
            if o.get('style') != 'winner' or not o.get('sent_at') or o.get('variant') not in R or l.get('status') == 'bounced': continue   # it never arrived
            r = R[o['variant']]; r['sent'] += 1
            if l.get('status') in ('replied', 'pitched', 'meeting', 'client') or l.get('reply_kind'): r['replied'] += 1
            if l.get('reply_kind') == 'sure' or l.get('trial'): r['sure'] += 1
            if l.get('status') == 'client': r['clients'] += 1
        for r in R.values(): r['reply_rate'] = round(100 * r['replied'] / r['sent'], 1) if r['sent'] else 0; r['sure_rate'] = round(100 * r['sure'] / r['sent'], 1) if r['sent'] else 0
        n = min(R['A']['sent'], R['B']['sent'])
        R['verdict'] = ('Too early: about 200 sends each before you judge (' + str(n) + ' so far)') if n < 200 else \
            ('A (no portfolio) is winning' if R['A']['sure_rate'] > R['B']['sure_rate'] else 'B (portfolio PS) is winning' if R['B']['sure_rate'] > R['A']['sure_rate'] else 'A tie so far')
        R['on'] = C.load_settings().get('ab_test', True) is not False
        try: R['has_link'] = any(len(r) > 1 and str(r[1]).startswith('http') for r in BO._lines('samples'))   # version B needs a sample link to show
        except Exception: R['has_link'] = False
        return R
    def set_ab_test(self, on):
        S = C.load_settings(); S['ab_test'] = bool(on); C.save_settings(S); return True
    def trial_block(self, cid):
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        b = X.trial_block(l)
        return {'ok': True, 'block': b} if b else {'error': 'No research for this lead yet'}
    def paste_prompt(self, cid, style=None):
        """the 7-minute email as one prompt for free Claude (when your plan is used up): researches first if needed (works without AI)"""
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        try:
            if not (l.get('research') or {}).get('brief'): self._research(cid); l = self._lead(cid) or l
            if style == 'winner': return {'ok': True, 'prompt': X.winner_paste_prompt(l), 'check': X.winner_check(l)}
            return {'ok': True, 'prompt': X.paste_prompt(l), 'check': X.seven_check(l)}
        except Exception as e: return {'error': str(e)[:200]}
    def use_answer(self, cid, text, style=None):
        """free Claude's reply pasted back into the lead's draft: same checks, same A/B version, same picture spot"""
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        try:
            p = X.parse_answer(text)
            if p.get('skip'): self._save(cid, skip_reason=('Free Claude: ' + p['skip'])[:300]); return {'error': 'Free Claude says skip this lead: ' + p['skip'][:200], 'skip': True}
            if p.get('error'): return p
            l = dict(l, note_w=None); body, subj, v = X.shorten_titles(l, p['body']), X.shorten_titles(l, p['subject'], True) or (l.get('draft') or {}).get('subject') or '', 'A'
            if style == 'winner':
                v = X.ab_variant(l)
                if v == 'B' and 'PS. Portfolio:' not in body: body = body.rstrip() + '\n\nPS. Portfolio: ' + X.portfolio_link(l)
            if '[IMAGE]' not in body and style in ('winner', 'seven'):
                body = re.sub(r'(into my timeline[^\n]*:)\s*\n', r'\1\n\n[IMAGE]\n\n', body, 1) if 'into my timeline' in body else \
                       re.sub(r'\s*(Want to see what I mean\?)', r'\n\n[IMAGE]\n\n\1', body, 1) if 'Want to see what I mean?' in body else body
            ck = (X.winner_check(l) if style == 'winner' else X.seven_check(l)) or {}
            if p.get('trial_fix') and style == 'winner': ck = dict(ck, trial_fix=p['trial_fix'])
            if p.get('check_text'): ck = dict(ck, note=p['check_text'][:300])
            iss = X.check(subj, body, l, style or 'ask')
            self._save(cid, skip_reason=None, note_w=None, draft={'subject': subj, 'body': body, 'sources': [], 'check': ck, 'engine': 'free-claude'})
            return {'ok': True, 'subject': subj, 'body': body, 'check': ck, 'issues': iss, 'engine': 'free-claude', 'variant': v}
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)[:200]}
    def find_name(self, cid):
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        if not l.get('about'):   # older leads: fetch their about + video info once (2 quota units)
            try:
                L = C.ls(); info = L.get_channel_info(cid) or {}; vids = C.Run().videos(cid, 15) or []
                l['about'] = (info.get('description') or '')[:1500]; l['video_titles'] = [v.get('title') for v in vids]
                l['video_snips'] = '\n'.join((v.get('description') or '')[:600] for v in vids[:6])[:2500]
                self._save(cid, about=l['about'], video_titles=l['video_titles'], video_snips=l['video_snips'])
            except Exception: pass
        d = X.find_name(l)
        if d.get('first_name'): self._save(cid, first_name=d['first_name'], name_guess={'name': d['first_name'], 'conf': 3, 'src': d.get('evidence', '')})
        return d
    def push_sheet(self, cids=None):
        try: r = SH.sync(); return {'pushed': r['added'], 'dupes': 0, 'updated': r['updated'], 'errors': []}
        except Exception as e: return {'pushed': 0, 'dupes': 0, 'errors': [str(e)]}
    def similar(self, cid):
        if self.run: return {'error': 'A search is already running'}
        self.run = C.Run(push); C.SEARCHING[0] = 1
        def go():
            try: C.ls(); self.run.similar(cid)
            except Exception as e: log.error(traceback.format_exc()); push('error', str(e)); self._broke()
            finally: self.run = None; C.SEARCHING[0] = 0; self._after_run()
        threading.Thread(target=go, daemon=True).start(); return {'ok': True}
    def recheck(self, subject, body, style='ask'): return X.check(subject or '', X.fix(body or ''), None, style or 'ask')
    def selfie(self, cid):
        try:
            p = X.selfie(self._lead(cid))
            return {'path': p, 'img': 'data:image/jpeg;base64,' + base64.b64encode(open(p, 'rb').read()).decode()}
        except Exception as e: return {'error': str(e)}
    def frame_ready(self, cid, src='frame1'):
        l = self._lead(cid) or {}
        return str(src).startswith('frame') and X.frame_ready(l, int(str(src)[5:] or 1))
    def selfie_setup(self):
        r = WIN.create_file_dialog(_OPEN(), file_types=('Images (*.jpg;*.jpeg;*.png)',))
        if not r: return None
        p = r[0] if isinstance(r, (list, tuple)) else r
        try: q = X.keep_selfie(p)
        except Exception: return {'error': "Couldn't open that photo (maybe an iPhone HEIC or a damaged file). Pick a JPG or PNG. Nothing was changed"}
        S = C.load_settings(); S['selfie_path'] = q; S['monitor'] = None; C.save_settings(S)
        def f(L):   # corners saved on a lead belong to the old photo
            for x in L:
                if (x.get('selfie_params') or {}).get('quad'): x['selfie_params'] = {k: v for k, v in x['selfie_params'].items() if k != 'quad'}
        if any((x.get('selfie_params') or {}).get('quad') for x in C.leads_ro()): C.mutate(f)
        return {'img': 'data:image/jpeg;base64,' + base64.b64encode(open(q, 'rb').read()).decode()}
    def selfie_base(self):
        p = C.load_settings().get('selfie_path')
        if not p or not os.path.exists(p): return None
        from PIL import Image
        try: w, h = Image.open(p).size
        except Exception: w = h = 0
        return {'img': 'data:image/jpeg;base64,' + base64.b64encode(open(p, 'rb').read()).decode(), 'monitor': C.load_settings().get('monitor'), 'w': w, 'h': h,
                'fx': dict(X.FX_DEFAULT, **(C.load_settings().get('selfie_fx') or {}))}
    def set_monitor(self, pts):
        S = C.load_settings(); S['monitor'] = pts; C.save_settings(S); return True
    def set_capacity(self, m):
        S = C.load_settings(); S['capacity'] = m; C.save_settings(S); return True
    def _is_me(self, email):
        """an email to yourself = a test: no duplicate warning, and the lead isn't marked as emailed"""
        e = (email or '').strip().lower()
        if not e: return False
        mine = {x.lower() for x in (C.load_settings().get('my_emails') or [])}
        if os.path.exists(os.path.join(C.DATA, 'gmail_token.json')):
            try: mine.add(X._me(X.gmail()))
            except Exception: pass
        return e in mine
    def draft(self, cid, subject, body, with_selfie, style='ask', force=False):
        l = self._lead(cid)
        if not l: return {'error': "That lead isn't in your list any more"}
        dup = [x for x in C.leads_ro() if x['channel_id'] != cid and (x.get('email') or '').lower() == (l.get('email') or '').lower() and x.get('outreach')]
        test = self._is_me(l.get('email'))
        if l.get('email') and dup and not force and not test:
            return {'error': f"You already emailed {l['email']} for \"{dup[0]['title']}\" (same owner?). Click Open in Gmail again to send anyway.", 'dup': True}
        try:
            img, note = None, ''
            if with_selfie:
                try: img = X.selfie(l)
                except Exception as e: note = "The picture couldn't be made, so it is not in the email"; log.warning('picture: %s', e)
            o0 = l.get('outreach') or {}
            d = X.make_draft(l, subject, X.fix(body), img, l.get('test_draft') if test else (o0.get('draft_id') if l.get('status') == 'drafted' or not o0.get('sent_at') else None))
            if test: self._save(cid, test_draft=d.get('draft_id')); return {'ok': True, 'note': note, 'test': True, 'message_id': d.get('message_id')}   # test to yourself: lead stays as it was (same test draft reused)
            now = C._now().isoformat()[:19]
            self._save(cid, status='drafted', outreach={'subject': subject, 'text': _text_id(subject, body, l.get('email')), 'thread_id': d['thread_id'], 'message_id': d.get('message_id'), 'draft_id': d.get('draft_id'), 'draft_at': now, 'followups': [], 'style': style or 'ask', **({} if (l.get('draft') or {}).get('note') else {'variant': 'B' if 'PS. Portfolio:' in (body or '') else 'A'} if style == 'winner' else {})},
                       history=(l.get('history') or []) + [{'t': now, 'status': 'drafted'}])
            return {'ok': True, 'note': note}
        except Exception as e: log.error(traceback.format_exc()); return {'error': str(e)}
    _sync_lock = threading.Lock()
    def sync_gmail(self, auto=False):
        """drafted->contacted when you hit send, contacted->replied when they answer, then create due follow-up drafts"""
        if not Api._sync_lock.acquire(blocking=False): return {'sent': 0, 'replied': 0, 'followups': 0, 'linked': 0, 'errors': [], 'busy': True}
        t0 = time.time()
        try:
            r = self._sync_gmail(auto=auto)
            if not any(str(e).startswith('Gmail:') for e in r.get('errors', [])): _SYNC_OK[0] = t0   # replies up to t0 are known
            return r
        finally: Api._sync_lock.release()
    _last_sheet = [0.0]; _late_t = [0.0]
    @staticmethod
    def _late(l): return l.get('status') in ('no_answer', 'skip') and bool((l.get('outreach') or {}).get('thread_id') and (l.get('outreach') or {}).get('sent_at'))
    @staticmethod
    def _moved_to(l, nt, ti):
        """their answer is in another conversation: follow that one, and keep what you sent in the first"""
        o = dict(l['outreach']); mine = [t.isoformat() for t in ti['mine']]
        if len(mine) > 1 + len(o.get('followups') or []): o['followups'] = mine[1:4]
        for k in ('fu_ready', 'fu_at'): o.pop(k, None)
        return dict(o, first_thread=o['thread_id'], thread_id=nt)
    def _sync_gmail(self, only=None, force=False, auto=False):
        out = {'sent': 0, 'replied': 0, 'followups': 0, 'linked': 0, 'errors': [], 'why': {}}
        why = lambda l, m: out['why'].__setitem__(l['title'], m)
        try: sent_to = X.sent_recipients()   # one quick look at who you've emailed, instead of one Gmail search per lead
        except Exception as e: sent_to = set(); out['errors'].append(f'Gmail: {e}')
        late = set()   # "No answer" and "Skipped" people you did email: a reply after the last follow-up was never noticed
        if not out['errors'] and any(self._late(x) for x in C.leads_ro()) and (not auto or time.time() - Api._late_t[0] > 1800):
            try:
                S_ = C.load_settings(); late = X.inbound_threads(14 if S_.get('late_v1') else 180); Api._late_t[0] = time.time()
                if not S_.get('late_v1'): S_ = C.load_settings(); S_['late_v1'] = True; C.save_settings(S_)
            except Exception as e: log.info(f'late replies: {e}')
        gone, seen_ok, dead = [], 0, bool(re.search(r'(?i)invalid_grant|expired or revoked|signed out|not connected|reconnect|not set up|reach google|unable to find the server|getaddrinfo|network|WinError 100|timed out|401', ' '.join(out['errors'])))   # signed out or offline: no point in asking for hundreds of conversations one by one
        import copy
        for l in [copy.deepcopy(x) for x in C.leads_ro() if (x.get('email') or '').lower() in sent_to]:   # emails you sent yourself in Gmail: attach that conversation so follow-ups reply to it
            if l.get('email') and l['email'].lower() in sent_to and not (l.get('outreach') or {}).get('thread_id') and l.get('status') in ('new', 'contacted', 'followup', 'replied', 'pitched'):
                try:
                    f = X.find_sent_thread(l['email'])
                    if f:
                        st = 'replied' if f['replied'] else ('contacted' if l['status'] == 'new' else l['status'])
                        self._save(l['channel_id'], status=st, outreach={'thread_id': f['thread_id'], 'sent_at': f['sent_at'], 'subject': f['subject'],
                                   'followups': f['followups'][:3], 'style': 'warm' if l.get('mode') == 'manual' else 'ask', 'linked': True})
                        out['linked'] += 1
                        if st != l['status']: self._sheet_bg(l, status=st)
                except Exception as e: out['errors'].append(f"{l['title']}: {e}")
        if not dead and not only:   # someone answered in a new email: follow that conversation from now on
            try:
                wrote = X.wrote_lately(known={(x.get('outreach') or {}).get('thread_id') for x in C.leads_ro()} | {None})
                for l in [copy.deepcopy(x) for x in C.leads_ro() if (x.get('email') or '').lower() in wrote and (x.get('outreach') or {}).get('thread_id') and (x.get('status') in ('contacted', 'followup') or self._late(x))]:
                    nt = X.elsewhere(l)
                    if nt: self._save(l['channel_id'], outreach=self._moved_to(l, nt, X.thread_info(l))); late.add(nt)
            except Exception as e: log.info('answers in a new email: %s', e)
        todo = [copy.deepcopy(x) for x in C.leads_ro() if (x.get('outreach') or {}).get('thread_id') or x.get('status') in ('contacted', 'followup')] if not dead else []   # copies: changed below
        fails = 0
        try: X.prefetch_threads([(l.get('outreach') or {}).get('thread_id') for l in todo if (not only or l['channel_id'] == only)
                                 and (l.get('status') in ('drafted', 'contacted', 'followup', 'replied', 'pitched', 'meeting') or self._late(l) and l['outreach']['thread_id'] in late)])
        except Exception as e: log.info(f'thread prefetch skipped: {e}')
        for l in todo:
            if only and l['channel_id'] != only: continue
            now_ = self._lead(l['channel_id'])
            if not now_ or now_.get('status') != l.get('status') or now_.get('outreach') != l.get('outreach'): continue   # you changed (or sent, or deleted) this one while Gmail was being read: your change wins, the next check looks again
            o = l.get('outreach') or {}
            if l.get('status') in ('contacted', 'followup') and not o.get('thread_id'):
                why(l, "can't find this email in your Gmail Sent folder (sent from another account, or to a different address?)"); continue
            if not o.get('thread_id') or l.get('status') not in ('drafted', 'contacted', 'followup', 'replied', 'pitched', 'meeting') and not (self._late(l) and o['thread_id'] in late): continue
            try:
                if self._late(l):
                    ti = X.thread_info(l); known = max([str(h.get('t') or '')[:19] for h in (l.get('history') or []) if h.get('status') == l['status']] + [str(l.get('replied_at') or '')[:19]])
                    if not ti['theirs'] or ti['last_me'] or ti['their_last_t'].isoformat()[:19] <= known: continue   # nothing new since you (or the app) closed it
                    l['replied_at'] = None   # the trial clock starts now
                if l['status'] in ('replied', 'pitched', 'meeting'):   # stage B/C: they engaged (or got a price) and went quiet
                    ti = X.thread_info(l); key = 'bc_' + l['status']
                    if ti['their_last_t'] and o.get('bc_since') != ti['their_last_t'].isoformat():   # they wrote again: new quiet streak
                        since_, fresh_ = BO._dt(l.get('replied_at')), ti['their_last_t']; fresh_ = not ti['last_me'] and (bool(o.get('bc_since')) or bool(since_ and fresh_ > since_)); rs = rk = ''   # not the first reply again (that one had its alert)
                        o['bc_since'] = ti['their_last_t'].isoformat(); o[key] = []; self._save(l['channel_id'], outreach=o)
                        try:   # read what they said this time ("no thanks" after a yes, or "actually yes" after a no)
                            rs = BO.their_last_reply(l); rk = BO.kind_of(rs, (l.get('outreach') or {}).get('style')) if rs else ''
                            if rs: l['reply_kind'], l['reply_snip'] = rk, rs[:240]; self._save(l['channel_id'], reply_kind=rk, reply_snip=rs[:240])
                        except Exception as e: log.warning('reply read: %s', e)
                        if fresh_:   # the call time, the price talk: only the first reply ever reached your phone. Their words stay out of it: alerts go through ntfy.sh
                            out['again'] = out.get('again', 0) + 1; out.setdefault('again_from', []).append(l.get('title') or '')
                            threading.Thread(target=BO.notify, args=(f"{l.get('title')} wrote again", {'price': 'They asked about price.', 'no': 'Looks like a no this time.'}.get(rk, 'Answer them fast.') + ' SwipeReach > Follow-ups.'), daemon=True).start()
                    old_ = bool(ti['has_draft'] and not ti['last_me'] and ti.get('draft_t') and ti['their_last_t'] and ti['draft_t'] < ti['their_last_t'])   # that draft is from before their newest message: not an answer to it
                    st_ = {'answered': bool(ti['last_me']), 'nudge': bool(ti['last_me'] and ti['has_draft'] and l['status'] != 'meeting'), 'reply_drafted': bool(ti['has_draft'] and not ti['last_me'] and not old_)}   # you sent your answer (or they wrote again): the Follow-ups page stops / starts asking for one
                    if ti['last_t'] and any(bool(l.get(k)) != v for k, v in st_.items()): l.update(st_); self._save(l['channel_id'], **st_)
                    if l.get('reply_snip'):   # replies read before the v64 reader (e.g. "No, thank you!" was taken as a question): read the saved text again
                        rk2 = BO.kind_of(BO._new_words(l['reply_snip']), (l.get('outreach') or {}).get('style'))   # saved before v65, a snip could still hold the start of your quoted email
                        if rk2 != l.get('reply_kind'): l['reply_kind'] = rk2; self._save(l['channel_id'], reply_kind=rk2)
                    if l['status'] == 'meeting': continue   # a call is booked: tell when they write ("can we move it?"), never nudge
                    if l.get('reply_kind') == 'no':   # they said no thanks: never nudge them (your one-line thank-you made you "last" and a nudge went out a day later)
                        why(l, 'said no thanks: no follow-ups'); continue
                    n = len(o.get(key, []))
                    if ti['last_me'] and not ti['has_draft'] and ti['last_t']:
                        if n >= 5 and C._now() - ti['last_t'] >= _d(2, l=l):
                            self._save(l['channel_id'], status='no_answer', history=(l.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'no_answer'}]); self._sheet_bg(l, status='no_answer'); continue
                        if n < 5 and C._now() - ti['last_t'] >= _d(X.STAGE_BC[n], True, l=l):
                            did = X.followup_draft(l, 0, X.bc_text(l['status'], n, l.get('first_name') if n in (0, 2, 3) else '')); self._save(l['channel_id'], nudge=True)   # you send these yourself: it's a live conversation
                            o.setdefault(key, []).append(C._now().isoformat()); self._save(l['channel_id'], outreach=o); out['followups'] += 1
                    continue
                ti = X.thread_info(l); has_draft = ti['has_draft']; seen_ok += 1
                if (ti['theirs'] or ti['bounced']) and not o.get('first_thread'):   # the last email went out (at 9am, or from Gmail) and they answered before this check: it still counts as sent
                    cold = [t.isoformat() for t in ti['mine'] if not ti['theirs'] or t < ti['theirs'][0]]
                    if cold and (not o.get('sent_at') or len(cold) - 1 > len(o.get('followups') or [])):
                        o['sent_at'] = cold[0]; o['followups'] = cold[1:4]; self._save(l['channel_id'], outreach=o)
                if ti['bounced'] and not ti['theirs']:   # address doesn't exist: stop, don't count as a reply
                    self._save(l['channel_id'], status='bounced', bounced_to=sorted(set((l.get('bounced_to') or []) + [(l.get('email') or '').lower()]) - {''}), email_check=None); out['bounced'] = out.get('bounced', 0) + 1; continue
                if not ti['theirs'] and ti['mine'] and l['status'] in ('contacted', 'followup'):   # before a follow-up (and now and then while one waits in Drafts): did they answer in a new email?
                    k_ = len(ti['mine']) - 1
                    if has_draft or C._now() - ti['mine'][-1] >= _d((X.STAGE_A + [2])[min(k_, 3)], True, l=l):
                        try: nt = X.elsewhere(l, 1800 if has_draft or k_ >= 3 else 600)
                        except Exception as e: nt = None; log.info(f'answer in a new email: {e}')
                        if nt:
                            o = l['outreach'] = self._moved_to(l, nt, ti); self._save(l['channel_id'], outreach=o); ti = X.thread_info(l); has_draft = ti['has_draft']
                if ti['theirs']:
                    rk, rs = '', ''
                    try: rs = BO.their_last_reply(l); rk = BO.kind_of(rs, (l.get('outreach') or {}).get('style')) if rs else ''
                    except Exception as e: log.warning('reply read: %s', e)
                    if self._late(l) and ti['their_last_t'] and C._now() - ti['their_last_t'] > C.timedelta(days=10):   # an old reply found by the look back: show it, start nothing (no draft, no trial clock, no lookalike search, no alert each)
                        at = ti['their_last_t'].isoformat()[:19]
                        if rk == 'no': self._save(l['channel_id'], reply_kind=rk, reply_snip=(rs or '')[:240], replied_at=ti['their_last_t'].isoformat()); continue   # a "no" stays closed
                        self._save(l['channel_id'], status='replied', history=(l.get('history') or []) + [{'t': at, 'status': 'replied', 'via': 'gmail'}], answered=False, reply_drafted=False, hidden_why=None, reply_kind=rk,
                                   reply_snip=(rs or '')[:240], replied_at=ti['their_last_t'].isoformat(), late_reply=at[:10]); self._sheet_bg(l, status='replied'); BO.unschedule(l['channel_id']); out['late'] = out.get('late', 0) + 1; continue
                    self._save(l['channel_id'], status='replied', history=(l.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'replied', 'via': 'gmail'}], answered=bool(ti['last_me']), reply_drafted=False, hidden_why=None, reply_kind=rk, reply_snip=(rs or '')[:240], replied_at=l.get('replied_at') or C._now().isoformat()); out['replied'] += 1   # replied_at: the 24 h clock for the trial edit
                    if l.get('late_reply'): self._save(l['channel_id'], late_reply=None)
                    if rk == 'sure' and (l.get('outreach') or {}).get('style') == 'winner' and not l.get('trial'): self._save(l['channel_id'], trial={'at': C._now().isoformat(), 'block': X.trial_block(l)})   # 'sure': the 20 second trial is due (AssetFlow reads the block)
                    BO.unschedule(l['channel_id'])   # they answered: a follow-up that was timed to send must not go out
                    if rk != 'no': self._auto_look(l['channel_id'])
                    if ti['last_me']: continue   # you already answered (from your phone): no second answer, no "answer them" alert
                    if any(x['channel_id'] != l['channel_id'] and (x.get('outreach') or {}).get('thread_id') == l['outreach'].get('thread_id') for x in C.leads_ro()): continue   # same person as another lead: one answer and one alert is enough
                    if C.load_settings().get('reply_autodraft', True) and rs and rk != 'no':
                        def _auto(cid=l['channel_id']):
                            try:
                                lead = self._lead(cid) or {}
                                if lead.get('reply_drafted'): return
                                r = BO.reply_draft(lead)
                                if r.get('draft_id'): self._save(cid, reply_drafted=True, reply_engine=r.get('engine', '')); push('synced', {'reply_drafted': 1})
                            except Exception as e: log.warning('auto reply draft: %s', e)
                        threading.Thread(target=_auto, daemon=True).start()
                    msg = {'sure': (f"{l.get('title')} said sure!", 'Make their 15-20 second edit now: a fast answer wins. SwipeReach > Follow-ups has your reply ready.'),
                           'price': (f"{l.get('title')} asked about price", 'Offer the free 15-20 second edit first. SwipeReach > Follow-ups has a reply ready.'),
                           'no': (f"{l.get('title')} replied (not now)", 'Thank them in one line. SwipeReach > Follow-ups.')}.get(rk, (f"{l.get('title')} replied!", 'Open SwipeReach > Follow-ups to answer them fast.'))
                    threading.Thread(target=BO.notify, args=msg, daemon=True).start()
                    continue
                if not ti['mine']:   # still sitting in Drafts
                    if l['status'] != 'drafted':   # you clicked "I sent it" but Gmail never sent it: put it back so follow-ups don't count from a send that didn't happen
                        self._save(l['channel_id'], status='drafted'); self._sheet_bg(l, status='drafted')
                        why(l, 'marked as sent, but it is still in your Gmail Drafts: moved back to Drafted. Send it from Gmail first')
                    else: why(l, 'still in your Gmail Drafts, not sent yet')
                    continue
                mine = ti['mine']
                if l['status'] == 'drafted':
                    o['sent_at'] = mine[0].isoformat(); l['status'] = 'contacted'; out['sent'] += 1; out.setdefault('sent_to', []).append(l['title'])
                    self._save(l['channel_id'], status='contacted', outreach=o); self._sheet_bg(l, status='contacted')
                o['sent_at'] = mine[0].isoformat()   # real send time, not when you pressed Check Gmail
                nf = len(mine) - 1; o['followups'] = [t.isoformat() for t in mine[1:]]
                if o.get('fu_ready') is not None and nf > o['fu_ready']: o.pop('fu_ready', None)   # you sent the follow-up that was waiting
                o['next_due'] = (mine[-1] + _d(X.STAGE_A[nf], True, l=l)).isoformat() if nf < 3 else None   # shown on the Follow-ups page
                if nf and o.get('fu_marked') != nf: o['fu_marked'] = nf; self._sheet_bg(l, status='followup')
                self._save(l['channel_id'], outreach=o)
                if has_draft:   # one follow-up waiting at a time
                    if o.get('fu_ready') is None and nf >= 0 or o.get('fu_gone') or o.get('fu_stop'): o['fu_ready'] = nf; o.pop('fu_gone', None); o.pop('fu_stop', None); self._save(l['channel_id'], outreach=o)
                    why(l, 'a follow-up draft is waiting in Gmail Drafts: open it and press Send'); continue
                since = C._now() - mine[-1]   # timed from when you actually SENT the last one
                if nf >= 3:
                    if since >= _d(2, l=l): self._save(l['channel_id'], status='no_answer', history=(l.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'no_answer'}]); self._sheet_bg(l, status='no_answer')
                    continue
                if not force and (o.get('fu_stop') or o.get('fu_ready') == nf):   # the follow-up was in Drafts and is gone without being sent: you deleted it. It used to be written again on the next check, every time
                    if not o.get('fu_stop'):
                        if not o.get('fu_gone'): o['fu_gone'] = C._now().isoformat(); self._save(l['channel_id'], outreach=o); continue   # look again in a few minutes: Gmail may just be slow showing a send
                        if C._now() - C.datetime.fromisoformat(o['fu_gone']) < C.timedelta(minutes=4): continue
                        for k in ('fu_gone', 'fu_ready', 'fu_at'): o.pop(k, None)
                        o['fu_stop'] = True; o['next_due'] = None; BO.unschedule(l['channel_id']); self._save(l['channel_id'], outreach=o)
                    why(l, 'you deleted the follow-up draft: no more follow-ups for them')
                    if since >= _d(6, l=l): self._save(l['channel_id'], status='no_answer', history=(l.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'no_answer'}]); self._sheet_bg(l, status='no_answer')
                    continue
                for k in ('fu_gone', 'fu_stop'): o.pop(k, None)
                due = _d(X.STAGE_A[nf], True, l=l)
                if since >= due or force:
                    did = X.followup_draft(l, nf); out['followups'] += 1; o['fu_ready'] = nf; self._time_fu(l, did, o); self._save(l['channel_id'], outreach=o)
                else:
                    h = (due - since).total_seconds() / 3600
                    why(l, f"follow-up {nf + 1} is due in {h:.0f}h (timed from when Gmail actually sent your last email)" if h >= 1 else f"follow-up {nf + 1} is due in {max(1, h * 60):.0f} min")
            except Exception as e:
                if re.search(r'(?i)\b404\b|not ?found', str(e)): gone.append(l); continue   # the draft / conversation isn't in this Gmail any more
                out['errors'].append(f"{l['title']}: {e}"); log.error(traceback.format_exc()); fails += 1
                if fails >= 8 and not seen_ok: break   # Gmail refuses everything right now: the next check tries again
        if out.get('late'):
            n_ = out['late']; m_ = f"{n_} {'person' if n_ == 1 else 'people'} replied after the app had stopped looking. They're on the Follow-ups page with the date. Nothing was sent or drafted."
            push('notice', m_); push('rescored', n_); threading.Thread(target=BO.notify, args=('Older replies found', m_), daemon=True).start()
        for l in gone:   # you deleted the draft in Gmail: the lead goes back to "To email" (it said "send it" forever and every check showed an error)
            if l['status'] == 'drafted' and seen_ok and not (l.get('outreach') or {}).get('sent_at'):   # seen_ok: another conversation was found, so it's the right Gmail account
                self._save(l['channel_id'], status='new', outreach=None, history=(l.get('history') or []) + [{'t': C._now().isoformat()[:19], 'status': 'new', 'via': 'draft deleted'}]); self._sheet_bg(l, status='new')
                why(l, 'you deleted the draft in Gmail: back in To email')
            else: why(l, 'this conversation is no longer in the connected Gmail (deleted, or sent from another account)')
        quiet = auto and not (out['sent'] or out['replied'] or out['followups'] or out['linked'] or out['errors'] or out.get('bounced'))
        try:   # what happened, per lead, in SwipeReach\\logs\\gmail.log (so problems can be fixed)
            if quiet: raise StopIteration
            d = os.environ.get('SR_LOG_DIR') or os.path.join(HERE, 'logs'); os.makedirs(d, exist_ok=True)
            gp = os.path.join(d, 'gmail.log')
            if os.path.exists(gp) and os.path.getsize(gp) > 600_000:   # keep the newest ~300 KB
                with open(gp, 'rb') as f: f.seek(-300_000, 2); tail = f.read()
                with open(gp, 'wb') as f: f.write(tail[tail.find(b'\n') + 1:])
            with open(gp, 'a', encoding='utf-8') as f:
                f.write(time.strftime('%Y-%m-%d %H:%M:%S ') + json.dumps({k: v for k, v in out.items()}, ensure_ascii=False, default=str) + '\n')
        except Exception: pass
        try:   # sheet: every check when you press it, at most every 10 min in the background
            if C.load_settings().get('sheet_push', True) and (not auto or time.time() - Api._last_sheet[0] > 600 or not quiet):
                Api._last_sheet[0] = time.time(); out['sheet'] = SH.sync()['pulled']
        except Exception: pass
        return out
    def followup_now(self, cid):
        """make this lead's next follow-up draft right now, whatever the timer says (testing, or you just want to nudge them early)"""
        if not Api._sync_lock.acquire(timeout=20): return {'error': 'Gmail check is busy, try again in a moment'}
        try:
            r = self._sync_gmail(only=cid, force=True)
            if r['followups']: self.open_drafts(auto=True)
            return r
        finally: Api._sync_lock.release()
    def _time_fu(self, l, did, o):
        """setting fu_autosend: the follow-up draft sends itself at 9-10 AM the creator's time on a weekday (when people read email)"""
        if not did or not C.load_settings().get('fu_autosend'): o.pop('fu_at', None); return
        at = BO.their_morning(l); BO.schedule(l['channel_id'], did, at); o['fu_at'] = at.isoformat()
    def set_auto_lookalikes(self, on):
        S = C.load_settings(); S['auto_lookalikes'] = bool(on); C.save_settings(S); return True
    def categories(self):
        import sr_category as K
        return K.LABELS
    def set_niche(self, cid, niche):
        """you know better: your category sticks (re-checks never change it again)"""
        n = (niche or '').strip()[:60]
        if not n: return False
        l = self._lead(cid) or {}
        C.patch(cid, niche=n, niche_lock=True, niche_why='you set it', proof=C.proof_for(n, l.get('mode', 'business'))); return True
    def _auto_look(self, cid):
        """someone replied or became a client: people like them are worth emailing. Finds lookalikes in the background
        (their featured channels + creators commenting on their videos, about 1-3 quota units). Max 6 a day."""
        S = C.load_settings()
        if not S.get('auto_lookalikes', True) or cid in set(S.get('lookalike_done') or []) or cid in _LOOK_Q: return
        today = time.strftime('%Y-%m-%d'); n = int(S.get('auto_look_n') or 0) if S.get('auto_look_day') == today else 0
        if n >= 6: return
        S['auto_look_day'] = today; S['auto_look_n'] = n + 1; C.save_settings(S); _LOOK_Q.add(cid)
        def go():
            try:
                for _ in range(240):   # a search you're running goes first (waits up to 2 h)
                    if not self.run: break
                    time.sleep(30)
                lead = self._lead(cid)
                if not lead: return
                with _LOOK_LK:
                    C.ls(); found = BO.lookalikes(C.Run(lambda *a, **k: None), seeds=[lead])
                if found:
                    push('notice', f"{len(found)} new lead{'s' if len(found) > 1 else ''} like {lead.get('title')} (they replied, so channels like theirs are worth emailing)"); push('rescored', len(found))
            except Exception as e: log.warning('auto lookalikes: %s', e)
            finally: _LOOK_Q.discard(cid)
        threading.Thread(target=go, daemon=True).start()
    def set_fu_autosend(self, on):
        S = C.load_settings(); S['fu_autosend'] = bool(on); C.save_settings(S)
        wait = [l for l in C.leads_ro() if l.get('status') in ('contacted', 'followup') and (l.get('outreach') or {}).get('fu_ready') is not None]
        if on: return {'waiting': len(wait)}
        q = {x['cid'] for x in BO.queue()}; n = 0
        for l in wait:   # switched off: the ones already timed must stay in Drafts too (they still went out by themselves)
            if l['channel_id'] in q: BO.unschedule(l['channel_id']); n += 1
            if l['outreach'].get('fu_at'): self._save(l['channel_id'], outreach={k: v for k, v in l['outreach'].items() if k != 'fu_at'})
        return {'stopped': n}
    def set_reply_autodraft(self, on):
        S = C.load_settings(); S['reply_autodraft'] = bool(on); C.save_settings(S); return True
    def set_fu_test(self, on):
        S = C.load_settings(); S['fu_test'] = bool(on); S['fu_test_at'] = C._now().isoformat()[:19] if on else None; C.save_settings(S); return S['fu_test_at']
    def triage(self, text, engine):
        d = X.triage_job(text, C.load_settings().get('capacity', 'OPEN'), engine or 'auto'); d['contacts'] = X.extract_contacts(text); return d
    def copy(self, text):
        try:
            import subprocess; subprocess.run('clip', input=text, text=True, encoding='utf-16', shell=True, creationflags=0x08000000); return True
        except Exception: return False

def _text_id(subject, body, email):
    import hashlib
    return hashlib.md5('\n'.join(re.sub(r'\s+', ' ', str(x or '')).strip() for x in (subject, body, email)).encode('utf-8', 'ignore')).hexdigest()[:12]
def _fast(l):
    """test mode counts only for your own address and for emails first sent after you switched it on: with it on, every real lead
    used to get its follow-ups within minutes and be marked No answer"""
    S = C.load_settings()
    if not S.get('fu_test'): return False
    t = (l.get('outreach') or {}).get('sent_at') or next((h.get('t') for h in l.get('history') or [] if h.get('status') == 'contacted'), '')
    if S.get('fu_test_at') and str(t)[:19] >= S['fu_test_at']: return True
    return bool(l.get('email')) and bool(API) and API._is_me(l['email'])
def _d(days, early=False, l=None):
    """follow-up timing. Test mode (Follow-ups page): 1 day = 1 minute, so you can run the whole cycle on yourself in a few minutes"""
    if _fast(l or {}): return C.timedelta(minutes=days)
    return C.timedelta(days=days) - (C.timedelta(hours=2) if early else C.timedelta(0))

def _repair_sheet_removed():
    """bug fix (Oct 31): sheet sync wrongly marked leads 'Removed' while Find was adding them. Put them back where they were."""
    S = C.load_settings()
    if S.get('fix_sheet_removed'): return
    def f(L):
        n = 0
        for l in L:
            h = l.get('history') or []
            if l.get('status') == 'removed' and h and h[-1].get('via') == 'sheet' and h[-1].get('status') == 'removed':
                prev = next((x.get('status') for x in reversed(h[:-1]) if x.get('status') and x.get('status') != 'removed'), 'new')
                l['status'] = prev; h.append({'t': C._now().isoformat()[:19], 'status': prev, 'via': 'repair'}); n += 1
        return n
    n = C.mutate(f); C.flush_leads(); S = C.load_settings(); S['fix_sheet_removed'] = True; C.save_settings(S)
    if n: push('notice', f'Brought back {n} leads that a sheet-sync bug had hidden')

def _set_selfie_default():
    S = C.load_settings()
    if not S.get('img_default_v2'): S['img_default_v2'] = True; S['img_mode'] = 'selfie'; C.save_settings(S)   # Ritch picked the selfie (Oct 31)

def _repair_emails():
    """once: drop junk addresses the website scan picked up (w3.org, privacy@...), re-check the rest later"""
    S = C.load_settings()
    if S.get('fix_emails_v1'): return
    def f(L):
        n = 0
        for l in L:
            e = l.get('email') or ''
            if e and not C.clean_email(e): l['email'] = ''; l.pop('email_check', None); l['email_searched'] = ''; n += 1
            elif e: l.pop('email_check', None)
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_emails_v1'] = True; C.save_settings(S)
    if n: push('notice', f'Removed {n} junk email addresses (website code, not real contacts)')

def _repair_wrong_emails():
    """once: leads saved with a sponsor's or company desk's address while the creator's own one was right there in the same text"""
    if C.load_settings().get('fix_emails_v2'): return
    def f(L):
        n = 0
        for l in L:
            if l.get('status', 'new') not in ('new', 'skip') or l.get('outreach'): continue   # already emailed: that conversation stays where it is
            e = C.better_email(l)
            if e: l['email_was'] = l['email']; l['email'] = e; l.pop('email_check', None); n += 1
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_emails_v2'] = True; C.save_settings(S)
    log.info('better contact address: %s leads', n)
    if n: push('notice', f"{n} leads had a sponsor's or company address: changed to the creator's own")

def _repair_credit_emails():
    """once: leads not emailed yet whose saved address is their editor's, guest's or musician's: their own one if it's in the text, else none"""
    if C.load_settings().get('fix_emails_v4'): return
    def f(L):
        n = 0
        for l in L:
            if l.get('status', 'new') not in ('new', 'skip') or l.get('outreach') or l.get('mode') == 'manual' or not l.get('email') or C.clean_email(l['email']) and not C.not_theirs(l): continue   # v4: also junk like ...@w3.org and ...@domain.com (270 real leads, some near the top)
            new = C.best_email(l.get('about') or '', [l.get('video_snips') or ''], l.get('title') or '', l.get('website') or '')
            l['email_was'] = l['email']; l['email'] = new if new != l['email'].lower() else ''; l['email_check'] = None; l['email_hidden_check'] = not l['email']; n += 1
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_emails_v4'] = True; C.save_settings(S); log.info('credit addresses: %s leads', n)
    if n: push('notice', f"{n} lead{'s' if n > 1 else ''} had an email that isn't theirs (their editor's, a guest's or website code): removed or replaced with their own")

def _repair_names():
    """once: greetings like "Hey Canadian" (from "I'm Canadian") are cleared, and "My name is ..." with a capital M is finally read"""
    if C.load_settings().get('fix_names_v4'): return   # v4: also "Hey Off", "Hey Big", "Hey Tech" (a word from the channel name)
    # the slow part (10 s for 68,000 leads) runs first, without holding the list: clicking and saving keep working meanwhile
    G = {l.get('channel_id'): C.guess_name(l.get('title') or '', l.get('about') or '', l.get('email') or '', l.get('video_snips') or '') for l in list(C.leads_ro()) if l.get('status', 'new') in ('new', 'skip') and not l.get('outreach')}
    def f(L):
        n = 0
        for l in L:
            if l.get('status', 'new') not in ('new', 'skip') or l.get('outreach') or l.get('mode') == 'manual': continue
            fn = (l.get('first_name') or '').strip(); ng = l.get('name_guess') or {}; guessed = str(ng.get('name') or '').lower() == fn.lower()   # only names the app guessed, never one you typed or Claude found
            bad = fn.lower() in C.NOT_NAMES or guessed and not C.real_name(fn, str(ng.get('src') or '').startswith('says'))
            if fn and not bad: continue
            g, c, s = G.get(l.get('channel_id')) or C.guess_name(l.get('title') or '', l.get('about') or '', l.get('email') or '', l.get('video_snips') or '')
            new = g if c >= 3 else ''
            if new == fn: continue
            l['first_name'] = new; l['name_guess'] = {'name': g, 'conf': c, 'src': s}; n += 1
            d = l.get('draft') or {}
            if bad and d.get('body'): d = dict(d, body=re.sub(r'^(Hey|Hi) ' + re.escape(fn) + r'\b', r'\1 ' + (new or 'there'), d['body'])); l['draft'] = d
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_names_v4'] = True; C.save_settings(S); log.info('first names: %s leads', n)

_WEAK_MAIL = re.compile(r"(?i)focuseds|in the first seconds within the first|video says what the video is about|reply .sure.|moving at about \d+ to \d+ minutes")
def _unread(l, body):
    """compares their videos, but YouTube was blocking captions: written from the titles only"""
    R = l.get('research') or {}; return bool(R.get('videos') and not R.get('captions') and body[:60].find('Went through your channel') > 0)
def _not_newest(l, body):
    """the email says "your newest one", but it was written about their 2nd or 3rd newest video"""
    R = l.get('research') or {}; W = (R.get('brief') or {}).get('winner') or {}; new = [v.get('id') for v in R.get('videos') or [] if v.get('group') == 'newest']
    return bool('newest one is solid' in body and W.get('recent_id') and new and W['recent_id'] != new[0])
def _repair_weak_drafts():
    """once: unsent emails with a broken or empty sentence from older versions are set aside (kept as draft_old), so the lead gets a fresh one"""
    if C.load_settings().get('fix_drafts_v4'): return   # v4: also the old long style ("just reply sure")
    def f(L):
        n = 0
        for l in L:
            d = l.get('draft') or {}
            if l.get('status', 'new') not in ('new', 'skip') or l.get('outreach') or not d.get('body') or not (_WEAK_MAIL.search(str(d['body'])) or _not_newest(l, d['body']) or _unread(l, d['body'])): continue
            l['draft_old'] = d; l['draft'] = None; n += 1
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_drafts_v4'] = True; C.save_settings(S); log.info('weak drafts set aside: %s', n)

def _repair_fit():
    """once: saved leads get today's rules: programs and stray words are no longer "their editor", channels nobody watches leave the top"""
    if C.load_settings().get('fix_fit_v2'): return   # v2: also "uploads slowing down" on people who had just posted
    n = C.mutate(lambda L: sum(1 for l in L if l.get('status', 'new') in ('new', 'skip') and C.fix_fit(l)))
    S = C.load_settings(); S['fix_fit_v2'] = True; C.save_settings(S); log.info('fit: %s leads', n)

def _repair_cut_names():
    """once: names that lost their accent ("Jos" for José) are made whole, also in emails that are written but not sent"""
    if C.load_settings().get('fix_names_v2'): return
    def f(L):
        n = 0
        for l in L:
            fn = (l.get('first_name') or '').strip(); new = C.cut_name(fn, ' '.join(str(l.get(k) or '') for k in ('title', 'about', 'video_snips')))
            if not new: continue
            l['first_name'] = new; n += 1; d = l.get('draft') or {}
            if d.get('body'): l['draft'] = dict(d, body=re.sub(r'^(Hey|Hi) ' + re.escape(fn) + r'(?=\W)', lambda m: m.group(1) + ' ' + new, d['body']))
        return n
    n = C.mutate(f); S = C.load_settings(); S['fix_names_v2'] = True; C.save_settings(S); log.info('cut names: %s leads', n)

def _preload():   # load the YouTube engine at startup so the first search starts instantly
    tidy = os.path.exists(C.LEADS_FILE) and not all(C.load_settings().get(k) for k in _TIDY)
    try:
        _repair_sheet_removed(); _repair_emails(); _repair_wrong_emails(); _repair_credit_emails(); _repair_names(); _repair_cut_names(); _repair_weak_drafts(); _repair_fit(); _set_selfie_default()
        if tidy: push('notice', 'Your saved leads are cleaned up: better names, emails and scores'); push('rescored', 0)
    except Exception as e: log.warning('repair: %s', e)
    try:
        def warm():   # your selfie photo opened + measured once at startup, so the first picture is instant too
            try:
                S = C.load_settings(); b = S.get('selfie_path')
                if b and os.path.exists(b): X._base_img(b)
            except Exception: pass
        threading.Thread(target=warm, daemon=True).start()
        C.ls(); push('quota', Api().quota())
        try:   # backup: if the app has no leads but your sheet tab does, bring them back
            if not C.leads_ro() and C.load_settings().get('sheet_push', True):
                n = SH.restore()
                if n: push('notice', f'Restored {n} leads from your Google Sheet backup'); push('rescored', n)
        except Exception as e: log.warning('restore: %s', e)
        S = C.load_settings()
        if S.pop('_rescore', None):   # scoring rules changed: re-score saved leads once (cached data, no quota)
            push('notice', 'Re-checking your saved leads with the new rules (fresh data, a minute or two)…')
            n = C.rescore_leads(fetch=False, progress=lambda d, t: push('log', f're-checked {d}/{t} leads') if not API.run else None, pause=lambda: bool(API.run)); C.save_settings(S)   # new rules only need the saved data: no YouTube calls
            push('notice', f'Re-checked your leads: {n} changed fit. Emails, websites and names cleaned up too.'); push('rescored', n)
    except Exception as e: log.warning('preload: %s', e)
    def cats():   # categories: once from each channel's own videos (backup first), then Claude double-checks every lead in the background
        time.sleep(20)
        try:   # topics you skip (cars / motorcycles): uncontacted ones move to Skipped, nothing deleted
            if not C.load_settings().get('hide_cars_v1') and C.leads_ro():
                n = C.hide_avoided(); S3 = C.load_settings(); S3['hide_cars_v1'] = time.strftime('%Y-%m-%d'); C.save_settings(S3)
                if n: push('notice', f'Moved {n} car / motorcycle leads to Skipped (not deleted).'); push('rescored', n)
        except Exception as e: log.warning('hide cars: %s', e)
        try:
            if not C.load_settings().get('cats_v2') and C.leads_ro():
                for _ in range(120):
                    if not (API and API.run): break
                    time.sleep(15)
                r = C.fix_categories(fetch=True)
                S2 = C.load_settings(); S2['cats_v2'] = time.strftime('%Y-%m-%d'); C.save_settings(S2)
                if r['checked']:
                    push('notice', f"Fixed lead categories from each channel's own videos ({r['changed']} of {r['checked']} changed, old list backed up). Claude now double-checks them in the background."); push('rescored', r['changed'])
        except Exception as e: log.warning('categories: %s', e)
        done = 0
        while True:
            try:
                if API and API.run: time.sleep(60); continue
                if not C.load_settings().get('ai_categories', True): time.sleep(3600); continue
                k = C.ai_categorize(40)
                if k:
                    done += k; push('rescored', k); time.sleep(3); continue
                if done: push('notice', f'Claude checked the categories of {done} leads.'); done = 0
                time.sleep(600)
            except Exception as e:
                log.warning('ai categories: %s', e); time.sleep(3600)
    threading.Thread(target=cats, daemon=True).start()
    # check Gmail by itself every minute while the app is open: you just press Send in Gmail and the app notices
    time.sleep(6)   # let the window finish loading
    def boosters():   # in the background: no waiting, no YouTube quota except the monthly re-check
        try:
            S = C.load_settings(); today = time.strftime('%Y-%m-%d')
            if S.get('emails_sweep') != today:   # look for missing emails on link-in-bio pages + websites
                S['emails_sweep'] = today; C.save_settings(S)
                r = BO.find_emails(progress=lambda d: push('emails', d), pause=lambda: bool(API and API.run))
                if r.get('found'): push('notice', f"Found {r['found']} more email addresses (link-in-bio pages and websites)")
                BO.check_all()
            S = C.load_settings()
            if not S.get('last_recheck'): S['last_recheck'] = time.time(); C.save_settings(S)   # first one a month from now (your leads were just checked)
            if time.time() - float(S.get('last_recheck') or 0) > 30 * 86400 and C.leads_ro():   # monthly: fresh stats, new emails, editor-left / slowing signals
                S['last_recheck'] = time.time(); C.save_settings(S)
                n = C.rescore_leads(fetch=True, pause=lambda: bool(API.run)); push('rescored', n)
            S = C.load_settings()
            if time.strftime('%a') == 'Mon' and S.get('weekly_shown') != today:
                S['weekly_shown'] = today; C.save_settings(S); w = BO.weekly(); push('weekly', w)
                BO.notify('Your SwipeReach week', f"{w['sent']} emails sent, {w['replies']} replies, {w['new_leads']} new leads.")
        except Exception as e: log.warning('boosters: %s', e)
    def boosters_daily():   # at startup and again each new day: SwipeReach left open over the weekend still does Monday's summary
        day = ''
        while True:
            if time.strftime('%Y-%m-%d') != day: day = time.strftime('%Y-%m-%d'); boosters()
            time.sleep(600)
    threading.Thread(target=boosters_daily, daemon=True).start()
    def fresh_loop():   # every 3 h: which of today's best leads just uploaded (their RSS feed, no quota), so they come first
        time.sleep(25)
        while True:
            try:   # once a day: leads that just started growing fast or posting more (1 quota unit per 50 channels)
                S = C.load_settings(); today = time.strftime('%Y-%m-%d')
                if S.get('fresh_watch', True) and S.get('watch_day') != today and C.leads_ro() and not (API and API.run):
                    S['watch_day'] = today; C.save_settings(S); r = BO.fresh_watch(); f = r['flagged']
                    if f:
                        push('notice', f"{len(f)} lead{'s' if len(f) > 1 else ''} just started growing or posting more: Leads > Filters > Waking up"); push('rescored', len(f))
                        BO.notify('Leads waking up', ', '.join(x['title'] or '' for x in f[:3]) + (f' and {len(f) - 3} more' if len(f) > 3 else '') + ': a good moment to email them.')
            except Exception as e: log.warning('fresh watch: %s', e)
            try: BO.today(wait=True)
            except Exception: pass
            time.sleep(3 * 3600)
    threading.Thread(target=fresh_loop, daemon=True).start()
    while True:
        try:   # keys marked 'used up': check every 15 min whether YouTube has reset them
            if C._LS is not None and C.probe_keys(): push('quota', API.quota())
        except Exception as e: log.warning('probe keys: %s', e)
        try:   # Gmail check first: a reply that came in (also while SwipeReach was closed) cancels its timed follow-up before it can go out
            if auto_gmail_due():
                r = API.sync_gmail(auto=True)
                auto_gmail_result(r)
                if not r.get('busy'): push('synced', r)
        except Exception as e: log.warning('auto gmail sync: %s', e)
        try: fu_alert()
        except Exception as e: log.warning('fu alert: %s', e)
        try:   # emails you scheduled for the lead's morning
            r = send_tick()
            if r and r['sent']: push('scheduled_sent', r)
            if r and r.get('errors') and time.time() - _SCH_ERR[0] > 3600: _SCH_ERR[0] = time.time(); log.warning('timed email: %s', r['errors'][0]); push('scheduled_error', {'error': r['errors'][0]})   # it stayed silent before
            for x in (r or {}).get('stopped') or []: push('sent_now', x)   # same red message as Send now, it stays until you click OK
            if r and r.get('moved'): push('notice', f"{r['moved']} timed email{'s' if r['moved'] > 1 else ''} moved to their next morning: SwipeReach was closed at 9 AM their time")
        except Exception as e: log.warning('send queue: %s', e)
        time.sleep(30)

def fu_alert(hour=None):
    """once a day after 9am: phone alert when follow-up drafts wait for you. After the Gmail check, and the day only counts once there was something to say
    (before, it looked first thing on opening, found none yet, and stayed silent all day). Ones that send themselves don't count"""
    S = C.load_settings(); today = time.strftime('%Y-%m-%d')
    if not S.get('ntfy_topic') or (int(time.strftime('%H')) if hour is None else hour) < 9 or S.get('fu_alert') == today: return 0
    if time.time() - _SYNC_OK[0] > 600: return 0
    o = lambda l: l.get('outreach') or {}
    n = sum(1 for l in C.leads_ro() if o(l).get('fu_ready') is not None and not o(l).get('fu_at') and l.get('status') in ('contacted', 'followup') or l.get('nudge') and l.get('status') in ('replied', 'pitched'))
    if n and BO.notify('Follow-ups waiting', f'{n} follow-up draft{"s" if n > 1 else ""} ready: open SwipeReach > Follow-ups and press Send.'): S = C.load_settings(); S['fu_alert'] = today; C.save_settings(S)
    return n

_SCH_ERR = [0.0]   # last time a timed email that can't go out was shown (once an hour)
_SYNC_OK = [0.0]   # start time of the last Gmail check that got through (Gmail answered)
def send_tick(now=None, fresh=120):
    """timed emails go out only right after a Gmail check that got through: before, the sender ran first, so on opening
    SwipeReach in the morning a follow-up could be sent to someone whose reply came in overnight (or while Gmail was down).
    Returns None when nothing is due or replies aren't known yet (it tries again on the next 30 s tick)."""
    q = BO.queue()
    if not q: return None
    t = BO.datetime.now(BO.timezone.utc)
    if not any(BO._dt(x.get('at')) and BO._dt(x.get('at')) <= t for x in q): return None
    if (time.time() if now is None else now) - _SYNC_OK[0] > fresh: return None
    return BO.send_due()

_GMO = {}
def auto_gmail_due(now=None):
    """the background Gmail check (every 30 s). While Gmail is signed out it used to try (and log a failure) every time, for days:
    now it waits until you reconnect (the token file changes) and only retries on its own every 30 min"""
    tok = os.path.join(C.DATA, 'gmail_token.json')
    if not os.path.exists(tok): return False
    now = time.time() if now is None else now; mt = os.path.getmtime(tok)
    return not (_GMO.get('mt') == mt and now - _GMO.get('t', 0) < 1800)
def auto_gmail_result(r, now=None):
    tok = os.path.join(C.DATA, 'gmail_token.json')
    if any('signed out' in str(e) or 'sign in again' in str(e) for e in (r or {}).get('errors', [])) and os.path.exists(tok):
        _GMO.update(mt=os.path.getmtime(tok), t=time.time() if now is None else now)
    elif r and not r.get('busy'): _GMO.clear()

def _warm():   # install/repair libraries in the background at startup
    try: X.ensure('PIL', 'youtube_transcript_api')
    except Exception as e: log.warning('auto-install: %s', e)
    try:
        ok, err = X.google_ok()
        if not ok:
            log.warning('google libs broken: %s', err)
            ok2, err2 = X.fix_google()
            push('notice', 'Updated the Google libraries for Gmail. Close and reopen SwipeReach before connecting Gmail.' if ok2 else 'Could not repair Google libraries: ' + err2)
    except Exception as e: log.warning('google check: %s', e)

if __name__ == '__main__':
    threading.Thread(target=_warm, daemon=True).start(); threading.Thread(target=_preload, daemon=True).start()
    API = Api()
    WIN = webview.create_window('SwipeReach Studio' + ((' (build ' + str(json.load(open(os.path.join(HERE, 'version.json'))).get('v')) + ')') if FROZEN and os.path.exists(os.path.join(HERE, 'version.json')) else ''), os.path.join(HERE, 'ui.html'), js_api=API, width=1280, height=860, min_size=(980, 640), background_color='#0d0f13')
    webview.start(debug=bool(os.environ.get('SR_DEBUG')))
    API._stop_search(); API._finish_sends(); API._finish_search()
