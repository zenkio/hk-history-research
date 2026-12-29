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

    def analyze(pool, path):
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
    def analyze(pool, path):
        raise ingestion.QuotaExhausted("No budget left for role 'classify'. nothing used yet")
    monkeypatch.setattr(ingestion, "analyze_and_route", analyze)
    monkeypatch.setattr(ingestion, "run_git_commit", lambda: None)
    done, skipped, stop = ingestion.process_queue(object(), ["a.md", "b.md"], 10 ** 12)
    assert (done, skipped) == (0, 0) and "classify" in str(stop)
