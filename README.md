# PaperRec

A small local web app for managing your reading list and getting daily, personalised paper recommendations. Built for researchers who want something lighter than Zotero and smarter than a Notion page.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)

## Features

- **Unified import.** Paste an arXiv ID (`2310.11511`), an arXiv URL, *or* a blog URL — including JS-rendered SPAs like Notion. Metadata is scraped automatically.
- **Reading workflow.** Track `to_read` / `reading` / `read` / `archived`, 1–5 ratings, tags, and a per-paper activity timeline.
- **Per-paper notes** in Markdown, persisted in SQLite.
- **Daily recommendations.** Pulls recent arXiv submissions (and best-effort Google Scholar), ranks them against a TF-IDF profile built from your prompt, keywords, and the papers you've already rated highly, and writes the result to `recommendations/YYYY-MM-DD.md`.
- **Fully local.** Your library, notes, and preferences live in a single SQLite file. The only outgoing traffic is read-only API calls to arXiv, Semantic Scholar, and (for SPA blogs) `r.jina.ai`.

## Quick start

```bash
git clone https://github.com/<your-user>/PaperRec.git
cd PaperRec
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open <http://localhost:5050>.

The first run creates `papers.db` with default preferences seeded for ML-Systems / RAG / agent-memory research. Edit them in the Settings page.

## How import works

Paste anything into the import box — the dispatcher figures out the source:

| Input                                           | Fetched via                                            |
| ----------------------------------------------- | ------------------------------------------------------ |
| `2310.11511`, `arXiv:2310.11511`                | arXiv Atom API (with HTML & Semantic Scholar fallback) |
| `https://arxiv.org/abs/2310.11511`              | same as above                                          |
| Static blog (Substack, dev blog, OpenAI, etc.)  | HTML meta tags (OpenGraph / Twitter card / citation_*) |
| SPA (Notion, etc.)                              | `r.jina.ai` reader proxy that renders JS to markdown   |

If a source rate-limits or hangs, the next one is tried automatically. A 1-hour in-memory cache makes repeat lookups instant.

## How daily recommendations work

When you click **Run recommender now** (or run `python daily_recommend.py`), the system:

1. Loads your preferences (prompt, keywords, arXiv categories, time window, max results).
2. Queries arXiv for recent submissions in your categories plus each keyword.
3. (Best-effort) queries Google Scholar for your top keywords. Scholar has no official API, so this may be skipped if `scholarly` rate-limits.
4. Drops anything already in your library.
5. Builds a TF-IDF profile from `prompt + keywords (x2) + read papers' titles/abstracts` — papers rated 4–5 weighted x3, plain `read` x2.
6. Scores candidates by cosine similarity to the profile.
7. Writes the top N to `recommendations/YYYY-MM-DD.md`.

The same logic runs on demand from the **Recommendations** page in the web UI.

### Scheduling

**cron** (macOS / Linux):
```cron
# every weekday at 8am
0 8 * * 1-5  cd /absolute/path/PaperRec && /usr/bin/env python daily_recommend.py
```

**launchd** (macOS native): create a plist in `~/Library/LaunchAgents/` that runs `python daily_recommend.py` once a day.

## File layout

```
PaperRec/
├── app.py                  # Flask web app
├── database.py             # SQLite schema + helpers
├── recommender.py          # arXiv / Scholar / blog fetch + TF-IDF scoring
├── daily_recommend.py      # CLI entry point for scheduling
├── requirements.txt
├── papers.db               # created on first run (gitignored)
├── recommendations/        # generated YYYY-MM-DD.md files (gitignored)
├── templates/              # Jinja templates
└── static/                 # CSS + JS
```

## Tuning the recommender

Open **Settings** in the web UI to edit:

- **Personal prompt** — free-text description of what you care about. Be specific. This is the strongest signal.
- **Keywords** — comma-separated; weighted x2 in the profile and used directly as arXiv search queries.
- **arXiv categories** — e.g. `cs.AI,cs.CL,cs.LG,cs.IR,cs.DC,cs.DB`. Defines the recent-submissions stream.
- **Days back** — how far back to scan recent arXiv submissions (default 3).
- **Max recommendations** — top-N to keep per run.

Rating papers 4–5 stars dramatically influences future recommendations, since high-rated papers' abstracts are weighted x3 in your profile vector.

## API endpoints (cheat sheet)

| Method   | Path                                | Purpose                                    |
| -------- | ----------------------------------- | ------------------------------------------ |
| GET      | `/api/papers?status=&q=`            | List / filter / search papers              |
| POST     | `/api/papers`                       | Add a paper (manual)                       |
| POST     | `/api/papers/import_url`            | Import from arXiv id / paper URL / blog URL |
| POST     | `/api/papers/import_arxiv`          | Back-compat alias of `import_url`          |
| GET      | `/api/papers/<id>`                  | Detail + note + activity                   |
| PATCH    | `/api/papers/<id>`                  | Update status / rating / tags              |
| DELETE   | `/api/papers/<id>`                  | Delete                                     |
| PUT      | `/api/papers/<id>/note`             | Save markdown note                         |
| GET      | `/api/activity`                     | Recent activity timeline                   |
| GET      | `/api/stats`                        | Dashboard counters                         |
| GET/PUT  | `/api/preferences`                  | Read / update settings                     |
| POST     | `/api/recommend/run`                | Generate today's recommendations           |
| GET      | `/api/recommend/files`              | List generated markdown files              |
| GET      | `/api/recommend/files/<name>`       | Fetch one markdown file                    |

## Troubleshooting

- **`scholarly` errors / no Scholar results.** Google Scholar throttles aggressively. The system silently skips Scholar if it fails — arXiv alone is usually enough.
- **arXiv import hangs.** The fetcher caps each source at 5–8s and falls back to the next, so the worst case is ~20s. If you see persistent failures, arXiv is likely rate-limiting your IP — wait a minute and retry.
- **Blog import returns generic site name.** Some SPAs serve only marketing meta tags; the fallback to `r.jina.ai` should handle those. If it still fails, the page may be auth-walled.
- **Recommender slow.** Reduce `arxiv_categories` or `days_back`. Each category fetch hits arXiv's HTTP API once.
- **Want different scoring.** Edit `_build_profile_text` and `_score` in `recommender.py`. Drop in sentence-transformers / OpenAI embeddings if you want semantic scoring.
- **Port already in use.** `PORT=5060 python app.py`.

## License

[MIT](LICENSE) © 2026 Wenyuan Huang
