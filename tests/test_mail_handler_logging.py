# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

from argparse import Namespace
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from patchwise.mail_handler import cli, handler
from patchwise.mail_handler.mail_client import MailClient


def test_mail_error_attaches_configured_log_file(tmp_path, monkeypatch):
    args = Namespace(
        all=True,
        message_id=None,
        since=None,
        before=None,
        reviews=["AiCodeReview"],
        send=False,
        watch=False,
        fix=False,
        log_file=str(tmp_path / "mail-review.log"),
    )
    config = SimpleNamespace(
        imap=SimpleNamespace(server="imap.example.invalid", port=993),
        smtp=SimpleNamespace(server="smtp.example.invalid", port=465),
        from_email="Patchwise <bot@example.invalid>",
        accepted_sender_domains=["example.invalid"],
        accepted_lists=["list@example.invalid"],
        deprecated_lists={},
    )
    message = EmailMessage()
    message["From"] = "author@example.invalid"
    message["To"] = "list@example.invalid"
    message["Subject"] = "[PATCH] test change"
    message["Message-Id"] = "<patch@example.invalid>"
    message.set_content("Patch body")
    client = Mock(spec=MailClient)
    client.search.return_value = [1]
    client.fetch_message.return_value = message
    monkeypatch.setattr(cli.MailConfig, "load", Mock(return_value=config))
    monkeypatch.setattr(cli, "MailClient", Mock(return_value=client))
    failure = RuntimeError("review failed")
    monkeypatch.setattr(handler, "test_patch_from_mail", Mock(side_effect=failure))

    with pytest.raises(RuntimeError) as raised:
        cli.run_mail_mode(args)

    assert raised.value is failure
    client.send_response.assert_called_once()
    assert client.send_response.call_args.kwargs["attachment"] == args.log_file
