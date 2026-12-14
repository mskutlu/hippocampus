"""Phase 4 (4.1) — Graph-augmented associative recall & candidate down-weighting."""

from __future__ import annotations

import pytest


def test_candidate_downweighting_places_approved_above_candidate(hippo_env, monkeypatch):
    from hippocampus.mcp import tools as T
    from hippocampus.storage import fragments as F

    # Create a candidate (auto-generated session-summary) and an approved fact.
    cand = F.create(
        "Session log mentioning alpha beta gamma repeatedly",
        summary="candidate dump",
        source_type="session-summary",
    )
    approved = F.create(
        "Canonical approved rule about alpha",
        summary="approved fact",
        source_type="manual",
    )
    assert cand.review_state == "candidate"
    assert approved.review_state == "approved"

    # Candidate ranks #1 in FTS and approved ranks #2 in FTS; default penalty (0.5)
    # should drop the candidate below the approved fragment.
    monkeypatch.setattr(F, "search_fts", lambda **kw: [cand, approved])
    out = T.recall(query="alpha", limit=5, boost=False)
    ids = [f["id"] for f in out["fragments"]]
    assert ids == [approved.id, cand.id]

    # When penalty is 1.0, candidate retains its #1 FTS rank above approved.
    monkeypatch.setenv("HIPPO_RECALL_CANDIDATE_PENALTY", "1.0")
    out_unpenalized = T.recall(query="alpha", limit=5, boost=False)
    assert [f["id"] for f in out_unpenalized["fragments"]] == [cand.id, approved.id]

    # Setting penalty to 0.0 must be honored (not treated as falsy default 0.5).
    monkeypatch.setenv("HIPPO_RECALL_CANDIDATE_PENALTY", "0.0")
    out_zero = T.recall(query="alpha", limit=5, boost=False)
    assert [f["id"] for f in out_zero["fragments"]] == [approved.id, cand.id]


def test_graph_expansion_surfaces_zero_match_neighbor_and_respects_disable(hippo_env, monkeypatch):
    from hippocampus.mcp import tools as T
    from hippocampus.storage import associations, fragments as F

    seed = F.create(
        "Kafka consumers must be idempotent across retries",
        summary="kafka idempotency",
        source_type="manual",
    )
    neighbor = F.create(
        "Dead letter topic preserves poison messages for inspection",
        summary="dlq policy",
        source_type="manual",
    )
    weak_neighbor = F.create(
        "Completely unrelated memo about snacks",
        summary="weak edge",
        source_type="manual",
    )

    # Strong co-access edge (>= 2.0) and weak edge (< 2.0).
    associations.strengthen(seed.id, neighbor.id, weight_delta=4.0)
    associations.strengthen(seed.id, weak_neighbor.id, weight_delta=1.5)

    out = T.recall(query="kafka", limit=5, boost=False)
    by_id = {f["id"]: f for f in out["fragments"]}
    assert seed.id in by_id
    assert neighbor.id in by_id
    assert weak_neighbor.id not in by_id
    assert by_id[seed.id]["scores"]["graph_boost"] == 0.0
    assert by_id[neighbor.id]["scores"]["graph_boost"] > 0.0
    assert by_id[neighbor.id]["scores"]["fts_rank"] is None
    assert by_id[neighbor.id]["scores"]["semantic_rank"] is None

    # Disabling graph_boost via 0.0 must suppress 1-hop expansion cleanly.
    monkeypatch.setenv("HIPPO_RECALL_GRAPH_BOOST", "0.0")
    out_disabled = T.recall(query="kafka", limit=5, boost=False)
    assert [f["id"] for f in out_disabled["fragments"]] == [seed.id]
    assert out_disabled["fragments"][0]["scores"]["graph_boost"] == 0.0

    # Disabling via recall_graph_hops=0 also suppresses expansion.
    monkeypatch.setenv("HIPPO_RECALL_GRAPH_BOOST", "0.15")
    monkeypatch.setenv("HIPPO_RECALL_GRAPH_HOPS", "0")
    out_no_hops = T.recall(query="kafka", limit=5, boost=False)
    assert [f["id"] for f in out_no_hops["fragments"]] == [seed.id]


def test_graph_expansion_respects_scope_review_state_and_superseded(hippo_env, monkeypatch):
    from hippocampus.mcp import tools as T
    from hippocampus.storage import associations, fragments as F

    # Bind current project to "alpha".
    monkeypatch.setenv("HIPPOCAMPUS_CLIENT", "pytest")
    monkeypatch.setenv("HIPPOCAMPUS_PROJECT", "alpha")

    seed = F.create("Alpha deployment checklist", summary="alpha seed", project="alpha")
    same_proj = F.create("Verify alembic migrations before rollout", summary="same proj", project="alpha")
    global_nb = F.create("Always check rollback plan", summary="global nb", project=None)
    other_proj = F.create("Beta service port layout", summary="other proj", project="beta")
    cand_nb = F.create("Unreviewed session note", summary="cand nb", project="alpha", source_type="session-summary")
    old_nb = F.create("Old superseded guidance", summary="old nb", project="alpha")
    new_nb = F.create("New guidance", summary="new nb", project="alpha")
    F.update_fields(old_nb.id, superseded_by=new_nb.id)

    for nb in (same_proj, global_nb, other_proj, cand_nb, old_nb):
        associations.strengthen(seed.id, nb.id, weight_delta=5.0)

    # include_candidates=False should exclude cand_nb; scope='project' excludes beta; old_nb is superseded.
    out = T.recall(query="deployment", limit=10, boost=False, scope="project", include_candidates=False)
    got_ids = {f["id"] for f in out["fragments"]}
    assert {seed.id, same_proj.id, global_nb.id} == got_ids
    assert other_proj.id not in got_ids
    assert cand_nb.id not in got_ids
    assert old_nb.id not in got_ids


def test_graph_expansion_prefers_approved_seeds_over_candidates(hippo_env, monkeypatch):
    from hippocampus.mcp import tools as T
    from hippocampus.storage import associations, fragments as F

    # Create 3 approved hits and 1 candidate hit in the RRF pool.
    app1 = F.create("topic word one", summary="app1")
    app2 = F.create("topic word two", summary="app2")
    app3 = F.create("topic word three", summary="app3")
    cand = F.create("topic word cand", summary="cand", source_type="session-summary")
    cand_only_nb = F.create("secret candidate neighbor", summary="cand_nb")
    app_nb = F.create("trusted approved neighbor", summary="app_nb")

    associations.strengthen(cand.id, cand_only_nb.id, weight_delta=5.0)
    associations.strengthen(app1.id, app_nb.id, weight_delta=5.0)

    # Candidate sits at FTS rank 1, followed by the 3 approved hits; with penalty=1.0
    # candidate has highest score, yet top-3 seed selection should still prefer the
    # 3 approved hits and ignore the candidate as an expansion seed.
    monkeypatch.setenv("HIPPO_RECALL_CANDIDATE_PENALTY", "1.0")
    monkeypatch.setattr(F, "search_fts", lambda **kw: [cand, app1, app2, app3])

    out = T.recall(query="topic", limit=10, boost=False)
    got_ids = {f["id"] for f in out["fragments"]}
    assert app_nb.id in got_ids
    assert cand_only_nb.id not in got_ids
