"""Revocation remains effective even before the first Telegram text import."""

import json
from dataclasses import replace

import pytest

from knowledge_factory.ingest import telegram_intake
from knowledge_factory.ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore

APPROVED = ApprovedTelegramSource(987654321, "DemoNews", "fixture-approved", True)
REVOKED = replace(APPROVED, allow_offline_text=False)


def _export(*messages, channel=APPROVED.channel_id):
    return json.dumps({"type": "public_channel", "id": channel, "messages": messages}).encode()


MESSAGE = {"type": "message", "id": 1, "date_unixtime": "1798761600", "text": "Public text"}


@pytest.mark.parametrize("empty_import", [False, True])
def test_preimport_revocation_survives_restart(tmp_path, empty_import):
    tmp_path.chmod(0o700)
    path = tmp_path / "telegram.sqlite3"
    with TelegramIntakeStore(path) as intake:
        if empty_import:
            assert intake.import_public_export(_export(), approval=APPROVED).new_messages == 0
        intake.fence_source(revoked=REVOKED)
        intake.fence_source(revoked=REVOKED)
    with TelegramIntakeStore(path) as intake:
        with pytest.raises(ValueError, match="source is fenced"):
            intake.import_public_export(_export(MESSAGE), approval=APPROVED)
        with pytest.raises(ValueError, match="source is fenced"):
            intake.ready_sources(approval=APPROVED)
        with pytest.raises(ValueError, match="source is fenced"):
            intake.status(approval=APPROVED)
        assert intake._capacity() == (0, 0, 0)
        with pytest.raises(ValueError, match="revocation does not match"):
            intake.fence_source(revoked=replace(REVOKED, approval_ref="changed-ref"))


def test_source_cap_includes_preimport_tombstones(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(telegram_intake, "MAX_INTAKE_SOURCES", 1)
    path = tmp_path / "telegram.sqlite3"
    second = replace(APPROVED, channel_id=APPROVED.channel_id + 1)
    with TelegramIntakeStore(path) as intake:
        intake.fence_source(revoked=REVOKED)
        intake.fence_source(revoked=REVOKED)
        with pytest.raises(ValueError, match="intake capacity"):
            intake.fence_source(revoked=replace(second, allow_offline_text=False))
        with pytest.raises(ValueError, match="intake capacity"):
            intake.import_public_export(
                _export(MESSAGE, channel=second.channel_id), approval=second
            )
        assert intake.status(approval=second).ready == 0
