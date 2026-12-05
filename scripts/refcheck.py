"""Confirm that a review really cites a retracted paper, using the publisher's own reference list.

OpenAlex links references to papers partly through DOIs that Crossref attached automatically.
Sometimes that DOI is wrong: an AJOG meta-analysis on aspirin was linked to a retracted paper on
Caspian horse genetics because Crossref attached the horse paper's DOI to a reference whose title
is an aspirin trial. This module reads the Crossref reference list of the citing work and compares
the title written in the reference with the title of the retracted paper.

Verdicts for one (citing work, retracted paper) pair:
  'ok'   the reference text matches the retracted paper (title, or DOI asserted by the publisher with no title to contradict it)
  'bad'  the reference carries the retracted paper's DOI but its own title is a different paper
  '?'    cannot tell (no deposited references, or the reference was not found)
Only 'bad' pairs are removed.
"""
import re, unicodedata

STOP = set('the a an of in on and or for with to by from at as is are was were be vs versus its their than'
           ' after before during between among into via using use study trial randomized randomised'.split())


def toks(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return {t for t in re.findall(r'[a-z0-9]+', s) if len(t) > 2 and t not in STOP}


def overlap(a, b):
    """Share of the shorter title's words found in the other text (0 to 1)."""
    ta, tb = toks(a), toks(b)
    if not ta or not tb:
        return None
    return len(ta & tb) / min(len(ta), len(tb))


def contained(title, text):
    """Share of the title's words that appear in a longer free-text reference."""
    tt, tx = toks(title), toks(text)
    if len(tt) < 3 or not tx:
        return None
    return len(tt & tx) / len(tt)


def verdict(refs, rdoi, rtitle):
    """refs: Crossref 'reference' list of the citing work. rdoi: retracted DOI (lower case). rtitle: retracted title."""
    if not refs:
        return '?'
    same_doi = [r for r in refs if (r.get('DOI') or '').lower() == rdoi] if rdoi else []
    for r in same_doi:
        t = r.get('article-title') or ''
        if t:
            s = overlap(t, rtitle)
            if s is not None:
                if s >= 0.5:
                    return 'ok'
                if s < 0.25:
                    return 'bad'
                return '?'
        u = r.get('unstructured') or ''
        if u:
            s = contained(rtitle, u)
            if s is not None:
                if s >= 0.5:
                    return 'ok'
                # unstructured text with a title of its own that shares almost nothing
                if s < 0.15 and len(toks(u)) >= 8:
                    return 'bad'
                return '?'
        return 'ok' if r.get('doi-asserted-by') == 'publisher' else '?'
    # no reference carries that DOI: look for the title in the reference text
    for r in refs:
        text = (r.get('article-title') or '') + ' ' + (r.get('unstructured') or '')
        s = contained(rtitle, text)
        if s is not None and s >= 0.7:
            return 'ok'
    return '?'


MARK = re.compile(r'retract|withdrawn|expression of concern', re.I)


def marked(refs, rdoi, rtitle):
    """True if the citing work's own reference list labels the retracted paper as retracted
    (for example "RETRACTED: ..." or "This article has been retracted"), so readers are told.
    Typical when a meta-analysis lists a retracted trial among its excluded studies."""
    if not refs or MARK.search(rtitle or ''):  # a title that itself says "retraction" proves nothing
        return False
    text = lambda r: (r.get('article-title') or '') + ' ' + (r.get('unstructured') or '')
    # the reference that carries the paper's DOI decides; similar titles of other papers must not count
    hits = [r for r in refs if rdoi and (r.get('DOI') or '').lower() == rdoi]
    if not hits:  # no DOI in the reference list: a reference without a DOI whose text holds the whole title
        hits = [r for r in refs if not r.get('DOI') and (contained(rtitle, text(r)) or 0) >= 0.9]
    return any(MARK.search(text(r)) for r in hits)
