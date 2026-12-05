"""Add ORCID iDs to retraction records, using OpenAlex authorships.

Uses the OpenAlex id mapping cached by contamination.py. Incremental: only works not yet
fetched are requested. Output: {record id: [[author name, orcid or ""], ...]} for records
where at least one author has an ORCID.

Also records the country of each paper's first author (OpenAlex author position "first"), written to a second
file when one is given: {"countries": [names], "r": {record id: index or [indexes]}}. Country codes are turned into
Retraction Watch's own country names, learned from records where both name one country. When OpenAlex has no
country for the first author, a record whose Retraction Watch entry names a single country uses that country
(all authors share it).

Usage: python scripts/orcid.py retraction_watch.csv cache_dir out_json [first_author_country_json]
"""
import csv, json, os, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

SRC, CACHE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
FAOUT = sys.argv[4] if len(sys.argv) > 4 else None
OA_KEY = os.environ.get('OPENALEX_API_KEY', '')
UA = {'User-Agent': 'PubEvi (open data)'}


def get(url, tries=6):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:
            if i == tries - 1:
                print('FAILED', url[:120], e, flush=True)
                return None
            time.sleep(2 ** i)


def load(name, default):
    p = os.path.join(CACHE, name)
    return json.load(open(p, encoding='utf-8')) if os.path.exists(p) else default


def save(name, obj):
    p = os.path.join(CACHE, name)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(p + '.tmp', p)


doimap, pmidmap = load('doi_to_oa.json', {}), load('pmid_to_oa.json', {})
auth = load('authorships.json', {})   # W -> [[name, orcid]]
first = load('firstauthor.json', {})  # W -> country codes of the first author's institutions

rid2w, rwcountry = {}, {}
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        cs = [c.strip() for c in (r['Country'] or '').split(';') if c.strip() and c.strip() != 'Unknown']
        rwcountry[int(r['Record ID'])] = cs
        d = (r['OriginalPaperDOI'] or '').strip().lower()
        pm = (r['OriginalPaperPubMedID'] or '').strip()
        w = doimap.get(d) if d.startswith('10.') else None
        w = w or (pmidmap.get(pm) if pm not in ('', '0') else None)
        if w:
            rid2w[int(r['Record ID'])] = w

todo = sorted({w for w in rid2w.values() if w not in auth or w not in first})
batches = [todo[i:i + 50] for i in range(0, len(todo), 50)]
print('authorship lookups', len(todo), 'in', len(batches), 'batches', flush=True)


def fetch(ws):
    params = {'filter': 'openalex:' + '|'.join(ws), 'select': 'id,authorships', 'per_page': 100}
    if OA_KEY:
        params['api_key'] = OA_KEY
    res = get('https://api.openalex.org/works?' + urllib.parse.urlencode(params, safe=':|'))
    if res is None:
        return {}
    out = {w: [] for w in ws}
    fa = {w: [] for w in ws}
    for w in res.get('results', []):
        wid = w['id'].rsplit('/', 1)[-1]
        for a in (w.get('authorships') or []):
            if a.get('author_position') == 'first':
                cc = list(a.get('countries') or [])
                for inst in (a.get('institutions') or []):
                    if inst.get('country_code') and inst['country_code'] not in cc:
                        cc.append(inst['country_code'])
                fa[wid] = cc
                break
        out[wid] = [
            [(a.get('author') or {}).get('display_name') or a.get('raw_author_name') or '',
             ((a.get('author') or {}).get('orcid') or '').rsplit('/', 1)[-1]]
            for a in (w.get('authorships') or [])]
    return out, fa


with ThreadPoolExecutor(6) as ex:
    for n, got in enumerate(ex.map(fetch, batches)):
        if not got:
            continue
        out, fa = got
        auth.update(out)
        first.update(fa)
        if n % 200 == 0:
            print(f'  batch {n}/{len(batches)}', flush=True)
            save('authorships.json', auth)
            save('firstauthor.json', first)
save('authorships.json', auth)
save('firstauthor.json', first)

res = {}
for rid, w in rid2w.items():
    a = auth.get(w) or []
    if any(o for _, o in a):
        res[rid] = a
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(res, f, ensure_ascii=False, separators=(',', ':'))
print('records with at least one ORCID', len(res),
      'distinct ORCIDs', len({o for a in res.values() for _, o in a if o}), flush=True)

# ---------- country of the first author ----------
if FAOUT:
    from collections import Counter, defaultdict
    seen = defaultdict(Counter)          # OpenAlex code -> Retraction Watch names seen with it
    for rid, w in rid2w.items():
        cc, rw = first.get(w) or [], rwcountry.get(rid) or []
        if len(cc) == 1 and len(rw) == 1:
            seen[cc[0]][rw[0]] += 1
    code2name = {c: k.most_common(1)[0][0] for c, k in seen.items()}
    names, idx, out, src = [], {}, {}, Counter()
    def ix(name):
        if name not in idx:
            idx[name] = len(names)
            names.append(name)
        return idx[name]
    for rid, rw in rwcountry.items():
        w = rid2w.get(rid)
        cc = [code2name.get(c, c) for c in (first.get(w) or [])] if w else []
        if cc:
            src['openalex'] += 1
        elif len(rw) == 1:
            cc = rw
            src['retraction watch, single country'] += 1
        else:
            src['unknown'] += 1
            continue
        v = [ix(c) for c in dict.fromkeys(cc)]
        out[rid] = v[0] if len(v) == 1 else v
    with open(FAOUT, 'w', encoding='utf-8') as f:
        json.dump({'countries': names, 'r': out}, f, ensure_ascii=False, separators=(',', ':'))
    print('first author country:', dict(src), 'country names', len(names), flush=True)
