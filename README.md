# metax

A self-updating news site for semiconductor, RTL/EDA, embedded and FPGA/RISC-V news, with a defense lens.
GitHub Actions reads RSS feeds every 30 minutes, sorts each story into a beat by keyword and publishes a static site to GitHub Pages. No server, no API keys, free on a public repo.

```
feeds.yaml                  sources and keyword rules (edit this to tune the site)
scripts/fetch_news.py       reads feeds, classifies, de-duplicates, writes site/data/news.json
site/index.html             the website (reads data/news.json, re-checks every 5 minutes)
tests/test_fetch.py         offline tests, also run by the workflow
.github/workflows/update.yml  runs every 30 minutes and deploys to Pages
```

## Setup (about 5 minutes)

1. Create a new **public** repository on GitHub, named `metax`, and push this folder to its `main` branch:
   ```bash
   cd metax
   git init -b main
   git add .
   git commit -m "metax live site"
   git remote add origin git@github.com:<you>/metax.git
   git push -u origin main
   ```
2. In the repo: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
3. Go to **Actions → Update news → Run workflow** once (the push also triggers it).
4. The site appears at `https://<you>.github.io/metax/`. After that it refreshes on its own every 30 minutes.

If you use a custom domain, add a repository variable `SITE_URL` (Settings → Secrets and variables → Actions → Variables) with the site's base URL, so each run can find the previous edition.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python tests/test_fetch.py
python scripts/fetch_news.py --out site/data/news.json
cd site && python -m http.server 8000     # open http://localhost:8000
```

## Tuning

- **Sources:** add or remove entries under `feeds:`. `focus: true` keeps everything a specialist source publishes; `focus: false` keeps only items that match a beat keyword (use it for general tech or defense sites). Google News search feeds are handy for niche topics: change the `q=` part of the URL.
- **Beats:** each beat has a keyword list. Title matches count double; the highest-scoring beat wins. Plurals match automatically.
- **Defense lens:** a story is flagged when it has two strong defense terms, one strong term in the title or next to a weak hint (`defense_weak`), or three weak hints on a chip story. Words like *radar* and *satellite* are weak on purpose so automotive radar and satellite TV don't get flagged.
- **Archive:** `keep_days` and `max_items` control how much history is kept.
- **Feed health:** the site footer has a "Feed status" table, and the Actions log lists any feed that failed. One broken feed never blanks the site; the run only fails if every feed fails.

## Notes

- GitHub can start scheduled runs a few minutes late at busy times, and it pauses scheduled workflows in repos with no commits for 60 days (any commit, or re-enabling the workflow, restarts it).
- Headlines and teasers are the sources' own text, trimmed to a short excerpt, and every card links to the original article.
- To speed it up, change the cron line in `.github/workflows/update.yml` (GitHub's minimum is every 5 minutes).
