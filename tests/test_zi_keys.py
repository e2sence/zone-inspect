"""zi_keys.py: access keys are issued, replaced and revoked without ever
leaving the keys file broken, unreadable or without a backup."""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import zi_keys  # noqa: E402

START = {
    "users": {
        "admin-key-000000": {"name": "Boss", "role": "admin"},
        "lead-key-1111111": {"name": "lead for line1", "role": "lead", "group": "line1"},
        "oper-key-2222222": {"name": "operator2", "role": "operator", "group": "line1"},
    },
    "api_keys": {
        "apk_read-key-line1": {"name": "MES gate line1", "scope": "read", "group": "line1"},
    },
}


class Keys:
    """A keys file in a temp folder and a way to run the tool on it."""

    def __init__(self, tmp_path):
        self.file = tmp_path / "auth_keys.json"
        self.backups = tmp_path / "backups"
        self.file.write_text(json.dumps(START, indent=2))
        os.chmod(self.file, 0o600)
        self.out, self.asked = [], []

    def run(self, *argv, answers=(), typed=""):
        self.out, self.asked = [], []
        answers = list(answers)

        def ask(q):
            self.asked.append(q)
            return answers.pop(0) if answers else ""

        code = zi_keys.main(["--file", str(self.file), "--backups", str(self.backups), *argv],
                            out=lambda s="": self.out.append(str(s)), ask=ask,
                            ask_key=lambda q: typed)
        return code

    @property
    def data(self):
        return json.loads(self.file.read_text())

    @property
    def text(self):
        return "\n".join(self.out)

    def backup_files(self):
        return sorted(self.backups.glob("*.json")) if self.backups.exists() else []

    def new_key(self):
        """The one key printed by the last command."""
        known = set(START["users"]) | set(START["api_keys"])
        fresh = [k for sec in ("users", "api_keys") for k in self.data[sec] if k not in known]
        shown = [line.strip() for line in self.out if line.strip() in fresh]
        assert len(shown) == 1, self.out
        return shown[0]


@pytest.fixture()
def keys(tmp_path):
    return Keys(tmp_path)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# ─── Reading ─────────────────────────────────────────────────────────────────

def test_list_shows_every_entry_and_no_key(keys):
    assert keys.run("list") == 0
    for name in ("Boss", "lead for line1", "operator2", "MES gate line1"):
        assert name in keys.text
    for sec in START.values():
        for key in sec:
            assert key not in keys.text
            assert zi_keys.fingerprint(key) in keys.text
    assert keys.backup_files() == []


def test_check_tells_whose_key_it_is(keys):
    assert keys.run("check", typed="oper-key-2222222\n") == 0
    assert "operator2 (operator, line1)" in keys.text
    assert keys.run("check", typed="oper-key-222222O") == 1
    assert "Not a valid key" in keys.text and "16 characters" in keys.text
    assert keys.run("check", typed="apk_read-key-line1") == 0
    assert "not on the login page" in keys.text


# ─── Issuing ─────────────────────────────────────────────────────────────────

def test_add_user_issues_a_key_and_keeps_the_rest(keys):
    assert keys.run("add-user", "operator4", "--role", "operator", "--group", "line1") == 0
    key = keys.new_key()
    assert len(key) == 16 and not set(key) & set("0O1lI")
    assert keys.data["users"][key] == {"name": "operator4", "role": "operator", "group": "line1"}
    rest = {k: v for k, v in keys.data["users"].items() if k != key}
    assert rest == START["users"] and keys.data["api_keys"] == START["api_keys"]
    assert _mode(keys.file) == 0o600


def test_every_change_leaves_a_private_copy_of_the_previous_file(keys):
    before = keys.file.read_bytes()
    assert keys.run("add-user", "operator4", "--role", "operator", "--group", "line1") == 0
    (saved,) = keys.backup_files()
    assert saved.read_bytes() == before and "before-add-user" in saved.name
    assert _mode(saved) == 0o600
    assert str(saved) in keys.text


def test_a_lead_or_operator_needs_a_group_and_an_admin_has_none(keys, capsys):
    assert keys.run("add-user", "x", "--role", "operator") == 1
    assert "needs --group" in capsys.readouterr().err
    assert keys.run("add-user", "x", "--role", "admin", "--group", "line1") == 1
    assert keys.data == START and keys.backup_files() == []


def test_a_new_admin_and_a_new_group_are_asked_about(keys):
    assert keys.run("add-user", "x", "--role", "operator", "--group", "lin1") == 1
    assert 'Group "lin1" is new' in keys.asked[0]
    assert keys.data == START
    assert keys.run("add-user", "x", "--role", "operator", "--group", "line3", answers=["yes"]) == 0
    assert keys.run("add-user", "Boss 2", "--role", "admin") == 1
    assert "administrator" in keys.asked[0]
    assert keys.run("add-user", "Boss 2", "--role", "admin", "--yes") == 0
    assert "group" not in keys.data["users"][keys.new_key()]


def test_a_name_is_used_once(keys, capsys):
    assert keys.run("add-user", "OPERATOR2", "--role", "operator", "--group", "line1") == 1
    assert "already exists" in capsys.readouterr().err
    assert keys.run("add-api", "operator2", "--scope", "read", "--group", "line1") == 1
    assert keys.data == START


def test_add_api_key(keys, capsys):
    assert keys.run("add-api", "Robot station line1", "--scope", "station", "--group", "line1") == 0
    key = keys.new_key()
    assert key.startswith("apk_") and len(key) == 36
    assert keys.data["api_keys"][key] == {"name": "Robot station line1", "scope": "station",
                                          "group": "line1"}
    assert "zi_station.ini" in keys.text
    # Seeing every group is never a default.
    assert keys.run("add-api", "Everything", "--scope", "read") == 1
    assert "--all-groups" in capsys.readouterr().err
    assert keys.run("add-api", "Everything", "--scope", "read", "--all-groups") == 1   # not confirmed
    assert keys.run("add-api", "Everything", "--scope", "read", "--all-groups", "--yes") == 0
    assert "group" not in keys.data["api_keys"][keys.new_key()]


# ─── Revoking and replacing ──────────────────────────────────────────────────

def test_revoke_asks_first(keys):
    assert keys.run("revoke", "operator2") == 1
    assert "operator2 (operator, line1)" in keys.asked[0]
    assert keys.data == START and keys.backup_files() == []
    assert keys.run("revoke", "operator2", answers=["yes"]) == 0
    assert "oper-key-2222222" not in keys.data["users"]
    assert len(keys.data["users"]) == 2 and len(keys.backup_files()) == 1


def test_revoke_by_fingerprint(keys):
    fp = zi_keys.fingerprint("apk_read-key-line1")
    assert keys.run("revoke", fp, "--yes") == 0
    assert keys.data["api_keys"] == {} and keys.data["users"] == START["users"]


def test_the_last_admin_stays(keys, capsys):
    assert keys.run("revoke", "Boss", "--yes") == 1
    assert "last administrator" in capsys.readouterr().err
    assert keys.data == START
    assert keys.run("add-user", "Boss 2", "--role", "admin", "--yes") == 0
    assert keys.run("revoke", "Boss", "--yes") == 0
    assert [e["name"] for e in keys.data["users"].values() if e["role"] == "admin"] == ["Boss 2"]


def test_rotate_changes_only_the_key(keys):
    assert keys.run("rotate", "operator2", "--yes") == 0
    key = keys.new_key()
    assert "oper-key-2222222" not in keys.data["users"]
    assert keys.data["users"][key] == START["users"]["oper-key-2222222"]
    assert [e["name"] for e in keys.data["users"].values()] == ["Boss", "lead for line1", "operator2"]
    assert keys.data["api_keys"] == START["api_keys"]
    # An API key stays an API key.
    assert keys.run("rotate", "MES gate line1", "--yes") == 0
    assert keys.new_key().startswith("apk_")


def test_an_unknown_or_unclear_reference_changes_nothing(keys, capsys):
    assert keys.run("revoke", "nobody", "--yes") == 1
    assert "no key named" in capsys.readouterr().err
    # The key itself is not a reference: it would stay in the shell history.
    assert keys.run("revoke", "oper-key-2222222", "--yes") == 1
    assert "shell history" in capsys.readouterr().err
    assert keys.data == START and keys.backup_files() == []


def test_dry_run_writes_nothing_and_shows_no_key(keys):
    before = keys.file.read_bytes()
    assert keys.run("add-user", "operator4", "--role", "operator", "--group", "line1", "--dry-run") == 0
    assert keys.run("rotate", "operator2", "--yes", "--dry-run") == 0
    assert keys.run("revoke", "operator2", "--yes", "--dry-run") == 0
    assert "would" in keys.text
    assert keys.file.read_bytes() == before and keys.backup_files() == []
    assert not list(keys.file.parent.glob("auth_keys.json.new"))


# ─── A file that must not be made worse ──────────────────────────────────────

def test_a_broken_file_is_left_alone(keys, capsys):
    keys.file.write_text('{"users": {')
    assert keys.run("add-user", "x", "--role", "operator", "--group", "line1") == 1
    assert "not valid JSON" in capsys.readouterr().err
    assert keys.file.read_text() == '{"users": {' and keys.backup_files() == []
    assert keys.run("list") == 1


def test_a_missing_file_is_not_created(keys, capsys):
    keys.file.unlink()
    assert keys.run("add-user", "x", "--role", "admin", "--yes") == 1
    assert not keys.file.exists()


def test_a_failed_write_keeps_the_old_file(keys, monkeypatch, capsys):
    before = keys.file.read_bytes()

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(zi_keys.os, "replace", boom)
    with pytest.raises(OSError):
        keys.run("revoke", "operator2", "--yes")
    assert keys.file.read_bytes() == before
    assert not list(keys.file.parent.glob("*.new"))
    assert len(keys.backup_files()) == 1


def test_not_the_owner_of_the_file_is_refused(keys, monkeypatch, capsys):
    monkeypatch.setattr(zi_keys.os, "geteuid", lambda: os.stat(keys.file).st_uid + 1)
    assert keys.run("revoke", "operator2", "--yes") == 1
    assert "without sudo" in capsys.readouterr().err
    assert keys.data == START
    assert keys.run("list") == 0          # reading is still allowed


def test_two_changes_at_once_are_refused(keys, capsys):
    with zi_keys._Lock(keys.file):
        assert keys.run("revoke", "operator2", "--yes") == 1
    assert "another zi_keys.py" in capsys.readouterr().err
    assert keys.data == START
    assert keys.run("revoke", "operator2", "--yes") == 0


def test_unknown_fields_and_other_sections_survive(keys):
    data = json.loads(keys.file.read_text())
    data["users"]["oper-key-2222222"]["note"] = "night shift"
    data["extra"] = {"kept": True}
    keys.file.write_text(json.dumps(data))
    assert keys.run("rotate", "operator2", "--yes") == 0
    assert keys.data["extra"] == {"kept": True}
    assert keys.data["users"][keys.new_key()]["note"] == "night shift"


# ─── The application takes what the tool writes ──────────────────────────────

def test_the_app_accepts_an_issued_key_and_refuses_a_revoked_one(client, tmp_path):
    import app as app_module
    file = Path(app_module.AUTH_KEYS_PATH)
    original = file.read_bytes()
    out = []
    args = ["--file", str(file), "--backups", str(tmp_path / "b")]
    try:
        assert zi_keys.main([*args, "add-user", "zi-keys operator", "--role", "operator",
                             "--group", "line1"], out=lambda s="": out.append(str(s))) == 0
        users = json.loads(file.read_text())["users"]
        key = next(k for k, e in users.items() if e["name"] == "zi-keys operator")
        assert any(line.strip() == key for line in out)
        r = client.post("/login", json={"key": key})
        assert r.status_code == 200 and r.get_json()["user"] == "zi-keys operator"
        # The keys that were there still work.
        assert client.post("/login", json={"key": "test-operator-key-2222"}).status_code == 200

        out.clear()
        assert zi_keys.main([*args, "rotate", "zi-keys operator", "--yes"],
                            out=lambda s="": out.append(str(s))) == 0
        assert client.post("/login", json={"key": key}).status_code == 403
        users = json.loads(file.read_text())["users"]
        key2 = next(k for k, e in users.items() if e["name"] == "zi-keys operator")
        assert client.post("/login", json={"key": key2}).status_code == 200

        assert zi_keys.main([*args, "revoke", "zi-keys operator", "--yes"],
                            out=lambda s="": None) == 0
        assert client.post("/login", json={"key": key2}).status_code == 403
    finally:
        file.write_bytes(original)
