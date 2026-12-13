"""YouTube search without an API key, and links that open YouTube or Netflix at a search.

    search(query) -> [{"title", "type": "Video", "sub", "poster", "wide": True, "offers": [...]}]

* Search uses YouTube's own web client API (youtubei/v1/search, the request
  youtube.com makes; keyless, ~1 s from the TV), videos only. It's unofficial:
  if YouTube changes it, search returns nothing and the overlay still offers
  "Search YouTube" (FINDINGS F13).
* A video opens in the TV's YouTube app with contentTarget "v=<id>".
* SEARCH_LINKS open an app's own search results (tested 2026-12-08, F13).

Standard library only: the TV's Python has no package installer.
"""
import json, re, urllib.parse, urllib.request

APP = 'youtube.leanback.v4'
API = 'https://www.youtube.com/youtubei/v1/search?prettyPrint=false'
CLIENT = {'clientName': 'WEB', 'clientVersion': '2.20251201.00.00', 'hl': 'en', 'gl': 'US'}
VIDEOS_ONLY = 'EgIQAQ%3D%3D'

# webOS app id -> launch parameters that open the app's search for q.
SEARCH_LINKS = {
    APP: lambda q: {'contentTarget': 'https://www.youtube.com/tv#/search?q=' + urllib.parse.quote(q)},
    'netflix': lambda q: {'contentTarget': 'search=%s&source_type=4' % urllib.parse.quote(q)},
}


# Search inside an app that is already open, the way LG's assistant hands it a request (its
# inAppVoiceIntent, FINDINGS F21). Apple TV ignores its own template; its search link works.
IN_APP = {
    APP: lambda q, lang, intent='SearchContent': {'target': {'intent': intent, 'intentParam': q, 'languageCode': lang}},
    'netflix': lambda q, lang, intent='SearchContent': {'intent': intent, 'intentParam': q, 'languageCode': lang},
    'com.apple.appletv': lambda q, lang, intent='SearchContent': {
        'contentTarget': 'https://tv.apple.com/search?searchParam=' + urllib.parse.quote(q)},
}


def search_offer(app_id, app_name, q):
    """An offer that opens app_id's own search for q, or None if we don't know how."""
    f = SEARCH_LINKS.get(app_id)
    return f and {'appId': app_id, 'appName': app_name, 'params': f(q), 'rank': 0, 'deep': True,
                  'label': '', 'verb': 'search'}


def _text(t):
    if not t:
        return ''
    return t.get('simpleText') or ''.join(r.get('text', '') for r in t.get('runs') or [])


def _videos(o):
    if isinstance(o, dict):
        if 'videoRenderer' in o:
            yield o['videoRenderer']
            return
        for v in o.values():
            yield from _videos(v)
    elif isinstance(o, list):
        for v in o:
            yield from _videos(v)


def view_count(text):
    """'1,234,567 views' -> 1234567; '1.2M views' -> 1200000; '3.4K watching' -> 3400; else 0."""
    m = re.search(r'([\d.,]+)\s*([KMB]?)', (text or '').replace('\u00a0', ' '), re.I)
    if not m:
        return 0
    num = m.group(1).replace(',', '')
    try:
        val = float(num)
    except ValueError:
        return 0
    return int(val * {'': 1, 'K': 1e3, 'M': 1e6, 'B': 1e9}[m.group(2).upper()])


def search(query, app_name='YouTube', n=12, timeout=6.0):
    body = {'context': {'client': CLIENT}, 'query': query, 'params': VIDEOS_ONLY}
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method='POST',
                                 headers={'content-type': 'application/json', 'user-agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    out, seen = [], set()
    for v in _videos(data):
        vid, title = v.get('videoId'), _text(v.get('title'))
        if not vid or vid in seen or title in seen:     # channels often repost the same video
            continue
        seen.update((vid, title))
        length = _text(v.get('lengthText')) or ('Live' if v.get('badges') and not v.get('lengthText') else '')
        views = _text(v.get('shortViewCountText')) or _text(v.get('viewCountText'))
        sub = ' · '.join(x for x in (_text(v.get('ownerText')), length, views, _text(v.get('publishedTimeText'))) if x)
        about = ' '.join(_text(s.get('snippetText')) for s in v.get('detailedMetadataSnippets') or [])
        about = about.strip()
        if about.endswith('...'):
            about = about[:-3].rstrip() + '…'
        out.append({'title': title or '?', 'type': 'Video', 'sub': sub, 'about': about, 'wide': True,
                    'views': view_count(_text(v.get('viewCountText')) or views),
                    'poster': 'https://i.ytimg.com/vi/%s/mqdefault.jpg' % vid,
                    'offers': [{'appId': APP, 'appName': app_name, 'params': {'contentTarget': 'v=' + vid},
                                'rank': 0, 'deep': True, 'label': ''}]})
        if len(out) >= n:
            break
    # YouTube's top results are all relevant: of those, the most watched first.
    out.sort(key=lambda r: -r['views'])
    return out


# ---------- chapters (for "next chapter", "skip") ----------

NEXT_API = 'https://www.youtube.com/youtubei/v1/next?prettyPrint=false'
_next_cache = {}


def _find(o, key):
    if isinstance(o, dict):
        if key in o:
            yield o[key]
        for v in o.values():
            yield from _find(v, key)
    elif isinstance(o, list):
        for v in o:
            yield from _find(v, key)


def _next(video_id, timeout=4.0):
    """The web client's watch-page data for a video (title, channel, description, chapters...), cached."""
    if video_id not in _next_cache:
        body = {'context': {'client': CLIENT}, 'videoId': video_id}
        req = urllib.request.Request(NEXT_API, data=json.dumps(body).encode(), method='POST',
                                     headers={'content-type': 'application/json', 'user-agent': 'Mozilla/5.0'})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                _next_cache[video_id] = json.loads(r.read())
        except (OSError, ValueError):
            return {}
        if len(_next_cache) > 20:
            _next_cache.pop(next(iter(_next_cache)))
    return _next_cache[video_id]


def chapters(video_id):
    """The video's chapters as [(start seconds, title)], [] if it has none."""
    out = []
    for c in _find(_next(video_id), 'chapterRenderer'):
        t = c.get('timeRangeStartMillis')
        if t is not None:
            out.append((t / 1000.0, _text(c.get('title'))))
    return sorted(set(out))


def video_info(video_id):
    """What the watch page says about a video, for the assistant: {'title', 'channel', ...}."""
    data = _next(video_id)
    p = next(_find(data, 'videoPrimaryInfoRenderer'), {})
    s = next(_find(data, 'videoSecondaryInfoRenderer'), {})
    owner = (s.get('owner') or {}).get('videoOwnerRenderer') or {}
    likes = ''
    for t in _find(data, 'accessibilityText'):
        m = re.search(r'along with ([\d,]+) other', t or '')
        if m:
            likes = m.group(1)
            break
    desc = (s.get('attributedDescription') or {}).get('content') or _text(s.get('description'))
    return {k: v for k, v in {
        'title': _text(p.get('title')),
        'channel': _text(owner.get('title')),
        'channel_subscribers': _text(owner.get('subscriberCountText')),
        'published': _text(p.get('dateText')),
        'views': _text(((p.get('viewCount') or {}).get('videoViewCountRenderer') or {}).get('viewCount')),
        'likes': likes,
        'description': desc[:2000],
    }.items() if v}
