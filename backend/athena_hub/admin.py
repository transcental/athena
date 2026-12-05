"""Admin CLI, run inside the container: python -m athena_hub.admin <command>

  token frame|receiver|agent <name>   create a token (printed once)
  clients                             list clients
  revoke <client-id>                  revoke a client
"""
import os
import sys
from pathlib import Path

from . import auth, db


def main(argv: list[str]) -> int:
    db_path = Path(os.environ.get("ATHENA_DATA_DIR", "/data")) / "hub.db"
    db.migrate(db_path)
    if len(argv) >= 3 and argv[0] == "token" and argv[1] in ("frame", "receiver", "agent"):
        with db.closing(db.connect(db_path)) as c, db.transaction(c):
            client_id, token = auth.create_client(c, argv[1], " ".join(argv[2:]))
            auth.audit(c, None, f"cli_token_{argv[1]}", client_id)
        print(f"client {client_id}\ntoken  {token}\n(shown once; store it now)")
        return 0
    if argv[:1] == ["clients"]:
        with db.closing(db.connect(db_path)) as c:
            for r in c.execute("SELECT c.id, c.kind, c.name, p.name AS person, c.last_seen_at, c.revoked_at, c.expires_at"
                               " FROM clients c LEFT JOIN people p ON p.id = c.person_id ORDER BY c.created_at"):
                state = "revoked" if r["revoked_at"] else ("expires " + r["expires_at"] if r["expires_at"] else "active")
                print(f"{r['id']}  {r['kind']:8}  {r['name']:<24} {r['person'] or '':<16} last seen {r['last_seen_at'] or 'never'}  {state}")
        return 0
    if len(argv) == 2 and argv[0] == "revoke":
        with db.closing(db.connect(db_path)) as c, db.transaction(c):
            n = c.execute("UPDATE clients SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (auth.iso(auth.now()), argv[1])).rowcount
            c.execute("DELETE FROM calendars WHERE client_id = ?", (argv[1],))
            # A revoked frame's live pairing codes stop working too
            c.execute("UPDATE pairing_codes SET expires_at = ? WHERE frame_client_id = ? AND used_at IS NULL", (auth.iso(auth.now()), argv[1]))
            auth.audit(c, None, "cli_revoke", argv[1])
        print("revoked" if n else "no active client with that id")
        return 0 if n else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
