import tempfile
from pathlib import Path

from dashforge.db import Database


def test_add_dedupe_and_claim():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        assert db.add_key("sk-" + "a" * 32, "standard", repo="r", path=".env", confidence=0.8)
        assert not db.add_key("sk-" + "a" * 32, "standard", repo="r2", path=".env", confidence=0.9)
        row = db.get_key("sk-" + "a" * 32)
        assert row["provenance"] == 2
        claimed = db.claim_key()
        assert claimed is not None
        assert claimed["status"] == "checking"
        assert db.claim_key() is None
        db.finish_key(
            claimed["key"], "working", region="intl", best_model="qwen4-max",
            models={"qwen4-max": {"ok": True}}, next_check="2999-01-01T00:00:00Z",
            proof={"content": "FORGE_OK"},
        )
        stats = db.stats()
        assert stats["by_status"]["working"] == 1
        assert stats["working_by_model"]["qwen4-max"] == 1
        db.close()


def test_queries_and_blobs():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        assert db.enqueue_queries([("q1", "code", 10, 0, None)]) == 1
        assert db.enqueue_queries([("q1", "code", 10, 0, None)]) == 0
        q = db.next_query(["code"])
        assert q["q"] == "q1"
        assert db.mark_blob("sha1", "r", "p") is True
        assert db.mark_blob("sha1", "r", "p") is False
        db.close()
