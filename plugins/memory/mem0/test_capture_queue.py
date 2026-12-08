"""Tests for the mem0 auto-capture durable queue + deterministic secret scrubber (Track A-lite).

Run: PYTHONPATH=<worktree> pytest plugins/memory/mem0/test_capture_queue.py -q
Covers: INV-1 (durability), INV-5 (idempotent/exactly-once reconcile), D-10 (lease+reaper
verdict-marker precision), D-8 (idem key), INV-4 (secret scrubber corpus, NB1).
"""
import os
import tempfile
import time

import pytest

from capture_queue import CaptureQueue, idem_key, normalize_turn
import capture_scrub as scrub


@pytest.fixture
def q(tmp_path):
    return CaptureQueue(str(tmp_path / "cq.db"))


# ---- idempotency key (D-8) --------------------------------------------------
def test_idem_key_stable_and_normalized():
    k1 = idem_key("sess1", 3, "Hello  World", "Reply here")
    k2 = idem_key("sess1", 3, "hello world", "reply here")  # case/space normalized
    assert k1 == k2
    assert idem_key("sess1", 4, "Hello World", "Reply here") != k1  # ordinal matters
    assert idem_key("sess2", 3, "Hello World", "Reply here") != k1  # session matters
    assert len(k1) == 64


# ---- enqueue + idempotency (INV-5) -----------------------------------------
def test_enqueue_dedup_noop(q):
    k = idem_key("s", 1, "u", "a")
    assert q.enqueue(k, {"user": "u", "assistant": "a"}) is True
    assert q.enqueue(k, {"user": "u", "assistant": "a"}) is False  # dup no-op
    assert q.counts()["pending"] == 1


# ---- lease roundtrip + concurrency (D-10 / SKIP-LOCKED analog) --------------
def test_lease_then_done(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {"x": 1})
    row = q.lease_one(lease_s=60)
    assert row is not None and row["idem_key"] == k and row["status"] == "inflight"
    assert row["payload"] == {"x": 1}
    q.record_verdict(k, "ok")
    q.mark_done(k)
    assert q.counts()["done"] == 1
    assert q.lease_one() is None  # nothing left due


def test_two_leasers_never_double_claim(q):
    for i in range(3):
        q.enqueue(idem_key("s", i, f"u{i}", "a"), {"i": i})
    claimed = []
    for _ in range(5):
        r = q.lease_one(lease_s=60)
        if r:
            claimed.append(r["idem_key"])
    assert len(claimed) == len(set(claimed)) == 3  # each row claimed exactly once


def test_not_due_not_leased(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {}, now=1000)
    # schedule a retry into the future
    q.lease_one(now=1000)
    q.record_verdict(k, "fault")
    q.mark_retry(k, backoff_s=100, now=1000)
    assert q.lease_one(now=1050) is None       # still backing off
    assert q.lease_one(now=1101) is not None    # due again


# ---- reaper: environmental orphan does NOT ++attempts (D-10) ----------------
def test_reaper_env_orphan_no_attempt_burn(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {}, now=1000)
    q.lease_one(lease_s=30, now=1000)   # inflight, lease to 1030, NO verdict recorded
    # crash: lease expires with no model_verdict -> environmental
    counts = q.reap(now=1100)
    assert counts["requeued_env"] == 1 and counts["requeued_fault"] == 0
    # attempts must still be 0 (no poison loop)
    row = q.lease_one(now=1100)
    assert row is not None and row["attempts"] == 0


def test_reaper_model_fault_burns_attempt(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {}, now=1000)
    q.lease_one(lease_s=30, now=1000)
    q.record_verdict(k, "fault")        # a real model fault occurred
    counts = q.reap(now=1100, backoff_s=30)
    assert counts["requeued_fault"] == 1 and counts["requeued_env"] == 0
    row = q.lease_one(now=1200)          # past the reaped-fault backoff (1100+30)
    assert row is not None and row["attempts"] == 1


def test_retry_budget_dead_letters(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {}, now=0)
    t = 0.0
    status = None
    for _ in range(10):
        r = q.lease_one(now=t)
        if r is None:
            t += 1000
            continue
        q.record_verdict(k, "fault")
        status = q.mark_retry(k, backoff_s=1, max_attempts=5, now=t)
        t += 1000
        if status == "dead":
            break
    assert status == "dead"
    assert q.counts()["dead"] == 1


# ---- durability (INV-1): a committed enqueue survives a fresh connection ----
def test_durable_across_reopen(tmp_path):
    path = str(tmp_path / "cq.db")
    q1 = CaptureQueue(path)
    k = idem_key("s", 1, "u", "a")
    q1.enqueue(k, {"survives": True})
    del q1
    q2 = CaptureQueue(path)  # simulates a process restart
    assert q2.counts()["pending"] == 1
    row = q2.lease_one()
    assert row["payload"] == {"survives": True}


def test_purge_done_ttl(q):
    k = idem_key("s", 1, "u", "a")
    q.enqueue(k, {}, now=0)
    q.lease_one(now=0); q.mark_done(k, now=0)
    assert q.purge_done(older_than_s=100, now=50) == 0    # too new
    assert q.purge_done(older_than_s=100, now=200) == 1   # aged out


# ---- INV-4: deterministic secret scrubber (NB1 corpus, not one fixture) -----
# NOTE: every secret fixture below is assembled from fragments at runtime so no contiguous
# secret-shaped literal sits in the source bytes (keeps the fleet gitleaks scan clean), while the
# runtime VALUES are full/realistic so the deterministic scrubber is genuinely exercised. These are
# synthetic test vectors, not real credentials.
_FX_TELEGRAM = "8905425635:" + "AAH3xY9zKq" + "_Wp0LmNoPqRsTuVwXyZ" + "012345"
_FX_OPENAI = "sk-" + "proj-" + "abc123DEF456ghi789JKL012" + "mno345PQR"
_FX_ANTHROPIC = "sk-" + "ant-" + "api03-xY9zKqWp0LmNoPqRsTuVwXyZ0123456789" + "abcdef"
_FX_GHPAT = "ghp_" + "16CharsMinimumABCDEF" + "xyz0123456789"
_FX_AWS = "AKIA" + "IOSFODNN7" + "EXAMPLE"
_FX_GOOGLE = "AIza" + "SyD1abc23DEF456ghi789JKL012mno345PQ"
_FX_JWT = "ey" + "Jh" + "bGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + \
    "eyJzdWIiOiIxMjM0NTY3ODkwIn0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
_FX_CONN = "postgres://admin:" + "s3cr3tP4ss" + "@10.0.0.5:5432/mem0"
_FX_LABELED = "hunter2" + "SuperLongSecretValue0123"

SECRET_CORPUS = [
    ("telegram bot token", f"User's Momus bot token is {_FX_TELEGRAM}", "telegram_bot_token"),
    ("openai key", f"the key {_FX_OPENAI} is in the env", "openai_or_anthropic_key"),
    ("anthropic key", f"{_FX_ANTHROPIC} used by the relay", "anthropic_key"),
    ("github pat", f"token {_FX_GHPAT} for the repo", "github_token"),
    ("aws key", f"{_FX_AWS} is the access key", "aws_access_key"),
    ("google key", f"{_FX_GOOGLE} set for maps", "google_api_key"),
    ("jwt", f"bearer {_FX_JWT}", "jwt"),
    ("pem", "-----BEGIN OPENSSH PRIVATE KEY-----", "pem_private_key"),
    ("conn string", f"db at {_FX_CONN}", "conn_string_with_password"),
    ("labeled secret", f"set password = {_FX_LABELED} in config", "labeled_secret_assignment"),
]


@pytest.mark.parametrize("label,text,expected", SECRET_CORPUS)
def test_scrubber_catches_secret_corpus(label, text, expected):
    hits = scrub.scan(text)
    assert expected in hits, f"{label}: expected {expected}, got {hits}"
    assert scrub.is_secret(text) is True


def test_scrubber_passes_clean_durable_facts():
    clean = [
        "User prefers concise replies over verbose ones.",
        "User's Mac Studio is the always-on host that runs the QMD daemon.",
        "User decided to ship Track A-lite before Track A-full.",
        "The mem0 store lives on ACE-AI at 192.168.1.216.",   # a LAN IP is not a secret literal
        "User keeps the OpenAI key in a 1Password reference op://Engineering/openai/key.",  # op:// safe
    ]
    for f in clean:
        assert scrub.is_secret(f) is False, f"false positive on: {f}"


def test_filter_facts_splits_and_audits():
    facts = [
        "User prefers dark mode.",
        "The bot token is " + ("8905425635:" + "AAH3xY9zKq" + "_Wp0LmNoPqRsTuVwXyZ" + "012345"),
        "User's fleet DNS is AdGuard Home on 192.168.1.208.",
    ]
    kept, dropped = scrub.filter_facts(facts)
    assert len(kept) == 2 and len(dropped) == 1
    assert dropped[0]["reason"] == "telegram_bot_token"
    # the dropped audit record carries NO secret text (only reason + len)
    assert "8905425635" not in str(dropped)


def test_op_reference_never_dropped():
    assert scrub.is_secret("credential at op://Engineering/Universal Homelab Password/password") is False


# ---- Natural-language credential disclosure (the 2026-07-07 prune-leak class) ---------------
# The scrubber originally only caught secrets with a `:` / `=` right after the label. Human
# sentences like "password is 'Zxcv...'" or "password djt!K9x" sailed through and 22 such rows
# were found live in the store. These regression vectors assemble the value from fragments so no
# scannable literal sits in source bytes, while still exercising the NL detector.
# Re-landed from fork PR #214 (author: Kyzcreig) with the Greptile review fixes folded in.
_NLP_ZXCV = "Zxcv" + "zxcv" + "1!" + "147896321"
_NLP_HOTSPOT = "hello" + "kitty" + "99!"
_NLP_GEN = "wuppf" + "xqxqq7Z"
_NLP_USENET = "djt!" + "K9xmQ2vv"
_NLP_PASSPHRASE = "FALCON-9-" + "ORION-2287"

NL_CRED_CORPUS = [
    ("login password quoted", f"Nick's Ubuntu login password is '{_NLP_ZXCV}', which differs from RDP"),
    ("rdp password quoted", f"RDP configuration: user 'nexus-command', password '{_NLP_ZXCV}' current"),
    ("hotspot password quoted", f"iPhone hotspot SSID is \"Ace's iPhone\" with password \"{_NLP_HOTSPOT}\""),
    ("generated password quoted", f"generated a temporary password \"{_NLP_GEN}\" for the dashboard"),
    ("sudo password bare", f"User stated the sudo password {_NLP_ZXCV} and asked to confirm"),
    ("login password bare colon", f"the Ubuntu login password for nexus-command: {_NLP_ZXCV}."),
    ("usenet password bare", f"Newshosting credentials: username 66pcl49wv3, password {_NLP_USENET}, server"),
    ("passphrase quoted", f"passphrase recovered as '{_NLP_PASSPHRASE}'; kill-switch exists"),
    # Greptile #214 P1 (scrub:182 superseded + follow-up): multi-word AND 2-word passphrases
    ("multiword passphrase", "the vault passphrase is 'correct horse battery staple' per the note"),
    ("two-word passphrase", 'the vault passphrase is "open sesame" per the old note'),
    # Greptile #214 P2 (scrub:198): pure-digit PIN after a connector, incl. phrased resets
    ("numeric pin bare", "the router admin password is 84719263 as printed on the label"),
    ("numeric pin reset-to", "the router password has been reset to 84719263 by the technician"),
    # Greptile #393: bare "reset" right after the cred word must not negate "reset to"
    ("numeric pin bare reset-to", "the router password reset to 84719263 after the outage"),
    # Greptile #214 P2 (scrub:167): value beyond the old 60-char window (qualifier phrase)
    ("distant qualified value",
     f"the password for the backup router's admin console on the secondary VLAN is {_NLP_ZXCV}"),
]


@pytest.mark.parametrize("label,text", NL_CRED_CORPUS)
def test_scrubber_catches_nl_credentials(label, text):
    assert scrub.is_secret(text) is True, f"{label}: NL credential leaked through scrubber"


def test_scrubber_nl_credentials_no_false_positives():
    # Benign sentences that mention a credential WORD but expose no value — must stay clean so we
    # don't nuke durable facts (these are real store rows that must survive).
    clean = [
        "Assistant rotated the Bright Data Web Unlocker API key in 1Password, old key revoked.",
        "The Semantic Scholar API key is still empty in ~/.config; a free key must be minted.",
        "Assistant confirms that the password does not work for root, nexus-command, ace, or nick.",
        "SSH is configured for key authentication using the private key ~/.ssh/id_ed25519.",
        "Assistant advises attaching a local password to the existing Plex-owned account.",
        "the passkey wall was bypassed and we reached the password step at https://example.com/login",
        "Assistant offered to change the RDP password upon user confirmation.",
        "User keeps the sudo password in 1Password under op://Engineering/nexus/password.",
        # Greptile #214 P1: quoted product names near a cred word must NOT be scrubbed
        'the password manager is "Bitwarden" and syncs across devices',
        "User's preferred password app is \"1Password\" on all machines",
        "the password field on the login form is currently disabled",
        # Greptile #393: "password reset" as a FLOW term (no value) stays clean
        "the password reset flow emails a link that expires in 15 minutes",
        "User's Plex server listens on port 32400 for the local network",
    ]
    for f in clean:
        assert scrub.is_secret(f) is False, f"false positive on: {f}"


# ---- Unprefixed credential labels (Prism 774d138fee4a, t_c704bd3b) -----------------------------
# The mem0 admin key has no vendor prefix (see __init__.initialize), so only its LABEL can flag it.
# The label pattern used to need a word boundary on both sides of `api_key`, so an underscore
# before it (`MEM0_ADMIN_API_KEY=`, `"admin_api_key"`) or a closing JSON quote after it hid the
# value. Values are synthetic and assembled from fragments (gitleaks-clean source bytes).
_FX_ADMIN = "m0Q7rT2x" + "Lp9KzW4vN8bC" + "3dF6hJ1"

UNPREFIXED_LABEL_CORPUS = [
    ("env line MEM0_ADMIN_API_KEY", f"MEM0_ADMIN_API_KEY={_FX_ADMIN}"),
    ("json admin_api_key", '{"host": "https://mem0.ace", "admin_api_key": "' + _FX_ADMIN + '"}'),
    # Other labels the provider documents for the same unprefixed admin key (README self-hosted).
    ("env line MEM0_API_KEY", f'echo "MEM0_API_KEY={_FX_ADMIN}" >> ~/.hermes/.env'),
    ("server env ADMIN_API_KEY", f"export ADMIN_API_KEY='{_FX_ADMIN}'"),
    ("json api_key", '{"host": "http://localhost:8888", "api_key": "' + _FX_ADMIN + '"}'),
]


@pytest.mark.parametrize("label,text", UNPREFIXED_LABEL_CORPUS)
def test_scrubber_catches_unprefixed_credential_labels(label, text):
    assert "labeled_secret_assignment" in scrub.scan(text), f"{label}: admin key leaked through"


def test_scrubber_unprefixed_label_near_misses_stay_clean():
    clean = [
        # the label named in prose, no value assigned
        "Set admin_api_key in mem0.json to the server's ADMIN_API_KEY before restarting.",
        # a 1Password reference is a pointer, not the secret
        "MEM0_ADMIN_API_KEY=op://Fleet/mem0-selfhost/admin_api_key",
        # the README placeholder is too short to be a key
        '{"api_key": "your-admin-api-key"}',
        # a longer identifier that only contains the label is not the label
        "the api_key_rotation_schedule: monthly_on_the_first_sunday",
    ]
    for f in clean:
        assert scrub.is_secret(f) is False, f"false positive on: {f}"


# ---- An assignment never borrows its value from the next line (Prism ec42bc4c719b, t_c704bd3b) --
# scan() strips op:// refs; the stripped label used to be left as `KEY=` and `\s*` crossed the
# newline, so the next .env setting read as the credential and the fact was dropped.
def test_scrubber_label_does_not_borrow_value_across_lines():
    clean = [
        "MEM0_ADMIN_API_KEY=op://Fleet/mem0-selfhost/admin_api_key\nMEM0_PREFETCH_JOIN_TIMEOUT_S=10",
        "MEM0_ADMIN_API_KEY=\nMEM0_PREFETCH_JOIN_TIMEOUT_S=10",
    ]
    for f in clean:
        assert scrub.is_secret(f) is False, f"false positive on: {f!r}"
    # a real value on the label's own line is still caught when the next line is a setting
    assert "labeled_secret_assignment" in scrub.scan(
        f"MEM0_ADMIN_API_KEY={_FX_ADMIN}\nMEM0_PREFETCH_JOIN_TIMEOUT_S=10"
    )


# Expected gap (operator decides, t_c704bd3b): scan() deletes an op:// ref (main's behaviour), so a
# ref followed by another token on the SAME line leaves `KEY= <token>`, and a 20+ char token reads as
# the value. Main returns [] here only because its label pattern never matched MEM0_ADMIN_API_KEY.
@pytest.mark.xfail(strict=True, reason="op:// ref is deleted, so the next same-line token reads as the value")
def test_scrubber_op_ref_then_same_line_token_stays_clean():
    assert scrub.is_secret(
        "MEM0_ADMIN_API_KEY=op://Fleet/mem0-selfhost/admin_api_key MEM0_PREFETCH_JOIN_TIMEOUT_S"
    ) is False


# ---- A JSON key and its value may sit on different lines (Prism ec42bc4c719b round 2) ----------
# Pretty-printed mem0.json puts whitespace (a newline) between `"api_key":` and the quoted value;
# the same-line rule for .env must not hide that value.
def test_scrubber_catches_quoted_json_value_on_next_line():
    for text in (
        '{"api_key":\n  "' + _FX_ADMIN + '"}',
        '{\n  "admin_api_key"\n    :\n  "' + _FX_ADMIN + '"\n}',
    ):
        assert "labeled_secret_assignment" in scrub.scan(text), f"leaked: {text!r}"
    # a quoted JSON key whose value is a 1Password ref stays clean, even before another setting
    assert scrub.is_secret('{"api_key":\n  "op://Fleet/mem0-selfhost/admin_api_key",\n  "timeout": 10}') is False


# ---- A quoted ref before a quoted passphrase still flags the passphrase (Prism d0333413010c) ----
# scan() deletes the op:// ref (main's behaviour); the passphrase that follows should still be found.
# Expected gap (operator decides, t_c704bd3b): main 3ace13ef45 also returns [] for this text; the hit
# Prism compared against existed only at 790058ee (the <op-ref> placeholder). Not a regression vs main.
@pytest.mark.xfail(strict=True, reason="returns [] on main too; only the reverted <op-ref> placeholder caught it")
def test_scrubber_quoted_passphrase_after_quoted_op_ref_is_caught():
    text = 'The password is stored at "op://Example/studio/sudo" and "blue orchid" is its current value.'
    assert "nl_credential_quoted" in scrub.scan(text)


# A hit of main's label pattern is unchanged by the widened one (operator, t_c704bd3b): an unquoted
# value on the line after its label (YAML block style) was caught on main and still is.
def test_scrubber_main_label_hits_are_kept():
    for f in ("password:\n  " + "a1B2" * 6, "api_key =\n" + "Zx9_" * 6):
        assert "labeled_secret_assignment" in scrub.scan(f), f"lost a main hit on: {f!r}"

