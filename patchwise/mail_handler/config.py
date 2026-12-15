# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Typed view of the `mail:` block in patchwise's config."""

from dataclasses import dataclass
from typing import Dict, List

from patchwise.utils.config import parse_config


@dataclass
class ImapConfig:
    server: str
    port: int
    ssl: bool


@dataclass
class SmtpConfig:
    server: str
    port: int
    ssl: bool


@dataclass
class DeprecatedList:
    replacement: str
    message: str


@dataclass
class MailConfig:
    email: str
    password: str
    from_email: str
    accepted_sender_domains: List[str]
    accepted_lists: List[str]
    deprecated_lists: Dict[str, DeprecatedList]
    always_cc: List[str]
    additional_cc: List[str]
    send_mode: int
    imap: ImapConfig
    smtp: SmtpConfig

    @classmethod
    def load(cls) -> "MailConfig":
        raw = parse_config()["mail"]
        imap, smtp = raw["imap"], raw["smtp"]
        return cls(
            email=raw["email"],
            password=raw["password"],
            from_email=raw["from_email"],
            accepted_sender_domains=raw["accepted_sender_domains"],
            accepted_lists=raw["accepted_lists"],
            deprecated_lists={
                address: DeprecatedList(**info)
                for address, info in raw["deprecated_lists"].items()
            },
            always_cc=raw["always_cc"],
            additional_cc=raw["additional_cc"],
            send_mode=raw["send_mode"],
            imap=ImapConfig(imap["server"], imap["port"], imap["ssl"]),
            smtp=SmtpConfig(smtp["server"], smtp["port"], smtp["ssl"]),
        )
