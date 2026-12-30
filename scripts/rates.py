"""Retraction rates for /trends: retractions as a share of all publications, by first-author country and by specialty.

Numerator and denominator come from the same source (OpenAlex) and follow the same rules:
journal articles and reviews (OpenAlex type article or review), published from 2000 through the last full year.
- Numerator: retracted papers (notice type Retraction; withdrawals and removals left out) that OpenAlex knows,
  counted once per paper, by the OpenAlex publication year and type of the retracted paper.
- Country: the first author's country (OpenAlex author position "first", countries of the author and of the
  author's institutions, as in orcid.py; an author with institutions in two countries counts for both).
  OpenAlex cannot count publications by first-author country directly, so the denominator is estimated:
  publications with any author in the country (exact OpenAlex count) x the share of them whose first author is
  in the country (from a random OpenAlex sample of 400 of that country's publications).
- Specialty: the OpenAlex subfield of the paper's primary topic (e.g. Obstetrics and Gynecology, Oncology);
  the denominator is the exact OpenAlex count of publications in that subfield.

Denominators are refreshed every 30 days (cache/rates_denom.json); numerators every night.
Usage: python scripts/rates.py retraction_watch.csv cache_dir out_json
"""
import csv, datetime, json, os, random, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

SRC, CACHE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
OA_KEY = os.environ.get('OPENALEX_API_KEY', '')
UA = {'User-Agent': 'PubEvi (open data)'}
Y0 = 2000
Y1 = datetime.date.today().year - 1          # last full year
FILTER = f'type:article|review,publication_year:{Y0}-{Y1}'
SAMPLE = 400                                  # works sampled per country for the first-author share
MIN_PUBS = 10000                              # countries with fewer publications (any author) are not sampled
DENOM_DAYS = 30
HERE = os.path.dirname(os.path.abspath(__file__))


def get(url, tries=6):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:
            if i == tries - 1:
                print('FAILED', url[:140], e, flush=True)
                return None
            time.sleep(2 ** i)


def oa(path, params):
    params = dict(params)
    if OA_KEY:
        params['api_key'] = OA_KEY
    return get('https://api.openalex.org/' + path + '?' + urllib.parse.urlencode(params, safe=':|,-'))


def load(name, default):
    p = os.path.join(CACHE, name)
    return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else default


def save(name, obj):
    p = os.path.join(CACHE, name)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(p + '.tmp', p)


def tail(u):
    return (u or '').rsplit('/', 1)[-1]


def first_countries(w):
    for a in (w.get('authorships') or []):
        if a.get('author_position') == 'first':
            cc = list(a.get('countries') or [])
            for inst in (a.get('institutions') or []):
                if inst.get('country_code') and inst['country_code'] not in cc:
                    cc.append(inst['country_code'])
            return cc
    return []


def group(by, flt=FILTER):
    """{key: [count, display name]} for an OpenAlex group_by (first 200 groups, largest first;
    OpenAlex does not page group_by without an API key)."""
    res = oa('works', {'filter': flt, 'group_by': by, 'per_page': 200})
    if res is None:
        return None
    return {tail(g['key']): [g['count'], g.get('key_display_name') or ''] for g in (res.get('group_by') or [])}


def subfield_groups():
    """subfields by domain (each domain has under 200), so none is cut off"""
    out = {}
    for dm in (1, 2, 3, 4):
        g = group('primary_topic.subfield.id', FILTER + f',primary_topic.domain.id:{dm}')
        if g is None:
            return None
        out.update(g)
    return out


# ---------- denominators (every 30 days) ----------
den = load('rates_denom.json', {})
fresh = den.get('window') == [Y0, Y1] and den.get('date', '') >= (datetime.date.today() - datetime.timedelta(DENOM_DAYS)).isoformat()
if not fresh:
    print('refreshing denominators', FILTER, flush=True)
    sub = subfield_groups()
    sfields = {}
    for page in (1, 2):
        res = oa('subfields', {'per_page': 200, 'page': page, 'select': 'id,display_name,field'})
        for s in (res or {}).get('results', []):
            sfields[tail(s['id'])] = [s['display_name'], (s.get('field') or {}).get('display_name', '')]
    cty = group('authorships.countries')   # the 200 largest; the smallest of them is far under MIN_PUBS
    if sub and cty and sfields:
        def share(code):
            hit = seen = 0
            for page in range(1, SAMPLE // 200 + 1):
                res = oa('works', {'filter': FILTER + ',authorships.countries:' + code, 'sample': SAMPLE, 'seed': 7,
                                   'per_page': 200, 'page': page, 'select': 'id,authorships'})
                if res is None:
                    return None
                for w in res.get('results', []):
                    seen += 1
                    hit += code in first_countries(w)
            return [hit, seen]
        big = sorted(c for c, v in cty.items() if v[0] >= MIN_PUBS and len(c) == 2)
        with ThreadPoolExecutor(4) as ex:
            shares = dict(zip(big, ex.map(share, big)))
        den = {'window': [Y0, Y1], 'date': datetime.date.today().isoformat(), 'filter': FILTER,
               'subfield': sub, 'subfields': sfields, 'country': cty,
               'share': {c: s for c, s in shares.items() if s and s[1]}}
        save('rates_denom.json', den)
    elif not den:
        print('could not get the denominators; no rates tonight', flush=True)
        sys.exit(0)
    else:
        print('could not refresh the denominators; using the ones from', den.get('date'), flush=True)
        Y0, Y1 = den['window']

# ---------- numerators ----------
doimap, pmidmap = load('doi_to_oa.json', {}), load('pmid_to_oa.json', {})
first = load('firstauthor.json', {})   # written by orcid.py: W -> first author's country codes
meta = load('workmeta.json', {})       # W -> [type, year, subfield id]


def is_retraction(r):
    return (r.get('RetractionNature') or '').strip() == 'Retraction' and (r.get('Kind') or '').strip() not in ('Withdrawn', 'Removed')


ws, nret, seen_doi = set(), 0, set()   # records that share a DOI are one publication
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        if not is_retraction(r):
            continue
        d = (r['OriginalPaperDOI'] or '').strip().lower()
        nret += not (d.startswith('10.') and d in seen_doi)
        seen_doi.add(d)
        pm = (r['OriginalPaperPubMedID'] or '').strip()
        w = doimap.get(d) if d.startswith('10.') else None
        w = w or (pmidmap.get(pm) if pm not in ('', '0') else None)
        if w:
            ws.add(w)

todo = sorted(w for w in ws if w not in meta or w not in first)
batches = [todo[i:i + 50] for i in range(0, len(todo), 50)]
print('retractions', nret, 'known to OpenAlex', len(ws), 'details to fetch', len(todo), flush=True)


def fetch(b):
    res = oa('works', {'filter': 'openalex:' + '|'.join(b), 'select': 'id,type,publication_year,primary_topic,authorships', 'per_page': 100})
    if res is None:
        return None
    out = {w: ['', 0, ''] for w in b}
    fa = {}
    for w in res.get('results', []):
        wid = tail(w['id'])
        pt = w.get('primary_topic') or {}
        out[wid] = [w.get('type') or '', w.get('publication_year') or 0, tail((pt.get('subfield') or {}).get('id'))]
        fa[wid] = first_countries(w)
    return out, fa


with ThreadPoolExecutor(6) as ex:
    for n, got in enumerate(ex.map(fetch, batches)):
        if not got:
            continue
        meta.update(got[0])
        for w, cc in got[1].items():
            first.setdefault(w, cc)
        if n % 200 == 0:
            save('workmeta.json', meta)
save('workmeta.json', meta)

inwin = [w for w in ws if w in meta and meta[w][0] in ('article', 'review') and Y0 <= (meta[w][1] or 0) <= Y1]
cnum, snum, cknown = {}, {}, 0
for w in inwin:
    cc = first.get(w) or []
    if cc:
        cknown += 1
    for c in dict.fromkeys(cc):
        cnum[c] = cnum.get(c, 0) + 1
    s = meta[w][2]
    if s:
        snum[s] = snum.get(s, 0) + 1

names = json.load(open(os.path.join(HERE, 'country_names.json'), encoding='utf-8'))
country = []
for c, (hit, seen) in den['share'].items():
    whole = den['country'].get(c, [0, ''])[0]
    est = round(whole * hit / seen)
    if est < MIN_PUBS:
        continue
    country.append([names.get(c) or den['country'][c][1] or c, c, cnum.get(c, 0), est, whole, hit, seen])
country.sort(key=lambda r: -r[2] / r[3])

subfield = []
for s, (cnt, nm) in den['subfield'].items():
    if not s or s not in den['subfields'] or cnt < 1000:
        continue
    subfield.append([den['subfields'][s][0], den['subfields'][s][1], snum.get(s, 0), cnt])
subfield.sort(key=lambda r: -r[2] / r[3])

res = {'window': [Y0, Y1], 'built': datetime.date.today().isoformat(), 'denominators': den['date'],
       'sample': SAMPLE, 'min_pubs': MIN_PUBS,
       'retractions': nret, 'in_openalex': len(ws), 'in_window': len(inwin), 'country_known': cknown,
       'with_subfield': sum(snum.values()),
       'total_pubs': sum(v[0] for v in den['subfield'].values()),
       'country': country, 'subfield': subfield}
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(res, f, ensure_ascii=False, separators=(',', ':'))
print('rates: retractions in window', len(inwin), 'countries', len(country), 'subfields', len(subfield), flush=True)
