"""Per-app ways of carrying out TV commands (FINDINGS D16).

Every app gets the remote's buttons by default (voiced.py presses them once the overlay is out of
the way). An app can override any command; YouTube's overrides drive its player directly through
the web app manager's debugging port (devtools.py, FINDINGS F17), which also works with the
overlay open, so they can confirm what they did ("1.5×", "Subtitles on").

    handle(app_id, action, args) -> {'text': ..., 'error': bool, 'press': [codes]} or None
    None: no override, use the default (the remote's button for the action, if any).
"""
import json, re, threading, time

import devtools

# Commands that only make sense with an override; for other apps they're reported as unavailable.
OVERRIDE_ONLY = ('seek', 'seek_to', 'restart', 'speed', 'subtitles_language', 'skip', 'next_chapter',
                 'previous_chapter')

BACK, PAUSE = 412, 119

LANGS = {'english': 'en', 'spanish': 'es', 'french': 'fr', 'german': 'de', 'italian': 'it', 'portuguese': 'pt',
         'japanese': 'ja', 'korean': 'ko', 'chinese': 'zh-Hans', 'mandarin': 'zh-Hans', 'cantonese': 'zh-Hant',
         'russian': 'ru', 'arabic': 'ar', 'hindi': 'hi', 'dutch': 'nl', 'swedish': 'sv', 'polish': 'pl',
         'turkish': 'tr', 'vietnamese': 'vi', 'thai': 'th', 'indonesian': 'id', 'tagalog': 'fil', 'greek': 'el',
         'hebrew': 'iw', 'ukrainian': 'uk'}


def clock(s):
    s = int(max(0, s))
    h, m = divmod(s, 3600)
    return ('%d:%02d:%02d' % (h, m // 60, m % 60)) if h else '%d:%02d' % (m // 60, m % 60)


class YouTube:
    APP = 'youtube.leanback.v4'
    P = "document.querySelector('.html5-video-player')"

    def js(self, body):
        """Run body with p = the player; returns its value (JSON-able)."""
        return devtools.evaluate(self.APP, '(function(){var p=%s; if(!p) return null; %s})()' % (self.P, body))

    def state(self):
        """{'s': player state (1 playing, 2 paused, 3 buffering, 5 nothing loaded), 't', 'dur', 'rate', 'id'} or None."""
        try:
            return self.js("return {s:p.getPlayerState(), t:p.getCurrentTime(), dur:p.getDuration(), "
                           "rate:p.getPlaybackRate(), id:p.getVideoId()}")
        except devtools.Error:
            return None

    def describe(self):
        """For the assistant's prompt: what the player is doing."""
        st = self.state()
        if not st or st['s'] in (5, -1) or not st.get('dur'):
            return 'YouTube is open (no video playing).'
        return 'YouTube is %s a video, at %s of %s%s.' % (
            'playing' if st['s'] in (1, 3) else 'paused on', clock(st['t']), clock(st['dur']),
            ', at %g× speed' % st['rate'] if st['rate'] != 1 else '')

    def picker_shown(self):
        return bool(devtools.evaluate(self.APP, "(function(){var e=document.querySelector('ytlr-account-selector');"
                                                " if(!e||!e.offsetParent) return false; var r=e.getBoundingClientRect(),"
                                                " c=getComputedStyle(e); return r.height>0 && c.visibility!=='hidden' &&"
                                                " +c.opacity>0})()"))

    def after_launch(self, params, relaunch, log):
        """Opened at a video: see that it plays. A fresh start shows "Who's watching?", with the video
        waiting behind it: pick the account it offers first (the last one used; the user asked for
        this), then start the video. YouTube also sometimes waits on a landing screen (FINDINGS F17)."""
        m = re.match(r'v=([\w-]+)', (params or {}).get('contentTarget') or '')
        if not m:
            return
        vid, t0, picker, nudged, pressed, err, st = m.group(1), time.time(), False, False, 0, None, None
        log('youtube: opened %s; seeing that it plays' % vid)
        while time.time() - t0 < 120:
            time.sleep(0.7)
            try:
                if self.picker_shown():
                    who = devtools.evaluate(self.APP, "(function(){var a=document.activeElement;"
                                            " var c=a&&a.closest&&a.closest('ytlr-carousel-account');"
                                            " return c?(c.innerText||'').split('\\n')[0]:''})()")
                    if not picker:
                        log("youtube: \"Who's watching?\" is showing")
                    picker = True
                    # OK on the highlighted account (the last used), once it has the focus; again if it didn't take.
                    if who and who not in ('Add account', 'Kids') and pressed < 3 and time.time() - (pressed and last_press or 0) > 2:
                        devtools.press_enter(self.APP)
                        pressed += 1
                        last_press = time.time()
                        log('youtube: chose the last-used profile')
                    continue
                st = self.state()
            except Exception as e:                      # YouTube still starting, page reloading...
                if str(e) != err:
                    err = str(e)
                    log('youtube: while watching the launch: %s' % err[:120])
                continue
            if not st:
                continue
            if st['s'] in (1, 3) and st.get('id') == vid:
                log('youtube: playing%s' % (' (after the profile screen)' if picker else ''))
                return
            if picker or (time.time() - t0 > 6 and not nudged):
                nudged = True
                try:
                    if st.get('id') == vid:
                        self.js('p.playVideo()')
                        log('youtube: started the video (it was waiting)')
                    else:
                        relaunch()
                        log('youtube: opened the video again (after the profile screen)')
                except Exception as e:
                    log('youtube: could not start the video: %s' % str(e)[:120])
                picker = False
                t0 = time.time() - 110                  # check for 10 s more, then stop
        log('youtube: stopped watching the launch (state %s)' % st)

    def info(self):
        """For get_playback_info: the player's state and what the watch page says about the video."""
        import youtube
        st = self.state()
        if not st or st['s'] in (5, -1) or not st.get('dur'):
            return {'playing': 'nothing (YouTube is open on its menus)'}
        out = {'state': 'playing' if st['s'] in (1, 3) else 'paused', 'position': clock(st['t']),
               'length': clock(st['dur']), 'remaining': clock(st['dur'] - st['t'])}
        if st['rate'] != 1:
            out['speed'] = '%g×' % st['rate']
        try:
            if self.js('return p.isSubtitlesOn()'):
                tr = self.js("return p.getOption('captions','track')") or {}
                out['subtitles'] = ((tr.get('translationLanguage') or {}).get('languageName') or tr.get('languageName') or 'on')
        except devtools.Error:
            pass
        out.update(youtube.video_info(st['id']))
        ch = youtube.chapters(st['id'])
        if ch:
            out['chapters'] = ['%s %s' % (clock(t), title) for t, title in ch]
            cur = [c for c in ch if c[0] <= st['t'] + 1]
            if cur:
                out['current_chapter'] = cur[-1][1]
        return out

    def handle(self, action, a):
        st = self.state()
        if st is None:
            return None                                  # can't reach the player: use the buttons
        loaded = st['s'] not in (5, -1) and st.get('dur')
        if action in ('play', 'pause', 'stop', 'seek', 'seek_to', 'restart', 'rewind', 'fast_forward', 'speed',
                      'subtitles_on', 'subtitles_off', 'subtitles_language', 'skip', 'next_chapter',
                      'previous_chapter') and not loaded:
            return None if action in ('play', 'pause', 'stop') else {'text': 'No video is playing', 'error': True}
        amount = a.get('amount')
        if action == 'play':
            self.js('p.playVideo()')
            return {'text': 'Playing'}
        if action == 'pause':
            self.js('p.pauseVideo()')
            return {'text': 'Paused at ' + clock(st['t'])}
        if action == 'stop':                             # done watching: stop, and back to where they came from
            self.js('p.pauseVideo()')
            return {'text': 'Stopped', 'press': [BACK]}
        if action in ('seek', 'rewind', 'fast_forward'):
            secs = float(amount) if amount else 10.0
            if action == 'rewind':
                secs = -abs(secs)
            elif action == 'fast_forward':
                secs = abs(secs)
            to = max(0.0, min(st['t'] + secs, st['dur'] - 1))
            self.js('p.seekTo(%f, true)' % to)
            return {'text': '%s %s · %s' % ('Back' if secs < 0 else 'Ahead', clock(abs(secs)), clock(to))}
        if action in ('seek_to', 'restart'):
            to = 0.0 if action == 'restart' else max(0.0, min(float(amount or 0), st['dur'] - 1))
            self.js('p.seekTo(%f, true)' % to)
            return {'text': 'From the start' if to == 0 else 'At ' + clock(to)}
        if action == 'speed':
            rates = self.js('return p.getAvailablePlaybackRates()') or [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2]
            target = (a.get('target') or '').lower()
            if amount:
                want = float(amount)
            elif 'fast' in target or 'up' in target:
                want = st['rate'] + 0.25
            elif 'slow' in target or 'down' in target:
                want = st['rate'] - 0.25
            else:
                want = 1.0
            rate = min(rates, key=lambda r: abs(r - want))
            self.js('p.setPlaybackRate(%g)' % rate)
            return {'text': 'Normal speed' if rate == 1 else '%g× speed' % rate}
        if action in ('subtitles_on', 'subtitles_off'):
            want = action == 'subtitles_on'
            # Toggling turns them on but not off here; clearing the track turns them off (FINDINGS F17).
            self.js("p.loadModule('captions'); if(!p.isSubtitlesOn()) p.toggleSubtitlesOn()" if want
                    else "p.setOption('captions','track',{})")
            return {'text': 'Subtitles on' if want else 'Subtitles off'}
        if action == 'subtitles_language':
            name = (a.get('target') or '').strip()
            code = LANGS.get(name.lower(), name if re.match(r'^[a-z]{2}(-[A-Za-z]+)?$', name) else '')
            if not code:
                return {'text': 'Which language?', 'error': True}
            tracks = self.js("p.loadModule('captions'); return p.getOption('captions','tracklist')") or []
            match = [t for t in tracks if (t.get('languageCode') or '').split('-')[0] == code.split('-')[0]]
            if match:
                self.js("p.setOption('captions','track',%s); if(!p.isSubtitlesOn()) p.toggleSubtitlesOn()" % json.dumps(match[0]))
                return {'text': 'Subtitles: ' + (match[0].get('languageName') or name.title())}
            # No track in that language: YouTube's automatic translation of the track it would show.
            langs = self.js("return p.getOption('captions','translationLanguages')") or []
            lang = [l for l in langs if (l.get('languageCode') or '').split('-')[0] == code.split('-')[0]]
            base = tracks[0] if tracks else self.js(
                "if(!p.isSubtitlesOn()) p.toggleSubtitlesOn(); return p.getOption('captions','track')")
            if base and (base.get('languageCode') or '').split('-')[0] == code.split('-')[0]:
                plain = dict((k, v) for k, v in base.items() if k != 'translationLanguage')
                self.js("p.setOption('captions','track',%s); if(!p.isSubtitlesOn()) p.toggleSubtitlesOn()" % json.dumps(plain))
                return {'text': 'Subtitles: ' + (base.get('languageName') or name.title())}
            if lang and base and base.get('languageCode'):
                self.js("p.setOption('captions','track',%s); if(!p.isSubtitlesOn()) p.toggleSubtitlesOn()"
                        % json.dumps(dict(base, translationLanguage=lang[0])))
                return {'text': 'Subtitles: %s (translated)' % lang[0].get('languageName', name.title())}
            return {'text': 'No %s subtitles for this video' % name.title(), 'error': True}
        if action in ('skip', 'next_chapter', 'previous_chapter'):
            import youtube
            chapters = youtube.chapters(st['id'])           # [(start seconds, title)], cached per video
            if chapters:
                t = st['t']
                if action == 'previous_chapter':
                    cur = [c for c in chapters if c[0] <= t + 1][-1:] or chapters[:1]
                    before = [c for c in chapters if c[0] < cur[0][0]]
                    c = before[-1] if before else chapters[0]
                else:
                    later = [c for c in chapters if c[0] > t + 1]
                    if not later:
                        return {'text': 'This is the last chapter', 'error': True}
                    c = later[0]
                self.js('p.seekTo(%f, true)' % c[0])
                return {'text': '%s · %s' % (c[1][:60], clock(c[0]))}
            if action != 'skip':
                return {'text': 'This video has no chapters', 'error': True}
            to = min(st['t'] + 30, st['dur'] - 1)
            self.js('p.seekTo(%f, true)' % to)
            return {'text': 'Ahead 0:30 · ' + clock(to)}
        if action == 'next':
            self.js('p.nextVideo()')
            return {'text': 'Next video'}
        if action == 'previous':
            self.js('p.previousVideo()')
            return {'text': 'Previous video'}
        return None


ADAPTERS = {YouTube.APP: YouTube()}


def handle(app_id, action, args):
    ad = ADAPTERS.get(app_id)
    out = ad.handle(action, args) if ad else None
    if out is None and action in OVERRIDE_ONLY:
        return {'text': 'I can’t do that in this app yet', 'error': True}
    return out


def after_launch(app_id, params, relaunch, log):
    """In the background after opening an app at something: make sure it gets there."""
    ad = ADAPTERS.get(app_id)
    if ad and hasattr(ad, 'after_launch'):
        threading.Thread(target=ad.after_launch, args=(params, relaunch, log), daemon=True).start()


def info(app_id, app_name):
    """What's playing, for the assistant's get_playback_info call."""
    ad = ADAPTERS.get(app_id)
    out = {'app': app_name or app_id or 'unknown'}
    if ad and hasattr(ad, 'info'):
        try:
            out.update(ad.info())
        except devtools.Error as e:
            out['details'] = 'unavailable (%s)' % e
    else:
        out['details'] = 'not available for this app: only its name is known'
    return out


def status_text(app_id):
    """What the overlay shows while get_playback_info runs."""
    return 'Describing the current video…' if app_id in ADAPTERS else 'Checking what’s on…'


def describe(app_id):
    ad = ADAPTERS.get(app_id)
    try:
        return ad.describe() if ad else ''
    except devtools.Error:
        return ''
