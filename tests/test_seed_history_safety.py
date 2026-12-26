import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import seed_history as seed


def test_generated_event_page_is_explicitly_unverified_ai_hypothesis(tmp_path, monkeypatch):
    monkeypatch.setattr(seed, "TIMELINE_DIR", str(tmp_path))
    relative = seed.write_event_page(
        "05-opium-war",
        {"title": "Example Event", "year": 1841, "summary": "Planning summary"},
        {
            "title_zh": "示例事件",
            "summary": "A short summary.",
            "body": "## Background\n\nDraft body.",
            "claims_to_verify": ["The event occurred in 1841."],
            "tags": [],
        },
        "test-model",
    )
    page = (tmp_path / relative).read_text(encoding="utf-8")
    assert 'origin: ai' in page
    assert 'verification_status: unverified' in page
    assert 'confidence: ai-draft' in page
    assert '> [!warning] AI draft' in page
    assert 'Claims to verify' in page





def test_research_failure_still_refreshes_coverage_summary(monkeypatch):
    calls = []
    monkeypatch.setattr(seed, "import_inbox", lambda *args, **kwargs: None)
    monkeypatch.setattr(seed.state, "load", lambda *args, **kwargs: {})
    monkeypatch.setattr(seed.state, "save", lambda *args, **kwargs: None)
    monkeypatch.setattr(seed, "evidence_batch", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("retrieval failed")))
    monkeypatch.setattr(seed, "write_status_page", lambda *args, **kwargs: calls.append("refreshed"))

    try:
        seed.research_worker(object(), [], 0)
    except RuntimeError as exc:
        assert "retrieval failed" in str(exc)
    else:
        raise AssertionError("research failure should propagate")

    assert calls == ["refreshed"]


def test_failed_draft_bookkeeping_preserves_existing_page(monkeypatch, tmp_path):
    page = tmp_path / "05-opium-war" / "1841-example-event.md"
    page.parent.mkdir(parents=True)
    page.write_text("previous complete page\\n", encoding="utf-8")
    event = {
        "era": "05-opium-war", "title": "Example Event", "year": 1841,
        "date": "1841", "summary": "Example", "status": "pending", "file": page.name,
    }
    plan = {
        "eras": {slug: {"outlined": True, "overview": True, "rounds": seed.MAX_ROUNDS}
                 for slug, _, _ in seed.ERAS},
        "events": [event],
        "entities": {},
    }
    class Pool:
        state = {"resolved": {}}
        def summary(self):
            return "fake quota"
        def generate_json(self, *args, **kwargs):
            return {"title_zh": "示例", "summary": "summary", "body": "draft", "tags": []}, "test-model", []

    class FinishedThread:
        def __init__(self, name):
            self.name = name
        def join(self, timeout=None):
            pass
        def is_alive(self):
            return False

    monkeypatch.setattr(seed, "TIMELINE_DIR", str(tmp_path))
    monkeypatch.setattr(seed, "ModelPool", Pool)
    monkeypatch.setattr(seed, "load_plan", lambda: plan)
    monkeypatch.setattr(seed, "save_plan", lambda p: None)
    monkeypatch.setattr(seed, "verify_pages", lambda *args: 0)
    monkeypatch.setattr(seed, "start_worker", lambda name, *args, **kwargs: FinishedThread(name))
    monkeypatch.setattr(seed, "register_entities", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("bad entity data")))
    failures = []

    seed.run(max_calls=1, minutes=1, failures=failures)

    assert page.read_text(encoding="utf-8") == "previous complete page\\n"
    assert event["status"] == "failed"
    assert plan["last_run"]["status"] == "partial_failure"
    assert failures[0]["stage"] == "draft"


def test_worker_timeout_is_recorded_as_partial_failure(monkeypatch):
    plan = {
        "eras": {slug: {"outlined": True, "overview": True, "rounds": seed.MAX_ROUNDS}
                 for slug, _, _ in seed.ERAS},
        "events": [],
        "entities": {},
    }
    class Pool:
        state = {"resolved": {}}
        def summary(self):
            return "fake quota"
    class StuckThread:
        def __init__(self, name):
            self.name = name
        def join(self, timeout=None):
            pass
        def is_alive(self):
            return True

    monkeypatch.setattr(seed, "ModelPool", Pool)
    monkeypatch.setattr(seed, "load_plan", lambda: plan)
    monkeypatch.setattr(seed, "save_plan", lambda p: None)
    monkeypatch.setattr(seed, "verify_pages", lambda *args: 0)
    monkeypatch.setattr(seed, "start_worker", lambda name, *args, **kwargs: StuckThread(name))
    failures = []

    seed.run(max_calls=0, minutes=0, failures=failures)

    assert {item["stage"] for item in failures} == {"research", "photos"}
    assert all("did not finish before shutdown deadline" in item["error"] for item in failures)
    assert plan["last_run"]["status"] == "partial_failure"


def test_failed_atomic_page_write_preserves_previous_page(tmp_path, monkeypatch):
    page = tmp_path / "existing.md"
    page.write_text("previous complete page\n", encoding="utf-8")

    def fail_write(*args, **kwargs):
        raise OSError("simulated disk write failure")

    monkeypatch.setattr(seed.state, "atomic_write", fail_write)
    try:
        seed.write_page(page, {"title": '"Replacement"'}, ["replacement body"])
    except OSError:
        pass
    else:
        raise AssertionError("simulated write failure should propagate")

    assert page.read_text(encoding="utf-8") == "previous complete page\n"


def test_run_that_drafts_nothing_for_lack_of_budget_is_a_failure(monkeypatch):
    """Daily runs stayed green while 'No budget left for role draft' drafted nothing (2026-11-18 to 2026-12-26)."""
    plan = {"eras": {}, "events": [], "entities": {}}
    class Pool:
        state = {"resolved": {}}
        def summary(self):
            return "nothing used yet"
    class Done:
        name = "w"
        def join(self, timeout=None): pass
        def is_alive(self): return False
    monkeypatch.setattr(seed, "ModelPool", Pool)
    monkeypatch.setattr(seed, "load_plan", lambda: plan)
    monkeypatch.setattr(seed, "save_plan", lambda p: None)
    monkeypatch.setattr(seed, "verify_pages", lambda *a: 0)
    monkeypatch.setattr(seed, "start_worker", lambda name, *a, **k: Done())
    monkeypatch.setattr(seed, "next_task", lambda p: ("draft", {"title": "x", "era": seed.ERAS[0][0], "date": "1900", "year": 1900, "summary": "s"}))
    def boom(*a, **k):
        raise seed.QuotaExhausted("No budget left for role 'draft'. nothing used yet")
    monkeypatch.setattr(seed, "write_event_page", boom)
    Pool.generate_json = lambda self, *a, **k: boom()
    failures = []

    seed.run(max_calls=5, minutes=1, failures=failures)

    assert any("BUDGET_EXHAUSTED" in f["error"] for f in failures)


def test_draft_role_has_a_non_google_model():
    import json
    cfg = json.load(open(Path(__file__).resolve().parent.parent / "scripts" / "models.json", encoding="utf-8"))
    providers = {m["display"]: m.get("provider", "google") for m in cfg["models"]}
    assert any(providers[k] == "openrouter" for k in cfg["routing"]["draft"])
