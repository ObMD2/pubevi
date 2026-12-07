# PubEvi

A standalone site: every retracted paper in every field (Retraction Watch database via Crossref),
a reference-list checker (retraction notices, plus live checks in PubMed, Crossref and OpenAlex that each reference exists and its details are right), and a tracker of meta-analyses, systematic reviews and guidelines that cite retracted papers
(OpenAlex citations, PubMed publication types).

## How it updates
`.github/workflows/nightly.yml` runs every night at 04:23 UTC:
1. downloads the Retraction Watch CSV from Crossref's GitLab,
2. rebuilds the search data (`scripts/build_index.py`),
3. stops if the file looks broken (`scripts/sanity.py`),
4. checks citations for new retractions plus one seventh of the older ones (`scripts/contamination.py`),
5. adds ORCID iDs from OpenAlex (`scripts/orcid.py`),
6. force-pushes the finished site to the `deploy` branch (one commit, no history growth).

Netlify publishes the `deploy` branch. No build command; publish directory is the branch root.

Optional repository secrets: `OPENALEX_API_KEY`, `NCBI_API_KEY` (faster PubMed lookups).
To recheck every citation, run the workflow by hand with "Recheck every citation" ticked.
