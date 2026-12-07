"""Admin CLI, run inside the container: python -m athena_hub.admin <command>

  token frame|receiver|agent <name>   create a token (printed once)
  clients                             list clients, with the person id each belongs to
  revoke <client-id>                  revoke a client
  merge-people <from> <into>          move person <from>'s devices, photos, calendars and passkeys to person <into>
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
            for r in c.execute("SELECT c.id, c.kind, c.name, c.person_id, p.name AS person, c.last_seen_at, c.revoked_at, c.expires_at"
                               " FROM clients c LEFT JOIN people p ON p.id = c.person_id ORDER BY c.created_at"):
                state = "revoked" if r["revoked_at"] else ("expires " + r["expires_at"] if r["expires_at"] else "active")
                # The person id is what ATHENA_ADMIN_PERSONS takes
                person = f"{r['person']} (person {r['person_id']})" if r["person_id"] is not None else ""
                print(f"{r['id']}  {r['kind']:8}  {r['name']:<24} {person:<28} last seen {r['last_seen_at'] or 'never'}  {state}")
        return 0
    if len(argv) == 2 and argv[0] == "revoke":
        with db.closing(db.connect(db_path)) as c, db.transaction(c):
            n = auth.revoke_client(c, argv[1], None, "cli_revoke")
        print("revoked" if n else "no active client with that id")
        return 0 if n else 1
    if len(argv) == 3 and argv[0] == "merge-people" and argv[1].isdigit() and argv[2].isdigit():
        # Cleanup for people who paired twice. Counts only: names and devices are in `clients`.
        try:
            with db.closing(db.connect(db_path)) as c, db.transaction(c):
                counts = auth.merge_people(c, int(argv[1]), int(argv[2]), None)
        except ValueError:
            print("both must be existing, unmerged, different person ids")
            return 1
        print(f"merged person {argv[1]} into person {argv[2]}: " + ", ".join(f"{n} {what}" for what, n in counts.items()))
        print("Admin rights follow the surviving id: update ATHENA_ADMIN_PERSONS if needed.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
