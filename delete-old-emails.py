#!/usr/bin/env python3

# SPDX-License-Identifier: BSD-2-Clause

import argparse
from datetime import datetime, timezone, timedelta
import configparser
import imaplib
import mailbox
import os
import email
import syslog
import ssl

__version__ = '1.1'


def Process(config):
    backup_type = config["backup"]["type"].strip().lower()
    if backup_type not in {"maildir", "none"}:
        raise ValueError(
            f"Backup type must be `Maildir` or `none`, found: '{backup_type}'")

    processTime = datetime.now(timezone.utc)
    cutoffTime = processTime - timedelta(
        days=int(config["options"]["min_age"])
    )

    conn = imaplib.IMAP4_SSL(config["mailbox"]["server"],
                             ssl_context=ssl.create_default_context())
    conn.login(config["mailbox"]["username"], config["mailbox"]["password"])
    _, capabilities = conn.capability()
    if b"UIDPLUS" not in capabilities[0].upper().split():
        conn.logout()
        raise RuntimeError("Server must support UIDPLUS")
    conn.select()

    _, data = conn.uid(
        "SEARCH", "(BEFORE {})".format(cutoffTime.strftime("%d-%b-%Y"))
    )
    if data != [b""]:
        uids = data[0].split()
        # Back them up first
        if backup_type == "maildir":
            os.makedirs(config["backup"]["path"], exist_ok=True)

            md = mailbox.Maildir(config["backup"]["path"])
            md.lock()
            folder = md.add_folder(processTime.strftime("%d-%b-%Y-%H:%M:%S"))

            for uid in uids:
                _, maildata = conn.uid("FETCH", uid, "(RFC822)")
                message = email.message_from_bytes(maildata[0][1])
                folder.add(message)
            md.flush()
            md.unlock()
            syslog.syslog("Backed up {} e-mails".format(len(uids)))
        else:
            syslog.syslog("No backup option specified, skipping backup")

        for uid in uids:
            conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            conn.uid("EXPUNGE", uid)
        syslog.syslog("Deleted {} e-mails".format(len(uids)))
    else:
        syslog.syslog("No old e-mails found")

    conn.logout()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("-config", nargs="+", required=True)

    args = parser.parse_args()

    for conf in args.config:
        syslog.syslog("Processing configuration '{}'".format(conf))
        cp = configparser.ConfigParser()
        with open(conf) as file_handle:
            cp.read_file(file_handle)
            Process(cp)
