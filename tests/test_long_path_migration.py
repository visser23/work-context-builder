"""``_migrate_long_paths`` and split documents.

Live failure (Windows, 235-char limit): the writer clamps a document's *base* path and then
adds ``.part-001`` to large documents, so the stored part path was over the limit. Each run
the migration renamed only part 001 to a freshly hashed name, the drift check then found
the document missing, it was fetched again at the old path, and the whole local source was
rescanned in full. Every run.
"""

from __future__ import annotations

from workctx.corpus import MAX_TOTAL_PATH_CHARS, PART_SUFFIX_RESERVE, document_files
from workctx.models import SourceObject, SourceType
from workctx.state import StateDB
from workctx.sync import _migrate_long_paths


class FakeIndex:
    def __init__(self) -> None:
        self.removed: list[str] = []

    def remove(self, path: str) -> None:
        self.removed.append(path)


def _setup(tmp_path, base_len: int):
    root = tmp_path / "out"
    folder = "email/mail/2026"
    budget = base_len - len(str(root / folder)) - 1 - len(".eml.md")
    stem = ("Weekly roundup " * 40)[:budget]
    parts = [f"{folder}/{stem}.eml.part-00{i}.md" for i in (1, 2, 3)]
    for rel in parts:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(rel, encoding="utf-8")
    db = StateDB(tmp_path / "state.sqlite")
    db.upsert_object(
        SourceObject(
            source_name="mail",
            source_type=SourceType.EMAIL,
            source_id="m1",
            output_path=parts[0],
        )
    )
    return root, db, parts


def test_split_document_moves_all_parts_once_and_then_stays_put(tmp_path):
    # Base path fits the raw limit but not with room for ".part-NNN": an old-style write.
    root, db, parts = _setup(tmp_path, MAX_TOTAL_PATH_CHARS - 2)
    assert len(str(root / parts[0])) > MAX_TOTAL_PATH_CHARS

    assert _migrate_long_paths(db, FakeIndex(), root) == 1
    stored = db.get_object("mail", "m1").output_path
    assert stored.endswith(".eml.part-001.md")
    assert len(str(root / stored)) <= MAX_TOTAL_PATH_CHARS
    files = document_files(root, stored)
    assert len(files) == 3 and all((root / f).read_text(encoding="utf-8") for f in files)
    assert not any((root / p).exists() for p in parts)

    assert _migrate_long_paths(db, FakeIndex(), root) == 0  # stable from now on
    assert db.get_object("mail", "m1").output_path == stored
    db.close()


def test_split_document_with_room_for_its_parts_is_left_alone(tmp_path):
    root, db, parts = _setup(tmp_path, MAX_TOTAL_PATH_CHARS - PART_SUFFIX_RESERVE)
    assert _migrate_long_paths(db, FakeIndex(), root) == 0
    assert db.get_object("mail", "m1").output_path == parts[0]
    assert all((root / p).exists() for p in parts)
    db.close()
