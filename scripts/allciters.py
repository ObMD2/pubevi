"""Find every paper that cites a retracted paper (not only reviews and guidelines).

Source: OpenAlex citations (referenced_works). Uses the OpenAlex ids that contamination.py already
mapped (cache/doi_to_oa.json, cache/pmid_to_oa.json), so it must run after contamination.py.

Incremental and budgeted: each night it searches as many retracted papers as the call budget allows,
first the ones never searched, then (once every paper has been searched) one thirtieth of the rest,
so every list is refreshed about once a month. It stops at once when OpenAlex says the daily
allowance is used up, keeps what it found, and continues the next night.

Cache (kept on the deploy branch like the other caches):
  cache/allcit/sNN.json   citing W -> [title, date, journal, type, field, doi, pmid, [retracted W], is_retracted]
  cache/allcit_done.json  retracted W -> date its citing papers were last collected

Output (site/data/citing/):
  meta.json         totals, shard list, facet counts, build progress
  cNN.json          rows, newest first, about 25,000 per file
  retracted_oa.json OpenAlex id -> Retraction Watch record ids (retractions and expressions of concern),
                    for the single-paper reference check on the page

Usage: python scripts/allciters.py rw.csv cache_dir site/data/contam.json out_dir
"""
import csv, json, os, sys, time, re, datetime, threading, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

SRC, CACHE, CONTAM, OUT = sys.argv[1:5]
NOFETCH = '--no-fetch' in sys.argv
OA = 'https://api.openalex.org/works'
UA = {'User-Agent': 'PubEvi (open data)'}
OA_KEY = os.environ.get('OPENALEX_API_KEY', '')
CALLS = int(os.environ.get('ALLCIT_CALLS', '900'))        # OpenAlex list calls per night
MINUTES = float(os.environ.get('ALLCIT_MINUTES', '75'))   # stop after this, so the run always publishes
NSHARD = 64
PER_FILE = int(os.environ.get('ALLCIT_PER_FILE', '25000'))
os.makedirs(os.path.join(CACHE, 'allcit'), exist_ok=True)
os.makedirs(OUT, exist_ok=True)
T0 = time.time()
lock = threading.Lock()
state = {'calls': 0, 'stop': ''}
throttled = [0]   # waits caused by OpenAlex short-term throttling

# Same reason groups as the page (index.html rgroup): S = an older version withdrawn as out of date or replaced
RG_D = re.compile(r'falsification|fabrication|manipulation|paper mill|unreliable|concerns/issues about (data|results|image)|'
                  r'results not reproducible|computer-aided|computer-generated|misconduct|original data and/or images not provided|'
                  r'hoax|contamination|duplication of/in image|^error in (data|analyses|results|methods|image|materials|cell)', re.I)
RG_P = re.compile(r'duplication|plagiarism|salami|taken from dissertation', re.I)
RG_S = re.compile(r'withdrawn as out of date|retract and replace', re.I)


def only_replaced(reason_field):
    rs = [x.strip().lstrip('+').strip() for x in (reason_field or '').split(';') if x.strip().lstrip('+').strip()]
    if any(RG_D.search(r) for r in rs) or any(RG_P.search(r) for r in rs):
        return False
    return any(RG_S.search(r) for r in rs)


RELABEL = re.compile(r'\s*(retracted( article)?\s*[:.\-]|\[retracted\])', re.I)
NOTICE = re.compile(r'\s*(retracted|retraction|notice of retraction|expression of concern|correction|erratum|'
                    r'corrigendum|withdrawn|withdrawal)\b', re.I)


def short(w):
    return w.rsplit('/', 1)[-1] if w else w


def parse_date(s):
    try:
        return datetime.datetime.strptime(s.split(' ')[0], '%m/%d/%Y').strftime('%Y-%m-%d')
    except Exception:
        return ''


def jload(p, default):
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return default


def jsave(p, obj):
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(p + '.tmp', p)


def budget_left():
    if state['stop']:
        return False
    if time.time() - T0 > MINUTES * 60:
        state['stop'] = 'time'
        return False
    if state['calls'] >= CALLS:
        state['stop'] = 'calls'
        return False
    return True


def oa(params):
    """One OpenAlex call. Returns None (and stops the night) when the daily allowance is used up."""
    if OA_KEY:
        params['api_key'] = OA_KEY
    url = OA + '?' + urllib.parse.urlencode(params, safe=':|,!')
    for i in range(12):
        with lock:
            state['calls'] += 1
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and 'cursor' in url:
                return 'unauthorized'
            if e.code == 429:
                body = ''
                try:
                    body = e.read().decode('utf-8', 'replace')[:300]
                except Exception:
                    pass
                # a short throttle ("retry in N s", per-second or per-5-minute limits): wait and retry.
                # Only a used-up daily budget stops the night.
                low = body.lower()
                m = re.search(r'retry in (\d+)\s*s', low)
                wait = int(m.group(1)) if m else int(e.headers.get('Retry-After') or 0)
                if ('retry in' in low or 'second' in low or 'minute' in low or wait) and 'daily budget is exhausted' not in low \
                        and 'insufficient budget' not in low and wait <= 600 \
                        and throttled[0] < 400 and time.time() - T0 < MINUTES * 60:
                    with lock:
                        throttled[0] += 1
                    time.sleep(min(max(wait, 2 ** min(i, 4)), 60))
                    continue
                state['stop'] = 'openalex daily allowance'
                print('OpenAlex 429, stopping for tonight:', body, flush=True)
                return None
            if i >= 4:
                print('FAILED', e, url[:150], flush=True)
                return None
            time.sleep(2 ** i)
        except Exception as e:
            if i >= 4:
                print('FAILED', e, url[:150], flush=True)
                return None
            time.sleep(2 ** i)


# ---------- 1. retracted papers and their OpenAlex ids ----------
recs = []
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        nat = (r['RetractionNature'] or '').strip()
        if nat not in ('Retraction', 'Expression of concern'):
            continue
        d = (r['OriginalPaperDOI'] or '').strip().lower()
        pm = (r['OriginalPaperPubMedID'] or '').strip()
        recs.append({'rid': int(r['Record ID']), 'doi': d if d.startswith('10.') else '',
                     'pmid': pm if pm not in ('', '0') else '', 'rdate': parse_date(r['RetractionDate']),
                     'eoc': nat != 'Retraction' or (r.get('Kind') or 'Retracted') != 'Retracted',   # withdrawn and removed papers are not retractions
                     'S': only_replaced(r.get('Reason'))})
doimap = jload(os.path.join(CACHE, 'doi_to_oa.json'), {})
pmidmap = jload(os.path.join(CACHE, 'pmid_to_oa.json'), {})
w2rid_all, w2rid, w2date = {}, {}, {}
for r in recs:
    w = doimap.get(r['doi']) or pmidmap.get(r['pmid'])
    if not w:
        continue
    w2rid_all.setdefault(w, []).append(r['rid'])
    if not r['eoc']:
        w2rid.setdefault(w, []).append(r['rid'])
        if r['rdate'] and (w not in w2date or r['rdate'] < w2date[w]):
            w2date[w] = r['rdate']
retracted = set(w2rid)
jsave(os.path.join(OUT, 'retracted_oa.json'), {w: sorted(v) for w, v in w2rid_all.items()})
print('retracted papers found in OpenAlex', len(retracted), flush=True)

# ---------- 2. collect citing papers ----------
shards = [jload(os.path.join(CACHE, 'allcit', 's%02d.json' % i), {}) for i in range(NSHARD)]
done = jload(os.path.join(CACHE, 'allcit_done.json'), {})
today = datetime.date.today()


def shard_of(w):
    return int(w[1:]) % NSHARD


allw = sorted(retracted, key=lambda w: int(w[1:]))
never = [w for w in allw if w not in done]
slot = today.toordinal() % 30
# today's thirtieth, plus any list more than 30 days old (a day that was cut short is caught up)
refresh = [w for w in allw if w in done and done[w] != today.isoformat()
           and (int(w[1:]) % 30 == slot or (today - datetime.date.fromisoformat(done[w])).days > 30)]
todo = [] if NOFETCH else never + refresh
batches = [todo[i:i + 100] for i in range(0, len(todo), 100)]
print(f'not yet searched {len(never)}, refresh today {len(refresh)}, batches {len(batches)}, '
      f'call budget {CALLS}, {MINUTES} minutes', flush=True)

SELECT = 'id,doi,title,publication_date,ids,referenced_works,primary_location,type,primary_topic,is_retracted'


MODE = {'cursor': True}   # cursor paging needs an API key; without one, fall back to page numbers


def fetch_page(ws, cursor=None, page=None):
    params = {'filter': 'cites:' + '|'.join(ws) + ',type:!retraction|erratum|paratext', 'select': SELECT, 'per_page': 200}
    if cursor is not None:
        params['cursor'] = cursor
    else:
        params['page'] = page
        params['sort'] = 'publication_date:desc'
    return oa(params)


def keep(res, out):
    for w in res.get('results', []):
        hit = [x for x in (short(r) for r in (w.get('referenced_works') or [])) if x in retracted]
        if not hit:
            continue
        t = (w.get('title') or '').strip()
        src = ((w.get('primary_location') or {}).get('source') or {})
        topic = w.get('primary_topic') or {}
        out[short(w['id'])] = [t[:400], w.get('publication_date') or '', src.get('display_name') or '',
                               w.get('type') or '', ((topic.get('field') or {}).get('display_name') or ''),
                               (w.get('doi') or '').replace('https://doi.org/', ''),
                               ((w.get('ids') or {}).get('pmid') or '').rsplit('/', 1)[-1],
                               hit, 1 if w.get('is_retracted') else 0]


def cite_batch(ws):
    """Collect the citing papers of up to 100 retracted papers. Returns (ws, found, complete)."""
    if not budget_left():
        return ws, None, False
    out = {}
    if MODE['cursor']:
        cursor = '*'
        while cursor:
            if not budget_left():
                return ws, out, False
            res = fetch_page(ws, cursor=cursor)
            if res == 'unauthorized':
                MODE['cursor'] = False
                print('cursor paging refused (no valid API key); using page numbers', flush=True)
                break
            if res is None:
                return ws, out, False
            keep(res, out)
            cursor = res.get('meta', {}).get('next_cursor')
            if not res.get('results'):
                cursor = None
        else:
            return ws, out, True
    page, pages = 1, 1
    while page <= pages:
        if not budget_left():
            return ws, out, False
        res = fetch_page(ws, page=page)
        if res is None or res == 'unauthorized':
            return ws, out, False
        count = res.get('meta', {}).get('count') or 0
        if count > 10000 and len(ws) > 1:        # page numbers stop at 10,000 results: split the batch
            half = len(ws) // 2
            a = cite_batch(ws[:half]); b = cite_batch(ws[half:])
            out.update(a[1] or {}); out.update(b[1] or {})
            return ws, out, a[2] and b[2]
        pages = min(50, (count + 199) // 200)
        keep(res, out)
        page += 1
    return ws, out, True


searched = 0
if batches:
    with ThreadPoolExecutor(4) as ex:
        for n, (ws, out, complete) in enumerate(ex.map(cite_batch, batches)):
            for k, v in (out or {}).items():
                s = shards[shard_of(k)]
                if k in s:
                    v[7] = sorted(set(v[7]) | set(s[k][7]))
                s[k] = v
            if complete:
                searched += len(ws)
                for w in ws:
                    done[w] = today.isoformat()
            if n % 50 == 0:
                print(f'  batch {n}/{len(batches)} calls {state["calls"]} papers searched {searched}', flush=True)
    for i in range(NSHARD):
        jsave(os.path.join(CACHE, 'allcit', 's%02d.json' % i), shards[i])
    jsave(os.path.join(CACHE, 'allcit_done.json'), done)
print(f'searched tonight {searched}, OpenAlex calls {state["calls"]}, throttle waits {throttled[0]}, stopped by: {state["stop"] or "finished"}',
      flush=True)

# ---------- 3. write the site files ----------
contam = jload(CONTAM, {'rows': [], 'rct': []})
review_set = {r[0] for r in contam.get('rows', [])}       # works shown in the reviews and guidelines tab
# retracted record ids that a review's own reference list labels as retracted (read from Crossref for reviews only)
marked = {r[0]: set(r[9]) for r in contam.get('rows', []) if len(r) > 9 and r[9]}
rct_rids = set(contam.get('rct', []))
rid_date = {r['rid']: r['rdate'] for r in recs}
rid_S = {r['rid'] for r in recs if r['S']}
rid_pub = {r['rid']: (r['eoc'], r['doi']) if r['doi'] else r['rid'] for r in recs}
# a citing paper is itself retracted when OpenAlex says so, or when the Retraction Watch database lists it as retracted
# (by OpenAlex id, DOI or PMID); OpenAlex's own flag is missing for many retracted papers
ret_doi = {r['doi'] for r in recs if not r['eoc'] and r['doi']}
ret_pmid = {r['pmid'] for r in recs if not r['eoc'] and r['pmid']}

rows = []
for s in shards:
    for w, v in s.items():
        t, date, j, typ, field, doi, pmid, refs, isret = v
        selfret = bool(isret) or w in retracted or (doi and doi.lower() in ret_doi) or (pmid and pmid in ret_pmid)
        # "RETRACTED: title" is how publishers relabel the retracted article itself: keep it, marked as retracted.
        # Other titles that start like a notice (Retraction:, Erratum, Correction…) are the notices and are left out.
        if RELABEL.match(t):
            selfret = True
        elif NOTICE.match(t) and not selfret:
            continue
        rids = sorted({rid for x in refs if x in w2rid for rid in w2rid[x]})
        if not rids:
            continue
        flags = 0
        mk = marked.get(w, set())
        if date and any(rid_date.get(r) and date > rid_date[r] and r not in mk for r in rids):
            flags |= 1                                  # published after a paper it cites was retracted, without marking it
        if mk:
            flags |= 32                                 # its reference list labels a cited paper as retracted
        if w in review_set:
            flags |= 2                                  # meta-analysis, systematic review, guideline or review
        if rct_rids.intersection(rids):
            flags |= 4                                  # cites a retracted randomized trial
        if selfret:
            flags |= 8                                  # itself retracted
        if all(r in rid_S for r in rids):
            flags |= 16                                 # every retracted paper it cites was only withdrawn as out of date or replaced
        rows.append([int(w[1:]), t, date, j, typ, field, doi, pmid, rids, flags])
rows.sort(key=lambda r: (r[2], r[0]), reverse=True)

fields = sorted({r[5] for r in rows if r[5]})
types = sorted({r[4] for r in rows if r[4]})
fi = {f: i for i, f in enumerate(fields)}
ti = {t: i for i, t in enumerate(types)}
for old in os.listdir(OUT):
    if re.match(r'c\d+\.json$', old):
        os.remove(os.path.join(OUT, old))
files, facet = [], {}
for n, start in enumerate(range(0, len(rows), PER_FILE)):
    part = rows[start:start + PER_FILE]
    jl, jix, packed = [], {}, []
    for r in part:
        if r[3] not in jix:
            jix[r[3]] = len(jl)
            jl.append(r[3])
        packed.append([r[0], r[1], r[2], jix[r[3]], ti.get(r[4], -1), fi.get(r[5], -1), r[6], r[7], r[8], r[9]])
        y = r[2][:4] or '0'
        k = '%s,%d,%d,%d' % (y, fi.get(r[5], -1), ti.get(r[4], -1), r[9])
        facet[k] = facet.get(k, 0) + 1
    name = 'c%d.json' % n
    jsave(os.path.join(OUT, name), {'journals': jl, 'rows': packed})
    files.append({'f': name, 'n': len(part), 'newest': part[0][2], 'oldest': part[-1][2]})

# the same counts split by journal of the citing paper, for the journal filter on /trends/citing-retractions-by-year
# and /trends/citing-after-retraction-by-year: {journal: {"year,field,type,flags": n}}
jfacet = {}
for r in rows:
    if not r[3]:
        continue
    k = '%s,%d,%d,%d' % (r[2][:4] or '0', fi.get(r[5], -1), ti.get(r[4], -1), r[9])
    d = jfacet.setdefault(r[3], {})
    d[k] = d.get(k, 0) + 1
jsave(os.path.join(OUT, 'journal_facet.json'), {'built': today.isoformat(), 'journals': jfacet})

# citing journals ranked, for /trends/citing-retractions-by-journal: papers not themselves retracted, leaving out
# those whose only retracted references were withdrawn as out of date or replaced (as the headline count does)
JTYPES = {'article', 'review', 'letter', 'editorial', 'data-paper'}
NOTJOURNAL = re.compile(r'ebooks?$|repositor|pubmed central|europe pmc|arxiv|biorxiv|medrxiv|research square|ssrn|zenodo|'
                        r'theses|thèses|dissertation|referencia|semantic scholar|figshare|preprints|archives? ouvertes|'
                        r'\bhal\b|\bopus\b|dspace|eprints|scholarworks|digital commons|\bosf\b|^pubmed$', re.I)
jc = {}
for r in rows:
    # journals only: journal papers (not chapters, preprints or theses), and not repository or book-platform names
    if r[9] & (8 | 16) or not r[3] or r[4] not in JTYPES or NOTJOURNAL.search(r[3]):
        continue
    c = jc.setdefault(r[3], [0, 0, 0])
    c[0] += 1
    if r[9] & 2:
        c[1] += 1
    if r[9] & 1:
        c[2] += 1
jsave(os.path.join(OUT, 'journals.json'), {'built': today.isoformat(), 'fields': ['journal', 'papers', 'reviews', 'after retraction'],
                                           'rows': sorted(([j] + c for j, c in jc.items()), key=lambda x: (-x[1], x[0]))})



def total_references(flt='type:article|review'):
    """Sum of referenced_works_count over all journal articles and reviews (references OpenAlex links to a work).
    OpenAlex returns at most 200 groups per query, so the counts are read in ranges narrow enough to be complete."""
    total, papers, lo, width = 0, 0, 0, 200
    for _ in range(400):
        rest = oa({'filter': f'{flt},referenced_works_count:>{lo - 1}' if lo else flt, 'per_page': 1, 'select': 'id'})
        if rest is None:
            return None, None
        if rest['meta']['count'] == 0:
            return total, papers
        hi = lo + width - 1
        d = oa({'filter': f'{flt},referenced_works_count:{lo}-{hi}', 'group_by': 'referenced_works_count', 'per_page': 200})
        if d is None:
            return None, None
        g = d.get('group_by', [])
        if len(g) >= 200 and width > 1:
            width //= 2
            continue
        total += sum(int(x['key']) * x['count'] for x in g if str(x['key']).isdigit())
        papers += sum(x['count'] for x in g)
        lo, width = hi + 1, width * 2
    return None, None


state['stop'] = ''   # these few calls are not part of the citation budget
tp = None if NOFETCH else oa({'filter': 'type:article|review', 'per_page': 1, 'select': 'id'})
refs_total, refs_papers = (None, None) if NOFETCH else total_references()
Y0 = 1980   # first year on the Trends pages


def pubs_by_year():
    """Journal articles and reviews in every field, per publication year (one OpenAlex call)."""
    d = oa({'filter': f'type:article|review,publication_year:{Y0}-{today.year}', 'group_by': 'publication_year', 'per_page': 200})
    if not d:
        return None
    return {str(x['key']): x['count'] for x in d.get('group_by', []) if str(x['key']).isdigit()}


def refs_by_year():
    """References (linked by OpenAlex) in the journal articles and reviews of each publication year.
    About 15-30 calls a year, so it is budgeted: years never counted first (newest first), then the current year
    once a week and every other year once a month. Starts from scripts/refs_by_year_seed.json when there is no cache."""
    path = os.path.join(CACHE, 'refs_by_year.json')
    seed = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'refs_by_year_seed.json')
    have = jload(path, {}) or jload(seed, {})
    budget = int(os.environ.get('REFYEAR_CALLS', '250'))
    if not NOFETCH:
        def age(y):
            d = have.get(y, {}).get('date')
            return (today - datetime.date.fromisoformat(d)).days if d else 10 ** 6
        due = [str(y) for y in range(today.year, Y0 - 1, -1)
               if age(str(y)) >= (7 if y >= today.year - 1 else 30)]
        due.sort(key=lambda y: (y in have, have.get(y, {}).get('date', ''), -int(y)))
        c0 = state['calls']
        for y in due:
            if state['calls'] - c0 >= budget or state['stop']:
                break
            t, n = total_references(f'type:article|review,publication_year:{y}')
            if t is None:
                break
            have[y] = {'refs': t, 'papers': n, 'date': today.isoformat()}
        jsave(path, have)
    return {y: [v['refs'], v['papers']] for y, v in sorted(have.items()) if int(y) >= Y0}


old_meta = jload(os.path.join(OUT, 'meta.json'), {})
refs_total = refs_total or old_meta.get('total_references')
total_pubs = (tp or {}).get('meta', {}).get('count') or old_meta.get('total_publications')
pby = (None if NOFETCH else pubs_by_year()) or old_meta.get('pubs_by_year')
rby = refs_by_year() or old_meta.get('refs_by_year')
meta = {'built': today.isoformat(), 'total': len(rows),
        'total_publications': total_pubs,  # journal articles and reviews in every field (OpenAlex)
        'total_references': refs_total,  # their references that OpenAlex links to a work
        'pubs_by_year': pby,  # year -> journal articles and reviews (OpenAlex), for /trends
        'refs_by_year': rby,  # year -> [references, publications], for /trends
        'fields': ['openalex', 'title', 'date', 'journal', 'type', 'field', 'doi', 'pmid', 'cites', 'flags'],
        'flag_bits': {'after': 1, 'review': 2, 'rct': 4, 'itself_retracted': 8, 'only_out_of_date_or_replaced': 16,
                      'marks_retraction': 32},
        'subject_fields': fields, 'types': types, 'files': files,
        'facet': facet,  # "year,field,type,flags" -> count
        'progress': {'searched': sum(1 for w in allw if w in done), 'of': len(allw)},
        # records that share a DOI are one publication
        'retracted_cited': len({rid_pub[rid] for r in rows for rid in r[8]})}
jsave(os.path.join(OUT, 'meta.json'), meta)
# retracted record id -> number of papers citing it, for the "Cited by any publication" check on the search tab
cited = {}
for r in rows:
    for rid in r[8]:
        cited[rid] = cited.get(rid, 0) + 1
jsave(os.path.join(OUT, 'cited.json'), {'complete': meta['progress']['searched'] >= meta['progress']['of'], 'counts': cited})
print('all citing papers', len(rows), 'files', len(files), 'facet keys', len(facet),
      'progress', meta['progress'], flush=True)
