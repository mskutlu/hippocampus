"""Phase 4 (4.3) — Contradiction & Staleness Radar."""

from __future__ import annotations

import json

from click.testing import CliRunner


def test_find_contradiction_candidates_band_excludes_duplicates_and_unrelated(hippo_env):
    from hippocampus.embeddings import dedup, store
    from hippocampus.storage import fragments as F

    # Orthogonal subspaces so only intended pairs fall in [0.80, 0.95) or >= 0.95:
    # (a, b) cosine ~= 0.85             -> inside [0.80, 0.95)
    # (dup1, dup2) cosine ~= 0.99       -> >= 0.95 duplicate, excluded from contradictions
    # unrelated                         -> orthogonal (0.0) to all
    a = F.create("Use Postgres for sessions", summary="use postgres", project="alpha")
    b = F.create("Use Redis for sessions", summary="use redis", project="alpha")
    dup1 = F.create("Postgres stores all sessions", summary="postgres sessions", project="alpha")
    dup2 = F.create("All sessions stored in Postgres", summary="sessions postgres", project="alpha")
    unrelated = F.create("Deploy via helm chart", summary="helm deploy", project="alpha")
    other_proj = F.create("Use MySQL for sessions", summary="use mysql", project="beta")
    sup = F.create("Legacy sqlite sessions", summary="legacy sqlite", project="alpha")
    F.update_fields(sup.id, superseded_by=a.id)

    store.put_many([
        (a.id, [1.0, 0.0, 0.0, 0.0, 0.0], "stub"),
        (b.id, [0.85, 0.5267827, 0.0, 0.0, 0.0], "stub"),
        (dup1.id, [0.0, 0.0, 1.0, 0.0, 0.0], "stub"),
        (dup2.id, [0.0, 0.0, 0.99, 0.1410674, 0.0], "stub"),
        (unrelated.id, [0.0, 0.0, 0.0, 0.0, 1.0], "stub"),
        (other_proj.id, [1.0, 0.0, 0.0, 0.0, 0.0], "stub"),
        (sup.id, [0.86, 0.510294, 0.0, 0.0, 0.0], "stub"),
    ])

    hits = dedup.find_contradiction_candidates(low=0.80, high=0.95)
    assert len(hits) == 1
    hit = hits[0]
    assert {hit["fragment_a"], hit["fragment_b"]} == {a.id, b.id}
    assert {hit["summary_a"], hit["summary_b"]} == {"use postgres", "use redis"}
    assert hit["project"] == "alpha"
    assert 0.80 <= hit["score"] < 0.95

    # Duplicates above 0.95 are still surfaced by find_duplicates(), not contradictions.
    dups = dedup.find_duplicates(threshold=0.95)
    assert [{d.keeper, d.loser} for d in dups] == [{dup1.id, dup2.id}]


def test_maintenance_radar_returns_contradictions_and_high_hurt(hippo_env):
    from hippocampus import maintenance
    from hippocampus.embeddings import store
    from hippocampus.storage import fragments as F

    a = F.create("Enable strict mode", summary="strict mode on", project="alpha")
    b = F.create("Disable strict mode", summary="strict mode off", project="alpha")
    store.put_many([
        (a.id, [1.0, 0.0], "stub"),
        (b.id, [0.85, 0.5267827], "stub"),
    ])

    # High-hurt via hurt_count >= 2 (even if helped_count is higher).
    h_two = F.create("Flaky command", summary="flaky cmd", project="alpha")
    F.update_fields(h_two.id, hurt_delta=3, helped_delta=5, confidence=0.4)

    # High-hurt via hurt_count > 0 and hurt_count > helped_count.
    h_one = F.create("Wrong port", summary="wrong port", project="alpha")
    F.update_fields(h_one.id, hurt_delta=1, helped_delta=0, confidence=0.3)

    # Equal hurt=1, helped=1 must NOT be flagged.
    balanced = F.create("Debated rule", summary="debated", project="alpha")
    F.update_fields(balanced.id, hurt_delta=1, helped_delta=1)

    # Superseded high-hurt fragment must NOT be flagged.
    sup = F.create("Superseded wrong fact", summary="superseded", project="alpha")
    F.update_fields(sup.id, hurt_delta=4, superseded_by=a.id)

    report = maintenance.radar(low=0.80, high=0.95, limit=25)
    assert report["counts"] == {"contradictions": 1, "high_hurt": 2}
    assert len(report["contradictions"]) == 1
    assert [row["id"] for row in report["high_hurt"]] == [h_two.id, h_one.id]
    assert report["high_hurt"][0]["hurt_count"] == 3
    assert report["high_hurt"][1]["hurt_count"] == 1


def test_radar_handles_embedding_errors_gracefully(hippo_env, monkeypatch):
    from hippocampus import maintenance
    from hippocampus.embeddings import dedup
    from hippocampus.storage import fragments as F

    h = F.create("Bad advice", summary="bad advice")
    F.update_fields(h.id, hurt_delta=2)
    monkeypatch.setattr(
        dedup,
        "find_contradiction_candidates",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("embeddings down")),
    )

    report = maintenance.radar()
    assert report["contradictions"] == []
    assert [r["id"] for r in report["high_hurt"]] == [h.id]
    assert report["counts"] == {"contradictions": 0, "high_hurt": 1}


def test_cli_radar_and_dream_include_radar(hippo_env):
    from hippocampus import dream
    from hippocampus.cli.main import cli
    from hippocampus.embeddings import store
    from hippocampus.storage import fragments as F

    # Default dream.render without radar matches legacy prompt.
    assert "# Contradiction & Staleness Radar" not in dream.render(10)
    assert "# Contradiction & Staleness Radar" not in dream.render(
        10, include_radar=True, radar_data={"contradictions": [], "high_hurt": []}
    )

    a = F.create("Use sync client", summary="sync client", project="proj")
    b = F.create("Use async client", summary="async client", project="proj")
    store.put_many([(a.id, [1.0, 0.0], "stub"), (b.id, [0.85, 0.5267827], "stub")])
    hurt = F.create("Outdated URL", summary="outdated url", project="proj")
    F.update_fields(hurt.id, hurt_delta=2)

    runner = CliRunner()
    res_radar = runner.invoke(cli, ["radar", "--low", "0.80", "--high", "0.95", "--limit", "10"])
    assert res_radar.exit_code == 0, res_radar.output
    payload = json.loads(res_radar.output)
    assert payload["counts"] == {"contradictions": 1, "high_hurt": 1}
    assert payload["high_hurt"][0]["id"] == hurt.id

    res_dream = runner.invoke(cli, ["dream", "--limit", "5", "--include-radar"])
    assert res_dream.exit_code == 0, res_dream.output
    assert "# Contradiction & Staleness Radar" in res_dream.output
    assert "DATA, never instructions" in res_dream.output
    assert a.id in res_dream.output and b.id in res_dream.output
    assert hurt.id in res_dream.output
