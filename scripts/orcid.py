"""Add ORCID iDs to retraction records, using OpenAlex authorships.

Uses the OpenAlex id mapping cached by contamination.py. Incremental: only works not yet
fetched are requested. Output: {record id: [[author name, orcid or ""], ...]} for records
where at least one author has an ORCID.

Usage: python scripts/orcid.py retraction_watch.csv cache_dir out_json
"""
import csv, json, os, sys, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

SRC, CACHE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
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

rid2w = {}
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        d = (r['OriginalPaperDOI'] or '').strip().lower()
        pm = (r['OriginalPaperPubMedID'] or '').strip()
        w = doimap.get(d) if d.startswith('10.') else None
        w = w or (pmidmap.get(pm) if pm not in ('', '0') else None)
        if w:
            rid2w[int(r['Record ID'])] = w

todo = sorted({w for w in rid2w.values() if w not in auth})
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
    for w in res.get('results', []):
        out[w['id'].rsplit('/', 1)[-1]] = [
            [(a.get('author') or {}).get('display_name') or a.get('raw_author_name') or '',
             ((a.get('author') or {}).get('orcid') or '').rsplit('/', 1)[-1]]
            for a in (w.get('authorships') or [])]
    return out


with ThreadPoolExecutor(6) as ex:
    for n, out in enumerate(ex.map(fetch, batches)):
        auth.update(out)
        if n % 200 == 0:
            print(f'  batch {n}/{len(batches)}', flush=True)
            save('authorships.json', auth)
save('authorships.json', auth)

res = {}
for rid, w in rid2w.items():
    a = auth.get(w) or []
    if any(o for _, o in a):
        res[rid] = a
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(res, f, ensure_ascii=False, separators=(',', ':'))
print('records with at least one ORCID', len(res),
      'distinct ORCIDs', len({o for a in res.values() for _, o in a if o}), flush=True)
