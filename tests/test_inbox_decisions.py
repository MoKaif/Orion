"""Approval effects use disposable databases/notes; never accept real inbox items."""
import importlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from orion.core.world_model.store import WorldModel
from plugins import chronos, curator, model_scout
from plugins.chronos import engine as chronos_engine, store as chronos_store
from plugins.curator import engine as curator_engine, notes, store as curator_store
from plugins.model_scout import store as scout_store

api = importlib.import_module("orion.core.api.app")


@pytest.fixture
def decisions(tmp_path, monkeypatch):
    for name in ("bind", "add", "remove"):
        monkeypatch.setattr(f"orion.core.world_model.store.vectors.{name}", Mock())
    monkeypatch.setattr("orion.core.world_model.store.vectors.is_available", lambda: False)
    wm = WorldModel(tmp_path / "world.db")
    monkeypatch.setattr(api, "world_model", wm)
    for module, filename in ((curator_store, "curator.db"), (chronos_store, "chronos.db"),
                             (scout_store, "scout.db")):
        monkeypatch.setattr(module, "_DB", tmp_path / filename)
        monkeypatch.setattr(module, "_READY", False)
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setattr(notes, "vault", lambda: vault)
    monkeypatch.setattr(curator_engine, "_BACKUPS", tmp_path / "backups")
    app = FastAPI()
    app.add_api_route("/reviews/{review_id}", api.resolve_review, methods=["POST"])
    app.include_router(curator.router, prefix="/plugins/curator")
    app.include_router(chronos.router, prefix="/plugins/chronos")
    app.include_router(model_scout.router, prefix="/plugins/model_scout")
    with TestClient(app) as client:
        yield wm, client, vault


def count(wm, table):
    assert table in {"entities", "knowledge", "relationships", "events"}
    with wm._connect() as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def knowledge_review(wm):
    return wm.propose("knowledge", {"entity": "Fixture", "value": "Likes tea", "kind": "observation"}, .8)


def test_accept_persists_knowledge_and_removes_review_from_pending(decisions):
    wm, client, _ = decisions
    rid = knowledge_review(wm)
    response = client.post(f"/reviews/{rid}", json={"action": "accept"})
    assert response.status_code == 200
    assert response.json()["outcome"] == "accepted"
    assert wm.pending_reviews() == []
    with wm._connect() as c:
        row = c.execute("SELECT value,status FROM knowledge").fetchone()
    assert tuple(row) == ("Likes tea", "accepted")


@pytest.mark.parametrize("payload", [
    {"value": "Missing entity"}, {"entity": "Fixture"},
    {"entity": "Fixture", "value": "Text", "kind": "unsupported"},
])
def test_invalid_knowledge_remains_pending_without_partial_entities(decisions, payload):
    wm, client, _ = decisions
    rid = wm.propose("knowledge", payload, .8)
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 422
    assert [item["id"] for item in wm.pending_reviews()] == [rid]
    assert count(wm, "entities") == count(wm, "knowledge") == 0


def test_failure_after_writing_knowledge_rolls_back_the_whole_decision(decisions):
    wm, client, _ = decisions
    rid = knowledge_review(wm)
    with wm._connect() as c:
        c.execute("CREATE TRIGGER fail_review BEFORE UPDATE OF status ON review_inbox "
                  "BEGIN SELECT RAISE(ABORT,'fixture storage failure'); END")
    response = client.post(f"/reviews/{rid}", json={"action": "accept"})
    assert response.status_code == 422
    assert len(wm.pending_reviews()) == 1
    assert count(wm, "entities") == count(wm, "knowledge") == 0


def test_relationship_retries_and_concurrent_accepts_do_not_duplicate_effects(decisions):
    wm, _, _ = decisions
    first, second = wm.upsert_entity("concept", "One"), wm.upsert_entity("concept", "Two")
    rid = wm.propose("relationship", {"src_id": first, "dst_id": second, "type": "related"}, .8)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: wm.resolve_review(rid, "accept"), range(2)))
    assert all(r["outcome"] == "accepted" for r in results)
    assert sum(bool(r.get("already_resolved")) for r in results) == 1
    assert count(wm, "relationships") == 1


def test_missing_relationship_target_keeps_review_pending(decisions):
    wm, client, _ = decisions
    rid = wm.propose("relationship", {"src_id": 100, "dst_id": 101, "type": "related"}, .8)
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 422
    assert len(wm.pending_reviews()) == 1
    assert count(wm, "relationships") == 0


def test_reject_invalid_action_and_missing_item_are_distinct(decisions):
    wm, client, _ = decisions
    rid = knowledge_review(wm)
    assert client.post(f"/reviews/{rid}", json={"action": "approve_something_else"}).status_code == 422
    assert len(wm.pending_reviews()) == 1
    assert client.post(f"/reviews/{rid}", json={"action": "reject"}).json()["outcome"] == "rejected"
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 409
    assert client.post("/reviews/999", json={"action": "accept"}).status_code == 404
    assert count(wm, "knowledge") == 0


def test_edit_uses_exact_approved_payload(decisions):
    wm, client, _ = decisions
    rid = knowledge_review(wm)
    assert client.post(f"/reviews/{rid}", json={"action": "edit"}).status_code == 422
    payload = {"entity": "Fixture", "value": "  Edited wording\n", "kind": "fact"}
    assert client.post(f"/reviews/{rid}", json={"action": "edit", "payload": payload}).status_code == 200
    with wm._connect() as c:
        assert c.execute("SELECT value FROM knowledge").fetchone()[0] == payload["value"]


def test_optional_vector_failure_does_not_lose_a_committed_decision(decisions, monkeypatch):
    wm, client, _ = decisions
    rid = knowledge_review(wm)
    monkeypatch.setattr("orion.core.world_model.store.vectors.add", Mock(side_effect=RuntimeError("offline")))
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 200
    assert count(wm, "knowledge") == 1
    assert wm.pending_reviews() == []


def test_duplicate_merge_moves_knowledge_links_and_events_once(decisions):
    wm, client, _ = decisions
    keep = wm.upsert_entity("note", "Fixture", canonical_key="live-one", source="Live/one.md")
    drop = wm.upsert_entity("note", "Fixture", canonical_key="live-two", source="Live/two.md")
    other = wm.upsert_entity("concept", "Other")
    wm.add_knowledge(keep, "shared", "Same")
    wm.add_knowledge(drop, "shared", "Same")
    wm.add_knowledge(drop, "unique", "Useful")
    wm.add_relationship(drop, other, "related")
    wm.add_event("fixture", entity_id=drop)
    rid = wm.propose("duplicate", {"entity_ids": [keep, drop]}, .8)
    response = client.post(f"/reviews/{rid}", json={"action": "accept"})
    assert response.json()["effect"]["action"] == "merge"
    assert wm.get_entity(drop) is None
    assert count(wm, "knowledge") == 2
    with wm._connect() as c:
        assert c.execute("SELECT src_id FROM relationships").fetchone()[0] == keep
        assert c.execute("SELECT entity_id FROM events WHERE type='fixture'").fetchone()[0] == keep
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).json()["already_resolved"]
    assert count(wm, "events") == 2


def test_duplicate_failure_rolls_back_deletions_and_review_status(decisions):
    wm, client, _ = decisions
    keep = wm.upsert_entity("note", "Live", source="Journal/live.md")
    stale = wm.upsert_entity("note", "Stale", source=".trash/old.md")
    wm.add_knowledge(stale, "content", "Old")
    rid = wm.propose("duplicate", {"entity_ids": [keep, stale]}, .8)
    with wm._connect() as c:
        c.execute("CREATE TRIGGER fail_review BEFORE UPDATE OF status ON review_inbox "
                  "BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 422
    assert wm.get_entity(stale) is not None
    assert count(wm, "knowledge") == 1
    assert count(wm, "events") == 0
    assert len(wm.pending_reviews()) == 1


def test_duplicate_discard_and_obsolete_notice_have_correct_effects(decisions):
    wm, client, _ = decisions
    keep = wm.upsert_entity("note", "Live", source="Journal/live.md")
    stale = wm.upsert_entity("note", "Old", source=".trash/old.md")
    rid = wm.propose("duplicate", {"entity_ids": [keep, stale]}, .8)
    response = client.post(f"/reviews/{rid}", json={"action": "accept"})
    assert response.json()["effect"]["action"] == "discard"
    assert wm.get_entity(keep) is not None and wm.get_entity(stale) is None
    obsolete = wm.propose("duplicate", {"entity_ids": [keep, keep]}, .8)
    assert client.post(f"/reviews/{obsolete}", json={"action": "accept"}).json()["effect"]["action"] == "gone"
    assert wm.get_entity(keep) is not None


def test_discovery_accept_acknowledges_without_inventing_knowledge(decisions):
    wm, client, _ = decisions
    rid = wm.propose("discovery", {"summary": "Fixture notice"}, .8)
    assert client.post(f"/reviews/{rid}", json={"action": "accept"}).status_code == 200
    assert count(wm, "knowledge") == 0
    assert wm.pending_reviews() == []


@pytest.mark.parametrize("kind", ["grammar", "backlink"])
def test_curator_accept_saves_note_and_original_backup(decisions, kind):
    _, client, vault = decisions
    original, corrected = "I has a bike.\n", "I have a bike.\n"
    path = vault / "fixture.md"
    path.write_text(original)
    c = curator_store.conn()
    pid = curator_store.add_proposal(c, "fixture.md", notes.sha(original), corrected, "Fixture diff", kind)
    c.close()
    response = client.post(f"/plugins/curator/proposals/{pid}", json={"action": "apply"})
    assert response.status_code == 200
    assert response.json()["outcome"] == "applied"
    assert path.read_text() == corrected
    assert Path(response.json()["backup"]).read_text() == original


def test_curator_backup_failure_is_visible_and_leaves_note_and_proposal_untouched(decisions, monkeypatch):
    _, client, vault = decisions
    path = vault / "fixture.md"
    path.write_text("I has a bike.\n")
    c = curator_store.conn()
    pid = curator_store.add_proposal(c, "fixture.md", notes.sha(path.read_text()), "I have a bike.\n", "Fixture")
    c.close()
    monkeypatch.setattr(curator_engine, "_backup", Mock(side_effect=PermissionError("backup directory not writable")))
    response = client.post(f"/plugins/curator/proposals/{pid}", json={"action": "apply"})
    assert response.status_code == 409
    assert "backup" in response.json()["detail"]
    assert path.read_text() == "I has a bike.\n"
    c = curator_store.conn()
    assert curator_store.proposals(c)[0]["status"] == "pending"
    c.close()


def test_model_scout_accept_does_not_resolve_world_model_review_with_same_id(decisions):
    wm, client, _ = decisions
    review_id = knowledge_review(wm)
    c = scout_store.conn()
    rid = scout_store.propose(c, fingerprint="fixture", kind="trial", candidate="fixture-model",
                              title="Fixture", body="Fixture", effect="Trial only", evidence={})
    c.close()
    assert review_id == rid
    response = client.post(f"/plugins/model_scout/recommendations/{rid}", json={"action": "accept"})
    assert response.status_code == 200
    assert response.json()["outcome"] == "trial_approved"
    assert wm.pending_reviews()[0]["id"] == review_id
    assert count(wm, "knowledge") == 0


def test_chronos_accept_uses_calendar_handler_without_touching_world_model(decisions, monkeypatch):
    wm, client, _ = decisions
    review_id = knowledge_review(wm)
    c = chronos_store.conn()
    pid = chronos_store.add_proposal(c, {"source_kind": "journal", "source_ref": "fixture",
        "title": "Fixture event", "start_at": "2030-01-01T10:00:00+05:30", "confidence": .9})
    c.close()
    assert pid == review_id
    create = Mock(return_value={"id": "fixture-event"})
    monkeypatch.setattr(chronos_engine.calendar, "create_event", create)
    monkeypatch.setattr(chronos_engine, "sync_calendar", AsyncMock(return_value={"ok": True}))
    response = client.post(f"/plugins/chronos/proposals/{pid}", json={"action": "accept"})
    assert response.status_code == 200
    create.assert_called_once()
    assert wm.pending_reviews()[0]["id"] == review_id
    assert count(wm, "knowledge") == 0
