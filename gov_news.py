"""Collect the titles of new public releases from Japanese government sites (run by GitHub Actions).

Only the title, date, link, category and the time this script first saw the entry are kept, for the last KEEP_DAYS days.
The body of a release is never fetched. No personal data, no analysis, no API key.
This is separate from fetch.py: it has its own workflow (.github/workflows/gov-news.yml) and publishes one file,
gov_news.json, to the `gov-news` branch. It never touches data/ or data/manifest.json, so a failure here cannot stop
the statistics update.

Usage: python gov_news.py OUT.json     (OUT.json may already hold the previous result; entries are merged into it)

gov_news.json:
  generated_utc  time of this run
  sources        per site: ok, fetched_utc (last success; kept from the previous run when a site fails), count, page
  warnings       what failed in this run (one site failing does not affect the others)
  items          newest first: d = date on the site, s = site, c = category, t = title, u = link, f = first seen (UTC)
"""
import datetime, html.parser, json, os, re, sys, unicodedata, urllib.parse
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from fetch import get

KEEP_DAYS = 14
MONTH_GRACE_DAYS = 7   # a new month's (year's) page may not exist yet this many days into the month
NOTICE = ('出典：金融庁ウェブサイト、財務省ウェブサイト。'
          '各サイトの新着一覧の題名・日付・リンクを抜き出して加工したもので、各機関が作成したものではありません。')
MON = 'jan feb mar apr may jun jul aug sep oct nov dec'.split()

# mode "entry": a date starts one entry (the title is in the same block or the next one)
# mode "group": a line with only a date is a heading for the linked entries below it
# mode "rss"  : RSS 2.0
SOURCES = {
    'fsa': {'name': '金融庁', 'mode': 'entry', 'per': 'year',
            'url': lambda y, m: f'https://www.fsa.go.jp/recent/recent{y}.html'},
    'mof': {'name': '財務省', 'mode': 'group', 'per': 'month',
            'url': lambda y, m: f'https://www.mof.go.jp/public_relations/whats_new/{y}{m:02d}.html'},
    # 公正取引委員会は、GitHub からの取得を 403 で断っているため止めている
    'jftc': {'name': '公正取引委員会', 'mode': 'entry', 'per': 'month', 'enabled': False,
             'url': lambda y, m: f'https://www.jftc.go.jp/houdou/pressrelease/{y}/{MON[m - 1]}/index.html'},
    # 日本銀行は、商用目的の転載・複製に事前の相談を求めているため止めている（https://www.boj.or.jp/about/copyright.htm）
    'boj': {'name': '日本銀行', 'mode': 'rss', 'per': 'feed', 'enabled': False,
            'url': lambda y, m: 'https://www.boj.or.jp/rss/whatsnew.xml'},
}

DATE = re.compile(r'(?:令和\s*(元|\d{1,2})|(20\d{2}))\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
LEAD = re.compile(r'^[\s(\[]*' + DATE.pattern + r'\s*(?:\([^)]{1,4}\))?[\s)\]]*')
CATEGORY_MAX = 10      # a block this short without a link, before the title, is a category label (報道発表 など)
FOOTER = re.compile('トップへ戻る|ページの先頭')


def norm(s):
    return re.sub(r'\s+', ' ', s).strip()


def lead_date(text):
    """Date at the start of a block -> (date, rest of the text) or (None, text). Full-width digits are accepted."""
    m = LEAD.match(unicodedata.normalize('NFKC', text))
    if not m: return None, text
    era, year, mon, day = m.groups()
    y = int(year) if year else 2018 + (1 if era == '元' else int(era))
    try: d = datetime.date(y, int(mon), int(day))
    except ValueError: return None, text
    # cut the same number of characters from the original; dates have no characters whose length NFKC changes
    return d, text[m.end():]


class Blocks(html.parser.HTMLParser):
    """Page -> list of blocks. A block is a list of (text, link or None); block-level tags separate blocks."""
    BLOCK = set('address article aside blockquote body br dd details div dl dt fieldset figure footer form h1 h2 h3 h4 h5 h6 '
                'header hr li main nav ol p section table tbody td th thead tr ul'.split())
    SKIP = set('script style noscript template svg select title'.split())

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.cur, self.href, self.skip = [], [], None, 0

    def flush(self):
        if any(norm(t) for t, _ in self.cur): self.blocks.append(self.cur)
        self.cur = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP: self.skip += 1
        elif tag == 'a': self.href = dict(attrs).get('href')
        elif tag in self.BLOCK and not (tag == 'br' and self.href): self.flush()   # a line break inside a link is not a new block

    def handle_startendtag(self, tag, attrs):
        if tag not in self.SKIP: self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.SKIP: self.skip = max(0, self.skip - 1)
        elif tag == 'a': self.href = None
        elif tag in self.BLOCK: self.flush()

    def handle_data(self, data):
        if not self.skip: self.cur.append((data, self.href))


def block_text(b):
    return norm(''.join(t for t, _ in b))


def block_link(b, base):
    href = next((h for t, h in b if h and norm(t)), None)
    if not href or href.startswith(('#', 'javascript:', 'mailto:')): return None
    return urllib.parse.quote(urllib.parse.urljoin(base, href.strip()), safe=":/?#[]@!$&'()*+,;=%~")


def parse_html(raw, base, mode):
    m = re.search(rb'charset=["\']?([\w-]+)', raw[:4096])
    p = Blocks(); p.feed(raw.decode(m.group(1).decode() if m else 'utf-8', 'replace')); p.close(); p.flush()
    out, date, cat = [], None, ''
    for b in p.blocks:
        text, link = block_text(b), block_link(b, base)
        d, rest = lead_date(text)
        if mode == 'group':
            if d and not link: date, cat = d, ''; continue
            if not date: continue
            if FOOTER.search(text): break
            if text == 'もっと見る': continue
            if link:
                p = out[-1] if out else None     # the category label is itself linked to the same page: fold it into the title
                if p and p[0] == date and p[3] == link and not p[1] and len(p[2]) <= CATEGORY_MAX: cat = out.pop()[2]
                out.append((date, cat, text, link)); cat = ''
            else: cat = text if len(text) <= CATEGORY_MAX else ''
            continue
        if d:
            date, cat, rest = d, '', norm(rest)
            if not link:
                cat = rest; continue
            linked = norm(''.join(t for t, h in b if h))
            title = norm(lead_date(linked)[1])
            if not title: continue               # only the date itself is linked: the title follows
            before = rest.split(title)[0] if title in rest else ''
            out.append((date, norm(before), title, link)); date = None
        elif date:
            if not link and len(text) <= CATEGORY_MAX and not cat: cat = text; continue
            out.append((date, cat, text, link or base)); date = None
    return out


def parse_rss(raw):
    jst = datetime.timezone(datetime.timedelta(hours=9)); out = []
    for it in ET.fromstring(raw).iter('item'):
        when = parsedate_to_datetime(it.findtext('pubDate')).astimezone(jst).date()
        out.append((when, '', norm(it.findtext('title') or ''), (it.findtext('link') or '').strip().replace('http://', 'https://', 1)))
    return out


def pages(src, today):
    """URLs to read: this month's (year's) page, and the previous one while the window still reaches into it."""
    since = today - datetime.timedelta(days=KEEP_DAYS)
    urls = [src['url'](today.year, today.month)]
    prev = src['url'](since.year, since.month)
    return urls + ([prev] if prev != urls[0] else [])


def collect(src, today, warn, fetch=get):
    """-> entries within the window, or None when the site counts as failed."""
    found, ok = [], False
    for i, url in enumerate(pages(src, today)):
        new_page = i == 0 and src['per'] != 'feed' and today.day <= MONTH_GRACE_DAYS and (src['per'] == 'month' or today.month == 1)
        try:
            raw = fetch(url, tries=2, timeout=60)
            got = parse_rss(raw) if src['mode'] == 'rss' else parse_html(raw, url, src['mode'])
            if not got: raise RuntimeError(f'{url}: no entries found (page layout may have changed)')
            found += got; ok = True
        except Exception as e:  # noqa
            warn.append(f'{src["name"]}: {e}'[:300] + (' [new page may not be published yet]' if new_page else ''))
            if i == 0 and not new_page: return None      # the current page is the one that matters
    lo, hi = today - datetime.timedelta(days=KEEP_DAYS), today + datetime.timedelta(days=1)
    return [x for x in found if lo <= x[0] <= hi] if ok else None


def run(path, now=None, fetch=get):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime('%Y-%m-%dT%H:%M:%SZ')
    today = (now + datetime.timedelta(hours=9)).date()
    prev = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {}
    lo = (today - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    items = {(x['s'], x['d'], x['t'], x['u']): x for x in prev.get('items', []) if x['d'] >= lo}
    out = {'generated_utc': stamp, 'notice': NOTICE, 'sources': {}, 'warnings': []}
    active = {k: v for k, v in SOURCES.items() if v.get('enabled', True)}
    for key, src in active.items():
        got = collect(src, today, out['warnings'], fetch)
        for d, c, t, u in got or []:
            k = (key, d.isoformat(), t, u)
            items.setdefault(k, {'d': k[1], 's': key, 'c': c, 't': t, 'u': u, 'f': stamp})
        last = stamp if got is not None else (prev.get('sources', {}).get(key) or {}).get('fetched_utc')
        out['sources'][key] = {'name': src['name'], 'ok': got is not None, 'fetched_utc': last,
                               'count': sum(x['s'] == key for x in items.values()), 'page': pages(src, today)[0]}
    rows = [x for x in items.values() if x['s'] in active]
    rows.sort(key=lambda x: (x['f'], x['d']), reverse=True)
    head = json.dumps(out, ensure_ascii=False, indent=1)[:-2]
    body = ',\n'.join('  ' + json.dumps(x, ensure_ascii=False, separators=(',', ':')) for x in rows)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh: fh.write(f'{head},\n "items": [\n{body}\n ]\n}}\n')
    print({k: (v['ok'], v['count']) for k, v in out['sources'].items()}); print('warnings:', out['warnings'])
    return out['sources']


if __name__ == '__main__':
    result = run(sys.argv[1])
    sys.exit(0 if any(v['ok'] for v in result.values()) else 1)   # every site failed: publish nothing, show the run as failed
