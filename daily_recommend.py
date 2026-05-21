"""
Daily recommendation generator.

Usage:
    python daily_recommend.py            # writes recommendations/YYYY-MM-DD.md
    python daily_recommend.py --print    # also prints markdown to stdout

Schedule it via cron or a Cowork scheduled task to get a fresh markdown
file every morning.
"""

import argparse
import os
from datetime import datetime

import database as db
import recommender


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate daily paper recommendations.")
    parser.add_argument("--print", action="store_true", help="Print markdown to stdout too.")
    parser.add_argument("--out", default=None, help="Output directory (default: ./recommendations)")
    args = parser.parse_args()

    db.init_db()
    prefs = db.get_preferences()
    known = db.list_papers()
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] User has {len(known)} papers, generating recs…")

    recs = recommender.recommend(prefs, known)
    md = recommender.format_markdown(recs, prefs)

    out_dir = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)), "recommendations")
    os.makedirs(out_dir, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    out_path = os.path.join(out_dir, f"{today}.md")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"Wrote {len(recs)} recommendations -> {out_path}")
    if args.print:
        print("\n" + md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
