#!/usr/bin/env python3
import os
import sys
import re
import json
import html
import time
import subprocess
from datetime import datetime
from gemini_pool import ModelPool, QuotaExhausted
from textutil import make_summary, yaml_quote
from photos import describe_source_photos, source_photo_section
from state import atomic_write
import videos as yt

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_DIR = os.path.join(PROJECT_ROOT, "04_Ingestion_Queue")
TIMELINE_DIR = os.path.join(PROJECT_ROOT, "content", "01_Timeline")
ANGLES_DIR = os.path.join(PROJECT_ROOT, "content", "03_Angles")
UNVERIFIED_DIR = os.path.join(PROJECT_ROOT, "content", "04_Unverified")

GEMINI_PROMPT = """You are a Hong Kong history researcher. Analyze this source text and respond with ONLY a JSON object.

SOURCE TEXT:
{content}

SOURCE URL: {url}
PUBLICATION DATE: {pub_date}

Return exactly this JSON structure:
{{
    "title": "Concise title max 10 words describing the historical topic or event",
    "narrative": "150-350 words of markdown in encyclopedic third-person past tense, as full paragraphs. Report everything of historical value in the source (names, dates, places, numbers, what happened and why). Start directly with the historical content. Use **bold** for key names and dates. Attribute claims to their source. No preamble. If the source is only a short teaser, write only what it actually says.",
    "context": "2-4 sentences of general historical background that helps a reader place this in Hong Kong history, from your own knowledge. Empty string if not relevant.",
    "historical_date": "When the described event happened (not when published). YYYY-MM-DD if specific date known, YYYY if only year known, YYYY/YYYY for a range like 1941/1945, empty string if cannot determine.",
    "year_tags": ["1941", "1942"],
    "tags": ["lowercase-hyphenated-topic", "max-6-tags"],
    "confidence": "high if academic/archive/official source, medium if journalism/blog, low if speculative or unclear",
    "category": "Timeline if this is about a specific historical event or period | Angles if this is analysis, photos, or a perspective piece | Unverified if off-topic or insufficient historical content"
}}

Tag rules: lowercase-hyphenated (e.g. wwii, handover-1997, colonial-administration, japanese-occupation).
Year tags: include all years prominently mentioned as plain strings like "1841", "1997".
If the source has no real historical content, set category to Unverified."""


def setup_dirs():
    for d in [TIMELINE_DIR, ANGLES_DIR, UNVERIFIED_DIR]:
        os.makedirs(d, exist_ok=True)


def strip_html(text):
    text = html.unescape(text)
    text = re.sub(r'<script[^>]*>.*?</script>', ' ', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<style[^>]*>.*?</style>', ' ', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def parse_header(content):
    """Extract source_url, feed, pub_date, title from the plain-text header written by fetch_sources.py."""
    meta = {}
    for line in content.splitlines():
        for key in ("source_url", "feed", "pub_date", "title", "videos", "images", "replaces"):
            if line.startswith(f"{key}:"):
                meta[key] = line[len(key) + 1:].strip()
    return meta


def normalize_date(d):
    if not d:
        return ""
    if re.match(r'^\d{4}-\d{2}-\d{2}$', d):
        return d
    if re.match(r'^\d{4}$', d):
        return f"{d}-01-01"
    m = re.match(r'^(\d{4})/\d{4}$', d)
    if m:
        return f"{m.group(1)}-01-01"
    return ""


def make_slug(text, max_len=80):
    slug = text.lower()
    slug = re.sub(r'[^\w\s-]', '', slug)
    slug = re.sub(r'[\s_]+', '-', slug)
    slug = slug.strip('-')[:max_len]
    return slug or "article"


PHOTO_CREDITS = {
    "Historical_Photos_HK": "Historical Photographs of Hong Kong (University of Bristol) and the donating families",
    "Gwulo_Old_HK": "their Gwulo contributors",
}
MAX_VIDEOS = 2
VIDEO_PROMPT = """Watch this video. It is linked from a Hong Kong history post titled "{title}".
Report what the video itself says and shows, so a reader who cannot watch it gets the same facts
and viewpoints. Do not add outside knowledge; if something is unclear in the video, say so.

Respond with ONLY this JSON:
{{"speaker": "Who presents it (name and role) if stated, else empty",
  "language": "Main spoken language",
  "summary": "200-400 words of markdown in English, third person, attributing claims to the speaker. Use **bold** for key names and dates.",
  "key_points": [{{"time": "mm:ss", "point": "One fact, claim, source or viewpoint stated at that moment"}}],
  "people": ["Name (中文名 if given)"],
  "years": ["1979"]}}"""


def is_video_budget_stop(exc):
    """True when a QuotaExhausted came from the 'video' role (the pool words it "No budget left for role 'video'")."""
    return "role 'video'" in str(exc)


class VideoProcessingFailed(Exception):
    """A video summary endpoint returned an unusable shape/content."""


class VideoUnavailable(Exception):
    """Final video failure; post stays queued. outcome: video_processing_failed|video_quarantined."""
    def __init__(self, vid, outcome, cause=None):
        super().__init__(f"video {vid}: {outcome}")
        self.vid, self.outcome, self.cause = vid, outcome, cause


class VideoQuotaBlocked(Exception):
    def __init__(self, vid):
        super().__init__(f"video {vid}: video_quota_blocked")
        self.vid = vid


class ClassificationFailed(RuntimeError):
    pass


class SlugCollision(Exception):
    pass


class StateReadFailed(Exception):
    """Existing videos state unreadable/malformed: fail closed, never reset attempts."""


def _validate_video_summary(data, stats=None):
    """Dict with non-empty str summary; singleton [dict] unwrapped only here."""
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict):
        data = data[0]
        if not (isinstance(data.get("summary"), str) and data["summary"].strip()):
            raise VideoProcessingFailed("unwrapped video summary missing summary")
        print("WARNING: video summary returned singleton list; unwrapped")
        if stats is not None:
            stats["shape_unwrapped"] = stats.get("shape_unwrapped", 0) + 1
        data = dict(data, _shape_unwrapped=True)
    if not isinstance(data, dict):
        raise VideoProcessingFailed(f"video summary not a dict: {type(data).__name__}")
    if not (isinstance(data.get("summary"), str) and data["summary"].strip()):
        raise VideoProcessingFailed("video summary missing non-empty summary")
    kp = data.get("key_points")
    data = dict(data)
    data["key_points"] = [k for k in kp if isinstance(k, dict)] if isinstance(kp, list) else []
    return data


def _validate_compare(cmp):
    if not isinstance(cmp, dict):
        raise VideoProcessingFailed("compare not a dict")
    cmp = dict(cmp)
    for key in ("visual_only", "corrections"):
        v = cmp.get(key)
        cmp[key] = [x for x in v if isinstance(x, dict)] if key == "visual_only" and isinstance(v, list) else (v if isinstance(v, list) else [])
    return cmp


def _validate_classify(analysis):
    if not isinstance(analysis, dict):
        raise ClassificationFailed(f"classify not a dict: {type(analysis).__name__}")
    if not (isinstance(analysis.get("title"), str) and analysis["title"].strip()):
        raise ClassificationFailed("classify missing title")
    if not (isinstance(analysis.get("narrative"), str) and analysis["narrative"].strip()):
        raise ClassificationFailed("classify missing narrative")
    if analysis.get("category") not in ("Timeline", "Angles", "Unverified"):
        raise ClassificationFailed(f"classify bad category: {analysis.get('category')!r}")
    return analysis


def _video_attempts(vid):
    import state as _state
    if not os.path.exists(_state.path("videos")):
        return 0  # missing state: init empty is fine
    try:
        data = _state.load("videos")
    except Exception as e:
        raise StateReadFailed(f"videos state unreadable/malformed: {type(e).__name__}: {e}") from e
    if not isinstance(data, dict):
        raise StateReadFailed("videos state is not a JSON object")
    rec = data.get(vid) or {}
    if not isinstance(rec, dict):
        raise StateReadFailed(f"videos state record for {vid} is not an object")
    try:
        return int(rec.get("attempts") or 0)
    except (TypeError, ValueError) as e:
        raise StateReadFailed(f"videos attempts for {vid} malformed") from e


def summarize_videos(pool, video_ids, title, stats=None):
    """Subtitles first; AI watches only to compare or as fallback. Final failure raises
    VideoUnavailable/VideoQuotaBlocked so the post stays queued (never publish without video)."""
    out = []
    for vid in video_ids[:MAX_VIDEOS]:
        url = f"https://www.youtube.com/watch?v={vid}"
        attempts = _video_attempts(vid)
        if attempts >= 3:
            yt.record(vid, outcome="video_quarantined", attempts=attempts,
                      last_attempt=datetime.now().strftime("%Y-%m-%d"))
            raise VideoUnavailable(vid, "video_quarantined")
        tr = yt.fetch_transcript(vid)
        data = None
        model = None
        last_error = None
        if tr.get("segments"):
            try:
                raw, model, _ = pool.generate_json("video_text", yt.TRANSCRIPT_PROMPT.format(
                    title=title, kind=tr["kind"], lang=tr["lang"], text=yt.transcript_text(tr["segments"])))
                data = _validate_video_summary(raw, stats)
                data.update(source="subtitles", subtitles=f"{tr['kind']}, {tr['lang']}")
                print(f"  video {vid} summarised from its subtitles ({tr['kind']}, {tr['lang']}; {model})")
            except Exception as e:  # incl. QuotaExhausted video_text: degrade to watched
                print(f"  video {vid} subtitles could not be summarised: {str(e)[:120]}")
                last_error, data = e, None
        if data and pool.total_remaining("video") > 0:
            try:
                cmp, cmodel, _ = pool.generate_json("video", yt.COMPARE_PROMPT.format(
                    title=title, summary=data.get("summary", "")), media=[url])
                cmp = _validate_compare(cmp)
                data.update(compare=cmp, compare_model=cmodel)
                print(f"  video {vid} also watched ({cmodel}): subtitles enough = {cmp.get('subtitles_enough')}")
            except Exception as e:  # compare invalid/quota: lose comparison only, subtitle stands
                print(f"  video {vid} could not be watched for comparison: {str(e)[:120]}")
        if not data:
            try:
                raw, model, _ = pool.generate_json("video", VIDEO_PROMPT.format(title=title), media=[url])
                data = _validate_video_summary(raw, stats)
            except QuotaExhausted:
                yt.record(vid, outcome="video_quota_blocked", attempts=attempts,
                          subtitles=None, subtitles_error=tr.get("error"), summarised=False)
                raise VideoQuotaBlocked(vid)
            except Exception as e:
                yt.record(vid, outcome="video_processing_failed", attempts=attempts + 1,
                          last_error=type(e).__name__,
                          last_attempt=datetime.now().strftime("%Y-%m-%d"),
                          subtitles=None, subtitles_error=tr.get("error"), summarised=False)
                raise VideoUnavailable(vid, "video_processing_failed", e)
            data.update(source="watched")
            print(f"  video {vid} summarised by watching it ({model}; subtitles: {tr.get('error')})")
        unwrapped = bool(data.pop("_shape_unwrapped", False))
        data.update(id=vid, url=url, model=model)
        cmp = data.get("compare") or {}
        yt.record(vid, outcome="video_ok", attempts=0,
                  subtitles=data.get("subtitles"), subtitles_error=tr.get("error"), summarised=True,
                  **({"shape_unwrapped": True} if unwrapped else {}),
                  **({"subtitles_enough": bool(cmp.get("subtitles_enough")),
                      "visual_only": len(cmp.get("visual_only") or [])} if cmp else {}))
        out.append(data)
    return out

def seconds(stamp):
    parts = [int(p) for p in re.findall(r"\d+", str(stamp))][-3:]
    total = 0
    for p in parts:
        total = total * 60 + p
    return total


def _stamp_link(vid, stamp):
    return f"[{stamp}](https://youtu.be/{vid}?t={seconds(stamp)})"


def video_section(videos):
    lines = []
    for v in videos:
        if v.get("source") == "subtitles":
            how = f"AI summary by {v['model']} of the video's own subtitles ({v['subtitles']}), not a full transcript"
        else:
            how = f"AI summary by {v['model']} from watching the video, not a transcript"
        lines += ["## Video", "", f"![]({v['url']})", "", f"> [!info] What the video says ({how})", ""]
        if v.get("speaker"):
            lines += [f"**Presenter:** {v['speaker']}" + (f" · **Language:** {v['language']}" if v.get("language") else ""), ""]
        lines += [v.get("summary", "").strip(), ""]
        points = [k for k in v.get("key_points", []) if isinstance(k, dict) and k.get("point")]
        if points:
            lines += ["### Key points", ""]
            lines += [f"- {_stamp_link(v['id'], k.get('time', ''))} {k['point']}" for k in points]
            lines.append("")
        cmp = v.get("compare") or {}
        shown = [x for x in cmp.get("visual_only") or [] if isinstance(x, dict) and x.get("what")]
        fixes = [c for c in cmp.get("corrections") or [] if c]
        if cmp:
            lines += ["### What the video shows beyond its words", "",
                      f"> [!note] {v['compare_model']} watched the video and compared it with the subtitle summary: "
                      f"{cmp.get('why', '')}".rstrip(), ""]
            lines += [f"- {_stamp_link(v['id'], x.get('time', ''))} {x['what']}" for x in shown]
            lines += [f"- Correction: {c}" for c in fixes]
            if not shown and not fixes:
                lines.append("- Nothing beyond what the subtitles say.")
            lines.append("")
    return lines


def call_gemini(pool, content, url, pub_date):
    prompt = GEMINI_PROMPT.format(
        content=strip_html(content)[:6000],
        url=url,
        pub_date=pub_date
    )
    analysis = pool.generate_json("classify", prompt)[0]
    return analysis


def dest_path(category, slug):
    base = f"{slug}.md"
    if category == "Timeline":
        d = TIMELINE_DIR
    elif category == "Angles":
        d = ANGLES_DIR
    else:
        d = UNVERIFIED_DIR
    return os.path.join(d, base)


def _normalise_url(u):
    return (u or "").strip().rstrip("/").lower()


def _existing_slug_path(slug):
    for d in (TIMELINE_DIR, ANGLES_DIR, UNVERIFIED_DIR):
        path = os.path.join(d, f"{slug}.md")
        if os.path.exists(path):
            return path
    return None


def _page_source_url(path):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f.read(4000).splitlines():
                if line.startswith("source_url:"):
                    return line.split(":", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def analyze_and_route(pool, filepath, stats=None):
    with open(filepath, 'r', encoding='utf-8') as f:
        raw = f.read()

    meta = parse_header(raw)
    url = meta.get("source_url", "")
    pub_date = meta.get("pub_date", "")
    feed_name = meta.get("feed", "")

    # Body is everything after the blank line following headers
    body_start = raw.find("\n\n")
    body = raw[body_start:].strip() if body_start != -1 else raw

    video_ids = [v for v in meta.get("videos", "").split(",") if v]
    videos = summarize_videos(pool, video_ids, meta.get("title", ""), stats) if video_ids else []
    if videos:
        # Let the article be written from what the video says, not just the post's blurb.
        # Put it first so the 6,000-character input cap never cuts it off.
        body = ("VIDEO CONTENT (AI summary of the linked video):\n" + "\n\n".join(
            v.get("summary", "") for v in videos) + "\n\nPOST TEXT:\n" + body)

    image_urls = meta.get("images", "").split()
    photos = describe_source_photos(pool, image_urls, meta.get("title", ""), url) if image_urls else []
    if photos:
        body += "\n\nPHOTOS IN THE POST (AI descriptions):\n" + "\n".join(
            f"- {p.get('caption', '')}: {p.get('shows', '')} (date clues: {p.get('date_estimate', '')})" for p in photos)

    try:
        analysis = _validate_classify(call_gemini(pool, body, url, pub_date))
    except QuotaExhausted:
        raise  # leave the file queued for the next run
    except Exception as e:
        print(f"LLM failed for {os.path.basename(filepath)}: {e}; leaving it queued for retry")
        raise ClassificationFailed(
            f"Classification failed for {os.path.basename(filepath)}; source remains queued") from e

    title = analysis.get("title", meta.get("title", "Untitled"))
    narrative = analysis.get("narrative", "")
    historical_date = normalize_date(analysis.get("historical_date", ""))
    year_tags = analysis.get("year_tags", [])
    topic_tags = analysis.get("tags", [])
    all_tags = sorted({str(t) for t in (topic_tags if isinstance(topic_tags, list) else []) + (year_tags if isinstance(year_tags, list) else [])})
    confidence = analysis.get("confidence", "low")
    category = analysis.get("category", "Unverified")
    slug = make_slug(title)
    existing = _existing_slug_path(slug)
    if existing:
        if _normalise_url(_page_source_url(existing)) == _normalise_url(url) and url:
            os.remove(filepath)
            print(f"already published: {slug} ({url}); queue removed, no duplicate")
            return "already_published"
        raise SlugCollision(f"slug {slug} exists with different source_url; queued, no hash-suffix")
    output_path = dest_path(category, slug)

    tags_yaml = "[" + ", ".join(f'"{t}"' for t in all_tags) + "]"
    lines = [
        "---",
        f"title: {yaml_quote(title)}",
    ]
    if historical_date:
        lines.append(f"date: {historical_date}")
    lines += [
        f"tags: {tags_yaml}",
        f"summary: {yaml_quote(make_summary(narrative))}",
        f"description: {yaml_quote(make_summary(narrative))}",
        "confidence: ai-draft",
        f"source_confidence: {confidence}",
        "origin: ai",
        "verification_status: unverified",
        f"source_feed: {feed_name}",
        f'source_url: "{url}"',
        f"ingested: {datetime.now().strftime('%Y-%m-%d')}",
        "---",
        "",
        "> [!warning] AI draft — research hypothesis",
        "> AI-generated summary from a discovered source. It has not been independently verified against inspectable historical evidence; treat it as a research lead, not established history.",
        "",
        narrative,
        "",
    ]
    context = analysis.get("context", "").strip() if isinstance(analysis.get("context"), str) else ""
    if context:
        lines += ["## Historical context", "", "> [!note] General background (AI, not from the source)", "", context, ""]
    lines += video_section(videos)
    lines += source_photo_section(photos, url, PHOTO_CREDITS.get(feed_name, "the original post's owners"))
    lines += [
        f"> Source: [{feed_name}]({url})",
    ]
    output = "\n".join(lines)

    atomic_write(output_path, output + "\n")

    os.remove(filepath)
    # A re-queued page (repair_content.py) is only removed once its replacement exists.
    old = meta.get("replaces")
    if old:
        old_path = os.path.join(PROJECT_ROOT, old)
        if os.path.exists(old_path) and os.path.abspath(old_path) != os.path.abspath(output_path):
            os.remove(old_path)
    print(f"[{category}] {title[:60]} → {os.path.basename(output_path)}")
    return "processed"


def run_git_commit():
    try:
        # The queue is tracked too, so files left over when quota runs out
        # survive to the next CI run instead of vanishing with the runner.
        paths = ["content/", "scripts/seen_urls.json", "scripts/quota_state.json", "04_Ingestion_Queue/",
                 "scripts/state/videos.json"]
        subprocess.run(
            ["git", "add", "-A", "--"] + [p for p in paths if os.path.exists(os.path.join(PROJECT_ROOT, p))],
            cwd=PROJECT_ROOT, check=True
        )
        result = subprocess.run(
            ["git", "diff", "--cached", "--quiet"],
            cwd=PROJECT_ROOT
        )
        if result.returncode == 0:
            print("Nothing new to commit.")
            return
        msg = f"auto(ingestion+ai-batch): synced {datetime.now().strftime('%Y-%m-%d %H:%M')} history data"
        subprocess.run(["git", "commit", "-m", msg], cwd=PROJECT_ROOT, check=True)
        subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main"], cwd=PROJECT_ROOT, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=PROJECT_ROOT, check=True)
        print("Git push completed.")
    except subprocess.CalledProcessError as e:
        print(f"Git operation failed: {e}")
        # Do not report the ingestion step as successful when generated pages or queue
        # state may not have reached the canonical data repository.
        raise RuntimeError("Git operation failed; ingestion changes may not have been persisted") from e


def process_queue(pool, files, deadline, stats=None):
    """Classify queued files with per-file isolation. Returns compatible
    (processed, video_quota_blocked, budget_stop); full counts in stats dict if given:
    processed, video_quota_blocked, video_failed, video_quarantined, failed_skipped,
    shape_unwrapped, remaining, quarantined_ids."""
    if stats is None:
        stats = {}
    for k in ("processed", "processed_new", "already_published", "video_quota_blocked", "video_failed",
              "video_quarantined", "failed_skipped", "shape_unwrapped", "remaining", "remaining_queue",
              "not_started_budget", "not_started_deadline", "failed_queued", "state_read_failed"):
        stats.setdefault(k, 0)
    stats.setdefault("quarantined_ids", [])
    budget_stop = None
    for i, f in enumerate(files):
        if time.time() > deadline:
            print("Time budget used; remaining files stay queued for the next run.")
            stats["remaining"] += len(files) - i
            stats["not_started_deadline"] += len(files) - i
            break
        try:
            result = analyze_and_route(pool, os.path.join(QUEUE_DIR, f), stats)
        except StateReadFailed as e:
            stats["state_read_failed"] += 1
            stats["failed_queued"] += 1
            print(f"Skipping {f} (state-read failure, fail closed, stays queued): {e}")
            continue
        except VideoQuotaBlocked as e:
            stats["video_quota_blocked"] += 1
            stats["failed_queued"] += 1
            print(f"Skipping {f} (video quota; stays queued): {e}")
            continue
        except VideoUnavailable as e:
            if e.outcome == "video_quarantined":
                stats["video_quarantined"] += 1
                stats["quarantined_ids"].append(e.vid)
            else:
                stats["video_failed"] += 1
            stats["failed_queued"] += 1
            print(f"Skipping {f} ({e.outcome}; stays queued): {e}")
            continue
        except QuotaExhausted as e:
            if is_video_budget_stop(e):
                stats["video_quota_blocked"] += 1
                stats["failed_queued"] += 1
                print(f"Skipping {f} for now (needs a video model; it stays queued): {e}")
                continue
            print(f"Stopping early, remaining files stay queued: {e}")
            budget_stop = e
            stats["remaining"] += len(files) - i
            stats["not_started_budget"] += len(files) - i
            break
        except (ClassificationFailed, SlugCollision) as e:
            stats["failed_skipped"] += 1
            stats["failed_queued"] += 1
            print(f"Skipping {f} (queued for retry): {e}")
            continue
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as e:
            stats["failed_skipped"] += 1
            stats["failed_queued"] += 1
            print(f"Skipping {f} (unexpected {type(e).__name__}: {e}; stays queued)")
            continue
        run_git_commit()  # failure propagates immediately, never swallowed
        stats["processed"] += 1
        if result == "already_published":
            stats["already_published"] += 1
        else:
            stats["processed_new"] += 1
    stats["remaining_queue"] = sum(
        1 for f in files if os.path.exists(os.path.join(QUEUE_DIR, f)))
    return stats["processed"], stats["video_quota_blocked"], budget_stop

if __name__ == "__main__":
    setup_dirs()
    files = [
        f for f in os.listdir(QUEUE_DIR)
        if os.path.isfile(os.path.join(QUEUE_DIR, f))
        and (f.endswith(".md") or f.endswith(".txt"))
    ]
    if not files:
        print("No files to process.")
    else:
        print(f"Processing {len(files)} files...")
        pool = ModelPool()
        # Leave time for the seeding step (evidence, research import); the rest stays queued.
        deadline = time.time() + float(os.environ.get("INGEST_MINUTES", "20")) * 60
        stats = {}
        processed, video_skipped, budget_stop = process_queue(pool, files, deadline, stats)
        print(f"Quota used today: {pool.summary()}")
        run_git_commit()
        counts = {k: stats.get(k, 0) for k in ("processed", "processed_new", "already_published",
                  "video_quota_blocked", "video_failed", "video_quarantined", "failed_skipped",
                  "shape_unwrapped", "remaining", "remaining_queue", "not_started_budget",
                  "not_started_deadline", "failed_queued", "state_read_failed")}
        print(f"Ingestion counts: {counts} quarantined_ids={stats.get('quarantined_ids', [])}")
        failed = counts["video_failed"] + counts["video_quarantined"] + counts["failed_skipped"]
        if processed == 0 and (budget_stop is not None or video_skipped or failed):
            sys.exit(f"ALL_FAILED: {len(files)} queued files, none processed: {counts} {budget_stop or ''}")
        if failed or video_skipped or budget_stop is not None:
            print(f"PARTIAL_FAILURE: {counts}")  # partial success exits 0
