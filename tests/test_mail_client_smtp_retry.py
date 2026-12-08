# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Loopback SMTP regressions for phase-aware retry and lost-acknowledgment handling."""

from email.message import EmailMessage
from pathlib import Path
from smtplib import (
    SMTPAuthenticationError,
    SMTPConnectError,
    SMTPDataError,
    SMTPRecipientsRefused,
    SMTPResponseException,
    SMTPSenderRefused,
    SMTPServerDisconnected,
)
import shutil
import socket
import ssl
import subprocess
import threading
from typing import List, Optional
from unittest.mock import MagicMock

import pytest

from patchwise.mail_handler import handler, mail_client
from patchwise.mail_handler.config import ImapConfig, MailConfig, SmtpConfig
from patchwise.mail_handler.mail_client import (
    MailClient,
    SMTPDeliveryUnknownError,
    _TrackedSMTP_SSL,
)
from patchwise.utils import decorators


@pytest.fixture(scope="module")
def loopback_tls_cert(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Generate a self-signed certificate for loopback TLS SMTP tests."""
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl CLI is required for loopback TLS SMTP tests")
    cert_dir = tmp_path_factory.mktemp("smtp_tls")
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    cfg_path = cert_dir / "openssl.cnf"
    cfg_path.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ext\n"
        "prompt = no\n\n"
        "[dn]\n"
        "CN = 127.0.0.1\n\n"
        "[v3_ext]\n"
        "subjectAltName = IP:127.0.0.1\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-config",
            str(cfg_path),
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


class _LoopbackSMTPServer:
    """Minimal threaded SMTP/SMTPS server with scripted per-attempt behavior.

    Each entry in *behaviors* is a dictionary overriding protocol replies or
    forcing disconnects on that connection attempt (0-indexed; the last entry is
    reused if more attempts arrive):

    - ``banner``: initial greeting line (default ``"220 localhost ESMTP"``)
    - ``starttls_reply``: reply to ``STARTTLS`` (default ``"220 Ready"``)
    - ``auth_reply``: reply to ``AUTH`` (default ``"235 Auth OK"``)
    - ``mail_reply``: reply to ``MAIL FROM`` (default ``"250 OK"``)
    - ``rcpt_replies``: list of replies to ``RCPT TO`` (default ``["250 OK"]``)
    - ``data_reply``: reply to ``DATA`` or ``"disconnect"`` (default ``"354 Go ahead"``)
    - ``final_reply``: reply after ``<CRLF>.<CRLF>``, ``"disconnect"``,
      ``"multiline_disconnect"``, or raw string (default ``"250 OK"``)
    - ``save_on_data``: whether to record the received message body upon seeing
      ``<CRLF>.<CRLF>`` (default ``True`` when ``final_reply`` is ``"250 OK"``,
      ``"disconnect"``, or ``"multiline_disconnect"``)
    - ``quit_reply``: reply to ``QUIT`` or ``"disconnect"`` (default ``"221 Bye"``)
    """

    def __init__(
        self,
        cert_path: Path,
        key_path: Path,
        *,
        implicit_tls: bool,
        behaviors: List[dict],
    ) -> None:
        self._implicit_tls = implicit_tls
        self._behaviors = behaviors
        self._ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._sock.listen(16)
        self._sock.settimeout(0.02)

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.connections: int = 0
        self.mailbox: List[bytes] = []
        self._workers: List[threading.Thread] = []
        self._accept_thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> "_LoopbackSMTPServer":
        self._accept_thread.start()
        return self

    def __exit__(self, *args) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._accept_thread.join(timeout=2.0)
        for worker in self._workers:
            worker.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                attempt = self.connections
                self.connections += 1
            behavior = self._behaviors[min(attempt, len(self._behaviors) - 1)]
            worker = threading.Thread(
                target=self._handle_client, args=(conn, behavior), daemon=True
            )
            self._workers.append(worker)
            worker.start()

    @staticmethod
    def _send_line(sock: socket.socket, line: str) -> None:
        sock.sendall((line + "\r\n").encode("ascii"))

    @staticmethod
    def _read_line(rfile) -> Optional[bytes]:
        try:
            line = rfile.readline()
        except OSError:
            return None
        return line if line else None

    def _handle_client(self, raw_conn: socket.socket, behavior: dict) -> None:
        conn: socket.socket = raw_conn
        conn.settimeout(5.0)
        try:
            if self._implicit_tls:
                conn = self._ssl_ctx.wrap_socket(conn, server_side=True)
            rfile = conn.makefile("rb")
            banner = behavior.get("banner", "220 localhost ESMTP")
            if banner == "disconnect":
                return
            self._send_line(conn, banner)
            if not banner.startswith("220"):
                return

            rcpt_index = 0
            while True:
                raw_line = self._read_line(rfile)
                if raw_line is None:
                    return
                cmd_line = raw_line.decode("ascii", errors="replace").strip()
                upper = cmd_line.upper()

                if upper.startswith("EHLO") or upper.startswith("HELO"):
                    caps = ["250-localhost", "250-AUTH PLAIN"]
                    if not self._implicit_tls and not isinstance(conn, ssl.SSLSocket):
                        caps.append("250-STARTTLS")
                    caps.append("250 8BITMIME")
                    for cap in caps:
                        self._send_line(conn, cap)
                elif upper == "STARTTLS":
                    reply = behavior.get("starttls_reply", "220 Ready to start TLS")
                    if reply == "disconnect":
                        return
                    self._send_line(conn, reply)
                    if reply.startswith("220"):
                        rfile.close()
                        conn = self._ssl_ctx.wrap_socket(conn, server_side=True)
                        rfile = conn.makefile("rb")
                elif upper.startswith("AUTH"):
                    reply = behavior.get("auth_reply", "235 Authentication successful")
                    if reply == "disconnect":
                        return
                    self._send_line(conn, reply)
                elif upper.startswith("MAIL FROM:"):
                    reply = behavior.get("mail_reply", "250 OK")
                    if reply == "disconnect":
                        return
                    self._send_line(conn, reply)
                elif upper.startswith("RCPT TO:"):
                    replies = behavior.get("rcpt_replies", ["250 OK"])
                    reply = replies[min(rcpt_index, len(replies) - 1)]
                    rcpt_index += 1
                    if reply == "disconnect":
                        return
                    self._send_line(conn, reply)
                elif upper == "DATA":
                    data_reply = behavior.get(
                        "data_reply", "354 End data with <CR><LF>.<CR><LF>"
                    )
                    if data_reply == "disconnect":
                        return
                    self._send_line(conn, data_reply)
                    if not data_reply.startswith("354"):
                        continue

                    chunks: List[bytes] = []
                    while True:
                        line = self._read_line(rfile)
                        if line is None:
                            return
                        if line == b".\r\n":
                            break
                        chunks.append(line)

                    final_reply = behavior.get("final_reply", "250 OK")
                    default_save = final_reply in (
                        "250 OK",
                        "disconnect",
                        "multiline_disconnect",
                        "hang",
                    ) or final_reply.startswith("250 ")
                    if behavior.get("save_on_data", default_save):
                        with self._lock:
                            self.mailbox.append(b"".join(chunks))

                    if final_reply == "disconnect":
                        return
                    if final_reply == "multiline_disconnect":
                        self._send_line(conn, "250-Queued")
                        return
                    if final_reply == "hang":
                        self._stop.wait(timeout=5.0)
                        return
                    self._send_line(conn, final_reply)
                elif upper == "RSET":
                    self._send_line(conn, "250 OK")
                elif upper == "QUIT":
                    quit_reply = behavior.get("quit_reply", "221 Bye")
                    if quit_reply != "disconnect":
                        self._send_line(conn, quit_reply)
                    return
                else:
                    self._send_line(conn, "250 OK")
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
    cert_path: Path,
    port: int,
    *,
    ssl_enabled: bool,
    send: bool = True,
) -> MailClient:
    """Create a MailClient wired to the loopback SMTP server with no IMAP/sleep."""

    def _client_ssl_context(*args, **kwargs) -> ssl.SSLContext:
        return ssl.create_default_context(cafile=str(cert_path))

    monkeypatch.setattr(ssl, "_create_stdlib_context", _client_ssl_context)
    monkeypatch.setattr(decorators.time, "sleep", lambda _secs: None)
    monkeypatch.setattr(MailClient, "_imap_open", lambda self: None)

    cfg = MailConfig(
        email="patchwise@example.com",
        password="",
        from_email="Patchwise <patchwise@example.com>",
        accepted_sender_domains=["example.com"],
        accepted_lists=["list@example.com"],
        deprecated_lists={},
        always_cc=[],
        additional_cc=[],
        send_mode=1,
        imap=ImapConfig(server="127.0.0.1", port=993, ssl=True),
        smtp=SmtpConfig(server="127.0.0.1", port=port, ssl=ssl_enabled),
    )
    return MailClient(cfg, send=send)


def _incoming_patch_email() -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "Developer <dev@example.com>"
    msg["To"] = "list@example.com"
    msg["Subject"] = "[PATCH] example: fix race"
    msg["Message-Id"] = "<patch-1@example.com>"
    msg.set_content("diff --git a/foo.c b/foo.c\n")
    return msg


@pytest.mark.parametrize("ssl_enabled", [True, False], ids=["smtp-ssl", "starttls"])
def test_send_response_succeeds_on_250(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
    ssl_enabled: bool,
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path, key_path, implicit_tls=ssl_enabled, behaviors=[{}]
    ) as server:
        client = _make_client(
            monkeypatch, cert_path, server.port, ssl_enabled=ssl_enabled
        )
        client.send_response(_incoming_patch_email(), "Looks good.")

    assert server.connections == 1
    assert len(server.mailbox) == 1


@pytest.mark.parametrize("ssl_enabled", [True, False], ids=["smtp-ssl", "starttls"])
def test_send_response_retries_disconnect_before_354(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
    ssl_enabled: bool,
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=ssl_enabled,
        behaviors=[{"data_reply": "disconnect"}, {}],
    ) as server:
        client = _make_client(
            monkeypatch, cert_path, server.port, ssl_enabled=ssl_enabled
        )
        client.send_response(_incoming_patch_email(), "Retry before DATA body.")

    assert server.connections == 2
    assert len(server.mailbox) == 1


@pytest.mark.parametrize("ssl_enabled", [True, False], ids=["smtp-ssl", "starttls"])
def test_send_response_does_not_retry_after_lost_final_ack(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    loopback_tls_cert: tuple[Path, Path],
    ssl_enabled: bool,
) -> None:
    """Regression for #148: lost 250 OK after DATA terminator must not resend."""
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=ssl_enabled,
        behaviors=[{"final_reply": "disconnect"}, {}],
    ) as server:
        client = _make_client(
            monkeypatch, cert_path, server.port, ssl_enabled=ssl_enabled
        )
        with caplog.at_level("ERROR", logger=mail_client.logger.name):
            with pytest.raises(SMTPDeliveryUnknownError) as exc_info:
                client.send_response(
                    _incoming_patch_email(), "Review finding on foo.c."
                )

    assert server.connections == 1
    assert len(server.mailbox) == 1
    assert isinstance(exc_info.value.__cause__, SMTPServerDisconnected)
    assert "<patch-1@example.com>" in str(exc_info.value)
    assert "dev@example.com" in str(exc_info.value)
    assert any("delivery status unknown" in rec.message for rec in caplog.records)


def test_send_response_does_not_retry_on_truncated_multiline_final_ack(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"final_reply": "multiline_disconnect"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        with pytest.raises(SMTPDeliveryUnknownError):
            client.send_response(_incoming_patch_email(), "Body.")

    assert server.connections == 1
    assert len(server.mailbox) == 1


def test_send_response_does_not_retry_on_malformed_final_reply(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"final_reply": "GARBAGE", "save_on_data": True}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        with pytest.raises(SMTPDeliveryUnknownError):
            client.send_response(_incoming_patch_email(), "Body.")

    assert server.connections == 1
    assert len(server.mailbox) == 1


@pytest.mark.parametrize(
    "first_behavior",
    [
        {"final_reply": "451 Temporary local problem"},
        {"final_reply": "421 Service closing transmission channel"},
        {"data_reply": "451 Temporary DATA deferral"},
        {"mail_reply": "451 Temporary sender error"},
        {"rcpt_replies": ["450 Greylisted, try again"]},
        {"auth_reply": "454 Temporary authentication failure"},
        {"banner": "421 Too many connections"},
    ],
    ids=[
        "final-451",
        "final-421",
        "data-451",
        "mail-451",
        "rcpt-450",
        "auth-454",
        "banner-421",
    ],
)
def test_send_response_retries_explicit_4xx_rejections(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
    first_behavior: dict,
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[first_behavior, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        client.send_response(_incoming_patch_email(), "Retryable 4xx.")

    assert server.connections == 2
    assert len(server.mailbox) == 1


@pytest.mark.parametrize(
    "behavior, expected_exc",
    [
        ({"final_reply": "550 Message rejected"}, SMTPDataError),
        ({"data_reply": "554 Transaction failed"}, SMTPDataError),
        ({"mail_reply": "550 Sender rejected"}, SMTPSenderRefused),
        ({"rcpt_replies": ["550 No such user"]}, SMTPRecipientsRefused),
        (
            {"auth_reply": "535 Authentication credentials invalid"},
            SMTPAuthenticationError,
        ),
        ({"banner": "554 Access denied"}, SMTPConnectError),
    ],
    ids=[
        "final-550",
        "data-554",
        "mail-550",
        "rcpt-550",
        "auth-535",
        "banner-554",
    ],
)
def test_send_response_stops_immediately_on_permanent_5xx(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
    behavior: dict,
    expected_exc: type[Exception],
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[behavior, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        with pytest.raises(expected_exc):
            client.send_response(_incoming_patch_email(), "Permanent 5xx.")

    assert server.connections == 1
    assert len(server.mailbox) == 0


def test_send_response_does_not_retry_on_timeout_waiting_for_final_ack(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    """Timeout waiting for final 250 OK after DATA terminator must not resend."""
    cert_path, key_path = loopback_tls_cert
    monkeypatch.setattr(
        mail_client,
        "_TrackedSMTP_SSL",
        lambda host, port: _TrackedSMTP_SSL(host, port, timeout=0.2),
    )
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"final_reply": "hang"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        with pytest.raises(SMTPDeliveryUnknownError):
            client.send_response(_incoming_patch_email(), "Slow server body.")

    assert server.connections == 1
    assert len(server.mailbox) == 1


def test_send_response_retries_starttls_454_and_stops_on_501(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=False,
        behaviors=[{"starttls_reply": "454 TLS temporarily unavailable"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=False)
        client.send_response(_incoming_patch_email(), "Transient STARTTLS failure.")

    assert server.connections == 2
    assert len(server.mailbox) == 1

    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=False,
        behaviors=[{"starttls_reply": "501 Syntax error"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=False)
        with pytest.raises(SMTPResponseException) as exc_info:
            client.send_response(_incoming_patch_email(), "Permanent STARTTLS error.")

    assert exc_info.value.smtp_code == 501
    assert server.connections == 1
    assert len(server.mailbox) == 0


def test_send_response_partial_rcpt_refusal_warns_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    """When one recipient is accepted and another gets 550, do not resend."""
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"rcpt_replies": ["250 OK", "550 No such user"]}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        client._config.always_cc = ["missing@example.com"]
        with caplog.at_level("WARNING", logger=mail_client.logger.name):
            client.send_response(_incoming_patch_email(), "Partial refusal.")

    assert server.connections == 1
    assert len(server.mailbox) == 1
    assert any("refused some recipients" in rec.message for rec in caplog.records)


def test_send_response_retries_mixed_rcpt_550_and_421_before_data(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    """A 421 during RCPT TO aborts before DATA, so retrying is safe."""
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[
            {"rcpt_replies": ["550 Bad recipient", "421 Service closing"]},
            {"rcpt_replies": ["550 Bad recipient", "250 OK"]},
        ],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        client._config.always_cc = ["valid-cc@example.com"]
        client.send_response(_incoming_patch_email(), "Retry after RCPT 421.")

    assert server.connections == 2
    assert len(server.mailbox) == 1


def test_send_response_ignores_quit_error_after_250_acceptance(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    """A 421 or drop during QUIT must not retry an already-accepted message."""
    cert_path, key_path = loopback_tls_cert
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"quit_reply": "421 Closing unexpectedly"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        client.send_response(_incoming_patch_email(), "Accepted before QUIT error.")

    assert server.connections == 1
    assert len(server.mailbox) == 1


def test_send_patch_does_not_retry_after_lost_final_ack(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    cert_path, key_path = loopback_tls_cert
    mbox = (
        "From: Patchwise <patchwise@example.com>\n"
        "Subject: [PATCH] fix\n\n"
        "diff --git a/a.c b/a.c\n"
    )
    with _LoopbackSMTPServer(
        cert_path,
        key_path,
        implicit_tls=True,
        behaviors=[{"final_reply": "disconnect"}, {}],
    ) as server:
        client = _make_client(monkeypatch, cert_path, server.port, ssl_enabled=True)
        with pytest.raises(SMTPDeliveryUnknownError):
            client.send_patch(_incoming_patch_email(), mbox)

    assert server.connections == 1
    assert len(server.mailbox) == 1


def test_send_false_uses_dummy_smtp(
    monkeypatch: pytest.MonkeyPatch,
    loopback_tls_cert: tuple[Path, Path],
) -> None:
    cert_path, _ = loopback_tls_cert
    client = _make_client(monkeypatch, cert_path, port=1, ssl_enabled=True, send=False)
    reply = client.send_response(_incoming_patch_email(), "Dry run.")
    assert reply["To"] == "Developer <dev@example.com>"


def test_process_mail_stops_without_flagging_on_unknown_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown SMTP outcome must bubble out so watch mode pauses without flagging."""
    incoming = _incoming_patch_email()
    fake_client = MagicMock(spec=MailClient)
    fake_client.search.return_value = [101]
    fake_client.fetch_message.return_value = incoming
    fake_client.send_response.side_effect = SMTPDeliveryUnknownError("lost 250 OK")

    fake_review = MagicMock()
    monkeypatch.setattr(handler, "STATIC_ANALYSIS_REVIEWS", [type(fake_review)])
    monkeypatch.setattr(handler, "LLM_REVIEWS", [])
    monkeypatch.setattr(
        handler, "get_patch_series", lambda msg, _c: ([msg], None, None)
    )
    monkeypatch.setattr(
        handler,
        "test_patch_from_mail",
        lambda *_a, **_kw: MagicMock(results={fake_review: "warning"}, commit="abc123"),
    )

    cfg = MailConfig(
        email="patchwise@example.com",
        password="",
        from_email="Patchwise <patchwise@example.com>",
        accepted_sender_domains=["example.com"],
        accepted_lists=["list@example.com"],
        deprecated_lists={},
        always_cc=[],
        additional_cc=[],
        send_mode=1,
        imap=ImapConfig(server="127.0.0.1", port=993, ssl=True),
        smtp=SmtpConfig(server="127.0.0.1", port=465, ssl=True),
    )

    with pytest.raises(SMTPDeliveryUnknownError):
        handler.process_mail(fake_client, [b"UNFLAGGED"], {"Checkpatch"}, cfg)

    fake_client.mark_as_processed.assert_not_called()


def test_retry_should_retry_predicate_stops_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: List[int] = []
    monkeypatch.setattr(decorators.time, "sleep", sleeps.append)
    calls = 0

    @decorators.retry(
        max_retries=5,
        exceptions=(ValueError,),
        should_retry=lambda exc: "retry" in str(exc),
    )
    def flaky(msg: str) -> str:
        nonlocal calls
        calls += 1
        raise ValueError(msg)

    with pytest.raises(ValueError, match="permanent"):
        flaky("permanent")

    assert calls == 1
    assert sleeps == []

    calls = 0
    with pytest.raises(ValueError, match="retry"):
        flaky("retry")

    assert calls == 5
    assert sleeps == [1, 2, 4, 8]
