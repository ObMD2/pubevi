"""Journal abbreviations for the result lists (NLM catalog, the same abbreviations PubMed uses).

Reads J_Medline.txt (https://ftp.ncbi.nlm.nih.gov/pubmed/J_Medline.txt) and the journal names used on the site
(data/index.json, data/contam.json, data/citing/c*.json) and writes {full journal name: abbreviation}
for every name NLM knows. Journals NLM does not list keep their full name on the page.

Usage: python scripts/make_jabbr.py J_Medline.txt site/data out.json
"""
import glob, json, os, re, sys, unicodedata

SRC, DATA, OUT = sys.argv[1:4]


def norm(s):
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c)).replace('&', ' and ')
    s = re.sub(r'\(.*?\)', ' ', s)
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return re.sub(r'^the ', '', s)


ab = {}
with open(SRC, encoding='utf-8', errors='replace') as f:
    for blk in f.read().split('-' * 56):
        t = re.search(r'JournalTitle: (.*)', blk)
        m = re.search(r'MedAbbr: (.*)', blk)
        iso = re.search(r'IsoAbbr: (.*)', blk)
        if not (t and m and m.group(1).strip()):
            continue
        a = m.group(1).strip()
        title = t.group(1).strip()
        for key in (title, title.split(' : ')[0], title.split(':')[0], (iso.group(1) if iso else ''), a):
            k = norm(key)
            if k and k not in ab:
                ab[k] = a

names = set()
idx = os.path.join(DATA, 'index.json')
if os.path.exists(idx):
    names.update(json.load(open(idx, encoding='utf-8'))['meta']['journals'])
con = os.path.join(DATA, 'contam.json')
if os.path.exists(con):
    names.update(r[5] for r in json.load(open(con, encoding='utf-8')).get('rows', []))
for fn in glob.glob(os.path.join(DATA, 'citing', 'c*.json')):
    names.update(json.load(open(fn, encoding='utf-8')).get('journals', []))

out = {}
for n in names:
    a = ab.get(norm(n))
    if a and a != n:
        out[n] = a
with open(OUT, 'w', encoding='utf-8') as f:
    json.dump(out, f, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
print('journal names', len(names), 'abbreviated', len(out), flush=True)
