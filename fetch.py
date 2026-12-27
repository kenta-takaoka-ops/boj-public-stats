"""Fetch public Japanese financial statistics into data/ (run by GitHub Actions).

Only public statistics are fetched. No personal data is used or stored, and no API key is stored in this repository
(the two keys for e-Stat / EDINET live only in GitHub Actions secrets; see codes/keyed.json below).
Sources (government statistics only; index providers' files are NOT stored here because their terms forbid redistribution):
  - Bank of Japan time-series API (stat-search.boj.or.jp): series listed in codes/*.json
  - Bank of Japan release calendar (tkohyos.xlsx)
  - Ministry of Finance JGB yield curve (jgbcm_all.csv / jgbcm.csv), auction history (xls)
  - plus any extra sources listed in codes/extra.json  ({"name": "url", ...}): MOF auction history,
    World Bank API, BIS data portal API
  - codes/optional.json: more public sources (World Bank, IMF, Eurostat, OECD, BIS, ECB, Federal Reserve Board).
    They change weekly to yearly,
    so each file is fetched once a week (6+ days after its last fetch). A failure here is only a warning (manifest
    "warnings"), so one moved URL does not stop the daily update.
    A value can be {"page": URL, "match": REGEX}: the page is read and the first link matching REGEX is fetched
    (for files whose URL changes, e.g. the BCBS CCyB workbook).
    A value {"fed": REL, "label": TEXT, "lastobs": N} fetches a preformatted package of the Federal Reserve Board
    Data Download Program (csv; lastobs "" = all observations).
    Data are taken from the original publishers only (no FRED / third-party redistribution services).
  - codes/scout_boj.json: every banking-related BOJ database (all live series, full history) for a story finder that
    compares each new figure with its whole history. Saved as data/scout/DB.json.gz on release days (BOJ calendar)
    or every few days; failures are warnings.
  - codes/keyed.json: sources that need an API key (e-Stat, EDINET). Keys come ONLY from GitHub Actions secrets
    (environment variables ESTAT_APP_ID / EDINET_API_KEY). They are never written to data/, the manifest or the
    log: error messages are redacted, and a response that contains the key is not saved.
BIS files: when the BIS API (stats.bis.org) does not answer, the same dataset is read from the official bulk download
of the BIS Data Portal (https://data.bis.org/bulkdownload), cut to the same series and saved with the same columns.
The result is compared with the previous file first; if both ways fail, the previous file is kept and the failure is
listed in the manifest. manifest "fallback" lists the files that came from the bulk download.
BOJ specs with "every": "weekly" (資金循環統計) are fetched once a week and on their release day in the BOJ calendar.
manifest.json lists every file with its hash ("files") and the time it was last fetched ("at").
Each file is written only when its content changes, so the git history shows real updates.
"""
import csv, io, json, os, re, sys, time, hashlib, datetime, zipfile, urllib.request, urllib.error, urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data')
UA = 'Mozilla/5.0 (compatible; public-stats-fetcher; +https://github.com)'
LOG = []

def get(url, tries=4, timeout=90):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*'})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa
            err = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f'{url}: {err}')

KEYS = {k: os.environ.get(k, '') for k in ('ESTAT_APP_ID', 'EDINET_API_KEY')}

def redact(text):
    text = str(text)
    for v in KEYS.values():
        if v: text = text.replace(v, '***').replace(urllib.parse.quote(v), '***')
    return re.sub(r'(appId|Subscription-Key|api_key)=[^&\s]+', r'\1=***', text)

def get_page_link(page, match, tries):
    html = get(page, tries=tries).decode('utf-8', 'replace')
    for href in re.findall(r'href="([^"]+)"', html):
        if re.search(match, href): return get(urllib.parse.urljoin(page, href), tries=tries)
    raise RuntimeError(f'{page}: no link matching {match}')

FED_DDP = 'https://www.federalreserve.gov/datadownload/'

def get_fed_package(rel, label, lastobs, tries):
    """Federal Reserve Board Data Download Program: a preformatted package (csv).
    The package list on Choose.aspx carries the query string of each package; the one whose label starts with
    `label` is fetched, with `lastobs` replaced when given ("" = all observations, "60" = last 60)."""
    html = get(f'{FED_DDP}Choose.aspx?rel={rel}', tries=tries).decode('utf-8', 'replace')
    for m in re.finditer(r'value="(rel=[^"]*?series=[0-9a-f]{32}[^"]*)"', html):
        seg = html[m.end():m.end() + 1200]
        seg = re.sub(r'<[^>]+>', ' ', seg.split('value="')[0])
        if label not in seg: continue
        q = m.group(1).replace('&amp;', '&')
        if lastobs is not None: q = re.sub(r'lastobs=[^&]*', f'lastobs={lastobs}', q)
        return get(f'{FED_DDP}Output.aspx?{q}', tries=tries)
    raise RuntimeError(f'Fed DDP {rel}: no package labelled {label}')

# ---- BIS: API first, official bulk download when the API is down
BIS_API = re.compile(r'https://stats\.bis\.org/api/v2/data/dataflow/BIS/(WS_\w+)/[\d.]+/([^?]*)')
BIS_BULK = 'https://data.bis.org/static/bulk/{}_csv_flat.zip'
BIS_DIMS = {   # dimensions of each dataset, in the order of the API key
    'WS_CREDIT_GAP': 'FREQ BORROWERS_CTY TC_BORROWERS TC_LENDERS CG_DTYPE'.split(),
    'WS_DSR': 'FREQ BORROWERS_CTY DSR_BORROWERS'.split(),
    'WS_SPP': 'FREQ REF_AREA VALUE UNIT_MEASURE'.split(),
    'WS_TC': 'FREQ BORROWERS_CTY TC_BORROWERS TC_LENDERS VALUATION UNIT_TYPE TC_ADJUST'.split(),
    'WS_CBTA': 'FREQ REF_AREA COMP_METHOD UNIT_MEASURE'.split(),
    'WS_CBPOL': 'FREQ REF_AREA'.split(),
}
BIS = {'down': None, 'zips': {}, 'used': []}      # state of this run

def bis_code(v):
    """'JP: Japan' -> 'JP' (the bulk files write codes with their labels); other text is left as it is"""
    m = re.match(r'([A-Z0-9_]{1,12}):(\s|$)', v)
    return m.group(1) if m else v

def bis_series(rows, dims):
    out = {}
    for r in rows:
        try: out.setdefault(tuple(r[d] for d in dims), {})[r['TIME_PERIOD']] = float(r['OBS_VALUE'])
        except (KeyError, ValueError, TypeError): pass
    return out

def bis_check(new, old, dims):
    """Stop if the bulk file does not look like the previous file: lost series, older data, or another scale."""
    n, o = bis_series(new, dims), bis_series(old, dims)
    if not n: raise RuntimeError('bulk file: no observations for this key')
    lost = [k for k in o if o[k] and k not in n]
    if lost: raise RuntimeError(f'bulk file: {len(lost)} series missing, e.g. {".".join(lost[0])}')
    if o and max(max(s) for s in n.values()) < max(max(s) for s in o.values() if s): raise RuntimeError('bulk file: older than the previous file')
    both = [(n[k][t], v) for k, s in o.items() for t, v in s.items() if t in n[k]]
    off = sum(1 for a, b in both if abs(a - b) > max(3.0, 0.5 * abs(b)))
    if o and (not both or off > 0.02 * len(both)): raise RuntimeError(f'bulk file: values differ from the previous file ({off} of {len(both)})')

def bis_bulk(flow, key, rel):
    dims, want = BIS_DIMS[flow], [set(filter(None, p.split('+'))) for p in key.split('.')]
    if len(want) != len(dims): raise RuntimeError(f'bulk file: key {key} does not fit {flow}')
    if flow not in BIS['zips']: BIS['zips'][flow] = get(BIS_BULK.format(flow), tries=2, timeout=300)
    z = zipfile.ZipFile(io.BytesIO(BIS['zips'][flow]))
    name = next(n for n in z.namelist() if n.lower().endswith('.csv'))
    p = os.path.join(DATA, rel); old, cols = [], None
    if os.path.exists(p):
        with open(p, encoding='utf-8', newline='') as f:
            rd = csv.DictReader(f); old = list(rd); cols = rd.fieldnames
    rows = []
    with z.open(name) as f:
        rd = csv.reader(io.TextIOWrapper(f, 'utf-8-sig', newline=''))
        head = [h.split(':')[0].strip() for h in next(rd)]              # 'FREQ:Frequency' -> 'FREQ'
        at = [head.index(d) for d in dims]
        for r in rd:
            if len(r) == len(head) and all(not w or bis_code(r[i]) in w for i, w in zip(at, want)):
                rows.append({h: bis_code(v) for h, v in zip(head, r)})
    bis_check(rows, old, dims)
    cols = cols or [h for h in head if h not in ('STRUCTURE', 'STRUCTURE_ID', 'ACTION')]
    rows.sort(key=lambda r: tuple(r[d] for d in dims) + (r['TIME_PERIOD'],))
    out = io.StringIO(); w = csv.DictWriter(out, cols, restval='', extrasaction='ignore', lineterminator='\n')
    w.writeheader(); w.writerows(rows)
    return out.getvalue().encode()

def get_bis(url, rel, tries):
    """A BIS API address -> csv. After one failure the API is not tried again in this run."""
    flow, key = BIS_API.match(url).groups()
    if not BIS['down']:
        try: return get(url, tries=tries)
        except Exception as e: BIS['down'] = str(e)
    try: blob = bis_bulk(flow, key, rel)
    except Exception as e: raise RuntimeError(f"{BIS['down']} / {e}")
    BIS['used'].append(rel); LOG.append(f'BIS API down: {rel} read from the bulk download')
    return blob

def get_source(src, tries=2, rel=None):
    if isinstance(src, str) and rel and BIS_API.match(src): return get_bis(src, rel, tries)
    if isinstance(src, str): return get(src, tries=tries)
    if 'fed' in src: return get_fed_package(src['fed'], src['label'], src.get('lastobs'), tries)
    return get_page_link(src['page'], src['match'], tries)

def save(rel, blob):
    p = os.path.join(DATA, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
    old = open(p, 'rb').read() if os.path.exists(p) else None
    if old != blob:
        open(p, 'wb').write(blob); LOG.append(f'updated {rel} ({len(blob):,} bytes)')
    return hashlib.sha256(blob).hexdigest()[:16]

_META = {}
def boj_meta(db):
    """BOJ metadata API -> (title of the database, rows with a series code). Cached per run."""
    if db not in _META:
        j = json.loads(get(f'https://www.stat-search.boj.or.jp/api/v1/getMetadata?format=json&lang=jp&db={db}', timeout=180))
        allr = j.get('RESULTSET') or []
        title = next((x.get('NAME_OF_TIME_SERIES_J', '') for x in allr if not x.get('SERIES_CODE')), db)
        _META[db] = (title, [x for x in allr if x.get('SERIES_CODE')])
    return _META[db]

def select_rows(db, rule):
    """Pick series from the BOJ metadata API. rule keys (all optional):
    all: true / prefix: [...] / sectors: [...] (characters 9-11 of FF codes) / frequency: "QUARTERLY"
    frequencies: [...] (any of) / live: true (series still updated: ends in the last two years)
    name: regex that the Japanese series name must match / not_name: regex it must not match"""
    rs = boj_meta(db)[1]
    if rule.get('frequency'): rs = [x for x in rs if x.get('FREQUENCY') == rule['frequency']]
    if rule.get('frequencies'): rs = [x for x in rs if any((x.get('FREQUENCY') or '').startswith(f) for f in rule['frequencies'])]
    if rule.get('prefix'): rs = [x for x in rs if any(x['SERIES_CODE'].startswith(p) for p in rule['prefix'])]
    if rule.get('sectors'):
        sec = set(rule['sectors']); rs = [x for x in rs if x['SERIES_CODE'][8:11] in sec]
    if rule.get('live'):
        y = str(datetime.date.today().year - 2)
        rs = [x for x in rs if str(x.get('END_OF_THE_TIME_SERIES') or '') >= y]
    if rule.get('name'): rs = [x for x in rs if re.search(rule['name'], x.get('NAME_OF_TIME_SERIES_J') or '')]
    if rule.get('not_name'): rs = [x for x in rs if not re.search(rule['not_name'], x.get('NAME_OF_TIME_SERIES_J') or '')]
    return sorted(rs, key=lambda x: x['SERIES_CODE'])

def select_by_rule(db, rule):
    return [x['SERIES_CODE'] for x in select_rows(db, rule)]

def boj(db, freq, codes, start):
    """BOJ getDataCode API, <=50 codes per request. start=None or daily -> no startDate (full history)."""
    out = []
    sd = '' if (freq == 'D' or start is None) else f'&startDate={start[freq]}'
    for i in range(0, len(codes), 50):
        chunk = codes[i:i + 50]
        url = (f'https://www.stat-search.boj.or.jp/api/v1/getDataCode?format=json&lang=jp&db={db}'
               f'&code={",".join(chunk)}' + sd)
        j = json.loads(get(url))
        if j.get('STATUS') != 200:
            # one bad code breaks the whole request: retry one by one and skip failures
            for c in chunk:
                u1 = url.split('&code=')[0] + f'&code={c}' + sd
                j1 = json.loads(get(u1))
                if j1.get('STATUS') == 200: out += j1.get('RESULTSET') or []
                else: LOG.append(f'WARN {db} {c}: {j1.get("STATUS")} {j1.get("MESSAGE")}')
            continue
        out += j.get('RESULTSET') or []
        time.sleep(1)
    slim = [{'c': s['SERIES_CODE'], 'lu': str(s.get('LAST_UPDATE', '')),
             'd': s['VALUES']['SURVEY_DATES'], 'v': s['VALUES']['VALUES']} for s in out]
    return slim

WEEKLY_DAYS = 6   # 「週1回」の取得先は、前回の取得から6日以上たっていれば取りに行く

def jst_today():
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).date()

def release_dates(name):
    """BOJ release calendar (data/boj/tkohyos.xlsx) -> set of YYYY-MM-DD for the statistic `name`"""
    import io, zipfile, xml.etree.ElementTree as ET
    p = os.path.join(DATA, 'boj', 'tkohyos.xlsx')
    if not os.path.exists(p): return set()
    try:
        z = zipfile.ZipFile(io.BytesIO(open(p, 'rb').read())); ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        sst = []
        if 'xl/sharedStrings.xml' in z.namelist():
            for si in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', ns):
                sst.append(''.join(t.text or '' for t in si.iter(f'{{{ns["m"]}}}t') if not any(t in r.iter() for r in si.findall('m:rPh', ns))))
        out = set()
        for sh in sorted(n for n in z.namelist() if re.match(r'xl/worksheets/sheet\d+\.xml$', n)):
            for row in ET.fromstring(z.read(sh)).iter(f'{{{ns["m"]}}}row'):
                cells = {}
                for c in row.findall('m:c', ns):
                    v = c.find('m:v', ns); t = v.text if v is not None else ''
                    if c.get('t') == 's' and t: t = sst[int(t)]
                    cells[re.sub(r'\d+', '', c.get('r'))] = t or ''
                if (cells.get('B') or '').replace('\n', '') != name: continue
                for col in 'EFGHIJKLMNOP':
                    v = cells.get(col, '')
                    if re.fullmatch(r'\d{5}', v): out.add((datetime.date(1899, 12, 30) + datetime.timedelta(days=int(v))).isoformat())
        return out
    except Exception as e:
        LOG.append(f'WARN calendar: {e}'); return set()

def main():
    today = datetime.date.today()
    y = today.year - 3   # three years of history: enough to pick up revisions
    start = {'M': f'{y}01', 'Q': f'{y}01', 'S': f'{y}01', 'A': f'{y}'}
    prev = {}
    pm = os.path.join(DATA, 'manifest.json')
    if os.path.exists(pm):
        try: prev = json.load(open(pm))
        except ValueError: prev = {}
    now = datetime.datetime.now(datetime.timezone.utc)
    man = {'fetched_utc': now.strftime('%Y-%m-%dT%H:%M:%SZ'), 'files': {}, 'at': {}, 'errors': [], 'warnings': [], 'skipped': []}
    def due(rel, days=WEEKLY_DAYS):
        t = (prev.get('at') or {}).get(rel)
        if not t or rel not in (prev.get('files') or {}) or not os.path.exists(os.path.join(DATA, rel)): return True
        return (now - datetime.datetime.fromisoformat(t.replace('Z', '+00:00'))).days >= days
    def keep(rel):   # not fetched this time: carry the previous entry so the manifest still lists the file
        man['files'][rel] = prev['files'][rel]; man['at'][rel] = prev['at'][rel]; man['skipped'].append(rel)
    def put(rel, blob):
        man['files'][rel] = save(rel, blob); man['at'][rel] = man['fetched_utc']
    # MOF yield curve, BOJ release calendar, and the small daily files (codes/extra.json): every run
    files = {
        'boj/tkohyos.xlsx': 'https://www.boj.or.jp/statistics/outline/tkohyos.xlsx',
        'mof/jgbcm_all.csv': 'https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv',
        'mof/jgbcm.csv': 'https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv',
    }
    extra = os.path.join(ROOT, 'codes', 'extra.json')
    if os.path.exists(extra): files.update(json.load(open(extra)))
    for rel, url in files.items():
        try: put(rel, get_source(url, tries=4, rel=rel))
        except Exception as e:
            man['errors'].append(f'{rel}: {e}')
            p = os.path.join(DATA, rel)            # keep the last good file listed, so that the other data can still be used
            if os.path.exists(p):
                man['files'][rel] = hashlib.sha256(open(p, 'rb').read()).hexdigest()[:16]; man['skipped'].append(rel)
                if (prev.get('at') or {}).get(rel): man['at'][rel] = prev['at'][rel]
    # BOJ time-series API. Specs with "every": "weekly" are fetched once a week and on their release day
    # ("release": the statistic's name in the BOJ calendar), e.g. 資金循環統計 (3,000 series, 64 requests).
    tday = jst_today().isoformat()
    for spec in sorted(f for f in os.listdir(os.path.join(ROOT, 'codes')) if f.startswith('boj') and f.endswith('.json')):
        for db, v in json.load(open(os.path.join(ROOT, 'codes', spec))).items():
            rel = f'boj/{db}.json'
            if v.get('every') == 'weekly' and not due(rel):
                rd = release_dates(v['release']) if v.get('release') else set()
                if tday not in rd and (jst_today() - datetime.timedelta(days=1)).isoformat() not in rd:
                    keep(rel); continue
            try:
                codes = v.get('codes') or select_by_rule(db, v['rule'])
                rs = boj(db, v['freq'], codes, None if v.get('full') else start)
                put(rel, json.dumps(rs, ensure_ascii=False, separators=(',', ':')).encode())
            except Exception as e:
                man['errors'].append(f'{db}: {e}')
                if rel in (prev.get('files') or {}): keep(rel)
    # optional public sources (World Bank, IMF, Eurostat, OECD, BIS, ECB, Fed): weekly; failures are warnings only
    opt = os.path.join(ROOT, 'codes', 'optional.json')
    for rel, src in (json.load(open(opt)).items() if os.path.exists(opt) else []):
        if not due(rel): keep(rel); continue
        try:
            put(rel, get_source(src, rel=rel))
        except Exception as e:
            man['warnings'].append(f'{rel}: {e}'[:300])
            if rel in (prev.get('files') or {}): keep(rel)
    # banking-wide BOJ databases for the story finder (codes/scout_boj.json): full history, gzip-compressed,
    # fetched on the statistic's release day (BOJ calendar) and otherwise every "days" days (default 7).
    # Failures are warnings. A time budget keeps the run short; databases left over are fetched next run.
    sj = os.path.join(ROOT, 'codes', 'scout_boj.json')
    t0 = time.time(); budget = 15 * 60
    import gzip
    for db, v in (json.load(open(sj)).items() if os.path.exists(sj) else []):
        rel = f'scout/{db}.json.gz'
        rd = set()
        for nm in ([v['release']] if isinstance(v.get('release'), str) else v.get('release') or []): rd |= release_dates(nm)
        on_release = tday in rd or (jst_today() - datetime.timedelta(days=1)).isoformat() in rd
        if not on_release and not due(rel, v.get('days', 7)):
            keep(rel); continue
        if time.time() - t0 > budget:
            man['warnings'].append(f'{rel}: postponed (time budget)')
            if rel in (prev.get('files') or {}): keep(rel)
            continue
        try:
            title, _ = boj_meta(db)
            rows = select_rows(db, v.get('rule') or {'all': True, 'live': True})
            meta = {x['SERIES_CODE']: [x.get('NAME_OF_TIME_SERIES_J', ''), x.get('UNIT_J', ''), x.get('FREQUENCY', '')] for x in rows}
            rs = []
            for fq in sorted({m[2] for m in meta.values()}):   # the API takes one frequency per request
                rs += boj(db, 'M', [c for c, m in meta.items() if m[2] == fq], None)
            blob = json.dumps({'db': db, 'title': title, 'meta': meta, 'data': rs}, ensure_ascii=False, separators=(',', ':')).encode()
            put(rel, gzip.compress(blob, mtime=0))
        except Exception as e:
            man['warnings'].append(f'{rel}: {e}'[:300])
            if rel in (prev.get('files') or {}): keep(rel)
    # keyed sources (e-Stat; annual data): weekly, only when the secret is set; never store or print the key
    kj = os.path.join(ROOT, 'codes', 'keyed.json')
    for rel, src in (json.load(open(kj)).items() if os.path.exists(kj) else []):
        need = re.findall(r'\{(\w+)\}', src)
        if not all(KEYS.get(k) for k in need):
            man['warnings'].append(f'{rel}: skipped (secret not set)')
            if rel in (prev.get('files') or {}): keep(rel)
            continue
        if not due(rel): keep(rel); continue
        try:
            blob = get(src.format(**{k: urllib.parse.quote(KEYS[k]) for k in need}), tries=2)
            for k in need:  # never keep the key, even if the API echoes the request back
                blob = blob.replace(KEYS[k].encode(), b'***').replace(urllib.parse.quote(KEYS[k]).encode(), b'***')
            put(rel, blob)
        except Exception as e:
            man['warnings'].append(redact(f'{rel}: {e}')[:300])
            if rel in (prev.get('files') or {}): keep(rel)
    if BIS['used']: man['fallback'] = BIS['used']
    save('manifest.json', json.dumps(man, ensure_ascii=False, indent=1).encode())
    print('\n'.join(LOG) or 'no changes'); print('errors:', man['errors']); print('warnings:', man['warnings'])
    print('skipped (weekly, not due):', len(man['skipped']))
    fetched = len(man['files']) - len(man['skipped'])
    sys.exit(1 if fetched == 0 and man['errors'] else 0)

if __name__ == '__main__':
    main()
