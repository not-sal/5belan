"""belan-admin: first admin and emergencies, run inside the container.

  belan-admin invite [--admin] [--days N]     print a one-time invite link
  belan-admin reset <username>                print a one-time link for a new password and a new 2FA code
  belan-admin reset-2fa <username>            same as reset (the link sets both)
  belan-admin disable <username>              block the account, end its sessions and device tokens
  belan-admin enable <username>
  belan-admin users                           list accounts
  belan-admin rotate-master-key               re-encrypt every secret with BELAN_MASTER_KEY_FILE (old key in BELAN_MASTER_KEY_OLD_FILE)
  belan-admin backup --to <path>              consistent copy of the accounts database (SQLite online backup)
"""
import argparse
import os
import sys

from . import store
from .store import DB, Crypto, UserData


def user_id(db, name):
    r = db.one("SELECT id FROM users WHERE username=?", (name,))
    if not r:
        sys.exit("no such user: %s" % name)
    return r["id"]


def main(argv=None):
    from .app import create_invite, create_reset, disable_user
    p = argparse.ArgumentParser(prog="belan-admin", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("invite")
    i.add_argument("--admin", action="store_true")
    i.add_argument("--days", type=int, default=7)
    for n in ("reset", "reset-2fa", "disable", "enable"):
        sub.add_parser(n).add_argument("username")
    sub.add_parser("users")
    sub.add_parser("rotate-master-key")
    b = sub.add_parser("backup")
    b.add_argument("--to", required=True)
    a = p.parse_args(argv)
    db = DB()
    if a.cmd == "invite":
        print(create_invite(db, a.admin, "cli", days=a.days))
    elif a.cmd in ("reset", "reset-2fa"):
        print(create_reset(db, user_id(db, a.username)))
    elif a.cmd == "disable":
        disable_user(db, user_id(db, a.username))
        db.audit("cli", "admin_disable", a.username)
        print("disabled")
    elif a.cmd == "enable":
        db.x("UPDATE users SET disabled=0, failed=0, locked_until=0 WHERE id=?", (user_id(db, a.username),))
        print("enabled")
    elif a.cmd == "users":
        for r in db.q("SELECT username, is_admin, disabled, created, last_login FROM users ORDER BY created"):
            print("%-24s admin=%d disabled=%d last_login=%s" % (r["username"], r["is_admin"], r["disabled"], r["last_login"]))
    elif a.cmd == "rotate-master-key":
        c = Crypto()
        if not c.old:
            sys.exit("set BELAN_MASTER_KEY_OLD_FILE to the previous key first")
        n = 0
        for r in db.q("SELECT id, totp_enc FROM users"):
            if r["totp_enc"]:
                db.x("UPDATE users SET totp_enc=? WHERE id=?", (c.enc(r["id"], c.dec(r["id"], r["totp_enc"])), r["id"]))
                n += 1
            ud = UserData(r["id"])
            st = ud.settings()
            if st.get("key_enc"):
                st["key_enc"] = c.enc(r["id"], c.dec(r["id"], st["key_enc"]))
                ud.save_settings(st)
                n += 1
        db.audit("cli", "rotate_master_key", str(n))
        print("re-encrypted %d secrets; you can remove the old key now" % n)
    elif a.cmd == "backup":
        db.backup(a.to)
        print("backup written to %s" % a.to)


if __name__ == "__main__":
    main()
