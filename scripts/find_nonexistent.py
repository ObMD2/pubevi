"""Find new journal notices that report nonexistent or unverifiable references.

Prints CANDIDATES only. Every candidate's notice has to be read before the paper is added to
site/nonexistent-references.json: the wording match also catches unrelated notices.
Two sources: retractions, corrections and expressions of concern new in PubMed (abstract, or full text in PubMed
Central), and retractions Retraction Watch codes for referencing concerns (PubMed text, or Springer Nature's notice page).
Usage: python scripts/find_nonexistent.py [--days 21] [--rw-days 120] [--include-listed] > candidates.json
"""
import argparse, csv, datetime, html, io, json, os, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET

ap = argparse.ArgumentParser()
ap.add_argument('--days', type=int, default=21); ap.add_argument('--rw-days', type=int, default=120)
ap.add_argument('--include-listed', action='store_true')
A = ap.parse_args()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LISTED = json.load(open(ROOT + '/site/nonexistent-references.json', encoding='utf-8'))['rows']
SKIP = set()
if os.path.exists(ROOT + '/scripts/nonexistent_reviewed.txt'):
    SKIP = {l.split('#')[0].strip().lower() for l in open(ROOT + '/scripts/nonexistent_reviewed.txt')} - {''}
if not A.include_listed:
    SKIP |= {r['n'].replace('https://doi.org/', '').lower() for r in LISTED}
    DONE = {r['d'].lower() for r in LISTED}
else: DONE = set()
EU = 'https://eutils.ncbi.nlm.nih.gov/entrez/eutils/'
log = lambda *a: print(*a, file=sys.stderr, flush=True)
FAILED = []

def get(u, data=None, tries=6):
    for k in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(u, data=data, headers={'User-Agent': 'PubEvi (pubevi.com)'}), timeout=90).read()
        except Exception as e:
            err = e; time.sleep(3 * (k + 1))
    log('FAILED', u[:110], err); FAILED.append(u[:110]); return None
def post(tool, **q):
    time.sleep(.5); return get(EU + tool, urllib.parse.urlencode(q).encode())

REF = re.compile(r'referenc|citation|\bcited|bibliograph', re.I)
BAD = re.compile(r"non-? ?exist|not (appear to )?exist|n.t exist|existence of|to exist|fabricat|fictiti|hallucinat|\bfake|not real|unverifi|non-verifi"
                 r"|(not|cannot|unable to) (be )?(able to )?(be )?(verif|found\b|locat|trac|identif|confirm|retriev|substantiat|authentic|find)"
                 r"|untrace|unretriev|non-retriev|invalid|validity", re.I)
def hits(t):
    return list(dict.fromkeys(x.strip() for x in re.split(r'(?<=[.;])\s', re.sub(r'\s+', ' ', t)) if REF.search(x) and BAD.search(x)))[:4]
txt = lambda e: ' '.join(e.itertext()) if e is not None else ''

def pubmed(ids):
    out = {}
    for i in range(0, len(ids), 200):
        x = post('efetch.fcgi', db='pubmed', retmode='xml', id=','.join(ids[i:i+200]))
        if not x: continue
        for a in ET.fromstring(x).findall('PubmedArticle'):
            I = {e.get('IdType'): e.text for e in a.findall('./PubmedData/ArticleIdList/ArticleId')}
            o = [(c.findtext('PMID'), c.findtext('RefSource') or '') for c in a.iter('CommentsCorrections') if c.get('RefType') in ('RetractionOf', 'ErratumFor', 'ExpressionOfConcernFor')]
            pt = [txt(e) for e in a.iter('PublicationType')]
            out[a.findtext('./MedlineCitation/PMID')] = dict(title=txt(a.find('.//ArticleTitle')), abs=' '.join(txt(e) for e in a.iter('AbstractText')),
                doi=(I.get('doi') or '').lower(), pmc=(I.get('pmc') or '').replace('PMC', ''), of=o, types=pt)
    return out
def pmc(ids):
    out = {}
    for i in range(0, len(ids), 100):
        x = post('efetch.fcgi', db='pmc', id=','.join(ids[i:i+100]))
        if not x: continue
        for a in ET.fromstring(x).findall('article'):
            m = {e.get('pub-id-type'): e.text for e in a.findall('./front/article-meta/article-id')}
            out[(m.get('pmcid') or m.get('pmc') or m.get('pmcaid') or '').replace('PMC', '')] = txt(a.find('body'))
    return out

C = {}
def add(ndoi, npmid, title, sent, odoi='', opmid='', src='', kind=''):
    k = ndoi or npmid
    if k.lower() in SKIP or (odoi and odoi.lower() in DONE): return
    C.setdefault(k.lower(), dict(notice_doi=ndoi, notice_pmid=npmid, notice_title=title, kind=kind, original_doi=odoi, original_pmid=opmid, sentences=sent, found_in=src))

# 1. notices new in PubMed
# PubMed renamed "Retraction of Publication" to "Retraction Notice"; both are searched
q = '("Retraction Notice"[pt] OR "Retraction of Publication"[pt] OR hasretractionof OR "Published Erratum"[pt] OR "Expression of Concern"[pt])'
r = json.loads(post('esearch.fcgi', db='pubmed', term=q, datetype='edat', reldate=A.days, retmax=9999, retmode='json') or '{}').get('esearchresult', {})
ids = r.get('idlist', []); log('PubMed notices', len(ids), 'of', r.get('count'))
P = pubmed(ids); F = pmc(sorted({v['pmc'] for v in P.values() if v['pmc']}))
unread = 0
for i, v in P.items():
    t = v['abs'] + ' ' + F.get(v['pmc'], '')
    unread += len(t.strip()) < 40
    s = hits(t)
    if s: add(v['doi'], i, v['title'], s, opmid=(v['of'] or [('', '')])[0][0] or '', src='PubMed', kind='; '.join(v['types']))
log('PubMed notices without readable text', unread)

# 2. Retraction Watch: referencing concerns
raw = get('https://gitlab.com/crossref/retraction-watch-data/-/raw/main/retraction_watch.csv')
W = []; cut = datetime.date.today() - datetime.timedelta(days=A.rw_days)
for r in csv.DictReader(io.StringIO((raw or b'').decode('utf-8', 'replace'))):
    m = re.match(r'(\d+)/(\d+)/(\d+)', r['RetractionDate'] or '')
    if m and datetime.date(int(m[3]), int(m[1]), int(m[2])) >= cut and 'Referencing' in r['Reason'] and 'Rogue Editor' not in r['Reason']: W.append(r)
new = [r for r in W if r['RetractionDOI'].lower() not in SKIP and r['OriginalPaperDOI'].lower() not in DONE]
WP = pubmed(sorted({r['RetractionPubMedID'] for r in new if r['RetractionPubMedID'] not in ('', '0')}))
WF = pmc(sorted({v['pmc'] for v in WP.values() if v['pmc']}))
missing = []
for r in new:
    d = r['RetractionDOI'].strip(); v = WP.get(r['RetractionPubMedID']); t = (v['abs'] + ' ' + WF.get(v['pmc'], '')) if v else ''
    if len(t.strip()) < 40 and d.lower().startswith(('10.1007', '10.1038', '10.1186', '10.1057', '10.1140')) and d.lower() != r['OriginalPaperDOI'].lower():
        u = 'https://www.nature.com/articles/' + d.split('/')[1] if d.lower().startswith(('10.1038', '10.1057')) else 'https://link.springer.com/article/' + d
        x = (get(u, tries=2) or b'').decode('utf-8', 'replace'); time.sleep(.5)
        t = ' '.join(html.unescape(re.sub('<[^>]+>', ' ', a)) for a in re.findall(r'<div class="c-article-section__content"[^>]*>(.*?)</div>', x, re.S))
    if len(t.strip()) < 40: missing.append(dict(publisher=r['Publisher'], journal=r['Journal'], title=r['Title'], original_doi=r['OriginalPaperDOI'], notice_doi=d)); continue
    s = hits(t)
    if s: add(d, r['RetractionPubMedID'], r['Title'], s, r['OriginalPaperDOI'], r['OriginalPaperPubMedID'], 'Retraction Watch', r['RetractionNature'])
log('Retraction Watch referencing', len(W), 'unread', len(missing), 'candidates in all', len(C))
json.dump({'candidates': list(C.values()), 'could_not_read': missing, 'failed_requests': FAILED}, sys.stdout, ensure_ascii=False, indent=1)
