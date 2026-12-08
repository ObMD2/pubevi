# PubEvi

A standalone site: every retracted, withdrawn or removed paper in every field (Retraction Watch database via Crossref, plus papers it does not list that PubMed or the publisher's own Crossref notice marks as retracted),
a reference-list checker (retraction notices, plus live checks in PubMed, Crossref and OpenAlex that each reference exists and its details are right), and a tracker of meta-analyses, systematic reviews and guidelines that cite retracted papers
(OpenAlex citations, PubMed publication types).

## How it updates
`.github/workflows/nightly.yml` runs every night at 04:23 UTC:
1. downloads the Retraction Watch CSV from Crossref's GitLab,
2. adds retractions Retraction Watch does not list, from PubMed and publishers' Crossref notices, and marks withdrawn and removed papers (`scripts/extra_retractions.py`, sources collected weekly),
3. rebuilds the search data, the full downloadable list (`data/pubevi-retracted.csv`) and the update date (`scripts/build_index.py`),
4. stops if the file looks broken (`scripts/sanity.py`),
5. checks citations for new retractions plus one seventh of the older ones (`scripts/contamination.py`),
6. adds ORCID iDs from OpenAlex (`scripts/orcid.py`),
7. computes retraction rates by first-author country and by specialty (OpenAlex subfield), as a share of all journal articles and reviews (`scripts/rates.py`; publication counts refreshed every 30 days),
8. force-pushes the finished site to the `deploy` branch (one commit, no history growth).

Netlify publishes the `deploy` branch. No build command; publish directory is the branch root.

Optional repository secrets: `OPENALEX_API_KEY`, `NCBI_API_KEY` (faster PubMed lookups).
To recheck every citation, run the workflow by hand with "Recheck every citation" ticked.
