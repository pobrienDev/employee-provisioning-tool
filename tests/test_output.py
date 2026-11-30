"""Tests that printing can't crash a run (provision.harden_output).

On Windows, output that is piped or redirected is encoded with the ANSI
code page (cp1252), which lacks characters the tool prints — the arrow in
its "admin center → user → ..." hints, and any name outside Western
Europe. These tests stand a strict cp1252 stream in for stdout, exactly
what a pipe gets, and check the run finishes.

Run from the repo root:  python -m pytest -q
"""

import io
import sys

import provision


def cp1252_stdout(monkeypatch):
    """Replace sys.stdout with what `python provision.py ... > out.txt` gets
    on Windows: cp1252, strict errors. Returns the bytes buffer behind it."""
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    return raw


def test_a_character_the_code_page_lacks_is_replaced_not_fatal(monkeypatch):
    raw = cp1252_stdout(monkeypatch)

    provision.harden_output()
    print("manual step — admin center → user → Manage username and aliases")
    sys.stdout.flush()

    text = raw.getvalue().decode("cp1252")
    # The dash is in cp1252 and survives; the arrow isn't and becomes "?".
    assert text.startswith("manual step — admin center ? user ? Manage username and aliases")


def test_a_whole_command_survives_a_name_the_code_page_lacks(monkeypatch, tmp_path):
    class Lookup:
        def find_users(self, prefix, select):
            return [{
                "displayName": "Property Manager at Łódź Court",
                "userPrincipalName": "manager619@example.com",
                "accountEnabled": True,
                "givenName": "Łukasz", "surname": "Nowak",
            }]

    monkeypatch.setattr(provision, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(provision, "load_config", lambda: {"tenant": {"domain": "example.com"}})
    monkeypatch.setattr(provision.GraphClient, "from_env", classmethod(lambda cls: Lookup()))
    raw = cp1252_stdout(monkeypatch)

    assert provision.main(["discover", "manager619"]) == 0

    sys.stdout.flush()
    text = raw.getvalue().decode("cp1252")
    assert "manager619@example.com" in text
    assert "held by: ?ukasz Nowak" in text


def test_a_stream_without_reconfigure_is_left_alone(monkeypatch):
    monkeypatch.setattr(sys, "stdout", io.StringIO())   # no reconfigure()

    provision.harden_output()   # must not raise
