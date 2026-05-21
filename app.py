"""
Flask web app for the paper-reading system.
Run:    python app.py
Visit:  http://localhost:5050
"""

import os
import json
from datetime import datetime
from flask import Flask, jsonify, request, render_template, abort, send_from_directory

import database as db
import recommender

APP_DIR = os.path.dirname(os.path.abspath(__file__))
RECS_DIR = os.path.join(APP_DIR, "recommendations")
os.makedirs(RECS_DIR, exist_ok=True)

app = Flask(__name__)


# ---------- Pages ----------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/paper/<int:paper_id>")
def paper_page(paper_id):
    paper = db.get_paper(paper_id)
    if not paper:
        abort(404)
    return render_template("paper.html", paper_id=paper_id)


@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/recommendations")
def recs_page():
    return render_template("recommendations.html")


# ---------- API: Papers ----------

@app.get("/api/papers")
def api_list_papers():
    status = request.args.get("status")
    search = request.args.get("q")
    return jsonify(db.list_papers(status=status, search=search))


@app.get("/api/papers/<int:paper_id>")
def api_get_paper(paper_id):
    paper = db.get_paper(paper_id)
    if not paper:
        return jsonify({"error": "not found"}), 404
    paper["note"] = db.get_note(paper_id)
    paper["activity"] = db.list_activity(paper_id=paper_id, limit=100)
    return jsonify(paper)


@app.post("/api/papers")
def api_add_paper():
    data = request.get_json(force=True)
    if not data.get("title"):
        return jsonify({"error": "title required"}), 400
    pid = db.add_paper(data)
    return jsonify({"id": pid})


@app.patch("/api/papers/<int:paper_id>")
def api_update_paper(paper_id):
    if not db.get_paper(paper_id):
        return jsonify({"error": "not found"}), 404
    data = request.get_json(force=True)
    db.update_paper(paper_id, data)
    return jsonify({"ok": True})


@app.delete("/api/papers/<int:paper_id>")
def api_delete_paper(paper_id):
    db.delete_paper(paper_id)
    return jsonify({"ok": True})


# ---------- API: Notes ----------

@app.get("/api/papers/<int:paper_id>/note")
def api_get_note(paper_id):
    note = db.get_note(paper_id)
    return jsonify(note or {"paper_id": paper_id, "content": ""})


@app.put("/api/papers/<int:paper_id>/note")
def api_save_note(paper_id):
    if not db.get_paper(paper_id):
        return jsonify({"error": "not found"}), 404
    data = request.get_json(force=True)
    db.upsert_note(paper_id, data.get("content", ""))
    return jsonify({"ok": True})


# ---------- API: Activity & Stats ----------

@app.get("/api/activity")
def api_activity():
    limit = int(request.args.get("limit", 50))
    return jsonify(db.list_activity(limit=limit))


@app.get("/api/stats")
def api_stats():
    return jsonify(db.activity_stats())


# ---------- API: Preferences ----------

@app.get("/api/preferences")
def api_get_prefs():
    return jsonify(db.get_preferences())


@app.put("/api/preferences")
def api_update_prefs():
    data = request.get_json(force=True)
    db.update_preferences(data)
    return jsonify({"ok": True})


# ---------- API: Recommendations ----------

@app.post("/api/recommend/run")
def api_run_recommend():
    """Run the recommender on demand and write a markdown file."""
    prefs = db.get_preferences()
    read_papers = db.list_papers(status=None)  # use all known papers as context
    results = recommender.recommend(prefs, read_papers)
    md = recommender.format_markdown(results, prefs)
    today = datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(RECS_DIR, f"{today}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)
    return jsonify({"file": f"{today}.md", "count": len(results), "results": results})


@app.get("/api/recommend/files")
def api_recommend_files():
    files = sorted(
        [f for f in os.listdir(RECS_DIR) if f.endswith(".md")],
        reverse=True,
    )
    return jsonify(files)


@app.get("/api/recommend/files/<path:fname>")
def api_recommend_file_get(fname):
    if not fname.endswith(".md") or "/" in fname:
        abort(400)
    path = os.path.join(RECS_DIR, fname)
    if not os.path.exists(path):
        abort(404)
    with open(path, encoding="utf-8") as f:
        return jsonify({"name": fname, "content": f.read()})


# ---------- Quick add from arXiv ID, paper URL, or blog URL ----------

def _import_identifier(ident: str, status: str):
    """Shared logic: dispatches to arXiv or blog fetcher and writes to DB."""
    if not ident:
        return jsonify({"error": "identifier required"}), 400
    try:
        paper = recommender.fetch_paper_from_url(ident)
    except recommender.ArxivFetchError as e:
        # Upstream is rate-limiting / down — tell the client it's worth retrying.
        return jsonify({"error": str(e), "retryable": True}), 503
    except Exception as e:
        return jsonify({"error": f"fetch failed: {e}"}), 500
    if not paper:
        return jsonify({"error": "not found"}), 404
    paper["status"] = status or "to_read"
    pid = db.add_paper(paper)
    return jsonify({"id": pid, "paper": paper})


@app.post("/api/papers/import_url")
def api_import_url():
    data = request.get_json(force=True)
    return _import_identifier(
        (data.get("identifier") or data.get("url") or "").strip(),
        data.get("status", "to_read"),
    )


# Back-compat alias — older clients / bookmarks may still hit this path.
@app.post("/api/papers/import_arxiv")
def api_import_arxiv():
    data = request.get_json(force=True)
    return _import_identifier(
        (data.get("identifier") or "").strip(),
        data.get("status", "to_read"),
    )


if __name__ == "__main__":
    db.init_db()
    port = int(os.environ.get("PORT", 5050))
    print(f"\n  Paper Reading System running at http://localhost:{port}\n")
    app.run(host="127.0.0.1", port=port, debug=False)
