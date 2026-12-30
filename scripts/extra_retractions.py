"""Add retracted, withdrawn and removed papers that the Retraction Watch database does not list.

Retraction Watch is PubEvi's main source, but publishers and PubMed mark thousands of papers as retracted that it
has not recorded. This script collects three other open sources and merges them with the Retraction Watch CSV:

  - PubMed: every record with the publication type "Retracted Publication"
  - Crossref: retraction, withdrawal and removal notices that publishers registered themselves (update types)
  - OpenAlex: looked up for those papers only, for metadata (title, journal, authors, subject, countries)

A paper is added when PubMed or a publisher's Crossref notice says it was retracted, withdrawn or removed, and no
Retraction Watch retraction has its DOI or PMID. Added records carry no reason (Retraction Watch is the only source
of reasons) and say which sources reported them.

Every paper also gets a kind: Retracted, Withdrawn or Removed, from the Crossref notice types (for Retraction Watch
records too). All three count as retractions everywhere on the site; the kind is shown as a label and a filter.

Expressions of concern: papers that PubMed links to an expression of concern ("Expression of concern in:"), or that a
publisher's Crossref notice names, and that have no expression of concern in Retraction Watch, are added too, as notices of their own (RetractionNature "Expression of
concern", no Kind). They are never counted as retractions. They are collected on their own weekly schedule
(cache/extra_eoc.json), so a problem there cannot hold up the retractions.

Overlap: a paper reported by several sources is one row. Source says where the row came from; for a Retraction Watch
row, Also names the other sources (PubMed, publisher's Crossref notice) that report the same notice. A paper that
Retraction Watch lists twice under the same notice type is merged into one row, dated by its first notice.

Output: the Retraction Watch CSV with three more columns, Kind, Source and Also, plus one row per added paper, so every
other script reads one file. Added rows get stable record ids from 9,000,001 up (cache/extra_ids.json).
OpenAlex ids found here are added to the id caches the other scripts use (doi_to_oa.json, pmid_to_oa.json).

The three sources are collected again once a week (EXTRA_DAYS); in between, last week's list is reused and checked
against tonight's Retraction Watch file. If anything fails, the Retraction Watch file is written out unchanged
apart from the two new columns.

Usage: python scripts/extra_retractions.py rw.csv cache_dir out.csv
"""
import csv, json, os, re, sys, time, datetime, urllib.parse, urllib.request, urllib.error
from collections import Counter, defaultdict

SRC, CACHE, OUT = sys.argv[1:4]
OA_KEY = os.environ.get('OPENALEX_API_KEY', '')
NCBI_KEY = os.environ.get('NCBI_API_KEY', '')
MAILTO = os.environ.get('CROSSREF_MAILTO', '') or 'PublishedEvidence@gmail.com'
DAYS = int(os.environ.get('EXTRA_DAYS', '7'))
FORCE = os.environ.get('EXTRA_FORCE') == '1'
UA = {'User-Agent': f'PubEvi (https://pubevi.com; mailto:{MAILTO})'}
today = datetime.date.today()
os.makedirs(CACHE, exist_ok=True)
FIRST_ID = 9000001


def jload(p, d):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return d


def jsave(p, o):
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(o, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, p)


def get(url, tries=8):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code == 429 and 'openalex' in url:
                try:
                    body = e.read().decode('utf-8', 'replace').lower()
                except Exception:
                    body = ''
                if ('daily' in body and 'exhausted' in body) or 'insufficient budget' in body:
                    raise RuntimeError('OpenAlex daily allowance used up')
            wait = 0
            try:
                wait = int(e.headers.get('Retry-After') or 0)
            except Exception:
                pass
            time.sleep(min(max(wait, 2 ** i, 3 if e.code == 429 else 1), 60))
        except Exception:
            time.sleep(min(2 ** i, 60))
    raise RuntimeError('failed: ' + url[:160])


def ndoi(s):
    s = (s or '').strip().lower().replace('https://doi.org/', '').replace('http://dx.doi.org/', '')
    return s if s.startswith('10.') else ''


def npmid(s):
    s = re.sub(r'\D', '', str(s or ''))
    return '' if s in ('', '0') else s.lstrip('0')


# ---------- the Retraction Watch file ----------
with open(SRC, encoding='utf-8', errors='replace', newline='') as f:
    rd = csv.DictReader(f)
    header = list(rd.fieldnames)
    rw = list(rd)
fields = [h for h in header if h] + ['Kind', 'Source', 'Also']
rw_doi, rw_pmid, rw_notice, rw_title = set(), set(), set(), set()
tnorm = lambda t: re.sub(r'[^a-z0-9]', '', (t or '').lower())[:80]
for r in rw:
    if (r.get('RetractionNature') or '').strip() == 'Retraction':
        if len(tnorm(r['Title'])) > 30:
            rw_title.add(tnorm(r['Title']))
        if ndoi(r['OriginalPaperDOI']):
            rw_doi.add(ndoi(r['OriginalPaperDOI']))
        if npmid(r['OriginalPaperPubMedID']):
            rw_pmid.add(npmid(r['OriginalPaperPubMedID']))
    for k in ('RetractionDOI',):
        if ndoi(r.get(k)):
            rw_notice.add(ndoi(r[k]))
    if npmid(r.get('RetractionPubMedID')):
        rw_notice.add('pmid:' + npmid(r['RetractionPubMedID']))
rwe_doi, rwe_pmid, rwe_title = set(), set(), set()   # papers whose expression of concern Retraction Watch lists
for r in rw:
    if (r.get('RetractionNature') or '').strip() == 'Expression of concern':
        rwe_doi.add(ndoi(r['OriginalPaperDOI']))
        rwe_pmid.add(npmid(r['OriginalPaperPubMedID']))
        if len(tnorm(r['Title'])) > 30:
            rwe_title.add(tnorm(r['Title']))
rwe_doi.discard('')
rwe_pmid.discard('')
print('Retraction Watch rows', len(rw), 'retraction DOIs', len(rw_doi), 'PMIDs', len(rw_pmid), flush=True)

NOTICE = re.compile(r'^\s*(retraction( note| notice)?\s*(to|of|for)?\s*[:\-]|notice of retraction|retraction notice|'
                    r'retracted article\s*:\s*retraction|withdrawal notice|notice of withdrawal|expression of concern|'
                    r'erratum|corrigendum|correction)\b', re.I)
MARK = re.compile(r'^\s*\[?(retracted|withdrawn)( article)?\]?\s*[:.\-]?\s*', re.I)
KIND_ORDER = {'Retracted': 0, 'Withdrawn': 1, 'Removed': 2}
CR_KIND = {'retraction': 'Retracted', 'withdrawal': 'Withdrawn', 'removal': 'Removed'}


def cr_date(u):
    try:
        p = (u.get('updated') or {}).get('date-parts', [[]])[0]
        if p and p[0]:
            return datetime.date(p[0], p[1] if len(p) > 1 else 1, p[2] if len(p) > 2 else 1).isoformat()
    except Exception:
        pass
    return ''


def esummary(ids):
    out = {}
    for i in range(0, len(ids), 200):
        q = {'db': 'pubmed', 'id': ','.join(ids[i:i + 200]), 'retmode': 'json'}
        if NCBI_KEY:
            q['api_key'] = NCBI_KEY
        res = get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?' + urllib.parse.urlencode(q)).get('result', {})
        for p in ids[i:i + 200]:
            if res.get(p):
                out[p] = res[p]
        time.sleep(0.12 if NCBI_KEY else 0.35)
    return out


def collect():
    """Crossref notices registered by publishers, and PubMed's "Retracted Publication" list."""
    kind_by_doi, cr = {}, {}
    for t, kind in CR_KIND.items():
        cursor, n = '*', 0
        while True:
            q = urllib.parse.urlencode({'filter': f'update-type:{t}', 'select': 'DOI,update-to', 'rows': 1000,
                                        'cursor': cursor, 'mailto': MAILTO})
            d = get('https://api.crossref.org/works?' + q)['message']
            items = d.get('items', [])
            for it in items:
                for u in it.get('update-to') or []:
                    if u.get('type') != t:
                        continue
                    od = ndoi(u.get('DOI'))
                    if not od or od == ndoi(it.get('DOI')):
                        continue
                    if KIND_ORDER[kind] > KIND_ORDER.get(kind_by_doi.get(od), -1):
                        kind_by_doi[od] = kind
                    if u.get('source') == 'publisher':
                        c = cr.setdefault(od, {'kind': kind, 'date': '', 'notice': ndoi(it.get('DOI'))})
                        if KIND_ORDER[kind] > KIND_ORDER[c['kind']]:
                            c['kind'] = kind
                        dt = cr_date(u)
                        if dt and (not c['date'] or dt < c['date']):
                            c['date'] = dt
            n += len(items)
            time.sleep(0.4)   # Crossref allows a few requests a second
            cursor = d.get('next-cursor')
            if not items or not cursor:
                break
        print('Crossref', t, 'notices read', n, flush=True)
    print('Crossref: papers with a publisher notice', len(cr), flush=True)

    pm = set()
    spans = [(1900, 2004), (2005, 2009), (2010, 2012), (2013, 2015), (2016, 2017), (2018, 2019), (2020, 2020),
             (2021, 2021), (2022, 2022), (2023, 2023), (2024, 2024), (2025, today.year + 1)]
    for a, b in spans:
        q = {'db': 'pubmed', 'term': f'retracted publication[pt] AND {a}:{b}[dp]', 'retmax': 9999, 'retmode': 'json'}
        if NCBI_KEY:
            q['api_key'] = NCBI_KEY
        r = get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?' + urllib.parse.urlencode(q))['esearchresult']
        if int(r['count']) > 9999:
            raise RuntimeError(f'PubMed span {a}-{b} has more than 9,999 records; split it')
        pm.update(npmid(x) for x in r['idlist'])
        time.sleep(0.4)
    print('PubMed retracted publications', len(pm), flush=True)
    return cr, pm, kind_by_doi


def crossref_eoc():
    """Paper DOI -> earliest expression of concern a publisher registered with Crossref (date, notice DOI)."""
    out, seen = {}, 0
    for t in ('expression_of_concern', 'expression-of-concern'):
        cursor = '*'
        while True:
            q = urllib.parse.urlencode({'filter': f'update-type:{t}', 'select': 'DOI,update-to', 'rows': 1000,
                                        'cursor': cursor, 'mailto': MAILTO})
            m = get('https://api.crossref.org/works?' + q)['message']
            for it in m.get('items', []):
                seen += 1
                for u in it.get('update-to') or []:
                    d, nd = ndoi(u.get('DOI')), ndoi(it.get('DOI'))
                    if u.get('type') != t or u.get('source') != 'publisher' or not d or d == nd or d.startswith('10.5555/'):
                        continue
                    dt = cr_date(u)
                    if d not in out or (dt or '9999') < (out[d][0] or '9999'):
                        out[d] = (dt, nd)
            cursor = m.get('next-cursor')
            if not m.get('items') or not cursor:
                break
            time.sleep(0.4)
    print('Crossref expression of concern notices', seen, 'papers', len(out), flush=True)
    if len(out) < 3000:
        raise RuntimeError('Crossref returned too few expressions of concern')
    return out


def build_eoc():
    """Papers with an expression of concern in PubMed or in a publisher's Crossref notice, with its date and DOI."""
    cr = crossref_eoc()
    pm = set()
    for a, b in [(1900, 2009), (2010, 2014), (2015, 2018), (2019, 2021), (2022, 2023), (2024, today.year + 1)]:
        q = {'db': 'pubmed', 'term': f'hasexpressionofconcernin AND {a}:{b}[dp]', 'retmax': 9999, 'retmode': 'json'}
        if NCBI_KEY:
            q['api_key'] = NCBI_KEY
        r = get('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?' + urllib.parse.urlencode(q))['esearchresult']
        if int(r['count']) > 9999:
            raise RuntimeError(f'PubMed span {a}-{b} has more than 9,999 records; split it')
        pm.update(npmid(x) for x in r['idlist'])
        time.sleep(0.4)
    print('PubMed papers with an expression of concern', len(pm), flush=True)
    if len(pm) < 3000:
        raise RuntimeError('PubMed returned too few papers with an expression of concern')
    meta = esummary(sorted(p for p in pm if p not in rwe_pmid))
    notices = {}
    for p, x in meta.items():
        notices[p] = [npmid(ref.get('pmid')) for ref in x.get('references') or []
                      if (ref.get('reftype') or '').lower().startswith('expression of concern in') and npmid(ref.get('pmid'))]
    nmeta = esummary(sorted({n for v in notices.values() for n in v}))
    adoi = lambda x: ndoi(next((a['value'] for a in x.get('articleids', []) if a.get('idtype') == 'doi'), ''))
    cand = []
    for p, x in meta.items():
        d = adoi(x)
        if d and d in rwe_doi:
            continue
        ns = []   # the earliest notice, when a paper has more than one
        for n in notices[p]:
            y = nmeta.get(n) or {}
            dt = (y.get('sortpubdate') or '')[:10].replace('/', '-')
            ns.append((dt if re.match(r'\d{4}-\d\d-\d\d$', dt) else '9999', n, adoi(y)))
        dt, n, nd = min(ns) if ns else ('9999', '', '')
        cand.append((p, d, x, '' if dt == '9999' else dt, n, nd))
    oa_d = oa_lookup('doi', [c[1] for c in cand if c[1]])
    oa_p = oa_lookup('pmid', [c[0] for c in cand if not c[1] or c[1] not in oa_d])
    print('expressions of concern found in OpenAlex', len(oa_d) + len(oa_p), 'of', len(cand), flush=True)
    rows = []
    for p, d, x, dt, n, nd in cand:
        s = oa_d.get(d) or oa_p.get(p) or {}
        title = x.get('title') or s.get('title') or ''
        if not title:
            continue
        rows.append({'doi': d, 'pmid': p, 'src': ['PubMed'] + (['Crossref (publisher notice)'] if d in cr else []), 'kind': '', 'date': dt, 'notice': nd, 'npmid': n,
                     'title': MARK.sub('', title).strip(), 'oa': s,
                     'pm': {'journal': x.get('fulljournalname') or x.get('source') or '',
                            'date': (x.get('sortpubdate') or '')[:10].replace('/', '-'),
                            'authors': [a.get('name') for a in x.get('authors') or [] if a.get('name')],
                            'types': x.get('pubtype') or []}})
    # publishers' Crossref notices for papers PubMed does not link to an expression of concern
    mine = {r['doi'] for r in rows}
    left = sorted(d for d in cr if d not in rwe_doi and d not in mine)
    oa_c = oa_lookup('doi', left)
    notitle = 0
    for d in left:
        w = oa_c.get(d) or {}
        if w.get('pmid') and (w['pmid'] in pm or w['pmid'] in rwe_pmid):
            continue
        x = {}
        if not w.get('title'):
            x = (get('https://api.crossref.org/works/' + urllib.parse.quote(d, safe='/')) or {}).get('message') or {}
            time.sleep(0.2)
        title = w.get('title') or re.sub(r'<[^>]+>', '', (x.get('title') or [''])[0])
        if not title or NOTICE.match(title) or w.get('type') in ('retraction', 'erratum', 'paratext'):
            notitle += 1
            continue
        rows.append({'doi': d, 'pmid': w.get('pmid', ''), 'src': ['Crossref (publisher notice)'], 'kind': '', 'date': cr[d][0],
                     'notice': cr[d][1], 'npmid': '', 'title': MARK.sub('', title).strip(), 'oa': w,
                     'pm': {'journal': (x.get('container-title') or [''])[0],
                            'authors': [' '.join(v for v in (z.get('given'), z.get('family')) if v) for z in x.get('author') or []]}
                     if x else {}})
    seen_in = {'pm': sorted(pm), 'cr': sorted(cr), 'pm_doi': sorted({adoi(x) for x in meta.values()} - {''})}
    print('Crossref-only papers', len(left), 'left out (no title, or the record is itself a notice)', notitle, flush=True)
    return rows, seen_in


def oa_slim(w):
    loc = w.get('primary_location') or {}
    src = loc.get('source') or {}
    au, inst, cc = [], [], []
    for a in w.get('authorships') or []:
        nm = (a.get('author') or {}).get('display_name') or a.get('raw_author_name') or ''
        if nm:
            au.append(nm)
        for i in a.get('institutions') or []:
            if i.get('display_name') and i['display_name'] not in inst:
                inst.append(i['display_name'])
        for c in (a.get('countries') or []):
            if c not in cc:
                cc.append(c)
    t = w.get('primary_topic') or {}
    return {'w': w['id'].rsplit('/', 1)[-1], 'doi': ndoi(w.get('doi')),
            'pmid': npmid(((w.get('ids') or {}).get('pmid') or '').rsplit('/', 1)[-1]),
            'title': w.get('title') or '', 'date': w.get('publication_date') or '', 'type': w.get('type') or '',
            'journal': src.get('display_name') or '', 'publisher': src.get('host_organization_name') or '',
            'authors': au, 'inst': inst[:40], 'cc': cc,
            'subfield': (t.get('subfield') or {}).get('display_name') or '',
            'field': (t.get('field') or {}).get('display_name') or ''}


def oa_lookup(kind, keys):
    """OpenAlex works by DOI or PMID, 50 per call."""
    found = {}
    sel = 'id,doi,ids,title,publication_date,type,primary_location,authorships,primary_topic'
    keys = [k for k in keys if k and not re.search(r'[,|"\s]', k)]
    for i in range(0, len(keys), 50):
        q = {'filter': ('doi:' if kind == 'doi' else 'pmid:') + '|'.join(keys[i:i + 50]), 'per_page': 50, 'select': sel}
        if OA_KEY:
            q['api_key'] = OA_KEY
        try:
            d = get('https://api.openalex.org/works?' + urllib.parse.urlencode(q, safe=':|,/'))
        except RuntimeError as e:
            print('OpenAlex lookup stopped:', e, flush=True)
            break
        for w in (d or {}).get('results', []):
            s = oa_slim(w)
            k = s['doi'] if kind == 'doi' else s['pmid']
            if k:
                found[k] = s
        time.sleep(0.12)
    return found


def build():
    cr, pm, kind_by_doi = collect()
    # PubMed papers whose PMID Retraction Watch does not have: PubMed gives their DOI, title, journal, authors and notice
    pm_new = sorted(p for p in pm if p not in rw_pmid)
    pmeta = esummary(pm_new)
    notice_of = {}
    for p, x in pmeta.items():
        for ref in x.get('references') or []:
            if (ref.get('reftype') or '').lower().startswith('retraction in') and ref.get('pmid'):
                notice_of[p] = npmid(ref['pmid'])
                break
    ndate = {p: (x.get('sortpubdate') or '')[:10].replace('/', '-') for p, x in esummary(sorted(set(notice_of.values()))).items()}

    cand = {}
    def add(doi, pmid, src, kind='Retracted', date='', notice=''):
        k = ('doi:' + doi) if doi else ('pmid:' + pmid)
        c = cand.setdefault(k, {'doi': doi, 'pmid': pmid, 'src': set(), 'kind': kind, 'date': date, 'notice': notice})
        c['src'].add(src)
        if pmid and not c['pmid']:
            c['pmid'] = pmid
        if KIND_ORDER[kind] > KIND_ORDER[c['kind']]:
            c['kind'] = kind
        if date and (not c['date'] or date < c['date']):
            c['date'] = date
        if notice and not c['notice']:
            c['notice'] = notice
    for d, c in cr.items():
        if d not in rw_doi:
            add(d, '', 'Crossref (publisher notice)', c['kind'], c['date'], c['notice'])
    for p in pm_new:
        x = pmeta.get(p) or {}
        d = ndoi(next((a['value'] for a in x.get('articleids', []) if a.get('idtype') == 'doi'), ''))
        if d in rw_doi:
            continue
        dt = ndate.get(notice_of.get(p, ''), '')
        add(d, p, 'PubMed', 'Retracted', dt if re.match(r'\d{4}-\d\d-\d\d$', dt) else '')

    oa_d = oa_lookup('doi', [c['doi'] for c in cand.values() if c['doi']])
    oa_p = oa_lookup('pmid', [c['pmid'] for c in cand.values() if c['pmid'] and not c['doi']])
    print('OpenAlex found', len(oa_d) + len(oa_p), 'of', len(cand), flush=True)

    rows = []
    for c in cand.values():
        s = oa_d.get(c['doi']) or oa_p.get(c['pmid']) or {}
        if not c['pmid'] and s.get('pmid'):
            c['pmid'] = s['pmid']
        if c['pmid'] and c['pmid'] in rw_pmid:
            continue
        x = pmeta.get(c['pmid']) or {}
        title = s.get('title') or x.get('title') or ''
        if not title or NOTICE.match(title) or s.get('type') in ('retraction', 'erratum', 'paratext'):
            continue
        rows.append({'doi': c['doi'], 'pmid': c['pmid'], 'src': sorted(c['src']), 'kind': c['kind'], 'date': c['date'],
                     'notice': c['notice'], 'title': MARK.sub('', title).strip(), 'oa': s,
                     'pm': {'journal': x.get('fulljournalname') or x.get('source') or '',
                            'date': (x.get('sortpubdate') or '')[:10].replace('/', '-'),
                            'authors': [a.get('name') for a in x.get('authors') or [] if a.get('name')],
                            'types': x.get('pubtype') or []} if x else {}})
    print('candidate papers from the other sources', len(rows), flush=True)
    seen_in = {'pm': sorted(pm), 'cr': sorted(cr), 'pm_doi': sorted({ndoi(a['value']) for x in pmeta.values()
               for a in x.get('articleids', []) if a.get('idtype') == 'doi'} - {''})}
    return rows, kind_by_doi, seen_in


# ---------- weekly collection, reused in between ----------
store_p = os.path.join(CACHE, 'extra_sources.json')
store = jload(store_p, {})
fresh = store.get('built') and store.get('v') == 2 and (today - datetime.date.fromisoformat(store['built'])).days < DAYS
ok = True
if FORCE or not fresh:
    try:
        rows, kind_by_doi, seen_in = build()
        store = {'built': today.isoformat(), 'v': 2, 'rows': rows, 'kind_by_doi': kind_by_doi, 'seen_in': seen_in}
        jsave(store_p, store)
    except Exception as e:
        print('Could not collect the other sources:', e, '- using last week\'s list if there is one', flush=True)
        ok = bool(store.get('rows'))
rows = store.get('rows', [])
kind_by_doi = store.get('kind_by_doi', {})

# expressions of concern: their own file and schedule
eoc_p = os.path.join(CACHE, 'extra_eoc.json')
eoc_store = jload(eoc_p, {})
eoc_ok = True
if FORCE or not eoc_store.get('built') or eoc_store.get('v') != 3 or (today - datetime.date.fromisoformat(eoc_store['built'])).days >= DAYS:
    try:
        eoc_rows, eoc_seen = build_eoc()
        eoc_store = {'built': today.isoformat(), 'v': 3, 'rows': eoc_rows, 'seen_in': eoc_seen}
        jsave(eoc_p, eoc_store)
    except Exception as e:
        print('Could not collect expressions of concern:', e, '- using last week\'s list if there is one', flush=True)
        eoc_ok = False
code2name = jload(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'country_names.json'), {})

# ---------- map OpenAlex subjects to Retraction Watch subjects ----------
SUBFIELD = {
    'Obstetrics and Gynecology': '(HSC) Medicine - Obstetrics/Gynecology', 'Reproductive Medicine': '(HSC) Medicine - Obstetrics/Gynecology',
    'Oncology': '(HSC) Medicine - Oncology', 'Cancer Research': '(BLS) Biology - Cancer',
    'Cardiology and Cardiovascular Medicine': '(HSC) Medicine - Cardiology', 'Surgery': '(HSC) Medicine - Surgery',
    'Pediatrics, Perinatology and Child Health': '(HSC) Medicine - Pediatrics', 'Psychiatry and Mental health': '(HSC) Medicine - Psychiatry',
    'Neurology': '(HSC) Medicine - Neurology', 'Infectious Diseases': '(HSC) Medicine - Infectious Disease',
    'Endocrinology, Diabetes and Metabolism': '(HSC) Medicine - Endocrinology', 'Gastroenterology': '(HSC) Medicine - Gastroenterology',
    'Hepatology': '(HSC) Medicine - Gastroenterology', 'Immunology and Allergy': '(HSC) Medicine - Immunology',
    'Immunology': '(HSC) Medicine - Immunology', 'Pulmonary and Respiratory Medicine': '(HSC) Medicine - Pulmonology',
    'Urology': '(HSC) Medicine - Urology/Nephrology', 'Nephrology': '(HSC) Medicine - Urology/Nephrology',
    'Ophthalmology': '(HSC) Medicine - Ophthalmology', 'Otorhinolaryngology': '(HSC) Medicine - Otorhinolaryngology',
    'Orthopedics and Sports Medicine': '(HSC) Medicine - Orthopedics', 'Dermatology': '(HSC) Medicine - Dermatology',
    'Radiology, Nuclear Medicine and Imaging': '(HSC) Radiology/Imaging', 'Anesthesiology and Pain Medicine': '(HSC) Medicine - Anesthesia/Anaesthesia',
    'Pathology and Forensic Medicine': '(HSC) Medicine - Pathology', 'Pharmacology': '(HSC) Medicine - Pharmacology',
    'Pharmacology (medical)': '(HSC) Medicine - Pharmacology', 'Epidemiology': '(HSC) Biostatistics/Epidemiology',
    'Public Health, Environmental and Occupational Health': '(HSC) Public Health and Safety', 'Geriatrics and Gerontology': '(HSC) Medicine - Geriatric',
    'Rehabilitation': '(HSC) Medicine - Rehabilitation/Therapy', 'Transplantation': '(HSC) Medicine - Transplantation',
    'Internal Medicine': '(HSC) Medicine - Internal', 'Complementary and alternative medicine': '(HSC) Medicine - Alternative',
    'Hematology': '(HSC) Medicine - Internal', 'Rheumatology': '(HSC) Medicine - Internal', 'Critical Care and Intensive Care Medicine': '(HSC) Medicine - Internal',
    'Emergency Medicine': '(HSC) Medicine - General', 'Nutrition and Dietetics': '(HSC) Nutrition', 'Genetics': '(BLS) Genetics',
    'Molecular Biology': '(BLS) Biology - Molecular', 'Cell Biology': '(BLS) Biology - Cellular', 'Biochemistry': '(BLS) Biochemistry',
    'Microbiology': '(BLS) Microbiology', 'Plant Science': '(BLS) Plant Biology/Botany', 'Toxicology': '(BLS) Toxicology',
    'Food Science': '(ENV) Food Science', 'Ecology': '(ENV) Ecology', 'Physiology': '(BLS) Anatomy/Physiology',
}
FIELD = {
    'Medicine': '(HSC) Medicine - General', 'Nursing': '(HSC) Medicine - Nursing', 'Dentistry': '(HSC) Medicine - Dentistry',
    'Veterinary': '(HSC) Veterinary Science', 'Health Professions': '(HSC) Medicine - General',
    'Biochemistry, Genetics and Molecular Biology': '(BLS) Biochemistry', 'Neuroscience': '(BLS) Neuroscience',
    'Immunology and Microbiology': '(BLS) Microbiology', 'Agricultural and Biological Sciences': '(BLS) Biology - General',
    'Pharmacology, Toxicology and Pharmaceutics': '(HSC) Medicine - Pharmacology', 'Chemistry': '(PHY) Chemistry',
    'Physics and Astronomy': '(PHY) Physics', 'Materials Science': '(PHY) Materials Science', 'Engineering': '(PHY) Engineering - General',
    'Chemical Engineering': '(PHY) Engineering - Chemical', 'Computer Science': '(B/T) Computer Science', 'Mathematics': '(PHY) Mathematics',
    'Energy': '(PHY) Energy', 'Earth and Planetary Sciences': '(PHY) Geology', 'Environmental Science': '(ENV) Environmental Sciences',
    'Social Sciences': '(SOC) Sociology', 'Psychology': '(SOC) Psychology', 'Economics, Econometrics and Finance': '(B/T) Business - Economics',
    'Business, Management and Accounting': '(B/T) Business - Management', 'Decision Sciences': '(B/T) Business - General',
    'Arts and Humanities': '(HUM) Arts - General',
}
OATYPE = {'conference-paper': 'Conference Abstract/Paper', 'conference-abstract': 'Conference Abstract/Paper',
          'reference-entry': 'Book Chapter/Reference Work', 'article': 'Research Article', 'review': 'Review Article', 'letter': 'Letter', 'editorial': 'Commentary/Editorial',
          'book-chapter': 'Book Chapter/Reference Work', 'book': 'Book Chapter/Reference Work', 'preprint': 'Preprint',
          'dissertation': 'Dissertation/Thesis', 'report': 'Technical Report/White Paper'}
PMTYPE = {'Review': 'Review Article', 'Systematic Review': 'Review Article', 'Meta-Analysis': 'Meta-Analysis',
          'Randomized Controlled Trial': 'Clinical Study', 'Clinical Trial': 'Clinical Study', 'Case Reports': 'Case Report',
          'Letter': 'Letter', 'Editorial': 'Commentary/Editorial', 'Comment': 'Commentary/Editorial',
          'Practice Guideline': 'Guideline', 'Guideline': 'Guideline'}


def mdy(iso):
    try:
        d = datetime.date.fromisoformat(iso[:10])
        return f'{d.month}/{d.day}/{d.year} 0:00'
    except Exception:
        return ''


# ---------- write the merged file ----------
ids = jload(os.path.join(CACHE, 'extra_ids.json'), {})
nxt = max([FIRST_ID - 1] + list(ids.values())) + 1
doimap = jload(os.path.join(CACHE, 'doi_to_oa.json'), {})
pmidmap = jload(os.path.join(CACHE, 'pmid_to_oa.json'), {})
added, kinds, srcs = [], Counter(), Counter()
skipped = Counter()
by_title = {'Retraction': defaultdict(set), 'Expression of concern': defaultdict(set)}   # same paper, other DOI


def add_row(r, key, nature, notes):
    """One added paper in the Retraction Watch layout, with a stable record id."""
    global nxt
    if key not in ids:
        ids[key] = nxt
        nxt += 1
    s, p = r['oa'], r['pm']
    subj = SUBFIELD.get(s.get('subfield', '')) or FIELD.get(s.get('field', '')) or ''
    types = [OATYPE[s['type']]] if s.get('type') in OATYPE else []
    types += [PMTYPE[t] for t in p.get('types', []) if t in PMTYPE and PMTYPE[t] not in types]
    if not types:
        types = ['Other']
    cc = [code2name.get(c, '') for c in s.get('cc', [])]
    urls = []
    if r['notice']:
        urls.append('https://doi.org/' + r['notice'])
    if r['pmid']:
        urls.append('https://pubmed.ncbi.nlm.nih.gov/' + r['pmid'] + '/')
    row = {h: '' for h in fields}
    row.update({
        'Record ID': str(ids[key]), 'Title': r['title'], 'Subject': (subj + ';') if subj else '',
        'Institution': '; '.join(s.get('inst', [])), 'Journal': s.get('journal') or p.get('journal', ''),
        'Publisher': s.get('publisher', ''), 'Country': ';'.join(c for c in cc if c) or 'Unknown',
        'Author': ';'.join(s.get('authors') or p.get('authors', [])), 'URLS': ';'.join(urls),
        'ArticleType': ';'.join(types) + ';', 'RetractionDate': mdy(r['date']),
        'RetractionDOI': r['notice'], 'RetractionPubMedID': r.get('npmid', ''), 'OriginalPaperDate': mdy(s.get('date') or p.get('date', '')),
        'OriginalPaperDOI': r['doi'], 'OriginalPaperPubMedID': r['pmid'], 'RetractionNature': nature,
        'Reason': '', 'Notes': notes,
        'Kind': r['kind'], 'Source': '; '.join(r['src'])})
    added.append(row)
    kinds[r['kind'] or nature] += 1
    for x in r['src']:
        srcs[x] += 1
    if s.get('w'):
        if r['doi'] and not doimap.get(r['doi']):
            doimap[r['doi']] = s['w']
        if r['pmid'] and not pmidmap.get(r['pmid']):
            pmidmap[r['pmid']] = s['w']

for r in rows:
    if (r['doi'] and r['doi'] in rw_doi) or (r['pmid'] and r['pmid'] in rw_pmid):
        continue
    # Crossref test deposits (prefix 10.5555) are not papers
    if r['doi'].startswith('10.5555/') or re.match(r'^\s*test\b', r['title'] or '', re.I):
        skipped['test records'] += 1
        continue
    # Cochrane withdraws most reviews because they are out of date or no longer maintained, which PubEvi leaves
    # out of its counts; without a recorded reason they cannot be told apart, so they are left to Retraction Watch
    if r['kind'] == 'Withdrawn' and r['doi'].startswith('10.1002/14651858'):
        skipped['Cochrane withdrawals'] += 1
        continue
    r['title'] = MARK.sub('', r['title']).strip()
    # the same paper under another form of its DOI (Retraction Watch sometimes records a different or partial DOI)
    if len(tnorm(r['title'])) > 30 and tnorm(r['title']) in rw_title:
        skipped['same title as a Retraction Watch retraction'] += 1
        by_title['Retraction'][tnorm(r['title'])].update(r['src'])
        continue
    if r['date'] and r['date'] > today.isoformat():
        r['date'] = ''
    if r['doi'] in rw_notice or ('pmid:' + r['pmid']) in rw_notice:
        continue
    key = ('doi:' + r['doi']) if r['doi'] else ('pmid:' + r['pmid'])
    add_row(r, key, 'Retraction', 'Not in the Retraction Watch database. Reported by: ' + ', '.join(r['src']) + '.')
n_eoc = 0
for r in eoc_store.get('rows', []):
    if (r['doi'] and r['doi'] in rwe_doi) or (r['pmid'] and r['pmid'] in rwe_pmid):
        continue
    if len(tnorm(r['title'])) > 30 and tnorm(r['title']) in rwe_title:
        skipped['same title as a Retraction Watch expression of concern'] += 1
        by_title['Expression of concern'][tnorm(r['title'])].update(r['src'])
        continue
    if r['date'] > today.isoformat():
        r['date'] = ''
    # keep the same record id when a second source or a PMID turns up later
    keys = (['eoc:' + r['pmid']] if r['pmid'] else []) + (['eoc:doi:' + r['doi']] if r['doi'] else [])
    add_row(r, next((k for k in keys if k in ids), keys[0]), 'Expression of concern',
            'Retraction Watch does not list this expression of concern. Reported by: ' + ', '.join(r['src']) + '.')
    n_eoc += 1
jsave(os.path.join(CACHE, 'extra_ids.json'), ids)
jsave(os.path.join(CACHE, 'doi_to_oa.json'), doimap)
jsave(os.path.join(CACHE, 'pmid_to_oa.json'), pmidmap)

seen = {k: {x: set(v) for x, v in (st.get('seen_in') or {}).items()}
        for k, st in (('Retraction', store), ('Expression of concern', eoc_store))}
CRNAME = 'Crossref (publisher notice)'


def also(r):
    """The other sources that report the same notice as this Retraction Watch row."""
    k = (r.get('RetractionNature') or '').strip()
    if k not in seen:
        return set()
    z, d, p = seen[k], ndoi(r['OriginalPaperDOI']), npmid(r['OriginalPaperPubMedID'])
    out = set(by_title[k].get(tnorm(r['Title']), ()))
    if (p and p in z.get('pm', ())) or (d and d in z.get('pm_doi', ())):
        out.add('PubMed')
    if d and d in z.get('cr', ()):
        out.add(CRNAME)
    return out


def iso(s):
    try:
        return datetime.datetime.strptime((s or '').split(' ')[0], '%m/%d/%Y').strftime('%Y-%m-%d')
    except ValueError:
        return '9999'


def merge_repeats(rows):
    """One row per paper and notice type: same type, same title, and the same DOI or PMID."""
    first, out, n = {}, [], 0
    for r in rows:
        nat, t = (r.get('RetractionNature') or '').strip(), tnorm(r['Title'])
        ks = [(nat, r['Kind'], t, v) for v in (ndoi(r['OriginalPaperDOI']), npmid(r['OriginalPaperPubMedID'])) if v and t]
        o = next((first[k] for k in ks if k in first), None) if nat in seen else None
        if o is None:
            out.append(r)
            o = r
        else:
            n += 1
            srcs_ = set(filter(None, (o['Also'] + ';' + r['Also'] + ';' + o['Source'] + ';' + r['Source']).replace('; ', ';').split(';')))
            reasons = list(dict.fromkeys(x.strip() for x in ((o['Reason'] or '') + ';' + (r['Reason'] or '')).split(';') if x.strip()))
            if iso(r['RetractionDate']) < iso(o['RetractionDate']):
                o.update({k: v for k, v in r.items() if k != 'Record ID' or 'Retraction Watch' not in o['Source']})
            o['Reason'] = ';'.join(reasons) + (';' if reasons else '')
            if 'Retraction Watch' in srcs_:
                o['Source'], o['Also'] = 'Retraction Watch', '; '.join(sorted(srcs_ - {'Retraction Watch'}))
            else:
                o['Source'], o['Also'] = '; '.join(sorted(srcs_)), ''
        for k in ks:
            first.setdefault(k, o)
    print('repeated records merged', n, flush=True)
    return out


rwkinds, allrows = Counter(), []
with open(OUT, 'w', encoding='utf-8', newline='') as f:
    w = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
    w.writeheader()
    for r in rw:
        r = dict(r)
        r['Kind'] = kind_by_doi.get(ndoi(r['OriginalPaperDOI']), 'Retracted') if (r.get('RetractionNature') or '').strip() == 'Retraction' else ''
        r['Source'] = 'Retraction Watch'
        r['Also'] = '; '.join(sorted(also(r)))
        rwkinds[r['Kind']] += 1
        allrows.append(r)
    for r in merge_repeats(allrows + added):
        w.writerow(r)
print('Retraction Watch records by kind', dict(rwkinds), flush=True)
print('left out', dict(skipped), flush=True)
print('added papers not in Retraction Watch', len(added), 'by kind', dict(kinds), 'by source', dict(srcs),
      '(sources collected ' + str(store.get('built')) + ')' + ('' if ok else ' COLLECTION FAILED'), flush=True)
print('added expressions of concern not in Retraction Watch', n_eoc, '(collected ' + str(eoc_store.get('built')) + ')'
      + ('' if eoc_ok else ' COLLECTION FAILED'), flush=True)
