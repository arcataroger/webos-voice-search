"""Voice Search catalog: titles the assistant named -> things you can open on this TV.

    lookup(titles, installed, app=None) -> [{"title", "year", "type", "poster", "offers": [...]}]

* JustWatch's GraphQL API (unofficial, keyless, ~0.3 s) finds each title and
  where it streams, including ready-made LG webOS launch commands
  (deeplinkURL(platform: WEBOS)). The titles are looked up in parallel.
* Offers are kept for apps installed on the TV, best first (free/subscription,
  then rent, then buy; an app the user named goes first), with launch commands
  fixed up where JustWatch's own don't work well (Netflix: the format Netflix
  itself uses, which skips the profile picker).

Standard library only: the TV's Python has no package installer.
"""
import concurrent.futures, difflib, json, re, unicodedata, urllib.request

JUSTWATCH = 'https://apis.justwatch.com/graphql'
IMAGES = 'https://images.justwatch.com'

JW_QUERY = """query Search($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter) {
  popularTitles(country: $country, first: $first, filter: $filter, sortBy: POPULAR) {
    edges { node {
      id objectType
      content(country: $country, language: $language) { title originalReleaseYear posterUrl shortDescription runtime
        ageCertification scoring { imdbScore } }
      ... on Show { totalSeasonCount }
      offers(country: $country, platform: WEB) {
        monetizationType
        package { technicalName clearName }
        standardWebURL
        dl: deeplinkURL(platform: WEBOS)
      }
    } }
  }
}"""

# JustWatch package -> webOS app id, for offers without a webOS launch command.
PACKAGE_APPS = {
    'netflix': 'netflix', 'netflixbasicwithads': 'netflix',
    'max': 'com.wbd.stream', 'hbomax': 'com.wbd.stream', 'hbomaxwithads': 'com.wbd.stream',
    'peacock': 'com.peacock.tv', 'peacocktv': 'com.peacock.tv', 'peacocktvpremium': 'com.peacock.tv',
    'appletvplus': 'com.apple.appletv', 'itunes': 'com.apple.appletv', 'appletv': 'com.apple.appletv',
    'amazonprime': 'amazon', 'amazonprimevideo': 'amazon', 'amazon': 'amazon', 'amazonvideo': 'amazon',
    'disneyplus': 'com.disney.disneyplus-prod', 'hulu': 'hulu',
    'paramountplus': 'com.cbs-all-access.webapp.prod', 'paramountpluspremium': 'com.cbs-all-access.webapp.prod',
    'youtube': 'youtube.leanback.v4', 'youtubepremium': 'youtube.leanback.v4', 'youtubefree': 'youtube.leanback.v4',
    'tubitv': 'com.tubitv.app', 'plutotv': 'com.pluto.tv', 'vudu': 'vudu', 'fandangoathome': 'vudu',
    'sling': 'com.movenetworks.app.sling-tv-sling-production',
}
RANK = {'FREE': 0, 'ADS': 0, 'FLATRATE': 1, 'FAST': 1, 'RENT': 2, 'BUY': 3}
LABEL = {'FREE': 'Free', 'ADS': 'Free', 'FAST': 'Free', 'FLATRATE': '', 'RENT': 'Rent', 'BUY': 'Buy'}


def justwatch(query, country='US', first=3, timeout=5.0):
    body = {'operationName': 'Search', 'query': JW_QUERY,
            'variables': {'country': country, 'language': 'en', 'first': first, 'filter': {'searchQuery': query}}}
    req = urllib.request.Request(JUSTWATCH, data=json.dumps(body).encode(), method='POST',
                                 headers={'content-type': 'application/json', 'user-agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    return [e['node'] for e in (((data.get('data') or {}).get('popularTitles') or {}).get('edges') or [])]


def norm(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    s = re.sub(r'[^a-z0-9 ]+', ' ', s)
    s = re.sub(r'^(the|a|an) ', '', s.strip())
    return re.sub(r'\s+', ' ', s).strip()


def similarity(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def best_app(name, installed):
    """The installed app {id: title} whose title best matches name, or None."""
    if not name:
        return None
    n = norm(name)
    scored = []
    for app_id, title in installed.items():
        t = norm(title)
        s = similarity(n, t)
        if n and t and (t.startswith(n) or n.startswith(t)):
            s = max(s, 0.9)
        scored.append((s, app_id))
    scored.sort(reverse=True)
    return scored[0][1] if scored and scored[0][0] >= 0.6 else None


def launch_for(offer):
    """(appId, params) for an offer, or (None, None)."""
    tech = offer['package']['technicalName']
    dl = offer.get('dl')
    app, params = None, {}
    if dl:
        try:
            d = json.loads(dl)
            app, params = d.get('id'), d.get('params') or {}
        except ValueError:
            pass
    if not app:
        app = PACKAGE_APPS.get(tech)
    if not app:
        return None, None
    target = params.get('contentTarget') or ''
    if app == 'netflix':
        m = re.search(r'(\d{5,})\s*$', target.replace('%2F', '/'))
        if not m:
            m = re.search(r'/title/(\d+)', offer.get('standardWebURL') or '')
        params = {'contentTarget': 'm=%s&source_type=4' % m.group(1)} if m else {}
    elif not target:
        params = {}
    return app, params


def offers_for(node, installed, prefer=None):
    best = {}
    for o in node.get('offers') or []:
        app, params = launch_for(o)
        if not app or app not in installed:
            continue
        rank = RANK.get(o['monetizationType'], 9)
        cur = best.get(app)
        if cur is None or rank < cur['rank'] or (rank == cur['rank'] and params and not cur['params']):
            best[app] = {'appId': app, 'appName': installed[app], 'params': params, 'rank': rank,
                         'deep': bool(params), 'label': LABEL.get(o['monetizationType'], '')}
    return sorted(best.values(), key=lambda x: (x['appId'] != prefer, x['rank'], not x['deep'], x['appName']))


def facts(node):
    """One line for the overlay: "2022 · Show · 5 seasons · TV-MA · IMDb 8.5" (from the same lookup)."""
    c = node.get('content') or {}
    show = node.get('objectType') == 'SHOW'
    n, mins = node.get('totalSeasonCount'), c.get('runtime') or 0
    length = ('%d season%s' % (n, '' if n == 1 else 's') if n else '') if show else         ('%d h %d min' % divmod(mins, 60) if mins >= 60 else '%d min' % mins if mins else '')
    score = (c.get('scoring') or {}).get('imdbScore')
    return ' · '.join(str(x) for x in (c.get('originalReleaseYear'), 'Show' if show else 'Movie', length,
                                        c.get('ageCertification'), 'IMDb %.1f' % score if score else '') if x)


def result(node, installed, prefer=None):
    c = node.get('content') or {}
    poster = c.get('posterUrl')
    return {
        'title': c.get('title') or '?',
        'year': c.get('originalReleaseYear'),
        'type': 'Show' if node.get('objectType') == 'SHOW' else 'Movie',
        'sub': facts(node),
        'about': re.sub(r'\s+', ' ', c.get('shortDescription') or '').strip(),
        'poster': (IMAGES + poster.replace('{profile}', 's332').replace('{format}', 'jpg')) if poster else '',
        'offers': offers_for(node, installed, prefer),
    }


def relevance(name, title):
    """How directly a title matches a spoken name, as a tier (lower is closer), or None for no match:
    0 the same title ("The Bear"), 1 starts with it ("Godzilla Minus One"), 2 has it as whole words
    ("Shin Godzilla", "Cocaine Bear"), 3 merely similar."""
    w, t = norm(name), norm(title)
    if not w or not t:
        return None
    if t == w or similarity(w, t) >= 0.9:
        return 0
    if t.startswith(w + ' '):
        return 1
    if (' ' + w + ' ') in (' ' + t + ' '):
        return 2
    return 3 if similarity(w, t) >= 0.6 else None


def ranked(nodes, name):
    """JustWatch's search results for name, closest matches first, popularity order within a tier."""
    scored = [(relevance(name, n['content']['title']), i, n) for i, n in enumerate(nodes)]
    return [n for tier, i, n in sorted(x for x in scored if x[0] is not None)]


def lookup(titles, installed, app=None, country='US', max_results=8, also=None, max_total=12):
    """Look titles up on JustWatch (in parallel).

    Several titles (the model's list): in the given order, ones you can watch first. Then, with
    "also" (search words for a franchise, such as "godzilla"), other titles that share the name.
    One title ("The Bear", "Godzilla"): every title JustWatch finds for it, closest match first
    (see relevance), so a name shows its other versions and namesakes too, below the direct hits.
    With an app named, titles on that app go first within each group. Up to max_total in all."""
    titles = [t for t in titles or [] if t][:max_results]
    prefer = best_app(app, installed) if app else None
    single = len(titles) == 1
    also = (also or '').strip()
    by_title, related = {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=9) as pool:
        futs = {pool.submit(justwatch, t, country, 12 if single else 3): t for t in titles}
        extra = pool.submit(justwatch, also, country, 12) if also and not single else None
        for f in concurrent.futures.as_completed(futs, timeout=8):
            want = futs[f]
            try:
                nodes = [n for n in f.result() if n.get('content')]
            except Exception:
                continue
            if single:
                related = ranked(nodes, want)
                continue
            best = max(nodes, key=lambda n: similarity(want, n['content']['title']), default=None)
            if best and similarity(want, best['content']['title']) >= 0.6:
                by_title[want] = best
        if extra:
            try:
                related = ranked([n for n in extra.result(timeout=8) if n.get('content')], also)
            except Exception:
                pass

    on_app = lambda r: bool(prefer) and not (r['offers'] and r['offers'][0]['appId'] == prefer)
    seen = set()

    def take(nodes, limit):
        out = []
        for n in nodes:
            if n and n['id'] not in seen and len(out) < limit:
                seen.add(n['id'])
                out.append(result(n, installed, prefer))
        return out

    named = take([by_title.get(t) for t in titles], max_results)
    named.sort(key=lambda r: (not r['offers'], on_app(r)))
    more = take(related, max_total - len(named))
    if prefer:   # keep the relevance order, but the named app's titles first
        more.sort(key=on_app)
    return named + more


# ---------- what's new: recent popular titles for the assistant's prompt ----------

NEW_QUERY = """query New($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter, $sort: PopularTitlesSorting!) {
  popularTitles(country: $country, first: $first, filter: $filter, sortBy: $sort) {
    edges { node { id objectType content(country: $country, language: $language) {
      title originalReleaseYear shortDescription credits(role: ACTOR, first: 2) { name } } } }
  }
}"""


def new_titles(country='US', since_year=None, count=100, timeout=10.0):
    """JustWatch's most popular and trending titles of the last year or so (popular first,
    trending filling in), as [{"title", "year", "type", "actors", "about"}]."""
    since_year = since_year or (int(__import__('time').strftime('%Y')) - 1)
    seen, out = set(), []
    lists = []
    for sort in ('POPULAR', 'TRENDING'):
        body = {'query': NEW_QUERY, 'variables': {'country': country, 'language': 'en', 'first': count, 'sort': sort,
                                                  'filter': {'releaseYear': {'min': since_year}}}}
        req = urllib.request.Request(JUSTWATCH, data=json.dumps(body).encode(), method='POST',
                                     headers={'content-type': 'application/json', 'user-agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        lists.append([e['node'] for e in (((data.get('data') or {}).get('popularTitles') or {}).get('edges') or [])])
    for pair in zip(*lists):                 # interleave: popular, trending, popular, ...
        for n in pair:
            c = n.get('content') or {}
            if not c.get('title') or n['id'] in seen:
                continue
            seen.add(n['id'])
            about = re.sub(r'\s+', ' ', c.get('shortDescription') or '').strip()
            if len(about) > 80:
                about = about[:80].rsplit(' ', 1)[0] + '…'
            out.append({'title': c['title'], 'year': c.get('originalReleaseYear'),
                        'type': 'show' if n.get('objectType') == 'SHOW' else 'movie',
                        'actors': [a['name'] for a in c.get('credits') or []], 'about': about})
            if len(out) >= count:
                return out
    return out


def new_titles_text(items):
    """The list as compact lines for a prompt."""
    lines = []
    for t in items:
        who = ', '.join(t.get('actors') or [])
        lines.append('- %s (%s %s%s): %s' % (t['title'], t.get('year') or '?', t['type'], '; ' + who if who else '', t.get('about') or ''))
    return '\n'.join(lines)
