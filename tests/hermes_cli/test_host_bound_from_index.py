"""The skills whose card drives a fleet host over ssh come from the skill index (t_7648ee45, ontology D10 H2).

Everything goes through ``read_pool`` on real files: the index row ``fleet-ssh`` binds a card to the hosts the reach
matrix proves, and an index that is absent, unreadable or edited by hand never frees one.
"""

import json
import time

import pytest

from hermes_cli import kanban_host_capabilities as khc
from hermes_cli import kanban_worker_pool as kwp

FIVE = ("fleet-host-diagnosis", "ssh-machines", "unifi", "local-dns", "media-homelab-servarr")
SKILLS = {**{s: ["fleet-ssh", "lan-reach"] for s in FIVE}, "nas-shell": ["fleet-ssh"], "docs-only": ["lan-reach"]}
# ci-box reaches ace-ai alone, ace-media everything somebody reaches; nobody reaches haos.
REACH = {"ci-box": {"ace-ai": 0, "unifi": 255, "haos": 255}, "ace-ai": {"unifi": 255, "haos": 255},
         "ace-media": {"ace-ai": 0, "unifi": 0, "haos": 255}}


@pytest.fixture(autouse=True)
def _no_ssh_config(monkeypatch):
    monkeypatch.setattr(kwp, "ssh_config_hosts", lambda path=None: frozenset({"unifi", "haos"}))


@pytest.fixture
def fleet(tmp_path):
    d = tmp_path / "fleet"
    d.mkdir()
    hosts = list(REACH)
    (d / kwp.ROLES_FILE).write_text(json.dumps(
        {"schema": 1, "hosts": {h: {"roles": {kwp.ROLE: {}}, "state": "active"} for h in hosts}}))
    (d / kwp.SIDECAR_FILE).write_text(json.dumps(
        {"schema": 1, "ssh_user": "ace", "ssh_identity": "/keys/worker", "priority": hosts, "profiles": ["alpha"],
         "studio_bound_skills": [], "hosts": {h: {"enabled": True, "absence": "required"} for h in hosts}}))
    (d / kwp.REACH_FILE).write_text(json.dumps(
        {"schema": 1, "hosts": {h: {"at": time.time(), "user": "ace", "reach": r, "logins": {"ace-ai": "ace"}}
                                for h, r in REACH.items()}}))
    (d / khc.MAP_FILE).write_text(json.dumps(
        {"schema": 1, "capabilities": {"fleet-ssh": {}, "lan-reach": {}},
         "hosts": {h: {"capabilities": ["fleet-ssh", "lan-reach"]} for h in hosts}}))
    _index(d)
    return d


def _index(fleet, skills=None, **over):
    skills = SKILLS if skills is None else skills
    if (fleet / khc.INDEX_FILE).is_dir():
        (fleet / khc.INDEX_FILE).rmdir()
    (fleet / khc.INDEX_FILE).write_text(json.dumps(
        {"schema": 1, "generated_by": khc.INDEX_GENERATOR, "source_hash": khc.index_hash(skills),
         "skills": skills, **over}))


def _allowed(fleet, *skills, body=None, targets=None):
    pool = kwp.read_pool(fleet)
    assert pool.refused is None and not pool.warnings
    return kwp.reach_allowed_hosts(body=body, skills=skills, pool=pool, targets=targets)


def _as_dir(fleet):
    (fleet / khc.INDEX_FILE).unlink()
    (fleet / khc.INDEX_FILE).mkdir()


FREED = {s: ["lan-reach"] for s in SKILLS}      # every fleet-ssh row edited away
DAMAGE = {
    "absent": lambda fleet: (fleet / khc.INDEX_FILE).unlink(),
    "unreadable": _as_dir,
    "not_json": lambda fleet: (fleet / khc.INDEX_FILE).write_text("{"),
    "wrong_hash": lambda fleet: _index(fleet, FREED, source_hash=khc.index_hash(SKILLS)),
    "hand_written": lambda fleet: _index(fleet, FREED, generated_by="me"),
}


@pytest.mark.parametrize("skill", ["nas-shell", "infra/nas-shell", "infra:NAS-Shell"])
def test_a_sixth_skill_marked_fleet_ssh_binds_its_card(fleet, skill):
    # All three hosts advertise fleet-ssh; with no named host only the one that reaches everything may take it.
    assert _allowed(fleet, skill) == ("ace-media",)
    assert set(_allowed(fleet, skill, body="ssh ace-ai uptime")) == {"ci-box", "ace-ai", "ace-media"}
    assert kwp.host_bound_targets(None, (skill,), (), ssh_skills=kwp.read_pool(fleet).ssh_skills) == (True, ())


def test_a_skill_without_fleet_ssh_does_not_bind(fleet):
    assert _allowed(fleet, "docs-only") is None
    assert _allowed(fleet, "not-in-the-index") is None


@pytest.mark.parametrize("skill", [*FIVE, "operations/ssh-machines"])
@pytest.mark.parametrize("body,targets,expected", [
    (None, None, {"ace-media"}),
    ("fix it on ace-ai: ssh ace-ai uptime", None, {"ci-box", "ace-ai", "ace-media"}),
    ("reach: unifi", None, {"ace-media"}),
    ("ssh haos uptime", None, set()),
    (None, {"vllm": "ace-ai"}, {"ace-media"}),
    (None, {"vllm": "nas-9"}, set()),
])
def test_the_five_keep_the_hosts_they_had(fleet, skill, body, targets, expected):
    """Passes on the base commit too: the constant and the index allow the same hosts."""
    assert set(_allowed(fleet, skill, body=body, targets=targets)) == expected


@pytest.mark.parametrize("how", DAMAGE)
def test_a_broken_index_keeps_the_last_one_that_passed(fleet, how):
    assert _allowed(fleet, "nas-shell") == ("ace-media",)
    DAMAGE[how](fleet)
    assert _allowed(fleet, "nas-shell") == ("ace-media",)
    assert _allowed(fleet, "docs-only") is None
    # A good index replaces it on the next read.
    _index(fleet, {**SKILLS, "nas-shell": []})
    assert _allowed(fleet, "nas-shell") is None


@pytest.mark.parametrize("how", DAMAGE)
def test_with_no_index_that_ever_passed_any_skill_binds(fleet, how):
    DAMAGE[how](fleet)
    assert _allowed(fleet, "docs-only") == ("ace-media",)
    assert _allowed(fleet) is None            # a card with no skill is not touched
    assert _allowed(fleet, " ") is None


def test_one_tick_reads_the_index_once(fleet, monkeypatch):
    reads = []

    class Counting:
        def __init__(self, path, mode):
            self.path, self.fh = path, open(path, mode)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def fileno(self):
            return self.fh.fileno()

        def read(self):
            reads.append(self.path.name)
            return self.fh.read()

    monkeypatch.setattr(khc, "open", Counting, raising=False)
    cfg = {"placement": {"capabilities": "enforce"}}

    def tick():
        pool = kwp.read_pool(fleet)
        return pool, khc.tick(fleet, cfg, pool.hosts)

    pool, caps = tick()
    assert "nas-shell" in pool.ssh_skills and caps.cmap.index["nas-shell"] == ("fleet-ssh",)
    assert reads == [khc.INDEX_FILE]
    _index(fleet, {**SKILLS, "seventh": ["fleet-ssh"]})
    pool, caps = tick()
    assert "seventh" in pool.ssh_skills and "seventh" in caps.cmap.index
    assert reads == [khc.INDEX_FILE] * 2
