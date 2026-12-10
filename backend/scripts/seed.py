"""Create the tables and the test users. Safe to run again.

    python -m scripts.seed          create users alice and bob (passwords are shown ONCE)
    python -m scripts.seed reset alice give alice a new password
Edit USERS below to change who owns which Metabase dashboard.
"""

import secrets
import sys

from app.core import config, security
from app.db.store import Store

USERS = {
    "alice": [(4, "Sales Overview")],
    "bob": [(6, "Marketing Overview")],
}

store = Store(config.DATABASE_URL)

if len(sys.argv) == 3 and sys.argv[1] == "reset":
    user = store.get_user_by_name(sys.argv[2])
    if not user:
        sys.exit("No such user.")
    pw = secrets.token_urlsafe(9)
    store.set_password(user["id"], security.hash_password(pw))
    sys.exit(f"{sys.argv[2]}: new password = {pw}")

for name, dashboards in USERS.items():
    user = store.get_user_by_name(name)
    if user:
        uid = user["id"]
        print(f"{name}: already exists (password unchanged)")
    else:
        pw = secrets.token_urlsafe(9)
        uid = store.create_user(name, security.hash_password(pw))
        print(f"{name}: created, password = {pw}   (shown only now, save it)")
    for dash_id, dash_name in dashboards:
        store.add_dashboard(uid, dash_id, dash_name)
        print(f"   owns dashboard {dash_id}: {dash_name}")
