"""Regression tests for ingestion failure safety."""
import process_ingestion as ingestion


def test_git_persistence_failure_fails_ingestion_step(tmp_path, monkeypatch):
    (tmp_path / "content").mkdir()
    monkeypatch.setattr(ingestion, "PROJECT_ROOT", str(tmp_path))
    calls = []

    def fake_run(args, cwd=None, check=False):
        calls.append(args)
        if args[:3] == ["git", "diff", "--cached"]:
            return type("Result", (), {"returncode": 1})()
        if args[:2] == ["git", "push"]:
            raise ingestion.subprocess.CalledProcessError(1, args)
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(ingestion.subprocess, "run", fake_run)

    try:
        ingestion.run_git_commit()
    except RuntimeError as exc:
        assert "may not have been persisted" in str(exc)
    else:
        raise AssertionError("persistence failure must fail the ingestion step")

    assert any(call[:2] == ["git", "push"] for call in calls)



def test_successful_ingestion_is_still_an_unverified_ai_hypothesis(tmp_path, monkeypatch):
    queue = tmp_path / "queue"
    timeline = tmp_path / "timeline"
    angles = tmp_path / "angles"
    unverified = tmp_path / "unverified"
    for directory in (queue, timeline, angles, unverified):
        directory.mkdir()
    source = queue / "source.md"
    source.write_text(
        "source_url: https://example.org/history\\n"
        "feed: test-feed\\n"
        "pub_date: 2026-10-08\\n"
        "title: Example source\\n\\n"
        "Historical source text.",
        encoding="utf-8",
    )
    monkeypatch.setattr(ingestion, "TIMELINE_DIR", str(timeline))
    monkeypatch.setattr(ingestion, "ANGLES_DIR", str(angles))
    monkeypatch.setattr(ingestion, "UNVERIFIED_DIR", str(unverified))
    monkeypatch.setattr(ingestion, "call_gemini", lambda *args, **kwargs: {
        "title": "Example historical event",
        "narrative": "The source reports an event.",
        "historical_date": "1841",
        "year_tags": ["1841"],
        "tags": ["history"],
        "confidence": "high",
        "category": "Timeline",
        "context": "",
    })

    ingestion.analyze_and_route(object(), str(source))

    pages = list(timeline.glob("*.md"))
    assert len(pages) == 1
    page = pages[0].read_text(encoding="utf-8")
    assert "confidence: ai-draft" in page
    assert "source_confidence: high" in page
    assert "origin: ai" in page
    assert "verification_status: unverified" in page
    assert "> [!warning] AI draft — research hypothesis" in page
    assert "not established history" in page
    assert not source.exists()


def test_classification_failure_keeps_source_queued(tmp_path, monkeypatch):
    queue_file = tmp_path / "queued-source.md"
    queue_file.write_text(
        "source_url: https://example.org/history\n"
        "feed: test-feed\n"
        "pub_date: 2026-10-08\n"
        "title: Example history source\n\n"
        "Historical source text.",
        encoding="utf-8",
    )
    unverified_dir = tmp_path / "unverified"
    unverified_dir.mkdir()
    monkeypatch.setattr(ingestion, "UNVERIFIED_DIR", str(unverified_dir))

    def fail_classification(*args, **kwargs):
        raise ValueError("temporary model failure")

    monkeypatch.setattr(ingestion, "call_gemini", fail_classification)

    try:
        ingestion.analyze_and_route(object(), str(queue_file))
    except RuntimeError as exc:
        assert "source remains queued" in str(exc)
    else:
        raise AssertionError("classification failure should stop processing")

    assert queue_file.exists()
    assert not (unverified_dir / queue_file.name).exists()


# 2026-12-29 (run 52506220600): with no Gemini key the first YouTube post raised QuotaExhausted for the
# 'video' role and ended the run, leaving 44 other queued posts unread.
def test_a_video_only_post_is_skipped_and_the_run_goes_on(monkeypatch):
    seen = []

    def analyze(pool, path, stats=None):
        seen.append(path)
        if path.endswith("video.md"):
            raise ingestion.QuotaExhausted("No budget left for role 'video'. nothing used yet")

    class Pool:
        def summary(self):
            return ""
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    done, skipped, stop = ingestion.process_queue(Pool(), ["video.md", "a.md", "b.md"], 10 ** 12)
    assert (done, skipped, stop) == (2, 1, None)
    assert [p.rsplit("/", 1)[-1] for p in seen] == ["video.md", "a.md", "b.md"]


def test_another_roles_budget_still_stops_the_run(monkeypatch):
    def analyze(pool, path, stats=None):
        raise ingestion.QuotaExhausted("No budget left for role 'classify'. nothing used yet")
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    done, skipped, stop = ingestion.process_queue(object(), ["a.md", "b.md"], 10 ** 12)
    assert (done, skipped) == (0, 0) and "classify" in str(stop)


# --- HKH-20270101-001 shape/isolation ---
import state as _state
import videos as _yt


class _Pool:
    def __init__(self, replies):
        self.replies, self.calls = replies, []
    def total_remaining(self, role):
        return 0
    def generate_json(self, role, prompt, media=None, **k):
        self.calls.append(role)
        r = self.replies[role]
        if isinstance(r, Exception):
            raise r
        return r, "M", []


def _no_subs(monkeypatch):
    monkeypatch.setattr(_yt, "fetch_transcript", lambda vid: {"error": "none"})


def test_singleton_unwrap_counter(monkeypatch):
    _no_subs(monkeypatch)
    stats = {}
    (v,) = ingestion.summarize_videos(_Pool({"video": [{"summary": "S.", "key_points": [{"point": "p"}, "x"]}]}), ["V1"], "T", stats)
    assert v["summary"] == "S." and stats["shape_unwrapped"] == 1
    rec = _state.load("videos")["V1"]
    assert rec["shape_unwrapped"] is True and rec["outcome"] == "video_ok" and rec["attempts"] == 0


def test_bare_list_rejected_queued_next_processed(monkeypatch):
    _no_subs(monkeypatch)
    pool = _Pool({"video": [{"summary": "x"}, {"summary": "y"}]})
    try:
        ingestion.summarize_videos(pool, ["V2"], "T")
        raise AssertionError("bare list must fail")
    except ingestion.VideoUnavailable as e:
        assert e.outcome == "video_processing_failed"
    assert _state.load("videos")["V2"]["attempts"] == 1
    seen = []
    def analyze(pool_, path, stats=None):
        seen.append(path)
        if path.endswith("bad.md"):
            raise ingestion.VideoUnavailable("V2", "video_processing_failed")
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    stats = {}
    done, skipped, stop = ingestion.process_queue(object(), ["bad.md", "ok.md"], 10 ** 12, stats)
    assert done == 1 and stats["video_failed"] == 1 and len(seen) == 2


def test_missing_summary_and_attempts_once(monkeypatch):
    _no_subs(monkeypatch)
    _state.save("videos", {"V3": {"attempts": 1}})
    try:
        ingestion.summarize_videos(_Pool({"video": {"key_points": []}}), ["V3"], "T")
    except ingestion.VideoUnavailable:
        pass
    rec = _state.load("videos")["V3"]
    assert rec["attempts"] == 2 and rec["last_error"] == "VideoProcessingFailed" and rec["last_attempt"]


def test_quarantine_at_3_no_ai(monkeypatch):
    _no_subs(monkeypatch)
    _state.save("videos", {"V4": {"attempts": 3}})
    pool = _Pool({"video": {"summary": "S."}})
    try:
        ingestion.summarize_videos(pool, ["V4"], "T")
        raise AssertionError("quarantine")
    except ingestion.VideoUnavailable as e:
        assert e.outcome == "video_quarantined"
    assert pool.calls == []
    assert _state.load("videos")["V4"]["outcome"] == "video_quarantined"


def test_video_quota_no_attempt_increment(monkeypatch):
    _no_subs(monkeypatch)
    _state.save("videos", {"V5": {"attempts": 1}})
    try:
        ingestion.summarize_videos(_Pool({"video": ingestion.QuotaExhausted("No budget left for role 'video'")}), ["V5"], "T")
        raise AssertionError("quota")
    except ingestion.VideoQuotaBlocked:
        pass
    rec = _state.load("videos")["V5"]
    assert rec["attempts"] == 1 and rec["outcome"] == "video_quota_blocked"


def test_compare_list_subtitle_stands(monkeypatch):
    monkeypatch.setattr(_yt, "fetch_transcript", lambda vid: {"kind": "channel", "lang": "en", "segments": [(0, "hi")]})
    class P(_Pool):
        def total_remaining(self, role):
            return 5
    pool = P({"video_text": {"summary": "Sub summary.", "key_points": []}, "video": [{"subtitles_enough": True}]})
    (v,) = ingestion.summarize_videos(pool, ["V6"], "T")
    assert v["summary"] == "Sub summary." and "compare" not in v


def test_video_text_quota_degrades_to_watched(monkeypatch):
    monkeypatch.setattr(_yt, "fetch_transcript", lambda vid: {"kind": "channel", "lang": "en", "segments": [(0, "hi")]})
    pool = _Pool({"video_text": ingestion.QuotaExhausted("No budget left for role 'video_text'"),
                  "video": {"summary": "Watched summary.", "key_points": []}})
    (v,) = ingestion.summarize_videos(pool, ["V7"], "T")
    assert v["source"] == "watched"


def test_success_resets_attempts(monkeypatch):
    _no_subs(monkeypatch)
    _state.save("videos", {"V8": {"attempts": 2}})
    ingestion.summarize_videos(_Pool({"video": {"summary": "S.", "key_points": []}}), ["V8"], "T")
    assert _state.load("videos")["V8"]["attempts"] == 0


def _queue_file(tmp_path, monkeypatch, classify_reply, url="https://example.org/a"):
    q = tmp_path / "q.md"
    q.write_text(f"source_url: {url}\nfeed: f\npub_date: 2026-01-01\ntitle: T\n\nBody.", encoding="utf-8")
    for name in ("TIMELINE_DIR", "ANGLES_DIR", "UNVERIFIED_DIR"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        monkeypatch.setattr(ingestion, name, str(d))
    monkeypatch.setattr(ingestion, "call_gemini", lambda *a, **k: classify_reply)
    return q


def test_classify_list_and_bad_category_queued_no_page(tmp_path, monkeypatch):
    for reply in ([{"title": "T", "narrative": "N", "category": "Timeline"}],
                  {"title": "T", "narrative": "N", "category": "Bogus"}):
        q = _queue_file(tmp_path, monkeypatch, reply)
        try:
            ingestion.analyze_and_route(object(), str(q))
            raise AssertionError("classify must fail")
        except ingestion.ClassificationFailed:
            pass
        assert q.exists()
        assert not list((tmp_path / "TIMELINE_DIR").glob("*.md"))


def test_duplicate_slug_same_and_different_url(tmp_path, monkeypatch):
    reply = {"title": "Example event", "narrative": "Narrative.", "category": "Timeline",
             "historical_date": "1841", "year_tags": [], "tags": [], "confidence": "high", "context": ""}
    q = _queue_file(tmp_path, monkeypatch, reply)
    assert ingestion.analyze_and_route(object(), str(q)) == "processed"
    q2 = _queue_file(tmp_path, monkeypatch, reply)  # same url
    assert ingestion.analyze_and_route(object(), str(q2)) == "already_published"
    assert not q2.exists()
    assert len(list((tmp_path / "TIMELINE_DIR").glob("*.md"))) == 1
    q3 = _queue_file(tmp_path, monkeypatch, reply, url="https://example.org/other")
    try:
        ingestion.analyze_and_route(object(), str(q3))
        raise AssertionError("collision")
    except ingestion.SlugCollision:
        pass
    assert q3.exists()
    assert len(list((tmp_path / "TIMELINE_DIR").glob("*.md"))) == 1


def test_unexpected_attribute_error_partial(monkeypatch):
    def analyze(pool, path, stats=None):
        if path.endswith("bad.md"):
            raise AttributeError("'list' object has no attribute 'update'")
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    stats = {}
    done, skipped, stop = ingestion.process_queue(object(), ["bad.md", "ok.md"], 10 ** 12, stats)
    assert done == 1 and stats["failed_skipped"] == 1


def test_video_section_drops_non_dict():
    v = {"source": "watched", "model": "M", "url": "https://youtu.be/X", "id": "X", "summary": "S.",
         "key_points": ["junk", {"time": "00:01", "point": "P"}],
         "compare": {"why": "w", "visual_only": ["junk", {"time": "00:02", "what": "W"}], "corrections": []},
         "compare_model": "M"}
    md = "\n".join(ingestion.video_section([v]))
    assert "P" in md and "W" in md and "junk" not in md


def test_state_malformed_fails_closed_no_ai(monkeypatch, tmp_path):
    _no_subs(monkeypatch)
    import state as st
    (tmp_path / "state" / "videos.json").write_text("{not json", encoding="utf-8")
    pool = _Pool({"video": {"summary": "S."}})
    try:
        ingestion.summarize_videos(pool, ["VX"], "T")
        raise AssertionError("must fail closed")
    except ingestion.StateReadFailed:
        pass
    assert pool.calls == []


def test_state_missing_init_ok(monkeypatch):
    _no_subs(monkeypatch)
    assert ingestion._video_attempts("nope") == 0


def test_state_unreadable_fails_closed(monkeypatch):
    import state as st
    st.save("videos", {"VX": {"attempts": 2}})
    orig = st.load
    monkeypatch.setattr(st, "load", lambda name, default=None: (_ for _ in ()).throw(PermissionError("denied")))
    try:
        ingestion._video_attempts("VX")
        raise AssertionError("must fail closed")
    except ingestion.StateReadFailed:
        pass


def test_remaining_queue_reconcile(tmp_path, monkeypatch):
    q = tmp_path / "queue"; q.mkdir()
    for n in ("a.md", "b.md", "c.md"):
        (q / n).write_text("x", encoding="utf-8")
    monkeypatch.setattr(ingestion, "QUEUE_DIR", str(q))
    def analyze(pool, path, stats=None):
        if path.endswith("a.md"):
            import os; os.remove(path); return "processed"
        if path.endswith("b.md"):
            raise ingestion.VideoUnavailable("V", "video_quarantined")
        raise AttributeError("boom")
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    stats = {}
    ingestion.process_queue(object(), ["a.md", "b.md", "c.md"], 10 ** 12, stats)
    assert stats["remaining_queue"] == 2
    assert stats["processed"] + stats["remaining_queue"] == 3
    assert stats["failed_queued"] == 2 and stats["video_quarantined"] == 1


def test_dest_overwrite_byte_identical(tmp_path, monkeypatch):
    reply = {"title": "Example event", "narrative": "Narrative.", "category": "Timeline",
             "historical_date": "1841", "year_tags": [], "tags": [], "confidence": "high", "context": ""}
    q = _queue_file(tmp_path, monkeypatch, reply)
    ingestion.analyze_and_route(object(), str(q))
    dest = tmp_path / "TIMELINE_DIR" / "example-event.md"
    before = dest.read_bytes()
    q2 = _queue_file(tmp_path, monkeypatch, reply, url="https://example.org/different")
    try:
        ingestion.analyze_and_route(object(), str(q2))
        raise AssertionError("collision")
    except ingestion.SlugCollision:
        pass
    assert dest.read_bytes() == before and q2.exists()
