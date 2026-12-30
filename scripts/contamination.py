"""Find meta-analyses, systematic reviews and guidelines that cite retracted papers.

Sources: Retraction Watch CSV (Crossref), OpenAlex (citations), PubMed E-utilities (publication types),
Crossref reference lists (to confirm that each citation really is the retracted paper; see refcheck.py).
Incremental: cache lives in CACHE_DIR; each run refreshes new retractions plus one seventh
of the older ones, so every citation list is refreshed at least weekly.

Usage: python scripts/contamination.py retraction_watch.csv cache_dir out_json [--full]
"""
import csv, json, os, sys, time, re, datetime, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
import refcheck

SRC, CACHE, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
FULL = '--full' in sys.argv
NOFETCH = '--no-fetch' in sys.argv  # rebuild output from cache only
os.makedirs(CACHE, exist_ok=True)
OA = 'https://api.openalex.org/works'
UA = {'User-Agent': 'PubEvi (open data)'}
OA_KEY = os.environ.get('OPENALEX_API_KEY', '')
NCBI_KEY = os.environ.get('NCBI_API_KEY', '')
CR_MAILTO = os.environ.get('CROSSREF_MAILTO', '')  # puts requests in Crossref's faster "polite" pool
CR_BUDGET = int(os.environ.get('REFCHECK_BUDGET', '8000'))  # citing works checked per night
CR_MINUTES = float(os.environ.get('REFCHECK_MINUTES', '90'))  # stop checking after this, so the run always publishes

TITLE_TERMS = ['"meta-analysis"', '"meta-analyses"', 'metaanalysis', '"systematic review"',
               '"pooled analysis"', 'guideline', 'guidelines', '"consensus statement"',
               '"practice bulletin"', '"committee opinion"', '"position statement"', 'recommendations',
               '"consult series"', '"practice advisory"', '"clinical practice update"', '"clinical consensus"',
               '"scientific impact paper"']
TITLE_FILTER = 'title.search:' + ' OR '.join(TITLE_TERMS)
REVIEW_FILTER = 'type:review'  # narrative reviews (and others OpenAlex classes as reviews)
RV_BUDGET = int(os.environ.get('REVIEW_BACKFILL', '10000'))  # retracted works first searched for reviews per night
RV_MINUTES = float(os.environ.get('REVIEW_MINUTES', '40'))  # stop the review search after this, so the run always publishes


oa_state = {'out': False, 'failed': 0, 'cost': 0.0}   # daily allowance used up; OpenAlex requests given up on; dollars used by this step


def get(url, data=None, tries=6):
    is_oa = url.startswith(OA)
    for i in range(tries):
        if is_oa and oa_state['out']:
            return None
        try:
            req = urllib.request.Request(url, data=data, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                if is_oa:
                    try:
                        oa_state['cost'] += float(r.headers.get('x-ratelimit-cost-usd') or 0)
                    except ValueError:
                        pass
                return json.loads(r.read().decode('utf-8'))
        except Exception as e:  # retry on rate limits and transient errors
            if is_oa and getattr(e, 'code', None) == 429:
                try:
                    body = e.read().decode('utf-8', 'replace')
                except Exception:
                    body = ''
                try:
                    wait = int(e.headers.get('Retry-After') or 0)
                except Exception:
                    wait = 0
                low = body.lower()
                if ('daily' in low and 'exhausted' in low) or 'insufficient budget' in low or wait > 600:   # no use retrying until it comes back
                    if not oa_state['out']:
                        print('OpenAlex daily allowance used up:', body[:300], flush=True)
                    oa_state['out'] = True
                    return None
            if i == tries - 1:
                if is_oa:
                    oa_state['failed'] += 1
                print('FAILED', url[:160], e, flush=True)
                return None
            time.sleep(2 ** i)


def oa(params):
    if OA_KEY:
        params['api_key'] = OA_KEY
    return get(OA + '?' + urllib.parse.urlencode(params, safe=':|,"'))


def load(name, default):
    p = os.path.join(CACHE, name)
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return default


def save(name, obj):
    p = os.path.join(CACHE, name)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(p + '.tmp', p)


def short(w):
    return w.rsplit('/', 1)[-1] if w else w


def parse_date(s):
    try:
        return datetime.datetime.strptime(s.split(' ')[0], '%m/%d/%Y').strftime('%Y-%m-%d')
    except Exception:
        return ''


# ---------- 1. retractions and expressions of concern ----------
# Expressions of concern are kept as their own records (nature 'eoc'). A paper that also has a
# retraction notice counts only as retracted, so the two groups never overlap.
recs, eocs = [], []
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        nat = (r['RetractionNature'] or '').strip()
        if nat not in ('Retraction', 'Expression of concern'):
            continue
        d = (r['OriginalPaperDOI'] or '').strip().lower()
        pm = (r['OriginalPaperPubMedID'] or '').strip()
        rec = {'rid': int(r['Record ID']), 'doi': d if d.startswith('10.') else '',
               'pmid': pm if pm not in ('', '0') else '', 'rdate': parse_date(r['RetractionDate']),
               'title': (r['Title'] or '').strip(), 'eoc': nat != 'Retraction' or (r.get('Kind') or 'Retracted') != 'Retracted',  # withdrawn and removed: not retractions
               'atype': r.get('ArticleType') or ''}
        (eocs if rec['eoc'] else recs).append(rec)
ret_doi = {r['doi'] for r in recs if r['doi']}
ret_pmid = {r['pmid'] for r in recs if r['pmid']}
eocs = [r for r in eocs if not (r['doi'] and r['doi'] in ret_doi) and not (r['pmid'] and r['pmid'] in ret_pmid)]
print('retractions', len(recs), 'expressions of concern (not retracted)', len(eocs), flush=True)
recs += eocs

# ---------- 2. map to OpenAlex ids ----------
doimap = load('doi_to_oa.json', {})   # doi -> W id or ''
pmidmap = load('pmid_to_oa.json', {})


def map_batch(kind, keys):
    flt = ('doi:' if kind == 'doi' else 'pmid:') + '|'.join(keys)
    res = oa({'filter': flt, 'select': 'id,doi,ids', 'per_page': 100})
    found = {}
    if res is None:
        return None
    for w in res.get('results', []):
        if kind == 'doi' and w.get('doi'):
            found[w['doi'].replace('https://doi.org/', '').lower()] = short(w['id'])
        if kind == 'pmid' and w.get('ids', {}).get('pmid'):
            found[w['ids']['pmid'].rsplit('/', 1)[-1]] = short(w['id'])
    return {k: found.get(k, '') for k in keys}


def run_map(kind, keys, store):
    todo = [] if NOFETCH else [k for k in keys if k not in store and not re.search(r'[,|"\s]', k)]
    batches = [todo[i:i + 50] for i in range(0, len(todo), 50)]
    print(f'mapping {kind}: {len(todo)} new in {len(batches)} batches', flush=True)
    with ThreadPoolExecutor(6) as ex:
        for n, out in enumerate(ex.map(lambda b: map_batch(kind, b), batches)):
            if out:
                store.update(out)
            if n % 100 == 0:
                print(f'  {kind} batch {n}/{len(batches)}', flush=True)
    save('doi_to_oa.json' if kind == 'doi' else 'pmid_to_oa.json', store)


run_map('doi', sorted({r['doi'] for r in recs if r['doi']}), doimap)
run_map('pmid', sorted({r['pmid'] for r in recs if r['pmid'] and not doimap.get(r['doi'])}), pmidmap)

w2rid = {}
for r in recs:
    w = doimap.get(r['doi']) or pmidmap.get(r['pmid'])
    if w:
        w2rid.setdefault(w, []).append(r['rid'])
print('retractions matched in OpenAlex', sum(len(v) for v in w2rid.values()), flush=True)

# ---------- 3. citing reviews, meta-analyses, guidelines ----------
citers = load('citers.json', {})        # citing W -> {t, doi, pmid, date, j, refs:[retracted W]}
done = load('cited_done.json', {})      # retracted W -> date last checked
allw = sorted(w2rid)
today = datetime.date.today()
slot = today.toordinal() % 7


def due(w, dates):
    """One seventh of the papers each day, plus any whose last check is more than 7 days old (a day that was
    cut short is caught up the next day). Papers already checked today are not checked again by a second run."""
    d = dates.get(w)
    if FULL or not d:
        return True
    if d == today.isoformat():
        return False
    return int(w[1:]) % 7 == slot or (today - datetime.date.fromisoformat(d)).days > 7


todo = [] if NOFETCH else [w for w in allw if due(w, done)]
late = set(todo)
batches = [todo[i:i + 100] for i in range(0, len(todo), 100)]   # 100 per call: a title search costs 10 times a list call
print(f'citation search: {len(todo)} retracted works in {len(batches)} batches', flush=True)
retracted_set = set(allw)


def cite_batch(ws, flt=TITLE_FILTER):
    out, cursor = {}, '*'
    while cursor:
        res = oa({'filter': 'cites:' + '|'.join(ws) + ',' + flt,
                  'select': 'id,doi,title,publication_date,ids,referenced_works,primary_location,type,is_retracted',
                  'per_page': 200, 'cursor': cursor})
        if res is None:
            return ws, None
        for w in res.get('results', []):
            refs = [short(x) for x in (w.get('referenced_works') or [])]
            hit = [x for x in refs if x in retracted_set]
            if not hit:
                continue
            src = ((w.get('primary_location') or {}).get('source') or {})
            out[short(w['id'])] = {
                't': w.get('title') or '', 'doi': (w.get('doi') or '').replace('https://doi.org/', ''),
                'pmid': ((w.get('ids') or {}).get('pmid') or '').rsplit('/', 1)[-1],
                'date': w.get('publication_date') or '', 'j': src.get('display_name') or '',
                'refs': hit, 'ret': 1 if w.get('is_retracted') else 0,
                'typ': w.get('type') or ''}
        cursor = res.get('meta', {}).get('next_cursor')
        if not res.get('results'):
            cursor = None
    return ws, out


with ThreadPoolExecutor(3) as ex:   # title searches are throttled sooner than lists
    for n, (ws, out) in enumerate(ex.map(cite_batch, batches)):
        if out is None:
            continue
        for k, v in out.items():
            if k in citers:
                v['refs'] = sorted(set(v['refs']) | set(citers[k]['refs']))
                v['pt'] = citers[k].get('pt')
            citers[k] = v
        for w in ws:
            done[w] = today.isoformat()
        if n % 100 == 0:
            print(f'  cite batch {n}/{len(batches)} citers so far {len(citers)}', flush=True)
            save('citers.json', citers); save('cited_done.json', done)
save('citers.json', citers); save('cited_done.json', done)

# 3a. the same search for works OpenAlex classes as reviews (narrative reviews). Tracked separately so
# that works already searched for meta-analyses and guidelines get their first review search too,
# spread over a few nights to stay inside OpenAlex's free daily allowance.
done_rv = load('cited_done_rv.json', {})
first = [w for w in allw if w not in done_rv]
refresh = [w for w in allw if w in done_rv and due(w, done_rv)]
todo_rv = [] if NOFETCH else first[:RV_BUDGET] + refresh
rv_batches = [todo_rv[i:i + 50] for i in range(0, len(todo_rv), 50)]
print(f'review search: {len(todo_rv)} retracted works ({len(first)} never searched) in {len(rv_batches)} batches', flush=True)
RV_DEADLINE = time.time() + RV_MINUTES * 60


def rv_batch(b):
    if time.time() > RV_DEADLINE:  # out of time: these works stay unsearched until the next run
        return b, None
    return cite_batch(b, REVIEW_FILTER)


rv_failed = 0
with ThreadPoolExecutor(6) as ex:
    for n, (ws, out) in enumerate(ex.map(rv_batch, rv_batches)):
        if out is None:
            rv_failed += 1
        if out is None:
            continue
        for k, v in out.items():
            if k in citers:
                v['refs'] = sorted(set(v['refs']) | set(citers[k]['refs']))
                v['pt'] = citers[k].get('pt')
            citers[k] = v
        for w in ws:
            done_rv[w] = today.isoformat()
        if n % 100 == 0:
            print(f'  review batch {n}/{len(rv_batches)} citers so far {len(citers)}', flush=True)
            save('citers.json', citers); save('cited_done_rv.json', done_rv)
save('citers.json', citers); save('cited_done_rv.json', done_rv)
print(f'review search: {len(rv_batches) - rv_failed} batches done, {rv_failed} left for later', flush=True)

# 3c. total citation count of each retracted work in OpenAlex (all citing works, any type),
# so a paper's page can link to the full list. Refreshed weekly like the citation search.
citedby = load('citedby.json', {})
late |= set(todo_rv)
todo_cb = [] if NOFETCH else [w for w in allw if w not in citedby or w in late]
cb_batches = [todo_cb[i:i + 100] for i in range(0, len(todo_cb), 100)]
print(f'citation counts: {len(todo_cb)} works in {len(cb_batches)} batches', flush=True)


def count_batch(ws):
    res = oa({'filter': 'ids.openalex:' + '|'.join(ws), 'select': 'id,cited_by_count', 'per_page': 100})
    if res is None:
        return None
    return {short(w['id']): w.get('cited_by_count') or 0 for w in res.get('results', [])}


with ThreadPoolExecutor(6) as ex:
    for out in ex.map(count_batch, cb_batches):
        if out:
            citedby.update(out)
save('citedby.json', citedby)

# how complete this run was; the last step of the workflow reads it and reports a run that was cut short
if not NOFETCH:
    still = {'title': sum(due(w, done) for w in allw), 'review': sum(due(w, done_rv) for w in allw)}
    health = {'date': today.isoformat(), 'allowance_used_up': oa_state['out'], 'openalex_failed': oa_state['failed'],
              'openalex_cost_usd': round(oa_state['cost'], 4), 'papers': len(allw), 'not_checked': still}
    save('health.json', health)
    print('OpenAlex checks:', json.dumps(health), flush=True)

# ---------- 3b. confirm each citation against the publisher's reference list ----------
# checks[citing W][retracted W] = 'ok' | 'bad' | '?'.  Only 'bad' pairs are dropped from the output.
checks = load('refcheck.json', {})
w2rec = {}
for r in recs:
    w = doimap.get(r['doi']) or pmidmap.get(r['pmid'])
    if w:
        w2rec.setdefault(w, r)


def crossref_refs(doi):
    """Reference list deposited with Crossref, [] if none, None if the lookup failed."""
    url = 'https://api.crossref.org/works/' + urllib.parse.quote(doi) + (
        '?mailto=' + urllib.parse.quote(CR_MAILTO) if CR_MAILTO else '')
    ua = {'User-Agent': 'PubEvi (open data' + ('; mailto:' + CR_MAILTO if CR_MAILTO else '') + ')'}
    for i in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=ua), timeout=60) as r:
                return json.loads(r.read().decode('utf-8')).get('message', {}).get('reference') or []
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            time.sleep(2 ** i + (5 if e.code == 429 else 0))
        except Exception:
            time.sleep(2 ** i)
    return None


CR_DEADLINE = time.time() + CR_MINUTES * 60


# marks[citing W][retracted W] = 1 if the citing work's reference list labels the paper as retracted, else 0.
# Filled from the same Crossref lookup; pairs checked before this was added are filled in over a few nights.
marks = load('marks.json', {})


def check_one(item):
    w, v = item
    if time.time() > CR_DEADLINE:  # out of time: leave the rest for the next run
        return w, None, None
    refs = crossref_refs(v['doi'])
    if refs is None:
        return w, None, None
    out, mk = {}, {}
    for x in v['refs']:
        rec = w2rec.get(x)
        out[x] = refcheck.verdict(refs, rec['doi'], rec['title']) if rec else '?'
        mk[x] = 1 if rec and refcheck.marked(refs, rec['doi'], rec['title']) else 0
    return w, out, mk


def needs(w, v, store):
    return any(x not in store.get(w, {}) for x in v['refs'])


pending = [] if NOFETCH else [(w, v) for w, v in citers.items()
                              if v.get('doi') and (needs(w, v, checks) or needs(w, v, marks))]
# never-checked citations first, newest first; then the older pairs that still need their retraction mark
pending.sort(key=lambda wv: (needs(wv[0], wv[1], checks), wv[1].get('date') or ''), reverse=True)
pending = pending[:CR_BUDGET]
print(f'reference check: {len(pending)} citing works (budget {CR_BUDGET})', flush=True)
with ThreadPoolExecutor(3) as ex:  # Crossref allows a few parallel requests
    for n, (w, out, mk) in enumerate(ex.map(check_one, pending)):
        if out is not None:
            checks.setdefault(w, {}).update(out)
            marks.setdefault(w, {}).update(mk)
        if n % 1000 == 0:
            print(f'  refcheck {n}/{len(pending)}', flush=True)
            save('refcheck.json', checks); save('marks.json', marks)
save('refcheck.json', checks); save('marks.json', marks)
print('retraction marks: pairs marked', sum(1 for d in marks.values() for v in d.values() if v),
      'citing works still to read for marks', sum(1 for w, v in citers.items() if v.get('doi') and needs(w, v, marks)), flush=True)
left = sum(1 for w, v in citers.items() if v.get('doi') and any(x not in checks.get(w, {}) for x in v['refs']))
print('reference check: citing works still to check', left, flush=True)
bad_pairs = sum(1 for d in checks.values() for v in d.values() if v == 'bad')
print('reference check: pairs confirmed', sum(1 for d in checks.values() for v in d.values() if v == 'ok'),
      'rejected', bad_pairs, flush=True)

# ---------- 4. PubMed publication types ----------
pubtypes = load('pubtypes.json', {})  # pmid -> [types]


def esummary(ids):
    data = urllib.parse.urlencode({'db': 'pubmed', 'id': ','.join(ids), 'retmode': 'json',
                                   **({'api_key': NCBI_KEY} if NCBI_KEY else {})}).encode()
    res = get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi', data=data)
    time.sleep(0.12 if NCBI_KEY else 0.4)
    if not res:
        return {}
    r = res.get('result', {})
    return {u: r[u].get('pubtype', []) for u in r.get('uids', []) if u in r}


need = set(r['pmid'] for r in recs if r['pmid']) | set(v['pmid'] for v in citers.values() if v['pmid'])
need = [] if NOFETCH else sorted(p for p in need if p not in pubtypes and p.isdigit())
print('pubmed lookups', len(need), flush=True)
for i in range(0, len(need), 200):
    chunk = need[i:i + 200]
    got = esummary(chunk)
    for p in chunk:
        if p in got:
            pubtypes[p] = got[p]
    if i % 4000 == 0:
        print(f'  pubmed {i}/{len(need)}', flush=True)
        save('pubtypes.json', pubtypes)
save('pubtypes.json', pubtypes)

# ---------- 5. classify and write output ----------


NOTICE = re.compile(r'\s*(retracted|retraction|notice of retraction|expression of concern|correction|erratum|corrigendum|withdrawn|withdrawal)\b', re.I)


def kind(v):
    pt = set(pubtypes.get(v['pmid'], []))
    t = (v['t'] or '').lower()
    if NOTICE.match(t) or v.get('typ') in ('erratum', 'retraction', 'editorial', 'letter') or \
            pt & {'Retraction of Publication', 'Published Erratum', 'Expression of Concern', 'Comment', 'Letter', 'Editorial'}:
        return ''
    if 'Meta-Analysis' in pt or re.search(r'meta-?analy|pooled analysis', t):
        return 'MA'
    if 'Systematic Review' in pt or 'systematic review' in t:
        return 'SR'
    if pt & {'Practice Guideline', 'Guideline', 'Consensus Development Conference'} or \
            re.search(r'guideline|consensus statement|practice bulletin|committee opinion|position statement|recommendations|'
                      r'consult series|practice advisory|clinical practice update|clinical consensus|scientific impact paper', t):
        return 'GL'
    if v.get('typ') == 'review' or 'Review' in pt:
        return 'RV'
    return ''


rid_info = {r['rid']: r for r in recs}
rct = sorted(r['rid'] for r in recs if r['pmid'] and
             'Randomized Controlled Trial' in pubtypes.get(r['pmid'], []))
retracted_dois = {r['doi'] for r in recs if r['doi'] and not r['eoc']}
# retracted meta-analyses and systematic reviews: Retraction Watch article type, PubMed publication type or title
SR_TITLE = re.compile(r'meta-?analy|systematic review', re.I)
sr_rids = sorted(r['rid'] for r in recs if not r['eoc'] and (
    'Meta-Analysis' in r['atype'] or SR_TITLE.search(r['title']) or
    (r['pmid'] and {'Meta-Analysis', 'Systematic Review'} & set(pubtypes.get(r['pmid'], [])))))
print('retracted meta-analyses and systematic reviews', len(sr_rids), flush=True)
items, dropped = [], 0
for w, v in citers.items():
    k = kind(v)
    if not k:
        continue
    good = [x for x in v['refs'] if checks.get(w, {}).get(x) != 'bad']
    dropped += len(v['refs']) - len(good)
    rids = sorted({rid for x in good for rid in w2rid.get(x, [])})
    if not rids:
        continue
    marked_rids = sorted({rid for x in good if marks.get(w, {}).get(x) for rid in w2rid.get(x, [])})
    items.append([w, v['t'], v['doi'], v['pmid'], v['date'], v['j'], k, rids,
                  1 if (v.get('ret') or v['doi'].lower() in retracted_dois) else 0, marked_rids])
items.sort(key=lambda x: x[4], reverse=True)
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump({'built': today.isoformat(), 'mismatched_removed': dropped,
               'fields': ['openalex', 'title', 'doi', 'pmid', 'date', 'journal', 'kind', 'cites', 'itself_retracted',
                          'marked_as_retracted'],
               'rct': rct, 'sr': sr_rids, 'rows': items}, f, ensure_ascii=False, separators=(',', ':'))
eoc_rids = {r['rid'] for r in recs if r['eoc']}
print('citing works citing a retracted paper', sum(1 for it in items if any(x not in eoc_rids for x in it[7])),
      'citing a paper under an expression of concern', sum(1 for it in items if any(x in eoc_rids for x in it[7])), flush=True)
# citation counts per retracted record, for the paper page: {record id: [OpenAlex id, count]}
cb_out = {}
for w, ids in w2rid.items():
    if w in citedby:
        for rid in ids:
            cb_out[rid] = [w, citedby[w]]
with open(os.path.join(os.path.dirname(OUT), 'citedby.json'), 'w', encoding='utf-8') as f:
    json.dump(cb_out, f, separators=(',', ':'))
print('narrative reviews kept', sum(1 for it in items if it[6] == 'RV'), 'citation counts', len(cb_out), flush=True)
print('citing works kept', len(items), 'RCT retractions', len(rct),
      'citations dropped as mismatched', dropped, flush=True)
