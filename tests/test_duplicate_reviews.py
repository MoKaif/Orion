import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from orion.core import maintenance
from orion.core.world_model.store import WorldModel


@pytest.fixture
def world(tmp_path, monkeypatch):
    for name in ("bind", "add", "remove"):
        monkeypatch.setattr(f"orion.core.world_model.store.vectors.{name}", Mock())
    wm = WorldModel(tmp_path / "world.db")
    monkeypatch.setattr(maintenance, "world_model", wm)
    monkeypatch.setattr(maintenance, "_duplicate_vault_root", lambda: None)
    monkeypatch.setattr(wm, "recent_messages", lambda **_: [])
    return wm


def pair(wm):
    return [wm.upsert_entity("note", "Same title", canonical_key=f"note:{folder}/same.md",
                             source=f"{folder}/same.md") for folder in ("Journal", "Clippings")]


def legacy_review(wm, ids, status="pending"):
    with wm._connect() as c:
        return c.execute("INSERT INTO review_inbox(item_type,payload,confidence,status) "
                         "VALUES('duplicate',?,?,?)", (json.dumps({"entity_ids": ids}), .9, status)).lastrowid


def test_nightly_scans_do_not_repeat_pending_findings(world):
    pair(world)
    first = asyncio.run(maintenance.consolidate())
    second = asyncio.run(maintenance.consolidate())
    assert first["proposed"] == 1
    assert second["proposed"] == 0
    assert len(world.pending_reviews()) == 1


def test_keep_both_is_remembered_without_merging_or_deleting_entities(world):
    ids = pair(world)
    rid = world.propose("duplicate", {"entity_ids": ids}, .9)
    assert world.resolve_review(rid, "reject")["outcome"] == "rejected"
    assert world.propose("duplicate", {"entity_ids": list(reversed(ids))}, .9) is None
    assert all(world.get_entity(eid) is not None for eid in ids)
    assert world.pending_reviews() == []


def test_legacy_rejected_pairs_quiet_all_repeated_cards_but_preserve_the_history(world):
    ids = pair(world)
    rejected = legacy_review(world, ids, "rejected")
    repeats = [legacy_review(world, ids) for _ in range(3)]
    result = world.reconcile_duplicate_reviews()
    assert result["closed"] == result["previously_reviewed"] == 3
    assert world.pending_reviews() == []
    assert all(world.get_entity(eid) for eid in ids)
    with world._connect() as c:
        assert c.execute("SELECT COUNT(*) FROM review_inbox").fetchone()[0] == 4
        assert c.execute("SELECT resolution_reason FROM review_inbox WHERE id=?", (rejected,)).fetchone()[0] is None
        assert c.execute("SELECT COUNT(*) FROM review_inbox WHERE resolution_reason='previously_reviewed_duplicate'").fetchone()[0] == len(repeats)
    assert world.propose("duplicate", {"entity_ids": ids}, .9) is None
    assert asyncio.run(maintenance.consolidate())["proposed"] == 0


def test_existing_pending_copies_collapse_to_one_without_inventing_a_user_decision(world):
    ids = pair(world)
    first = legacy_review(world, ids)
    legacy_review(world, list(reversed(ids)))
    legacy_review(world, ids)
    result = world.reconcile_duplicate_reviews()
    assert result["superseded"] == 2
    assert [row["id"] for row in world.pending_reviews()] == [first]
    assert world.reconcile_duplicate_reviews()["closed"] == 0
    assert [row["id"] for row in world.pending_reviews()] == [first]


def test_new_entity_membership_can_create_a_new_finding_after_keep_both(world):
    ids = pair(world)
    rid = world.propose("duplicate", {"entity_ids": ids}, .9)
    world.resolve_review(rid, "reject")
    world.upsert_entity("note", "Same title", canonical_key="note:New/same.md", source="New/same.md")
    assert asyncio.run(maintenance.consolidate())["proposed"] == 1
    assert len(world.pending_reviews()[0]["payload"]["entity_ids"]) == 3


def test_concurrent_proposals_are_deduplicated_atomically(world):
    ids = pair(world)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: world.propose("duplicate", {"entity_ids": ids}, .9), range(2)))
    assert sum(rid is not None for rid in results) == 1
    assert len(world.pending_reviews()) == 1


@pytest.mark.parametrize("source", [".trash/same.md", "Folder/.TRASH/same.md", ".obsidian/same.md",
                                     r"D:\Vault\.trash\same.md"])
def test_legacy_trash_and_system_notes_are_not_duplicate_candidates(world, source):
    live = world.upsert_entity("note", "Same title", source="Journal/same.md")
    stale = world.upsert_entity("note", "Same title", canonical_key=f"legacy:{source}", source=source)
    assert [row["id"] for row in world.duplicate_candidates()] == [live]
    assert asyncio.run(maintenance.consolidate())["proposed"] == 0
    assert world.get_entity(stale) is not None


def test_trash_named_note_is_not_mistaken_for_a_trash_directory(world):
    eid = world.upsert_entity("note", "Normal", source="Journal/.trash.md")
    assert [row["id"] for row in world.duplicate_candidates()] == [eid]


def test_existing_trash_review_is_quieted_without_discarding_indexed_knowledge(world):
    live = world.upsert_entity("note", "Same title", source="Journal/same.md")
    stale = world.upsert_entity("note", "Same title", canonical_key="trash-copy", source=".trash/same.md")
    world.add_knowledge(stale, "content", "Preserved historical text")
    legacy_review(world, [live, stale])
    result = world.reconcile_duplicate_reviews()
    assert result["excluded_source"] == 1
    assert world.pending_reviews() == []
    assert world.get_entity(stale) is not None
    with world._connect() as c:
        assert c.execute("SELECT value FROM knowledge WHERE entity_id=?", (stale,)).fetchone()[0] == "Preserved historical text"


def test_declining_one_legacy_copy_closes_its_remaining_copies(world):
    ids = pair(world)
    first = legacy_review(world, ids)
    legacy_review(world, ids)
    world.reconcile_duplicate_reviews()
    world.resolve_review(first, "reject")
    assert world.pending_reviews() == []
    assert world.propose("duplicate", {"entity_ids": ids}, .9) is None


def test_old_database_columns_are_upgraded_without_resolving_its_reviews(world, tmp_path):
    path = tmp_path / "legacy.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE review_inbox(id INTEGER PRIMARY KEY,item_type TEXT NOT NULL,payload TEXT NOT NULL,"
              "confidence REAL,status TEXT NOT NULL DEFAULT 'pending',created_at TEXT DEFAULT (datetime('now')))")
    c.execute("INSERT INTO review_inbox(item_type,payload) VALUES('duplicate',?)", (json.dumps({"entity_ids": [1, 2]}),))
    c.commit()
    c.close()
    migrated = WorldModel(path)
    assert len(migrated.pending_reviews()) == 1
    with migrated._connect() as c:
        columns = {row[1] for row in c.execute("PRAGMA table_info(review_inbox)")}
    assert {"dedupe_key", "resolution_reason", "resolved_at"} <= columns


def test_moved_note_index_is_preserved_but_not_treated_as_a_live_duplicate(world, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    (vault / "Journal").mkdir(parents=True)
    (vault / "Journal" / "same.md").write_text("Live note")
    live = world.upsert_entity("note", "Same title", canonical_key="note:Journal/same.md", source="Journal/same.md")
    missing = world.upsert_entity("note", "Same title", canonical_key="note:same.md", source="same.md")
    legacy_review(world, [live, missing])
    monkeypatch.setattr(maintenance, "_duplicate_vault_root", lambda: vault)
    result = asyncio.run(maintenance.consolidate())
    assert result["proposed"] == 0
    assert result["duplicate_review_cleanup"]["excluded_source"] == 1
    assert world.pending_reviews() == []
    assert world.get_entity(missing) is not None
    assert (vault / "Journal" / "same.md").read_text() == "Live note"


def test_unknown_or_external_note_sources_are_not_misclassified_as_missing(world, tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    generic = world.upsert_entity("note", "Manual", source="manual")
    external = world.upsert_entity("note", "External", canonical_key="note:external", source="/outside/example.md")
    windows = world.upsert_entity("note", "Windows source", canonical_key="note:windows", source=r"D:\OldVault\example.md")
    assert {row["id"] for row in world.duplicate_candidates(vault)} == {generic, external, windows}


def test_file_access_error_keeps_a_note_unknown_instead_of_confirming_deletion(world, tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    locked = world.upsert_entity("note", "Locked", canonical_key="note:locked.md", source="locked.md")
    original = Path.stat
    def inaccessible(path, *args, **kwargs):
        if path == vault / "locked.md":
            raise PermissionError("fixture access failure")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "stat", inaccessible)
    assert [row["id"] for row in world.duplicate_candidates(vault)] == [locked]
