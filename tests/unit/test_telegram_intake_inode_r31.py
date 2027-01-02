"""The intake sidecar must not open another database through a hard-link alias."""

import os

import pytest

from knowledge_factory.ingest.telegram_intake import TelegramIntakeStore


@pytest.mark.parametrize("initialized", [False, True])
def test_intake_refuses_hardlinked_file_without_mutating_original(tmp_path, initialized):
    tmp_path.chmod(0o700)
    original = tmp_path / "unrelated.sqlite3"
    if initialized:
        with TelegramIntakeStore(original):
            pass
    else:
        original.touch(mode=0o600)
    original_bytes = original.read_bytes()

    separate = tmp_path / "intake"
    separate.mkdir(mode=0o700)
    alias = separate / "telegram.sqlite3"
    os.link(original, alias)
    assert original.stat().st_nlink == alias.stat().st_nlink == 2

    intake = TelegramIntakeStore(alias)
    with pytest.raises(ValueError, match="expected private regular file"), intake:
        pass

    assert original.read_bytes() == original_bytes
    assert alias.read_bytes() == original_bytes


def test_intake_accepts_single_link_on_reopen(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "telegram.sqlite3"
    with TelegramIntakeStore(path):
        pass
    assert path.stat().st_nlink == 1
    with TelegramIntakeStore(path):
        pass
