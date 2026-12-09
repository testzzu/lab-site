"""
Sync publications from Google Scholar (via SerpAPI) to data/publications.yaml.

Uses the google_scholar_author endpoint with Ying Bi's author ID to fetch
the complete publication list from her verified Google Scholar profile.
Optionally uses DeepSeek API to infer paper categories.
Papers matching the blocklist in scripts/exclusions.yaml are never imported.

Requirements:
    pip install requests pyyaml

Environment variables:
    SERPAPI_API_KEY     - SerpAPI key for Google Scholar (required)
    DEEPSEEK_API_KEY    - DeepSeek API key for category inference (optional)

Usage:
    SERPAPI_API_KEY=xxx python scripts/sync_publications.py
"""

import json
import os
import re
import sys
import difflib
from pathlib import Path

import requests
import yaml


def _load_env_file():
    """Load .env file from project root if it exists (no third-party dependency)."""
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if not env_file.exists():
        return
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_env_file()

SERPAPI_API_KEY = os.environ.get("SERPAPI_API_KEY")
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY")
DEEPSEEK_MODEL = "deepseek-v4-flash"
AUTHOR_ID = "WI2ykPAAAAAJ"
PUBLICATIONS_FILE = Path("data/publications.yaml")
NUM_PER_PAGE = 100

# Manual exclusion rules (scripts/exclusions.yaml): the Google Scholar profile
# contains papers merged in from other researchers sharing the same initials,
# and they cannot be removed on the Scholar side. The rules file is the single
# source of truth; the sync refuses to run without it.
EXCLUSIONS_FILE = Path(__file__).resolve().parent / "exclusions.yaml"

CATEGORY_OPTIONS = ["专著/书籍", "综述论文", "期刊论文", "会议论文", "不相关"]

CLASSIFY_PROMPT = """For each paper below, determine its category and generate 1-3 concise Chinese tags summarizing key topics/methods. Reply with a JSON array of objects, one per paper, in the same order.

Categories:
- "期刊论文": journal article (IEEE Trans, Elsevier, Springer journal, etc.)
- "会议论文": conference paper (CEC, GECCO, IVCNZ, SSCI, proceedings, etc.)
- "综述论文": survey / review paper (title mentions "survey", "review", "综述")
- "专著/书籍": book or monograph
- "不相关": NOT this author's research output. Use this when the topic is clearly outside evolutionary computation, machine learning, computer vision, and their applications (e.g., law, economics, finance, management, humanities, social sciences), or when the paper clearly belongs to a different researcher merged into the profile by mistake.

Tag rules:
- 1-3 Chinese tags per paper, short and specific (e.g., "遗传规划", "图像分类", "特征学习", "遥感", "故障诊断")
- Use terminology from the paper title/venue
- Do NOT include generic terms like "人工智能" or "机器学习" unless the paper is specifically about those topics
- For "不相关" papers, return an empty tag list

Return format: [{"category": "...", "tags": ["tag1", "tag2", "tag3"]}, ...]

Papers to classify:"""


def fetch_all_articles():
    """Fetch all articles from SerpAPI google_scholar_author with pagination."""
    articles = []
    start = 0
    page = 1

    while True:
        params = {
            "engine": "google_scholar_author",
            "author_id": AUTHOR_ID,
            "hl": "en",
            "api_key": SERPAPI_API_KEY,
            "num": NUM_PER_PAGE,
            "start": start,

        }
        resp = requests.get("https://serpapi.com/search.json", params=params)
        resp.raise_for_status()
        data = resp.json()

        batch = data.get("articles", [])
        articles.extend(batch)
        print(f"  Page {page}: {len(batch)} articles (start={start}), total: {len(articles)}")

        if len(batch) == 0:
            break

        pagination = data.get("serpapi_pagination") or data.get("pagination") or {}
        if not pagination.get("next"):
            break

        start += NUM_PER_PAGE
        page += 1

    return articles


def load_existing_pubs():
    """Load existing publications from YAML file."""
    if not PUBLICATIONS_FILE.exists():
        return []
    with open(PUBLICATIONS_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
        return data if data else []


def title_similarity(t1, t2):
    """Calculate similarity ratio between two cleaned titles."""
    t1_clean = t1.lower().strip().rstrip(".")
    t2_clean = t2.lower().strip().rstrip(".")
    return difflib.SequenceMatcher(None, t1_clean, t2_clean).ratio()


def _normalize_title(title):
    """Normalize a title for comparison: lowercase, collapse whitespace, drop trailing period."""
    return " ".join((title or "").lower().split()).rstrip(".")


def load_exclusions():
    """Load exclusion rules. Fail loudly when missing: they block misattributed
    papers that cannot be removed on the Scholar side, so syncing without them
    would let those papers back in."""
    if not EXCLUSIONS_FILE.exists():
        print(f"Error: exclusion rules not found at {EXCLUSIONS_FILE}")
        print("Refusing to sync without them (they block papers misattributed to this profile).")
        sys.exit(1)
    with open(EXCLUSIONS_FILE, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    titles = [t for t in (data.get("titles") or []) if str(t).strip()]
    keywords = [k for k in (data.get("keywords") or []) if str(k).strip()]
    return {"titles": titles, "keywords": keywords}


def match_exclusion(article, exclusions):
    """Return a human-readable description of the matched rule, or None."""
    new_title = _normalize_title(article.get("title", ""))
    if not new_title:
        return None
    for t in exclusions["titles"]:
        if _normalize_title(str(t)) == new_title:
            return f"title rule ({str(t)[:60]}...)"
    blob = new_title + " " + _normalize_title(article.get("publication", ""))
    for kw in exclusions["keywords"]:
        if re.search(rf"\b{re.escape(str(kw).lower())}\b", blob):
            return f"keyword '{kw}'"
    return None


def is_duplicate(article, existing_pubs):
    """Check if article already exists by title similarity."""
    new_title = article.get("title", "")
    if not new_title:
        return True
    for pub in existing_pubs:
        existing_title = pub.get("title", "")
        if not existing_title:
            continue
        if title_similarity(new_title, existing_title) > 0.85:
            return True
    return False


def map_article_to_pub(article):
    """Map a SerpAPI author article to the YAML publication format."""
    title = article.get("title", "")

    authors_raw = article.get("authors", "")
    if isinstance(authors_raw, str):
        authors = [a.strip() for a in authors_raw.split(",") if a.strip()]
    elif isinstance(authors_raw, list):
        authors = authors_raw
    else:
        authors = []

    year_str = article.get("year", "")
    try:
        year = int(str(year_str))
    except (ValueError, TypeError):
        year = 0

    return {
        "authors": authors,
        "title": title,
        "publication": article.get("publication", ""),
        "year": year,
        "doi": "",
        "url_custom": article.get("link", ""),
        "url_pdf": article.get("link", ""),
        "url_code": "",
        "category": "期刊论文",
        "tags": [],
    }


def _call_deepseek(prompt):
    """Single DeepSeek API call. Returns response content string."""
    resp = requests.post(
        "https://api.deepseek.com/chat/completions",
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": DEEPSEEK_MODEL,
            "messages": [
                {"role": "system", "content": "You are a precise academic paper classifier. Only output valid JSON array of strings."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.0,
        },
        timeout=120,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def infer_metadata(papers):
    """Use DeepSeek API to batch-infer category and tags for each paper. Falls back to heuristic if unavailable.
    Returns (categories, tags) tuple: two parallel lists.
    """
    if not DEEPSEEK_API_KEY:
        print("  DEEPSEEK_API_KEY not set, using heuristic fallback.")
        cats, _ = _heuristic_classify(papers)
        return cats, [[] for _ in papers]

    BATCH_SIZE = 15
    all_categories = []
    all_tags = []

    for batch_start in range(0, len(papers), BATCH_SIZE):
        batch = papers[batch_start:batch_start + BATCH_SIZE]
        lines = []
        for i, pub in enumerate(batch):
            lines.append(f"{batch_start + i + 1}. Title: \"{pub['title']}\"\n   Venue: {pub['publication']}")
        prompt = CLASSIFY_PROMPT + "\n\n" + "\n".join(lines)

        try:
            content = _call_deepseek(prompt)
            if content.startswith("```"):
                content = content.split("\n", 1)[1]
                if content.endswith("```"):
                    content = content[:-3]
            items = json.loads(content)

            if isinstance(items, list) and len(items) == len(batch):
                valid_cats = set(CATEGORY_OPTIONS)
                for item in items:
                    cat = item.get("category", "") if isinstance(item, dict) else ""
                    tags = item.get("tags", []) if isinstance(item, dict) else []
                    all_categories.append(cat if cat in valid_cats else "期刊论文")
                    all_tags.append(tags[:3] if isinstance(tags, list) else [])
                print(f"  LLM batch {batch_start // BATCH_SIZE + 1}: {len(batch)} papers classified.")
                continue
            else:
                raise ValueError(f"Expected {len(batch)} items, got {type(items)}")

        except Exception as e:
            print(f"  LLM batch {batch_start // BATCH_SIZE + 1} failed ({e}), using heuristic.")
            cats, tags = _heuristic_classify(batch)
            all_categories.extend(cats)
            all_tags.extend(tags)

    return all_categories, all_tags


def _heuristic_classify(papers):
    """Rule-based category and tag inference as fallback."""
    categories = []
    tags_list = []
    for pub in papers:
        title_lower = pub["title"].lower()
        venue_lower = pub["publication"].lower() if pub["publication"] else ""

        if any(kw in title_lower for kw in ["survey", "review", "综述"]):
            categories.append("综述论文")
        elif venue_lower:
            conf_kw = ["conference", "proceedings", "cec", "gecco", "ivcnz", "ssci",
                       "symposium", "workshop", "congress", "iceaai"]
            if any(kw in venue_lower for kw in conf_kw):
                categories.append("会议论文")
            else:
                categories.append("期刊论文")
        else:
            categories.append("期刊论文")
        tags_list.append([])

    return categories, tags_list


def _yaml_str(val):
    """Format a Python value as a YAML string (always quoted for strings)."""
    if isinstance(val, str):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return str(val)


def _format_list(items):
    """Format a list as YAML flow style with quotes: ["a", "b"]."""
    if not items:
        return "[]"
    parts = [_yaml_str(item) for item in items]
    return "[" + ", ".join(parts) + "]"


def _format_pub(pub):
    """Format a single publication entry in the exact required YAML style."""
    lines = []
    lines.append(f"- authors: {_format_list(pub.get('authors', []))}")
    lines.append(f"  title: {_yaml_str(pub.get('title', ''))}")
    lines.append(f"  publication: {_yaml_str(pub.get('publication', ''))}")
    lines.append(f"  year: {pub.get('year', 0)}")
    lines.append(f"  doi: {_yaml_str(pub.get('doi', ''))}")
    lines.append(f"  url_custom: {_yaml_str(pub.get('url_custom', ''))}")
    lines.append(f"  url_pdf: {_yaml_str(pub.get('url_pdf', ''))}")
    lines.append(f"  url_code: {_yaml_str(pub.get('url_code', ''))}")
    lines.append(f"  category: {_yaml_str(pub.get('category', '期刊论文'))}")
    lines.append(f"  tags: {_format_list(pub.get('tags', []))}")
    return "\n".join(lines)


def append_new_pubs(new_papers):
    """Append new publications to the end of the YAML file without touching existing content."""
    with open(PUBLICATIONS_FILE, "r", encoding="utf-8") as f:
        content = f.read()

    if not content.endswith("\n"):
        content += "\n"

    for pub in new_papers:
        content += "\n" + _format_pub(pub) + "\n"

    with open(PUBLICATIONS_FILE, "w", encoding="utf-8") as f:
        f.write(content)


def main():
    if not SERPAPI_API_KEY:
        print("Error: SERPAPI_API_KEY environment variable not set.")
        print("Usage: SERPAPI_API_KEY=xxx [DEEPSEEK_API_KEY=xxx] python scripts/sync_publications.py")
        sys.exit(1)

    print("Fetching articles from Google Scholar (SerpAPI)...")

    exclusions = load_exclusions()
    print(f"Exclusion rules loaded: {len(exclusions['titles'])} title(s), {len(exclusions['keywords'])} keyword(s)")

    articles = fetch_all_articles()
    print(f"Total articles fetched: {len(articles)}\n")

    print("Loading existing publications...")
    existing_pubs = load_existing_pubs()
    print(f"Existing publications: {len(existing_pubs)}\n")

    if not articles:
        print("No articles fetched. Check API key and author ID.")
        sys.exit(1)

    # Collect new papers
    new_papers = []
    skipped = 0
    for article in articles:
        reason = match_exclusion(article, exclusions)
        if reason:
            skipped += 1
            print(f"  Skipped (excluded via {reason}): {article.get('title', '')[:70]}")
            continue
        if is_duplicate(article, existing_pubs):
            continue
        pub = map_article_to_pub(article)
        new_papers.append(pub)
        existing_pubs.append(pub)

    if skipped:
        print(f"\n{skipped} article(s) skipped by exclusion rules.")

    if not new_papers:
        print("No new publications found. Data is up to date.")
        return

    # Infer categories and tags for new papers
    print(f"Inferring categories and tags for {len(new_papers)} new papers...")
    categories, tags_list = infer_metadata(new_papers)
    for pub, cat, tags in zip(new_papers, categories, tags_list):
        pub["category"] = cat
        pub["tags"] = tags
        tags_str = ", ".join(tags) if tags else "—"
        title_short = pub["title"][:80] + ("..." if len(pub["title"]) > 80 else "")
        print(f"  [{pub['year']}] [{cat}] [{tags_str}] {title_short}")

    # Drop papers the classifier flagged as not belonging to this author/lab.
    # They are NOT recorded anywhere, so a wrongly rejected paper is simply
    # re-fetched and re-classified on the next sync run instead of being lost.
    accepted = [p for p in new_papers if p["category"] != "不相关"]
    rejected = [p for p in new_papers if p["category"] == "不相关"]
    if rejected:
        print(f"\n{len(rejected)} paper(s) marked 不相关 by the classifier and skipped:")
        for pub in rejected:
            print(f"  - [{pub['year']}] {pub['title'][:80]}")

    if not accepted:
        print("\nNothing to add after filtering 不相关 papers.")
        return

    print(f"\n{len(accepted)} new publications added. Appending to {PUBLICATIONS_FILE}...")
    append_new_pubs(accepted)
    print("Done.")


if __name__ == "__main__":
    main()
