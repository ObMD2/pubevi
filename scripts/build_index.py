"""Build compact search data from the Retraction Watch CSV (Crossref GitLab), or from the merged file written by
extra_retractions.py (same columns plus Kind and Source, with papers Retraction Watch does not list).
Also writes pubevi-retracted.csv (the full list, for download) and updated.json (date and count, for every page).
Usage: python scripts/build_index.py path/to/retraction_watch.csv outdir
"""
import csv, json, sys, os, gzip, re, datetime

src, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)

def split(s):
    return [x.strip().lstrip('+').strip() for x in (s or '').split(';') if x.strip().lstrip('+').strip()]

def date(s):
    s = (s or '').strip()
    if not s: return ''
    try:
        return datetime.datetime.strptime(s.split(' ')[0], '%m/%d/%Y').strftime('%Y-%m-%d')
    except ValueError:
        return ''

def num(s):
    s = (s or '').strip()
    return '' if s in ('', '0') else s

# withdrawn and removed papers are kept as notice types of their own, never counted as retractions
def nature(r):
    nat = (r.get('RetractionNature') or '').strip()
    if nat == 'Retraction':
        return {'Withdrawn': 'Withdrawal', 'Removed': 'Removal'}.get((r.get('Kind') or '').strip(), nat)
    return nat
def srcbits(s):
    s = (s or '').lower()
    if not s or 'retraction watch' in s: return 0
    return bits(s)
def bits(s):
    s = (s or '').lower()
    return (1 if 'pubmed' in s else 0) | (2 if 'crossref' in s else 0) | (4 if 'openalex' in s else 0)

def doi(s):
    s = (s or '').strip().lower()
    return s if s.startswith('10.') else ''

subjects, reasons, natures, types, countries, journals, publishers = {}, {}, {}, {}, {}, {}, {}
def code(table, v):
    if v not in table: table[v] = len(table)
    return table[v]

rows = []
with open(src, encoding='utf-8', errors='replace', newline='') as f:
    for r in csv.DictReader(f):
        rows.append(r)

idx, detail = [], {}
for r in rows:
    rid = int(r['Record ID'])
    rec = [
        rid,
        (r['Title'] or '').strip(),
        (r['Author'] or '').strip(),
        code(journals, (r['Journal'] or '').strip()),
        code(publishers, (r['Publisher'] or '').strip()),
        [code(countries, c) for c in split(r['Country'])],
        [code(subjects, s) for s in split(r['Subject'])],
        [code(types, t) for t in split(r['ArticleType'])],
        code(natures, nature(r)),
        date(r['RetractionDate']),
        date(r['OriginalPaperDate']),
        doi(r['OriginalPaperDOI']),
        num(r['OriginalPaperPubMedID']),
        [code(reasons, x) for x in split(r['Reason'])],
        0,  # place kept for the page (it stores each row's position here)
        0,  # place kept for the page (it stores the reason group here)
        srcbits(r.get('Source')),  # 0 = Retraction Watch; otherwise 1 PubMed, 2 Crossref publisher notice, 4 OpenAlex
        bits(r.get('Also')),  # for Retraction Watch records: the other sources that report the same notice
    ]
    idx.append(rec)
    detail[rid] = {
        'inst': split(r['Institution']),
        'rdoi': doi(r['RetractionDOI']),
        'rpmid': num(r['RetractionPubMedID']),
        'urls': split(r['URLS']),
        'notes': (r['Notes'] or '').strip(),
        'pay': (r['Paywalled'] or '').strip(),
    }

idx.sort(key=lambda x: x[9], reverse=True)

# Publications: records of the same notice type that share a DOI count once (for example the abstracts of a conference
# supplement, which Retraction Watch lists one by one). No record is dropped. A publication has the id of its earliest
# record. site/retractions.html applies the same rule (buildPubs).
groups = {}
for rec in idx:
    groups.setdefault((rec[8], rec[11]) if rec[11] else rec[0], []).append(rec)
pubs = []   # one [nature, records] per publication
pub_id = {}
for recs in groups.values():
    recs.sort(key=lambda x: (x[9] or '9', x[0]))
    pubs.append([recs[0][8], recs])
    for rec in recs:
        pub_id[rec[0]] = recs[0][0]

def inv(t): return [k for k, _ in sorted(t.items(), key=lambda kv: kv[1])]
meta = {
    'fields': ['id','title','authors','journal','publisher','countries','subjects','types','nature','retracted','published','doi','pmid','reasons','(page use)','(page use)','source','also reported by'],
    'source_bits': {'PubMed': 1, 'Crossref (publisher notice)': 2, 'OpenAlex': 4},
    'subjects': inv(subjects), 'reasons': inv(reasons), 'natures': inv(natures),
    'types': inv(types), 'countries': inv(countries),
    'journals': inv(journals), 'publishers': inv(publishers),
    'count': len(idx),
    'publications': len(pubs),
    'built': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d'),
}
authors = [rec[2] for rec in idx]
for rec in idx: rec[2] = 0
meta['fields'][2] = 'authors (see authors.json, same order)'
with open(os.path.join(out, 'index.json'), 'w', encoding='utf-8') as f:
    json.dump({'meta': meta, 'rows': idx}, f, ensure_ascii=False, separators=(',', ':'))
with open(os.path.join(out, 'authors.json'), 'w', encoding='utf-8') as f:
    json.dump(authors, f, ensure_ascii=False, separators=(',', ':'))
# institutions, same order as index rows, for institution search
insts = ['; '.join(detail[rec[0]]['inst']) for rec in idx]
with open(os.path.join(out, 'institutions.json'), 'w', encoding='utf-8') as f:
    json.dump(insts, f, ensure_ascii=False, separators=(',', ':'))

# detail shards by record id bucket
os.makedirs(os.path.join(out, 'detail'), exist_ok=True)
for fn in os.listdir(os.path.join(out, 'detail')):
    os.remove(os.path.join(out, 'detail', fn))
buckets = {}
for rid, d in detail.items():
    buckets.setdefault(rid // 250, {})[rid] = d
for b, d in buckets.items():
    with open(os.path.join(out, 'detail', f'{b}.json'), 'w', encoding='utf-8') as f:
        json.dump(d, f, ensure_ascii=False, separators=(',', ':'))

# the full list of retracted, withdrawn and removed papers, for download (publishers can check reference lists with it)
STATUS = {natures[k]: v for k, v in (('Retraction', 'Retracted'), ('Withdrawal', 'Withdrawn'), ('Removal', 'Removed')) if k in natures}
def srcname(b):
    if not b: return 'Retraction Watch'
    return '; '.join(n for n, v in (('PubMed', 1), ('Crossref (publisher notice)', 2), ('OpenAlex', 4)) if b & v)
jl, rl = inv(journals), inv(reasons)
with open(os.path.join(out, 'pubevi-retracted.csv'), 'w', encoding='utf-8', newline='') as f:
    w = csv.writer(f)
    w.writerow(['record_id', 'status', 'source', 'doi', 'pmid', 'title', 'journal', 'published', 'retracted', 'reasons',
                'publication_id'])   # the same for records that share a DOI, which count as one publication
    counts = {'Retracted': 0, 'Withdrawn': 0, 'Removed': 0}
    for i, rec in enumerate(idx):
        if rec[8] not in STATUS: continue
        w.writerow([rec[0], STATUS[rec[8]], srcname(rec[16]), rec[11], rec[12], rec[1], jl[rec[3]], rec[10], rec[9],
                    '; '.join(rl[x] for x in rec[13]), pub_id[rec[0]]])
for nat, recs in pubs:
    if nat in STATUS:
        counts[STATUS[nat]] += 1
# how many publications each source reports (any of its records), for data-collection.html (sources overlap, so they add up to more than the total)
def by_source(nat):
    c = dict.fromkeys(('all', 'rw', 'pubmed', 'crossref', 'not_rw'), 0)
    for k, recs in pubs:
        if k != natures.get(nat): continue
        b = 0
        for rec in recs: b |= rec[16] | rec[17]
        c['all'] += 1
        c['rw' if any(not rec[16] for rec in recs) else 'not_rw'] += 1
        c['pubmed'] += bool(b & 1)
        c['crossref'] += bool(b & 2)
    return c
with open(os.path.join(out, 'updated.json'), 'w', encoding='utf-8') as f:
    json.dump({'built': meta['built'], 'retracted': counts['Retracted'], 'withdrawn': counts['Withdrawn'],
               'removed': counts['Removed'],
               'sources': {'retraction': by_source('Retraction'), 'eoc': by_source('Expression of concern')}}, f)
print('records', len(idx), 'publications', len(pubs), 'subjects', len(subjects), 'reasons', len(reasons), 'in the download', counts)
