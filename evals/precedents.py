"""Reconstructed experiments for pinned parent revisions. No model or network."""
from pathlib import Path
import sys
from unittest.mock import patch


def imports_both():
    from agent_sync import nli

    with patch("builtins.__import__", return_value=object()) as load:
        backend = nli.available_nli_backend()
    assert backend == "transformers"
    assert [c.args[0] for c in load.call_args_list] == ["transformers", "torch"]


def imports_missing():
    from agent_sync import nli

    with patch("builtins.__import__", side_effect=ImportError) as load:
        backend = nli.available_nli_backend()
    assert backend is None
    load.assert_called_once_with("transformers")


def legacy_partial():
    from agent_sync import review_runner

    root = Path.cwd()
    notes = root / "Docs" / "Handoffs"
    notes.mkdir(parents=True)
    (notes / "note.md").write_text("## Findings\n```findings\n[]\n```\n", encoding="utf-8")
    review_runner._save(root, {"run_id": "d" * 32, "kind": "review", "status": "completed",
                               "summary": "Saved", "handoff": "Docs/Handoffs/note.md"})
    row = review_runner.recent(root)[0]
    assert row["summary"] == "Saved" and "findings" not in row


def portable_siblings():
    from agent_sync import review_runner

    # Supply Git plumbing output so the two spellings survive on every host.
    listing = b"100644 blob a\tLib/a.txt\0" b"100644 blob b\tlib/b.txt\0"
    batch = b"a blob 1\nA\nb blob 1\nB\n"
    with patch.object(review_runner, "_git_bytes", side_effect=[listing, batch]):
        dest = review_runner._export_commit(Path.cwd(), "fixture", "export")
    assert (dest / "Lib/a.txt").read_bytes() == b"A"
    assert (dest / "lib/b.txt").read_bytes() == b"B"


PROBES = {fn.__name__: fn for fn in (
    imports_both, imports_missing, legacy_partial, portable_siblings,
)}

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd() / "src"))
    for name in sys.argv[1:]:
        PROBES[name]()
