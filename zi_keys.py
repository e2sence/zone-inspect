#!/usr/bin/env python3
"""Access keys of Zone Inspect: list, issue, replace and revoke.

Run on the server, in the application folder, as the user the application
runs as:

    python3 zi_keys.py list
    python3 zi_keys.py check
    python3 zi_keys.py add-user "operator4" --role operator --group line1
    python3 zi_keys.py add-api "MES gate line3" --scope read --group line3
    python3 zi_keys.py rotate "operator2"
    python3 zi_keys.py revoke "operator2"

The keys live in auth_keys.json next to this file. The application reads it on
every request, so a change works at once and no restart is needed.

What the tool guarantees:
  - a copy of the file is saved (~/backups) before every change;
  - the new file replaces the old one in one step, so the application never
    reads a half-written file;
  - the file stays readable by its owner only (mode 600);
  - a key is shown once, when it is issued; `list` shows fingerprints only;
  - the last administrator cannot be revoked.

Only the standard library is used; nothing of the application is imported.
"""
import argparse
import datetime
import fcntl
import getpass
import hashlib
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_FILE = HERE / "auth_keys.json"
DEFAULT_BACKUPS = Path.home() / "backups"

ROLES = ("admin", "lead", "operator")
SCOPES = ("read", "station")
SECTIONS = ("users", "api_keys")

# Letters and digits that cannot be mistaken for one another when a key is
# read from paper or a chat and typed in: no 0/O, 1/l/I.
USER_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
USER_KEY_LEN = 16           # 16 of 57 symbols: about 93 bits
API_PREFIX = "apk_"
API_KEY_BYTES = 24          # 32 url-safe symbols after the prefix


class KeysError(Exception):
    """A refusal with a message for the person; nothing was changed."""


def fingerprint(key: str) -> str:
    """Six hex digits that identify a key without showing it."""
    return hashlib.sha256(key.encode()).hexdigest()[:6]


# ─── The file ────────────────────────────────────────────────────────────────

def _validate(data):
    if not isinstance(data, dict):
        raise KeysError("the keys file is not a JSON object")
    for sec in SECTIONS:
        entries = data.get(sec, {})
        if not isinstance(entries, dict):
            raise KeysError(f'"{sec}" in the keys file is not an object')
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not str(entry.get("name", "")).strip():
                raise KeysError(f'an entry in "{sec}" has no name (fingerprint {fingerprint(key)})')
            if not key or key != key.strip():
                raise KeysError(f'the key of "{entry["name"]}" is empty or has spaces around it')
    both = set(data.get("users", {})) & set(data.get("api_keys", {}))
    if both:
        raise KeysError("the same key is both a user key and an API key")
    return data


def load(path: Path) -> dict:
    if not path.exists():
        raise KeysError(f"no keys file at {path}")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise KeysError(f"the keys file is not valid JSON: {e}")
    return _validate(data)


def _check_owner(path: Path):
    """The file must stay with its owner: written by anyone else (sudo), the
    application could no longer read it and every login would fail."""
    if not path.exists():
        raise KeysError(f"no keys file at {path}")
    owner = path.stat().st_uid
    if owner != os.geteuid():
        raise KeysError(
            "run this as the owner of the keys file (the user the application runs as), "
            "without sudo: otherwise the application cannot read the new file")


def backup(path: Path, backups: Path, action: str) -> Path:
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backups / f"auth_keys-{stamp}-before-{action}.json"
    n = 1
    while dest.exists():
        n += 1
        dest = backups / f"auth_keys-{stamp}-before-{action}-{n}.json"
    shutil.copyfile(path, dest)
    os.chmod(dest, 0o600)
    if dest.read_bytes() != path.read_bytes():
        raise KeysError(f"the backup {dest} differs from the keys file; nothing was changed")
    return dest


def write(path: Path, data: dict):
    """Replace the file in one step and read it back."""
    _validate(data)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(path.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        if json.loads(tmp.read_text(encoding="utf-8")) != data:
            raise KeysError("the new file does not read back as written; nothing was changed")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


class _Lock:
    """One change at a time: two people editing together would lose a key."""

    def __init__(self, path: Path):
        self._path = path.with_name(path.name + ".lock")
        self._f = None

    def __enter__(self):
        self._f = open(self._path, "w")
        os.chmod(self._path, 0o600)
        try:
            fcntl.flock(self._f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._f.close()
            raise KeysError("another zi_keys.py is changing the file right now; try again")
        return self

    def __exit__(self, *exc):
        fcntl.flock(self._f, fcntl.LOCK_UN)
        self._f.close()


# ─── Entries ─────────────────────────────────────────────────────────────────

def rows(data: dict):
    """Every entry as (section, key, entry)."""
    for sec in SECTIONS:
        for key, entry in data.get(sec, {}).items():
            yield sec, key, entry


def find(data: dict, ref: str):
    """One entry by its name or by its fingerprint. Never by the key itself:
    a key typed on a command line stays in the shell history."""
    ref = ref.strip()
    low = ref.lower()
    if any(key == ref for _, key, _ in rows(data)):
        raise KeysError("that is the key itself — name the entry by its name or fingerprint "
                        "(a key on the command line stays in the shell history)")
    by_name = [r for r in rows(data) if r[2]["name"].strip().lower() == low]
    by_fp = [r for r in rows(data) if len(low) >= 4 and fingerprint(r[1]).startswith(low)]
    found = by_name or by_fp
    if not found:
        raise KeysError(f'no key named "{ref}" and no such fingerprint — see `list`')
    if len(found) > 1:
        which = ", ".join(f'{e["name"]} [{fingerprint(k)}]' for _, k, e in found)
        raise KeysError(f'"{ref}" fits several keys ({which}) — use the fingerprint')
    return found[0]


def _new_key(data: dict, section: str) -> str:
    taken = {key for _, key, _ in rows(data)}
    while True:
        if section == "users":
            key = "".join(secrets.choice(USER_ALPHABET) for _ in range(USER_KEY_LEN))
        else:
            key = API_PREFIX + secrets.token_urlsafe(API_KEY_BYTES)
        if key not in taken:
            return key


def _clean_name(data: dict, name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise KeysError("the name is empty")
    if len(name) > 60:
        raise KeysError("the name is longer than 60 characters")
    if any(e["name"].strip().lower() == name.lower() for _, _, e in rows(data)):
        raise KeysError(f'a key named "{name}" already exists — choose another name, or `rotate` it')
    return name


def _clean_group(group):
    if group is None:
        return None
    group = group.strip()
    if not group or any(c.isspace() for c in group):
        raise KeysError("a group is one word without spaces, for example line1")
    return group


def _known_groups(data: dict):
    return sorted({e["group"] for _, _, e in rows(data) if e.get("group")})


def _describe(section: str, entry: dict) -> str:
    what = entry.get("role", "operator") if section == "users" else f'api/{entry.get("scope", "read")}'
    group = entry.get("group") or ("all groups" if section == "api_keys" or what == "admin" else "no group")
    return f'{entry["name"]} ({what}, {group})'


def _admins(data: dict):
    return [k for k, e in data.get("users", {}).items() if e.get("role") == "admin"]


# ─── Commands ────────────────────────────────────────────────────────────────

def cmd_list(args, out):
    data = load(args.file)
    table = [("KIND", "NAME", "ROLE / SCOPE", "GROUP", "FINGERPRINT")]
    for sec, key, e in rows(data):
        if sec == "users":
            table.append(("user", e["name"], e.get("role", "operator"),
                          e.get("group") or ("—" if e.get("role") == "admin" else "(none)"),
                          fingerprint(key)))
        else:
            table.append(("api", e["name"], e.get("scope", "read"),
                          e.get("group") or "all groups", fingerprint(key)))
    widths = [max(len(r[i]) for r in table) for i in range(5)]
    for r in table:
        out("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    out(f"\n{len(table) - 1} keys in {args.file}")
    return 0


def cmd_check(args, out):
    """Whose key is this? The key is typed without being shown."""
    data = load(args.file)
    key = args.ask_key("Key (not shown): ").strip()
    if not key:
        raise KeysError("nothing was entered")
    for sec, k, e in rows(data):
        if k == key:
            out(f"Valid: {_describe(sec, e)}, fingerprint {fingerprint(k)}")
            if sec == "api_keys":
                out("This is an API key: it works in the X-Auth-Key header, not on the login page.")
            return 0
    out(f"Not a valid key (fingerprint of what was entered: {fingerprint(key)}, "
        f"{len(key)} characters).")
    return 1


def _confirm(args, question: str):
    if args.yes:
        return
    if args.ask(f"{question} Type yes to continue: ").strip().lower() != "yes":
        raise KeysError("cancelled; nothing was changed")


def _apply(args, out, action: str, change):
    """Lock, load, change, back up, write, read back. `change(data)` edits the
    data and returns the lines to print after the file is written."""
    _check_owner(args.file)
    with _Lock(args.file):
        data = load(args.file)
        lines = change(data)
        if args.dry_run:
            out("Dry run: nothing was written. It would have done this:")
            for line in lines:
                out("  " + (line if "\x00" not in line else "(a new key would be shown here)"))
            return 0
        saved = backup(args.file, args.backups, action)
        write(args.file, data)
        if load(args.file) != data:
            raise KeysError(f"the file does not read back as written — restore it from {saved}")
    for line in lines:
        out(line.replace("\x00", ""))
    out(f"Previous file: {saved}")
    return 0


def _show_key(key: str, where: str):
    # \x00 marks the one line that carries a secret, so a dry run can hide it.
    return ["", "\x00    " + key, "",
            f"This is the only time the key is shown. {where}"]


def cmd_add_user(args, out):
    def change(data):
        name = _clean_name(data, args.name)
        group = _clean_group(args.group)
        if args.role == "admin":
            if group:
                raise KeysError("an admin has no group: an admin sees every group")
        elif not group:
            raise KeysError(f"a {args.role} needs --group (known groups: "
                            f"{', '.join(_known_groups(data)) or 'none yet'})")
        if group and group not in _known_groups(data):
            _confirm(args, f'Group "{group}" is new (known: {", ".join(_known_groups(data)) or "none"}).')
        if args.role == "admin":
            _confirm(args, f'"{name}" will be an administrator with full access.')
        key = _new_key(data, "users")
        entry = {"name": name, "role": args.role}
        if group:
            entry["group"] = group
        data.setdefault("users", {})[key] = entry
        return [f"Added user {_describe('users', entry)}, fingerprint {fingerprint(key)}."] + \
            _show_key(key, "Give it to the person; they enter it on the login page.")
    return _apply(args, out, "add-user", change)


def cmd_add_api(args, out):
    def change(data):
        name = _clean_name(data, args.name)
        group = _clean_group(args.group)
        if group and args.all_groups:
            raise KeysError("give --group or --all-groups, not both")
        if not group and not args.all_groups:
            raise KeysError("an API key needs --group NAME, or --all-groups to let it see every "
                            f"group (known groups: {', '.join(_known_groups(data)) or 'none yet'})")
        if group and group not in _known_groups(data):
            _confirm(args, f'Group "{group}" is new (known: {", ".join(_known_groups(data)) or "none"}).')
        if args.all_groups:
            _confirm(args, f'"{name}" will see the inspections of every group.')
        key = _new_key(data, "api_keys")
        entry = {"name": name, "scope": args.scope}
        if group:
            entry["group"] = group
        data.setdefault("api_keys", {})[key] = entry
        where = ("Put it into zi_station.ini on the station." if args.scope == "station"
                 else "Put it into zi_check.ini on the station, or into the system that reads results.")
        return [f"Added API key {_describe('api_keys', entry)}, fingerprint {fingerprint(key)}."] + \
            _show_key(key, where)
    return _apply(args, out, "add-api", change)


def cmd_revoke(args, out):
    def change(data):
        sec, key, entry = find(data, args.ref)
        if sec == "users" and entry.get("role") == "admin" and len(_admins(data)) <= 1:
            raise KeysError("this is the last administrator; it cannot be revoked")
        _confirm(args, f"Revoke {_describe(sec, entry)}, fingerprint {fingerprint(key)}? "
                       "The key stops working at once.")
        del data[sec][key]
        return [f"Revoked {_describe(sec, entry)}, fingerprint {fingerprint(key)}. "
                "The key no longer works."]
    return _apply(args, out, "revoke", change)


def cmd_rotate(args, out):
    def change(data):
        sec, key, entry = find(data, args.ref)
        _confirm(args, f"Replace the key of {_describe(sec, entry)}, fingerprint {fingerprint(key)}? "
                       "The old key stops working at once.")
        new = _new_key(data, sec)
        # Same place in the file, same name, role and group: only the key changes.
        data[sec] = {(new if k == key else k): v for k, v in data[sec].items()}
        where = ("Give it to the person; the old key no longer opens the login page."
                 if sec == "users" else
                 "Put it where the old one was (zi_check.ini / zi_station.ini); until then "
                 "that station gets no answer.")
        return [f"Replaced the key of {_describe(sec, entry)}: fingerprint "
                f"{fingerprint(key)} → {fingerprint(new)}."] + _show_key(new, where)
    return _apply(args, out, "rotate", change)


# ─── Command line ────────────────────────────────────────────────────────────

def build_parser():
    p = argparse.ArgumentParser(
        prog="zi_keys.py",
        description="Access keys of Zone Inspect: list, issue, replace, revoke.",
        epilog="Changes work at once; the application is not restarted.")
    p.add_argument("--file", type=Path, default=DEFAULT_FILE,
                   help="the keys file (default: auth_keys.json next to this script)")
    p.add_argument("--backups", type=Path, default=DEFAULT_BACKUPS,
                   help="where the previous file is kept before a change (default: ~/backups)")
    sub = p.add_subparsers(dest="command", metavar="command")

    def change_flags(sp):
        sp.add_argument("--yes", action="store_true", help="do not ask for confirmation")
        sp.add_argument("--dry-run", action="store_true",
                        help="check everything and say what would be done; write nothing")

    sp = sub.add_parser("list", help="all keys: name, role or scope, group, fingerprint")
    sp.set_defaults(run=cmd_list)

    sp = sub.add_parser("check", help="type a key (hidden) and see whose it is")
    sp.set_defaults(run=cmd_check)

    sp = sub.add_parser("add-user", help="issue a key for a person")
    sp.add_argument("name")
    sp.add_argument("--role", required=True, choices=ROLES)
    sp.add_argument("--group", help="required for lead and operator; not for admin")
    change_flags(sp)
    sp.set_defaults(run=cmd_add_user)

    sp = sub.add_parser("add-api", help="issue an API key (line system, robot station)")
    sp.add_argument("name")
    sp.add_argument("--scope", required=True, choices=SCOPES,
                    help="read: results only; station: also runs inspections")
    sp.add_argument("--group", help="the key sees and writes this group only")
    sp.add_argument("--all-groups", action="store_true", help="the key is not bound to a group")
    change_flags(sp)
    sp.set_defaults(run=cmd_add_api)

    sp = sub.add_parser("revoke", help="remove a key; it stops working at once")
    sp.add_argument("ref", help="name or fingerprint from `list`")
    change_flags(sp)
    sp.set_defaults(run=cmd_revoke)

    sp = sub.add_parser("rotate", help="replace a key; name, role and group stay")
    sp.add_argument("ref", help="name or fingerprint from `list`")
    change_flags(sp)
    sp.set_defaults(run=cmd_rotate)
    return p


def main(argv=None, out=print, ask=input, ask_key=getpass.getpass):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "run", None):
        parser.print_help()
        return 2
    args.ask, args.ask_key = ask, ask_key
    args.file = args.file.expanduser().resolve()
    args.backups = args.backups.expanduser()
    try:
        return args.run(args, out)
    except KeysError as e:
        print(f"zi_keys: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nzi_keys: cancelled; nothing was changed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
