"""Build compact search data from the Retraction Watch CSV (Crossref GitLab).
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
        code(natures, (r['RetractionNature'] or '').strip()),
        date(r['RetractionDate']),
        date(r['OriginalPaperDate']),
        doi(r['OriginalPaperDOI']),
        num(r['OriginalPaperPubMedID']),
        [code(reasons, x) for x in split(r['Reason'])],
        (r['Institution'] or '').strip()[:0],  # placeholder kept empty; institution lives in detail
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

for rec in idx: rec.pop()  # drop placeholder
idx.sort(key=lambda x: x[9], reverse=True)

def inv(t): return [k for k, _ in sorted(t.items(), key=lambda kv: kv[1])]
meta = {
    'fields': ['id','title','authors','journal','publisher','countries','subjects','types','nature','retracted','published','doi','pmid','reasons'],
    'subjects': inv(subjects), 'reasons': inv(reasons), 'natures': inv(natures),
    'types': inv(types), 'countries': inv(countries),
    'journals': inv(journals), 'publishers': inv(publishers),
    'count': len(idx),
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
print('records', len(idx), 'subjects', len(subjects), 'reasons', len(reasons))
