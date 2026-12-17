#!/usr/bin/python3 -I
"""Restore missing links for clients already present in remote inbound settings."""

import json
import sqlite3
import sys


def restore_links(web, panel, username, email, inbound_ids):
    # Read the last committed identity while Web3X holds its save transaction.
    active = web.execute(
        "SELECT 1 FROM user WHERE username = ? AND email = ? AND deleted_at IS NULL",
        (username, email),
    ).fetchall()
    if len(active) != 1:
        raise ValueError("Expected one active Web3X account")

    panel.row_factory = sqlite3.Row
    with panel:
        panel.execute("BEGIN IMMEDIATE")
        client, = panel.execute(
            "SELECT * FROM clients WHERE email = ? COLLATE NOCASE", (email,)
        ).fetchall()
        if client["email"] != email or client["comment"] != username:
            raise ValueError("Panel client identity mismatch")

        for inbound_id in inbound_ids:
            if panel.execute(
                "SELECT 1 FROM client_inbounds WHERE client_id = ? AND inbound_id = ?",
                (client["id"], inbound_id),
            ).fetchone():
                continue
            inbound, = panel.execute(
                "SELECT settings FROM inbounds WHERE id = ? AND enable = 1 AND node_id IS NOT NULL",
                (inbound_id,),
            ).fetchall()
            stored, = [
                row for row in json.loads(inbound["settings"]).get("clients", [])
                if isinstance(row, dict) and row.get("email") == email
            ]
            identity_fields = {"id": "uuid", "subId": "sub_id", "comment": "comment"}
            if any(not stored.get(key) or stored[key] != client[field]
                   for key, field in identity_fields.items()):
                raise ValueError("Remote client identity mismatch")
            if any(stored.get(key) and client[key] and stored[key] != client[key]
                   for key in ("password", "auth")):
                raise ValueError("Remote client credentials mismatch")
            if (stored.get("flow") or "") != (client["flow"] or ""):
                raise ValueError("Remote client flow mismatch")
            panel.execute(
                "INSERT INTO client_inbounds (client_id, inbound_id, flow_override, created_at) "
                "VALUES (?, ?, '', CAST(strftime('%s', 'now') AS INTEGER) * 1000)",
                (client["id"], inbound_id),
            )


def main():
    username, email, inbound_ids = json.loads(sys.stdin.buffer.read(65537))
    if (
        not isinstance(username, str) or not username
        or not isinstance(email, str) or not email
        or not isinstance(inbound_ids, list) or not inbound_ids
        or any(type(value) is not int or not 0 < value < 2**63 for value in inbound_ids)
    ):
        raise ValueError("Invalid repair request")
    web = sqlite3.connect("file:/usr/web/web3x/instance/users.db?mode=ro", uri=True)
    panel = sqlite3.connect("file:/etc/x-ui/x-ui.db?mode=rw", uri=True, timeout=5)
    try:
        restore_links(web, panel, username, email, inbound_ids)
    finally:
        panel.close()
        web.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, sqlite3.Error):
        sys.exit("Unable to restore verified x-ui inbound links")
